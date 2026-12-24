"""Правила подачи, которые проверяет СЕРВИС (T-M3-21): кто за кого подаёт (раздел 7 требований),
дата начала (`requirements.md` §13 п. 58), типы и поля отказов, развилка `/cancel`. Правила -
`plan.md` §4 v1.53. То же через HTTP (коды, префиксы, тела) - `test_leave_request_endpoints.py`.

«Сегодня» задано подменой `utcnow` у бизнес-дня. Вид по умолчанию - `unpaid`: считаются все дни,
остаток не ведётся, календарь не нужен.
"""

from __future__ import annotations

import datetime
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from app.models.account import Account
from app.models.approval_step import ApprovalStep
from app.models.employee import Employee
from app.models.leave_request import LeaveRequest
from app.modules.business_rules import business_day
from app.modules.calendar.day_count import ProductionCalendarNotLoadedError
from app.modules.requests.service import (
    BalanceOverrunNotConfirmedError,
    LeaveRequestError,
    LeaveRequestNotFoundError,
    LeaveRequestPermissionError,
    LeaveRequestStateError,
    create_leave_request,
)
from app.modules.requests.transfer import create_transfer_request
from app.modules.requests.withdrawal import cancel_leave_request
from app.schemas.leave_request import LeaveRequestCreate, LeaveTransferCreate
from tests.modules.auth.factories import make_account, make_employee
from tests.modules.requests.helpers import (
    Ctx,
    delete_default_route,
    kind_by_code,
    load_calendar,
    make_ctx,
    terminate,
)

D = datetime.date
DAY = datetime.timedelta(days=1)
TODAY = D(2026, 12, 23)
NOW = datetime.datetime(2026, 12, 23, 9, 0, tzinfo=datetime.UTC)


@pytest.fixture(autouse=True)
def _today(monkeypatch) -> None:
    monkeypatch.setattr(business_day, "utcnow", lambda: NOW)


async def _submit(session, ctx: Ctx, actor: Account, *, code="unpaid", start=TODAY, **extra):
    kind = await kind_by_code(session, code)
    if not {"end_date", "quantity"} & extra.keys():
        extra["end_date"] = start + 6 * DAY
    return await create_leave_request(
        session,
        LeaveRequestCreate(
            employee_id=ctx.employee_id, leave_type_id=kind.id, start_date=start, **extra
        ),
        actor=actor,
    )


async def _hr(session, ctx: Ctx) -> Account:
    return await session.get_one(Account, ctx.hr_account_id)


async def _own(session, ctx: Ctx) -> Account:
    return await session.get_one(Account, ctx.own_account_id)


async def _manager(session, ctx: Ctx) -> Account:
    return await make_account(session, employee_id=ctx.manager_id, auth_type="ldap")


async def _rows(session) -> tuple[int, int]:
    return (
        await session.scalar(select(func.count()).select_from(LeaveRequest)),
        await session.scalar(select(func.count()).select_from(ApprovalStep)),
    )


async def _refused(session, ctx, actor, *, error=LeaveRequestError, fields=None, match, **extra):
    """Отказ не оставляет ни заявки, ни шагов; `error` - тип ТОЧНО, `fields` - имена полей."""
    before = await _rows(session)
    with pytest.raises(error, match=match) as excinfo:
        await _submit(session, ctx, actor, **extra)
    assert type(excinfo.value) is error
    if fields is not None:
        assert [field for field, _ in excinfo.value.problems] == fields
    assert await _rows(session) == before


# --- право подачи ---------------------------------------------------------------------------------


async def test_the_whole_chain_above_may_submit_and_the_colleague_may_not(db_session) -> None:
    ctx = await make_ctx(db_session)
    top = await make_employee(db_session, email="sr-top@company.local")
    (await db_session.get_one(Employee, ctx.manager_id)).manager_id = top.id
    colleague = await make_employee(
        db_session, email="sr-peer@company.local", manager_id=ctx.manager_id
    )
    await db_session.flush()

    for employee_id, start in ((ctx.manager_id, TODAY), (top.id, TODAY + 7 * DAY)):
        actor = await make_account(db_session, employee_id=employee_id, auth_type="ldap")
        created = await _submit(db_session, ctx, actor, start=start)
        assert created.request.created_by_account_id == actor.id

    peer = await make_account(db_session, employee_id=colleague.id, auth_type="ldap")
    await _refused(
        db_session, ctx, peer, error=LeaveRequestPermissionError, match="за себя, руководителю"
    )


