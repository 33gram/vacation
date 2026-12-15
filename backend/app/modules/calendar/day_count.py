"""Подсчёт количества дней отсутствия по производственному календарю (T-M3-05, `FR-REQ-001`).

ЧИСТАЯ арифметика (`count_days`: без сессии, без `float`, на входе даты и словарь типов дней) плюс
читатель (`load_day_types`) и их связка (`count_leave_days`). Правило - по
`leave_types.counted_non_working_days` (раздел 6 требований):
- `all` - в количество входят ВСЕ календарные дни периода; календарь не читается и не нужен;
- `weekends_only` - выходные входят, праздничные нет (ст. 120 ТК РФ, ежегодные отпуска);
- `none` - только рабочие дни.
Период через границу года считается по обоим годам.

ОБРАТНЫЙ ПОДСЧЁТ (`end_date_for_count`, `find_end_date`; `plan.md` v1.45, `FR-REQ-001`: «или
количества дней»): дата окончания - N-й СЧИТАЕМЫЙ день периода по тому же правилу; для `all` это
начало + N - 1, для `weekends_only` и `none` - идти по календарю, пока не набрано N считаемых дней.
Несчитаемые дни внутри периода в него входят, но концом периода не становятся. Предикат «день
считается» (`is_counted`) ОДИН на прямой и обратный подсчёт - не вторая арифметика; инвариант:
`count_days(start, end_date_for_count(start, n, ...), ...) == n`.

Единицу вида (`unit`) функция не знает: для
часового вида количество вводит человек (`FR-DAYOFF-001`) и из дат не выводится - вызывающий
сюда не обращается.

ГРОМКИЙ ОТКАЗ при незагруженном календаре (`plan.md` §4, v1.44): год без единой записи
(`ProductionCalendarNotLoadedError`) и дата периода, которой нет в загруженном году
(`ProductionCalendarGapError`), - отказ, а не подсчёт по дням недели: он соврал бы на праздниках,
и неверное количество потом списывается с остатка. Календарь читается через существующий
`production_calendar_service.get_year` (второго читателя таблицы нет).
"""

from __future__ import annotations

import datetime
from collections.abc import Mapping

from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.admin.production_calendar_service import get_year

COUNT_ALL = "all"
COUNT_WEEKENDS_ONLY = "weekends_only"
COUNT_NONE = "none"

DAY_WORKING = "working"
DAY_WEEKEND = "weekend"
DAY_HOLIDAY = "holiday"


class ProductionCalendarNotLoadedError(Exception):
    """В производственном календаре нет ни одной записи на год периода."""

    def __init__(self, year: int) -> None:
        self.year = year
        super().__init__(f"Производственный календарь на {year} год не загружен")


class DateOutOfRangeError(ValueError):
    """Дата окончания, выведенная по количеству дней, выходит за предел допустимых дат (31.12.9999).
    Перехват `OverflowError` арифметики дат (`plan.md` §4 v1.46): необработанное исключение дало бы
    ответ 500, а граница `datetime.date` одна, и её значение вторым местом не дублируется."""

    def __init__(self) -> None:
        super().__init__(
            "Дата окончания выходит за предел допустимых дат (31.12.9999): "
            "уменьшите количество дней"
        )


class ProductionCalendarGapError(Exception):
    """Год загружен, но в нём нет даты периода (календарь загружен неполно)."""

    def __init__(self, date: datetime.date) -> None:
        self.date = date
        super().__init__(f"В производственном календаре нет даты {date:%d.%m.%Y}")


def is_counted(day_type: str, counted_non_working_days: str) -> bool:
    """Входит ли день типа `day_type` в количество по правилу вида (для `all` не зовётся: там
    входят все дни)."""
    if day_type == DAY_WORKING:
        return True
    return day_type == DAY_WEEKEND and counted_non_working_days == COUNT_WEEKENDS_ONLY


