"""Смена даты приёма, когда по сотруднику есть списания, корректировки (T-M3-36, `FR-BAL-003/2`,
раздел 13 п. 84, 85) и начальный остаток из импорта (T-M3-46, `FR-BAL-003/3`, п. 87).

Идёт настоящий путь: заявки, их согласование и правка карточки через сервисы. Ожидаемое начисление
считает независимая модель ниже (`accrued`), а не функции модуля остатка. ГРАНИЦЫ случайных
историй: только основной вид, норма 28, без параллельных запросов (гонки -
`tests/test_concurrent_hire_date.py`). Даты приёма 28 и 29 февраля генератор берёт намеренно часто:
год с 28 февраля подходит обеим, а шаги в нём разные.
"""

from __future__ import annotations

import calendar
import collections
import datetime
import random
from decimal import ROUND_HALF_UP, Decimal

import pytest
from sqlalchemy import func, select

from app.models.employee import Employee
from app.models.leave_balance_entry import (
    MANUAL_ADJUSTMENT,
    RECALCULATION,
    USAGE,
    USAGE_REVERSAL,
    LeaveBalanceEntry,
)
from app.models.leave_type import LeaveType
from app.modules.balances.service import (
    INITIAL_BALANCE_ENTRY_TYPES,
    BalanceConflictError,
    accrue_before_read,
    adjust_balance,
    get_display_balances,
    get_working_year,
    import_initial_balance,
)
from app.modules.employees.employee_service import deactivate_employee, update_employee
from app.modules.requests.before_hire import AbsencesBeforeHireError
from app.modules.requests.service import LeaveRequestError, LeaveRequestStateError
from app.modules.requests.transfer import (
    TransferDeadlineNotConfirmedError,
    create_transfer_request,
    usage_deadline,
)
from app.schemas.balance import BalanceChangeOut
from app.schemas.employee import EmployeeDeactivate
from app.schemas.leave_request import LeaveTransferCreate
from tests.modules.auth.factories import bearer_header, make_department
from tests.modules.employees.helpers import employee_update
from tests.modules.requests.helpers import kind_by_code, load_calendar
from tests.modules.requests.test_leave_usage import DAY, Case, D, _case, _clock

ZERO = Decimal(0)
HIRED, MOVED = D(2026, 1, 1), D(2026, 1, 12)
TODAY = D(2026, 11, 16)


# --- независимая модель начисления ----------------------------------------------------------------


def plus_months(day: datetime.date, months: int) -> datetime.date:
    years, month = divmod(day.month - 1 + months, 12)
    year = day.year + years
    return D(year, month + 1, min(day.day, calendar.monthrange(year, month + 1)[1]))


def year_starts(hired: datetime.date, until: datetime.date) -> list[datetime.date]:
    starts = []
    while plus_months(hired, 12 * len(starts)) <= until:
        starts.append(plus_months(hired, 12 * len(starts)))
    return starts


def accrued(hired: datetime.date, until: datetime.date, card: datetime.date) -> Decimal:
    """Начислено за все рабочие годы к концу дня `until`: 28 дней за 12 месяцев, остаток месяца от
    15 дней - целый месяц; год, который кончился до появления карточки `card`, не начисляется."""
    total = ZERO
    for index in range(len(year_starts(hired, until))):
        if plus_months(hired, 12 * (index + 1)) <= card:
            continue
        months, after = 0, until + DAY
        while months < 12 and plus_months(hired, 12 * index + months + 1) <= after:
            months += 1
        if months < 12 and (after - plus_months(hired, 12 * index + months)).days >= 15:
            months += 1
        total += (Decimal(28 * months) / 12).quantize(Decimal("0.01"), ROUND_HALF_UP)
    return total


# --- сотрудник ------------------------------------------------------------------------------------


