"""Отзыв заявки и отмена согласованной (T-M3-07, `FR-REQ-003`).

Критерии - `FR-REQ-003` (`requirements.md` v1.53, раздел 13 п. 51 - решение заказчика от
16.12.2026), `plan.md` §4 v1.47: по случаю на каждый критерий и каждый отказ. Права: сотрудник,
чьё отсутствие, и HR-администратор; руководитель не отзывает. Переход `approved` -> `superseded`
вызывает `T-M3-22`; здесь он проверяется напрямую, а через `/approve` -
`test_decide_leave_request.py`.
"""

from __future__ import annotations

import ast
import datetime
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import func, select

from app.models.account import Account
from app.models.approval_step import STEP_APPROVED, ApprovalStep
from app.models.employee import Employee
from app.models.leave_balance_entry import LeaveBalanceEntry
from app.models.leave_request import LeaveRequest
from app.modules.approvals.routing import ApprovalRouteNotFoundError
from app.modules.business_rules import business_day
from app.modules.employees.employee_service import deactivate_employee
from app.modules.requests.reservation import reserved_quantity
from app.modules.requests.service import LeaveRequestError, create_leave_request
from app.modules.requests.withdrawal import (
    LeaveRequestPermissionError,
    SupersedeError,
    can_cancel_or_transfer,
    cancel_leave_request,
    create_cancellation_request,
    supersede_original_request,
    withdraw_leave_request,
)
from app.schemas.employee import EmployeeDeactivate
from app.schemas.leave_request import LeaveRequestCreate
from tests.business_day import seeded_business_today
from tests.modules.auth.factories import make_account
from tests.modules.requests.helpers import (
    Ctx,
    delete_default_route,
    give_balance,
    make_ctx,
    make_kind,
    terminate,
)

START = datetime.date(2026, 7, 1)
NEXT = START + datetime.timedelta(days=30)  # вторая заявка: даты не пересекаются (`T-M3-42`)
THIRD = START + datetime.timedelta(days=100)
NOW = datetime.datetime(2026, 12, 16, 9, 0, tzinfo=datetime.UTC)


@pytest.fixture(autouse=True)
def _before_the_leave(monkeypatch) -> None:
    """«Сегодня» - до начала отпуска: отмену начавшегося создаёт только HR (`requirements.md` §13
    п. 60; его тесты - `test_submission_rules.py`)."""
    today = datetime.datetime(2026, 6, 20, 9, 0, tzinfo=datetime.UTC)
    monkeypatch.setattr(business_day, "utcnow", lambda: today)


async def _acc(session, account_id: int) -> Account:
    account = await session.get(Account, account_id)
    assert account is not None
    return account


async def _pending(
    session, ctx: Ctx, kind, *, days: int = 14, start: datetime.date = START
) -> LeaveRequest:
    """Заявка «На согласовании», поданная HR от имени сотрудника (автор - HR)."""
    created = await create_leave_request(
        session,
        LeaveRequestCreate(
            employee_id=ctx.employee_id,
            leave_type_id=kind.id,
            start_date=start,
            end_date=start + datetime.timedelta(days=days - 1),
            confirm_balance_overrun=True,
        ),
        actor=await session.get_one(Account, ctx.hr_account_id),
        now=NOW,
    )
    return created.request


async def _approved(
    session, ctx: Ctx, kind, *, start: datetime.date = START
) -> LeaveRequest:
    request = await _pending(session, ctx, kind, start=start)
    request.status = "approved"  # переход пишет `requests/decision.py`
    await session.flush()
    return request


async def _manager_account(session, ctx: Ctx) -> Account:
    return await make_account(session, employee_id=ctx.manager_id, role="employee")


async def _snapshot(session) -> tuple[int, int, int, list[tuple]]:
    requests = await session.scalar(select(func.count()).select_from(LeaveRequest))
    steps = await session.scalar(select(func.count()).select_from(ApprovalStep))
    journal = await session.scalar(select(func.count()).select_from(LeaveBalanceEntry))
    state = [
        (r.id, r.status, r.withdrawn_by_account_id, r.withdrawn_at)
        for r in (
            await session.execute(
                select(LeaveRequest).order_by(LeaveRequest.id).execution_options(
                    populate_existing=True
                )
            )
        ).scalars()
    ]
    return requests, steps, journal, state


# --- право: сотрудник, чьё отсутствие, и HR (п. 51); руководитель - только свою (`FR-REQ-003/4`)


