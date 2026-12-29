"""Остаток отпуска: начисление, ручная корректировка и чтение (T-M2-05,
T-M2-08, `FR-BAL-001`, `FR-BAL-002`, `FR-BAL-004`).

Остаток — СУММА `quantity` событий журнала `leave_balance_entries`
(`plan.md` §4); агрегирующей таблицы нет.

ЕДИНСТВЕННОЕ МЕСТО ВЫЧИСЛЕНИЯ ОСТАТКА — `get_balances_by_working_year` ниже
(`get_balance` и `get_total_balance` берут числа у неё). Начисление
(`T-M2-05`), перерасчёт (`T-M2-07`), эндпоинты (`T-M2-11`), отчёты
(`T-M6-03`) и списание по заявке (`record_usage`) получают остаток только
через неё и свои события пишут только через функции этого модуля, а не
собственной суммой по таблице и не прямой вставкой. По рабочим годам экран
и отчёты показывают его через `get_display_balances` (`FR-BAL-002/3`). Это свойство проверяет
`tests/modules/balances/test_balance_journal_guard.py` (на таблицу
ссылается только этот модуль и модель); границы проверки названы там.

ЖУРНАЛ ДОБАВЛЯЕМЫЙ: в модуле нет путей `UPDATE`/`DELETE`; исправление —
новое событие. Запрет на уровне прав БД — `NFR-AUDIT-001` (M6), здесь его
нет.

ТРАНЗАКЦИЯ. Функции записи только `flush`-ят, `commit` делает вызывающий:
начальные остатки при импорте (`T-M1-36`) пишутся вместе с карточкой
сотрудника одной транзакцией, а не по одному коммиту на событие.

УВОЛЬНЕНИЕ (`FR-EMP-004/5`, `T-M1-37`). `record_termination_closeout` пишет отметку
`termination_closeout` с `quantity` = 0: остаток она не меняет, начисленным не считается (в
`ALREADY_ACCRUED_ENTRY_TYPES` не входит) и пересчёт при смене даты приёма не блокирует.
Остаток уволенного - обычная сумма событий на дату увольнения; дату чтения ограничивает слой
API (`router.py`), функции этого модуля её не ограничивают.

НАЧИСЛЕНИЕ (T-M2-05, `T-M2-21`). `accrue_leave` пишет по событию `accrual` на
КАЖДЫЙ ещё не записанный шаг накопления рабочего года (`accrual.accrual_steps`),
датированному днём шага. Количество шага — РАЗНОСТЬ между тем, сколько должно
быть начислено к шагу (нарастающий итог шагов), и тем, что уже начислено за этот
рабочий год (сумма событий `accrual` и `recalculation`). Шаг, у которого
разность не больше нуля, НЕ пишется (`CHECK` требует `accrual` > 0, а
уменьшение накопленного — это `recalculation`, `T-M2-07`). Поэтому повторный
вызов на ту же дату ничего не пишет, а вызов на более позднюю — только новые шаги.
Сумма уже начисленного — это не остаток (остаток включает списания и корректировки)
и ему не конкурент: единственное место вычисления остатка по-прежнему одно.

НАЧАЛЬНЫЙ ОСТАТОК (`FR-BAL-001/4`, `T-M1-36`). Рабочий год, в который попадает дата
`initial_import` по нынешней дате приёма (`T-M3-46`), закрыт для начисления ДО даты остатка: шаги
с датой не позже неё покрыты (покрытие — накопленное на последнем таком шаге, а НЕ сумма остатка
из журнала: HR-число может быть меньше вычисленного, и тогда шаги до даты были бы записаны заново),
шаги позже неё идут обычным порядком. Годы ДО года остатка закрыты целиком
(`AccrualClosedError`). ГРАНИЦА: покрытие считается по ДЕЙСТВУЮЩЕЙ норме, а занесённое число —
по норме на момент выгрузки; смена нормы посреди года (`T-M1-64`) складывает год из двух норм.

СПИСАНИЕ ПО ЗАЯВКЕ (`FR-BAL-005`, `T-M3-34`). `record_usage` и `record_usage_reversal` зовёт одно
место - согласование заявки (`requests/decision.py`), под замком строки сотрудника. Заявок этот
модуль не читает: даты, количество и `id` передаёт вызывающий.

ГРАНИЦА `FR-BAL-004` (правило 8). Критерий требует причину И запись в
журнале аудита. Причину закрывает журнал событий (она обязательна на
уровне БД и сервиса); `audit_log` появится в M6 (`T-M6-02`), и вторая
половина критерия этим модулем НЕ закрыта.
"""

from __future__ import annotations

import datetime
import zoneinfo
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.employee import Employee
from app.models.leave_balance_entry import (
    ACCRUAL,
    INITIAL_CORRECTION,
    INITIAL_IMPORT,
    MANUAL_ADJUSTMENT,
    RECALCULATION,
    TERMINATION_CLOSEOUT,
    USAGE,
    USAGE_REVERSAL,
    LeaveBalanceEntry,
)
from app.models.leave_type import LeaveType
from app.modules.balances.accrual import (
    MONTHS_IN_YEAR,
    accrual_steps,
    compute_accrual,
    is_working_year_start,
    working_year_containing,
    working_year_start_on,
    working_year_starts,
)
from app.modules.business_rules.business_day import (
    business_date_of,
    business_today,
    business_zone,
)
from app.modules.business_rules.service import (
    ANNUAL_LEAVE_DAYS,
    MONTH_ROUNDING_THRESHOLD_DAYS,
    get_ints,
)

# Начисление работает с ОСНОВНЫМ оплачиваемым отпуском: норма `annual_leave_days`
# (`BR-1`) - его норма. Когда норма станет зависеть от вида (удлинённый и
# дополнительный отпуск - за границами MVP, `A-3.1`), менять надо это место и
# выбор нормы в `accrue_leave`.
MAIN_LEAVE_TYPE_CODE = "annual_paid"
# Предел горизонта прогноза (`FR-BAL-002/2`, `T-M2-33`): дальше пяти лет от бизнес-дня запрос
# отклоняется. Технический предел, а не норма раздела 5: защищает от абсурдной даты (запрос
# на сотни лет вперёд), а не от стоимости - она определяется стажем сотрудника, не горизонтом.
FORECAST_HORIZON_YEARS = 5

# Типы событий, которые `accrue_leave` считает "уже начисленным" (T-M2-07,
# решения ВЫВЕДЕНЫ):
#   - `accrual` - само начисление;
#   - `recalculation` - пересчёт правит именно начисленное право; если не считать
#     его, следующее начисление записало бы ту же разность второй раз;
#   - `initial_import` НЕ входит: он несёт начальный ОСТАТОК, в котором уже учтено
#     прошлое использование, и считать его начисленным значило бы заглушить
#     законное начисление; вместо этого начисление закрыто ДО даты начального
#     остатка: годы до его года целиком (`AccrualClosedError`), его год - шаги с датой
#     не позже остатка (`FR-BAL-001/4`, `T-M1-36`);
#   - `initial_correction` НЕ входит по той же причине: это тот же начальный остаток, уточнённый
#     при смене даты приёма (`FR-BAL-003/3`, `T-M3-46`).
# Расширять набор - осознанно: каждый тип сюда ломает или чинит двойной счёт.
ALREADY_ACCRUED_ENTRY_TYPES = (ACCRUAL, RECALCULATION)

# Действующий начальный остаток - сумма этих событий (`get_initial_balance`).
INITIAL_BALANCE_ENTRY_TYPES = (INITIAL_IMPORT, INITIAL_CORRECTION)

# Кто правит остаток вручную (строка «Ручная корректировка остатка» матрицы раздела 7) и вводит
# начальный остаток при смене даты приёма (`FR-BAL-003/5`).
BALANCE_EDITOR_ROLES = ("hr_admin",)

# События, ПОРОЖДЁННЫЕ АВТОМАТИЧЕСКИМ НАЧИСЛЕНИЕМ, а не решением человека: шаг начисления
# (`accrual`) и закрытие рабочего года при пересчёте (`recalculation`, арифметика над прежними
# шагами, `T-M2-32`). Предупреждение об увольнении (`count_entries_after_date`, `FR-EMP-004/11`,
# раздел 13 п. 46) их НЕ считает: при увольнении задним числом они закономерно оказываются позже
# даты, из остатка исключаются правильно и действий от HR не требуют. СВОЙ набор, а не
# `ALREADY_ACCRUED_ENTRY_TYPES`: сегодня состав тот же, но смысл другой («считается уже
# начисленным при расчёте» против «написано Системой, а не человеком»), и при расхождении
# смыслов наборы должны разойтись, а не тянуть друг друга. Примечание: у `recalculation` есть
# автор (HR, поменявший дату приёма), но величину он не выбирал - её вывела арифметика.
AUTOMATIC_ENTRY_TYPES = (ACCRUAL, RECALCULATION)

# События, о которых предупреждение об увольнении молчит (`count_entries_after_date`): кроме
# автоматических, списание и возврат по заявке. Списание датировано не позже начала отсутствия, а
# возврат - днём списания, поэтому позже даты увольнения они только у отсутствия, которое целиком
# после неё: остаток без них верен, а корректировка сделала бы его неверным (ревью PR #221).
NOT_REPORTED_AFTER_TERMINATION = (*AUTOMATIC_ENTRY_TYPES, USAGE, USAGE_REVERSAL)

# События, которые смене даты приёма НЕ мешают (`FR-BAL-003/2`, `/3`, раздел 13 п. 84, 85, 87):
# начисленное закрывает пересчёт, начальный остаток он переносит (`_move_initial_balance`),
# остальные остаются на прежнем рабочем году и входят в общий остаток; отметка фиксации
# величины не несёт. Перечень РАЗРЕШЁННЫХ, а не запрещённых: новый тип
# события даёт отказ, пока о нём не решат.
_NOT_HINDERING_NEW_HIRE_DATE = (
    *ALREADY_ACCRUED_ENTRY_TYPES,
    USAGE,
    USAGE_REVERSAL,
    MANUAL_ADJUSTMENT,
    *INITIAL_BALANCE_ENTRY_TYPES,
    TERMINATION_CLOSEOUT,
)


