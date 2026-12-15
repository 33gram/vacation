"""«Зарезервировано заявками» - ОДНА функция (T-M3-05, `plan.md` §4 v1.44, `requirements.md`
§13 п. 50).

Сумма `quantity` заявок сотрудника по виду в статусе `pending` («На согласовании»); больше ни один
статус резерва не держит. Её зовут оба читателя: проверка остатка при подаче заявки
(`service.create_leave_request`) и эндпоинт остатка (`balances/router.py`, поле
`reserved_by_requests`). Живёт в модуле заявок: модуль остатка заявки не читает, а модуль заявок не
читает журнал (к журналу обращается только `balances/service.py`, сторож
`test_balance_journal_guard`).

ГРАНИЦА: резерв сравнивается с остатком по виду в целом, а не по рабочим годам (`T-M3-34`,
`T-M3-36`); не зависит от даты показа (это заявки на сейчас).
"""

from __future__ import annotations

from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.leave_request import PENDING, LeaveRequest


class ReservationRuleMissingError(RuntimeError):
    """Среди заявок на согласовании есть СВЯЗАННАЯ (перенос, продление, отмена): правила её
    участия в резерве нет. Перенос удерживает дни иначе, чем отмена (она их возвращает) и чем
    продление (оно их добавляет), поэтому одним фильтром это не чинится, а молчаливая сумма дала бы
    двойное удержание. Правило принадлежит `T-M3-06`/`T-M3-07`/`T-M3-08`/`T-M3-11` (и `T-M3-21` при
    создании): создающая связанную заявку задача обязана решить участие, снять этот отказ и
    закрыть случай тестом (`plan.md` §4 v1.46)."""


async def reserved_quantity(
    session: AsyncSession, employee_id: int, leave_type_id: int
) -> Decimal:
    related = await session.scalar(
        select(func.count()).where(
            LeaveRequest.employee_id == employee_id,
            LeaveRequest.leave_type_id == leave_type_id,
            LeaveRequest.status == PENDING,
            LeaveRequest.related_kind.is_not(None),
        )
    )
    if related:
        raise ReservationRuleMissingError(
            f"Среди заявок на согласовании есть связанные ({related}): правило их участия в "
            "резерве не определено. Его задаёт задача, создающая связанные заявки (перенос, "
            "продление, отмена: T-M3-06, T-M3-07, T-M3-08, T-M3-11)"
        )
    result = await session.execute(
        select(func.coalesce(func.sum(LeaveRequest.quantity), 0)).where(
            LeaveRequest.employee_id == employee_id,
            LeaveRequest.leave_type_id == leave_type_id,
            LeaveRequest.status == PENDING,
        )
    )
    return Decimal(result.scalar_one())