async def test_the_employee_withdraws_the_request_that_hr_submitted_for_them(db_session) -> None:
    # Главный случай решения заказчика: автор в базе - HR, отзывает сотрудник.
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session)
    request = await _pending(db_session, ctx, kind)
    assert request.created_by_account_id == ctx.hr_account_id
    own = await _acc(db_session, ctx.own_account_id)

    withdrawn = await withdraw_leave_request(db_session, request.id, actor=own, now=NOW)

    assert withdrawn.status == "cancelled"
    assert withdrawn.withdrawn_by_account_id == own.id
    assert withdrawn.withdrawn_at == NOW


async def test_hr_withdraws_the_request_of_an_employee(db_session) -> None:
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session)
    request = await _pending(db_session, ctx, kind)
    other_hr = await make_account(db_session, login="other-hr", role="hr_admin")

    withdrawn = await withdraw_leave_request(db_session, request.id, actor=other_hr, now=NOW)

    assert withdrawn.status == "cancelled"
    assert withdrawn.withdrawn_by_account_id == other_hr.id  # кто нажал, а не автор подачи


@pytest.mark.parametrize("role", ["accountant", "system_admin"])
async def test_other_roles_do_not_withdraw(db_session, role) -> None:
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session)
    request = await _pending(db_session, ctx, kind)
    other = await make_account(db_session, login=f"x-{role}", role=role)

    with pytest.raises(LeaveRequestPermissionError):
        await withdraw_leave_request(db_session, request.id, actor=other)


async def test_the_manager_does_not_withdraw_the_request_of_a_subordinate(db_session) -> None:
    # Его инструмент - отклонить с причиной (`FR-APPR-001`), а не отозвать.
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session)
    request = await _pending(db_session, ctx, kind)
    manager = await _manager_account(db_session, ctx)
    before = await _snapshot(db_session)

    with pytest.raises(LeaveRequestPermissionError):
        await withdraw_leave_request(db_session, request.id, actor=manager)

    assert await _snapshot(db_session) == before


async def test_another_employee_does_not_withdraw(db_session) -> None:
    ctx = await make_ctx(db_session)
    stranger = await make_ctx(db_session)
    kind = await make_kind(db_session)
    request = await _pending(db_session, ctx, kind)

    with pytest.raises(LeaveRequestPermissionError):
        await withdraw_leave_request(
            db_session, request.id, actor=await _acc(db_session, stranger.own_account_id)
        )


async def _submitted_by(session, ctx: Ctx, kind, actor: Account) -> LeaveRequest:
    # руководитель задним числом не подаёт (`requirements.md` §13 п. 58) - дата вперёд
    start = seeded_business_today() + datetime.timedelta(days=30)
    created = await create_leave_request(
        session,
        LeaveRequestCreate(
            employee_id=ctx.employee_id,
            leave_type_id=kind.id,
            start_date=start,
            end_date=start + datetime.timedelta(days=6),
            confirm_balance_overrun=True,
        ),
        actor=actor,
    )
    return created.request


async def test_fr_req_003_4_the_manager_withdraws_the_request_they_submitted(db_session) -> None:
    ctx = await make_ctx(db_session)
    manager = await _manager_account(db_session, ctx)
    request = await _submitted_by(db_session, ctx, await make_kind(db_session), manager)

    withdrawn = await withdraw_leave_request(db_session, request.id, actor=manager, now=NOW)

    assert (withdrawn.status, withdrawn.withdrawn_by_account_id) == ("cancelled", manager.id)


async def test_fr_req_003_4_the_manager_does_not_withdraw_after_the_employee_has_left(
    db_session,
) -> None:
    ctx, elsewhere = await make_ctx(db_session), await make_ctx(db_session)
    manager = await _manager_account(db_session, ctx)
    request = await _submitted_by(db_session, ctx, await make_kind(db_session), manager)
    (await db_session.get_one(Employee, ctx.employee_id)).manager_id = elsewhere.manager_id
    await db_session.flush()
    before = await _snapshot(db_session)

    # прежний уже не вправе, новый эту заявку не подавал
    for actor in (manager, await _manager_account(db_session, elsewhere)):
        for action in (withdraw_leave_request, cancel_leave_request):
            with pytest.raises(LeaveRequestPermissionError):
                await action(db_session, request.id, actor=actor)

    assert await _snapshot(db_session) == before