class BalanceEntryError(Exception):
    """Событие нельзя записать: причина, автор, количество или период
    не годятся. Сообщение — для вызывающего (эндпоинт `T-M2-11` переводит
    его в ответ 4xx)."""


class BalanceConflictError(BalanceEntryError):
    """Операция конфликтует с УЖЕ ЗАПИСАННЫМИ событиями журнала (например, дату приёма
    нельзя сменить из-за событий исчезающего года). Отдельный класс, чтобы эндпоинт
    ответил 409, а не 400 (правило кодов отказа, `CLAUDE.md`)."""


class LeaveTypeNotSeededError(RuntimeError):
    """Основной вид отпуска (`MAIN_LEAVE_TYPE_CODE`) отсутствует в справочнике:
    сломана КОНФИГУРАЦИЯ, а не запрос. Намеренно не `BalanceEntryError`: эндпоинт
    переводит тот в 400 («запрос неверен»), а это должно быть отказом сервера."""


@dataclass(frozen=True)
class AccrualAttribution:
    """Автор и причина события, которое начисление порождает не само по себе,
    а по поручению другой операции (пересчёт, `T-M2-07`, `FR-BAL-003`). Без неё
    начисление системное: автора нет, причина стандартная."""

    actor_account_id: int
    reason_prefix: str


class AccrualClosedError(BalanceEntryError):
    """Начисление по рабочему году закрыто начальным остатком: его дата попадает в БОЛЕЕ ПОЗДНИЙ
    рабочий год. Ничего не записано.

    РЕШЕНИЕ ЗАКАЗЧИКА (`T-M1-36`, `FR-BAL-001/4`, раздел 13 п. 43): начальный остаток - остаток
    НА ДАТУ ИМПОРТА. Целиком закрыты только годы ДО года импорта; сам год импорта закрыт лишь
    до даты остатка (шаги начисления с датой не позже неё покрыты остатком, шаги после неё идут
    обычным порядком), поэтому для него эта ошибка не поднимается. ГРАНИЦА: что остаток включает
    прошлое использование - слово HR при выгрузке, Система проверить его не может."""


async def get_balance(
    session: AsyncSession,
    employee_id: int,
    leave_type_id: int,
    working_year_start: datetime.date,
    *,
    as_of: datetime.date | None = None,
) -> Decimal:
    """Остаток сотрудника по виду за рабочий год, начинающийся в
    `working_year_start`, — сумма `quantity` событий (0, если событий нет).

    `as_of` (`BR-8`, остаток на любую дату) — сумма событий с `entry_date` не
    позже этой даты. ГРАНИЦА: функция отражает ЗАПИСАННЫЕ события и не
    придумывает начисление, которого в журнале нет; остаток на дату в будущем
    без начисления сам не растёт. Кому нужна свежая цифра на дату, сначала
    вызывает `accrue_leave` на эту дату. Сумму считает `get_balances_by_working_year`."""
    by_year = await get_balances_by_working_year(session, employee_id, leave_type_id, as_of=as_of)
    return by_year.get(working_year_start, Decimal(0))


async def get_balances_by_working_year(
    session: AsyncSession,
    employee_id: int,
    leave_type_id: int,
    *,
    as_of: datetime.date | None = None,
) -> dict[datetime.date, Decimal]:
    """Остаток по каждому рабочему году, в котором есть события (начало года
    -> остаток), по возрастанию. ОДИН запрос на все годы: согласование, прошедшее между запросами по
    отдельным годам, показало бы один год до него, а другой после (ревью PR #221)."""
    query = (
        select(LeaveBalanceEntry.working_year_start, func.sum(LeaveBalanceEntry.quantity))
        .where(
            LeaveBalanceEntry.employee_id == employee_id,
            LeaveBalanceEntry.leave_type_id == leave_type_id,
        )
        .group_by(LeaveBalanceEntry.working_year_start)
        .order_by(LeaveBalanceEntry.working_year_start)
    )
    if as_of is not None:
        query = query.where(LeaveBalanceEntry.entry_date <= as_of)
    return {start: Decimal(total) for start, total in await session.execute(query)}


@dataclass(frozen=True)
class AccrualYearSummary:
    """Начисления рабочего года, свёрнутые (`T-M2-30`)."""

    working_year_start: datetime.date
    working_year_end: datetime.date
    accrued: Decimal
    last_accrual_date: datetime.date


async def get_accrual_years(
    session: AsyncSession,
    employee_id: int,
    leave_type_id: int,
    *,
    as_of: datetime.date | None = None,
) -> list[AccrualYearSummary]:
    """Начисления по рабочим годам (`T-M2-30`): сумма событий `accrual` года, конец года
    (самый поздний, как в `recalculate_balance`: исключаемые дни сдвигают его) и дата
    последнего начисления; по возрастанию начала года. Отсечение `as_of` и суммирование
    `quantity` - те же, что у `get_balance`; `recalculation` в сумму НЕ входит (он остаётся
    отдельной строкой истории), поэтому число - «сколько начислено», а не остаток. Год без
    событий `accrual` не возвращается."""
    query = (
        select(
            LeaveBalanceEntry.working_year_start,
            func.max(LeaveBalanceEntry.working_year_end),
            func.sum(LeaveBalanceEntry.quantity),
            func.max(LeaveBalanceEntry.entry_date),
        )
        .where(
            LeaveBalanceEntry.employee_id == employee_id,
            LeaveBalanceEntry.leave_type_id == leave_type_id,
            LeaveBalanceEntry.entry_type == ACCRUAL,
        )
        .group_by(LeaveBalanceEntry.working_year_start)
        .order_by(LeaveBalanceEntry.working_year_start)
    )
    if as_of is not None:
        query = query.where(LeaveBalanceEntry.entry_date <= as_of)
    rows = (await session.execute(query)).all()
    return [
        AccrualYearSummary(
            working_year_start=start,
            working_year_end=end,
            accrued=Decimal(total),
            last_accrual_date=last,
        )
        for start, end, total, last in rows
    ]


async def get_total_balance(
    session: AsyncSession,
    employee_id: int,
    leave_type_id: int,
    *,
    as_of: datetime.date | None = None,
) -> Decimal:
    """Остаток за ВСЕ рабочие годы (`BR-8`, ст. 127 ТК РФ: компенсация за все
    неиспользованные отпуска) — сумма остатков по годам, как они даны
    `get_balance`. Год с отрицательным остатком (аванс) уменьшает сумму; если
    нужна иная политика, она принадлежит вызывающему (`T-M1-37`), а не
    этой функции."""
    by_year = await get_balances_by_working_year(session, employee_id, leave_type_id, as_of=as_of)
    return sum(by_year.values(), Decimal(0))


@dataclass(frozen=True)
class DisplayBalances:
    """Остаток по рабочим годам ДЛЯ ПОКАЗА (`FR-BAL-002/3`): начало года -> остаток."""

    by_year: dict[datetime.date, Decimal]
    netted: Decimal  # сколько минуса одних лет вычтено из других; 0 - вычитать было нечего

    @property
    def total(self) -> Decimal:
        return sum(self.by_year.values(), Decimal(0))


async def get_display_balances(
    session: AsyncSession,
    employee_id: int,
    leave_type_id: int,
    *,
    current_year_start: datetime.date | None,
    as_of: datetime.date | None = None,
    forecast: Mapping[datetime.date, Decimal] | None = None,
) -> DisplayBalances:
    """Остаток по рабочим годам для экрана и отчётов (`FR-BAL-002/3`, раздел 13 п. 83): сумма
    минусов вычтена из положительных лет, начиная с самого раннего, погашенный год - 0; непогашенный
    минус - у `current_year_start` (год даты показа; `None` - дата раньше приёма, тогда у самого
    раннего года с событиями). Сумма по годам равна `get_total_balance` плюс `forecast`.

    `forecast` (`forecast_accrual().accrued`) прибавляется ДО вычитания. Журнал не меняется.
    Списание (`record_usage`) этой функции НЕ зовёт: оно идёт по записанному."""
    by_year = await get_balances_by_working_year(session, employee_id, leave_type_id, as_of=as_of)
    for year_start, accrued in (forecast or {}).items():
        by_year[year_start] = by_year.get(year_start, Decimal(0)) + accrued
    debt = -sum((quantity for quantity in by_year.values() if quantity < 0), Decimal(0))
    left = debt
    shown: dict[datetime.date, Decimal] = {}
    for year_start, quantity in sorted(by_year.items()):
        taken = min(left, max(quantity, Decimal(0)))
        shown[year_start] = max(quantity, Decimal(0)) - taken
        left -= taken
    if left:
        holder = current_year_start or min(shown)
        shown[holder] = shown.get(holder, Decimal(0)) - left
    return DisplayBalances(by_year=shown, netted=debt - left)


async def list_entries(
    session: AsyncSession,
    employee_id: int,
    leave_type_id: int | None = None,
    *,
    as_of: datetime.date | None = None,
    include_accruals: bool = True,
) -> list[LeaveBalanceEntry]:
    """История событий сотрудника (`FR-BAL-002`): по дате события, при
    равных датах — в порядке записи. У события есть тип, количество со
    знаком, причина и автор (`actor_account_id`; имя автора по аккаунту
    подставляет слой эндпоинта). `as_of` - только события с `entry_date` не позже
    этой даты (то же отсечение, что у `get_balance(as_of=)`, делается в SQL).
    `include_accruals=False` (`T-M2-30`) - без событий `accrual`: их показывает свёртка
    по годам `get_accrual_years`."""
    query = select(LeaveBalanceEntry).where(LeaveBalanceEntry.employee_id == employee_id)
    if leave_type_id is not None:
        query = query.where(LeaveBalanceEntry.leave_type_id == leave_type_id)
    if as_of is not None:
        query = query.where(LeaveBalanceEntry.entry_date <= as_of)
    if not include_accruals:
        query = query.where(LeaveBalanceEntry.entry_type != ACCRUAL)
    result = await session.execute(
        query.order_by(LeaveBalanceEntry.entry_date, LeaveBalanceEntry.id)
    )
    return list(result.scalars())