@pytest.mark.parametrize("role", ["accountant", "system_admin"])
async def test_the_role_itself_gives_no_right_but_the_team_does(db_session, role) -> None:
    # Руководитель - не роль, а наличие подчинённых (`plan.md` §5.1): главный бухгалтер подаёт за
    # свою команду, но не за чужого сотрудника, которого видит по роли.
    ctx = await make_ctx(db_session)
    other = await make_ctx(db_session)
    actor = await make_account(
        db_session, employee_id=ctx.manager_id, role=role, auth_type="ldap"
    )

    assert (await _submit(db_session, ctx, actor)).request.id
    await _refused(
        db_session, other, actor, error=LeaveRequestPermissionError, match="за свою команду"
    )


async def test_the_right_is_checked_before_the_state_and_the_dates(db_session) -> None:
    ctx = await make_ctx(db_session)
    stranger = await _own(db_session, await make_ctx(db_session))
    await terminate(db_session, ctx.employee_id)

    await _refused(
        db_session,
        ctx,
        stranger,
        error=LeaveRequestPermissionError,
        match="Подать",
        start=D(1900, 1, 1),
    )
    # право есть: состояние называется раньше даты
    await _refused(
        db_session,
        ctx,
        await _hr(db_session, ctx),
        error=LeaveRequestStateError,
        match="уволен",
        start=D(1900, 1, 1),
    )


async def test_a_missing_employee_is_its_own_type(db_session) -> None:
    ctx = await make_ctx(db_session)
    nobody = Ctx(987654321, ctx.manager_id, ctx.hr_account_id, ctx.own_account_id)
    await _refused(
        db_session,
        nobody,
        await _own(db_session, ctx),
        error=LeaveRequestNotFoundError,
        match="Сотрудник не найден",
    )


# --- дата начала (п. 58) --------------------------------------------------------------------------


async def test_no_one_submits_before_the_hire_date(db_session) -> None:
    ctx = await make_ctx(db_session)
    hired = TODAY - 30 * DAY
    (await db_session.get_one(Employee, ctx.employee_id)).hire_date = hired
    await db_session.flush()
    hr = await _hr(db_session, ctx)

    for code in ("unpaid", "sick"):
        await _refused(
            db_session,
            ctx,
            hr,
            code=code,
            start=hired - DAY,
            fields=["start_date"],
            match=r"раньше даты приёма сотрудника \(23\.11\.2026\)",
        )
        assert (await _submit(db_session, ctx, hr, code=code, start=hired)).request.id


async def test_only_hr_submits_for_yesterday(db_session) -> None:
    ctx = await make_ctx(db_session)
    yesterday = TODAY - DAY
    own, manager = await _own(db_session, ctx), await _manager(db_session, ctx)

    for actor, today_or_later in ((own, TODAY), (manager, TODAY + 7 * DAY)):
        await _refused(
            db_session,
            ctx,
            actor,
            start=yesterday,
            fields=["start_date"],
            match="раньше сегодняшнего дня",
        )
        assert (await _submit(db_session, ctx, actor, start=today_or_later)).request.id
    hr = await _hr(db_session, ctx)
    # Один день: сегодняшний уже занят заявкой сотрудника (`T-M3-42`).
    created = await _submit(db_session, ctx, hr, start=yesterday, end_date=yesterday)
    assert created.request.start_date == yesterday


async def test_a_sick_leave_is_submitted_for_yesterday_by_anyone_who_may_submit(
    db_session,
) -> None:
    ctx = await make_ctx(db_session)
    starts = {TODAY - 5 * DAY: await _own(db_session, ctx)}
    starts[TODAY - 12 * DAY] = await _manager(db_session, ctx)
    for start, actor in starts.items():
        created = await _submit(db_session, ctx, actor, code="sick", start=start)
        assert created.request.start_date == start


