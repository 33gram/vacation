"""Списание дней согласованной заявки и возврат (T-M3-34, `FR-BAL-005`, раздел 13 п. 79-81).

Идёт настоящий путь: подача, шаги согласования, отмена и перенос через сервисы. Остаток задаётся
корректировками по рабочим годам; вид `additional_paid` переносится, как основной, но сам не
начисляется, поэтому числа точные. Гонки - `tests/test_concurrent_usage.py`.
"""

from __future__ import annotations

import datetime
import random
from decimal import Decimal

import pytest
from sqlalchemy import event, func, select

from app.models.account import Account
from app.models.approval_step import ApprovalStep
from app.models.employee import Employee
from app.models.leave_balance_entry import USAGE, USAGE_REVERSAL, LeaveBalanceEntry
from app.models.leave_request import LeaveRequest
from app.modules.balances.service import (
    BalanceConflictError,
    accrue_before_read,
    adjust_balance,
    count_entries_after_date,
    forecast_accrual,
    get_balances_by_working_year,
    get_display_balances,
    get_total_balance,
    import_initial_balance,
    list_entries,
    recalculate_balance,
    record_usage,
)
from app.modules.business_rules import business_day
from app.modules.requests.decision import approve_leave_request, reject_leave_request
from app.modules.requests.reservation import reserved_quantity
from app.modules.requests.service import (
    BalanceOverrunNotConfirmedError,
    LeaveRequestError,
    create_leave_request,
)
from app.modules.requests.transfer import create_transfer_request
from app.modules.requests.withdrawal import cancel_leave_request
from app.schemas.leave_request import LeaveRequestCreate, LeaveTransferCreate
from tests.modules.auth.factories import bearer_header, make_account
from tests.modules.requests.helpers import kind_by_code, load_calendar, make_ctx, make_kind

D = datetime.date
DAY = datetime.timedelta(days=1)
TODAY = D(2026, 11, 16)
START = D(2026, 12, 1)  # вторник; до февраля нерабочий праздник один - 1 января


def _clock(monkeypatch, today: datetime.date) -> None:
    now = datetime.datetime(today.year, today.month, today.day, 9, tzinfo=datetime.UTC)
    monkeypatch.setattr(business_day, "utcnow", lambda: now)


@pytest.fixture(autouse=True)
def _today(monkeypatch) -> None:
    _clock(monkeypatch, TODAY)


class Case:
    """Сотрудник (принят 01.01.2020, рабочий год - календарный) и вид, по которому он отдыхает."""

    def __init__(self, session, ctx, kind) -> None:
        self.session, self.ctx, self.kind = session, ctx, kind

    async def actor(self, account_id: int | None = None) -> Account:
        return await self.session.get_one(Account, account_id or self.ctx.hr_account_id)

    async def give(self, **by_year: str | int) -> None:
        """`y2025=10` - корректировка на рабочий год с 01.01.2025."""
        for key, quantity in by_year.items():
            year = int(key[1:])
            await adjust_balance(
                self.session,
                employee_id=self.ctx.employee_id,
                leave_type_id=self.kind.id,
                working_year_start=D(year, 1, 1),
                working_year_end=D(year + 1, 1, 1),
                quantity=Decimal(quantity),
                reason="остаток для теста",
                actor_account_id=self.ctx.hr_account_id,
                entry_date=D(2026, 1, 2),
            )

    async def submit(self, days=14, start=START, confirm=True, **fields) -> LeaveRequest:
        fields = fields or {"quantity": Decimal(days)}
        created = await create_leave_request(
            self.session,
            LeaveRequestCreate(
                employee_id=self.ctx.employee_id,
                leave_type_id=self.kind.id,
                start_date=start,
                confirm_balance_overrun=confirm,
                **fields,
            ),
            actor=await self.actor(),
        )
        return created.request

    async def approve(self, request: LeaveRequest) -> LeaveRequest:
        """Все шаги по порядку: у заявки уволенного шага руководителя нет."""
        steps = await self.session.execute(
            select(ApprovalStep.step_order, ApprovalStep.approver_role)
            .where(ApprovalStep.leave_request_id == request.id)
            .order_by(ApprovalStep.step_order)
        )
        for step, role in steps.all():
            account = self.manager_account_id if role == "manager" else self.ctx.hr_account_id
            await approve_leave_request(
                self.session, request.id, actor=await self.actor(account), step_order=step
            )
        return request

    async def leave(self, *args, **kwargs) -> LeaveRequest:
        return await self.approve(await self.submit(*args, **kwargs))

    async def cancel(self, request: LeaveRequest) -> LeaveRequest:
        return await cancel_leave_request(self.session, request.id, actor=await self.actor())

    async def transfer(self, request: LeaveRequest, start, days) -> LeaveRequest:
        created = await create_transfer_request(
            self.session,
            request.id,
            LeaveTransferCreate(
                start_date=start, quantity=Decimal(days), confirm_deadline_overrun=True
            ),
            actor=await self.actor(),
        )
        return created.request

    async def fire(self, last_day: datetime.date) -> None:
        employee = await self.session.get_one(Employee, self.ctx.employee_id)
        employee.employment_status, employee.termination_date = "terminated", last_day
        await self.session.flush()

    async def years(self, as_of: datetime.date | None = None) -> dict[int, Decimal]:
        """Остаток по рабочим годам, по году начала."""
        by_year = await get_balances_by_working_year(
            self.session, self.ctx.employee_id, self.kind.id, as_of=as_of
        )
        return {start.year: quantity for start, quantity in by_year.items()}

    async def total(self, as_of: datetime.date | None = None) -> Decimal:
        return await get_total_balance(
            self.session, self.ctx.employee_id, self.kind.id, as_of=as_of
        )

    async def entries(
        self, entry_type: str = USAGE, request: LeaveRequest | None = None
    ) -> list[LeaveBalanceEntry]:
        query = select(LeaveBalanceEntry).where(
            LeaveBalanceEntry.employee_id == self.ctx.employee_id,
            LeaveBalanceEntry.entry_type == entry_type,
        )
        if request is not None:
            query = query.where(LeaveBalanceEntry.leave_request_id == request.id)
        return list(await self.session.scalars(query.order_by(LeaveBalanceEntry.id)))

    async def charged(self, request: LeaveRequest) -> dict[int, Decimal]:
        """Сколько списано с каждого рабочего года по заявке."""
        return {e.working_year_start.year: e.quantity for e in await self.entries(USAGE, request)}