class Person:
    """Сотрудник основного вида и то, что по нему ДОЛЖНО быть: дата приёма и список величин."""

    def __init__(self, case: Case, hired: datetime.date, department_id: int) -> None:
        self.case, self.session = case, case.session
        self.hired = self.card = hired
        self.department_id = department_id
        self.last_day: datetime.date | None = None
        self.usages: dict[int, tuple[datetime.date, Decimal]] = {}  # заявка -> (дата, дни)
        self.adjustments: list[tuple[datetime.date, Decimal]] = []
        # Начальный остаток: день и введённое ПОСЛЕДНИМ значение.
        self.initial: tuple[datetime.date, Decimal] | None = None

    async def employee(self) -> Employee:
        return await self.session.get_one(Employee, self.case.ctx.employee_id)

    async def move(
        self, hired: datetime.date, initial_balance: int | str | None = None
    ) -> BalanceChangeOut | None:
        """Правка карточки: меняется дата приёма, с ней вводится начальный остаток."""
        employee = await self.employee()
        edit = await update_employee(
            self.session,
            employee.id,
            employee_update(
                employee,
                department_id=self.department_id,
                hire_date=hired,
                initial_balance=initial_balance,
            ),
            actor=await self.case.actor(),
        )
        self.hired = hired
        if self.initial is not None and initial_balance is not None:
            self.initial = (self.initial[0], Decimal(initial_balance))
        return edit.balance_change

    async def fire(self, last_day: datetime.date) -> None:
        await deactivate_employee(
            self.session,
            self.case.ctx.employee_id,
            EmployeeDeactivate(termination_date=last_day),
            actor=await self.case.actor(),
        )
        self.last_day = last_day

    async def adjust(self, quantity: int | str, on: datetime.date) -> None:
        start, end = await get_working_year(self.session, self.case.ctx.employee_id, on)
        await adjust_balance(
            self.session,
            employee_id=self.case.ctx.employee_id,
            leave_type_id=self.case.kind.id,
            working_year_start=start,
            working_year_end=end,
            quantity=Decimal(quantity),
            reason="корректировка для теста",
            actor_account_id=self.case.ctx.hr_account_id,
            entry_date=on,
        )
        self.adjustments.append((on, Decimal(quantity)))

    async def import_balance(self, quantity: int, on: datetime.date, kind: LeaveType) -> None:
        await import_initial_balance(
            self.session,
            employee_id=self.case.ctx.employee_id,
            leave_type_id=kind.id,
            quantity=Decimal(quantity),
            actor_account_id=self.case.ctx.hr_account_id,
            entry_date=on,
        )
        if kind.id == self.case.kind.id:
            self.initial = (on, Decimal(quantity))

    async def leave(self, today: datetime.date, days: int, start: datetime.date):
        request = await self.case.leave(days, start)
        self.usages[request.id] = (min(today, start), request.quantity)
        return request

    async def cancel(self, request) -> None:
        await self.case.approve(await self.case.cancel(request))
        del self.usages[request.id]

    def expected(self, day: datetime.date) -> Decimal:
        until = day if self.last_day is None else min(day, self.last_day)
        earned = accrued(self.hired, until, self.card)
        if self.initial is not None:
            # До дня остатка начисления нет, после него - только шаги позже этого дня.
            on, quantity = self.initial
            covered = accrued(self.hired, min(on, until), self.card)
            earned = earned - covered + (quantity if day >= on else ZERO)
        return (
            earned
            - sum((days for on, days in self.usages.values() if on <= day), ZERO)
            + sum((days for on, days in self.adjustments if on <= day), ZERO)
        )

    async def check(self, today: datetime.date, shown_on: list[datetime.date]) -> int:
        """Начальный остаток стоит только в рабочем году своего дня. Общий остаток на КАЖДУЮ дату -
        по модели; показ по годам на даты `shown_on` в сумме равен
        ему, минус - только у текущего года. Возвращает число проверенных дат."""
        employee_id, kind_id = self.case.ctx.employee_id, self.case.kind.id
        await accrue_before_read(self.session, employee_id=employee_id, as_of=today)
        rows = await self.session.execute(
            select(LeaveBalanceEntry.entry_date, func.sum(LeaveBalanceEntry.quantity))
            .where(
                LeaveBalanceEntry.employee_id == employee_id,
                LeaveBalanceEntry.leave_type_id == kind_id,
            )
            .group_by(LeaveBalanceEntry.entry_date)
        )
        by_day = dict(rows.tuples().all())
        await self.check_initial_year()
        end = today if self.last_day is None else min(today, self.last_day)
        day = first = min([self.hired, *by_day]) - DAY
        total = ZERO
        while day <= end:
            total += by_day.get(day, ZERO)
            assert total == self.expected(day), (day, self.hired, self.last_day)
            day += DAY
        for day in [end, *(day for day in shown_on if day <= end)]:
            starts = year_starts(self.hired, day)
            current = starts[-1] if starts else None
            shown = await get_display_balances(
                self.session, employee_id, kind_id, current_year_start=current, as_of=day
            )
            assert shown.total == self.expected(day) == await self.case.total(day)
            if current is not None:
                assert [y for y, days in shown.by_year.items() if days < 0] in ([], [current])
        return (end - first).days + 1


    async def check_initial_year(self) -> None:
        rows = await self.session.execute(
            select(LeaveBalanceEntry.working_year_start, func.sum(LeaveBalanceEntry.quantity))
            .where(
                LeaveBalanceEntry.employee_id == self.case.ctx.employee_id,
                LeaveBalanceEntry.leave_type_id == self.case.kind.id,
                LeaveBalanceEntry.entry_type.in_(INITIAL_BALANCE_ENTRY_TYPES),
            )
            .group_by(LeaveBalanceEntry.working_year_start)
        )
        by_year = {start: days for start, days in rows.tuples() if days != 0}
        expected = {}
        if self.initial is not None and self.initial[1] != 0:
            expected = {year_starts(self.hired, self.initial[0])[-1]: self.initial[1]}
        assert by_year == expected, self.hired