async def test_the_border_is_the_business_day_not_the_utc_day(db_session, monkeypatch) -> None:
    # 22:00 UTC 23.12 - в Москве уже 24.12: заявка с 23.12 подана задним числом.
    moment = datetime.datetime(2026, 12, 23, 22, 0, tzinfo=datetime.UTC)
    monkeypatch.setattr(business_day, "utcnow", lambda: moment)
    ctx = await make_ctx(db_session)
    own = await _own(db_session, ctx)
    await _refused(db_session, ctx, own, start=TODAY, match="раньше сегодняшнего дня")
    assert (await _submit(db_session, ctx, own, start=TODAY + DAY)).request.id


async def test_an_employee_hired_in_the_future_gets_a_clear_answer(db_session) -> None:
    ctx = await make_ctx(db_session)
    await load_calendar(db_session)
    (await db_session.get_one(Employee, ctx.employee_id)).hire_date = D(2027, 4, 1)
    await db_session.flush()
    hr = await _hr(db_session, ctx)

    with pytest.raises(BalanceOverrunNotConfirmedError) as excinfo:
        await _submit(db_session, ctx, hr, code="annual_paid", start=D(2027, 6, 1))
    assert (excinfo.value.requested, excinfo.value.available) == (Decimal(7), Decimal(0))
    await _refused(
        db_session, ctx, hr, code="annual_paid", start=D(2027, 3, 31), match="даты приёма"
    )


async def test_a_transfer_does_not_move_a_leave_before_the_hire_date(db_session) -> None:
    ctx = await make_ctx(db_session)
    hr = await _hr(db_session, ctx)
    (await db_session.get_one(Employee, ctx.employee_id)).hire_date = D(2027, 4, 1)
    original = (await _submit(db_session, ctx, hr, start=D(2027, 6, 1))).request
    original.status = "approved"
    await db_session.flush()
    before = await _rows(db_session)

    with pytest.raises(LeaveRequestError, match="раньше даты приёма") as excinfo:
        await create_transfer_request(
            db_session,
            original.id,
            LeaveTransferCreate(start_date=D(2027, 3, 31), quantity=7),
            actor=hr,
        )
    assert excinfo.value.problems[0][0] == "start_date"
    assert await _rows(db_session) == before


# --- поля отказов ---------------------------------------------------------------------------------


async def test_a_period_longer_than_the_column_holds_is_a_refusal_not_a_database_error(
    db_session,
) -> None:
    ctx = await make_ctx(db_session)
    hr = await _hr(db_session, ctx)
    longest = TODAY + 99_998 * DAY  # 99 999 дней - последнее, что вмещает Numeric(7,2)
    await _refused(
        db_session, ctx, hr, end_date=longest + DAY, fields=["end_date"], match="слишком длинный"
    )
    created = await _submit(db_session, ctx, hr, end_date=longest)
    assert created.request.quantity == Decimal(99_999)