async def list_leave_type_ids_with_events(session: AsyncSession, employee_id: int) -> set[int]:
    """Виды отпуска, по которым у сотрудника есть хотя бы одно событие журнала
    (для набора видов в ответе `GET .../balances`, `T-M2-11`)."""
    result = await session.execute(
        select(LeaveBalanceEntry.leave_type_id)
        .where(LeaveBalanceEntry.employee_id == employee_id)
        .distinct()
    )
    return set(result.scalars())


async def leave_type_has_events(session: AsyncSession, leave_type_id: int) -> bool:
    """Есть ли по виду отпуска хотя бы одно событие журнала у любого сотрудника
    (справочник `T-M2-10`: признак «ведётся остаток» нельзя снять у такого вида).
    Проверка моментальная: событие, записанное одновременно с правкой справочника,
    в неё может не попасть."""
    return bool(
        await session.scalar(
            select(exists().where(LeaveBalanceEntry.leave_type_id == leave_type_id))
        )
    )


async def adjust_balance(
    session: AsyncSession,
    *,
    employee_id: int,
    leave_type_id: int,
    working_year_start: datetime.date,
    working_year_end: datetime.date,
    quantity: Decimal,
    reason: str,
    actor_account_id: int | None,
    entry_date: datetime.date,
) -> Decimal:
    """Ручная корректировка остатка (`FR-BAL-004`): записывает ОДНО событие
    `manual_adjustment`, прежних не трогает, возвращает новый остаток.

    Причина обязательна, пустая строка и одни пробелы причиной не являются;
    записывается обрезанной. Автор обязателен. `quantity` — со знаком
    (минус уменьшает остаток), ноль — не корректировка.

    УВОЛЕННЫЙ (`FR-BAL-004/2`, раздел 13 п. 45, `T-M1-37`): у сотрудника с датой увольнения
    корректировка с `entry_date` ПОЗЖЕ неё отклоняется (`entry_date:`), ничего не записано:
    остаток уволенного читается замороженным на дате увольнения, и принятое, но невидимое
    исправление было бы тихой потерей. Дата «не в будущем» проверяется слоем API (бизнес-день)."""
    stripped_reason = reason.strip()
    if not stripped_reason:
        raise BalanceEntryError("Укажите причину корректировки.")
    # Корректировка по АКТИВНОМУ неосновному виду разрешена (осознанное действие HR,
    # не начисление); по неактивному - отказ. ВЫБРАНО.
    leave_type_active = await session.scalar(
        select(LeaveType.is_active).where(LeaveType.id == leave_type_id)
    )
    if leave_type_active is None:
        raise BalanceEntryError("Вид отпуска не найден.")
    if not leave_type_active:
        raise BalanceEntryError("Вид отпуска неактивен: корректировка по нему невозможна.")
    if actor_account_id is None:
        raise BalanceEntryError("Не указан автор корректировки.")
    if quantity == 0:
        raise BalanceEntryError("Корректировка на ноль ничего не меняет.")
    if working_year_end <= working_year_start:
        raise BalanceEntryError("Конец рабочего года должен быть позже его начала.")
    termination_date = await session.scalar(
        select(Employee.termination_date).where(Employee.id == employee_id)
    )
    if termination_date is not None and entry_date > termination_date:
        raise BalanceEntryError(
            "entry_date: Дата корректировки не может быть позже даты увольнения "
            f"({termination_date:%d.%m.%Y})."
        )
    session.add(
        LeaveBalanceEntry(
            employee_id=employee_id,
            leave_type_id=leave_type_id,
            working_year_start=working_year_start,
            working_year_end=working_year_end,
            entry_type=MANUAL_ADJUSTMENT,
            quantity=quantity,
            entry_date=entry_date,
            reason=stripped_reason,
            actor_account_id=actor_account_id,
        )
    )
    await session.flush()
    return await get_balance(session, employee_id, leave_type_id, working_year_start)


async def import_initial_balance(
    session: AsyncSession,
    *,
    employee_id: int,
    leave_type_id: int,
    quantity: Decimal,
    actor_account_id: int | None,
    entry_date: datetime.date,
) -> None:
    """Начальный остаток при импорте сотрудников (`FR-EMP-003/4`, `T-M1-36`): записывает ОДНО
    событие `initial_import` и ничего не возвращает. Единственное место записи этого типа:
    модуль импорта журнала не касается (сторож `test_balance_journal_guard.py`).

    Событие относится к рабочему году сотрудника, в который попадает `entry_date`
    (`get_working_year`), а не к году, который назвал бы вызывающий: границы года клиент и
    импорт не присылают. `entry_date` - бизнес-день запуска импорта, его определяет
    вызывающий (`business_today`); остаток - остаток НА эту дату (решение заказчика, раздел 13
    п. 43), и начисление закрывается до неё (`FR-BAL-001/4`).

    Отказы (`BalanceEntryError`, ничего не записано): количество не больше нуля (ноль - не
    остаток, события нет; минус импорт не заносит, `FR-EMP-003/6`), нет автора, вид не найден
    или по нему не ведётся остаток, дата раньше приёма сотрудника. Вид неактивный НЕ отказ: вид
    «выключили» уже после выгрузки, остаток от этого не перестаёт быть правдой. Сотрудник
    должен быть в сессии (после `flush`): рабочий год читается из его карточки. Только `flush`,
    транзакцией владеет вызывающий: карточка и остаток пишутся одной транзакцией."""
    if actor_account_id is None:
        raise BalanceEntryError("Не указан автор начального остатка.")
    if quantity <= 0:
        raise BalanceEntryError("Начальный остаток должен быть больше нуля.")
    tracked = await session.scalar(
        select(LeaveType.balance_tracked).where(LeaveType.id == leave_type_id)
    )
    if tracked is None:
        raise BalanceEntryError("Вид отпуска не найден.")
    if not tracked:
        raise BalanceEntryError(
            "По этому виду отпуска остаток не ведётся: начальный остаток по нему не заносится."
        )
    year_start, year_end = await get_working_year(session, employee_id, entry_date)
    session.add(
        LeaveBalanceEntry(
            employee_id=employee_id,
            leave_type_id=leave_type_id,
            working_year_start=year_start,
            working_year_end=year_end,
            entry_type=INITIAL_IMPORT,
            quantity=quantity,
            entry_date=entry_date,
            reason=f"Начальный остаток на {entry_date:%d.%m.%Y} при импорте сотрудников",
            actor_account_id=actor_account_id,
        )
    )
    await session.flush()


async def record_usage(
    session: AsyncSession,
    *,
    leave_request_id: int,
    employee_id: int,
    leave_type_id: int,
    start_date: datetime.date,
    end_date: datetime.date,
    quantity: Decimal,
    actor_account_id: int,
) -> None:
    """Списывает дни согласованного отсутствия (`FR-BAL-005/1`-`/3`): по событию `usage` на
    затронутый рабочий год, сначала с самого раннего, где есть положительный остаток; превышение -
    в год бизнес-дня. По виду без `balance_tracked` не делает ничего. Остаток на превышение не
    проверяется: его подтвердили при подаче.

    Вызывающий держит замок строки сотрудника и отвечает за то, что заявка - отсутствие. Второе
    списание той же заявки отклоняет база. Только `flush`."""
    if not await session.scalar(
        select(LeaveType.balance_tracked).where(LeaveType.id == leave_type_id)
    ):
        return
    zone = await business_zone(session)
    today = await business_today(session, zone=zone)
    await accrue_before_read(session, employee_id=employee_id, as_of=today, zone=zone)
    hire_date, last_day = (
        await session.execute(
            select(Employee.hire_date, Employee.termination_date).where(Employee.id == employee_id)
        )
    ).one()
    # Остаток уволенного - остаток на дату увольнения: шаги начисления позже неё в него не входят.
    as_of = today if last_day is None else min(today, last_day)
    by_year = await get_balances_by_working_year(session, employee_id, leave_type_id, as_of=as_of)
    ends = await _working_year_ends(session, employee_id, leave_type_id)
    taken: dict[datetime.date, Decimal] = {}
    left = quantity
    for year_start, available in sorted(by_year.items()):
        if left > 0 and available > 0:
            taken[year_start] = min(left, available)
            left -= taken[year_start]
    if left > 0:
        year_start, year_end = working_year_containing(hire_date, max(as_of, hire_date))
        ends.setdefault(year_start, year_end)
        taken[year_start] = taken.get(year_start, Decimal(0)) + left
    session.add_all(
        LeaveBalanceEntry(
            employee_id=employee_id,
            leave_type_id=leave_type_id,
            working_year_start=year_start,
            working_year_end=ends[year_start],
            entry_type=USAGE,
            quantity=-days,
            # Дни заняты сразу, а отсутствие задним числом - со своего начала.
            entry_date=min(today, start_date),
            reason=(
                f"Согласовано отсутствие {_period(start_date, end_date)}; {_year_label(year_start)}"
            ),
            actor_account_id=actor_account_id,
            leave_request_id=leave_request_id,
        )
        for year_start, days in taken.items()
    )
    await session.flush()


async def record_usage_reversal(
    session: AsyncSession,
    *,
    leave_request_id: int,
    start_date: datetime.date,
    end_date: datetime.date,
    transferred: bool,
    actor_account_id: int,
) -> None:
    """Возвращает дни исходной заявки при согласовании её отмены или переноса (`FR-BAL-005/4`,
    `/5`): зеркало записанных `usage` - те же годы и количества; ни остаток, ни нынешний признак
    вида не читаются. Списаний нет (вид без остатка, заявка согласована до `0018`) - ничего.
    `start_date`, `end_date` - даты исходной, для причины. Замок и `flush` - как у `record_usage`.

    Дата - ТА ЖЕ, что у списания: на любую дату пара даёт ноль, поэтому остаток на дату увольнения
    не зависит от того, отменили отпуск до увольнения задним числом или после. ЦЕНА: остаток на
    прошлую дату показывает отменённый отпуск так, будто его не было (как зеркало пересчёта,
    `T-M2-32`); день возврата называет причина."""
    charged = list(
        await session.scalars(
            select(LeaveBalanceEntry)
            .where(
                LeaveBalanceEntry.leave_request_id == leave_request_id,
                LeaveBalanceEntry.entry_type == USAGE,
            )
            .order_by(LeaveBalanceEntry.working_year_start)
        )
    )
    if not charged:
        return
    today = await business_today(session)
    action = "Согласован перенос" if transferred else "Согласована отмена"
    session.add_all(
        LeaveBalanceEntry(
            employee_id=usage.employee_id,
            leave_type_id=usage.leave_type_id,
            working_year_start=usage.working_year_start,
            working_year_end=usage.working_year_end,
            entry_type=USAGE_REVERSAL,
            quantity=-usage.quantity,
            entry_date=usage.entry_date,
            reason=(
                f"{action} отсутствия {_period(start_date, end_date)}, возвращено "
                f"{today:%d.%m.%Y}; {_year_label(usage.working_year_start)}"
            ),
            actor_account_id=actor_account_id,
            leave_request_id=leave_request_id,
        )
        for usage in charged
    )
    await session.flush()