async def _person(session, hired: datetime.date) -> Person:
    await load_calendar(session, (2025, 2026, 2027, 2028))
    case = await _case(session, await kind_by_code(session, "annual_paid"))
    employee = await session.get_one(Employee, case.ctx.employee_id)
    employee.hire_date = hired
    employee.created_at = datetime.datetime(hired.year, hired.month, hired.day, tzinfo=datetime.UTC)
    department = await make_department(session)
    await session.flush()
    return Person(case, hired, department.id)


@pytest.fixture
async def person(db_session, monkeypatch) -> Person:
    """Принят 01.01.2026, сегодня 16.11.2026."""
    _clock(monkeypatch, TODAY)
    return await _person(db_session, HIRED)


async def _entries(person: Person) -> list[tuple]:
    rows = await person.session.execute(
        select(
            LeaveBalanceEntry.entry_type,
            LeaveBalanceEntry.quantity,
            LeaveBalanceEntry.working_year_start,
        )
        .where(LeaveBalanceEntry.employee_id == person.case.ctx.employee_id)
        .order_by(LeaveBalanceEntry.id)
    )
    return [tuple(row) for row in rows]


# --- случаи ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("cancelled", [False, True])
async def test_a_usage_and_its_reversal_do_not_hinder_a_new_hire_date(
    person, api_client, cancelled
) -> None:
    """`FR-BAL-003/2`, п. 84: принят 01.01.2026, согласован отпуск 14 дней, новая дата 12.01.2026.
    Остаток - начисленное по новой дате минус 14, события заявки на прежнем году и новых о ней нет,
    на экране минуса у прежнего года нет."""
    request = await person.leave(TODAY, 14, D(2026, 12, 1))
    if cancelled:
        await person.cancel(request)
    before = [e for e in await _entries(person) if e[0] in (USAGE, USAGE_REVERSAL)]

    await person.move(MOVED)

    assert [e for e in await _entries(person) if e[0] in (USAGE, USAGE_REVERSAL)] == before
    assert {year for *_, year in before} == {HIRED}
    # С 12.01 по 16.11 - десять месяцев и пять дней: 28 / 12 * 10.
    left = Decimal("23.33") - (0 if cancelled else 14)
    assert await person.case.total(TODAY) == left == person.expected(TODAY)
    response = await api_client.get(
        f"/api/employees/{person.case.ctx.employee_id}/balances",
        headers=bearer_header(await person.case.actor()),
    )
    [shown] = [b for b in response.json()["balances"] if b["code"] == "annual_paid"]
    assert (shown["working_year_start"], shown["working_year_end"]) == ("2026-01-12", "2027-01-12")
    assert Decimal(shown["balance"]) == Decimal(shown["total_balance"]) == left
    assert Decimal(shown["netted_between_years"]) == (0 if cancelled else 14)