def test_the_right_to_cancel_does_not_come_from_the_authorship() -> None:
    request = LeaveRequest(employee_id=7, created_by_account_id=99)
    assert can_cancel_or_transfer(Account(role="employee", employee_id=7), request)
    assert can_cancel_or_transfer(Account(role="hr_admin", employee_id=None), request)
    assert not can_cancel_or_transfer(Account(id=99, role="employee", employee_id=8), request)
    assert not can_cancel_or_transfer(Account(role="employee", employee_id=None), request)
    assert not can_cancel_or_transfer(Account(role="system_admin", employee_id=None), request)


# --- отзыв: статус, шаги, резерв -------------------------------------------------------------


async def test_withdrawal_is_possible_after_the_manager_step_is_closed(db_session) -> None:
    # `FR-REQ-003` говорит про статус заявки, а не про шаги маршрута.
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session)
    request = await _pending(db_session, ctx, kind)
    steps = (
        (
            await db_session.execute(
                select(ApprovalStep)
                .where(ApprovalStep.leave_request_id == request.id)
                .order_by(ApprovalStep.step_order)
            )
        )
        .scalars()
        .all()
    )
    assert [s.approver_role for s in steps] == ["manager", "hr_admin"]
    manager = await _manager_account(db_session, ctx)
    steps[0].status = STEP_APPROVED
    steps[0].acted_by_account_id = manager.id
    steps[0].acted_at = NOW + datetime.timedelta(hours=1)
    await db_session.flush()

    withdrawn = await withdraw_leave_request(
        db_session, request.id, actor=await _acc(db_session, ctx.own_account_id), now=NOW
    )

    assert withdrawn.status == "cancelled"
    # шаги не трогаются: закрытый остаётся закрытым, ожидающий - ожидающим
    await db_session.refresh(steps[0])
    await db_session.refresh(steps[1])
    assert (steps[0].status, steps[1].status) == ("approved", "pending")


async def test_withdrawn_columns_are_written_together_with_the_status(db_session) -> None:
    # База требует `withdrawn_*` тогда и только тогда, когда статус `cancelled`
    # (`ck_leave_requests_withdrawn_*`): отзыв, нарушивший это, не прошёл бы `flush`.
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session)
    request = await _pending(db_session, ctx, kind)
    assert (request.withdrawn_by_account_id, request.withdrawn_at) == (None, None)

    await withdraw_leave_request(
        db_session, request.id, actor=await _acc(db_session, ctx.hr_account_id), now=NOW
    )

    row = (
        await db_session.execute(
            select(LeaveRequest)
            .where(LeaveRequest.id == request.id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    assert (row.status, row.withdrawn_by_account_id, row.withdrawn_at) == (
        "cancelled",
        ctx.hr_account_id,
        NOW,
    )


async def test_the_withdrawn_request_stops_holding_days(db_session) -> None:
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session)
    await give_balance(db_session, ctx, kind, 28)
    request = await _pending(db_session, ctx, kind)
    assert await reserved_quantity(db_session, ctx.employee_id, kind.id) == Decimal(14)

    await withdraw_leave_request(
        db_session, request.id, actor=await _acc(db_session, ctx.own_account_id)
    )

    assert await reserved_quantity(db_session, ctx.employee_id, kind.id) == Decimal(0)


@pytest.mark.parametrize("status", ["approved", "rejected", "superseded"])
async def test_only_a_pending_request_is_withdrawn(db_session, status) -> None:
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session)
    request = await _pending(db_session, ctx, kind)
    request.status = status
    await db_session.flush()
    before = await _snapshot(db_session)

    with pytest.raises(LeaveRequestError, match="На согласовании"):
        await withdraw_leave_request(
            db_session, request.id, actor=await _acc(db_session, ctx.own_account_id)
        )

    assert await _snapshot(db_session) == before


@pytest.mark.parametrize(
    ("action", "status"),
    [(withdraw_leave_request, "approved"), (create_cancellation_request, "pending")],
    ids=["withdraw", "cancel"],
)
async def test_a_stranger_learns_nothing_about_the_status_of_the_request(
    db_session, action, status
) -> None:
    # Право проверяется ДО статуса: статус здесь для действия негодный, а отказ - по праву.
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session)
    request = await _pending(db_session, ctx, kind)
    request.status = status
    await db_session.flush()
    stranger = await make_ctx(db_session)

    with pytest.raises(LeaveRequestPermissionError):
        await action(
            db_session, request.id, actor=await _acc(db_session, stranger.own_account_id)
        )


