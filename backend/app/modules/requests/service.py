"""Сервис создания заявки на отсутствие (T-M3-05, `FR-REQ-001`; правила - `plan.md` §4 v1.44).

Что делает: проверяет вид и сотрудника, считает количество (`calendar/day_count.py`) или берёт
введённое для часового вида, проверяет остаток С УЧЁТОМ заявок на согласовании
(`reservation.reserved_quantity`), записывает заявку в статусе `pending` и создаёт шаги маршрута
(`approvals/routing.create_approval_steps`) - заявка и шаги в одной вложенной транзакции:
отказ маршрута не оставляет ни заявки, ни шагов, даже если вызывающий потом сделает `commit`.

Транзакция и `commit` - на вызывающем (эндпоинт `T-M3-21`): проверка остатка ПИШЕТ в журнал
(ленивое начисление `accrue_before_read`, `T-M2-19`) и берёт замок строки сотрудника, поэтому две
одновременные подачи одного сотрудника сериализуются до `commit` первой.

Тексты отказов - без префикса поля: префикс и код ответа назначает эндпоинт (`T-M3-21`), а
сторож `test_field_error_prefixes_guard` требует префикс одновременно в `app/**` и в клиентском
перечне.

ГРАНИЦЫ (названы в `plan.md` §4 и в отметке `T-M3-05`): разделение на части (`T-M3-06`), перенос
(`transfer.py`), отзыв (`T-M3-07`), отгул на часть смены (`T-M3-14`), подтверждение HR для отпуска
авансом (`FR-BAL-001/3`, `T-M3-35`), списание `usage` при согласовании (`T-M3-34`), обязательный
номер ЭЛН при регистрации больничного (`FR-SICK-001`, `T-M3-10`), блокировка финального
согласования без реквизитов документа (`FR-REQ-005`, `T-M3-09`/`T-M3-22`).
"""

from __future__ import annotations

import dataclasses
import datetime
import unicodedata
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.time_utils import utcnow
from app.models.approval_step import ApprovalStep
from app.models.employee import Employee
from app.models.leave_request import COMPENSATION_BASES, PENDING, LeaveRequest
from app.models.leave_type import LeaveType
from app.modules.approvals.routing import create_approval_steps
from app.modules.balances.service import accrue_before_read, get_total_balance
from app.modules.business_rules.business_day import business_today, business_zone
from app.modules.calendar.day_count import (
    DateOutOfRangeError,
    count_leave_days,
    find_end_date,
)
from app.modules.requests.reservation import reserved_quantity
from app.schemas.leave_request import LeaveRequestCreate

# Коды видов, у которых сервис требует поля (`CHECK` базы кода вида не видит). Код вида - часть
# контракта (миграции `0006`, `0013`).
TIME_OFF_CODES = ("time_off", "time_off_hours")  # отгул: основание обязательно (`FR-DAYOFF-001`)
BUSINESS_TRIP_CODE = "business_trip"  # командировка: место и цель обязательны (`FR-DAYOFF-002`)

# Невидимые символы по краям строки (`plan.md` §4 v1.46): пробельные по Юникоду (`Zs`, `Zl`, `Zp`),
# форматирующие (`Cf`: нулевой ширины, мягкий перенос, метка порядка байтов, соединители) и
# управляющие (`Cc`), плюс всё, что Python считает пробельным. Перечень задан категориями, а не
# списком наугад; измерено: снимается 244 символа (Cf 161, Cc 64, Zs 17, Zl 1, Zp 1).
_INVISIBLE_CATEGORIES = frozenset({"Cf", "Zs", "Zl", "Zp", "Cc"})


def _is_invisible(char: str) -> bool:
    return char.isspace() or unicodedata.category(char) in _INVISIBLE_CATEGORIES


class LeaveRequestError(ValueError):
    """Заявку нельзя подать; текст - причина, без префикса поля."""


class BalanceOverrunNotConfirmedError(Exception):
    """Превышение остатка без явного подтверждения. Это ПРЕДУПРЕЖДЕНИЕ (`FR-REQ-001`,
    `requirements.md` §13 п. 49): блокировки нет, подача проходит с `confirm_balance_overrun`.
    Числа - для текста предупреждения у слоя эндпоинта и формы."""

    def __init__(self, *, requested: Decimal, available: Decimal, unit: str) -> None:
        self.requested = requested
        self.available = available
        self.unit = unit
        super().__init__(
            f"Запрошено {requested}, доступно {available} (остаток по виду за вычетом заявок на "
            "согласовании): подтвердите превышение остатка явно"
        )


@dataclasses.dataclass(frozen=True)
class CreatedLeaveRequest:
    request: LeaveRequest
    steps: list[ApprovalStep]