@pytest.mark.parametrize(
    ("code", "extra", "fields"),
    [
        ("unpaid", {"end_date": TODAY - DAY}, ["end_date"]),
        ("unpaid", {"quantity": 0}, ["quantity"]),
        ("unpaid", {"quantity": 1, "end_date": TODAY}, ["quantity"]),
        ("unpaid", {"quantity": None}, ["end_date"]),
        ("time_off_hours", {"basis": "personal", "quantity": None}, ["end_date", "quantity"]),
        # несколько независимых нарушений - один отказ (`PR #216 review`, S3)
        (
            "unpaid",
            {"start": D(2019, 12, 31), "end_date": D(2019, 12, 1)},
            ["start_date", "end_date"],
        ),
        (
            "business_trip",
            {"start": D(2019, 12, 31), "quantity": 0},
            ["start_date", "trip_destination", "trip_purpose", "quantity"],
        ),
        (
            "time_off",
            {"document_number": "1", "quantity": Decimal("1.5"), "end_date": TODAY - DAY},
            ["basis", "document_number", "end_date", "quantity"],
        ),
        ("time_off", {}, ["basis"]),
        ("unpaid", {"basis": "personal", "worked_date": TODAY}, ["basis", "worked_date"]),
        ("business_trip", {}, ["trip_destination", "trip_purpose"]),
        ("business_trip", {"trip_purpose": "\x00", "trip_destination": "x"}, ["trip_purpose"]),
        ("unpaid", {"trip_destination": "Тверь"}, ["trip_destination"]),
        (
            "unpaid",
            {"document_number": "1", "document_date_to": TODAY},
            ["document_number", "document_date_to"],
        ),
        ("sick", {"document_date_from": TODAY, "document_date_to": TODAY - DAY},
         ["document_date_to"]),
    ],
)
async def test_an_input_refusal_names_every_field(db_session, code, extra, fields) -> None:
    ctx = await make_ctx(db_session)
    await _refused(
        db_session, ctx, await _hr(db_session, ctx), code=code, fields=fields, match=".", **extra
    )


async def test_a_transfer_refusal_names_both_fields(db_session) -> None:
    ctx = await make_ctx(db_session)
    hr = await _hr(db_session, ctx)
    request = await _approved_on(db_session, ctx, TODAY + 30 * DAY)  # 7 дней
    before = await _rows(db_session)
    past = TODAY - DAY

    for extra, fields in (
        ({"end_date": past - DAY}, ["start_date", "end_date"]),
        ({"quantity": 0}, ["start_date", "quantity"]),
        ({"quantity": 8}, ["start_date", "quantity"]),
    ):
        with pytest.raises(LeaveRequestError) as excinfo:
            await create_transfer_request(
                db_session, request.id, LeaveTransferCreate(start_date=past, **extra), actor=hr
            )
        assert [field for field, _ in excinfo.value.problems] == fields
    assert await _rows(db_session) == before


async def test_the_calendar_and_the_route_are_not_reached_with_a_wrong_input(db_session) -> None:
    # календарь не загружен и маршрута нет: при чистом вводе отказали бы они
    ctx = await make_ctx(db_session)
    own = await _own(db_session, ctx)
    await delete_default_route(db_session)
    await _refused(
        db_session,
        ctx,
        own,
        code="annual_paid",
        start=TODAY - DAY,
        fields=["start_date"],
        match="задним числом",
    )
    with pytest.raises(ProductionCalendarNotLoadedError):
        await _submit(db_session, ctx, own, code="annual_paid")


async def test_an_unknown_and_an_inactive_kind_are_refused_on_the_field(db_session) -> None:
    ctx = await make_ctx(db_session)
    hr = await _hr(db_session, ctx)
    (await kind_by_code(db_session, "unpaid")).is_active = False
    await db_session.flush()
    await _refused(db_session, ctx, hr, fields=["leave_type_id"], match="выведен из обращения")
    payload = LeaveRequestCreate(
        employee_id=ctx.employee_id, leave_type_id=987654321, start_date=TODAY, end_date=TODAY
    )
    with pytest.raises(LeaveRequestError, match="не найден") as excinfo:
        await create_leave_request(db_session, payload, actor=hr)
    assert type(excinfo.value) is LeaveRequestError
    assert excinfo.value.problems[0][0] == "leave_type_id"


# --- /cancel: одно действие, развилка по статусу --------------------------------------------------


async def test_cancelling_withdraws_a_pending_and_links_to_an_approved_request(db_session) -> None:
    ctx = await make_ctx(db_session)
    own = await _own(db_session, ctx)
    pending = (await _submit(db_session, ctx, own)).request
    approved = (await _submit(db_session, ctx, own, start=TODAY + 7 * DAY)).request
    approved.status = "approved"
    await db_session.flush()

    withdrawn = await cancel_leave_request(db_session, pending.id, actor=own, now=NOW)
    linked = await cancel_leave_request(db_session, approved.id, actor=own, now=NOW)

    assert (withdrawn.id, withdrawn.status, withdrawn.withdrawn_at) == (
        pending.id,
        "cancelled",
        NOW,
    )
    assert (linked.related_request_id, linked.related_kind, linked.status) == (
        approved.id,
        "cancellation",
        "pending",
    )
    assert approved.status == "approved"


