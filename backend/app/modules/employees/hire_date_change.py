"""Начальный остаток и общий остаток при смене даты приёма и право её менять
(T-M3-46, T-M3-47; `FR-BAL-003/3`-`/6`, `FR-EMP-001/11`; раздел 13 п. 87-91).

Зовёт `employee_service.update_employee` под замком строки сотрудника и до любой записи. Журнал
остатка читают и пишут функции модуля `balances`, здесь - только правила правки карточки.
"""

from __future__ import annotations

import datetime
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.employee import Employee
from app.modules.auth.hr_authority import (
    HR_ADMIN,
    SYSTEM_ADMIN,
    is_own_card,
    may_edit_balance,
    who_edits_balance,
)
from app.modules.balances.service import (
    BalanceConflictError,
    InitialBalance,
    get_initial_balance,
)
from app.modules.requests.service import format_quantity
from app.schemas.employee import EmployeeUpdate, HireDateLock


class HireDateForbiddenError(Exception):
    """403: сменить дату приёма или ввести начальный остаток `actor` не вправе."""


@dataclass(frozen=True)
class HireDateRights:
    """Вправе ли пользователь менять дату приёма в этой карточке. Одно на правку и на ответ
    карточки, поэтому форма и отказ сервера не расходятся."""

    lock: HireDateLock | None  # почему нельзя; `None` - можно
    initial: InitialBalance | None  # действующий начальный остаток по основному виду
    may_enter_initial: bool


async def hire_date_rights(
    session: AsyncSession, viewer: Account, employee_id: int
) -> HireDateRights:
    initial = await get_initial_balance(session, employee_id)
    may_enter = await may_edit_balance(session, viewer, employee_id)
    lock: HireDateLock | None = None
    if viewer.role not in (HR_ADMIN, SYSTEM_ADMIN):
        lock = "role"  # карточки не правит; о начальном остатке ему не говорят
    elif is_own_card(viewer, employee_id):
        lock = "own_card"
    elif initial is not None and not may_enter:
        lock = "initial_balance"
    return HireDateRights(lock=lock, initial=initial, may_enter_initial=may_enter)


def refuse_own_hire_date(actor: Account, employee: Employee, rights: HireDateRights) -> None:
    """`FR-EMP-001/11`, раздел 13 п. 91. Зовут, только если дата приёма меняется."""
    if rights.lock == "own_card":
        raise HireDateForbiddenError(
            "hire_date: Дату приёма в своей карточке изменить нельзя. Это делает "
            f"{who_edits_balance(actor, employee.id)}. Остальные поля можно менять."
        )


def check_initial_balance(
    actor: Account, employee: Employee, payload: EmployeeUpdate, rights: HireDateRights
) -> None:
    """Отказывает, если правку нельзя принять из-за начального остатка по основному виду.

    Ввод обязателен при ЛЮБОЙ смене даты приёма, в том числе на целые годы и на прежнее число:
    какой остаток верен по новой дате, знает только HR. Отказ по праву действующего значения не
    называет."""
    entered, initial = payload.initial_balance, rights.initial
    if entered is not None and not rights.may_enter_initial:
        raise HireDateForbiddenError(
            f"initial_balance: Начальный остаток вводит {who_edits_balance(actor, employee.id)}."
        )
    if payload.hire_date == employee.hire_date:
        if entered is not None:
            raise ValueError(
                "initial_balance: Начальный остаток вводится только при смене даты приёма."
            )
        return
    if initial is None:
        if entered is not None:
            raise ValueError(
                "initial_balance: Начального остатка у сотрудника нет: уточнять нечего."
            )
        return
    if not rights.may_enter_initial:
        raise HireDateForbiddenError(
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