async def test_an_adjustment_of_a_vanished_year_is_kept_and_can_be_spent(person) -> None:
    """`FR-BAL-003/2`, п. 85: +3 на исчезнувшем году входит в общий остаток, следующее списание
    берёт её первой, конец этого года - из журнала."""
    await person.adjust(3, D(2026, 5, 4))
    await person.move(MOVED)
    assert await person.case.total(TODAY) == Decimal("26.33")

    request = await person.leave(TODAY, 14, D(2026, 12, 1))

    charged = await person.case.entries(USAGE, request)
    assert [(e.working_year_start, e.working_year_end, e.quantity) for e in charged] == [
        (HIRED, D(2027, 1, 1), -3),
        (MOVED, D(2027, 1, 12), -11),
    ]
    await person.check(TODAY, [])


@pytest.mark.parametrize("moved", [MOVED, D(2025, 12, 1), D(2025, 1, 1)])
@pytest.mark.parametrize(
    "then", ["approval", "cancellation", "transfer", "dismissal", "adjustment", "return"]
)
async def test_the_journal_goes_on_after_a_new_hire_date(person, monkeypatch, moved, then) -> None:
    """`FR-BAL-003/2`: после смены даты приёма остаток верен на каждую дату и дальше - при новом
    согласовании, отмене прежнего отпуска, переносе, увольнении задним числом, корректировке и
    возврате прежней даты."""
    first = await person.leave(TODAY, 14, D(2026, 12, 1))
    await person.adjust(-2, D(2026, 3, 2))
    await person.move(moved)
    today = D(2026, 11, 20)
    _clock(monkeypatch, today)

    if then == "approval":
        await person.leave(today, 20, D(2027, 2, 1))
    elif then == "cancellation":
        await person.cancel(first)
    elif then == "transfer":
        moved_leave = await person.case.approve(
            await person.case.transfer(first, D(2027, 1, 18), 10)
        )
        del person.usages[first.id]
        person.usages[moved_leave.id] = (today, Decimal(10))
    elif then == "dismissal":
        await person.fire(D(2026, 11, 17))
        await person.check(today, [])
        await person.cancel(first)
    elif then == "adjustment":
        await person.adjust(5, today)
    else:
        await person.move(HIRED)

    await person.check(today, [D(2026, 1, 5), D(2026, 6, 1), D(2026, 11, 16)])


async def test_the_advice_to_a_dismissed_employee_leads_to_the_right_balance(
    person, monkeypatch
) -> None:
    """`FR-EMP-001/9` (`PR #222 review`, С5): отпуск 02.02 - 15.02.2026, увольнение 01.11.2026,
    верная дата приёма 09.02.2026. Пока отмена не согласована, отказ прежний; после неё остаток
    21,00, а семь использованных дней (09.02 - 15.02) вносит корректировка: 14,00."""
    _clock(monkeypatch, D(2026, 1, 20))
    leave = await person.case.leave(14, D(2026, 2, 2))
    _clock(monkeypatch, TODAY)
    last_day, hired = D(2026, 11, 1), D(2026, 2, 9)
    await person.fire(last_day)
    advice = "использованные с 09.02.2026, после отмены внесите корректировкой"
    with pytest.raises(AbsencesBeforeHireError, match=advice):
        await person.move(hired)
    cancellation = await person.case.cancel(leave)
    with pytest.raises(AbsencesBeforeHireError, match="до этого отсутствие действует"):
        await person.move(hired)

    await person.case.approve(cancellation)
    await person.move(hired)
    assert await person.case.total(last_day) == 21
    with pytest.raises(LeaveRequestStateError, match="Сотрудник уволен"):
        await person.case.submit(7, hired)

    await person.adjust(-7, last_day)
    assert await person.case.total(last_day) == 14


