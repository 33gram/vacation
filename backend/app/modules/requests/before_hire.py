"""Отсутствия, которые начинаются раньше новой даты приёма (T-M3-36, `FR-EMP-001/9`, решение
заказчика - раздел 13 п. 86): смена даты отклоняется, а отказ их называет.

Зовёт `employees/employee_service.update_employee`. Запрос живёт здесь, а не там: таблицу заявок
модуль сотрудников не читает. Сам этот модуль сотрудников не импортирует, иначе вышел бы цикл.
"""

from __future__ import annotations

import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.leave_request import APPROVED, PENDING, LeaveRequest
from app.models.leave_type import LeaveType


class AbsencesBeforeHireError(Exception):
    """Новая дата приёма позже начала записанных отсутствий. Не `ValueError`: это конфликт с
    записанным, эндпоинт отвечает 409, а не 400 (`CLAUDE.md` «Соглашения»)."""


async def refuse_absences_before(
    session: AsyncSession, employee_id: int, hire_date: datetime.date, *, name_types: bool
) -> None:
    """Отказ, если отсутствие любого вида, согласованное или на согласовании, начинается раньше
    `hire_date`; начало в этот день не мешает. `name_types` - называть ли вид: «больничный» -
    сведения о здоровье (`NFR-SEC-002`), решает вызывающий по роли.

    Вызывающий держит замок строки сотрудника (его же берут подача и перенос), иначе одновременную
    подачу проверка не увидела бы."""
    rows = (
        await session.execute(
            select(LeaveType.name, LeaveRequest.start_date, LeaveRequest.end_date)
            .join(LeaveType, LeaveType.id == LeaveRequest.leave_type_id)
            .where(
                LeaveRequest.employee_id == employee_id,
                LeaveRequest.is_absence,
                LeaveRequest.status.in_((APPROVED, PENDING)),
                LeaveRequest.start_date < hire_date,
            )
            .order_by(LeaveRequest.start_date, LeaveRequest.id)
        )
    ).all()
    if not rows:
        return
    listed = ", ".join(
        (f"«{name}» " if name_types else "") + f"{start:%d.%m.%Y} - {end:%d.%m.%Y}"
        for name, start, end in rows
    )
    raise AbsencesBeforeHireError(
        f"hire_date: Дату приёма изменить нельзя: раньше {hire_date:%d.%m.%Y} начинаются "
        f"отсутствия сотрудника: {listed}. Сначала отмените согласованные и отзовите или отклоните "
        "те, что на согласовании. Карточка не изменена."
    )
