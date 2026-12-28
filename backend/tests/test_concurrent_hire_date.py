"""Новая дата приёма и подача заявки на двух НАСТОЯЩИХ соединениях (T-M3-36, `FR-EMP-001/9`,
`plan.md` §4, «Смена даты приёма при списаниях и корректировках», (5)). Форма и оснастка -
`test_concurrent_overlap.py` (`World.race`): A действует и не коммитит, наблюдатель видит по
`pg_blocking_pids`, что B ждёт именно A, A коммитит.

ЧТО ДОКАЗЫВАЕТ КАЖДЫЙ СЛУЧАЙ:
- подача или перенос первыми: смена даты ждёт и видит заявку, закоммиченную за время ожидания;
- смена даты первой: подача и перенос ждут и отклоняются по новой дате приёма.
Записать и то и другое нельзя ни в одном порядке. Взаимная блокировка была бы `DBAPIError`."""

from __future__ import annotations

import pytest
from sqlalchemy import delete, update

from app.models.account import Account
from app.models.department import Department
from app.models.employee import Employee
from app.modules.employees.employee_service import update_employee
from app.modules.requests.before_hire import AbsencesBeforeHireError
from app.modules.requests.service import LeaveRequestError
from app.schemas.employee import EmployeeUpdate
from tests.business_day import seeded_business_today
from tests.test_concurrent_overlap import DAY, World, world_fixture

__all__ = ["world_fixture"]  # фикстура `world`


@pytest.fixture
async def later(world: World):
    """Действие «перенести дату приёма на 30 дней вперёд»: согласованный отпуск (через 60 дней)
    ей не мешает, а новая заявка (через 10 дней) и перенос (через 23) - раньше неё."""
    today = seeded_business_today()
    world.free, world.new_hire = today + 10 * DAY, today + 30 * DAY
    async with world.factory() as session:
        department = Department(name=f"Смена даты {world.marker}")
        session.add(department)
        await session.commit()

    async def move(session) -> None:
        employee = await session.get_one(Employee, world.employee_id)
        await update_employee(
            session,
            employee.id,
            EmployeeUpdate(
                full_name=employee.full_name,
                personnel_number=employee.personnel_number,
                department_id=department.id,
                position=employee.position,
                hire_date=world.new_hire,
                manager_id=employee.manager_id,
                email=employee.email,
                work_schedule_type=employee.work_schedule_type,
                auth_type="ldap",
            ),
            actor=await session.get_one(Account, world.hr_id),
        )

    yield move
    async with world.factory() as session:
        await session.execute(
            update(Employee)
            .where(Employee.department_id == department.id)
            .values(department_id=None)
        )
        await session.execute(delete(Department).where(Department.id == department.id))
        await session.commit()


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
