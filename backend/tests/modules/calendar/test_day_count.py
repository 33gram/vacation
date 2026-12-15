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
    DateOutOfRangeError,
    ProductionCalendarGapError,
    ProductionCalendarNotLoadedError,
    count_days,
    count_leave_days,
    end_date_for_count,
    find_end_date,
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


# --- обратный подсчёт: дата окончания по количеству дней (plan.md v1.45) -------------------------


def _year_calendar(year: int) -> dict[datetime.date, str]:
    """Календарь года для проверки инварианта: выходные - суббота и воскресенье, праздники - 1
    января, 1 и 9 мая и 31 декабря (праздники и в хвосте, и внутри периодов), остальное
    рабочее."""
    holidays = {(1, 1), (5, 1), (5, 9), (12, 31)}
    result: dict[datetime.date, str] = {}
    day = D(year, 1, 1)
    while day.year == year:
        if (day.month, day.day) in holidays:
            result[day] = "holiday"
        elif day.weekday() >= 5:
            result[day] = "weekend"
        else:
            result[day] = "working"
        day += datetime.timedelta(days=1)
    return result


@pytest.mark.parametrize(
    ("rule", "count", "expected"),
    [
        # С 1 мая 2026: пт-праздник, сб, вс, пн, вт, ср, чт, пт; 9 мая - сб-праздник.
        (COUNT_ALL, 5, D(2026, 5, 5)),
        (COUNT_WEEKENDS_ONLY, 4, D(2026, 5, 5)),
        (COUNT_NONE, 2, D(2026, 5, 5)),
        (COUNT_NONE, 5, D(2026, 5, 8)),
        (COUNT_WEEKENDS_ONLY, 1, D(2026, 5, 2)),
    ],
    ids=["all", "weekends_only", "none", "none_over_weekend", "weekends_only_first_is_weekend"],
)
def test_the_end_date_is_the_nth_counted_day(
    rule: str, count: int, expected: datetime.date
) -> None:
    assert end_date_for_count(D(2026, 5, 1), count, rule, _year_calendar(2026)) == expected


def test_a_holiday_in_the_tail_does_not_end_the_period() -> None:
    # 8 мая 2026 - пятница; 9 мая - праздник (суббота), 10 мая - воскресенье: период по правилу
    # `none` на 1 рабочий день от 8 мая кончается 8 мая, а не уходит в праздник.
    types = _year_calendar(2026)
    assert end_date_for_count(D(2026, 5, 8), 1, COUNT_NONE, types) == D(2026, 5, 8)
    # 2 рабочих дня: праздник и выходные внутри периода входят, концом становится понедельник
    # 11 мая.
    assert end_date_for_count(D(2026, 5, 8), 2, COUNT_NONE, types) == D(2026, 5, 11)


def test_a_period_may_start_on_a_day_that_is_not_counted() -> None:
    # Начало на празднике (1 мая): первый считаемый день по `none` - 4 мая.
    types = _year_calendar(2026)
    assert end_date_for_count(D(2026, 5, 1), 1, COUNT_NONE, types) == D(2026, 5, 4)


@pytest.mark.parametrize("rule", [COUNT_ALL, COUNT_WEEKENDS_ONLY, COUNT_NONE])
def test_the_invariant_the_end_date_derived_from_n_counts_exactly_n(rule: str) -> None:
    # ГЛАВНЫЙ тест: обратный подсчёт связан с прямым. Для каждого начала года (в том числе праздник
    # и выходной) и каждого N от 1 до 40 прямой подсчёт периода «начало - выведенный конец» даёт
    # ровно N, а конец - считаемый день (для `all` - любой).
    types = _year_calendar(2026) | _year_calendar(2027)
    for offset in range(0, 330, 7):
        start = D(2026, 1, 1) + datetime.timedelta(days=offset)
        for n in range(1, 41):
            end = end_date_for_count(start, n, rule, types)
            assert count_days(start, end, rule, types) == n, (rule, start, n, end)
            if rule != COUNT_ALL:
                assert count_days(end, end, rule, types) == 1, (rule, start, n, end)


def test_the_reverse_count_is_a_loud_refusal_on_a_gap_and_on_a_non_positive_count() -> None:
    types = {D(2026, 5, 1): "working"}
    with pytest.raises(ProductionCalendarGapError) as excinfo:
        end_date_for_count(D(2026, 5, 1), 3, COUNT_NONE, types)
    assert "02.05.2026" in str(excinfo.value)
    for bad in (0, -1):
        with pytest.raises(ValueError):
            end_date_for_count(D(2026, 5, 1), bad, COUNT_ALL)
    with pytest.raises(ValueError):
        end_date_for_count(D(2026, 5, 1), 1, "sometimes", types)


async def test_the_reader_finds_the_end_date_over_the_turn_of_the_year(db_session) -> None:
    await _load(db_session, _year_calendar(2026) | _year_calendar(2027))

    # 28 рабочих дней от 21 декабря 2026 через Новый год.
    end = await find_end_date(db_session, D(2026, 12, 21), 28, COUNT_NONE)

    types = _year_calendar(2026) | _year_calendar(2027)
    assert count_days(D(2026, 12, 21), end, COUNT_NONE, types) == 28
    assert end.year == 2027


async def test_the_reverse_count_into_a_year_that_is_not_loaded_is_a_loud_refusal(
    db_session,
) -> None:
    await _load(db_session, _year_calendar(2026))

    with pytest.raises(ProductionCalendarNotLoadedError) as excinfo:
        await find_end_date(db_session, D(2026, 12, 21), 28, COUNT_NONE)

    assert str(excinfo.value) == "Производственный календарь на 2027 год не загружен"


async def test_the_reverse_count_by_all_does_not_read_the_calendar(db_session) -> None:
    assert await find_end_date(db_session, D(2031, 1, 1), 14, COUNT_ALL) == D(2031, 1, 14)


# --- предельные даты (plan.md v1.46): OverflowError превращается в отказ ------------------------


def test_the_reverse_count_past_the_last_date_is_a_refusal_not_an_overflow() -> None:
    last = D(9999, 12, 31)
    assert end_date_for_count(D(9999, 12, 20), 12, COUNT_ALL) == last  # ровно до предела можно
    with pytest.raises(DateOutOfRangeError) as excinfo:
        end_date_for_count(D(9999, 12, 20), 13, COUNT_ALL)
    assert "31.12.9999" in str(excinfo.value)

    types = {D(9999, 12, 29) + datetime.timedelta(days=i): "working" for i in range(3)}
    assert end_date_for_count(D(9999, 12, 29), 3, COUNT_NONE, types) == last
    with pytest.raises(DateOutOfRangeError):
        end_date_for_count(D(9999, 12, 29), 4, COUNT_NONE, types)  # 4-го считаемого дня нет


def test_the_direct_count_at_the_last_date_does_not_overflow() -> None:
    types = {D(9999, 12, 30): "working", D(9999, 12, 31): "working"}

    assert count_days(D(9999, 12, 30), D(9999, 12, 31), COUNT_ALL) == 2
    assert count_days(D(9999, 12, 30), D(9999, 12, 31), COUNT_NONE, types) == 2
