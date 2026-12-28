"""Сервис отзыва заявки и отмены согласованной (T-M3-07, `FR-REQ-003`; правила - `plan.md` §4
v1.47 и v1.58, `requirements.md` раздел 13 п. 51 и 66 - решения заказчика).

Что делает:
- `withdraw_leave_request` - ОТЗЫВ: `pending` -> `cancelled` ТОЙ ЖЕ строки вместе с
  `withdrawn_by_account_id`/`withdrawn_at` (база требует их тогда и только тогда, когда статус
  `cancelled`: `ck_leave_requests_withdrawn_*`). Возможен, пока СТАТУС `pending`, в том числе когда
  шаг руководителя уже закрыт, а шаг HR нет: `FR-REQ-003` говорит про статус, а не про шаги.
- `create_cancellation_request` - ОТМЕНА согласованной: НОВАЯ связанная заявка
  (`related_kind = 'cancellation'`) по маршруту заново; исходная НЕ меняется.
- `cancel_leave_request` - одно действие «отменить» для эндпоинта `/cancel`: по статусу,
  прочитанному ПОД блокировкой, выбирает отзыв или заявку на отмену.
- `supersede_original_request` - `approved` -> `superseded` исходной при согласовании связанной;
  ВЛАДЕЛЕЦ перехода - эта задача, ЗОВЁТ её `T-M3-22` в той же транзакции, что и
  `pending` -> `approved` связанной заявки.

Право (п. 51 и 66). ОТМЕНА и ПЕРЕНОС согласованной (`can_cancel_or_transfer`): сотрудник, чьё
отсутствие, и HR-администратор. ОТЗЫВ (`can_withdraw`): они же и автор заявки, пока он вправе
подавать за этого сотрудника, - руководитель исправляет свою ошибку. Проверку делает
САМ сервис, а не эндпоинт: это право на переход состояния, и проверка только в роутере оставляла бы
обойти её любому другому вызывающему. Эндпоинт `T-M3-21` превращает
`LeaveRequestPermissionError` в 404 - тот же ответ и тот же текст, что на «Заявка не найдена»
(условие `T-M3-21`, ревью PR #214: по разнице ответов перебирались бы чужие id).

Транзакция и `commit` - на вызывающем. Строки берутся `SELECT ... FOR UPDATE` (одна строка
кода - `lock_request`). Две одновременные отмены одной заявки этим сериализуются. Отзыв и
согласование сериализуются ТОЛЬКО при условии, что согласование тоже блокирует строку заявки и
проверяет статус под блокировкой; исполнитель условия - `T-M3-22` (каждое действие по шагу,
`/approve` и `/reject`). Сам отзыв закрывает свою сторону: согласование, обновившее строку раньше
него, он не перезапишет - ждёт на блокировке и под ней видит новый статус. Согласование, которое
статус под блокировкой не проверяет, перезаписало бы отозванную заявку, и этого отзыв не
закрывает. Тест на двух настоящих соединениях - `tests/test_concurrent_withdraw_cancel.py` (что
доказывает каждый его случай - в его докстринге). Отказы не оставляют СТРОК:
проверки права, статуса и открытой связанной заявки идут до записи, а отказ маршрута при отмене
делает `INSERT` внутри `begin_nested` и откатывает его. ГРАНИЦА: откат не возвращает значение
последовательности `leave_requests_id_seq` (измерено ревью PR #214: 2076 -> 2077) - это не след в
данных. Тексты отказов - без префикса поля: префикс и код ответа назначает эндпоинт (`T-M3-21`).

ПОРЯДОК ЗАХВАТА СТРОК (инвариант, ревью PR #214): «связанная -> исходная». Так блокирует
`supersede_original_request`, и так же действует согласование `T-M3-22`, которое сначала обновляет
связанную заявку и затем зовёт замещение. Встречный порядок «исходная -> связанная» вместе с ним
даёт взаимную блокировку (построена ревью вручную), поэтому ни одна функция модуля его не берёт:
отзыв, создание отмены и создание переноса блокируют ОДНУ строку (новая связанная заявка в момент
блокировки исходной ещё не существует).

ЦИКЛЫ (условие `T-M3-01`, проверка PR #209): `related_request_id` и `related_kind` задаются ТОЛЬКО
при создании связанной заявки (`create_cancellation_request`, `transfer.create_transfer_request`);
ни одна функция модуля не присваивает их существующей строке. Цепочек сервис не обходит:
`supersede_original_request` читает ровно одну связь (связанная -> исходная), поэтому предела обхода
ему не нужно.

ГРАНИЦЫ: возврат дней в журнал (`usage_reversal`) пишет согласование (`decision.py`); эндпоинты
`/cancel` и `/transfer` - `T-M3-21`; отзыв держит замок ЗАЯВКИ, а не сотрудника, и перевод
сотрудника в другую команду, закоммиченный между проверкой права и `commit` отзыва, прежнего
руководителя не остановит: он отзовёт свою же заявку (`plan.md` §4 v1.58); перенос -
`transfer.py` (зовёт отсюда право, блокировку исходной, `require_absence` и
`refuse_open_related`); вид связи `extension` - `T-M3-11`.
"""

