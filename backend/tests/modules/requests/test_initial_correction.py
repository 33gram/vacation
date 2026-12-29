"""Начальный остаток при смене даты приёма (T-M3-46, `FR-BAL-003/3`, `/6`, `FR-BAL-001/4`; раздел 13
п. 87-89): что пишется в журнал и какой остаток получается. Правила самой правки карточки (отказы,
права, ответ API) - `tests/modules/employees/test_hire_date_initial_balance.py`, свойство на
случайных историях - `test_hire_date_with_usage.py`, его модель начисления взята и сюда."""

from __future__ import annotations

import datetime
from decimal import Decimal

import pytest
import sqlalchemy as sa

from app.models.leave_balance_entry import (
    ACCRUAL,
    INITIAL_CORRECTION,
    INITIAL_IMPORT,
    RECALCULATION,
    LeaveBalanceEntry,
)
from app.modules.balances.service import (
    accrue_before_read,
    get_display_balances,
    get_initial_balance,
)
from tests.modules.requests.helpers import kind_by_code
from tests.modules.requests.test_hire_date_with_usage import Person, _person
from tests.modules.requests.test_leave_usage import DAY, D, _clock

HIRED, ON, TODAY = D(2026, 3, 1), D(2026, 6, 10), D(2026, 11, 16)
MOVED = D(2026, 3, 12)


async def imported(
    session, monkeypatch, hired: datetime.date = HIRED, quantity: int | None = 5
) -> Person:
    """Карточка заведена 10.06.2026 с остатком `quantity` на этот день; сегодня 16.11.2026."""
    person = await _person(session, hired)
    (await person.employee()).created_at = datetime.datetime(2026, 6, 10, 9, tzinfo=datetime.UTC)
    person.card = ON
    _clock(monkeypatch, ON)
    if quantity is not None:
        await person.import_balance(quantity, ON, person.case.kind)
    _clock(monkeypatch, TODAY)
    return person


async def entries(person: Person, *kinds: str) -> list[LeaveBalanceEntry]:
    rows = await person.session.scalars(
        sa.select(LeaveBalanceEntry)
        .where(
            LeaveBalanceEntry.employee_id == person.case.ctx.employee_id,
            LeaveBalanceEntry.entry_type.in_(kinds),
        )
        .order_by(LeaveBalanceEntry.id)
    )
    return list(rows)


@pytest.mark.parametrize(
    ("hired", "quantity", "entered", "before", "after"),
    [
        (HIRED, 5, 5, 19, "16.67"),
        (HIRED, 5, 4, 19, "15.67"),
        (HIRED, 5, 0, 19, "11.67"),
        (HIRED, 5, "7.25", 19, "18.92"),
        (D(2020, 3, 1), 60, 5, 74, "16.67"),  # находка 3 ревью PR #223
    ],
)
async def test_the_entered_balance_replaces_the_old_one(
    db_session, monkeypatch, hired, quantity, entered, before, after
) -> None:
    """`FR-BAL-003/3`: остаток на 10.06.2026, верная дата приёма 12.03.2026. Начальный остаток снят
    с прежнего рабочего года и занесён на новый, импорт не тронут; «за рабочий год» и «всего» -
    одно число."""
    person = await imported(db_session, monkeypatch, hired, quantity)
    [event] = await entries(person, INITIAL_IMPORT)
    row = (event.quantity, event.entry_date, event.working_year_start)

    change = await person.move(MOVED, entered)

    assert (change.as_of, change.before, change.after) == (TODAY, before, Decimal(after))
    assert (change.has_initial_balance, change.has_adjustments) == (True, False)
    assert await person.case.total(TODAY) == Decimal(after)
    assert (event.quantity, event.entry_date, event.working_year_start) == row
    written = await entries(person, INITIAL_CORRECTION)
    moved_to = [] if entered == 0 else [(MOVED, Decimal(entered))]
    assert [(e.working_year_start, e.quantity) for e in written] == [
        (event.working_year_start, -quantity),
        *moved_to,
    ]
    assert {(e.entry_date, e.actor_account_id) for e in written} == {
        (ON, person.case.ctx.hr_account_id)
    }
    shown = await get_display_balances(
        db_session,
        person.case.ctx.employee_id,
        person.case.kind.id,
        current_year_start=MOVED,
        as_of=TODAY,
    )
    assert (shown.by_year[MOVED], shown.total) == (Decimal(after), Decimal(after))
    await person.check(TODAY, [ON])