def count_days(
    start: datetime.date,
    end: datetime.date,
    counted_non_working_days: str,
    day_types: Mapping[datetime.date, str] | None = None,
) -> int:
    """Количество дней периода [start, end] включительно по правилу вида. `day_types` - тип каждого
    дня периода; для `all` не нужен. Нет даты периода в `day_types` -
    `ProductionCalendarGapError`."""
    if end < start:
        raise ValueError("Дата окончания раньше даты начала")
    total = (end - start).days + 1
    if counted_non_working_days == COUNT_ALL:
        return total
    if counted_non_working_days not in (COUNT_WEEKENDS_ONLY, COUNT_NONE):
        raise ValueError(f"Неизвестное правило подсчёта: {counted_non_working_days!r}")
    if day_types is None:
        day_types = {}
    counted = 0
    for offset in range(total):
        day = start + datetime.timedelta(days=offset)
        day_type = day_types.get(day)
        if day_type is None:
            raise ProductionCalendarGapError(day)
        if is_counted(day_type, counted_non_working_days):
            counted += 1
    return counted


def end_date_for_count(
    start: datetime.date,
    count: int,
    counted_non_working_days: str,
    day_types: Mapping[datetime.date, str] | None = None,
) -> datetime.date:
    """Дата окончания периода, начатого `start`, в котором считаемых дней ровно `count`: N-й
    считаемый день. `count` не больше нуля - `ValueError`. Для `all` календарь не нужен. Нет
    даты в `day_types` на пути подсчёта - `ProductionCalendarGapError`."""
    if count <= 0:
        raise ValueError("Количество дней должно быть больше нуля")
    if counted_non_working_days == COUNT_ALL:
        try:
            return start + datetime.timedelta(days=count - 1)
        except OverflowError as error:
            raise DateOutOfRangeError() from error
    if counted_non_working_days not in (COUNT_WEEKENDS_ONLY, COUNT_NONE):
        raise ValueError(f"Неизвестное правило подсчёта: {counted_non_working_days!r}")
    if day_types is None:
        day_types = {}
    counted = 0
    day = start
    while True:
        day_type = day_types.get(day)
        if day_type is None:
            raise ProductionCalendarGapError(day)
        if is_counted(day_type, counted_non_working_days):
            counted += 1
            if counted == count:
                return day
        try:
            day += datetime.timedelta(days=1)
        except OverflowError as error:
            raise DateOutOfRangeError() from error


async def load_day_types(
    session: AsyncSession, start: datetime.date, end: datetime.date
) -> dict[datetime.date, str]:
    """Типы дней периода из производственного календаря, по каждому году периода. Год без записей -
    `ProductionCalendarNotLoadedError`. Даты, которых в загруженном году нет, в словарь не попадают
    (их назовёт `count_days`)."""
    result: dict[datetime.date, str] = {}
    for year in range(start.year, end.year + 1):
        rows = await get_year(session, year)
        if not rows:
            raise ProductionCalendarNotLoadedError(year)
        for row in rows:
            if start <= row.date <= end:
                result[row.date] = row.day_type
    return result


async def count_leave_days(
    session: AsyncSession,
    start: datetime.date,
    end: datetime.date,
    counted_non_working_days: str,
) -> int:
    """Количество дней периода по правилу вида: календарь читается, только если правило его
    требует (не `all`)."""
    if counted_non_working_days == COUNT_ALL:
        return count_days(start, end, COUNT_ALL)
    day_types = await load_day_types(session, start, end)
    return count_days(start, end, counted_non_working_days, day_types)


async def find_end_date(
    session: AsyncSession,
    start: datetime.date,
    count: int,
    counted_non_working_days: str,
) -> datetime.date:
    """Дата окончания по количеству дней: календарь читается по годам, В КОТОРЫЕ уходит подсчёт
    (год загружается, когда чистая функция упёрлась в его дату). Год без записей -
    `ProductionCalendarNotLoadedError` (тот же громкий отказ, что при прямом подсчёте); дата,
    которой нет в загруженном году, - `ProductionCalendarGapError`."""
    if counted_non_working_days == COUNT_ALL:
        return end_date_for_count(start, count, COUNT_ALL)
    day_types: dict[datetime.date, str] = {}
    loaded: set[int] = set()
    while True:
        try:
            return end_date_for_count(start, count, counted_non_working_days, day_types)
        except ProductionCalendarGapError as gap:
            year = gap.date.year
            if year in loaded:
                raise
            rows = await get_year(session, year)
            if not rows:
                raise ProductionCalendarNotLoadedError(year) from gap
            day_types.update({row.date: row.day_type for row in rows})
            loaded.add(year)