async def _case(session, kind) -> Case:
    ctx = await make_ctx(session)
    case = Case(session, ctx, kind)
    case.manager_account_id = (
        await make_account(session, employee_id=ctx.manager_id, auth_type="ldap")
    ).id
    return case


@pytest.fixture
async def case(db_session) -> Case:
    await load_calendar(db_session)
    kind = await kind_by_code(db_session, "additional_paid")
    kind.is_active = True
    await db_session.flush()
    return await _case(db_session, kind)


async def _main_kind_case(session, hired: datetime.date) -> Case:
    """Основной вид с настоящим начислением: сотрудник и карточка появились в день `hired`."""
    await load_calendar(session)
    case = await _case(session, await kind_by_code(session, "annual_paid"))
    employee = await session.get_one(Employee, case.ctx.employee_id)
    employee.hire_date = hired
    employee.created_at = datetime.datetime(hired.year, hired.month, hired.day, tzinfo=datetime.UTC)
    await session.flush()
    return case


# --- списание -------------------------------------------------------------------------------------


async def test_the_days_are_charged_on_approval_not_on_the_first_day(case) -> None:
    """`FR-BAL-005/1`, `/3`: 28 дней и отпуск на 14 - остаток 14 в день согласования, резерв 0."""
    await case.give(y2026=28)
    request = await case.submit(14)
    reserved = await reserved_quantity(case.session, case.ctx.employee_id, case.kind.id)
    assert (await case.total(TODAY), reserved) == (28, 14)

    await case.approve(request)

    reserved = await reserved_quantity(case.session, case.ctx.employee_id, case.kind.id)
    assert (await case.total(TODAY), reserved) == (14, 0)
    [event] = await case.entries()
    assert (event.quantity, event.entry_date, event.leave_request_id) == (-14, TODAY, request.id)
    assert (event.working_year_start, event.working_year_end) == (D(2026, 1, 1), D(2027, 1, 1))
    assert event.actor_account_id == case.ctx.hr_account_id  # кто закрыл последний шаг
    assert event.reason == (
        "Согласовано отсутствие 01.12.2026 - 14.12.2026; рабочий год с 01.01.2026"
    )


async def test_an_intermediate_step_charges_nothing(case) -> None:
    await case.give(y2026=28)
    request = await case.submit(14)

    await approve_leave_request(
        case.session, request.id, actor=await case.actor(case.manager_account_id), step_order=1
    )

    assert await case.entries() == []


async def test_the_second_leave_of_28_days_warns_about_the_overrun(case) -> None:
    await case.give(y2026=28)
    await case.leave(28)

    with pytest.raises(BalanceOverrunNotConfirmedError) as refusal:
        await case.submit(28, START + 40 * DAY, confirm=False)

    assert refusal.value.available == 0


@pytest.mark.parametrize(
    ("given", "days", "charged"),
    [
        ({"y2026": 28}, 14, {2026: -14}),
        ({"y2025": 10, "y2026": 28}, 14, {2025: -10, 2026: -4}),
        ({"y2025": 14, "y2026": 28}, 14, {2025: -14}),  # второй год не тронут
        ({"y2022": 5, "y2025": 3, "y2026": 28}, 14, {2022: -5, 2025: -3, 2026: -6}),  # разрыв
        ({"y2024": 0.5, "y2026": 28}, 14, {2024: "-0.5", 2026: "-13.5"}),
        ({"y2024": -3, "y2025": 10, "y2026": 28}, 14, {2025: -10, 2026: -4}),  # минус не трогается
        # превышение - в год бизнес-дня, одним событием с его же днями
        ({"y2025": 4, "y2026": 6}, 14, {2025: -4, 2026: -10}),
        ({"y2025": 4}, 14, {2025: -4, 2026: -10}),
        ({"y2026": -2}, 14, {2026: -14}),
        ({}, 14, {2026: -14}),
    ],
)
async def test_the_earliest_working_year_goes_first(case, given, days, charged) -> None:
    """`FR-BAL-005/1`, `/2`, п. 79."""
    await case.give(**given)

    request = await case.leave(days)

    assert await case.charged(request) == {y: Decimal(q) for y, q in charged.items()}