async def test_a_withdrawn_request_is_not_withdrawn_twice(db_session) -> None:
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session)
    request = await _pending(db_session, ctx, kind)
    own = await _acc(db_session, ctx.own_account_id)
    await withdraw_leave_request(db_session, request.id, actor=own, now=NOW)
    before = await _snapshot(db_session)

    with pytest.raises(LeaveRequestError):
        await withdraw_leave_request(db_session, request.id, actor=own)

    assert await _snapshot(db_session) == before


async def test_a_missing_request_is_a_refusal(db_session) -> None:
    ctx = await make_ctx(db_session)
    with pytest.raises(LeaveRequestError, match="не найдена"):
        await withdraw_leave_request(
            db_session, 987654321, actor=await _acc(db_session, ctx.hr_account_id)
        )


async def test_the_request_of_a_terminated_employee_may_be_withdrawn(db_session) -> None:
    # Отзыв ничего не подаёт; запрет оставил бы заявку «На согласовании» навсегда.
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session)
    request = await _pending(db_session, ctx, kind)
    await terminate(db_session, ctx.employee_id)

    withdrawn = await withdraw_leave_request(
        db_session, request.id, actor=await _acc(db_session, ctx.hr_account_id), now=NOW
    )

    assert withdrawn.status == "cancelled"


# --- отмена согласованной: новая связанная заявка ---------------------------------------------


async def test_cancelling_an_approved_request_creates_a_linked_request_with_steps(
    db_session,
) -> None:
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session)
    original = await _approved(db_session, ctx, kind)
    own = await _acc(db_session, ctx.own_account_id)

    created = await create_cancellation_request(db_session, original.id, actor=own, now=NOW)

    cancellation = created.request
    assert cancellation.id != original.id
    assert (cancellation.related_kind, cancellation.related_request_id) == (
        "cancellation",
        original.id,
    )
    assert cancellation.status == "pending"
    assert cancellation.created_by_account_id == own.id
    # ПЕРИОД и КОЛИЧЕСТВО исходной, остальное пусто
    assert (cancellation.employee_id, cancellation.leave_type_id) == (
        original.employee_id,
        original.leave_type_id,
    )
    assert (cancellation.start_date, cancellation.end_date) == (
        original.start_date,
        original.end_date,
    )
    assert cancellation.quantity == original.quantity
    assert cancellation.basis is None and cancellation.document_number is None
    assert cancellation.balance_overrun_confirmed is False
    # маршрут заново: шаги руководителя и HR, первый назначен
    assert [s.approver_role for s in created.steps] == ["manager", "hr_admin"]
    assert created.steps[0].assigned_at == NOW and created.steps[1].assigned_at is None
    rows = await db_session.scalar(
        select(func.count()).select_from(ApprovalStep).where(
            ApprovalStep.leave_request_id == cancellation.id
        )
    )
    assert rows == 2


async def test_cancelling_does_not_touch_the_original_request(db_session) -> None:
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session)
    original = await _approved(db_session, ctx, kind)
    steps_before = await db_session.scalar(
        select(func.count()).select_from(ApprovalStep).where(
            ApprovalStep.leave_request_id == original.id
        )
    )

    await create_cancellation_request(
        db_session, original.id, actor=await _acc(db_session, ctx.hr_account_id), now=NOW
    )

    await db_session.refresh(original)
    assert original.status == "approved"
    assert (original.withdrawn_by_account_id, original.withdrawn_at) == (None, None)
    assert original.related_request_id is None and original.related_kind is None
    assert (
        await db_session.scalar(
            select(func.count()).select_from(ApprovalStep).where(
                ApprovalStep.leave_request_id == original.id
            )
        )
        == steps_before
    )


async def test_the_employee_and_hr_may_initiate_the_cancellation_the_manager_may_not(
    db_session,
) -> None:
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session)
    original = await _approved(db_session, ctx, kind)
    manager = await _manager_account(db_session, ctx)
    before = await _snapshot(db_session)

    with pytest.raises(LeaveRequestPermissionError):
        await create_cancellation_request(db_session, original.id, actor=manager)
    assert await _snapshot(db_session) == before

    hr_created = await create_cancellation_request(
        db_session, original.id, actor=await _acc(db_session, ctx.hr_account_id)
    )
    assert hr_created.request.created_by_account_id == ctx.hr_account_id