def _period(start_date: datetime.date, end_date: datetime.date) -> str:
    return f"{start_date:%d.%m.%Y} - {end_date:%d.%m.%Y}"


def _year_label(year_start: datetime.date) -> str:
    """Отпуск, списанный с двух рабочих годов, - две строки истории: различает их год."""
    return f"рабочий год с {year_start:%d.%m.%Y}"


async def _working_year_ends(
    session: AsyncSession, employee_id: int, leave_type_id: int
) -> dict[datetime.date, datetime.date]:
    """Конец каждого рабочего года, в котором есть события (самый поздний, как в
    `recalculate_balance`). Из журнала, а не из даты приёма: у неосновного вида год мог остаться от
    прежней даты."""
    rows = await session.execute(
        select(
            LeaveBalanceEntry.working_year_start, func.max(LeaveBalanceEntry.working_year_end)
        )
        .where(
            LeaveBalanceEntry.employee_id == employee_id,
            LeaveBalanceEntry.leave_type_id == leave_type_id,
        )
        .group_by(LeaveBalanceEntry.working_year_start)
    )
    return {year_start: year_end for year_start, year_end in rows}


async def charged_requests(
    session: AsyncSession, request_ids: Collection[int], *, as_of: datetime.date
) -> set[int]:
    """Какие из заявок списаны с остатка на дату `as_of` (`FR-EMP-004/13`). Списание с более
    поздней датой в этот остаток не входит и здесь не считается."""
    return set(
        await session.scalars(
            select(LeaveBalanceEntry.leave_request_id).where(
                LeaveBalanceEntry.leave_request_id.in_(request_ids),
                LeaveBalanceEntry.entry_type == USAGE,
                LeaveBalanceEntry.entry_date <= as_of,
            )
        )
    )


async def record_termination_closeout(
    session: AsyncSession,
    *,
    employee_id: int,
    termination_date: datetime.date,
    actor_account_id: int | None,
) -> None:
    """Отметка фиксации остатка при увольнении (`FR-EMP-004/5`, `T-M1-37`): ОДНО событие
    `termination_closeout` с `quantity` = 0 по основному виду, в рабочий год, в который попадает
    дата увольнения; `entry_date` - дата увольнения (в том числе будущая, `/9`). Единственное
    место записи этого типа (сторож `test_balance_journal_guard.py`).

    Отметка записывает ФАКТ и остатка не меняет (`/6`): ни нуля, ни минуса она не трогает
    (`/7`), поэтому остаток не читается и начисление здесь не доводится. Отметка одна, а не по
    каждому виду: величины читаются остатком по виду (ВЫБРАНО, раздел 13 п. 44).

    Отказы (`BalanceEntryError`, ничего не записано): нет автора, сотрудника нет, дата раньше
    приёма; `LeaveTypeNotSeededError` - нет основного вида. Повторную деактивацию отсекает
    вызывающий: функция второй отметки сама не замечает. Только `flush`, транзакцией владеет
    вызывающий: карточка и отметка пишутся одной транзакцией."""
    if actor_account_id is None:
        raise BalanceEntryError("Не указан автор фиксации остатка.")
    leave_type_id = await _main_leave_type_id(session)
    year_start, year_end = await get_working_year(session, employee_id, termination_date)
    session.add(
        LeaveBalanceEntry(
            employee_id=employee_id,
            leave_type_id=leave_type_id,
            working_year_start=year_start,
            working_year_end=year_end,
            entry_type=TERMINATION_CLOSEOUT,
            quantity=Decimal(0),
            entry_date=termination_date,
            reason=f"Фиксация остатка на дату увольнения {termination_date:%d.%m.%Y}",
            actor_account_id=actor_account_id,
        )
    )
    await session.flush()


async def count_entries_after_date(
    session: AsyncSession, employee_id: int, after: datetime.date
) -> int:
    """Сколько событий журнала сотрудника (по ЛЮБОМУ виду отпуска) датировано ПОЗЖЕ `after`
    (`FR-EMP-004/11`, `T-M1-37`, раздел 13 п. 46): `after` - дата увольнения, эти события в
    остаток на неё не входят. СОБЫТИЯ АВТОМАТИЧЕСКОГО НАЧИСЛЕНИЯ, СПИСАНИЯ И ВОЗВРАТЫ
    (`NOT_REPORTED_AFTER_TERMINATION`) НЕ СЧИТАЮТСЯ: решение заказчика, доведённое измерением. ОДНА
    функция для двух мест, где это видно, - ответа деактивации и ответа остатка уволенного; слой
    `employees` журнала не читает (сторож журнала).

    ИЗМЕРЕНО (`test_termination_closeout.py`), какие типы там возможны. Начисление УВОЛЕННОМУ
    за дату увольнения не идёт (`min(as_of, termination_date)`), но пока сотрудник работал,
    ленивое начисление писалось до сегодняшнего дня, поэтому при увольнении ЗАДНИМ числом шаги
    начисления после даты остаются в журнале: `accrual` там возможен и бывает (прогон: шаг
    30.11.2026 при дате увольнения 02.11.2026), как и закрывающие его `recalculation`. Возможны
    также `manual_adjustment` (корректировка работающего, датированная бизнес-днём),
    `initial_import` и `initial_correction` (дата импорта - бизнес-день), `usage` и
    `usage_reversal` (отпуск согласован или отменён позже даты увольнения, оформленного задним
    числом); `termination_closeout` датирован ровно датой увольнения, не позже. Считаются
    корректировка, начальный остаток и его уточнение.
    `usage` и `usage_reversal` исключены, потому что действий не требуют (довод - у константы);
    `accrual` и `recalculation` - (раздел 13 п. 46), потому что иначе
    предупреждение срабатывало бы при любом увольнении задним числом, где шаг начисления попал
    в окно между датой и сегодняшним днём, и стало бы рутинным."""
    return int(
        await session.scalar(
            select(func.count())
            .select_from(LeaveBalanceEntry)
            .where(
                LeaveBalanceEntry.employee_id == employee_id,
                LeaveBalanceEntry.entry_date > after,
                LeaveBalanceEntry.entry_type.not_in(NOT_REPORTED_AFTER_TERMINATION),
            )
        )
        or 0
    )


async def has_termination_closeout(session: AsyncSession, employee_id: int) -> bool:
    """Есть ли у сотрудника отметка фиксации (`FR-EMP-004/10`): у деактивированных до
    `T-M1-37` её нет, и называть их остаток зафиксированным нельзя."""
    return bool(
        await session.scalar(
            select(
                exists().where(
                    LeaveBalanceEntry.employee_id == employee_id,
                    LeaveBalanceEntry.entry_type == TERMINATION_CLOSEOUT,
                )
            )
        )
    )


async def lock_employee(session: AsyncSession, employee_id: int) -> Employee | None:
    """Строка сотрудника ПОД ЗАМКОМ и ПЕРЕЧИТАННАЯ (`T-M2-11`, замечание ревью).

    `session.get(..., with_for_update=True)` для уже загруженного объекта (слой API
    читает сотрудника раньше) шлёт `SELECT ... FOR UPDATE`, но атрибуты объекта НЕ
    обновляет: расчёт шёл бы по устаревшей `hire_date`, если параллельная
    транзакция её сменила (измерено на sqlalchemy 2.0.54, закреплено тестом).
    Поэтому `populate_existing=True`: одно обращение, перечитывает объект и
    возвращает `None`, если строки нет (`refresh` в этом случае бросил бы
    исключение). Перед этим `flush`: `populate_existing` затёр бы несохранённые
    правки объекта, а пересчёт при смене даты приёма приходит с ещё не
    сброшенной в БД новой датой.

    Единственный замок модуля. Зовут его и подача, и перенос заявки (`T-M3-42`): порядок захвата
    строк - «заявка -> сотрудник» (`plan.md` §4, «Пересечение дат», (5)), поэтому, держа этот
    замок, строк `leave_requests` не блокируют."""
    await session.flush()
    return await session.get(
        Employee, employee_id, with_for_update=True, populate_existing=True
    )


async def _main_leave_type_id(session: AsyncSession) -> int:
    leave_type_id = await session.scalar(
        select(LeaveType.id).where(LeaveType.code == MAIN_LEAVE_TYPE_CODE)
    )
    if leave_type_id is None:
        raise LeaveTypeNotSeededError(
            f"В справочнике нет основного вида отпуска {MAIN_LEAVE_TYPE_CODE!r}."
        )
    return leave_type_id


async def _require_main_leave_type(session: AsyncSession, leave_type_id: int) -> None:
    """Вид существует и он основной. Проверяется ДО блокировки строки
    сотрудника: неверный вызов не должен держать её до конца транзакции
    вызывающего."""
    leave_type_code = await session.scalar(
        select(LeaveType.code).where(LeaveType.id == leave_type_id)
    )
    if leave_type_code is None:
        raise BalanceEntryError("Вид отпуска не найден.")
    if leave_type_code != MAIN_LEAVE_TYPE_CODE:
        raise BalanceEntryError(
            "Начисление выполняется только по основному оплачиваемому отпуску."
        )


@dataclass(frozen=True)
class ImportCover:
    """Что начальный остаток закрывает для начисления: рабочий год, в который попадает дата остатка
    по НЫНЕШНЕЙ дате приёма, и сама дата."""

    year_start: datetime.date
    on_date: datetime.date


