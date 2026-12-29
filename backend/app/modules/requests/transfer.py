"""Сервис переноса согласованного отпуска (T-M3-08, `FR-REQ-004`, `BR-6`; правила - `plan.md` §4
v1.52, `requirements.md` v1.56, раздел 13 п. 54-57 - решения заказчика от 22.12.2026; пересечение
дат - v1.57, `T-M3-42`).

`create_transfer_request` создаёт НОВУЮ связанную заявку (`related_kind = 'transfer'`) по маршруту
заново; исходная НЕ меняется и становится `superseded` при согласовании переноса
(`withdrawal.supersede_original_request`, зовёт `T-M3-22`).

Право, блокировка исходной, «отмена - не отсутствие» и «нет открытой связанной» - общие с отменой
(`withdrawal.py`), расчёт периода и количества - общий с подачей (`service.period_and_quantity`).
Порядок захвата строк - «заявка -> сотрудник» (`plan.md` §4 v1.57, «Пересечение дат», (5)):
исходная, затем, после проверки права, строка сотрудника; остальные заявки цепочки читаются без
блокировки (даты начала сервис не меняет).

Остаток НЕ проверяется: дни уже согласованы, а больше исходного перенос не просит (п. 55).

СРОК ИСПОЛЬЗОВАНИЯ - предупреждение, а не блокировка (`TransferDeadlineNotConfirmedError`).
Подтверждение в базе не хранится: выход за срок вычисляется из дат (`usage_deadline`), и показ
согласующему (`T-M3-27`) зовёт ту же функцию.

Транзакция и `commit` - на вызывающем. Тексты отказов - без префикса поля (его и код ответа
ставит `router.py` по типу отказа и имени поля). Отказы календаря
(`ProductionCalendarNotLoadedError`, `ProductionCalendarGapError`) и маршрута (`Approval*Error`)
проходят как при подаче.

ГРАНИЦЫ: исходный отпуск начался между созданием и согласованием переноса - `T-M3-22`; часть не
менее 14 дней при уменьшении числа дней - `T-M3-06`; реквизиты документа не копируются, их вносит
`T-M3-09`; списание и возврат дней - при согласовании (`decision.py`).
"""

from __future__ import annotations

import datetime
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.time_utils import utcnow
from app.models.account import Account
from app.models.employee import Employee
from app.models.leave_request import APPROVED, PENDING, RELATED_TRANSFER, LeaveRequest
from app.models.leave_type import LeaveType
from app.modules.approvals.routing import create_approval_steps
from app.modules.balances.accrual import add_months
from app.modules.balances.service import get_working_year, lock_employee
from app.modules.business_rules.business_day import business_today
from app.modules.business_rules.service import LEAVE_USAGE_DEADLINE_MONTHS, get_int
from app.modules.requests.service import (
    CreatedLeaveRequest,
    InputProblems,
    LeaveRequestError,
    LeaveRequestPermissionError,
    LeaveRequestStateError,
    check_not_before_hire,
    check_period,
    format_quantity,
    period_and_quantity,
    refuse_overlap,
)
from app.modules.requests.withdrawal import (
    can_cancel_or_transfer,
    lock_request,
    refuse_open_related,
    require_absence,
)
from app.schemas.leave_request import LeaveTransferCreate

# Коды видов - часть контракта (миграция `0006`), как `service.TIME_OFF_CODES`.
TRANSFERABLE_CODES = ("annual_paid", "additional_paid", "unpaid", "study")  # отпуска, п. 57
# Отпуска, которые предоставляются ЗА РАБОЧИЙ ГОД: только у них есть срок использования (`BR-6`).
WORKING_YEAR_CODES = ("annual_paid", "additional_paid")


class TransferDeadlineNotConfirmedError(Exception):
    """Новый отпуск кончается позже срока использования (`BR-6`), и это не подтверждено явно. Это
    ПРЕДУПРЕЖДЕНИЕ: с `confirm_deadline_overrun` перенос проходит. Даты - для текста у слоя
    эндпоинта и формы."""

    def __init__(self, *, last_day: datetime.date, requested_end: datetime.date) -> None:
        self.last_day = last_day
        self.requested_end = requested_end
        super().__init__(
            f"Отпуск нужно использовать не позднее {last_day:%d.%m.%Y}, а перенос заканчивается "
            f"{requested_end:%d.%m.%Y}: подтвердите выход за срок явно"
        )


class TransferChainError(RuntimeError):
    """Связи переносов замкнуты в цикл. Сервис такого не создаёт (связь задаётся только при
    создании строки), значит, данные изменены в обход него: отказ громкий."""