def clean_text(value: str | None, *, what: str) -> str | None:
    """Нормализация текстового поля: `None` остаётся `None`; невидимые символы по краям снимаются
    (`_is_invisible`); строка, пустая ПОСЛЕ нормализации, возвращается как `""` - решает вызывающий:
    у поля, обязательного для вида, это отказ «значение пустое», у неиспользуемого и необязательного
    поля - то же, что не переданное (`plan.md` §4 v1.46). Символ `NUL` внутри строки отклоняется
    здесь: драйвер базы отвергает его своей ошибкой (измерено), и без этой проверки ответ был
    бы 500. `CHECK` базы эти символы не ловит (измерено: из 244 снимаемых база пропускает 223)."""
    if value is None:
        return None
    if "\x00" in value:
        raise LeaveRequestError(f"{what}: недопустимый символ (NUL)")
    start, end = 0, len(value)
    while start < end and _is_invisible(value[start]):
        start += 1
    while end > start and _is_invisible(value[end - 1]):
        end -= 1
    return value[start:end]


async def create_leave_request(
    session: AsyncSession,
    payload: LeaveRequestCreate,
    *,
    actor_account_id: int,
    now: datetime.datetime | None = None,
) -> CreatedLeaveRequest:
    employee = await session.get(Employee, payload.employee_id)
    if employee is None:
        raise LeaveRequestError("Сотрудник не найден")
    if employee.employment_status == "terminated":
        # `FR-EMP-004/1`: подача новых заявок от имени уволенного блокируется.
        raise LeaveRequestError("Сотрудник уволен: подача новых заявок от его имени закрыта")
    leave_type = await session.get(LeaveType, payload.leave_type_id)
    if leave_type is None:
        raise LeaveRequestError("Вид отсутствия не найден")
    if not leave_type.is_active:
        raise LeaveRequestError("Вид отсутствия выведен из обращения: подача заявок закрыта")

    fields = _validated_fields(payload, leave_type)
    end_date, quantity = await period_and_quantity(
        session,
        leave_type,
        start_date=payload.start_date,
        end_date=payload.end_date,
        quantity=payload.quantity,
    )
    overrun = await _check_balance(session, employee, leave_type, quantity, payload)

    request = LeaveRequest(
        employee_id=employee.id,
        leave_type_id=leave_type.id,
        start_date=payload.start_date,
        end_date=end_date,
        quantity=quantity,
        status=PENDING,
        created_by_account_id=actor_account_id,
        balance_overrun_confirmed=overrun,
        **fields,
    )
    # Вложенная транзакция: отказ маршрута откатывает и заявку, и шаги, что бы ни сделал
    # вызывающий дальше (ошибки маршрута не глотаются - подача отказывает целиком).
    async with session.begin_nested():
        session.add(request)
        await session.flush()
        steps = await create_approval_steps(session, request, now=now or utcnow())
    return CreatedLeaveRequest(request=request, steps=steps)


def _validated_fields(payload: LeaveRequestCreate, leave_type: LeaveType) -> dict[str, object]:
    """Поля, зависящие от вида: нормализация и обязательность; поле, чужое для вида, - отказ."""
    code = leave_type.code
    is_time_off = code in TIME_OFF_CODES
    is_trip = code == BUSINESS_TRIP_CODE
    if is_time_off:
        if payload.basis is None:
            raise LeaveRequestError("Для отгула нужно указать основание")
    elif payload.basis is not None or payload.worked_date is not None:
        raise LeaveRequestError("Основание и дата отработанного дня указываются только для отгула")
    if payload.worked_date is not None and payload.basis not in COMPENSATION_BASES:
        raise LeaveRequestError(
            "Дата отработанного дня указывается только при основании-компенсации"
        )
    destination = clean_text(payload.trip_destination, what="Место командировки")
    purpose = clean_text(payload.trip_purpose, what="Цель командировки")
    if is_trip:
        # Поле ОБЯЗАТЕЛЬНО для вида: пустая строка - отказ «значение пустое», не «не передано».
        for value, what in ((destination, "Место командировки"), (purpose, "Цель командировки")):
            if value == "":
                raise LeaveRequestError(f"{what}: значение пустое")
        if destination is None or purpose is None:
            raise LeaveRequestError("Для командировки нужно указать место и цель")
    else:
        # Поле для вида НЕ используется: пустая (в том числе после нормализации) строка - то же,
        # что не переданное, форма с `""` вместо `null` ложного отказа не получает.
        destination = destination or None
        purpose = purpose or None
        if destination is not None or purpose is not None:
            raise LeaveRequestError("Место и цель указываются только для командировки")
    # Номер документа необязателен при подаче (`FR-REQ-005`: блокируется финальное согласование):
    # пустая строка - не переданный номер.
    number = clean_text(payload.document_number, what="Номер документа") or None
    has_document_fields = (
        number is not None
        or payload.document_date_from is not None
        or payload.document_date_to is not None
    )
    if has_document_fields and not leave_type.requires_document:
        raise LeaveRequestError("Реквизиты документа указываются только для вида с документом")
    if (
        payload.document_date_from is not None
        and payload.document_date_to is not None
        and payload.document_date_to < payload.document_date_from
    ):
        raise LeaveRequestError("Дата окончания документа раньше даты начала")
    return {
        "basis": payload.basis,
        "worked_date": payload.worked_date,
        "trip_destination": destination,
        "trip_purpose": purpose,
        "document_number": number,
        "document_date_from": payload.document_date_from,
        "document_date_to": payload.document_date_to,
    }