@pytest.mark.parametrize("status", ["pending", "rejected", "cancelled", "superseded"])
async def test_only_an_approved_request_is_cancelled_through_a_request(db_session, status) -> None:
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session)
    request = await _pending(db_session, ctx, kind)
    if status == "cancelled":
        await withdraw_leave_request(
            db_session, request.id, actor=await _acc(db_session, ctx.hr_account_id), now=NOW
        )
    else:
        request.status = status
        await db_session.flush()
    before = await _snapshot(db_session)

    with pytest.raises(LeaveRequestError, match="согласованную"):
        await create_cancellation_request(
            db_session, request.id, actor=await _acc(db_session, ctx.own_account_id)
        )

    assert await _snapshot(db_session) == before


async def test_an_approved_cancellation_is_not_an_absence_and_cannot_be_cancelled(
    db_session,
) -> None:
    # Согласованная заявка на отмену имеет статус `approved`, но отсутствием не является
    # (`FR-REQ-003`, `requirements.md` v1.56): отмена отмены - отказ без следа.
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session)
    original = await _approved(db_session, ctx, kind)
    hr = await _acc(db_session, ctx.hr_account_id)
    cancellation = (await create_cancellation_request(db_session, original.id, actor=hr)).request
    cancellation.status = "approved"
    await db_session.flush()
    await supersede_original_request(db_session, cancellation)
    before = await _snapshot(db_session)

    with pytest.raises(LeaveRequestError, match="не отсутствие"):
        await create_cancellation_request(db_session, cancellation.id, actor=hr)

    assert await _snapshot(db_session) == before


async def test_a_second_cancellation_while_the_first_is_pending_is_refused(db_session) -> None:
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session)
    original = await _approved(db_session, ctx, kind)
    own = await _acc(db_session, ctx.own_account_id)
    await create_cancellation_request(db_session, original.id, actor=own)
    before = await _snapshot(db_session)

    with pytest.raises(LeaveRequestError, match="уже есть связанная"):
        await create_cancellation_request(db_session, original.id, actor=own)

    assert await _snapshot(db_session) == before


async def test_a_pending_transfer_also_blocks_the_cancellation(db_session) -> None:
    # Два согласования, меняющие одну исходную, дали бы двойное замещение (`plan.md` §4 v1.47).
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session)
    original = await _approved(db_session, ctx, kind)
    other = await _pending(db_session, ctx, kind, start=NEXT)
    other.related_request_id = original.id
    other.related_kind = "transfer"
    await db_session.flush()

    with pytest.raises(LeaveRequestError, match="уже есть связанная"):
        await create_cancellation_request(
            db_session, original.id, actor=await _acc(db_session, ctx.own_account_id)
        )


@pytest.mark.parametrize("closing", ["withdrawn", "rejected"])
async def test_a_closed_cancellation_does_not_block_a_new_one(db_session, closing) -> None:
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session)
    original = await _approved(db_session, ctx, kind)
    own = await _acc(db_session, ctx.own_account_id)
    first = (await create_cancellation_request(db_session, original.id, actor=own)).request
    if closing == "withdrawn":
        await withdraw_leave_request(db_session, first.id, actor=own, now=NOW)
    else:
        first.status = "rejected"
        await db_session.flush()

    second = await create_cancellation_request(db_session, original.id, actor=own)

    assert second.request.id != first.id and second.request.status == "pending"
    await db_session.refresh(original)
    assert original.status == "approved"  # отзыв или отказ по отмене исходную не трогает


@pytest.mark.parametrize("who", ["employee", "hr"])
async def test_the_cancellation_of_a_terminated_employee_request_is_allowed(
    db_session, who
) -> None:
    # Решение заказчика (раздел 13 п. 52): блокировка подачи (`FR-EMP-004/1`) заявку на отмену не
    # закрывает - отмена закрывает обязательство, а не создаёт отсутствие. Право - по п. 51, без
    # отдельного условия по роли для уволенного.
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session)
    original = await _approved(db_session, ctx, kind)
    await terminate(db_session, ctx.employee_id)
    actor = await _acc(db_session, ctx.own_account_id if who == "employee" else ctx.hr_account_id)

    created = await create_cancellation_request(db_session, original.id, actor=actor, now=NOW)

    assert created.request.status == "pending"
    assert created.request.related_kind == "cancellation"
    assert created.request.related_request_id == original.id
    assert [s.approver_role for s in created.steps] == ["hr_admin"]  # п. 53, раздел ниже


