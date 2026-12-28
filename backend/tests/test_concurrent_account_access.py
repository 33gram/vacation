"""Право на доступ и увольнение на двух НАСТОЯЩИХ соединениях (`T-M1-68`, `plan.md` §5.1, «Доступ
чужой учётной записи», (3) и (4)). Форма и оснастка - `test_concurrent_withdraw_cancel.py`: A
действует и не коммитит, B по `pg_blocking_pids` ждёт именно A, A коммитит.

- два администратора увольняют друг друга: второй видит, что стал последним, и получает отказ;
- два администратора с локальным входом переходят на LDAP, или один переходит, а другого увольняют:
  второй видит, что локальный вход остался только у него (`FR-AUTH-002/18`);
- HR отправил карточку с прежними значениями, а e-mail, способ входа или роль за это время сменили:
  сравнение и роль берутся под замком, поэтому старый e-mail не возвращается как «прежний»;
- правка без руководителя и увольнение: порядок замков, роль под замком, режим замка."""

from __future__ import annotations

import asyncio
import datetime
import uuid

import pytest
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import get_settings
from app.models.account import Account
from app.models.department import Department
from app.models.employee import Employee
from app.models.leave_balance_entry import LeaveBalanceEntry
from app.modules.balances.service import record_termination_closeout
from app.modules.employees import employee_service
from app.modules.employees.access_rights import (
    AccessChangeForbiddenError,
    DeactivationForbiddenError,
    LastSystemAdminError,
)
from app.modules.employees.employee_service import deactivate_employee, update_employee
from app.schemas.employee import EmployeeDeactivate, EmployeeUpdate
from tests.modules.employees.test_account_takeover import card
from tests.test_concurrent_withdraw_cancel import (
    PARTICIPANTS,
    _backend_pid,
    _finish,
    _wait_until_blocked_by,
)


class World:
    def __init__(self, factory, marker: str) -> None:
        self.factory, self.marker = factory, marker
        self.cards: dict[str, Employee] = {}
        self.accounts: dict[str, Account] = {}

    async def seed(self) -> None:
        async with self.factory() as session:
            department = Department(name=f"Access {self.marker}")
            session.add(department)
            await session.flush()
            for name, role in (
                ("admin", "system_admin"),
                ("admin2", "system_admin"),
                ("hr", "hr_admin"),
                ("target", "employee"),
            ):
                holder = Employee(
                    full_name=f"Access {name}",
                    personnel_number=f"ACC-{name}-{self.marker}",
                    department_id=department.id,
                    position="Инженер",
                    hire_date=datetime.date(2024, 1, 1),
                    email=f"access-{name}-{self.marker}@company.local",
                    work_schedule_type="standard",
                )
                session.add(holder)
                await session.flush()
                account = Account(employee_id=holder.id, auth_type="ldap", role=role)
                session.add(account)
                self.cards[name], self.accounts[name] = holder, account
            await session.commit()

    async def clean(self) -> None:
        async with self.factory() as session:
            ours = select(Employee.id).where(Employee.personnel_number.like(f"ACC-%-{self.marker}"))
            for table in (LeaveBalanceEntry, Account):
                await session.execute(delete(table).where(table.employee_id.in_(ours)))
            await session.execute(delete(Employee).where(Employee.id.in_(ours)))
            await session.execute(
                delete(Department).where(Department.name == f"Access {self.marker}")
            )
            await session.commit()

    async def race(self, first, second) -> None:
        """A делает `first` и держит транзакцию, B встаёт на её замок, A коммитит; отказ B
        выходит наружу."""
        b_pid: asyncio.Future = asyncio.get_running_loop().create_future()

        async def b() -> None:
            async with self.factory() as session:
                b_pid.set_result(await _backend_pid(session))
                await second(session)

        async def held() -> None:
            """Сервис коммитит сам: до ожидания B его `commit` придержан."""

        async with self.factory() as a:
            a_pid = await _backend_pid(a)
            commit, a.commit = a.commit, held
            await first(a)
            await a.flush()
            task = asyncio.create_task(b())
            try:
                await _wait_until_blocked_by(self.factory, task, b_pid, a_pid)
                await commit()
                await asyncio.wait_for(asyncio.shield(task), timeout=10)
            finally:
                await _finish(task)

    def dismiss(self, who: str, whose: str):
        async def act(session) -> None:
            await deactivate_employee(
                session,
                self.cards[whose].id,
                EmployeeDeactivate(termination_date=datetime.date(2026, 6, 1)),
                actor=await session.get_one(Account, self.accounts[who].id),
            )

        return act

    def to_ldap(self, whose: str):
        payload = EmployeeUpdate(
            **card(self.cards[whose], self.accounts[whose], auth_type="ldap")
        )

        async def act(session) -> None:
            actor = await session.get_one(Account, self.accounts[whose].id)
            await update_employee(session, self.cards[whose].id, payload, actor=actor)

        return act

    async def change(self, *names: str, **values: object) -> None:
        async with self.factory() as session:
            for name in names:
                account = await session.get_one(Account, self.accounts[name].id)
                for field, value in values.items():
                    setattr(account, field, value)
                    setattr(self.accounts[name], field, value)
            await session.commit()


@pytest.fixture(name="world")
async def world_fixture():
    engine = create_async_engine(
        get_settings().database_url, pool_size=PARTICIPANTS, max_overflow=0
    )
    world = World(async_sessionmaker(bind=engine, expire_on_commit=False), uuid.uuid4().hex[:12])
    try:
        await world.seed()
        yield world
    finally:
        await world.clean()
        await engine.dispose()


