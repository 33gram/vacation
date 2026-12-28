"""Согласованные отсутствия, которые заканчиваются позже даты увольнения (T-M3-34, `FR-EMP-004/13`,
решение заказчика - раздел 13 п. 81): увольнение проходит, а Система называет их и просит отменить.

Одна функция на оба ответа - деактивации (`employees/employee_router.py`) и остатка
(`balances/router.py`). Запрос живёт здесь, а не в `balances`: тот модуль заявок не читает и только
отвечает, какие из них списаны.

Больничный (код `sick`) не называется: болезнь может законно продолжаться после увольнения (п. 82).
Остальные виды называются все, в том числе без остатка.

Замещённой исходной здесь нет (статус `superseded`), поэтому согласованная отмена убирает строку.
Заявка на отмену - не отсутствие. ГРАНИЦА: отмена возвращает все дни, в том числе использованные до
увольнения; использованную часть HR вносит корректировкой, и `adjust_used_part` называет, у каких
отсутствий она есть.
"""

from __future__ import annotations

import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.leave_request import APPROVED, LeaveRequest
from app.models.leave_type import LeaveType
from app.modules.balances.service import charged_requests
from app.modules.requests.service import SICK_CODE
from app.schemas.balance import AbsenceAfterTermination


async def absences_after_termination(
    session: AsyncSession, employee_id: int, last_day: datetime.date
) -> list[AbsenceAfterTermination]:
    """По дате начала. `charged` - списано ли отсутствие с остатка НА ДАТУ УВОЛЬНЕНИЯ."""
    rows = (
        await session.execute(
            select(
                LeaveRequest.id,
                LeaveRequest.start_date,
                LeaveRequest.end_date,
                LeaveRequest.quantity,
                LeaveType.name,
                LeaveType.unit,
            )
            .join(LeaveType, LeaveType.id == LeaveRequest.leave_type_id)
            .where(
                LeaveRequest.employee_id == employee_id,
                LeaveRequest.status == APPROVED,
                LeaveRequest.is_absence,
                LeaveRequest.end_date > last_day,
                LeaveType.code != SICK_CODE,
            )
            .order_by(LeaveRequest.start_date, LeaveRequest.id)
        )
    ).all()
    charged = await charged_requests(session, [row.id for row in rows], as_of=last_day)
    return [
        AbsenceAfterTermination(
            request_id=row.id,
            leave_type_name=row.name,
            start_date=row.start_date,
            end_date=row.end_date,
            quantity=row.quantity,
            unit=row.unit,
            charged=row.id in charged,
            adjust_used_part=row.id in charged and row.start_date <= last_day,
        )
        for row in rows
    ]