async def test_the_overrun_goes_to_the_year_of_the_approval_not_of_the_leave(case) -> None:
    """`FR-BAL-005/2`: отпуск начнётся в следующем рабочем году, а превышение - в нынешнем."""
    request = await case.leave(14, D(2027, 2, 1))

    assert await case.charged(request) == {2026: -14}


async def test_the_end_of_the_year_is_taken_from_the_journal(case) -> None:
    """У неосновного вида рабочий год мог остаться от прежней даты приёма: его границы называет
    журнал, а не нынешняя карточка."""
    employee = await case.session.get_one(Employee, case.ctx.employee_id)
    employee.hire_date = D(2020, 3, 1)
    await case.session.flush()
    await adjust_balance(
        case.session,
        employee_id=employee.id,
        leave_type_id=case.kind.id,
        working_year_start=D(2025, 3, 1),
        working_year_end=D(2026, 3, 1),
        quantity=Decimal(14),
        reason="остаток для теста",
        actor_account_id=case.ctx.hr_account_id,
        entry_date=D(2026, 1, 2),
    )
    employee.hire_date = D(2020, 1, 1)
    await case.session.flush()

    await case.leave(14)

    [event] = await case.entries()
    assert (event.working_year_start, event.working_year_end) == (D(2025, 3, 1), D(2026, 3, 1))


async def test_a_backdated_leave_is_charged_by_the_accrual_of_the_approval_day(
    db_session, monkeypatch
) -> None:
    """Отпуск с 10.11.2026 согласован 15.01.2027: первый рабочий год к этому дню начислен целиком
    (28), а на начало отпуска было 25,67. Остаток читается на день согласования."""
    case = await _main_kind_case(db_session, D(2025, 12, 1))
    _clock(monkeypatch, D(2026, 11, 12))
    request = await case.submit(28, D(2026, 11, 10))
    assert await case.total() == Decimal("25.67")
    _clock(monkeypatch, D(2027, 1, 15))

    await case.approve(request)

    assert await case.charged(request) == {2025: -28}


async def test_a_year_brought_to_zero_is_skipped(case) -> None:
    await case.give(y2025=14, y2026=28)
    await case.leave(14)

    second = await case.leave(7, START + 30 * DAY)

    assert await case.charged(second) == {2026: -7}
    assert await case.years() == {2025: 0, 2026: 21}


async def test_the_imported_balance_of_the_main_kind_is_charged(db_session, monkeypatch) -> None:
    """Основной вид: начальный остаток, начисление после него и прогноз, который не вычитает
    согласованный отпуск второй раз (`FR-BAL-002/2`)."""
    await load_calendar(db_session)
    case = await _case(db_session, await kind_by_code(db_session, "annual_paid"))
    employee = await db_session.get_one(Employee, case.ctx.employee_id)
    employee.created_at = datetime.datetime(2026, 11, 16, tzinfo=datetime.UTC)
    await import_initial_balance(
        db_session,
        employee_id=employee.id,
        leave_type_id=case.kind.id,
        quantity=Decimal(28),
        actor_account_id=case.ctx.hr_account_id,
        entry_date=TODAY,
    )
    later = D(2027, 3, 1)

    async def forecast() -> Decimal:
        added = await forecast_accrual(db_session, employee_id=employee.id, as_of=later)
        return await case.total(later) + sum(added.accrued.values())

    before = await forecast()
    request = await case.leave(14)

    assert await case.charged(request) == {2026: -14}
    assert await case.total(TODAY) == 14
    assert await forecast() == before - 14
    _clock(monkeypatch, later)  # прогноз сбывается: отпуск вычтен один раз
    await accrue_before_read(db_session, employee_id=employee.id, as_of=later)
    assert await case.total(later) == before - 14


async def test_the_accrual_is_brought_up_to_date_before_the_charge(db_session, monkeypatch) -> None:
    """Между подачей и согласованием накопился месяц прошлого года: дни берутся из него, а не в
    минус нового."""
    await load_calendar(db_session)
    case = await _case(db_session, await kind_by_code(db_session, "annual_paid"))
    employee = await db_session.get_one(Employee, case.ctx.employee_id)
    employee.hire_date = D(2026, 1, 1)
    employee.created_at = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
    request = await case.submit(28, D(2027, 2, 1))
    assert await case.total(TODAY) < 28
    _clock(monkeypatch, D(2027, 1, 5))

    await case.approve(request)

    assert await case.charged(request) == {2026: -28}


@pytest.mark.parametrize("days", ["5", "2.5"])
async def test_a_kind_counted_in_hours_is_charged_in_hours(db_session, days) -> None:
    case = await _case(db_session, await make_kind(db_session, unit="hours"))
    await case.give(y2025=2, y2026=8)

    request = await case.leave(quantity=Decimal(days), end_date=START)

    assert await case.charged(request) == {2025: -2, 2026: 2 - Decimal(days)}


async def test_a_day_off_is_charged_in_days(db_session) -> None:
    await load_calendar(db_session)
    case = await _case(db_session, await kind_by_code(db_session, "time_off"))
    await case.give(y2025=1, y2026=1)

    request = await case.leave(quantity=Decimal(2), basis="overtime_compensation")

    assert await case.charged(request) == {2025: -1, 2026: -1}


async def test_a_backdated_leave_is_charged_from_its_first_day(case) -> None:
    """`FR-BAL-005/3`: оформлено задним числом - дни заняты с начала отсутствия."""
    await case.give(y2026=28)
    start = D(2026, 11, 2)

    await case.leave(5, start)

    assert (await case.total(start - DAY), await case.total(start)) == (28, 23)