async def _initial_balance_cover(
    session: AsyncSession, employee: Employee, leave_type_id: int
) -> ImportCover | None:
    """Начальный остаток с самой поздней датой по этому виду: по нему считается, что закрыто для
    начисления (`FR-BAL-001/4`). Год ВЫВОДИТСЯ из даты приёма, а не читается из события: после
    смены даты приёма событие остаётся на прежнем рабочем году (`FR-BAL-003/3`), а закрывать надо
    нынешний. Без смены даты это один и тот же год: импорт относит событие к нему же
    (`get_working_year`).

    Остаток на дату раньше приёма через Систему не получить (`FR-BAL-003/4`); если он есть, он не
    закрывает ничего."""
    on_date = await _initial_balance_date(session, employee.id, leave_type_id)
    if on_date is None:
        return None
    year_start, _ = working_year_containing(employee.hire_date, max(on_date, employee.hire_date))
    return ImportCover(year_start, on_date)


async def _initial_balance_date(
    session: AsyncSession, employee_id: int, leave_type_id: int
) -> datetime.date | None:
    return await session.scalar(
        select(func.max(LeaveBalanceEntry.entry_date)).where(
            LeaveBalanceEntry.employee_id == employee_id,
            LeaveBalanceEntry.leave_type_id == leave_type_id,
            LeaveBalanceEntry.entry_type == INITIAL_IMPORT,
        )
    )


@dataclass(frozen=True)
class InitialBalance:
    """Начальный остаток, как он действует сейчас: занесённый импортом плюс все уточнения."""

    on_date: datetime.date
    quantity: Decimal


async def get_initial_balance(session: AsyncSession, employee_id: int) -> InitialBalance | None:
    """Действующий начальный остаток по ОСНОВНОМУ виду (`FR-BAL-003/3`); `None` - не заносился."""
    leave_type_id = await _main_leave_type_id(session)
    on_date = await _initial_balance_date(session, employee_id, leave_type_id)
    if on_date is None:
        return None
    quantity = await session.scalar(
        select(func.sum(LeaveBalanceEntry.quantity)).where(
            LeaveBalanceEntry.employee_id == employee_id,
            LeaveBalanceEntry.leave_type_id == leave_type_id,
            LeaveBalanceEntry.entry_type.in_(INITIAL_BALANCE_ENTRY_TYPES),
        )
    )
    return InitialBalance(on_date=on_date, quantity=Decimal(quantity))


async def _move_initial_balance(
    session: AsyncSession,
    *,
    employee_id: int,
    leave_type_id: int,
    new_quantity: Decimal,
    reason_prefix: str,
    actor_account_id: int,
) -> None:
    """Переносит начальный остаток целиком в рабочий год его дня D по НЫНЕШНЕЙ дате приёма
    (`FR-BAL-003/3`, раздел 13 п. 87). Сумма начального остатка (импорт и уточнения) каждого другого
    года снимается, в году D она доводится до введённого значения. Все события датированы D, поэтому
    прежние года дают по нему ноль на любую дату. Нулевых событий нет, прежние не меняются."""
    initial = await get_initial_balance(session, employee_id)
    if initial is None:
        raise BalanceEntryError("Начального остатка у сотрудника нет: уточнять нечего.")
    rows = await session.execute(
        select(
            LeaveBalanceEntry.working_year_start,
            func.max(LeaveBalanceEntry.working_year_end),
            func.sum(LeaveBalanceEntry.quantity),
        )
        .where(
            LeaveBalanceEntry.employee_id == employee_id,
            LeaveBalanceEntry.leave_type_id == leave_type_id,
            LeaveBalanceEntry.entry_type.in_(INITIAL_BALANCE_ENTRY_TYPES),
        )
        .group_by(LeaveBalanceEntry.working_year_start)
        .order_by(LeaveBalanceEntry.working_year_start)
    )
    year = await get_working_year(session, employee_id, initial.on_date)
    already = Decimal(0)
    changes = []
    for start, end, quantity in rows.tuples():
        if start == year[0]:
            already = quantity
        else:
            changes.append((start, end, -quantity, "снято с прежнего рабочего года"))
    changes.append((*year, new_quantity - already, "занесено на рабочий год"))
    for start, end, quantity, done in changes:
        if quantity == 0:
            continue
        session.add(
            LeaveBalanceEntry(
                employee_id=employee_id,
                leave_type_id=leave_type_id,
                working_year_start=start,
                working_year_end=end,
                entry_type=INITIAL_CORRECTION,
                quantity=quantity,
                entry_date=initial.on_date,
                reason=(
                    f"{reason_prefix}: начальный остаток на {initial.on_date:%d.%m.%Y} был "
                    f"{initial.quantity:.2f}, стал {new_quantity:.2f}; {done} {start:%d.%m.%Y}-"
                    f"{end - datetime.timedelta(days=1):%d.%m.%Y}"
                ),
                actor_account_id=actor_account_id,
            )
        )
    await session.flush()


async def has_manual_adjustments(session: AsyncSession, employee_id: int) -> bool:
    """Есть ли по основному виду ручные корректировки (`FR-BAL-003/6`)."""
    leave_type_id = await _main_leave_type_id(session)
    return bool(
        await session.scalar(
            select(
                exists().where(
                    LeaveBalanceEntry.employee_id == employee_id,
                    LeaveBalanceEntry.leave_type_id == leave_type_id,
                    LeaveBalanceEntry.entry_type == MANUAL_ADJUSTMENT,
                )
            )
        )
    )


async def get_main_balance(
    session: AsyncSession,
    employee_id: int,
    *,
    as_of: datetime.date,
    zone: zoneinfo.ZoneInfo | None = None,
) -> Decimal:
    """Общий остаток основного вида на `as_of`, каким его дал бы показ (`FR-BAL-003/6`): записанное
    плюс начисление, до которого журнал ещё не дошёл. В журнал ничего не пишет."""
    missing = await accrue_before_read(
        session, employee_id=employee_id, as_of=as_of, zone=zone, write=False
    )
    recorded = await get_total_balance(
        session, employee_id, await _main_leave_type_id(session), as_of=as_of
    )
    return recorded + sum(missing.accrued.values(), Decimal(0))


def _closed_by_import_message(year_start: datetime.date, cover: ImportCover) -> str:
    return (
        f"Начисление за рабочий год с {year_start:%d.%m.%Y} закрыто: начальный остаток на "
        f"{cover.on_date:%d.%m.%Y} относится к рабочему году с {cover.year_start:%d.%m.%Y}."
    )