@pytest.mark.parametrize("status", ["rejected", "superseded"])
async def test_cancelling_a_closed_request_is_a_state_refusal_after_the_right(
    db_session, status
) -> None:
    ctx = await make_ctx(db_session)
    own = await _own(db_session, ctx)
    request = (await _submit(db_session, ctx, own)).request
    request.status = status
    await db_session.flush()

    with pytest.raises(LeaveRequestStateError, match="Отменить можно только"):
        await cancel_leave_request(db_session, request.id, actor=own)
    with pytest.raises(LeaveRequestPermissionError):
        await cancel_leave_request(
            db_session, request.id, actor=await _manager(db_session, ctx)
        )


# --- отмена начавшегося отсутствия (`requirements.md` §13 п. 60) ----------------------------------


async def _approved_on(session, ctx: Ctx, start: datetime.date) -> LeaveRequest:
    request = (await _submit(session, ctx, await _hr(session, ctx), start=start)).request
    request.status = "approved"
    await session.flush()
    return request


@pytest.mark.parametrize(
    ("shift", "who", "allowed"),
    [
        (-1, "own", False),
        (0, "own", False),
        (1, "own", True),
        (-1, "hr", True),
        (0, "hr", True),
        (1, "hr", True),
    ],
)
async def test_only_hr_cancels_an_absence_that_has_started(
    db_session, shift, who, allowed
) -> None:
    ctx = await make_ctx(db_session)
    actor = await (_own if who == "own" else _hr)(db_session, ctx)
    request = await _approved_on(db_session, ctx, TODAY + shift * DAY)
    before = await _rows(db_session)

    if allowed:
        linked = await cancel_leave_request(db_session, request.id, actor=actor)
        assert (linked.related_kind, linked.related_request_id) == ("cancellation", request.id)
        return
    with pytest.raises(LeaveRequestStateError, match="отмену оформляет HR-администратор"):
        await cancel_leave_request(db_session, request.id, actor=actor)
    assert await _rows(db_session) == before
    assert request.status == "approved"


async def test_the_start_of_an_absence_is_compared_with_the_business_day(
    db_session, monkeypatch
) -> None:
    # 22:30 UTC 23.12 в Москве - уже 24.12: отсутствие с 24-го началось, хотя по UTC оно завтра
    ctx = await make_ctx(db_session)
    own = await _own(db_session, ctx)
    request = await _approved_on(db_session, ctx, TODAY + DAY)
    late = datetime.datetime(2026, 12, 23, 22, 30, tzinfo=datetime.UTC)
    monkeypatch.setattr(business_day, "utcnow", lambda: late)

    with pytest.raises(LeaveRequestStateError, match="уже началось"):
        await cancel_leave_request(db_session, request.id, actor=own)


async def test_a_pending_request_with_a_past_date_is_still_withdrawn_by_the_employee(
    db_session,
) -> None:
    ctx = await make_ctx(db_session)
    hr = await _hr(db_session, ctx)
    request = (await _submit(db_session, ctx, hr, start=TODAY - 30 * DAY)).request

    withdrawn = await cancel_leave_request(
        db_session, request.id, actor=await _own(db_session, ctx)
    )

    assert (withdrawn.id, withdrawn.status) == (request.id, "cancelled")


async def test_hr_cancels_the_started_absence_of_a_terminated_employee(db_session) -> None:
    ctx = await make_ctx(db_session)
    request = await _approved_on(db_session, ctx, TODAY - 5 * DAY)
    await terminate(db_session, ctx.employee_id)

    linked = await cancel_leave_request(db_session, request.id, actor=await _hr(db_session, ctx))

    assert (linked.related_kind, linked.status) == ("cancellation", "pending")