async def test_the_overrun_of_a_future_employee_goes_to_the_first_working_year(case) -> None:
    """`FR-BAL-005/2`: дата приёма ещё не наступила."""
    employee = await case.session.get_one(Employee, case.ctx.employee_id)
    employee.hire_date = D(2027, 1, 11)
    await case.session.flush()

    await case.leave(5, D(2027, 2, 1))

    [event] = await case.entries()
    assert (event.working_year_start, event.working_year_end) == (D(2027, 1, 11), D(2028, 1, 11))
    assert event.entry_date == TODAY


@pytest.mark.parametrize("code", ["unpaid", "business_trip"])
async def test_a_kind_without_a_balance_has_no_events(db_session, code) -> None:
    """`FR-BAL-005/6`: ни списания, ни возврата."""
    case = await _case(db_session, await kind_by_code(db_session, code))
    trip = {"trip_destination": "Город", "trip_purpose": "Цель"} if code != "unpaid" else {}
    request = await case.leave(quantity=Decimal(14), **trip)

    await case.approve(await case.cancel(request))

    assert request.status == "superseded"
    assert await case.entries() == await case.entries(USAGE_REVERSAL) == []


@pytest.mark.parametrize("outcome", ["rejected", "cancelled"])
async def test_a_rejected_or_withdrawn_request_has_no_events(case, outcome) -> None:
    await case.give(y2026=28)
    request = await case.submit(14)

    if outcome == "rejected":
        await reject_leave_request(
            case.session,
            request.id,
            actor=await case.actor(case.manager_account_id),
            step_order=1,
            comment="причина",
        )
    else:
        await cancel_leave_request(
            case.session, request.id, actor=await case.actor(case.ctx.hr_account_id)
        )

    assert request.status == outcome
    assert (await case.entries(), await case.total()) == ([], 28)


async def test_a_second_charge_of_one_request_is_impossible(case) -> None:
    await case.give(y2026=28)
    request = await case.leave(14)

    with pytest.raises(Exception, match="uq_leave_balance_entries_request_type_year"):
        await record_usage(
            case.session,
            leave_request_id=request.id,
            employee_id=request.employee_id,
            leave_type_id=request.leave_type_id,
            start_date=request.start_date,
            end_date=request.end_date,
            quantity=request.quantity,
            actor_account_id=case.ctx.hr_account_id,
        )


# --- возврат --------------------------------------------------------------------------------------


async def test_a_cancellation_returns_every_year_exactly(case) -> None:
    """`FR-BAL-005/4`: те же годы и количества; сама отмена дней не списывает (`/6`)."""
    await case.give(y2022=5, y2025=3, y2026=2)
    before = await case.years()
    request = await case.leave(14)
    assert await case.years() == {2022: 0, 2025: 0, 2026: -4}

    cancellation = await case.approve(await case.cancel(request))

    assert await case.years() == before
    returned = await case.entries(USAGE_REVERSAL)
    assert [(e.working_year_start.year, e.quantity) for e in returned] == [
        (2022, 5), (2025, 3), (2026, 6),
    ]
    assert {e.leave_request_id for e in returned} == {request.id}
    # Строки одного отпуска различает рабочий год.
    assert [e.reason for e in returned] == [
        "Согласована отмена отсутствия 01.12.2026 - 14.12.2026, возвращено 16.11.2026; "
        f"рабочий год с 01.01.{year}"
        for year in (2022, 2025, 2026)
    ]
    assert [e.reason for e in await case.entries()] == [
        f"Согласовано отсутствие 01.12.2026 - 14.12.2026; рабочий год с 01.01.{year}"
        for year in (2022, 2025, 2026)
    ]
    assert {e.actor_account_id for e in returned} == {case.ctx.hr_account_id}
    assert await case.entries(USAGE, cancellation) == []


async def test_a_rejected_cancellation_returns_nothing(case) -> None:
    await case.give(y2026=28)
    cancellation = await case.cancel(await case.leave(14))

    await reject_leave_request(
        case.session,
        cancellation.id,
        actor=await case.actor(case.manager_account_id),
        step_order=1,
        comment="причина",
    )

    assert (await case.total(), await case.entries(USAGE_REVERSAL)) == (14, [])


async def test_a_shorter_transfer_leaves_the_difference_in_the_latest_years(case) -> None:
    """`FR-BAL-005/4`, п. 79: возврат раньше списания, поэтому дни снова берутся с раннего года."""
    await case.give(y2025=10, y2026=10)
    request = await case.leave(14)
    assert await case.years() == {2025: 0, 2026: 6}

    transfer = await case.approve(await case.transfer(request, START + 30 * DAY, 12))

    assert await case.charged(transfer) == {2025: -10, 2026: -2}
    assert await case.years() == {2025: 0, 2026: 8}
    returned = await case.entries(USAGE_REVERSAL, request)
    assert [e.quantity for e in returned] == [10, 4]
    assert returned[0].reason == (
        "Согласован перенос отсутствия 01.12.2026 - 14.12.2026, возвращено 16.11.2026; "
        "рабочий год с 01.01.2025"
    )