@pytest.mark.parametrize(
    ("hired", "quantity", "moved", "entered", "before", "after"),
    [
        (D(2020, 3, 1), 60, HIRED, 5, 74, 19),  # С2: на целые годы вперёд
        (HIRED, 5, D(2020, 3, 1), 60, 19, 74),  # и назад
        (HIRED, 5, D(2025, 12, 5), 5, 19, "16.67"),  # сдвиг назад, другой рабочий год
        (HIRED, 5, ON, 5, 19, "16.67"),  # D - первый день работы
        (HIRED, 5, ON - DAY, 5, 19, "16.67"),  # D - второй
    ],
)
async def test_the_balance_after_other_shifts(
    db_session, monkeypatch, hired, quantity, moved, entered, before, after
) -> None:
    """`FR-BAL-003/3`, `FR-BAL-001/4`: до D закрыто, шаги позже D начисляются по новой дате."""
    person = await imported(db_session, monkeypatch, hired, quantity)

    change = await person.move(moved, entered)

    assert (change.before, change.after) == (Decimal(before), Decimal(after))
    await person.check(TODAY, [ON, D(2026, 8, 1)])


async def test_several_changes_in_a_row_and_the_way_back(db_session, monkeypatch) -> None:
    """`FR-BAL-003/3`: действующее значение - импорт и ВСЕ уточнения; возврат к прежней дате и
    прежнему числу возвращает прежний остаток."""
    person = await imported(db_session, monkeypatch)

    for moved, entered, total in [
        (MOVED, 4, "15.67"),
        (D(2026, 2, 3), 9, "20.67"),
        (D(2025, 2, 3), 9, "20.67"),
        (HIRED, 5, "19.00"),
    ]:
        change = await person.move(moved, entered)
        assert change.after == Decimal(total) == person.expected(TODAY)
        initial = await get_initial_balance(db_session, person.case.ctx.employee_id)
        assert (initial.on_date, initial.quantity) == (ON, entered)
        await person.check(TODAY, [ON])

    # Третья смена - на целый год: рабочий год дня остатка тот же, число прежнее, событий нет.
    written = await entries(person, INITIAL_CORRECTION)
    assert [(e.working_year_start, e.quantity) for e in written] == [
        (HIRED, -5),
        (MOVED, 4),
        (MOVED, -4),
        (D(2026, 2, 3), 9),
        (D(2026, 2, 3), -9),
        (HIRED, 5),
    ]


@pytest.mark.parametrize(
    ("hired", "on"),
    [
        (HIRED, ON),
        (HIRED, HIRED),
        (D(2020, 3, 1), D(2026, 2, 28)),  # последний день рабочего года
        (D(2020, 3, 1), D(2026, 3, 1)),  # первый
        (D(2024, 2, 29), D(2026, 2, 28)),
        (D(2024, 2, 29), D(2026, 2, 27)),
        (D(2023, 8, 31), D(2026, 6, 10)),
    ],
)
async def test_without_a_new_hire_date_the_cover_is_the_year_of_the_event(
    db_session, monkeypatch, hired, on
) -> None:
    """`FR-BAL-001/4`: пока дата приёма прежняя, рабочий год, выведенный из даты остатка, - тот же,
    к которому импорт отнёс событие, и остаток на каждую дату прежний (по независимой модели)."""
    person = await _person(db_session, hired)
    (await person.employee()).created_at = datetime.datetime(
        on.year, on.month, on.day, 9, tzinfo=datetime.UTC
    )
    person.card = on
    _clock(monkeypatch, on)
    await person.import_balance(5, on, person.case.kind)
    _clock(monkeypatch, TODAY)
    [event] = await entries(person, INITIAL_IMPORT)

    await person.check(TODAY, [])

    accruals = await entries(person, ACCRUAL)
    assert event.working_year_start <= on < event.working_year_end
    assert min(e.working_year_start for e in accruals) >= event.working_year_start
    assert min(e.entry_date for e in accruals) > on