from __future__ import annotations

import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.time_utils import utcnow
from app.models.account import Account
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
from app.modules.business_rules.business_day import business_today
from app.modules.requests.service import (
    HR_ADMIN_ROLE,
    CreatedLeaveRequest,
    LeaveRequestError,
    LeaveRequestNotFoundError,
    LeaveRequestPermissionError,
    LeaveRequestStateError,
    can_submit_for,
)

# Виды связи, при согласовании которых исходная заявка становится `superseded`: отмена и перенос
# (`transfer.py`). Продление (`extension`) - правило `T-M3-11`: будет ли исходная замещена, решает
# она.
SUPERSEDING_KINDS = (RELATED_CANCELLATION, RELATED_TRANSFER)


class SupersedeError(RuntimeError):
    """Переход исходной заявки в `superseded` вызван в состоянии, где он невозможен. Это ошибка
    вызывающего (`T-M3-22`), а не пользователя: громкая, а не молчаливый пропуск."""


def can_cancel_or_transfer(actor: Account, request: LeaveRequest) -> bool:
    """Вправе ли учётная запись инициировать отмену или перенос согласованной заявки: сотрудник,
    чьё отсутствие (`accounts.employee_id`), и роль `hr_admin`. Авторство заявки права не даёт."""
    if actor.role == HR_ADMIN_ROLE:
        return True
    return actor.employee_id is not None and actor.employee_id == request.employee_id


async def can_withdraw(session: AsyncSession, actor: Account, request: LeaveRequest) -> bool:
    """Вправе ли учётная запись отозвать заявку «На согласовании» (`FR-REQ-003/4`): те же, кто
    отменяет, и автор заявки, пока он вправе подавать за этого сотрудника. Чужую заявку
    руководитель не отзывает, а заявку сотрудника, ушедшего из его команды, - уже не отзывает.
    Статуса не касается: его проверяет вызывающий."""
    if can_cancel_or_transfer(actor, request):
        return True
    return request.created_by_account_id == actor.id and await can_submit_for(
        session, actor, request.employee_id
    )