async def test_a_transfer_of_a_transfer_and_its_cancellation(case) -> None:
    await case.give(y2025=10, y2026=10)
    first = await case.leave(14)
    second = await case.approve(await case.transfer(first, START + 30 * DAY, 13))
    third = await case.approve(await case.transfer(second, START + 60 * DAY, 11))
    assert await case.years() == {2025: 0, 2026: 9}

    await case.approve(await case.cancel(third))

    assert await case.years() == {2025: 10, 2026: 10}
    assert [r.status for r in (first, second, third)] == ["superseded"] * 3


async def test_the_return_mirrors_the_journal_and_not_the_kind(case) -> None:
    """Признак «ведётся остаток» сняли после списания: списанное всё равно возвращается."""
    await case.give(y2026=28)
    request = await case.leave(14)
    case.kind.balance_tracked = False
    await case.session.flush()

    await case.approve(await case.cancel(request))

    assert await case.total() == 28


async def test_known_boundary_a_leave_approved_before_the_link_returns_nothing(case) -> None:
    """Согласована до миграции `0018`: списания нет, и отмена остатка не меняет."""
    await case.give(y2026=28)
    old = LeaveRequest(
        employee_id=case.ctx.employee_id,
        leave_type_id=case.kind.id,
        start_date=START,
        end_date=START + 13 * DAY,
        quantity=Decimal(14),
        status="approved",
        created_by_account_id=case.ctx.hr_account_id,
    )
    case.session.add(old)
    await case.session.flush()

    await case.approve(await case.cancel(old))

    assert (old.status, await case.total()) == ("superseded", 28)
    assert await case.entries(USAGE_REVERSAL) == []


@pytest.mark.parametrize("broken", ["record_usage", "record_usage_reversal"])
async def test_a_failure_of_the_journal_undoes_the_approval(case, monkeypatch, broken) -> None:
    """Одна транзакция: без списания или возврата нет и согласования."""
    await case.give(y2026=28)
    request = await case.leave(14)
    transfer = await case.transfer(request, START + 30 * DAY, 14)
    await approve_leave_request(
        case.session, transfer.id, actor=await case.actor(case.manager_account_id), step_order=1
    )
    await case.session.commit()

    async def fail(*args, **kwargs) -> None:
        raise RuntimeError("журнал недоступен")

    monkeypatch.setattr(f"app.modules.requests.decision.{broken}", fail)
    with pytest.raises(RuntimeError, match="журнал недоступен"):
        await approve_leave_request(
            case.session, transfer.id, actor=await case.actor(), step_order=2
        )
    await case.session.rollback()

    for expired in (request, transfer, case.kind):
        await case.session.refresh(expired)
    assert (request.status, transfer.status, await case.total()) == ("approved", "pending", 14)


# --- показ по рабочим годам (п. 83) ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("recorded", "shown", "netted"),
    [
        ({2026: 28}, {2026: 28}, 0),
        ({2025: -14, 2026: 28}, {2025: 0, 2026: 14}, 14),
        ({2024: 10, 2025: 10, 2026: -14}, {2024: 0, 2025: 6, 2026: 0}, 14),  # с самого раннего
        ({2023: -3, 2024: 5, 2025: -4, 2026: 6}, {2023: 0, 2024: 0, 2025: 0, 2026: 4}, 7),
        ({2025: 5, 2026: -14}, {2025: 0, 2026: -9}, 5),
        ({2024: -5, 2025: 2}, {2024: 0, 2025: 0, 2026: -3}, 2),  # остаток минуса - у текущего
        ({2025: -14}, {2025: 0, 2026: -14}, 0),
        ({2026: -14}, {2026: -14}, 0),
        ({}, {}, 0),
    ],
)
async def test_the_shown_years_absorb_the_minus(case, recorded, shown, netted) -> None:
    """`FR-BAL-002/3`: сумма по годам та же, журнал не меняется."""
    await case.give(**{f"y{year}": quantity for year, quantity in recorded.items()})

    result = await get_display_balances(
        case.session,
        case.ctx.employee_id,
        case.kind.id,
        current_year_start=D(2026, 1, 1),
        as_of=TODAY,
    )

    assert {start.year: quantity for start, quantity in result.by_year.items()} == shown
    assert (result.netted, result.total) == (netted, sum(recorded.values()))
    assert await case.years() == recorded


async def test_all_the_years_are_read_by_one_query(case) -> None:
    """Ревью PR #221, находка 6: запросы по отдельным годам показали бы перенос, согласованный
    между ними, наполовину; резерв этого не прикрывает, перенос его не держит."""
    await case.give(y2024=8, y2025=8, y2026=8)
    connection = await case.session.connection()
    statements: list[str] = []

    def record(conn, cursor, statement, *rest) -> None:
        statements.append(statement)

    event.listen(connection.sync_connection, "before_cursor_execute", record)
    try:
        assert await case.total() == 24
    finally:
        event.remove(connection.sync_connection, "before_cursor_execute", record)

    assert len(statements) == 1


async def test_the_charge_does_not_look_at_the_shown_years(case) -> None:
    """П. 79 и п. 83: показано 2026: 0, а списание берёт записанные дни 2026 года."""
    await case.give(y2025=-14, y2026=14)

    request = await case.leave(7)

    assert await case.charged(request) == {2026: -7}


