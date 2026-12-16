"""Сервис отзыва заявки и отмены согласованной (T-M3-07, `FR-REQ-003`; правила - `plan.md` §4
v1.47, `requirements.md` v1.53, раздел 13 п. 51 - решение заказчика от 16.12.2026).

Что делает:
- `withdraw_leave_request` - ОТЗЫВ: `pending` -> `cancelled` ТОЙ ЖЕ строки вместе с
  `withdrawn_by_account_id`/`withdrawn_at` (база требует их тогда и только тогда, когда статус
  `cancelled`: `ck_leave_requests_withdrawn_*`). Возможен, пока СТАТУС `pending`, в том числе когда
  шаг руководителя уже закрыт, а шаг HR нет: `FR-REQ-003` говорит про статус, а не про шаги.
- `create_cancellation_request` - ОТМЕНА согласованной: НОВАЯ связанная заявка
  (`related_kind = 'cancellation'`) по маршруту заново; исходная НЕ меняется.
- `supersede_original_request` - `approved` -> `superseded` исходной при согласовании связанной;
  ВЛАДЕЛЕЦ перехода - эта задача, ЗОВЁТ её `T-M3-22` в той же транзакции, что и
  `pending` -> `approved` связанной заявки.

Право (п. 51): сотрудник, чьё отсутствие, и HR-администратор; руководитель - нет. Проверку делает
САМ сервис (`can_withdraw_or_cancel`), а не эндпоинт: это право на переход состояния, и проверка
только в роутере оставляла бы обойти её любому другому вызывающему. Эндпоинт `T-M3-21` превращает
`LeaveRequestPermissionError` в 403.

Транзакция и `commit` - на вызывающем. Строки берутся `SELECT ... FOR UPDATE`: параллельные
согласование/отзыв и две одновременные отмены одной заявки сериализуются. Все отказы наступают ДО
первой записи, поэтому следа не оставляют. Тексты отказов - без префикса поля: префикс и код ответа
назначает эндпоинт (`T-M3-21`).

ЦИКЛЫ (условие `T-M3-01`, проверка PR #209): `related_request_id` и `related_kind` задаются ТОЛЬКО
при создании связанной заявки (`create_cancellation_request`); ни одна функция модуля не
присваивает их существующей строке. Цепочек сервис не обходит: `supersede_original_request`
читает ровно одну связь (связанная -> исходная), поэтому предела обхода ему не нужно.

ГРАНИЦЫ: возврат дней в журнал (`usage_reversal`) - `T-M3-34`; эндпоинты `/cancel` и `/transfer` -
`T-M3-21`; перенос - `T-M3-08`; вид связи `extension` - `T-M3-11`.
"""

from __future__ import annotations

import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.time_utils import utcnow
from app.models.account import Account
from app.models.employee import Employee
from app.models.leave_request import (
    APPROVED,
    CANCELLED,
    PENDING,
    RELATED_CANCELLATION,
    RELATED_TRANSFER,
    SUPERSEDED,
    LeaveRequest,
)
from app.modules.approvals.routing import create_approval_steps
from app.modules.requests.service import CreatedLeaveRequest, LeaveRequestError

HR_ADMIN_ROLE = "hr_admin"
# Виды связи, при согласовании которых исходная заявка становится `superseded`. Продление
# (`extension`) - правило `T-M3-11`: будет ли исходная замещена, решает она.
SUPERSEDING_KINDS = (RELATED_CANCELLATION, RELATED_TRANSFER)


class LeaveRequestPermissionError(Exception):
    """Действие не вправе выполнять эта учётная запись (п. 51); эндпоинт отвечает 403."""


class SupersedeError(RuntimeError):
    """Переход исходной заявки в `superseded` вызван в состоянии, где он невозможен. Это ошибка
    вызывающего (`T-M3-22`), а не пользователя: громкая, а не молчаливый пропуск."""


def can_withdraw_or_cancel(actor: Account, request: LeaveRequest) -> bool:
    """Вправе ли учётная запись отозвать заявку и инициировать отмену согласованной: сотрудник,
    чьё отсутствие (`accounts.employee_id`), и роль `hr_admin`. `created_by_account_id` право НЕ
    определяет (HR подаёт заявки от имени сотрудника). Чистая функция: экран может скрыть кнопку
    тем же правилом."""
    if actor.role == HR_ADMIN_ROLE:
        return True
    return actor.employee_id is not None and actor.employee_id == request.employee_id


