"""Общие хелперы тестов подачи заявки (не тесты - pytest их не собирает)."""

from __future__ import annotations

import dataclasses
import datetime
import itertools
from decimal import Decimal

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.employee import Employee
from app.models.leave_type import LeaveType
from app.models.production_calendar_day import ProductionCalendarDay
from app.modules.balances.service import adjust_balance
from tests.modules.auth.factories import make_account, make_employee

_seq = itertools.count(1)
WORKING_YEAR = (datetime.date(2026, 1, 1), datetime.date(2027, 1, 1))


@dataclasses.dataclass(frozen=True)
class Ctx:
    employee_id: int
    manager_id: int
    hr_account_id: int
    own_account_id: int


async def make_ctx(session: AsyncSession) -> Ctx:
    """Сотрудник с руководителем и учётной записью, HR-автор (подаёт от имени сотрудника)."""
    n = next(_seq)
    manager = await make_employee(session, email=f"req-boss-{n}@company.local")
    employee = await make_employee(
        session, email=f"req-emp-{n}@company.local", manager_id=manager.id
    )
    own = await make_account(session, employee_id=employee.id, role="employee", auth_type="ldap")
    hr = await make_account(session, login=f"req-hr-{n}", role="hr_admin")
    return Ctx(employee.id, manager.id, hr.id, own.id)


async def make_kind(
    session: AsyncSession,
    *,
    unit: str = "calendar_days",
    counted: str = "all",
    tracked: bool = True,
    requires_document: bool = False,
    is_active: bool = True,
    code: str | None = None,
) -> LeaveType:
    """Свой вид отсутствия: учёт по событиям журнала, без начисления (начисление только у
    основного вида), поэтому остаток задаётся точно (`give_balance`)."""
    kind = LeaveType(
        code=code or f"test_kind_{next(_seq)}",
        name="Тестовый вид",
        is_paid="full",
        unit=unit,
        reduces_main_balance=False,
        balance_tracked=tracked,
        requires_document=requires_document,
        requires_approval=True,
        annual_limit=None,
        carry_over_policy="none",
        counted_non_working_days=counted,
        is_active=is_active,
    )
    session.add(kind)
    await session.flush()
    return kind


async def give_balance(
    session: AsyncSession, ctx: Ctx, kind: LeaveType, quantity: int | Decimal
) -> None:
    """Остаток по виду - одно событие корректировки с датой в прошлом (до бизнес-дня)."""
    await adjust_balance(
        session,
        employee_id=ctx.employee_id,
        leave_type_id=kind.id,
        working_year_start=WORKING_YEAR[0],
        working_year_end=WORKING_YEAR[1],
        quantity=Decimal(quantity),
        reason="остаток для теста",
        actor_account_id=ctx.hr_account_id,
        entry_date=datetime.date(2026, 1, 2),
    )


async def load_calendar(session: AsyncSession, years: tuple[int, ...] = (2026, 2027)) -> None:
    """Производственный календарь на годы: суббота и воскресенье - выходные, остальные дни
    рабочие, кроме праздников (1 января и 1 мая)."""
    holidays = {(1, 1), (5, 1)}
    rows = []
    for year in years:
        day = datetime.date(year, 1, 1)
        last = datetime.date(year, 12, 31)
        while True:
            if (day.month, day.day) in holidays:
                kind = "holiday"
            elif day.weekday() >= 5:
                kind = "weekend"
            else:
                kind = "working"
            rows.append(ProductionCalendarDay(date=day, day_type=kind))
            if day == last:  # на 9999 год `day + 1` переполнило бы `datetime.date`
                break
            day += datetime.timedelta(days=1)
    session.add_all(rows)
    await session.flush()


async def kind_by_code(session: AsyncSession, code: str) -> LeaveType:
    return (await session.execute(select(LeaveType).where(LeaveType.code == code))).scalar_one()


async def delete_default_route(session: AsyncSession) -> None:
    """Убирает сид маршрута по умолчанию в транзакции теста (она откатывается)."""
    await session.execute(
        text(
            "DELETE FROM approval_route_steps WHERE route_id IN "
            "(SELECT id FROM approval_routes WHERE leave_type_id IS NULL AND department_id IS NULL)"
        )
    )
    await session.execute(
        text("DELETE FROM approval_routes WHERE leave_type_id IS NULL AND department_id IS NULL")
    )


async def terminate(session: AsyncSession, employee_id: int) -> None:
    employee = await session.get(Employee, employee_id)
    employee.employment_status = "terminated"
    employee.termination_date = datetime.date(2026, 6, 1)
    await session.flush()