async def _read(case: Case, api_client, as_of: datetime.date | None = None) -> dict:
    """Блок вида из ответа остатка; весь ответ - под ключом `response`."""
    await case.session.commit()
    response = await api_client.get(
        f"/api/employees/{case.ctx.employee_id}/balances",
        params={} if as_of is None else {"as_of": as_of.isoformat()},
        headers=bearer_header(await case.actor()),
    )
    assert response.status_code == 200, response.text
    [block] = [b for b in response.json()["balances"] if b["leave_type_id"] == case.kind.id]
    return {**block, "response": response.json()}


async def test_the_next_working_year_is_shown_without_the_minus_of_the_last(
    db_session, api_client, monkeypatch
) -> None:
    """`FR-BAL-002/3`, пример ревью PR #221: приём 01.01.2026, 20.12.2026 согласованы 28 и 14 дней.
    31.12.2027 записано {2026: -14; 2027: 28}, а человеку доступно 14: столько и показано, и в
    прогнозе (вычитание после начисления), и когда дата наступила."""
    case = await _main_kind_case(db_session, D(2026, 1, 1))
    _clock(monkeypatch, D(2026, 12, 20))
    await case.leave(28, D(2027, 1, 11))
    await case.leave(14, D(2027, 3, 15))
    later = D(2027, 12, 31)

    forecast = await _read(case, api_client, later)

    assert forecast["response"]["is_forecast"] is True
    numbers = ("balance", "total_balance", "netted_between_years")
    assert [Decimal(forecast[key]) for key in numbers] == [14, 14, 14]

    _clock(monkeypatch, later)
    recorded = await _read(case, api_client)

    assert recorded["response"]["is_forecast"] is False
    assert [Decimal(recorded[key]) for key in numbers] == [14, 14, 14]
    assert await case.years() == {2026: -14, 2027: 28}


# --- уволенный (п. 69, п. 80) ---------------------------------------------------------------------


CHARGED = D(2026, 11, 2)
RETURNED = D(2026, 11, 10)
FIRED = D(2026, 11, 20)


@pytest.mark.parametrize("last_day", [D(2026, 10, 30), CHARGED, D(2026, 11, 6), D(2026, 11, 16)])
@pytest.mark.parametrize("cancelled_first", [True, False], ids=["отмена", "увольнение"])
async def test_the_returned_days_are_in_the_balance_on_the_last_day(
    case, monkeypatch, last_day, cancelled_first
) -> None:
    """`FR-BAL-005/5`, п. 80: списано 02.11, увольнение оформлено 20.11 любой датой. Отменённый
    отпуск остатка на неё не меняет, в каком бы порядке ни шли отмена и увольнение; пара датирована
    одним днём, в истории возврат после списания, день возврата назван в причине."""
    await case.give(y2026=28)
    _clock(monkeypatch, CHARGED)
    request = await case.leave(14)
    _clock(monkeypatch, RETURNED if cancelled_first else FIRED)
    if not cancelled_first:
        await case.fire(last_day)
        assert await case.total(last_day) == (14 if last_day >= CHARGED else 28)
    today = business_day.utcnow().date()

    await case.approve(await case.cancel(request))
    await case.fire(last_day)

    assert await case.total(last_day) == 28
    history = await list_entries(case.session, case.ctx.employee_id, case.kind.id)
    assert [(e.entry_type, e.entry_date, e.quantity) for e in history[1:]] == [
        (USAGE, CHARGED, -14),
        (USAGE_REVERSAL, CHARGED, 14),
    ]
    assert f", возвращено {today:%d.%m.%Y}; " in history[-1].reason


async def test_a_leave_moved_before_a_backdated_dismissal_keeps_the_days(case, monkeypatch) -> None:
    """Ревью PR #221, случай А: списано 02.11, перенесено 10.11, уволен 20.11 датой 06.11. Перенос
    списан позже увольнения, поэтому до отмены и после неё остаток одинаков."""
    await case.give(y2026=28)
    _clock(monkeypatch, CHARGED)
    request = await case.leave(14, D(2026, 12, 7))
    _clock(monkeypatch, RETURNED)
    transfer = await case.approve(await case.transfer(request, D(2027, 1, 18), 14))
    _clock(monkeypatch, FIRED)
    last_day = D(2026, 11, 6)
    await case.fire(last_day)
    assert await case.total(last_day) == 28

    await case.approve(await case.cancel(transfer))

    assert await case.total(last_day) == 28


@pytest.mark.parametrize("start", [D(2026, 11, 3), D(2026, 11, 14), D(2026, 12, 10)])
@pytest.mark.parametrize("last_day", [D(2026, 10, 30), D(2026, 11, 6), TODAY])
@pytest.mark.parametrize("cancelled", [False, True])
async def test_an_uncounted_event_never_needs_an_adjustment(
    case, monkeypatch, start, last_day, cancelled
) -> None:
    """`FR-EMP-004/11`: счётчик молчит о списаниях и возвратах. Если такое событие позже даты
    увольнения, отпуск целиком после неё, и остаток на неё такой, будто его не было."""
    await case.give(y2026=28)
    request = await case.leave(7, start)
    if cancelled:
        await case.approve(await case.cancel(request))
    _clock(monkeypatch, D(2026, 12, 21))
    await case.fire(last_day)

    late = [e for kind in (USAGE, USAGE_REVERSAL)
            for e in await case.entries(kind) if e.entry_date > last_day]

    assert await count_entries_after_date(case.session, case.ctx.employee_id, last_day) == 0
    assert bool(late) is (start > last_day and last_day < TODAY)
    if late:
        assert await case.total(last_day) == 28