async def _lock_request(session: AsyncSession, request_id: int) -> LeaveRequest:
    row = (
        await session.execute(
            select(LeaveRequest)
            .where(LeaveRequest.id == request_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if row is None:
        raise LeaveRequestError("Заявка не найдена")
    return row


async def withdraw_leave_request(
    session: AsyncSession,
    request_id: int,
    *,
    actor: Account,
    now: datetime.datetime | None = None,
) -> LeaveRequest:
    """Отзыв заявки «На согласовании». Шаги маршрута не трогаются (остаются `pending` и читаются
    соединением с заявкой). Отзыв заявки уволенного РАЗРЕШЁН: он ничего не подаёт, а запрет оставил
    бы её «На согласовании» навсегда с занятыми днями (`plan.md` §4 v1.47)."""
    request = await _lock_request(session, request_id)
    if not can_withdraw_or_cancel(actor, request):
        raise LeaveRequestPermissionError(
            "Отозвать заявку вправе сотрудник, чьё это отсутствие, и HR-администратор"
        )
    if request.status != PENDING:
        raise LeaveRequestError("Отозвать можно только заявку в статусе «На согласовании»")
    request.status = CANCELLED
    request.withdrawn_by_account_id = actor.id
    request.withdrawn_at = now or utcnow()
    await session.flush()
    return request


async def create_cancellation_request(
    session: AsyncSession,
    original_id: int,
    *,
    actor: Account,
    now: datetime.datetime | None = None,
) -> CreatedLeaveRequest:
    """Заявка на отмену согласованной: период, количество, сотрудник и вид - ИСХОДНОЙ (заявка
    называет, ЧТО отменяется); остальные поля пусты. Проверки остатка нет: отмена дни возвращает
    (возврат - `T-M3-34`, при согласовании). Исходная не меняется."""
    original = await _lock_request(session, original_id)
    if not can_withdraw_or_cancel(actor, original):
        raise LeaveRequestPermissionError(
            "Инициировать отмену вправе сотрудник, чьё это отсутствие, и HR-администратор"
        )
    if original.status != APPROVED:
        raise LeaveRequestError("Отменить через заявку на отмену можно только согласованную заявку")
    employee = await session.get(Employee, original.employee_id)
    if employee is not None and employee.employment_status == "terminated":
        # Заявка на отмену - НОВАЯ заявка; та же проверка, что на подаче (`FR-EMP-004/1`).
        raise LeaveRequestError("Сотрудник уволен: подача новых заявок от его имени закрыта")
    open_related = await session.scalar(
        select(LeaveRequest.id)
        .where(LeaveRequest.related_request_id == original.id, LeaveRequest.status == PENDING)
        .limit(1)
    )
    if open_related is not None:
        raise LeaveRequestError(
            "По этой заявке уже есть связанная заявка на согласовании (отмена или перенос): "
            "дождитесь её решения или отзовите её"
        )
    cancellation = LeaveRequest(
        employee_id=original.employee_id,
        leave_type_id=original.leave_type_id,
        start_date=original.start_date,
        end_date=original.end_date,
        quantity=original.quantity,
        status=PENDING,
        created_by_account_id=actor.id,
        related_request_id=original.id,
        related_kind=RELATED_CANCELLATION,
    )
    # Вложенная транзакция, как при подаче: отказ маршрута откатывает и заявку, и шаги.
    async with session.begin_nested():
        session.add(cancellation)
        await session.flush()
        steps = await create_approval_steps(session, cancellation, now=now or utcnow())
    return CreatedLeaveRequest(request=cancellation, steps=steps)


async def supersede_original_request(session: AsyncSession, related: LeaveRequest) -> LeaveRequest:
    """`approved` -> `superseded` исходной заявки. Зовёт `T-M3-22` в одной транзакции с
    `pending` -> `approved` связанной (`related` - уже согласованная). Возврат дней - `T-M3-34`."""
    if related.related_request_id is None or related.related_kind is None:
        raise SupersedeError("Заявка не связанная: замещать нечего")
    if related.related_kind not in SUPERSEDING_KINDS:
        raise SupersedeError(
            f"Вид связи «{related.related_kind}» исходную заявку не замещает (правило продления - "
            "T-M3-11)"
        )
    if related.status != APPROVED:
        raise SupersedeError("Исходная заменяется только после согласования связанной заявки")
    original = await _lock_request(session, related.related_request_id)
    if original.status != APPROVED:
        raise SupersedeError(
            f"Исходная заявка {original.id} не согласована (статус «{original.status}»): "
            "замещать нечего"
        )
    original.status = SUPERSEDED
    await session.flush()
    return original
