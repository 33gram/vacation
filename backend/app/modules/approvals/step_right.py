"""Кто вправе закрыть шаг согласования (T-M3-22, `FR-APPR-001/4`, `FR-APPR-002/2`; таблица прав -
`plan.md` §4 v1.60, «Согласование и отклонение»; `requirements.md` раздел 13 п. 67, 68, 71).

Право - ОДНО условие к запросу (`closable_by`): им проверяется один шаг (`can_close_step`) и
отбирается список «На согласовании» (`T-M3-27`). Второй копии правил не заводить; заместителя по
делегированию добавляет сюда `T-M3-18`.

Условие не смотрит, текущий ли шаг и на согласовании ли заявка: для этого `current_step_id`.
Действующую учётную запись самого `actor` проверяет вход в запрос (`enforce_access`).

ГРАНИЦА: цикл в подчинении. Сотрудник в нём оказывается «выше себя», и если он единственный
действующий, шаг недействующего адресата к HR не переходит: заявку остаётся отозвать. Сервис циклов
не пропускает, создать такой можно только прямым SQL.
"""

from __future__ import annotations

from sqlalchemy import ColumnElement, ScalarSelect, and_, exists, false, not_, or_, select, true
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.models.account import Account
from app.models.approval_route import ROLE_HR_ADMIN, ROLE_MANAGER
from app.models.approval_step import STEP_PENDING, ApprovalStep
from app.models.employee import Employee
from app.models.leave_request import PENDING, LeaveRequest
from app.modules.auth.rbac import list_subordinate_employee_ids

SYSTEM_ADMIN_ROLE = "system_admin"


def current_step_id() -> ScalarSelect[int]:
    """Текущий шаг заявки внешнего запроса (`LeaveRequest`): минимальный `step_order` среди
    `pending`. Пусто, если заявка не на согласовании: её незакрытые шаги остаются `pending`."""
    step = aliased(ApprovalStep)
    return (
        select(step.id)
        .where(
            step.leave_request_id == LeaveRequest.id,
            step.status == STEP_PENDING,
            LeaveRequest.status == PENDING,
        )
        .order_by(step.step_order)
        .limit(1)
        .correlate(LeaveRequest)
        .scalar_subquery()
    )


def _acts(account: type[Account], card: type[Employee]) -> ColumnElement[bool]:
    """«Действующий» - одно определение на адресата, вышестоящих и HR (п. 67, 68, 71): запись
    включена, карточка, если она есть, не уволена. Наличие записи обеспечивает соединение с ней."""
    return and_(account.is_active, or_(card.id.is_(None), card.employment_status == "active"))


def _under_someone_active() -> ColumnElement[bool]:
    """Выше сотрудника заявки есть хотя бы один действующий (`_acts`). Обход сверху вниз от
    подчинённых действующих; `UNION` убирает повторы, поэтому цикл в данных его не зацикливает."""
    boss, report = aliased(Employee), aliased(Employee)
    covered = (
        select(report.id)
        .join(boss, boss.id == report.manager_id)
        .join(Account, Account.employee_id == boss.id)
        .where(_acts(Account, boss))
        .cte("under_someone_active", recursive=True)
    )
    below = aliased(Employee)
    covered = covered.union(select(below.id).join(covered, below.manager_id == covered.c.id))
    return LeaveRequest.employee_id.in_(select(covered.c.id))


def _closes_for_hr(actor: Account) -> ColumnElement[bool]:
    """Решает ли `actor` там, где решает HR: любой `hr_admin`; по заявке самого HR-администратора,
    когда другого действующего нет, - `system_admin` (п. 67)."""
    if actor.role == ROLE_HR_ADMIN:
        return true()
    if actor.role != SYSTEM_ADMIN_ROLE:
        return false()
    own, other, card = aliased(Account), aliased(Account), aliased(Employee)
    about_hr = exists().where(
        own.employee_id == LeaveRequest.employee_id, own.role == ROLE_HR_ADMIN
    )
    another_hr = (
        select(other.id)
        .outerjoin(card, card.id == other.employee_id)
        .where(
            other.role == ROLE_HR_ADMIN,
            other.employee_id.is_distinct_from(LeaveRequest.employee_id),
            _acts(other, card),
        )
        .exists()
    )
    return and_(about_hr, not_(another_hr))


async def closable_by(session: AsyncSession, actor: Account) -> ColumnElement[bool]:
    """Условие «`actor` вправе закрыть этот шаг» для запроса, где `ApprovalStep` соединён со своей
    `LeaveRequest`. Состав команды читается здесь одним запросом."""
    card, account = aliased(Employee), aliased(Account)
    addressee_acts = exists().where(
        card.id == ApprovalStep.approver_employee_id,
        account.employee_id == card.id,
        _acts(account, card),
    )
    for_hr = _closes_for_hr(actor)
    as_manager = and_(not_(addressee_acts), not_(_under_someone_active()), for_hr)
    not_own: ColumnElement[bool] = true()
    if actor.employee_id is not None:
        not_own = LeaveRequest.employee_id != actor.employee_id
        team = await list_subordinate_employee_ids(session, actor.employee_id)
        as_manager = or_(
            and_(
                addressee_acts,
                ApprovalStep.approver_employee_id.in_([actor.employee_id, *team]),
            ),
            and_(not_(addressee_acts), LeaveRequest.employee_id.in_(team)),
            as_manager,
        )
    return and_(
        not_own,
        or_(
            and_(ApprovalStep.approver_role == ROLE_MANAGER, as_manager),
            and_(ApprovalStep.approver_role == ROLE_HR_ADMIN, for_hr),
        ),
    )


async def can_close_step(session: AsyncSession, actor: Account, step_id: int) -> bool:
    found = await session.scalar(
        select(ApprovalStep.id)
        .join(LeaveRequest, LeaveRequest.id == ApprovalStep.leave_request_id)
        .where(ApprovalStep.id == step_id, await closable_by(session, actor))
    )
    return found is not None


async def can_close_current_step(session: AsyncSession, actor: Account, request_id: int) -> bool:
    """Вправе ли `actor` закрыть текущий шаг заявки; `False`, если текущего шага нет."""
    step_id = await session.scalar(
        select(current_step_id()).select_from(LeaveRequest).where(LeaveRequest.id == request_id)
    )
    return step_id is not None and await can_close_step(session, actor, step_id)
