"""Схемы остатка отпуска (T-M2-11, `FR-BAL-002`, `FR-BAL-004`)."""

from __future__ import annotations

import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field

from app.models.leave_balance_entry import LEAVE_BALANCE_ENTRY_TYPES
from app.schemas.leave_type import Unit
from app.schemas.types import DbId, SafeText

# Выведен из того же кортежа, что и `CheckConstraint` таблицы: источник значений один, схема
# OpenAPI получает перечисление (TS-клиент - union). Приём как в `schemas/leave_type.py`.
EntryType = Literal[*LEAVE_BALANCE_ENTRY_TYPES]


class BalanceEntryOut(BaseModel):
    """Событие истории остатка. `actor_name` - ТОЛЬКО подпись автора: идентификатор
    аккаунта в ответ не отдаётся (внутренний). «Система» - начисляет система; ФИО -
    автор с карточкой; без карточки - нейтральная подпись («Администратор»,
    «Пользователь системы»), логин не показывается."""

    id: int
    entry_type: EntryType
    quantity: Decimal
    entry_date: datetime.date
    working_year_start: datetime.date
    working_year_end: datetime.date
    reason: str | None
    actor_name: str

    model_config = {"from_attributes": True}


class AccrualYearOut(BaseModel):
    """Начисления одного рабочего года, свёрнутые сервером (`T-M2-30`, `FR-BAL-002`):
    сумма событий `accrual` года на дату запроса. Это агрегат, а не событие: у него нет
    ни `id`, ни причины, ни автора, и в `history` он не входит. Клиент итог не считает,
    а показывает как пришёл. Год без событий `accrual` (например, только начальный
    остаток) в списке отсутствует."""

    working_year_start: datetime.date
    working_year_end: datetime.date
    accrued: Decimal  # сумма `accrual` года на дату запроса (без пересчётов и корректировок)
    last_accrual_date: datetime.date  # дата последнего начисления года, не позже даты запроса


class LeaveTypeBalanceOut(BaseModel):
    """Остаток по одному виду (`FR-BAL-002`)."""

    leave_type_id: int
    code: str
    name: str
    unit: Unit
    # Рабочий год, в который попадает дата запроса; `None` - дата раньше приёма.
    working_year_start: datetime.date | None
    working_year_end: datetime.date | None
    # Остаток за этот рабочий год на дату запроса, ДЛЯ ПОКАЗА (`FR-BAL-002/3`): минус других лет уже
    # вычтен, поэтому число может отличаться от суммы событий года в `history` и `accrual_years`.
    balance: Decimal
    total_balance: Decimal  # сумма по ВСЕМ рабочим годам на дату запроса
    # Сколько минуса одних рабочих лет вычтено из остатка других; 0 - вычитания не было.
    netted_between_years: Decimal
    # ПРОГНОЗ (`T-M2-33`, `FR-BAL-002/2`), свойство ВИДА: `None` значит ровно одно - по этому виду
    # числа выше ЗАПИСАНЫ в журнале (дата не позже бизнес-дня, либо по виду нет начисления, и вперёд
    # по нему ничего не считалось). Число (в том числе 0) - дата позже бизнес-дня и по виду
    # прогноз считался: `balance` и `total_balance` РАСЧЁТНЫЕ, а это число - начисление, которое в
    # них входит сверх записанного и в журнал не записано. Клиент разности не считает.
    forecast_accrual: Decimal | None
    # ЗАРЕЗЕРВИРОВАНО ЗАЯВКАМИ (`T-M3-05`, `requirements.md` §13 п. 50): сумма количеств заявок
    # сотрудника по виду в статусе «На согласовании» (`requests.reservation.reserved_quantity`).
    # Заявки на сейчас: от `as_of` не зависит; из `balance`, `total_balance` и прогноза НЕ
    # вычтено - показывается отдельной величиной. Клиент разности не считает.
    reserved_by_requests: Decimal
    # События БЕЗ начислений, по возрастанию даты; начисления - в `accrual_years` (`T-M2-30`).
    history: list[BalanceEntryOut]
    accrual_years: list[AccrualYearOut]  # по возрастанию начала года


