"""Подсчёт количества дней отсутствия (T-M3-05, `FR-REQ-001`, `plan.md` §4 v1.44).

Чистая арифметика проверяется на словаре типов дней без базы; читатель и связка - на записях
производственного календаря, которые тест добавляет сам (в тестовой базе календарь пуст).
"""

from __future__ import annotations

import datetime

import pytest

from app.models.production_calendar_day import ProductionCalendarDay
from app.modules.calendar.day_count import (
    COUNT_ALL,
    COUNT_NONE,
    COUNT_WEEKENDS_ONLY,
    ProductionCalendarGapError,
    ProductionCalendarNotLoadedError,
    count_days,
    count_leave_days,
    load_day_types,
)

D = datetime.date
# Пятница-праздник, суббота, воскресенье, понедельник, вторник: период с праздником и выходными.
START, END = D(2026, 5, 1), D(2026, 5, 5)
DAY_TYPES = {
    D(2026, 5, 1): "holiday",
    D(2026, 5, 2): "weekend",
    D(2026, 5, 3): "weekend",
    D(2026, 5, 4): "working",
    D(2026, 5, 5): "working",
}


@pytest.mark.parametrize(
    ("rule", "expected"),
    [(COUNT_ALL, 5), (COUNT_WEEKENDS_ONLY, 4), (COUNT_NONE, 2)],
    ids=["all", "weekends_only", "none"],
)
def test_the_rule_of_the_kind_decides_which_days_are_counted(rule: str, expected: int) -> None:
    # `all` - все дни периода; `weekends_only` - выходные входят, праздник нет (ст. 120 ТК РФ);
    # `none` - только рабочие дни.
    assert count_days(START, END, rule, DAY_TYPES) == expected


def test_all_needs_no_calendar_at_all() -> None:
    assert count_days(START, END, COUNT_ALL) == 5


def test_a_one_day_period_counts_one_day_by_the_rule() -> None:
    assert count_days(D(2026, 5, 1), D(2026, 5, 1), COUNT_ALL) == 1
    assert count_days(D(2026, 5, 1), D(2026, 5, 1), COUNT_NONE, DAY_TYPES) == 0
    assert count_days(D(2026, 5, 2), D(2026, 5, 2), COUNT_WEEKENDS_ONLY, DAY_TYPES) == 1


def test_a_period_over_the_turn_of_the_year_is_counted_by_both_years() -> None:
    types = {
        D(2026, 12, 31): "working",
        D(2027, 1, 1): "holiday",
        D(2027, 1, 2): "holiday",
        D(2027, 1, 4): "working",
    }
    types[D(2027, 1, 3)] = "weekend"

    assert count_days(D(2026, 12, 31), D(2027, 1, 4), COUNT_ALL) == 5
    assert count_days(D(2026, 12, 31), D(2027, 1, 4), COUNT_WEEKENDS_ONLY, types) == 3
    assert count_days(D(2026, 12, 31), D(2027, 1, 4), COUNT_NONE, types) == 2


def test_a_date_missing_from_the_calendar_is_a_loud_refusal_naming_it() -> None:
    types = dict(DAY_TYPES)
    del types[D(2026, 5, 4)]

    with pytest.raises(ProductionCalendarGapError) as excinfo:
        count_days(START, END, COUNT_NONE, types)

    assert "04.05.2026" in str(excinfo.value)


def test_the_end_before_the_start_and_an_unknown_rule_are_refused() -> None:
    with pytest.raises(ValueError):
        count_days(END, START, COUNT_ALL)
    with pytest.raises(ValueError):
        count_days(START, END, "sometimes", DAY_TYPES)


def test_the_result_is_an_integer_not_a_float() -> None:
    assert isinstance(count_days(START, END, COUNT_WEEKENDS_ONLY, DAY_TYPES), int)


async def _load(session, days: dict[datetime.date, str]) -> None:
    session.add_all([ProductionCalendarDay(date=d, day_type=t) for d, t in days.items()])
    await session.flush()


async def test_the_reader_takes_the_types_of_the_period_from_the_calendar(db_session) -> None:
    await _load(db_session, DAY_TYPES | {D(2026, 5, 6): "working"})

    types = await load_day_types(db_session, START, END)

    assert types == DAY_TYPES  # день вне периода (6 мая) не попал


async def test_the_reader_reads_both_years_of_a_period_over_the_turn_of_the_year(
    db_session,
) -> None:
    await _load(
        db_session,
        {
            D(2026, 12, 31): "working",
            D(2027, 1, 1): "holiday",
        },
    )

    types = await load_day_types(db_session, D(2026, 12, 31), D(2027, 1, 1))

    assert types == {D(2026, 12, 31): "working", D(2027, 1, 1): "holiday"}


async def test_a_year_that_is_not_loaded_is_a_loud_refusal_naming_the_year(db_session) -> None:
    # Календарь 2026 загружен, 2027 - нет: период через границу года отказывает на 2027.
    await _load(db_session, {D(2026, 12, 31): "working"})

    with pytest.raises(ProductionCalendarNotLoadedError) as excinfo:
        await count_leave_days(db_session, D(2026, 12, 31), D(2027, 1, 2), COUNT_NONE)

    assert str(excinfo.value) == "Производственный календарь на 2027 год не загружен"
    assert excinfo.value.year == 2027


async def test_a_partly_loaded_year_refuses_on_the_missing_date(db_session) -> None:
    await _load(db_session, {D(2026, 5, 1): "holiday", D(2026, 5, 2): "weekend"})

    with pytest.raises(ProductionCalendarGapError) as excinfo:
        await count_leave_days(db_session, D(2026, 5, 1), D(2026, 5, 3), COUNT_WEEKENDS_ONLY)

    assert "03.05.2026" in str(excinfo.value)


async def test_the_rule_all_does_not_read_the_calendar_so_an_unloaded_year_does_not_matter(
    db_session,
) -> None:
    # Календарь пуст: для `all` он ничего не меняет, поэтому отказа нет.
    assert await count_leave_days(db_session, D(2031, 1, 1), D(2031, 1, 14), COUNT_ALL) == 14


async def test_the_connected_count_follows_the_rule_on_the_loaded_calendar(db_session) -> None:
    await _load(db_session, DAY_TYPES)

    assert await count_leave_days(db_session, START, END, COUNT_ALL) == 5
    assert await count_leave_days(db_session, START, END, COUNT_WEEKENDS_ONLY) == 4
    assert await count_leave_days(db_session, START, END, COUNT_NONE) == 2
