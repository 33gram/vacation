"""Начальный остаток и общий остаток при смене даты приёма (T-M3-46, `FR-BAL-003/3`-`/6`;
решения заказчика - раздел 13 п. 87-89).

Зовёт `employee_service.update_employee` под замком строки сотрудника и до любой записи. Журнал
остатка читают и пишут функции модуля `balances`, здесь - только правила правки карточки.
"""

from __future__ import annotations

import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.employee import Employee
from app.modules.auth.hr_authority import may_edit_balance, who_edits_balance
from app.modules.balances.service import (
    BalanceConflictError,
    get_initial_balance,
)
from app.modules.requests.service import format_quantity
from app.schemas.employee import EmployeeUpdate


class InitialBalanceForbiddenError(Exception):
    """403: вводить начальный остаток вправе только тот, кто правит остаток (`FR-BAL-004/3`)."""


async def check_initial_balance(
    session: AsyncSession, actor: Account, employee: Employee, payload: EmployeeUpdate
) -> None:
    """Отказывает, если правку нельзя принять из-за начального остатка по основному виду.

    Ввод обязателен при ЛЮБОЙ смене даты приёма, в том числе на целые годы и на прежнее число:
    какой остаток верен по новой дате, знает только HR. Отказ по праву действующего значения не
    называет."""
    entered = payload.initial_balance
    may_enter = await may_edit_balance(session, actor, employee.id)
    if entered is not None and not may_enter:
        raise InitialBalanceForbiddenError(
            f"initial_balance: Начальный остаток вводит {who_edits_balance(actor, employee.id)}."
        )
    if payload.hire_date == employee.hire_date:
        if entered is not None:
            raise ValueError(
                "initial_balance: Начальный остаток вводится только при смене даты приёма."
            )
        return
    initial = await get_initial_balance(session, employee.id)
    if initial is None:
        if entered is not None:
            raise ValueError(
                "initial_balance: Начального остатка у сотрудника нет: уточнять нечего."
            )
        return
    if not may_enter:
        raise InitialBalanceForbiddenError(
            "hire_date: У сотрудника есть начальный остаток, вместе с датой приёма его вводят "
            f"заново. Это делает {who_edits_balance(actor, employee.id)}. "
            "Остальные поля можно менять."
        )
    if payload.hire_date > initial.on_date:
        raise BalanceConflictError(
            "hire_date: Дату приёма изменить нельзя: начальный остаток занесён на "
            f"{initial.on_date:%d.%m.%Y}, новая дата приёма не может быть позже этого дня. "
            "Карточка не изменена."
        )
    if entered is None:
        raise ValueError(
            "initial_balance: Дата приёма меняется: введите начальный остаток на "
            f"{initial.on_date:%d.%m.%Y} заново. Сейчас он равен "
            f"{format_quantity(initial.quantity)}."
        )


def balance_change_date(employee: Employee, today: datetime.date) -> datetime.date:
    """День, на который карточка показывает остаток до и после (`FR-BAL-003/6`): бизнес-день, а у
    уже уволенного - дата увольнения. Будущее увольнение дня не сдвигает: был бы прогноз."""
    return min(today, employee.termination_date or today)