async def create_transfer_request(
    session: AsyncSession,
    original_id: int,
    payload: LeaveTransferCreate,
    *,
    actor: Account,
    now: datetime.datetime | None = None,
) -> CreatedLeaveRequest:
    original = await lock_request(session, original_id)
    if not can_cancel_or_transfer(actor, original):
        raise LeaveRequestPermissionError(
            "Инициировать перенос вправе сотрудник, чьё это отсутствие, и HR-администратор"
        )
    if original.status != APPROVED:
        raise LeaveRequestStateError("Перенести можно только согласованную заявку")
    require_absence(original)
    # Под замком и перечитана, как при подаче; строка есть - на неё ссылается заявка.
    employee = await lock_employee(session, original.employee_id)
    assert employee is not None
    if employee.employment_status == "terminated":
        # Перенос создаёт новое отсутствие (`FR-EMP-004/1`); исключение п. 52 - только для отмены.
        raise LeaveRequestStateError("Сотрудник уволен: перенос отпуска от его имени закрыт")
    leave_type = await session.get_one(LeaveType, original.leave_type_id)
    # `is_active` не проверяется намеренно: право на отпуск уже согласовано.
    if leave_type.code not in TRANSFERABLE_CODES:
        raise LeaveRequestStateError(
            "Этот вид отсутствия не переносится: даты меняют отменой заявки и подачей новой"
        )
    today = await business_today(session)
    if original.start_date <= today:
        raise LeaveRequestStateError(
            "Отпуск уже начался: перенести можно только не начавшийся отпуск"
        )
    await refuse_open_related(session, original)

    problems = InputProblems()
    if payload.start_date < today:
        problems.add("start_date", "Новая дата начала раньше сегодняшнего дня")
    check_not_before_hire(problems, employee, payload.start_date)
    check_period(
        problems,
        leave_type,
        start_date=payload.start_date,
        end_date=payload.end_date,
        quantity=payload.quantity,
    )
    # Введённое количество сравнивается до расчёта, выведенное из дат - после него.
    if payload.quantity is not None and payload.quantity > original.quantity:
        problems.add("quantity", _too_many_days(payload.quantity, original))
    problems.refuse_if_any()
    end_date, quantity = await period_and_quantity(
        session,
        leave_type,
        start_date=payload.start_date,
        end_date=payload.end_date,
        quantity=payload.quantity,
    )
    if (payload.start_date, end_date) == (original.start_date, original.end_date):
        raise LeaveRequestError("Новый период совпадает с исходным: переносить нечего")
    if quantity > original.quantity:
        raise LeaveRequestError(_too_many_days(quantity, original), field="end_date")
    # До предупреждения о сроке, как при подаче - до предупреждения об остатке.
    await refuse_overlap(
        session,
        employee_id=original.employee_id,
        leave_type=leave_type,
        start_date=payload.start_date,
        end_date=end_date,
        original_id=original.id,
    )
    last_day = await usage_deadline(session, original)
    if last_day is not None and end_date > last_day and not payload.confirm_deadline_overrun:
        raise TransferDeadlineNotConfirmedError(last_day=last_day, requested_end=end_date)

    transfer = LeaveRequest(
        employee_id=original.employee_id,
        leave_type_id=original.leave_type_id,
        start_date=payload.start_date,
        end_date=end_date,
        quantity=quantity,
        status=PENDING,
        created_by_account_id=actor.id,
        balance_overrun_confirmed=False,
        related_request_id=original.id,
        related_kind=RELATED_TRANSFER,
    )
    # Вложенная транзакция, как при подаче: отказ маршрута откатывает и заявку, и шаги.
    async with session.begin_nested():
        session.add(transfer)
        await session.flush()
        steps = await create_approval_steps(session, transfer, now=now or utcnow())
    return CreatedLeaveRequest(request=transfer, steps=steps)


def _too_many_days(quantity: Decimal, original: LeaveRequest) -> str:
    return (
        f"Дней в переносе ({format_quantity(quantity)}) больше, чем в исходной заявке "
        f"({format_quantity(original.quantity)}): дополнительные дни подаются отдельной заявкой"
    )


async def usage_deadline(session: AsyncSession, request: LeaveRequest) -> datetime.date | None:
    """Последний день, в который отпуск ещё можно использовать (`BR-6`): конец рабочего года
    (исключительно) + `leave_usage_deadline_months` месяцев - 1 день. `None` - у вида срока нет.

    Рабочий год - по дате начала ПЕРВОЙ заявки цепочки переносов (п. 56), поэтому для исходной
    заявки и для её переноса ответ один. Если она начинается раньше НЫНЕШНЕЙ даты приёма (дату
    исправили позже, `PR #222 review`, С4), рабочий год берётся по дате приёма: более раннего у
    сотрудника нет. ГРАНИЦА: отпуск, данный за более ранний год, получит срок
    позже настоящего (годы, с которых дни списаны, срок не читает: условие в `T-M3-08`). Месяцы
    прибавляются к концу года, а не к дате приёма: у принятого 29 февраля срок в високосном году на
    день раньше конца следующего рабочего года."""
    leave_type = await session.get_one(LeaveType, request.leave_type_id)
    if leave_type.code not in WORKING_YEAR_CODES:
        return None
    hire_date = (
        await session.scalars(select(Employee.hire_date).where(Employee.id == request.employee_id))
    ).one()
    given_on = max(await _first_start_date(session, request.id), hire_date)
    _, year_end = await get_working_year(session, request.employee_id, given_on)
    months = await get_int(session, LEAVE_USAGE_DEADLINE_MONTHS)
    try:
        return add_months(year_end, months) - datetime.timedelta(days=1)
    except ValueError:  # срок за пределом дат (31.12.9999): любая допустимая дата в него входит
        return datetime.date.max


async def _first_start_date(session: AsyncSession, request_id: int) -> datetime.date:
    """Дата начала самой первой заявки цепочки: вверх по связям `transfer`. Читаются столбцы, а не
    объекты сессии: связь, изменённая в обход сервиса, видна такой, какая она в базе."""
    visited: set[int] = set()
    current = request_id
    while True:
        if current in visited:
            raise TransferChainError(
                f"Связи переносов замкнуты в цикл (заявка {current}): первую заявку не найти"
            )
        visited.add(current)
        start_date, kind, parent = (
            await session.execute(
                select(
                    LeaveRequest.start_date,
                    LeaveRequest.related_kind,
                    LeaveRequest.related_request_id,
                ).where(LeaveRequest.id == current)
            )
        ).one()
        if kind != RELATED_TRANSFER:
            return start_date
        current = parent