async def test_a_transferred_leave_is_transferred_again_after_a_new_hire_date(person) -> None:
    """`FR-REQ-004`, п. 56 (`PR #222 review`, С4): первая заявка цепочки (01.12.2026) теперь раньше
    даты приёма, рабочий год отпуска - по дате приёма: 10.12.2026 - 10.12.2027."""
    await load_calendar(person.session, (2029,))
    original = await person.case.leave(14, D(2026, 12, 1))
    first = await person.case.approve(await person.case.transfer(original, D(2027, 1, 18), 14))
    assert await usage_deadline(person.session, first) == D(2027, 12, 31)
    await person.move(D(2026, 12, 10))

    with pytest.raises(TransferDeadlineNotConfirmedError) as refusal:
        await create_transfer_request(
            person.session,
            first.id,
            LeaveTransferCreate(start_date=D(2028, 12, 4), quantity=Decimal(14)),
            actor=await person.case.actor(),
        )
    assert refusal.value.last_day == D(2028, 12, 9)
    second = await create_transfer_request(
        person.session,
        first.id,
        LeaveTransferCreate(start_date=D(2027, 2, 1), quantity=Decimal(14)),
        actor=await person.case.actor(),
    )

    for request in (original, first, second.request):
        assert await usage_deadline(person.session, request) == D(2028, 12, 9)


async def test_known_boundary_a_new_hire_date_may_leave_a_minus_and_it_is_shown(person) -> None:
    """Граница `T-M3-36`: по новой дате заработано меньше, чем согласовано. Отказа нет, минус виден
    у текущего рабочего года."""
    await person.leave(TODAY, 25, D(2026, 12, 1))

    await person.move(D(2026, 8, 3))

    assert await person.case.total(TODAY) == Decimal("7.00") - 25  # три месяца из двенадцати
    shown = await get_display_balances(
        person.session,
        person.case.ctx.employee_id,
        person.case.kind.id,
        current_year_start=D(2026, 8, 3),
        as_of=TODAY,
    )
    assert {year: days for year, days in shown.by_year.items() if days} == {D(2026, 8, 3): -18}


@pytest.mark.parametrize("opened", [False, True])
@pytest.mark.parametrize(
    ("hired", "moved", "last_day", "initial", "right"),
    [
        (D(2025, 2, 28), D(2024, 2, 29), D(2025, 4, 11), None, "2.33"),
        (D(2024, 2, 29), D(2025, 2, 28), D(2025, 4, 11), None, "4.67"),
        (D(2024, 2, 29), D(2023, 2, 28), D(2025, 6, 20), 5, "9.66"),
    ],
)
async def test_the_year_of_the_28th_of_february_is_accrued_anew(
    db_session, monkeypatch, hired, moved, last_day, initial, right, opened
) -> None:
    """`FR-BAL-003/2` (`PR #223 review`, находка 1): год с 28 февраля подходит обеим датам, а шаги в
    нём сдвинуты на день. Увольнение оформлено через три дня после последнего дня; результат не
    зависит от того, открывали ли остаток до правки."""
    person = await _person(db_session, hired)
    if initial is not None:  # остаток 5 на 11.04.2025, в тот же день заведена карточка
        await _import_on(person, monkeypatch, D(2025, 4, 11), initial)
    today = last_day + 3 * DAY
    _clock(monkeypatch, today)
    if opened:
        await accrue_before_read(db_session, employee_id=person.case.ctx.employee_id, as_of=today)
    await person.fire(last_day)

    await person.move(moved, initial)

    assert await person.case.total(last_day) == Decimal(right) == person.expected(last_day)
    await person.check(today, [])


@pytest.mark.parametrize("opened", [False, True])
async def test_the_example_of_the_review_with_an_initial_balance(
    db_session, monkeypatch, opened
) -> None:
    """`FR-BAL-003/2` (`PR #223 review`, находка 1): день остатка совпал с днём сдвинутого шага."""
    person = await _person(db_session, D(2024, 2, 29))
    await _import_on(person, monkeypatch, D(2025, 7, 12), 5)
    _clock(monkeypatch, TODAY)
    if opened:
        await accrue_before_read(db_session, employee_id=person.case.ctx.employee_id, as_of=TODAY)

    change = await person.move(D(2024, 2, 28), 5)

    assert change.after == Decimal("42.33")
    later = D(2027, 6, 1)
    _clock(monkeypatch, later)
    await person.check(later, [TODAY])
    assert await person.case.total(later) == Decimal("56.33")