async def test_a_new_request_for_a_terminated_employee_stays_refused_after_a_cancellation(
    db_session,
) -> None:
    # Негативный контроль: исключение для отмены не протекает в подачу (`FR-EMP-004/1`).
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session)
    original = await _approved(db_session, ctx, kind)
    await terminate(db_session, ctx.employee_id)
    await create_cancellation_request(
        db_session, original.id, actor=await _acc(db_session, ctx.hr_account_id), now=NOW
    )
    before = await _snapshot(db_session)

    with pytest.raises(LeaveRequestError, match="уволен"):
        await _pending(db_session, ctx, kind)

    assert await _snapshot(db_session) == before


# --- маршрут отмены по уволенному: только HR (п. 53, `FR-APPR-001`) ---------------------------


async def _deactivate(session, ctx: Ctx, employee_id: int) -> None:
    """Настоящая деактивация (`FR-EMP-004`), а не правка статуса: она же проверяет, что у
    увольняемого руководителя не осталось активных подчинённых."""
    await deactivate_employee(
        session,
        employee_id,
        EmployeeDeactivate(termination_date=datetime.date(2026, 6, 1)),
        actor=await _acc(session, ctx.hr_account_id),
    )


async def _cancellation_steps(session, ctx: Ctx, original: LeaveRequest) -> list[ApprovalStep]:
    created = await create_cancellation_request(
        session, original.id, actor=await _acc(session, ctx.hr_account_id), now=NOW
    )
    return list(
        (
            await session.execute(
                select(ApprovalStep)
                .where(ApprovalStep.leave_request_id == created.request.id)
                .order_by(ApprovalStep.step_order)
            )
        ).scalars()
    )


def _shape(steps: list[ApprovalStep]) -> list[tuple]:
    return [(s.step_order, s.approver_role, s.approver_employee_id, s.assigned_at) for s in steps]


async def test_the_cancellation_of_an_employee_whose_manager_was_terminated_too_goes_to_hr_only(
    db_session,
) -> None:
    # Сценарий проверки PR #214: уволен E, следом его руководитель M (вышестоящего у M нет,
    # активных подчинённых после E не осталось - деактивация пропускает). Шаг `manager` у M
    # закрыть некому, поэтому его нет: один шаг HR, первый и назначенный.
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session)
    original = await _approved(db_session, ctx, kind)
    await _manager_account(db_session, ctx)
    await _deactivate(db_session, ctx, ctx.employee_id)
    await _deactivate(db_session, ctx, ctx.manager_id)

    steps = await _cancellation_steps(db_session, ctx, original)

    assert _shape(steps) == [(1, "hr_admin", None, NOW)]


async def test_the_cancellation_of_a_terminated_employee_goes_to_hr_only_while_the_manager_works(
    db_session,
) -> None:
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session)
    original = await _approved(db_session, ctx, kind)
    await _deactivate(db_session, ctx, ctx.employee_id)

    steps = await _cancellation_steps(db_session, ctx, original)

    assert _shape(steps) == [(1, "hr_admin", None, NOW)]


async def test_the_cancellation_of_a_working_employee_keeps_the_manager_step(db_session) -> None:
    # Негативный контроль: исключение п. 53 не задевает работающего сотрудника.
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session)
    original = await _approved(db_session, ctx, kind)

    steps = await _cancellation_steps(db_session, ctx, original)

    assert _shape(steps) == [(1, "manager", ctx.manager_id, NOW), (2, "hr_admin", None, None)]


async def test_a_cancellation_created_before_the_termination_is_withdrawn_and_recreated_for_hr(
    db_session,
) -> None:
    # ГРАНИЦА п. 53: правило действует при создании шагов. Отмена, созданная до увольнения,
    # сохраняет шаг руководителя; выход - HR отзывает её и создаёт заново.
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session)
    original = await _approved(db_session, ctx, kind)
    hr = await _acc(db_session, ctx.hr_account_id)
    early = await create_cancellation_request(db_session, original.id, actor=hr, now=NOW)
    await _manager_account(db_session, ctx)
    await _deactivate(db_session, ctx, ctx.employee_id)
    await _deactivate(db_session, ctx, ctx.manager_id)
    assert [s.approver_role for s in early.steps] == ["manager", "hr_admin"]  # не пересозданы

    await withdraw_leave_request(db_session, early.request.id, actor=hr, now=NOW)
    steps = await _cancellation_steps(db_session, ctx, original)

    assert _shape(steps) == [(1, "hr_admin", None, NOW)]