async def period_and_quantity(
    session: AsyncSession,
    leave_type: LeaveType,
    *,
    start_date: datetime.date,
    end_date: datetime.date | None,
    quantity: Decimal | None,
) -> tuple[datetime.date, Decimal]:
    """Дата окончания и количество (`plan.md` v1.45); один расчёт на подачу и перенос
    (`transfer.py`). Вид в ЧАСАХ: дата окончания обязательна, а количество - это ЧАСЫ, ввод человека
    (`FR-DAYOFF-001`); форма «количество дней вместо даты окончания» к нему не применяется. Вид в
    ДНЯХ: ровно одно из двух - дата окончания (количество считает Система по календарю) ИЛИ
    количество дней N (дату окончания выводит Система: N-й считаемый день); обе формы вместе или ни
    одной - отказ, два источника истины недопустимы."""
    if leave_type.unit == "hours":
        if end_date is None:
            raise LeaveRequestError(
                "Для вида в часах укажите дату окончания периода и количество часов: количество "
                "дней вместо даты окончания к нему не применяется, там количество - это часы"
            )
        _require_period(start_date, end_date)
        if quantity is None or quantity <= 0:
            raise LeaveRequestError("Для вида в часах нужно указать количество часов больше нуля")
        # ПОТОЛОК здравого смысла, а не бизнес-правило (`plan.md` §4 v1.46): часов не больше, чем
        # их в сутках за все календарные дни периода. Длина смены и допустимое число часов -
        # предмет `T-M3-14`.
        calendar_days = (end_date - start_date).days + 1
        if quantity > 24 * calendar_days:
            raise LeaveRequestError(
                f"Количество часов ({quantity}) больше, чем часов в сутках за период "
                f"({24 * calendar_days}): проверьте ввод"
            )
        return end_date, quantity
    rule = leave_type.counted_non_working_days
    if quantity is not None:
        # Сначала само количество: ноль и дробное называются своей причиной, а не «обе формы».
        if quantity <= 0:
            raise LeaveRequestError("Количество дней должно быть больше нуля")
        if quantity != quantity.to_integral_value():
            raise LeaveRequestError("Количество дней должно быть целым")
    if end_date is not None and quantity is not None:
        raise LeaveRequestError(
            "Укажите либо дату окончания, либо количество дней, но не оба: два источника "
            "расходились бы"
        )
    if end_date is None and quantity is None:
        raise LeaveRequestError("Укажите дату окончания или количество дней")
    if quantity is not None:
        days = int(quantity)
        try:
            found = await find_end_date(session, start_date, days, rule)
        except DateOutOfRangeError as error:
            raise LeaveRequestError(str(error)) from error
        return found, Decimal(days)
    assert end_date is not None
    _require_period(start_date, end_date)
    days = await count_leave_days(session, start_date, end_date, rule)
    if days <= 0:
        raise LeaveRequestError("В период не входит ни одного дня, который считается отсутствием")
    return end_date, Decimal(days)


def _require_period(start: datetime.date, end: datetime.date) -> None:
    if end < start:
        raise LeaveRequestError("Дата окончания раньше даты начала")


async def _check_balance(
    session: AsyncSession,
    employee: Employee,
    leave_type: LeaveType,
    quantity: Decimal,
    payload: LeaveRequestCreate,
) -> bool:
    """Проверка остатка; результат - значение `balance_overrun_confirmed`. Порядок обязателен
    (`T-M2-19`): ленивое начисление на СЕГОДНЯШНИЙ бизнес-день, затем чтение. Сравнение - по виду
    в целом (отнесение дней к рабочим годам - `T-M3-34`/`T-M3-36`, ВЫБРАННОЕ толкование
    «остаток по данному виду»). Доступно = остаток минус дни заявок на согласовании. Превышение
    без подтверждения - `BalanceOverrunNotConfirmedError`; блокировки нет ни для одного вида. По
    видам без `balance_tracked` проверки нет вовсе."""
    if not leave_type.balance_tracked:
        return False
    zone = await business_zone(session)
    today = await business_today(session, zone=zone)
    await accrue_before_read(session, employee_id=employee.id, as_of=today, zone=zone)
    balance = await get_total_balance(session, employee.id, leave_type.id, as_of=today)
    reserved = await reserved_quantity(session, employee.id, leave_type.id)
    available = balance - reserved
    if quantity <= available:
        return False
    if not payload.confirm_balance_overrun:
        raise BalanceOverrunNotConfirmedError(
            requested=quantity, available=available, unit=leave_type.unit
        )
    return True