async def test_the_other_events_of_the_year_accrued_anew_stay(db_session, monkeypatch) -> None:
    """`FR-BAL-003/2`: в году с 28 февраля заново идёт только начисление."""
    person = await _person(db_session, D(2025, 2, 28))
    _clock(monkeypatch, TODAY)
    await person.leave(TODAY, 14, D(2026, 12, 1))
    await person.adjust(3, D(2025, 7, 1))
    kept = [e for e in await _entries(person) if e[0] in (USAGE, MANUAL_ADJUSTMENT)]
    assert {year for *_, year in kept} == {D(2025, 2, 28)}

    await person.move(D(2024, 2, 29))

    entries = await _entries(person)
    assert [e for e in entries if e[0] in (USAGE, MANUAL_ADJUSTMENT)] == kept
    closed = sum(days for kind, days, _ in entries if kind == RECALCULATION)
    assert closed == -accrued(D(2025, 2, 28), TODAY, D(2025, 2, 28))
    await person.check(TODAY, [])


async def _import_on(person: Person, monkeypatch, on: datetime.date, quantity: int) -> None:
    """Карточка заведена импортом в день `on` с этим остатком."""
    _clock(monkeypatch, on)
    (await person.employee()).created_at = datetime.datetime(
        on.year, on.month, on.day, 9, tzinfo=datetime.UTC
    )
    person.card = on
    await person.import_balance(quantity, on, person.case.kind)


async def test_the_initial_balance_of_another_kind_does_not_hinder(person) -> None:
    """`FR-BAL-003/3` (`PR #222 review`, С6): импортирован отгул 5 дней. Смена даты проходит,
    остаток стоит на прежнем году, всего по-прежнему 5."""
    time_off = await kind_by_code(person.session, "time_off")
    await person.import_balance(5, TODAY, time_off)

    await person.move(MOVED)

    shown = await get_display_balances(
        person.session,
        person.case.ctx.employee_id,
        time_off.id,
        current_year_start=MOVED,
        as_of=TODAY,
    )
    assert (shown.by_year, shown.total, shown.netted) == ({HIRED: 5}, 5, 0)


# --- свойство на случайных историях ---------------------------------------------------------------