async def accrue_leave(
    session: AsyncSession,
    *,
    employee_id: int,
    leave_type_id: int,
    as_of: datetime.date,
    excluded_days: int = 0,
    working_year_start: datetime.date | None = None,
    attribution: AccrualAttribution | None = None,
    write: bool = True,
) -> Decimal:
    """Начисляет отпуск за рабочий год на дату `as_of` (`FR-BAL-001`):
    пишет по ОДНОМУ событию `accrual` на каждый ещё не записанный шаг накопления
    (`accrual_steps`, `T-M2-21`: до двенадцати на рабочий год), датированному днём шага -
    днём, когда право возникло, а не днём вызова, - и возвращает записанное количество
    (сумму шагов); ноль — если писать нечего (событий нет, исключение не
    поднимается). Шаг пишется, когда его нарастающий итог больше уже начисленного, на
    разность: сумма записанного та же, что у одного события на `as_of`.

    `write=False` (`T-M2-33`, прогноз): считает ТО ЖЕ самое - те же шаги, ту же разность, те же
    отказы - и возвращает, сколько было бы записано, но в журнал НЕ пишет и `flush` не делает;
    замок строки сотрудника берётся как обычно. Формулы ШАГОВ одни: прогноз идёт тем же путём, а
    не вторым расчётом, и по каждому году называет то, что записал бы настоящий догон. СБОРКА
    суммы по видам и годам (`forecast_by_year` -> `forecast_accrual`, `balance`,
    `total_balance`) - в слое API (`router.py`), своя, и покрыта тестами эндпоинта
    (`test_balance_forecast.py`), а не этим путём. Начисление только у основного вида
    обеспечивает `_require_main_leave_type` в этой же функции: проверка вида в роутере - выбор,
    у каких видов показывать прогноз, а не второе решение о том, кому начислять.

    Работает только с основным видом (`MAIN_LEAVE_TYPE_CODE`): норма
    `annual_leave_days` - норма основного отпуска, и начислять её на другой
    вид нельзя; иной вид - `BalanceEntryError`, событий нет.

    «Уже начислено» - сумма событий типов `ALREADY_ACCRUED_ENTRY_TYPES`
    (`accrual` и `recalculation`), см. оговорку у константы. По году, который
    закрыт начальным остатком ЦЕЛИКОМ (дата `initial_import` в более позднем году),
    начисление не выполняется: `AccrualClosedError`, событий нет. Год самого начального
    остатка закрыт только до его даты (`FR-BAL-001/4`, решение заказчика `T-M1-36`): шаги с датой
    не позже неё покрыты остатком, шаги позже неё начисляются, поэтому шаг, ближайший после
    даты остатка, начисляется ЦЕЛИКОМ - остаток покрывает накопленное на его дату, а не часть
    идущего месяца.

    Норма и порог округления — из `business_rules_config`
    (`annual_leave_days`, `month_rounding_threshold_days`), дата приёма — из
    карточки сотрудника. `excluded_days` и `working_year_start` — как в
    `accrual.compute_accrual` (отпуска без содержания — данные модуля заявок,
    M3; здесь число). Автор события — `None`: начисляет система; если начисление
    порождено пересчётом (`FR-BAL-003` требует автора и причину), вызывающий
    передаёт `attribution`: событие остаётся `accrual`, но несёт автора пересчёта
    и его причину перед стандартным текстом. Тип не меняется: это заработанное
    право, его уже считает `ALREADY_ACCRUED_ENTRY_TYPES`; модель автора у
    `accrual` допускает (`ACTOR_REQUIRED_ENTRY_TYPES` его не содержит, `CHECK`,
    запрещающего автора, нет).

    Транзакцией владеет вызывающий: только `flush`. Строка сотрудника
    блокируется (`FOR UPDATE`) до конца транзакции, чтобы две параллельные
    транзакции не записали одну и ту же разность дважды; это закрыто
    рассуждением, а не проверено тестом на гонку — проверены
    последовательные повторные вызовы. Замок ОДИН (строка сотрудника); порядка
    замков нет, порядок обращений (вид отпуска читается обычным `select`, затем
    блокируется строка) на корректность не влияет. Две границы замка: (1) он
    защищает от ДРУГИХ `accrue_leave`, `accrue_all_working_years` и
    `recalculate_balance`, но не от `adjust_balance`, который его не берёт;
    сегодня этого достаточно, потому что корректировка не входит в «уже
    начислено»; (2) рассуждение опирается на уровень изоляции READ COMMITTED
    (после ожидания замка читается уже зафиксированное другой транзакцией); при
    более строгом уровне повторное чтение вело бы себя
    иначе."""
    if attribution is not None and not attribution.reason_prefix.strip():
        raise BalanceEntryError("Для начисления по пересчёту нужна причина.")
    await _require_main_leave_type(session, leave_type_id)
    employee = await lock_employee(session, employee_id)
    if employee is None:
        raise BalanceEntryError("Сотрудник не найден.")
    rules = await get_ints(session, ANNUAL_LEAVE_DAYS, MONTH_ROUNDING_THRESHOLD_DAYS)
    try:
        accrual = compute_accrual(
            hire_date=employee.hire_date,
            as_of=as_of,
            annual_norm=rules[ANNUAL_LEAVE_DAYS],
            rounding_threshold_days=rules[MONTH_ROUNDING_THRESHOLD_DAYS],
            excluded_days=excluded_days,
            working_year_start=working_year_start,
        )
    except ValueError as error:
        raise BalanceEntryError(str(error)) from error

    cover = await _initial_balance_cover(session, employee, leave_type_id)
    if cover is not None and cover.year_start > accrual.working_year_start:
        raise AccrualClosedError(_closed_by_import_message(accrual.working_year_start, cover))

    already = await session.execute(
        select(func.coalesce(func.sum(LeaveBalanceEntry.quantity), 0)).where(
            LeaveBalanceEntry.employee_id == employee_id,
            LeaveBalanceEntry.leave_type_id == leave_type_id,
            LeaveBalanceEntry.working_year_start == accrual.working_year_start,
            LeaveBalanceEntry.entry_type.in_(ALREADY_ACCRUED_ENTRY_TYPES),
        )
    )
    # По событию на шаг (T-M2-21): каждый шаг, чьё накопленное больше уже записанного,
    # пишет разность и датируется днём шага, а не днём вызова; шаги, покрытые прежними
    # событиями, пропускаются. Идемпотентность - тот же принцип «положено минус уже
    # начислено», применённый к нарастающему итогу шагов.
    written_total = Decimal(already.scalar_one())
    steps = accrual_steps(
        hire_date=employee.hire_date,
        working_year_start=accrual.working_year_start,
        as_of=as_of,
        annual_norm=rules[ANNUAL_LEAVE_DAYS],
        rounding_threshold_days=rules[MONTH_ROUNDING_THRESHOLD_DAYS],
        excluded_days=excluded_days,
    )
    if cover is not None and cover.year_start == accrual.working_year_start:
        # Год импорта закрыт ДО даты остатка (`FR-BAL-001/4`): накопленное на шагах с датой не
        # позже неё покрыто начальным остатком, и нарастающий итог шага сравнивается с покрытием
        # ПЛЮС уже начисленным после него (`already`), а не вместо него: иначе повторный вызов
        # увидел бы только уже записанное и записал бы покрытое второй раз. ГРАНИЦА: начисления
        # ДО даты остатка в том же году (их до остатка быть не должно: он заносится при создании
        # карточки) были бы посчитаны дважды - покрытие их не вычитает.
        covered = [step.accrued for step in steps if step.date <= cover.on_date]
        if covered:
            written_total += covered[-1]
    prefix = f"{attribution.reason_prefix.strip()}: " if attribution else ""
    difference = Decimal(0)
    for step in steps:
        if step.accrued <= written_total:
            continue
        quantity = step.accrued - written_total
        if write:
            session.add(
                LeaveBalanceEntry(
                    employee_id=employee_id,
                    leave_type_id=leave_type_id,
                    working_year_start=accrual.working_year_start,
                    working_year_end=accrual.working_year_end,
                    entry_type=ACCRUAL,
                    quantity=quantity,
                    entry_date=step.date,
                    reason=(
                        prefix + f"Начисление за {step.counted_months}-й месяц рабочего года "
                        f"({step.date.strftime('%d.%m.%Y')}): "
                        f"{step.counted_months} из {MONTHS_IN_YEAR} месяцев"
                    ),
                    actor_account_id=attribution.actor_account_id if attribution else None,
                )
            )
        written_total = step.accrued
        difference += quantity
    if difference > 0 and write:
        await session.flush()
    return difference


@dataclass(frozen=True)
class CatchUpResult:
    accrued: dict[datetime.date, Decimal]  # начало года -> записанное (только > 0)
    skipped: dict[datetime.date, str]  # начало года -> почему не начислялось


async def accrue_all_working_years(
    session: AsyncSession,
    *,
    employee_id: int,
    leave_type_id: int,
    as_of: datetime.date,
    attribution: AccrualAttribution | None = None,
    zone: zoneinfo.ZoneInfo | None = None,
    write: bool = True,
) -> CatchUpResult:
    """Догоняет начисление по ВСЕМ рабочим годам от даты приёма до `as_of`,
    вызывая `accrue_leave` по каждому (своей арифметики и своей записи в журнал
    нет). Завершённые годы начисляются на их последний день (значит, полной
    нормой), текущий - на `as_of`. Повторный вызов ничего не пишет.

    Годы, которые НЕ начисляются, пропускаются и названы в `skipped` с причиной
    (это не ошибка читающего кода): (1) закрытые начальным остатком ЦЕЛИКОМ - годы до года
    импорта (`AccrualClosedError`; год самого остатка закрыт лишь до его даты, `FR-BAL-001/4`);
    (2) БАРЬЕР против выдуманного остатка (решение
    заказчика, `T-M2-19`): годы, ЗАКОНЧИВШИЕСЯ до появления карточки сотрудника в
    Системе (`employees.created_at`; дата - ДЕНЬ ОРГАНИЗАЦИИ по параметру пояса,
    `business_date_of`, `T-M2-40`). Смысл: Система ведёт остаток с
    момента, как узнала о сотруднике, прошлое приходит начальным остатком
    (`initial_import`, `T-M1-36`), а не вычисляется. Граница: год, закончившийся
    ПОСЛЕ появления карточки (в том числе карточка заведена внутри первого
    рабочего года, через неделю после приёма), начисляется целиком; год
    заканчивается в последний день, и карточка, появившаяся в этот день, год
    сохраняет. Если год попадает под оба правила, причина называет оба.
    Остаётся ДЫРА (один текущий год): текущий год сотрудника без импорта
    начисляется с начала года, хотя до появления карточки история использования
    Системе неизвестна. `excluded_days` = 0 для всех лет - оговорка до появления
    учёта отпусков без содержания (M3, `T-M3-37`). Сотрудник принят позже
    `as_of` - пусто. Уволенный: догон идёт не дальше `termination_date` (включительно),
    уволенный без даты - `BalanceEntryError`. `attribution` пробрасывается в `accrue_leave`. Замок -
    тот же единственный, что в `accrue_leave`. `write=False` (`T-M2-33`) пробрасывается туда же:
    `accrued` называет, сколько БЫЛО БЫ записано по каждому году, журнал не меняется."""
    await _require_main_leave_type(session, leave_type_id)
    employee = await lock_employee(session, employee_id)
    if employee is None:
        raise BalanceEntryError("Сотрудник не найден.")
    if employee.termination_date is None and employee.employment_status == "terminated":
        # Инвариант карточки (`deactivate_employee` требует дату увольнения): громкий
        # отказ вместо догадки, до какой даты начислять.
        raise BalanceEntryError(
            "У уволенного сотрудника не указана дата увольнения: начислять не до какой даты."
        )
    if employee.termination_date is not None:
        # Начисление не идёт дальше даты увольнения (последний день работы -
        # включительно, ст. 84.1 ТК РФ): право за время после увольнения не
        # возникает, а `T-M1-37` фиксирует остаток именно на эту дату.
        as_of = min(as_of, employee.termination_date)
    # `zone` - пояс, уже прочитанный вызывающим (один запрос параметра на операцию, PR #198);
    # без него `business_date_of` читает параметр сам.
    card_date = await business_date_of(session, employee.created_at, zone=zone)
    cover = await _initial_balance_cover(session, employee, leave_type_id)
    starts = working_year_starts(employee.hire_date, as_of)
    accrued: dict[datetime.date, Decimal] = {}
    skipped: dict[datetime.date, str] = {}
    for index, start in enumerate(starts):
        is_last = index == len(starts) - 1
        next_start = working_year_start_on(employee.hire_date, index + 1)
        year_as_of = as_of if is_last else next_start - datetime.timedelta(days=1)
        reasons: list[str] = []
        if next_start <= card_date:
            reasons.append(
                f"Рабочий год {start:%d.%m.%Y}-{next_start - datetime.timedelta(days=1):%d.%m.%Y} "
                f"закончился до появления карточки сотрудника в Системе ({card_date:%d.%m.%Y}): "
                "прошлое приходит начальным остатком (initial_import, T-M1-36), а не вычисляется."
            )
        if cover is not None and cover.year_start > start:
            reasons.append(_closed_by_import_message(start, cover))
        if reasons:
            skipped[start] = " ".join(reasons)
            continue
        try:
            written = await accrue_leave(
                session,
                employee_id=employee_id,
                leave_type_id=leave_type_id,
                as_of=year_as_of,
                working_year_start=start,
                attribution=attribution,
                write=write,
            )
        except AccrualClosedError as error:  # защитно: между проверкой и записью
            skipped[start] = str(error)
            continue
        if written > 0:
            accrued[start] = written
    return CatchUpResult(accrued=accrued, skipped=skipped)


@dataclass(frozen=True)
class RecalculationResult:
    closed_years: dict[datetime.date, Decimal]  # начало года -> записанная разность (< 0)
    catch_up: CatchUpResult


def _nothing_recalculated() -> RecalculationResult:
    return RecalculationResult(closed_years={}, catch_up=CatchUpResult({}, {}))