async def test_a_route_failure_leaves_no_cancellation_and_no_steps(db_session) -> None:
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session)
    original = await _approved(db_session, ctx, kind)
    await delete_default_route(db_session)
    before = await _snapshot(db_session)

    with pytest.raises(ApprovalRouteNotFoundError):
        await create_cancellation_request(
            db_session, original.id, actor=await _acc(db_session, ctx.hr_account_id)
        )

    assert await _snapshot(db_session) == before


async def test_a_refusal_leaves_no_trace_among_seeded_events(db_session) -> None:
    # Засеянные события журнала и чужие заявки: счётчики и состояние строк не меняются ни одним
    # отказом (право, статус, повтор, уволенный).
    ctx = await make_ctx(db_session)
    other = await make_ctx(db_session)
    kind = await make_kind(db_session)
    await give_balance(db_session, ctx, kind, 56)
    await give_balance(db_session, other, kind, 56)
    pending = await _pending(db_session, ctx, kind)
    approved = await _approved(db_session, other, kind)
    manager = await _manager_account(db_session, ctx)
    hr = await _acc(db_session, ctx.hr_account_id)
    await create_cancellation_request(db_session, approved.id, actor=hr)
    before = await _snapshot(db_session)
    assert before[2] >= 2  # журнал засеян

    attempts = [
        withdraw_leave_request(db_session, pending.id, actor=manager),
        withdraw_leave_request(db_session, approved.id, actor=hr),
        create_cancellation_request(db_session, pending.id, actor=hr),
        create_cancellation_request(db_session, approved.id, actor=hr),
        create_cancellation_request(db_session, approved.id, actor=manager),
        withdraw_leave_request(db_session, 987654321, actor=hr),
    ]
    for attempt in attempts:
        with pytest.raises((LeaveRequestError, LeaveRequestPermissionError)):
            await attempt

    assert await _snapshot(db_session) == before


# --- approved -> superseded при согласовании связанной ----------------------------------------


async def test_approving_the_cancellation_supersedes_the_original(db_session) -> None:
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session)
    original = await _approved(db_session, ctx, kind)
    cancellation = (
        await create_cancellation_request(
            db_session, original.id, actor=await _acc(db_session, ctx.own_account_id)
        )
    ).request
    cancellation.status = "approved"  # `T-M3-22`: pending -> approved связанной
    await db_session.flush()

    superseded = await supersede_original_request(db_session, cancellation)

    assert superseded.id == original.id and superseded.status == "superseded"
    await db_session.refresh(original)
    assert original.status == "superseded"
    assert cancellation.status == "approved"  # сама связанная остаётся согласованной
    # возврат дней пишет согласование (`decision.py`), здесь журнал не пишется
    entries = await db_session.scalar(
        select(func.count()).select_from(LeaveBalanceEntry).where(
            LeaveBalanceEntry.entry_type == "usage_reversal"
        )
    )
    assert entries == 0


async def test_supersede_refuses_a_cancellation_that_is_not_approved(db_session) -> None:
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session)
    original = await _approved(db_session, ctx, kind)
    cancellation = (
        await create_cancellation_request(
            db_session, original.id, actor=await _acc(db_session, ctx.own_account_id)
        )
    ).request

    with pytest.raises(SupersedeError):
        await supersede_original_request(db_session, cancellation)

    await db_session.refresh(original)
    assert original.status == "approved"


@pytest.mark.parametrize("related_kind", ["cancellation", "transfer"])
async def test_supersede_replaces_the_original_for_the_kinds_with_a_rule(
    db_session, related_kind
) -> None:
    # Перенос вернулся в перечень с `T-M3-08`; полный путь через сервис переноса -
    # `test_transfer_request.py`.
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session)
    original = await _approved(db_session, ctx, kind)
    related = await _approved(db_session, ctx, kind, start=NEXT)
    related.related_request_id = original.id
    related.related_kind = related_kind
    await db_session.flush()

    await supersede_original_request(db_session, related)

    await db_session.refresh(original)
    assert (original.status, related.status) == ("superseded", "approved")