@pytest.mark.parametrize(
    ("moved", "after"),
    [
        (D(2020, 6, 10), "1.67"),
        (D(2020, 6, 11), "29.67"),
        (D(2020, 7, 1), "29.67"),
        (D(2021, 3, 1), "11.00"),
    ],
)
async def test_a_working_year_that_starts_to_accrue_is_shown_by_before_and_after(
    db_session, monkeypatch, moved, after
) -> None:
    """`FR-BAL-003/6`, п. 88 (С1): приём 01.03.2020, карточка с 10.06.2026, корректировка -10. Год,
    который из-за сдвига кончается после появления карточки, начисляется."""
    person = await imported(db_session, monkeypatch, D(2020, 3, 1), None)
    await person.adjust(-10, ON)

    change = await person.move(moved)

    assert (change.before, change.after) == (11, Decimal(after))
    assert (change.has_initial_balance, change.has_adjustments) == (False, True)


async def test_the_balance_before_counts_the_unrecorded_accrual_and_writes_nothing(
    db_session, monkeypatch
) -> None:
    """`FR-BAL-003/6`: остаток никто не открывал, в журнале только импорт. «До» - 19,00, а
    начисления по прежней дате приёма в журнале так и нет: ни шагов, ни закрывающих их зеркал."""
    person = await imported(db_session, monkeypatch)
    assert await entries(person, ACCRUAL) == []

    change = await person.move(MOVED, 5)

    assert change.before == 19
    assert {e.working_year_start for e in await entries(person, ACCRUAL, RECALCULATION)} == {MOVED}


@pytest.mark.parametrize("last_day", [D(2027, 1, 31), D(2033, 1, 31)])
async def test_the_day_shown_before_a_future_dismissal_is_today(
    db_session, monkeypatch, last_day
) -> None:
    """`FR-BAL-003/6` (`PR #223 review`, находка 2): увольнение ещё впереди - числа на сегодня, а не
    прогноз."""
    person = await imported(db_session, monkeypatch)
    today = D(2026, 12, 29)
    _clock(monkeypatch, today)
    before = person.expected(today)
    await person.fire(last_day)

    change = await person.move(MOVED, 5)

    assert (change.as_of, change.before, change.after) == (today, before, person.expected(today))


async def test_a_dismissal_before_the_day_of_the_balance_hides_the_entered_value(
    db_session, monkeypatch
) -> None:
    """Граница (`PR #223 review`, находка 4): ввод обязателен, но остаток на дату увольнения он не
    меняет - начальный остаток датирован позже."""
    person = await imported(db_session, monkeypatch)
    await person.fire(D(2026, 5, 31))
    with pytest.raises(ValueError, match="^initial_balance: "):
        await person.move(MOVED)

    change = await person.move(MOVED, 4)

    assert (change.as_of, change.before, change.after) == (D(2026, 5, 31), 0, 0)


async def test_the_day_shown_to_a_dismissed_employee_is_the_last_one(
    db_session, monkeypatch
) -> None:
    """`FR-BAL-003/6`: у уволенного обе величины - на дату увольнения."""
    person = await imported(db_session, monkeypatch)
    last_day = D(2026, 9, 20)
    await person.fire(last_day)

    change = await person.move(MOVED, 5)

    # Шагов позже 10.06 до 20.09: по прежней дате три (16.06, 16.07 и так далее), по новой - три.
    assert change.as_of == last_day
    assert (change.before, change.after) == (Decimal("14.33"), person.expected(last_day))
    assert change.after == await person.case.total(last_day)


async def test_the_initial_balance_of_time_off_needs_no_input(db_session, monkeypatch) -> None:
    """`FR-BAL-003/3`: отгулы не начисляются, ввод не нужен, остаток прежний, напоминания нет."""
    person = await imported(db_session, monkeypatch, quantity=None)
    time_off = await kind_by_code(db_session, "time_off")
    await person.import_balance(5, ON, time_off)

    change = await person.move(MOVED)

    assert change.has_initial_balance is False
    rows = await entries(person, INITIAL_IMPORT, INITIAL_CORRECTION)
    assert [(e.leave_type_id, e.quantity, e.working_year_start) for e in rows] == [
        (time_off.id, 5, HIRED)
    ]


async def test_reading_again_writes_nothing_more(db_session, monkeypatch) -> None:
    """`FR-BAL-001/4`: после смены даты приёма повторное начисление ничего не добавляет."""
    person = await imported(db_session, monkeypatch)
    await person.move(MOVED, 4)
    count = len(await entries(person, ACCRUAL))

    await accrue_before_read(db_session, employee_id=person.case.ctx.employee_id, as_of=TODAY)

    assert len(await entries(person, ACCRUAL)) == count