async def test_two_system_admins_do_not_dismiss_each_other(world) -> None:
    with pytest.raises(LastSystemAdminError):
        await world.race(world.dismiss("admin", "admin2"), world.dismiss("admin2", "admin"))

    async with world.factory() as session:
        assert (await session.get_one(Account, world.accounts["admin"].id)).is_active


@pytest.mark.parametrize("order", ["both to ldap", "ldap, dismissal", "dismissal, ldap"])
async def test_two_local_administrators_do_not_leave_together(world, order) -> None:
    """Третий администратор входит через каталог: без него сработало бы правило последнего."""
    await world.change("admin", "admin2", auth_type="local")
    await world.change("hr", role="system_admin")
    switch, dismiss = world.to_ldap("admin"), world.dismiss("hr", "admin2")
    first, second = {
        "both to ldap": (switch, world.to_ldap("admin2")),
        "ldap, dismissal": (switch, dismiss),
        "dismissal, ldap": (dismiss, switch),
    }[order]

    with pytest.raises(LastSystemAdminError, match="с локальным входом"):
        await world.race(first, second)


@pytest.mark.parametrize("changed", ["email", "auth_type", "role"])
async def test_the_values_are_compared_under_the_lock(world, changed) -> None:
    """HR прислал e-mail или способ входа, которые были прежними, когда он открыл карточку; либо
    меняет e-mail сотрудника, которого тем временем сделали бухгалтером."""
    holder, account = world.cards["target"], world.accounts["target"]
    new_email = f"access-new-{world.marker}@company.local"
    stale = EmployeeUpdate(**card(holder, account))
    field = "auth_type" if changed == "auth_type" else "email"
    if changed == "role":
        stale = stale.model_copy(update={"email": new_email})

    async def by_admin(session) -> None:
        if changed == "email":
            (await session.get_one(Employee, holder.id)).email = new_email
        stored_account = await session.get_one(Account, account.id)
        stored_account.role = "accountant"
        if changed == "auth_type":
            stored_account.auth_type = "local"

    async def by_hr(session) -> None:
        # обе строки уже прочитаны до замка, как у запроса, начатого раньше
        await session.get_one(Employee, holder.id)
        actor = await session.get_one(Account, world.accounts["hr"].id)
        await update_employee(session, holder.id, stale, actor=actor)

    with pytest.raises(AccessChangeForbiddenError, match=f"^{field}: "):
        await world.race(by_admin, by_hr)

    async with world.factory() as session:
        stored = (await session.get_one(Employee, holder.id)).email
        way_in = (await session.get_one(Account, account.id)).auth_type
    assert stored == (new_email if changed == "email" else holder.email)
    assert way_in == ("local" if changed == "auth_type" else "ldap")


async def test_an_edit_without_a_manager_and_a_dismissal_do_not_deadlock(
    world, monkeypatch
) -> None:
    """Локальная карточка без руководителя: правка цепочку не берёт, и порядок «запись ->
    сотрудник» - единственное, что разводит её с увольнением. Увольнение останавливается, взяв
    запись; правка встаёт на НЕЁ, не держа строки сотрудника, и увольнение дописывает своё. При
    обратном порядке в правке база ответила бы взаимной блокировкой; без замка записи в увольнении
    правка никого бы не ждала."""
    await world.change("target", auth_type="local")
    holder, account = world.cards["target"], world.accounts["target"]
    edit = EmployeeUpdate(**card(holder, account, position="Старший инженер"))
    b_pid: asyncio.Future = asyncio.get_running_loop().create_future()
    tasks: list[asyncio.Task] = []

    async def by_hr() -> None:
        async with world.factory() as session:
            b_pid.set_result(await _backend_pid(session))
            actor = await session.get_one(Account, world.accounts["hr"].id)
            await update_employee(session, holder.id, edit, actor=actor)

    original = employee_service.require_deactivation

    async def paused(session, actor, target) -> None:
        await original(session, actor, target)
        tasks.append(asyncio.create_task(by_hr()))
        a_pid = await _backend_pid(session)
        await _wait_until_blocked_by(world.factory, tasks[0], b_pid, a_pid)

    monkeypatch.setattr(employee_service, "require_deactivation", paused)
    try:
        async with world.factory() as session:
            await world.dismiss("admin", "target")(session)
        await asyncio.wait_for(asyncio.shield(tasks[0]), timeout=10)
    finally:
        for task in tasks:
            await _finish(task)

    async with world.factory() as session:
        stored = await session.get_one(Employee, holder.id)
    assert (stored.employment_status, stored.position) == ("terminated", "Старший инженер")


async def test_a_dismissal_reads_the_role_under_the_lock(world) -> None:
    """Сотрудника сделали администратором, пока запрос HR на увольнение ждал его запись."""

    async def promote(session) -> None:
        (await session.get_one(Account, world.accounts["target"].id)).role = "system_admin"

    with pytest.raises(DeactivationForbiddenError):
        await world.race(promote, world.dismiss("hr", "target"))


async def test_the_lock_of_the_account_does_not_hold_what_refers_to_it(world) -> None:
    """`FOR NO KEY UPDATE`: пока карточку HR правят, событие остатка, где он автор, пишется."""
    holder, account = world.cards["hr"], world.accounts["hr"]
    edit = EmployeeUpdate(**card(holder, account, position="Старший HR"))

    async with world.factory() as a, world.factory() as b:
        commit, a.commit = a.commit, a.flush  # держим замок
        await update_employee(
            a, holder.id, edit, actor=await a.get_one(Account, world.accounts["admin"].id)
        )
        await b.execute(text("SET LOCAL lock_timeout = '2s'"))
        await record_termination_closeout(
            b,
            employee_id=world.cards["target"].id,
            termination_date=datetime.date(2026, 6, 1),
            actor_account_id=account.id,
        )
        await b.flush()
        await b.rollback()
        await commit()