async def test_supersede_refuses_a_request_without_a_link_and_the_kinds_without_a_rule(
    db_session,
) -> None:
    # Замещают исходную отмена и перенос; продление решает `T-M3-11`.
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session)
    plain = await _approved(db_session, ctx, kind)
    with pytest.raises(SupersedeError, match="не связанная"):
        await supersede_original_request(db_session, plain)

    original = await _approved(db_session, ctx, kind, start=NEXT)
    related = await _approved(db_session, ctx, kind, start=THIRD)
    related.related_request_id = original.id
    related.related_kind = "extension"
    await db_session.flush()
    with pytest.raises(SupersedeError) as excinfo:
        await supersede_original_request(db_session, related)
    assert "T-M3-11" in str(excinfo.value) and "T-M3-08" not in str(excinfo.value)
    await db_session.refresh(original)
    assert original.status == "approved"


async def test_supersede_rereads_the_related_request_instead_of_trusting_the_object(
    db_session,
) -> None:
    # Находка 1а ревью PR #214: объект со статусом `approved`, которого нет в базе (вызывающий не
    # обновил и не заблокировал строку), - громкий отказ, а не замещение по устаревшему статусу.
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session)
    original = await _approved(db_session, ctx, kind)
    cancellation = (
        await create_cancellation_request(
            db_session, original.id, actor=await _acc(db_session, ctx.own_account_id)
        )
    ).request
    stale = LeaveRequest(
        id=cancellation.id,
        employee_id=cancellation.employee_id,
        related_request_id=original.id,
        related_kind="cancellation",
        status="approved",  # в базе - `pending`
    )

    with pytest.raises(SupersedeError, match="согласования связанной"):
        await supersede_original_request(db_session, stale)

    await db_session.refresh(original)
    assert original.status == "approved"


async def test_supersede_refuses_an_original_that_is_no_longer_approved(db_session) -> None:
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session)
    original = await _approved(db_session, ctx, kind)
    cancellation = (
        await create_cancellation_request(
            db_session, original.id, actor=await _acc(db_session, ctx.own_account_id)
        )
    ).request
    cancellation.status = "approved"
    original.status = "superseded"
    await db_session.flush()

    with pytest.raises(SupersedeError, match="не согласована"):
        await supersede_original_request(db_session, cancellation)


# --- резерв: отмена дни не удерживает ---------------------------------------------------------


async def test_a_pending_cancellation_is_not_in_the_reserve_and_does_not_make_it_refuse(
    db_session,
) -> None:
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session)
    await give_balance(db_session, ctx, kind, 28)
    original = await _approved(db_session, ctx, kind)
    other = await _pending(db_session, ctx, kind, days=7, start=NEXT)  # обычная заявка держит 7
    cancellation = (
        await create_cancellation_request(
            db_session, original.id, actor=await _acc(db_session, ctx.own_account_id)
        )
    ).request
    assert cancellation.status == "pending" and cancellation.quantity == Decimal(14)

    assert await reserved_quantity(db_session, ctx.employee_id, kind.id) == other.quantity
    # и подача новой заявки проходит проверку остатка, не упираясь в отказ резерва
    created = await create_leave_request(
        db_session,
        LeaveRequestCreate(
            employee_id=ctx.employee_id,
            leave_type_id=kind.id,
            start_date=datetime.date(2026, 9, 1),
            end_date=datetime.date(2026, 9, 3),
        ),
        actor=await db_session.get_one(Account, ctx.hr_account_id),
    )
    assert created.request.balance_overrun_confirmed is False


# --- циклы: связь задаётся только при создании ------------------------------------------------


def test_no_function_of_the_requests_module_assigns_the_link_columns() -> None:
    """Условие `T-M3-01`: `related_request_id`/`related_kind` не обновляются ни одним путём
    сервиса. Проверка по AST модулей `app/modules/requests/`: присваивание атрибуту и
    `update(...).values(...)` с этими именами. ГРАНИЦА: смотрит только этот пакет; другой модуль,
    обновляющий столбцы, он не увидит (на момент записи таких нет: `grep` в отметке задачи)."""
    package = Path(__file__).resolve().parents[3] / "app" / "modules" / "requests"
    names = {"related_request_id", "related_kind"}
    offenders: list[str] = []
    for path in sorted(package.glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Assign | ast.AugAssign | ast.AnnAssign):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for target in targets:
                    if isinstance(target, ast.Attribute) and target.attr in names:
                        offenders.append(f"{path.name}:{node.lineno}")
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "values"
                and any(k.arg in names for k in node.keywords)
            ):
                offenders.append(f"{path.name}:{node.lineno}")
    assert offenders == []