def _accrual_days_differ(
    old_hire_date: datetime.date,
    new_hire_date: datetime.date,
    year_start: datetime.date,
    rules: Mapping[str, int],
) -> bool:
    """Приходятся ли шаги рабочего года `year_start` на разные дни по прежней и новой дате приёма.
    Год, которого по прежней дате не было, не различается: по нему ещё ничего не начислено."""
    if not is_working_year_start(old_hire_date, year_start):
        return False
    old, new = (
        [
            step.date
            for step in accrual_steps(
                hire_date=hire_date,
                working_year_start=year_start,
                as_of=datetime.date.max,
                annual_norm=rules[ANNUAL_LEAVE_DAYS],
                rounding_threshold_days=rules[MONTH_ROUNDING_THRESHOLD_DAYS],
                excluded_days=0,
            )
        ]
        for hire_date in (old_hire_date, new_hire_date)
    )
    return old != new


async def recalculate_balance(
    session: AsyncSession,
    *,
    employee_id: int,
    actor_account_id: int | None,
    as_of: datetime.date,
    changes: Mapping[str, tuple[object, object]],
    zone: zoneinfo.ZoneInfo | None = None,
    initial_balance: Decimal | None = None,
) -> RecalculationResult:
    """Пересчёт остатка при смене даты приёма (`FR-BAL-003`, `T-M2-07`).

    Рабочий год - ФУНКЦИЯ даты приёма (годовщины), поэтому смена даты - это
    переатрибуция (ВЫБРАНО: оставить прежние границы значило бы навсегда
    оставить сотруднику неверный отпускной год). Журнал добавляемый, поэтому:
      1. по каждому рабочему году, которого при новой дате больше нет, пишется по
         `recalculation` на КАЖДЫЙ прежний шаг начисления: та же дата, та же
         величина со знаком минус (`T-M2-32`); прежние строки не правятся. Так же закрывается
         сохранившийся год, шаги которого по новой дате приходятся на другие дни
         (`_accrual_days_differ`: переход между 28 и 29 февраля);
      2. затем `accrue_all_working_years` начисляет по новым годам.
    Причина события формируется системой и называет прежнюю и новую дату.

    СПИСАНИЯ, ВОЗВРАТЫ И КОРРЕКТИРОВКИ исчезающего года остаются на нём (`FR-BAL-003/2`, раздел 13
    п. 84, 85): событий о них не пишется, в общий остаток они входят, минус прежнего года гасит
    показ (`get_display_balances`).

    НАЧАЛЬНЫЙ ОСТАТОК переносится целиком в рабочий год своего дня по новой дате приёма, со
    значением `initial_balance`, которое ввёл HR (`_move_initial_balance`, `/3`, п. 87). Что оно
    введено, если остаток есть, и что новая дата приёма не позже его даты, проверяет вызывающий
    (`employees/hire_date_change.py`) до любой записи; здесь `None` значит «не уточнять».

    ГРОМКИЙ ОТКАЗ (`BalanceConflictError`, ничего не записано): в исчезающем году есть событие
    типа, которого нет в `_NOT_HINDERING_NEW_HIRE_DATE`. Читаются события только основного вида:
    начальный остаток остальных смене даты не мешает и остаётся на прежнем году.

    Сотрудник без событий основного вида - пусто: начислять по нему будет
    ленивое начисление при чтении (`T-M2-19`). Дата приёма не менялась - пусто.
    `changes` - изменённые поля карточки: имя -> (было, стало). Пересчёт идёт
    только по `hire_date`; любое другое имя (например, `leave_category`) принимается,
    но событий не пишет: норма от него сегодня не зависит (`A-3.1`), и это
    намеренно, а не обработано.
    Прочие годы, оставшиеся прежними, пересчёту не подвергаются (начало года, дни шагов и норма те
    же); уменьшение в них эта функция не производит.

    `BR-8` (`T-M2-32`). Закрытие датировано днями ПРЕЖНИХ шагов,
    поэтому прежнее НАЧИСЛЕННОЕ закрытого года равно нулю на каждую дату, а сумма начисленного
    по всем годам на любую дату равна расчёту по новой дате приёма (перебор каждого дня,
    `test_recalculation_close_dates.py`: сдвиги +1 день, +10 дней, +1 месяц, +3 месяца,
    -6 месяцев, целое число лет, уволенный, повторный пересчёт, возврат даты). ЦЕНА:
    начисленное прежнего года на ПРОШЛУЮ дату теперь нулевое - журнал «как было видно
    тогда» для сумм по датам не сохраняется. Закрытий столько же, сколько прежних
    шагов (до двенадцати на год).
    ИДЕМПОТЕНТНОСТЬ: год, у которого сумма `ALREADY_ACCRUED_ENTRY_TYPES` равна нулю,
    не закрывается; закрыто то, что ещё не закрыто (нетто по дате шага, не больше
    начисленного итога года), поэтому пересчёт после возврата даты верен. ЗАКРЫВАЕТСЯ
    только то, что считается начисленным (`accrual`, `recalculation`).
    УВОЛЕННЫЙ: даты закрытия - даты прежних шагов, а они не позже `termination_date`
    (начисление стоит на ней), поэтому позже увольнения закрытий нет.
    ОСТАЁТСЯ (ИЗМЕРЕНО, закреплено `test_known_boundary_a_year_closed_in_one_piece...` в
    `test_recalculation_close_dates.py`; первым это показало ревью PR #194): год,
    закрытый ДО `T-M2-32` одним куском на день
    пересчёта, не переписывается (журнал добавляемый), и пересчёт его не трогает: сумма
    года равна нулю, закрывать нечего. Сценарий «старое закрытие -> возврат даты ->
    повторный сдвиг» (приём 10.03.2026, начислено на 24.10.2026, пересчёт в тот же день,
    новая дата 20.03.2026): после возврата год начисляется заново поверх старых шагов,
    остаток года ненулевой на 215 датах (до 32,66, больше нормы); после повторного
    сдвига остаток исчезнувшего года ненулевой (4,67, 9,33, 13,99) на 92 датах, сумма по
    годам расходится с расчётом на 92 днях (с 24.07.2026). Числа ревью (4,67 на 184
    датах, 214 дней) этим сценарием не воспроизведены. 214 - число из отметки `T-M2-21`
    (24.03-23.10), то есть обычный сценарий до `T-M2-32`, а не старое закрытие. 184 как
    число дат в документах не встречается (только номер PR #184) и остаётся необъяснённым;
    ДОГАДКА: это 92 + 92, сложенные ненулевые даты и расхождение суммы. Закреплены
    измеренные числа.
    РЕШЕНИЕ: отдельной задачи нет - эксплуатации нет (развёртывание M7), такие годы есть
    только в базах разработки, журнал добавляемый; та же развилка, что решена в `T-M2-21`.

    Автор обязателен; `recalculation` пишется только функцией
    `_write_recalculation` с проверкой причины (`strip()`) и автора. Проверка
    автора стоит и здесь, и там НАМЕРЕННО: здесь она отказывает до блокировки и
    чтения журнала, там - последний рубеж для любого другого вызывающего
    `_write_recalculation`; второй слой не лишний. Закрывается
    именно НАЧИСЛЕННОЕ (сумма событий `ALREADY_ACCRUED_ENTRY_TYPES`), а не остаток
    `get_balance`: остаток включает списания и корректировки, и закрытие по остатку
    стёрло бы их. Транзакцией владеет вызывающий: только `flush`.
    Замок - единственный, строка сотрудника, как в `accrue_leave`
    (`accrue_all_working_years` берёт её повторно в той же транзакции).

    ГОНКА ПО `old_hire_date` (`T-M2-07`) закрыта вызывающим: `update_employee` берёт
    строку сотрудника под замок (`refresh(..., with_for_update=True)`) ПОСЛЕ
    цепочки подчинения и ДО чтения «было», поэтому две параллельные правки даты
    приёма сериализуются и вторая пересчитывает от зафиксированной первой; порядок
    «цепочка -> строка» тот же, что у `deactivate_employee`, `import_employees` и
    `update_department`. Что НЕ доказано: отсутствие взаимной блокировки - вывод из
    чтения кода и правил блокировок PostgreSQL, не воспроизведённый прогоном; сама
    сериализация проверена тестом двух параллельных сессий
    (`tests/test_concurrent_org_changes.py`). Эта функция сама замок на входе не
    берёт до чтения карточки: прямой вызывающий без замка получит устаревшее
    «было» в причине."""
    if "hire_date" not in changes:
        # Других полей, влияющих на норму, нет: ни замка, ни чтения журнала.
        return _nothing_recalculated()
    if actor_account_id is None:
        raise BalanceEntryError("Не указан автор пересчёта.")
    leave_type_id = await _main_leave_type_id(session)
    employee = await lock_employee(session, employee_id)
    if employee is None:
        raise BalanceEntryError("Сотрудник не найден.")
    old_hire_date, new_hire_date = changes["hire_date"]
    if not isinstance(old_hire_date, datetime.date) or not isinstance(new_hire_date, datetime.date):
        raise BalanceEntryError("Дата приёма в изменениях должна быть датой.")
    if employee.hire_date != new_hire_date:
        raise BalanceEntryError("Дата приёма в карточке не совпадает с новой датой пересчёта.")
    if old_hire_date == new_hire_date:
        return _nothing_recalculated()

    events = list(
        (
            await session.execute(
                select(LeaveBalanceEntry)
                .where(
                    LeaveBalanceEntry.employee_id == employee_id,
                    LeaveBalanceEntry.leave_type_id == leave_type_id,
                )
                .order_by(LeaveBalanceEntry.entry_date, LeaveBalanceEntry.id)
            )
        ).scalars()
    )
    if not events:
        return _nothing_recalculated()

    vanishing = sorted(
        {
            event.working_year_start
            for event in events
            if not is_working_year_start(new_hire_date, event.working_year_start)
        }
    )
    blocking = [
        event
        for event in events
        if event.working_year_start in vanishing
        and event.entry_type not in _NOT_HINDERING_NEW_HIRE_DATE
    ]
    if blocking:
        listed = "; ".join(
            f"{event.entry_type} {event.quantity} от "
            f"{event.entry_date:%d.%m.%Y} (рабочий год с {event.working_year_start:%d.%m.%Y})"
            for event in blocking
        )
        raise BalanceConflictError(
            "hire_date: Дату приёма изменить нельзя: она сдвинет рабочие годы сотрудника, а к "
            f"прежнему году отнесены события, которые Система переносить не умеет: {listed}. "
            "Карточка не изменена."
        )

    rules = await get_ints(session, ANNUAL_LEAVE_DAYS, MONTH_ROUNDING_THRESHOLD_DAYS)
    shifted = {
        event.working_year_start
        for event in events
        if event.working_year_start not in vanishing
        and _accrual_days_differ(old_hire_date, new_hire_date, event.working_year_start, rules)
    }
    closed: dict[datetime.date, Decimal] = {}
    for start in sorted({*vanishing, *shifted}):
        year_events = [event for event in events if event.working_year_start == start]
        accrued = sum(
            (e.quantity for e in year_events if e.entry_type in ALREADY_ACCRUED_ENTRY_TYPES),
            Decimal(0),
        )
        if accrued == 0:
            # Идемпотентность и возврат даты: закрытый год (начисления и их зеркала
            # дают ноль) второй раз не закрывается.
            continue
        # События одного года могут нести разный конец (сдвиг исключаемыми
        # днями, FR-BAL-001/2): берём самый поздний - итоговую границу года.
        end = max(event.working_year_end for event in year_events)
        # ЗЕРКАЛО НА КАЖДЫЙ ШАГ (T-M2-32): закрытие датировано днём прежнего шага и равно
        # ему со знаком минус, поэтому остаток исчезнувшего года равен нулю на каждую
        # дату, а не только с дня пересчёта. Дата берётся из журнала, а не считается
        # заново. Нетто по дате (начисления плюс уже записанные закрытия) делает пересчёт
        # после возврата даты верным: закрыты только ещё не закрытые шаги.
        net_by_date: dict[datetime.date, Decimal] = {}
        for event in year_events:
            if event.entry_type in ALREADY_ACCRUED_ENTRY_TYPES:
                net_by_date[event.entry_date] = (
                    net_by_date.get(event.entry_date, Decimal(0)) + event.quantity
                )
        remaining = accrued
        for step_date in sorted(net_by_date):
            quantity = min(net_by_date[step_date], remaining)
            if quantity <= 0:
                continue
            await _write_recalculation(
                session,
                employee_id=employee_id,
                leave_type_id=leave_type_id,
                working_year_start=start,
                working_year_end=end,
                quantity=-quantity,
                entry_date=step_date,
                reason=(
                    f"Пересчёт при изменении даты приёма с {old_hire_date:%d.%m.%Y} на "
                    f"{new_hire_date:%d.%m.%Y}: "
                    f"{'закрыт' if start in vanishing else 'начислен заново'} "
                    f"рабочий год {start:%d.%m.%Y}-"
                    f"{end - datetime.timedelta(days=1):%d.%m.%Y} (шаг {step_date:%d.%m.%Y}: "
                    f"{quantity} дн.)"
                ),
                actor_account_id=actor_account_id,
            )
            remaining -= quantity
        closed[start] = -accrued
    reason_prefix = (
        f"Пересчёт при изменении даты приёма с {old_hire_date:%d.%m.%Y} "
        f"на {new_hire_date:%d.%m.%Y}"
    )
    if initial_balance is not None:
        await _move_initial_balance(
            session,
            employee_id=employee_id,
            leave_type_id=leave_type_id,
            new_quantity=initial_balance,
            reason_prefix=reason_prefix,
            actor_account_id=actor_account_id,
        )
    # Начисление по новым годам несёт автора пересчёта и его причину:
    # FR-BAL-003 требует их у КАЖДОЙ записи, порождённой пересчётом, в том числе
    # когда ни один год не исчез (сдвиг на целое число лет) и закрывающих строк нет.
    catch_up = await accrue_all_working_years(
        session,
        employee_id=employee_id,
        leave_type_id=leave_type_id,
        as_of=as_of,
        zone=zone,
        attribution=AccrualAttribution(
            actor_account_id=actor_account_id,
            reason_prefix=reason_prefix,
        ),
    )
    return RecalculationResult(closed_years=closed, catch_up=catch_up)