class AbsenceAfterTermination(BaseModel):
    """Согласованное отсутствие, которое заканчивается позже даты увольнения и не отменено. Кроме
    больничного (`requirements.md` §13 п. 82)."""

    request_id: int
    leave_type_name: str
    start_date: datetime.date
    end_date: datetime.date
    quantity: Decimal  # дни или часы заявки: дат в ней может быть больше (праздники)
    unit: Unit
    charged: bool = Field(description="Списано ли с остатка на дату увольнения.")
    adjust_used_part: bool = Field(
        description=(
            "Списано и началось не позже даты увольнения: отмена вернёт и использованные дни, их "
            "вносит корректировка."
        )
    )


class EmployeeBalancesOut(BaseModel):
    employee_id: int
    as_of: datetime.date
    # Бизнес-день СЕРВЕРА (`NFR-LOC-002`): клиент называет по нему дату журнала в подписи прогноза
    # и не считает «сегодня» по своим часам. Не то же, что `as_of` (дата показа, по умолчанию он).
    today: datetime.date
    # `True` - `as_of` позже бизнес-дня (`today`): по видам с начислением числа остатка РАСЧЁТНЫЕ
    # (прогноз, только начисление; дни заявок на согласовании в числах не вычтены, а показаны
    # отдельно (`reserved_by_requests`); запланированные отпуска не учтены; какие виды - см.
    # `forecast_accrual`), `history` и `accrual_years` - записанное до `today`. Признак называет
    # сервер: клиент дат не сравнивает (`T-M2-13`).
    is_forecast: bool
    # Дата увольнения сотрудника; `None` - не деактивирован. Может быть позже бизнес-дня.
    termination_date: datetime.date | None
    # `True` - запрошенная дата (`as_of` или, без неё, бизнес-день) позже даты увольнения, и
    # ответ дан НА ДАТУ УВОЛЬНЕНИЯ (`as_of` - она же), а не на запрошенную (`FR-EMP-004/8`):
    # подмена названа явно, молча она не делается.
    capped_at_termination: bool
    # Есть ли отметка фиксации остатка (`FR-EMP-004/10`); у деактивированных до `T-M1-37` - нет.
    has_termination_closeout: bool
    # Сколько событий журнала (по любому виду, кроме автоматического начисления, списаний и
    # возвратов по заявкам) датировано позже даты увольнения и в остаток на неё НЕ входят
    # (`FR-EMP-004/11`); 0 - таких нет или
    # сотрудник не уволен.
    events_after_termination: int
    # Согласованные отсутствия, которые заканчиваются позже даты увольнения (`FR-EMP-004/13`).
    absences_after_termination: list[AbsenceAfterTermination]
    balances: list[LeaveTypeBalanceOut]


class InitialBalanceOut(BaseModel):
    """Действующий начальный остаток по основному виду (`FR-BAL-003/3`): занесённый импортом с
    учётом уточнений."""

    on_date: datetime.date  # день, на который он занесён; уточнение его не меняет
    quantity: Decimal


class BalanceChangeOut(BaseModel):
    """Общий остаток основного вида до и после смены даты приёма (`FR-BAL-003/6`)."""

    as_of: datetime.date  # бизнес-день, а если дата увольнения раньше него - она
    before: Decimal
    after: Decimal
    # Есть ли то, что HR ставил под прежнюю дату приёма: Система просит это проверить.
    has_initial_balance: bool
    has_adjustments: bool


class BalanceAdjustRequest(BaseModel):
    """Ручная корректировка (`FR-BAL-004`). `reason` - обязательное поле схемы;
    пустая строка и одни пробелы отклоняются сервисом. Рабочий год клиент не
    присылает: его определяет модуль `balances` по `entry_date`."""

    leave_type_id: DbId
    quantity: Decimal = Field(max_digits=7, decimal_places=2)
    reason: SafeText
    entry_date: datetime.date | None = Field(
        default=None,
        description=(
            "Дата, на которую действует корректировка; по умолчанию бизнес-день (NFR-LOC-002), у "
            "сотрудника с датой увольнения, не позже бизнес-дня, - она. Не может быть в будущем и "
            "позже даты увольнения: корректировка фиксирует уже случившееся (отказ 400)."
        ),
    )


class BalanceAdjustOut(BaseModel):
    leave_type_id: int
    working_year_start: datetime.date
    working_year_end: datetime.date
    # Новый остаток за этот рабочий год ПО ЖУРНАЛУ: минус других лет не вычтен (`FR-BAL-002/3` - о
    # показе); экран после корректировки перечитывает остаток.
    balance: Decimal
