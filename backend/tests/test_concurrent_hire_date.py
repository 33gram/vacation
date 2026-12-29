"""Новая дата приёма против подачи заявки и против другой новой даты приёма на двух НАСТОЯЩИХ
соединениях (T-M3-36, T-M3-46, `FR-EMP-001/9`, `FR-BAL-003/3`,
`plan.md` §4, «Смена даты приёма при списаниях и корректировках», (5)). Форма и оснастка -
`test_concurrent_overlap.py` (`World.race`): A действует и не коммитит, наблюдатель видит по
`pg_blocking_pids`, что B ждёт именно A, A коммитит.

ЧТО ДОКАЗЫВАЕТ КАЖДЫЙ СЛУЧАЙ:
- подача или перенос первыми: смена даты ждёт и видит заявку, закоммиченную за время ожидания;
- смена даты первой: подача и перенос ждут и отклоняются по новой дате приёма.
- два HR вводят начальный остаток: второй ждёт и отсчитывает от закоммиченного первым.
Записать заявку и более позднюю дату нельзя ни в одном порядке. Взаимная блокировка
была бы `DBAPIError`."""

from __future__ import annotations

from decimal import Decimal

import pytest
from sqlalchemy import delete, func, select, update

from app.models.account import Account
from app.models.department import Department
from app.models.employee import Employee
from app.models.leave_balance_entry import LeaveBalanceEntry
from app.modules.balances.service import (
    INITIAL_BALANCE_ENTRY_TYPES,
    get_main_balance,
    import_initial_balance,
)
from app.modules.employees.employee_service import update_employee
from app.modules.requests.before_hire import AbsencesBeforeHireError
from app.modules.requests.service import LeaveRequestError
from tests.business_day import seeded_business_today
from tests.modules.employees.helpers import employee_update
from tests.modules.requests.helpers import kind_by_code
from tests.test_concurrent_overlap import DAY, World, world_fixture

__all__ = ["world_fixture"]  # фикстура `world`


@pytest.fixture
async def move_to(world: World):
    """Правка карточки: `move_to(дата, начальный остаток, автор)` даёт действие для гонки."""
    async with world.factory() as session:
        department = Department(name=f"Смена даты {world.marker}")
        session.add(department)
        await session.commit()

    def action(hired, initial_balance=None, actor_id=None):
        async def move(session) -> None:
            employee = await session.get_one(Employee, world.employee_id)
            await update_employee(
                session,
                employee.id,
                employee_update(
                    employee,
                    department_id=department.id,
                    hire_date=hired,
                    initial_balance=initial_balance,
                ),
                actor=await session.get_one(Account, actor_id or world.hr_id),
            )

        return move

    yield action
    async with world.factory() as session:
        await session.execute(
            update(Employee)
            .where(Employee.department_id == department.id)
            .values(department_id=None)
        )
        await session.execute(delete(Department).where(Department.id == department.id))
        await session.commit()


@pytest.fixture
def later(world: World, move_to):
    """Действие «перенести дату приёма на 30 дней вперёд»: согласованный отпуск (через 60 дней)
    ей не мешает, а новая заявка (через 10 дней) и перенос (через 23) - раньше неё."""
    today = seeded_business_today()
    world.free, world.new_hire = today + 10 * DAY, today + 30 * DAY
    return move_to(world.new_hire)


async def _hire_date(world: World):
    async with world.factory() as session:
        return (await session.get_one(Employee, world.employee_id)).hire_date


@pytest.mark.parametrize("action", ["submit", "transfer"])
async def test_a_request_committed_during_the_wait_hinders_the_new_hire_date(
    world, later, action
) -> None:
    before = await _hire_date(world)

    with pytest.raises(AbsencesBeforeHireError, match="начинаются отсутствия"):
        await world.race(getattr(world, action), later)

    assert await _hire_date(world) == before
    assert len(await world.new_requests()) == 1


@pytest.mark.parametrize("action", ["submit", "transfer"])
async def test_a_new_hire_date_committed_during_the_wait_hinders_the_request(
    world, later, action
) -> None:
    with pytest.raises(LeaveRequestError, match="раньше даты приёма"):
        await world.race(later, getattr(world, action))

    assert await _hire_date(world) == world.new_hire
    assert await world.new_requests() == []


@pytest.fixture
async def two_hr(world: World):
    """Начальный остаток 5 на сегодня и второй HR; возвращает `id` учётной записи второго."""
    async with world.factory() as session:
        (await session.get_one(Account, world.manager_account_id)).role = "hr_admin"
        await import_initial_balance(
            session,
            employee_id=world.employee_id,
            leave_type_id=(await kind_by_code(session, "annual_paid")).id,
            quantity=Decimal(5),
            actor_account_id=world.hr_id,
            entry_date=seeded_business_today(),
        )
        await session.commit()
    return world.manager_account_id


async def _initial_by_year(world: World) -> dict:
    async with world.factory() as session:
        rows = await session.execute(
            select(LeaveBalanceEntry.working_year_start, func.sum(LeaveBalanceEntry.quantity))
            .where(
                LeaveBalanceEntry.employee_id == world.employee_id,
                LeaveBalanceEntry.entry_type.in_(INITIAL_BALANCE_ENTRY_TYPES),
            )
            .group_by(LeaveBalanceEntry.working_year_start)
        )
        return {start: days for start, days in rows.tuples() if days}


@pytest.mark.parametrize("order", [1, -1])
async def test_two_hr_admins_enter_the_initial_balance_and_the_last_one_stands(
    world, move_to, two_hr, order
) -> None:
    """`FR-BAL-003/3` (`PR #223 review`): второй снимает то, что занёс первый, а не прочитанное до
    ожидания. Начислений нет: все шаги не позже дня остатка."""
    today = seeded_business_today()
    edits = [(today - 100 * DAY, 4), (today - 200 * DAY, 9)][::order]
    (first_date, first), (last_date, last) = edits

    await world.race(move_to(first_date, first), move_to(last_date, last, two_hr))

    assert await _hire_date(world) == last_date
    assert await _initial_by_year(world) == {last_date: last}
    async with world.factory() as session:
        assert await get_main_balance(session, world.employee_id, as_of=today) == last


async def test_the_same_hire_date_entered_by_two_hr_admins_is_refused_to_the_second(
    world, move_to, two_hr
) -> None:
    """`FR-BAL-003/3`: для второго дата приёма уже не меняется, его число не записано."""
    hired = seeded_business_today() - 100 * DAY

    with pytest.raises(ValueError, match="только при смене даты приёма"):
        await world.race(move_to(hired, 4), move_to(hired, 9, two_hr))

    assert await _initial_by_year(world) == {hired: 4}