async def test_a_leave_approved_after_the_dismissal_reduces_the_final_balance(
    case, monkeypatch
) -> None:
    """П. 69: отпуск кончился до увольнения, а согласован после. Превышение - в год даты
    увольнения (`FR-BAL-005/2`), дата - начало отпуска."""
    await case.give(y2026=10)
    request = await case.submit(14)
    last_day = D(2026, 12, 20)
    await case.fire(last_day)
    _clock(monkeypatch, D(2027, 2, 1))

    await case.approve(request)

    assert await case.charged(request) == {2026: -14}
    assert [e.entry_date for e in await case.entries()] == [START]
    assert await case.total(last_day) == -4


async def test_a_dismissed_employee_is_not_charged_in_a_year_they_did_not_have(
    db_session, monkeypatch
) -> None:
    """Начисление 2027 года записано до увольнения задним числом (20.12.2026). Остаток уволенного
    читается на дату увольнения, поэтому списание целиком в 2026 году."""
    case = await _main_kind_case(db_session, D(2026, 1, 1))
    request = await case.submit(30, D(2026, 11, 17))
    _clock(monkeypatch, D(2027, 2, 15))
    await accrue_before_read(
        db_session, employee_id=case.ctx.employee_id, as_of=D(2027, 2, 15)
    )
    assert (await case.years())[2027] > 0
    await case.fire(D(2026, 12, 20))

    await case.approve(request)

    assert await case.charged(request) == {2026: -30}


# --- смена даты приёма ----------------------------------------------------------------------------


@pytest.mark.parametrize("cancelled", [False, True])
async def test_a_new_hire_date_is_refused_while_the_journal_has_a_usage(
    db_session, cancelled
) -> None:
    """`FR-BAL-003`, граница до `T-M3-36`: отпуск согласован - дата приёма не меняется, и отмена
    отпуска не помогает. Текст называет запись словами."""
    await load_calendar(db_session)
    case = await _case(db_session, await kind_by_code(db_session, "annual_paid"))
    employee = await db_session.get_one(Employee, case.ctx.employee_id)
    employee.hire_date = D(2026, 1, 1)
    employee.created_at = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
    request = await case.leave(14)
    if cancelled:
        await case.approve(await case.cancel(request))
    employee.hire_date = D(2026, 1, 12)
    await db_session.flush()
    count = select(func.count()).select_from(LeaveBalanceEntry)
    before = await db_session.scalar(count)

    with pytest.raises(BalanceConflictError) as refusal:
        await recalculate_balance(
            db_session,
            employee_id=employee.id,
            actor_account_id=case.ctx.hr_account_id,
            as_of=TODAY,
            changes={"hire_date": (D(2026, 1, 1), D(2026, 1, 12))},
        )

    text = str(refusal.value)
    assert "списание по заявке -14.00 от 16.11.2026 (рабочий год с 01.01.2026)" in text
    assert ("возврат дней по заявке 14.00 от 16.11.2026" in text) is cancelled
    assert "отмена отпуска их не убирает" in text and "Карточка не изменена" in text
    assert await db_session.scalar(count) == before


# --- инвариант ------------------------------------------------------------------------------------


@pytest.mark.parametrize("seed", range(12))
async def test_the_journal_agrees_with_the_requests(case, monkeypatch, seed) -> None:
    """Случайная последовательность действий. После каждого: остаток = выданное минус дни
    действующих согласованных отсутствий, на КАЖДУЮ дату (отсутствие занимает дни с более ранней из
    дат - согласования и начала, отменённое не занимает никогда, `FR-BAL-005/3`, `/5`), поэтому и на
    любую дату увольнения задним числом; у заявки сумма списаний и возвратов - минус её дни, пока
    она согласована, и ноль в остальных случаях. Отказы (занятые даты, неподходящее состояние)
    допустимы и ничего не меняют."""
    rng, clock = random.Random(seed), random.Random(1000 + seed)
    given = {"y2024": rng.randint(-5, 10), "y2025": rng.randint(0, 20), "y2026": rng.randint(0, 28)}
    given = {year: quantity for year, quantity in given.items() if quantity}
    await case.give(**given)
    requests: list[LeaveRequest] = []
    done: set[str] = set()
    occupied_since: dict[int, datetime.date] = {}
    today = TODAY

    async def act(name: str, chosen: LeaveRequest | None) -> None:
        start = START + rng.randint(0, 150) * DAY
        if name == "submit":
            requests.append(await case.submit(rng.randint(1, 20), start))
        elif name == "approve":
            await case.approve(chosen)
        elif name == "reject":
            await reject_leave_request(
                case.session,
                chosen.id,
                actor=await case.actor(case.manager_account_id),
                step_order=1,
                comment="причина",
            )
        elif name == "cancel":  # ожидающую отзывает, по согласованной создаёт отмену
            result = await case.cancel(chosen)
            if result is not chosen:
                requests.append(result)
        else:
            requests.append(
                await case.transfer(chosen, start, rng.randint(1, int(chosen.quantity)))
            )

    for _ in range(40):
        today += clock.randint(0, 2) * DAY
        _clock(monkeypatch, today)
        name = rng.choice(["submit", "approve", "approve", "reject", "cancel", "transfer"])
        if not requests and name != "submit":
            continue
        wanted = "pending" if name in ("approve", "reject") else "approved"
        fitting = [r for r in requests if r.status == wanted]
        # Обычно подходящая заявка, иногда любая: отказы тоже часть последовательности.
        pool = fitting if fitting and rng.random() < 0.8 else requests
        chosen = rng.choice(pool) if name != "submit" else None
        try:
            async with case.session.begin_nested():
                await act(name, chosen)
            done.add(name)
        except LeaveRequestError:
            pass
        for request in requests:
            await case.session.refresh(request)
        taken = Decimal(0)
        for request in requests:
            events = [e for kind in (USAGE, USAGE_REVERSAL)
                      for e in await case.entries(kind, request)]
            active = request.is_absence and request.status == "approved"
            expected = request.quantity if active else 0
            if active:
                occupied_since.setdefault(request.id, min(today, request.start_date))
            assert sum(e.quantity for e in events) == -expected, (name, request.id, request.status)
            taken += expected
        assert await case.total() == sum(given.values()) - taken
    assert {"submit", "approve", "cancel"} <= done  # не выродилась в одни отказы
    for offset in range((today - TODAY).days + 20):
        day = TODAY - 10 * DAY + offset * DAY
        taken = sum(
            r.quantity
            for r in requests
            if r.is_absence and r.status == "approved" and occupied_since[r.id] <= day
        )
        assert await case.total(day) == sum(given.values()) - taken, day