async def random_history(
    session, monkeypatch, seed: int, *, imported: bool = False
) -> collections.Counter:
    """Заявки, согласования, отмены, переносы, корректировки и смены даты приёма вперемежку, в конце
    - увольнение (бывает задним числом) и ещё действия. После каждой смены даты и в конце остаток
    сверяется на каждую дату. Отказы допустимы и ничего не меняют."""
    rng, seen = random.Random(seed), collections.Counter()
    first_hired = D(2025, 1, 1) + rng.randint(0, 420) * DAY
    february = [D(2023, 2, 28), D(2024, 2, 28), D(2024, 2, 29), D(2025, 2, 28), D(2026, 2, 28)]
    if rng.random() < 0.5:
        first_hired = rng.choice(february)
    person = await _person(session, first_hired)
    # Календарь загружен с 2025 года.
    case = person.case
    today = max(first_hired, D(2025, 1, 1)) + rng.randint(30, 500) * DAY
    _clock(monkeypatch, today)
    requests, dates = [], [first_hired]
    if imported:  # карточка заведена импортом: остаток на этот же день
        (await person.employee()).created_at = datetime.datetime(
            today.year, today.month, today.day, 9, tzinfo=datetime.UTC
        )
        person.card = today
        await person.import_balance(rng.randint(1, 40), today, case.kind)

    def absences(*statuses: str) -> list:
        return [r for r in requests if r.is_absence and r.status in statuses]

    async def move() -> None:
        kind = rng.choice(["days", "days", "years", "back", "february", "february", "february"])
        if kind == "days":
            hired = person.hired + rng.choice([-1, 1]) * rng.randint(1, 70) * DAY
        elif kind == "years":
            hired = plus_months(person.hired, 12 * rng.choice([-2, -1, 1]))
        elif kind == "february":
            # Чаще всего - прямой переход между 28 и 29 февраля.
            leap = [D(2020, 2, 29), D(2024, 2, 29)]
            hired = rng.choice(february if person.hired in leap else [*leap, *february])
        else:
            hired = rng.choice(dates)
        latest = [today, *(r.start_date for r in absences("pending", "approved"))]
        if person.last_day is not None:
            latest.append(person.last_day)
        if person.initial is not None and person.initial[0] < hired <= min(
            today, person.last_day or today
        ):
            with pytest.raises(BalanceConflictError):
                await person.move(hired, 1)
            seen["отказ: позже остатка"] += 1
            return
        if hired == person.hired or hired > min(latest):
            return
        entered = None
        if person.initial is not None:
            entered = rng.choice([person.initial[1], 0, rng.randint(0, 40), "7.25"])
            seen["введён остаток"] += 1
            seen["введено прежнее число"] += Decimal(entered) == person.initial[1]
        seen["сдвиг вперёд" if hired > person.hired else "сдвиг назад"] += 1
        seen["сдвиг на годы"] += kind == "years"
        days = {(day.month, day.day) for day in (person.hired, hired)}
        seen["переход 28/29 февраля"] += days == {(2, 28), (2, 29)}
        seen["возврат к прежней дате"] += kind == "back"
        seen["сдвиг при списаниях"] += bool(person.usages)
        await person.move(hired, entered)
        dates.append(hired)
        await check()

    async def check() -> None:
        days = [person.hired + rng.randint(-20, 500) * DAY for _ in range(3)]
        seen["даты"] += await person.check(today, days)

    async def submit() -> None:
        start = max(person.hired, today + rng.randint(-25, 70) * DAY)
        requests.append(await case.submit(rng.randint(1, 30), start))

    async def approve() -> None:
        pending = [r for r in requests if r.status == "pending"]
        if not pending:
            return
        request = await case.approve(rng.choice(pending))
        if request.related_request_id is not None:
            del person.usages[request.related_request_id]
        if request.is_absence:
            person.usages[request.id] = (min(today, request.start_date), request.quantity)
        seen["согласовано"] += 1

    async def cancel() -> None:
        if absences("approved"):
            requests.append(await case.cancel(rng.choice(absences("approved"))))

    async def transfer() -> None:
        if absences("approved"):
            chosen = rng.choice(absences("approved"))
            start = today + rng.randint(1, 60) * DAY
            requests.append(
                await case.transfer(chosen, start, rng.randint(1, int(chosen.quantity)))
            )

    async def adjust() -> None:
        end = today if person.last_day is None else min(today, person.last_day)
        on = person.hired + rng.randint(0, (end - person.hired).days) * DAY
        await person.adjust(rng.choice([-5, -2, 3, 6]), on)
        seen["корректировка"] += 1

    async def act(action) -> None:
        usages = dict(person.usages)
        if action is move:  # правка карточки коммитит сама
            await move()
            return
        try:
            async with session.begin_nested():
                await action()
        except LeaveRequestError:
            person.usages = usages
            seen["отказ"] += 1
        for request in requests:
            await session.refresh(request)

    actions = [submit, submit, approve, approve, approve, cancel, transfer, adjust, move, move]
    for _ in range(rng.randint(10, 18)):
        today += rng.randint(0, 25) * DAY
        _clock(monkeypatch, today)
        await act(rng.choice(actions))
    if rng.random() < 0.6:
        await person.fire(max(person.hired, today - rng.randint(0, 60) * DAY))
        seen["увольнение"] += 1
        await check()
        for _ in range(4):
            await act(rng.choice([approve, cancel, adjust, move]))
    await check()
    seen["истории"] += 1
    return seen


@pytest.mark.parametrize("seed", range(12))
async def test_the_total_on_every_day_is_the_accrual_by_the_new_date_and_the_events(
    db_session, monkeypatch, seed
) -> None:
    """`FR-BAL-003/2`: на любую дату общий остаток = начисление по нынешней дате приёма плюс все
    списания, возвраты и корректировки не позже неё, сколько бы раз дату приёма ни меняли."""
    seen = await random_history(db_session, monkeypatch, seed)
    assert seen["даты"] > 0


@pytest.mark.parametrize("seed", range(12))
async def test_the_total_with_an_initial_balance_is_the_entered_one_and_the_later_steps(
    db_session, monkeypatch, seed
) -> None:
    """`FR-BAL-003/3`, `FR-BAL-001/4`: на любую дату не раньше дня D общий остаток = введённый
    последним начальный остаток, шаги начисления по нынешней дате приёма позже D и прочие события;
    до D начисления нет."""
    seen = await random_history(db_session, monkeypatch, seed, imported=True)
    assert seen["даты"] > 0