async def _write_recalculation(
    session: AsyncSession,
    *,
    employee_id: int,
    leave_type_id: int,
    working_year_start: datetime.date,
    working_year_end: datetime.date,
    quantity: Decimal,
    entry_date: datetime.date,
    reason: str,
    actor_account_id: int | None,
) -> None:
    """Единственное место записи `recalculation`: причина (`strip()`: пустая
    строка и пробелы причиной не являются) и автор обязательны ещё в сервисе, а
    не только `CHECK` базы; разность ненулевая."""
    stripped_reason = reason.strip()
    if not stripped_reason:
        raise BalanceEntryError("Не указана причина пересчёта.")
    if actor_account_id is None:
        raise BalanceEntryError("Не указан автор пересчёта.")
    if quantity == 0:
        raise BalanceEntryError("Пересчёт на ноль ничего не меняет.")
    session.add(
        LeaveBalanceEntry(
            employee_id=employee_id,
            leave_type_id=leave_type_id,
            working_year_start=working_year_start,
            working_year_end=working_year_end,
            entry_type=RECALCULATION,
            quantity=quantity,
            entry_date=entry_date,
            reason=stripped_reason,
            actor_account_id=actor_account_id,
        )
    )
    await session.flush()


async def accrue_before_read(
    session: AsyncSession,
    *,
    employee_id: int,
    as_of: datetime.date,
    zone: zoneinfo.ZoneInfo | None = None,
    write: bool = True,
) -> CatchUpResult:
    """Ленивое начисление при чтении (`T-M2-19`, решение заказчика): догоняет
    начисление по основному виду на дату `as_of` через `accrue_all_working_years`
    (своего цикла по годам и своей арифметики нет); остаток после этого читает
    вызывающий через `get_balance`. Звать ПЕРЕД каждым чтением, по которому
    принимается решение, а не только перед показом.

    ЧТЕНИЕ СТАНОВИТСЯ ПИШУЩЕЙ ОПЕРАЦИЕЙ. Эндпоинт идёт в транзакции и сам делает
    `commit`; одновременные чтения по одному сотруднику сериализуются на замке
    строки сотрудника (`FOR UPDATE` в `accrue_all_working_years`). Пишущий `GET`
    выглядит странно, но безопасен и чинить его не надо: повторный вызов на ту же
    дату ничего не пишет (свойство `accrue_leave`, проверено тестом), поэтому
    повтор запроса безопасен.

    Годы, закрытые импортом или барьером, - не ошибка: они приходят в
    `skipped`. Отказ самого начисления (не закрытый год: `BalanceEntryError`,
    `LeaveTypeNotSeededError`) НЕ перехватывается - устаревшее число молча не
    отдаётся. `excluded_days` = 0 - оговорка до периодов без содержания (M3). `write=False` - расчёт
    без записи (`forecast_accrual`)."""
    leave_type_id = await _main_leave_type_id(session)
    return await accrue_all_working_years(
        session,
        employee_id=employee_id,
        leave_type_id=leave_type_id,
        as_of=as_of,
        zone=zone,
        write=write,
    )


async def forecast_accrual(
    session: AsyncSession,
    *,
    employee_id: int,
    as_of: datetime.date,
    zone: zoneinfo.ZoneInfo | None = None,
) -> CatchUpResult:
    """ПРОГНОЗ (`T-M2-33`, `FR-BAL-002/2`): сколько начисления по основному виду сверх уже
    записанного добавилось бы к дате `as_of` позже бизнес-дня, по каждому рабочему году
    (`CatchUpResult.accrued`: начало года -> прогнозное количество, только больше нуля). Это
    ЛЕНИВОЕ НАЧИСЛЕНИЕ БЕЗ ЗАПИСИ (`accrue_before_read(write=False)`): те же шаги, барьер
    появления карточки, закрытие начальным остатком, остановка на дате увольнения,
    `excluded_days` = 0 (`T-M3-37`). Прогноз остатка = записанное + это; журнал не меняется.

    ГРАНИЦЫ: прибавляет ТОЛЬКО начисление; согласованные отпуска уже внутри записанного (списание
    не датируется позже бизнес-дня), дни на согласовании и график не вычтены (подпись на экране
    говорит это прямо); перенос остатка между годами не участвует (`carry_over_policy`,
    `T-M3-30`); вызывать для даты позже бизнес-дня, для прошлой даты записанное не меняется и
    прогнозом не называется. Дату дальше предела горизонта (`FORECAST_HORIZON_YEARS`) отсекает
    вызывающий: функция сама её не проверяет. Стоимость определяется СТАЖЕМ сотрудника (числом
    рабочих лет от приёма), а не расстоянием до даты (измерено ревью PR #201: стаж 26 лет, +1 день -
    318 операторов, +5 лет - 343); прогноз вдвое дороже обычного чтения (два прохода по годам).
    Замок строки сотрудника берётся, как у записи."""
    return await accrue_before_read(
        session, employee_id=employee_id, as_of=as_of, zone=zone, write=False
    )


async def get_working_year(
    session: AsyncSession, employee_id: int, on_date: datetime.date
) -> tuple[datetime.date, datetime.date]:
    """Рабочий год сотрудника, в который попадает `on_date`: (начало, конец
    исключительно). ЕДИНСТВЕННОЕ место, которое отвечает на этот вопрос для слоя
    API (эндпоинт корректировки не вычисляет границы сам, клиент их не присылает).
    Исключаемые дни не учитываются (`excluded_days` = 0, оговорка `T-M2-19`).
    Сотрудника нет или дата раньше приёма - `BalanceEntryError`."""
    hire_date = await session.scalar(select(Employee.hire_date).where(Employee.id == employee_id))
    if hire_date is None:
        raise BalanceEntryError("Сотрудник не найден.")
    try:
        return working_year_containing(hire_date, on_date)
    except ValueError as error:
        raise BalanceEntryError(
            f"Дата {on_date:%d.%m.%Y} раньше даты приёма сотрудника ({hire_date:%d.%m.%Y})."
        ) from error
