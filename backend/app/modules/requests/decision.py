"""Согласование и отклонение заявки (T-M3-22, `FR-APPR-001`, `FR-APPR-002`, `FR-APPR-005`; правила -
`plan.md` §4 v1.60, «Согласование и отклонение»; `requirements.md` раздел 13 п. 67-72).

Действие относится к ТЕКУЩЕМУ шагу, номер которого прислал человек: заявка, ушедшая на следующий
шаг, даёт отказ, а не второе согласование. Кто вправе закрыть шаг - `approvals/step_right.py`.

ЗАМКИ: «заявка -> исходная -> сотрудник» (`plan.md` §4, «Пересечение дат», (5)). Каждый писатель
шагов держит замок заявки, поэтому шаги отдельно не блокируются. Право проверяется после первого
замка (человек без права дальше не идёт) и ещё раз после замка сотрудника: если адресат не
действует, оно зависит от нынешнего руководителя сотрудника. ГРАНИЦА: строки руководителей и
учётных записей не блокируются - увольнение или перевод согласующего, закоммиченные после второй
проверки, действие не остановят.

ПЕРЕХОД заявки в `approved` - одно место в `approve_leave_request`. Там же, в этой транзакции и под
этими замками: замещение исходной, возврат её дней и списание новых (`FR-BAL-005`, `plan.md` §4,
«Списание и возврат дней»). `T-M3-09` будет перед ним отказывать без обязательных реквизитов
документа.

Транзакция и `commit` - на вызывающем. Отказы сервиса (`LeaveRequestError`) идут до записи.
`SupersedeError` - ошибка программы или данных, а не отказ - возникает ПОСЛЕ `flush` шага и статуса:
записанное откатывается вместе с транзакцией вызывающего.
"""

from __future__ import annotations

import dataclasses
import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.time_utils import utcnow
from app.models.account import Account
from app.models.approval_route import ROLE_HR_ADMIN, ROLE_MANAGER
from app.models.approval_step import STEP_APPROVED, STEP_PENDING, STEP_REJECTED, ApprovalStep
from app.models.employee import Employee
from app.models.leave_request import (
    APPROVED,
    CANCELLED,
    PENDING,
    REJECTED,
    RELATED_TRANSFER,
    SUPERSEDED,
    LeaveRequest,
)
from app.modules.approvals.step_right import can_close_step, current_step_id
from app.modules.balances.service import lock_employee, record_usage, record_usage_reversal
from app.modules.business_rules.business_day import business_today
from app.modules.requests.reading import can_view_request
from app.modules.requests.service import (
    LeaveRequestError,
    LeaveRequestNotFoundError,
    LeaveRequestPermissionError,
    LeaveRequestStateError,
    clean_text,
)
from app.modules.requests.withdrawal import lock_request, supersede_original_request

MAX_COMMENT_LENGTH = 1000  # `requirements.md` §13 п. 63

_STEP_NAMES = {ROLE_MANAGER: "руководитель", ROLE_HR_ADMIN: "HR-администратор"}
_DECIDED = {
    APPROVED: "уже согласована",
    REJECTED: "уже отклонена",
    CANCELLED: "отозвана",
    SUPERSEDED: "заменена переносом или отменой",
}


class CurrentStepMissingError(RuntimeError):
    """Заявка на согласовании, а незакрытых шагов у неё нет. Сервис такого не создаёт (шаги
    пишутся вместе с заявкой, последний закрывается вместе с её статусом): отказ громкий."""


@dataclasses.dataclass(frozen=True)
class _OpenStep:
    """Шаг, который можно закрыть: строки под замками, право и номер шага проверены."""

    request: LeaveRequest
    step: ApprovalStep
    original: LeaveRequest | None
    employee: Employee


async def approve_leave_request(
    session: AsyncSession,
    request_id: int,
    *,
    actor: Account,
    step_order: int,
    comment: str | None = None,
    now: datetime.datetime | None = None,
) -> LeaveRequest:
    """Закрывает текущий шаг. Не последний - следующий становится текущим; последний - заявка
    согласована, исходная связанной замещена, дни списаны и возвращены. П. 69 и 70 проверяются на
    КАЖДОМ шаге."""
    comment = _clean_comment(comment) or None
    opened = await _open_step(session, request_id, actor, step_order)
    request, original = opened.request, opened.original
    _refuse_after_termination(request, opened.employee)
    if request.related_kind == RELATED_TRANSFER:
        assert original is not None
        await _refuse_late_transfer(session, request, original)

    moment = _close(opened.step, STEP_APPROVED, actor, comment, now)
    await session.flush()
    following = await _current_step(session, request.id)
    if following is not None:
        following.assigned_at = moment
        await session.flush()
        return request
    request.status = APPROVED
    await session.flush()
    if original is not None:
        await supersede_original_request(session, request)
        # Возврат раньше списания: дни переноса берутся из остатка, в который исходные вернулись.
        await record_usage_reversal(
            session,
            leave_request_id=original.id,
            start_date=original.start_date,
            end_date=original.end_date,
            transferred=request.related_kind == RELATED_TRANSFER,
            actor_account_id=actor.id,
        )
    if request.is_absence:
        await record_usage(
            session,
            leave_request_id=request.id,
            employee_id=request.employee_id,
            leave_type_id=request.leave_type_id,
            start_date=request.start_date,
            end_date=request.end_date,
            quantity=request.quantity,
            actor_account_id=actor.id,
        )
    return request