async def lock_request(session: AsyncSession, request_id: int) -> LeaveRequest:
    row = (
        await session.execute(
            select(LeaveRequest)
            .where(LeaveRequest.id == request_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if row is None:
        raise LeaveRequestNotFoundError("Заявка не найдена")
    return row


def require_absence(request: LeaveRequest) -> None:
    """Отказ для заявки, которая не отсутствие (`LeaveRequest.is_absence`): отменять и переносить
    нечего. Согласованный перенос - отсутствие."""
    if not request.is_absence:
        raise LeaveRequestStateError(
            "Заявка на отмену - не отсутствие: её нельзя ни отменить, ни перенести"
        )


async def refuse_open_related(session: AsyncSession, original: LeaveRequest) -> None:
    """Отказ, если у исходной есть открытая связанная заявка ЛЮБОГО вида: два согласования одной
    исходной дали бы двойное замещение и двойной возврат дней. Общая для отмены и переноса;
    вызывающий уже держит `FOR UPDATE` исходной, иначе проверка гонялась бы сама с собой."""
    open_related = await session.scalar(
        select(LeaveRequest.id)
        .where(LeaveRequest.related_request_id == original.id, LeaveRequest.status == PENDING)
        .limit(1)
    )
    if open_related is not None:
        raise LeaveRequestStateError(
            "По этой заявке уже есть связанная заявка на согласовании (отмена или перенос): "
            "дождитесь её решения или отзовите её"
        )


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
    request = await lock_request(session, request_id)
    if not await can_withdraw(session, actor, request):
        raise LeaveRequestPermissionError(
            "Отозвать заявку вправе сотрудник, чьё это отсутствие, HR-администратор и "
            "руководитель, который её подал"
        )
    if request.status != PENDING:
        raise LeaveRequestStateError("Отозвать можно только заявку в статусе «На согласовании»")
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
    (возврат - при согласовании, `decision.py`). Исходная не меняется. Уволенному отмена НЕ закрыта
    (решение заказчика, `requirements.md` §13 п. 52): она закрывает обязательство, а не создаёт
    отсутствие; блокировка подачи (`FR-EMP-004/1`) остаётся только в `create_leave_request`.

    Отмену НАЧАВШЕГОСЯ отсутствия (дата начала не позже бизнес-дня) создаёт только HR (п. 60). Это
    отказ состояния, а не права: заявку человек видит, и текст говорит, к кому идти."""
    original = await lock_request(session, original_id)
    if not can_cancel_or_transfer(actor, original):
        raise LeaveRequestPermissionError(
            "Инициировать отмену вправе сотрудник, чьё это отсутствие, и HR-администратор"
        )
    if original.status != APPROVED:
        raise LeaveRequestStateError(
            "Отменить через заявку на отмену можно только согласованную заявку"
        )
    require_absence(original)
    if actor.role != HR_ADMIN_ROLE and original.start_date <= await business_today(session):
        raise LeaveRequestStateError(
            "Отсутствие уже началось: его отмену оформляет HR-администратор"
        )
    await refuse_open_related(session, original)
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


async def cancel_leave_request(
    session: AsyncSession,
    request_id: int,
    *,
    actor: Account,
    now: datetime.datetime | None = None,
) -> LeaveRequest:
    """`/cancel` (`plan.md` §4 v1.53): `pending` - отзыв, `approved` - заявка на отмену. Развилка
    идёт по статусу ПОД блокировкой: по чтению до неё заявка, согласованная тем временем другим
    запросом, получила бы отказ отзыва вместо заявки на отмену. Возвращает изменённую либо новую
    связанную заявку. Обе функции ниже блокируют ту же строку ещё раз - в одной транзакции это
    ничего не ждёт."""
    request = await lock_request(session, request_id)
    # Автору без права на отмену открыт только отзыв: по любому другому статусу он получает тот же
    # отказ, что и по чужой заявке.
    allowed = (
        await can_withdraw(session, actor, request)
        if request.status == PENDING
        else can_cancel_or_transfer(actor, request)
    )
    if not allowed:
        raise LeaveRequestPermissionError(
            "Отменить заявку вправе сотрудник, чьё это отсутствие, и HR-администратор"
        )
    if request.status == PENDING:
        return await withdraw_leave_request(session, request_id, actor=actor, now=now)
    if request.status == APPROVED:
        created = await create_cancellation_request(session, request_id, actor=actor, now=now)
        return created.request
    raise LeaveRequestStateError(
        "Отменить можно только заявку «На согласовании» или согласованную"
    )


async def supersede_original_request(
    session: AsyncSession, related: LeaveRequest
) -> LeaveRequest:
    """`approved` -> `superseded` исходной заявки. Зовёт `T-M3-22` в одной транзакции с
    `pending` -> `approved` связанной; возврат дней вызывающий пишет следом.

    Статусу переданного объекта НЕ верит: перечитывает СВЯЗАННУЮ строку `FOR UPDATE` и проверяет
    статус по прочитанному. Вызывающему, уже обновившему эту строку в своей транзакции, повторная
    блокировка ничего не стоит; вызывающий, не блокировавший её, получает громкий отказ вместо
    замещения по устаревшему статусу. Порядок захвата - «связанная -> исходная» (докстринг
    модуля)."""
    if related.id is None:
        raise SupersedeError("Связанная заявка не записана: замещать нечего")
    try:
        current = await lock_request(session, related.id)
    except LeaveRequestError as error:
        raise SupersedeError(f"Связанной заявки {related.id} нет") from error
    if current.related_request_id is None or current.related_kind is None:
        raise SupersedeError("Заявка не связанная: замещать нечего")
    if current.related_kind not in SUPERSEDING_KINDS:
        raise SupersedeError(
            f"Вид связи «{current.related_kind}» исходную заявку пока не замещает: правило "
            "продления - T-M3-11"
        )
    if current.status != APPROVED:
        raise SupersedeError("Исходная заменяется только после согласования связанной заявки")
    original = await lock_request(session, current.related_request_id)
    if original.status != APPROVED:
        raise SupersedeError(
            f"Исходная заявка {original.id} не согласована (статус «{original.status}»): "
            "замещать нечего"
        )
    original.status = SUPERSEDED
    await session.flush()
    return original
