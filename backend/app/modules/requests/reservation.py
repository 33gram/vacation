"""«Зарезервировано заявками» - ОДНА функция (T-M3-05, `plan.md` §4 v1.44, `requirements.md`
§13 п. 50).

Сумма `quantity` заявок сотрудника по виду в статусе `pending` («На согласовании»), КРОМЕ заявок
на отмену (`related_kind = 'cancellation'`: они дни возвращают, `T-M3-07`) и на перенос
(`'transfer'`: новых дней он не просит, а дни исходной уже согласованы, `T-M3-08`); больше ни один
статус резерва не держит. Её зовут оба читателя: проверка остатка при подаче заявки
(`service.create_leave_request`) и эндпоинт остатка (`balances/router.py`, поле
`reserved_by_requests`). Живёт в модуле заявок: модуль остатка заявки не читает, а модуль заявок не
читает журнал (к журналу обращается только `balances/service.py`, сторож
`test_balance_journal_guard`).

ГРАНИЦА: резерв сравнивается с остатком по виду в целом, а не по рабочим годам (к ним
дни относит списание при согласовании); не зависит от даты показа (это заявки на сейчас).
"""

from __future__ import annotations

from decimal import Decimal

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.leave_request import (
    PENDING,
    RELATED_CANCELLATION,
    RELATED_TRANSFER,
    LeaveRequest,
)

# Связанные заявки, которые на согласовании дни не удерживают (`plan.md` §4 v1.47, v1.51).
NOT_HOLDING_KINDS = (RELATED_CANCELLATION, RELATED_TRANSFER)


class ReservationRuleMissingError(RuntimeError):
    """Среди заявок на согласовании есть СВЯЗАННАЯ, чьё правило участия в резерве не решено
    (продление - `T-M3-11`): продление дни добавляет, и молчаливая сумма дала бы неверное
    удержание. Создающая такую заявку задача обязана решить участие, снять этот отказ для своего
    вида связи и закрыть случай тестом (`plan.md` §4 v1.46). Для отмены (`T-M3-07`) и переноса
    (`T-M3-08`) решено: дни не удерживают и в сумму не входят (`NOT_HOLDING_KINDS`)."""


async def reserved_quantity(
    session: AsyncSession, employee_id: int, leave_type_id: int
) -> Decimal:
    related = await session.scalar(
        select(func.count()).where(
            LeaveRequest.employee_id == employee_id,
            LeaveRequest.leave_type_id == leave_type_id,
            LeaveRequest.status == PENDING,
            LeaveRequest.related_kind.is_not(None),
            LeaveRequest.related_kind.not_in(NOT_HOLDING_KINDS),
        )
    )
    if related:
        raise ReservationRuleMissingError(
            f"Среди заявок на согласовании есть связанные ({related}): правило их участия в "
            "резерве не определено. Его задаёт задача, создающая связанные заявки (продление: "
            "T-M3-06, T-M3-11)"
        )
    result = await session.execute(
        select(func.coalesce(func.sum(LeaveRequest.quantity), 0)).where(
            LeaveRequest.employee_id == employee_id,
            LeaveRequest.leave_type_id == leave_type_id,
            LeaveRequest.status == PENDING,
            or_(
                LeaveRequest.related_kind.is_(None),
                LeaveRequest.related_kind.not_in(NOT_HOLDING_KINDS),
            ),
        )
    )
    return Decimal(result.scalar_one())