async def reject_leave_request(
    session: AsyncSession,
    request_id: int,
    *,
    actor: Account,
    step_order: int,
    comment: str,
    now: datetime.datetime | None = None,
) -> LeaveRequest:
    """Отклоняет заявку на текущем шаге. Остальные шаги остаются `pending`, исходная связанной не
    меняется. Состояние сотрудника и даты отклонению не мешают."""
    reason = _clean_comment(comment)
    if not reason:
        raise LeaveRequestError("Укажите причину отклонения", field="comment")
    opened = await _open_step(session, request_id, actor, step_order)
    _close(opened.step, STEP_REJECTED, actor, reason, now)
    opened.request.status = REJECTED
    await session.flush()
    return opened.request


def _clean_comment(comment: str | None) -> str | None:
    cleaned = clean_text(comment, what="Комментарий", field="comment")
    if cleaned is not None and len(cleaned) > MAX_COMMENT_LENGTH:
        raise LeaveRequestError(
            f"Комментарий слишком длинный ({len(cleaned)} знаков): предел - {MAX_COMMENT_LENGTH}",
            field="comment",
        )
    return cleaned


async def _open_step(
    session: AsyncSession, request_id: int, actor: Account, step_order: int
) -> _OpenStep:
    request = await lock_request(session, request_id)
    if not await can_view_request(session, actor, request):
        raise LeaveRequestNotFoundError("Заявка не найдена")
    if request.status != PENDING:
        raise LeaveRequestStateError(
            f"Заявка {_DECIDED[request.status]}: решение по ней больше не нужно. Обновите страницу"
        )
    step = await _current_step(session, request.id)
    if step is None:
        raise CurrentStepMissingError(f"У заявки {request.id} на согласовании нет текущего шага")
    if step.step_order != step_order:
        raise LeaveRequestStateError(
            f"Шаг {step_order} сейчас решения не ждёт: текущий шаг - {step.step_order} "
            f"(«{_STEP_NAMES[step.approver_role]}»). Обновите страницу и проверьте, что решение "
            "нужно от вас"
        )
    await _require_right(session, actor, request, step)
    original = None
    if request.related_request_id is not None:
        original = await lock_request(session, request.related_request_id)
    employee = await lock_employee(session, request.employee_id)
    assert employee is not None  # на строку ссылается заявка
    await _require_right(session, actor, request, step)
    return _OpenStep(request, step, original, employee)


async def _current_step(session: AsyncSession, request_id: int) -> ApprovalStep | None:
    return await session.scalar(
        select(ApprovalStep)
        .join(LeaveRequest, LeaveRequest.id == ApprovalStep.leave_request_id)
        .where(LeaveRequest.id == request_id, ApprovalStep.id == current_step_id())
        .execution_options(populate_existing=True)
    )


async def _require_right(
    session: AsyncSession, actor: Account, request: LeaveRequest, step: ApprovalStep
) -> None:
    if await can_close_step(session, actor, step.id):
        return
    if actor.employee_id == request.employee_id:
        raise LeaveRequestPermissionError("Решение по заявке на своё отсутствие принимает другой")
    raise LeaveRequestPermissionError(
        f"Недостаточно прав, чтобы закрыть текущий шаг («{_STEP_NAMES[step.approver_role]}»)"
    )


def _refuse_after_termination(request: LeaveRequest, employee: Employee) -> None:
    """П. 69: уволенному нового отсутствия не согласуют; отмена согласованного - не отсутствие."""
    if not request.is_absence or employee.employment_status != "terminated":
        return
    last_day = employee.termination_date
    if last_day is not None and request.end_date <= last_day:
        return
    when = "" if last_day is None else f" {last_day:%d.%m.%Y}"
    raise LeaveRequestStateError(
        f"Сотрудник уволен{when}, а отсутствие заканчивается {request.end_date:%d.%m.%Y}: "
        "согласовать нельзя. Отклоните заявку, или её отзовёт HR-администратор"
    )


async def _refuse_late_transfer(
    session: AsyncSession, transfer: LeaveRequest, original: LeaveRequest
) -> None:
    """П. 70: замена начавшегося отпуска стёрла бы использованные дни, а новый не начинается в
    прошлом."""
    today = await business_today(session)
    if original.start_date <= today:
        reason = f"Исходный отпуск уже начался ({original.start_date:%d.%m.%Y})"
    elif transfer.start_date < today:
        reason = f"Новая дата начала уже прошла ({transfer.start_date:%d.%m.%Y})"
    else:
        return
    raise LeaveRequestStateError(
        f"{reason}: согласовать перенос нельзя. Отклоните его, или его отзовёт сотрудник либо "
        "HR-администратор"
    )


def _close(
    step: ApprovalStep,
    status: str,
    actor: Account,
    comment: str | None,
    now: datetime.datetime | None,
) -> datetime.datetime:
    """Закрывает шаг и возвращает момент действия. Он не раньше, чем шаг стал текущим, даже если
    часы сервера шагнули назад: иначе запись отклонила бы
    `ck_approval_steps_assigned_before_acted`."""
    assert step.status == STEP_PENDING and step.assigned_at is not None
    moment = max(now or utcnow(), step.assigned_at)
    step.status = status
    step.acted_at = moment
    step.acted_by_account_id = actor.id  # кто действовал, а не адресат (`FR-APPR-005`)
    step.comment = comment
    return moment