# --- согласованные отсутствия уволенного (п. 81) --------------------------------------------------


async def _approved(case: Case, code: str, start: datetime.date, days: int = 1) -> LeaveRequest:
    """Согласованное отсутствие вида без остатка, мимо согласования."""
    request = LeaveRequest(
        employee_id=case.ctx.employee_id,
        leave_type_id=(await kind_by_code(case.session, code)).id,
        start_date=start,
        end_date=start + (days - 1) * DAY,
        quantity=Decimal(days),
        status="approved",
        created_by_account_id=case.ctx.hr_account_id,
    )
    case.session.add(request)
    await case.session.flush()
    return request


async def test_a_dismissal_names_the_absences_to_cancel(case, api_client, monkeypatch) -> None:
    """`FR-EMP-004/13`: оба ответа называют одно и то же, а после согласованной отмены - ничего.
    Отпуск, кончившийся в день увольнения, больничный (п. 82) и заявка на согласовании не названы.
    Количество - из заявки: в отпуске 15 дат и 14 дней, 1 января праздник."""
    await case.give(y2026=40)
    ended = await case.leave(10, D(2026, 11, 2))  # по 11.11
    left = await case.leave(14, D(2026, 12, 28))
    await case.submit(7, START + 90 * DAY)
    await _approved(case, "sick", D(2026, 11, 12), 10)
    unpaid = await _approved(case, "unpaid", START + 60 * DAY)
    employee_id = case.ctx.employee_id
    await case.session.commit()
    headers = bearer_header(await case.actor())

    async def named() -> list[dict]:
        response = await api_client.get(f"/api/employees/{employee_id}/balances", headers=headers)
        assert response.status_code == 200, response.text
        return response.json()["absences_after_termination"]

    assert await named() == []  # не уволен
    response = await api_client.post(
        f"/api/employees/{employee_id}/deactivate",
        json={"termination_date": "2026-11-11"},
        headers=headers,
    )

    assert response.status_code == 200, response.text
    dismissed = response.json()["absences_after_termination"]
    # Списание датировано 16.11 - позже увольнения: в остаток на 11.11 оно не вошло.
    common = {"unit": "calendar_days", "charged": False, "adjust_used_part": False}
    assert dismissed == [
        {
            "request_id": left.id,
            "leave_type_name": case.kind.name,
            "start_date": "2026-12-28",
            "end_date": "2027-01-11",
            "quantity": "14.00",
            **common,
        },
        {
            "request_id": unpaid.id,
            "leave_type_name": "Отпуск без сохранения заработной платы",
            "start_date": "2027-01-30",
            "end_date": "2027-01-30",
            "quantity": "1.00",
            **common,
        },
    ]
    assert await named() == dismissed

    cancellation = await case.cancel(left)
    assert len(await named()) == 2  # отмена только подана
    await case.approve(cancellation)
    assert [item["request_id"] for item in await named()] == [unpaid.id]
    assert ended.status == "approved"


@pytest.mark.parametrize(
    ("start", "adjust"),
    [(TODAY - 7 * DAY, True), (TODAY, True), (TODAY + DAY, False)],
    ids=["идёт", "начался в день увольнения", "целиком после"],
)
async def test_only_a_started_absence_needs_an_adjustment(case, api_client, start, adjust) -> None:
    """`FR-EMP-004/13`: отпуск, который ИДЁТ в день увольнения, назван и списан; отмена вернёт и
    использованные дни. У целиком будущего использованной части нет."""
    await case.give(y2026=28)
    request = await case.leave(14, start)
    unpaid = await _approved(case, "unpaid", TODAY - 9 * DAY, 60)  # остатка не трогает
    await case.fire(TODAY)

    block = await _read(case, api_client)

    named = {a["request_id"]: a for a in block["response"]["absences_after_termination"]}
    assert set(named) == {request.id, unpaid.id}
    assert (named[request.id]["charged"], named[request.id]["adjust_used_part"]) == (True, adjust)
    assert (named[unpaid.id]["charged"], named[unpaid.id]["adjust_used_part"]) == (False, False)
