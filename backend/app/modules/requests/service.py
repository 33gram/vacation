"""Сервис создания заявки на отсутствие (T-M3-05, `FR-REQ-001`; правила - `plan.md` §4 v1.44, права
и дата начала - v1.53, `T-M3-21`; пересечение дат - v1.57, `T-M3-42`).

Что делает: проверяет сотрудника, право подающего (`can_submit_for`), вид и дату начала, считает
количество (`calendar/day_count.py`) или берёт введённое для часового вида, проверяет остаток С
УЧЁТОМ заявок на согласовании
(`reservation.reserved_quantity`), записывает заявку в статусе `pending` и создаёт шаги маршрута
(`approvals/routing.create_approval_steps`) - заявка и шаги в одной вложенной транзакции:
отказ маршрута не оставляет ни заявки, ни шагов, даже если вызывающий потом сделает `commit`.

Транзакция и `commit` - на вызывающем (эндпоинт `T-M3-21`): проверка остатка ПИШЕТ в журнал
(ленивое начисление `accrue_before_read`, `T-M2-19`). Строка сотрудника берётся под замок для ВСЕХ
видов сразу после проверки права (`lock_employee`): две одновременные подачи одного сотрудника
сериализуются до `commit` первой, и вторая видит её заявку. ПОРЯДОК ЗАХВАТА: «заявка ->
сотрудник» (`plan.md` §4 v1.57, «Пересечение дат», (5)); подача строк заявок не блокирует.

Отказы различаются ТИПОМ, а не текстом: «не найден», «нет права», «мешает состояние» и ошибка
ввода; ошибка ввода называет поля (`LeaveRequestError.problems`), а префикс и код ответа ставит
эндпоинт (`router.py`). Независимые нарушения ввода собирает `InputProblems` и отказывает один
раз; календарь, остаток и маршрут идут после, только при чистом вводе (`plan.md` §4 v1.54, (12)).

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
from collections.abc import Sequence
from decimal import Decimal

from sqlalchemy import ColumnElement, func, select, true
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.text_safety import forbidden_character
from app.core.time_utils import utcnow
from app.models.account import Account
from app.models.approval_step import ApprovalStep
from app.models.employee import Employee
from app.models.leave_request import APPROVED, COMPENSATION_BASES, PENDING, LeaveRequest
from app.models.leave_type import LeaveType
from app.modules.approvals.routing import create_approval_steps
from app.modules.auth.rbac import is_in_management_chain
from app.modules.balances.service import accrue_before_read, get_total_balance, lock_employee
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
TIME_OFF_HOURS_CODE = "time_off_hours"
TIME_OFF_CODES = ("time_off", TIME_OFF_HOURS_CODE)  # отгул: основание обязательно (`FR-DAYOFF-001`)
BUSINESS_TRIP_CODE = "business_trip"  # командировка: место и цель обязательны (`FR-DAYOFF-002`)
SICK_CODE = "sick"  # больничный: задним числом подаёт не только HR (`requirements.md` §13 п. 58)
MATERNITY_CODE = "maternity_childcare"  # отпуск по беременности, родам и уходу за ребёнком

# Предел длины заявки от начала до конца включительно, в календарных днях, для видов в днях и в
# часах (`FR-REQ-001/7`, `requirements.md` §13 п. 65). Он же не даёт количеству переполнить
# столбец `quantity`: дней не больше предела, часов - не больше 24 на каждый день периода.
MAX_PERIOD_DAYS = 366
MAX_MATERNITY_PERIOD_DAYS = 1461

# Состояния, в которых заявка занимает даты, и как их называет отказ о пересечении.
_OCCUPYING = {PENDING: "на согласовании", APPROVED: "согласована"}

HR_ADMIN_ROLE = "hr_admin"

# Невидимые символы по краям строки (`plan.md` §4 v1.46): пробельные по Юникоду (`Zs`, `Zl`, `Zp`),
# форматирующие (`Cf`: нулевой ширины, мягкий перенос, метка порядка байтов, соединители) и
# управляющие (`Cc`), плюс всё, что Python считает пробельным. Перечень задан категориями, а не
# списком наугад; измерено: снимается 244 символа (Cf 161, Cc 64, Zs 17, Zl 1, Zp 1).
_INVISIBLE_CATEGORIES = frozenset({"Cf", "Zs", "Zl", "Zp", "Cc"})


def _is_invisible(char: str) -> bool:
    return char.isspace() or unicodedata.category(char) in _INVISIBLE_CATEGORIES


class LeaveRequestError(ValueError):
    """Действие с заявкой отклонено; текст - причина, без префикса поля. Сам этот тип - ошибка
    ВВОДА; «не найдена» и «мешает состояние» - подтипы ниже.

    `problems` - пары (поле, текст). Поле `None` - отказ про запрос в целом. Один отказ называет
    ВСЕ нарушенные поля (`CLAUDE.md`, «Соглашения»): `LeaveRequestError.of_fields`."""

    def __init__(self, text: str, *, field: str | None = None) -> None:
        self.problems: tuple[tuple[str | None, str], ...] = ((field, text),)
        super().__init__(text)

    @classmethod
    def of_fields(cls, problems: Sequence[tuple[str, str]]) -> LeaveRequestError:
        error = cls("; ".join(text for _, text in problems))
        error.problems = tuple(problems)
        return error


class InputProblems:
    """Нарушения ввода, собранные за один проход: одно на поле (первое названное), чтобы отказ
    назвал все поля сразу, а клиент не получил два текста с одним префиксом."""

    def __init__(self) -> None:
        self._texts: dict[str, str] = {}

    def add(self, field: str, text: str) -> None:
        self._texts.setdefault(field, text)

    def __contains__(self, field: str) -> bool:
        return field in self._texts

    def refuse_if_any(self) -> None:
        if self._texts:
            raise LeaveRequestError.of_fields(list(self._texts.items()))


class LeaveRequestNotFoundError(LeaveRequestError):
    """Нет сотрудника (подача) или заявки (отзыв, отмена, перенос)."""


class LeaveRequestStateError(LeaveRequestError):
    """Запрос сам по себе верен, но мешает СОСТОЯНИЕ записанных данных: статус заявки, открытая
    связанная заявка, начавшийся отпуск, увольнение сотрудника."""


class LeaveRequestPermissionError(Exception):
    """Действие не вправе выполнять эта учётная запись. Подача отвечает 403; отзыв, отмена и
    перенос (п. 51, 66) - 404, одинаково с «Заявка не найдена»."""


def format_quantity(quantity: Decimal) -> str:
    """Количество для текста: из базы приходит `14.00`, из расчёта - `15`; вид один, без нулей."""
    return f"{quantity.normalize():f}"


class BalanceOverrunNotConfirmedError(Exception):
    """Превышение остатка без явного подтверждения. Это ПРЕДУПРЕЖДЕНИЕ (`FR-REQ-001`,
    `requirements.md` §13 п. 49): блокировки нет, подача проходит с `confirm_balance_overrun`.
    Числа - для текста предупреждения у слоя эндпоинта и формы."""

    def __init__(self, *, requested: Decimal, available: Decimal, unit: str) -> None:
        self.requested = requested
        self.available = available
        self.unit = unit
        super().__init__(
            f"Запрошено {format_quantity(requested)}, доступно {format_quantity(available)} "
            "(остаток по виду за вычетом заявок на согласовании): подтвердите превышение остатка "
            "явно"
        )


@dataclasses.dataclass(frozen=True)
class CreatedLeaveRequest:
    request: LeaveRequest
    steps: list[ApprovalStep]


def clean_text(value: str | None, *, what: str, field: str) -> str | None:
    """Нормализация текстового поля: `None` остаётся `None`; невидимые символы по краям снимаются
    (`_is_invisible`); строка, пустая ПОСЛЕ нормализации, возвращается как `""` - решает вызывающий:
    у поля, обязательного для вида, это отказ «значение пустое», у неиспользуемого и необязательного
    поля - то же, что не переданное (`plan.md` §4 v1.46). Символ `NUL` и одиночный суррогат внутри
    строки отклоняются здесь (`core/text_safety.forbidden_character`): поля заявки объявлены
    обычной строкой, а не `SafeText`, чтобы отказ нёс префикс поля. Отказ значения не повторяет.
    Снимаемые по краям символы `CHECK` базы ловит не все (измерено: из 244 пропускает 223)."""
    if value is None:
        return None
    forbidden = forbidden_character(value)
    if forbidden == "NUL":
        raise LeaveRequestError(f"{what}: недопустимый символ (NUL)", field=field)
    if forbidden == "surrogate":
        raise LeaveRequestError(f"{what}: недопустимый символ (часть символа)", field=field)
    start, end = 0, len(value)
    while start < end and _is_invisible(value[start]):
        start += 1
    while end > start and _is_invisible(value[end - 1]):
        end -= 1
    return value[start:end]


async def can_submit_for(session: AsyncSession, actor: Account, employee_id: int) -> bool:
    """Вправе ли учётная запись подать заявку за сотрудника (раздел 7 требований): за себя - по
    карточке, а не по роли; за свою команду - вся цепочка вниз; `hr_admin` - за любого. Роли
    `accountant` и `system_admin` видят всех, но подавать за другого сами по себе не дают."""
    if actor.role == HR_ADMIN_ROLE:
        return True
    if actor.employee_id is None:
        return False
    if actor.employee_id == employee_id:
        return True
    return await is_in_management_chain(session, actor.employee_id, employee_id)


async def _require_right_to_submit(session: AsyncSession, actor: Account, employee_id: int) -> None:
    if not await can_submit_for(session, actor, employee_id):
        raise LeaveRequestPermissionError(
            "Подать заявку можно за себя, руководителю - за свою команду, HR-администратору - за "
            "любого сотрудника"
        )


async def create_leave_request(
    session: AsyncSession,
    payload: LeaveRequestCreate,
    *,
    actor: Account,
    now: datetime.datetime | None = None,
) -> CreatedLeaveRequest:
    employee = await session.get(Employee, payload.employee_id)
    if employee is None:
        raise LeaveRequestNotFoundError("Сотрудник не найден")
    await _require_right_to_submit(session, actor, employee.id)
    # Под замком и перечитана: увольнение и дата приёма, закоммиченные за время ожидания, действуют.
    employee = await lock_employee(session, employee.id)
    if employee is None:
        raise LeaveRequestNotFoundError("Сотрудник не найден")
    # И право: за время ожидания сотрудника могли перевести в другую команду (ревью PR #218, П1).
    await _require_right_to_submit(session, actor, employee.id)
    if employee.employment_status == "terminated":
        # `FR-EMP-004/1`: подача новых заявок от имени уволенного блокируется.
        raise LeaveRequestStateError("Сотрудник уволен: подача новых заявок от его имени закрыта")
    leave_type = await session.get(LeaveType, payload.leave_type_id)
    if leave_type is None:
        raise LeaveRequestError("Вид отсутствия не найден", field="leave_type_id")
    if not leave_type.is_active:
        raise LeaveRequestError(
            "Вид отсутствия выведен из обращения: подача заявок закрыта", field="leave_type_id"
        )
    problems = InputProblems()
    check_not_before_hire(problems, employee, payload.start_date)
    await _check_not_backdated(problems, session, leave_type, payload.start_date, actor)
    fields = _check_fields(problems, payload, leave_type)
    check_period(
        problems,
        leave_type,
        start_date=payload.start_date,
        end_date=payload.end_date,
        quantity=payload.quantity,
    )
    problems.refuse_if_any()

    end_date, quantity = await period_and_quantity(
        session,
        leave_type,
        start_date=payload.start_date,
        end_date=payload.end_date,
        quantity=payload.quantity,
    )
    # До остатка: иначе человек подтвердил бы превышение и лишь потом узнал о пересечении.
    await refuse_overlap(
        session,
        employee_id=employee.id,
        leave_type=leave_type,
        start_date=payload.start_date,
        end_date=end_date,
    )
    overrun = await _check_balance(session, employee, leave_type, quantity, payload)

    request = LeaveRequest(
        employee_id=employee.id,
        leave_type_id=leave_type.id,
        start_date=payload.start_date,
        end_date=end_date,
        quantity=quantity,
        status=PENDING,
        created_by_account_id=actor.id,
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


def check_not_before_hire(
    problems: InputProblems, employee: Employee, start_date: datetime.date
) -> None:
    """Отсутствие не начинается раньше даты приёма - отказ всем (п. 58). Общая с переносом."""
    if start_date < employee.hire_date:
        problems.add(
            "start_date",
            f"Дата начала раньше даты приёма сотрудника ({employee.hire_date:%d.%m.%Y})",
        )


async def _check_not_backdated(
    problems: InputProblems,
    session: AsyncSession,
    leave_type: LeaveType,
    start_date: datetime.date,
    actor: Account,
) -> None:
    """Задним числом подаёт только HR-администратор; больничный - любой, кто вправе подавать:
    номер ЭЛН появляется после начала болезни (п. 58)."""
    if actor.role == HR_ADMIN_ROLE or leave_type.code == SICK_CODE:
        return
    if start_date < await business_today(session):
        problems.add(
            "start_date",
            "Дата начала раньше сегодняшнего дня: задним числом заявку подаёт HR-администратор",
        )


def _check_fields(
    problems: InputProblems, payload: LeaveRequestCreate, leave_type: LeaveType
) -> dict[str, object]:
    """Поля, зависящие от вида: нормализация и обязательность; поле, чужое для вида, - нарушение.
    Возвращённые значения годны, только если нарушений не набралось."""

    def text(value: str | None, *, what: str, field: str) -> str | None:
        try:
            return clean_text(value, what=what, field=field)
        except LeaveRequestError as error:
            problems.add(field, str(error))
            return None

    if leave_type.code in TIME_OFF_CODES:
        if payload.basis is None:
            problems.add("basis", "Для отгула нужно указать основание")
        elif payload.worked_date is not None and payload.basis not in COMPENSATION_BASES:
            problems.add(
                "worked_date",
                "Дата отработанного дня указывается только при основании-компенсации",
            )
    else:
        if payload.basis is not None:
            problems.add("basis", "Основание указывается только для отгула")
        if payload.worked_date is not None:
            problems.add("worked_date", "Дата отработанного дня указывается только для отгула")

    destination = text(
        payload.trip_destination, what="Место командировки", field="trip_destination"
    )
    purpose = text(payload.trip_purpose, what="Цель командировки", field="trip_purpose")
    if leave_type.code == BUSINESS_TRIP_CODE:
        # Поле ОБЯЗАТЕЛЬНО для вида: пустая строка - отказ «значение пустое», не «не передано».
        # Нарушение, уже названное у поля (недопустимый символ), `add` не заменяет.
        if not destination:
            problems.add("trip_destination", f"Место командировки: {_missing(destination)}")
        if not purpose:
            problems.add("trip_purpose", f"Цель командировки: {_missing(purpose)}")
    else:
        # Поле для вида НЕ используется: пустая (в том числе после нормализации) строка - то же,
        # что не переданное, форма с `""` вместо `null` ложного отказа не получает.
        destination = destination or None
        purpose = purpose or None
        if destination is not None:
            problems.add("trip_destination", "Место указывается только для командировки")
        if purpose is not None:
            problems.add("trip_purpose", "Цель указывается только для командировки")

    # Номер документа необязателен при подаче (`FR-REQ-005`: блокируется финальное согласование):
    # пустая строка - не переданный номер.
    number = text(payload.document_number, what="Номер документа", field="document_number") or None
    date_from, date_to = payload.document_date_from, payload.document_date_to
    if not leave_type.requires_document:
        only = "указывается только для вида с документом"
        if number is not None:
            problems.add("document_number", f"Номер документа {only}")
        if date_from is not None:
            problems.add("document_date_from", f"Дата начала документа {only}")
        if date_to is not None:
            problems.add("document_date_to", f"Дата окончания документа {only}")
    elif date_from is not None and date_to is not None and date_to < date_from:
        problems.add("document_date_to", "Дата окончания документа раньше даты начала")
    return {
        "basis": payload.basis,
        "worked_date": payload.worked_date,
        "trip_destination": destination,
        "trip_purpose": purpose,
        "document_number": number,
        "document_date_from": date_from,
        "document_date_to": date_to,
    }


def _missing(value: str | None) -> str:
    return "значение пустое" if value == "" else "нужно указать"


def _period_limit(leave_type: LeaveType) -> int:
    return MAX_MATERNITY_PERIOD_DAYS if leave_type.code == MATERNITY_CODE else MAX_PERIOD_DAYS


def _too_long(
    leave_type: LeaveType, start_date: datetime.date, end_date: datetime.date
) -> str | None:
    """Текст отказа, если период длиннее предела; иначе `None`."""
    days, limit = (end_date - start_date).days + 1, _period_limit(leave_type)
    if days <= limit:
        return None
    return f"Период слишком длинный ({days} календарных дней): предел для заявки - {limit}"


def check_period(
    problems: InputProblems,
    leave_type: LeaveType,
    *,
    start_date: datetime.date,
    end_date: datetime.date | None,
    quantity: Decimal | None,
) -> None:
    """Проверки периода, которым не нужен календарь (`plan.md` v1.45); общие с переносом.

    Вид в ЧАСАХ: дата окончания обязательна, а количество - это ЧАСЫ, ввод человека
    (`FR-DAYOFF-001`); форма «количество дней вместо даты окончания» к нему не применяется. Вид в
    ДНЯХ: ровно одно из двух - дата окончания (количество считает Система по календарю) ИЛИ
    количество дней N (дату окончания выводит Система: N-й считаемый день); обе формы вместе или ни
    одной - отказ, два источника истины недопустимы."""
    ordered = end_date is not None and end_date >= start_date
    if end_date is not None and not ordered:
        problems.add("end_date", "Дата окончания раньше даты начала")
    if ordered and (too_long := _too_long(leave_type, start_date, end_date)):
        problems.add("end_date", too_long)
    if leave_type.unit == "hours":
        if end_date is None:
            problems.add(
                "end_date",
                "Для вида в часах укажите дату окончания периода и количество часов: количество "
                "дней вместо даты окончания к нему не применяется, там количество - это часы",
            )
        if quantity is None or quantity <= 0:
            problems.add("quantity", "Для вида в часах нужно указать количество часов больше нуля")
        elif ordered:
            # ПОТОЛОК здравого смысла, а не бизнес-правило (`plan.md` §4 v1.46): часов не больше,
            # чем их в сутках за все календарные дни периода. Длина смены и допустимое число часов -
            # предмет `T-M3-14`.
            hours = 24 * ((end_date - start_date).days + 1)
            if quantity > hours:
                problems.add(
                    "quantity",
                    f"Количество часов ({format_quantity(quantity)}) больше, чем часов в сутках за "
                    f"период ({hours}): проверьте ввод",
                )
        return
    if quantity is None:
        if end_date is None:
            problems.add("end_date", "Укажите дату окончания или количество дней")
        return
    # Сначала само количество: ноль и дробное называются своей причиной, а не «обе формы».
    if quantity <= 0:
        problems.add("quantity", "Количество дней должно быть больше нуля")
    elif quantity != quantity.to_integral_value():
        problems.add("quantity", "Количество дней должно быть целым")
    elif end_date is not None:
        problems.add(
            "quantity",
            "Укажите либо дату окончания, либо количество дней, но не оба: два источника "
            "расходились бы",
        )
    elif quantity > _period_limit(leave_type):
        problems.add(
            "quantity",
            f"Слишком много дней: предел для заявки - {_period_limit(leave_type)} календарных "
            "дней от начала до конца",
        )


async def period_and_quantity(
    session: AsyncSession,
    leave_type: LeaveType,
    *,
    start_date: datetime.date,
    end_date: datetime.date | None,
    quantity: Decimal | None,
) -> tuple[datetime.date, Decimal]:
    """Дата окончания и количество по календарю; один расчёт на подачу и перенос (`transfer.py`).
    Ввод обязан пройти `check_period`: здесь остаётся только то, что без календаря не узнать."""
    if leave_type.unit == "hours":
        assert end_date is not None and quantity is not None
        return end_date, quantity
    rule = leave_type.counted_non_working_days
    if quantity is not None:
        days = int(quantity)
        try:
            found = await find_end_date(session, start_date, days, rule)
        except DateOutOfRangeError as error:
            raise LeaveRequestError(str(error), field="quantity") from error
        # В количество входят не все дни периода: он бывает длиннее введённого числа.
        if too_long := _too_long(leave_type, start_date, found):
            raise LeaveRequestError(too_long, field="quantity")
        return found, Decimal(days)
    assert end_date is not None
    days = await count_leave_days(session, start_date, end_date, rule)
    if days <= 0:
        raise LeaveRequestError(
            "В период не входит ни одного дня, который считается отсутствием", field="end_date"
        )
    return end_date, Decimal(days)


def _blocks(new_code: str) -> ColumnElement[bool]:
    """Какие виды существующих заявок мешают новой (таблица - `plan.md` §4 v1.57)."""
    if new_code == SICK_CODE:
        return LeaveType.code == SICK_CODE
    if new_code == TIME_OFF_HOURS_CODE:
        return LeaveType.code != TIME_OFF_HOURS_CODE
    return true()


async def refuse_overlap(
    session: AsyncSession,
    *,
    employee_id: int,
    leave_type: LeaveType,
    start_date: datetime.date,
    end_date: datetime.date,
    original_id: int | None = None,
) -> None:
    """Отказ, если период занят другой заявкой сотрудника (`FR-REQ-001/6`); общая с переносом, его
    исходная - `original_id`. Обе границы периода включительны. Вызывающий держит замок строки
    сотрудника (`lock_employee`), иначе две одновременные подачи не увидели бы друг друга."""
    query = (
        select(
            LeaveType.name,
            LeaveRequest.start_date,
            LeaveRequest.end_date,
            LeaveRequest.status,
            func.count().over(),
        )
        .join(LeaveType, LeaveType.id == LeaveRequest.leave_type_id)
        .where(
            LeaveRequest.employee_id == employee_id,
            LeaveRequest.is_absence,
            LeaveRequest.status.in_(_OCCUPYING),
            LeaveRequest.start_date <= end_date,
            LeaveRequest.end_date >= start_date,
            _blocks(leave_type.code),
        )
        .order_by(LeaveRequest.start_date, LeaveRequest.id)
        .limit(1)
    )
    if original_id is not None:
        query = query.where(LeaveRequest.id != original_id)
    found = (await session.execute(query)).one_or_none()
    if found is None:
        return
    name, start, end, status, count = found
    more = f" (мешает ещё заявок: {count - 1})" if count > 1 else ""
    # Что делать, сказано одинаково для любого состояния: мешающих может быть несколько, разных.
    raise LeaveRequestStateError(
        f"Даты заняты другой заявкой сотрудника: «{name}», {start:%d.%m.%Y} - {end:%d.%m.%Y}, "
        f"{_OCCUPYING[status]}{more}. Выберите другие даты. Чтобы занять эти, мешающую заявку "
        "нужно отозвать, а согласованную - отменить: даты освободятся, когда отмену согласуют"
    )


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
