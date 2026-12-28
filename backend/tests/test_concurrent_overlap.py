"""Пересечение дат на двух НАСТОЯЩИХ соединениях (T-M3-42, `plan.md` §4 v1.57, «Пересечение дат»,
(4) и (5)). Форма - та же, что в `test_concurrent_withdraw_cancel.py`, и оснастка взята оттуда: A
действует и не коммитит; наблюдатель видит по `pg_blocking_pids`, что B ждёт именно A; A коммитит.

Вид - `unpaid`: остаток не ведётся, проверка остатка замка не берёт, поэтому ожидание доказывает
замок самой подачи. Взаимная блокировка была бы ошибкой `DBAPIError` у одного из участников, а
отказ ждётся своим типом.

ЧТО ДОКАЗЫВАЕТ КАЖДЫЙ СЛУЧАЙ:
- две подачи, подача и перенос (в обоих порядках): без замка B не ждала бы и записала бы вторую
  заявку, не увидев незакоммиченную;
- увольнение и новая дата приёма: B прочитала сотрудника ДО замка, поэтому доказано ПЕРЕЧИТЫВАНИЕ:
  отказ идёт по значению, закоммиченному за время ожидания;
- перевод сотрудника: право подачи проверено ДО замка и ещё раз под ним, поэтому прежний
  руководитель получает отказ в праве, а не заявку в чужой команде;
- отзыв руководителем своей заявки замка сотрудника не берёт: незакоммиченного перевода он не ждёт
  и проходит (известная граница, `plan.md` §4 v1.58);
- подача руководителя и подача его подчинённого: вторая ждёт (шаг согласования ссылается на строку
  руководителя) и проходит, взаимной блокировки нет.
ГРАНИЦА: если первой прошла ПОДАЧА, увольнение проходит следом - заявок оно не проверяет;
согласовать такую заявку не даст п. 69 (`T-M3-22`, `test_concurrent_decision.py`)."""

from __future__ import annotations

import asyncio
import datetime
import uuid

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import get_settings
from app.models.account import Account
from app.models.employee import Employee
from app.models.leave_balance_entry import LeaveBalanceEntry
from app.models.leave_request import LeaveRequest
from app.models.leave_type import LeaveType
from app.modules.employees.employee_service import deactivate_employee
from app.modules.requests.service import (
    LeaveRequestError,
    LeaveRequestPermissionError,
    LeaveRequestStateError,
    create_leave_request,
)
from app.modules.requests.transfer import create_transfer_request
from app.modules.requests.withdrawal import withdraw_leave_request
from app.schemas.employee import EmployeeDeactivate
from app.schemas.leave_request import LeaveRequestCreate, LeaveTransferCreate
from tests.business_day import seeded_business_today
from tests.test_concurrent_withdraw_cancel import (
    PARTICIPANTS,
    _backend_pid,
    _cleanup,
    _finish,
    _seed,
    _wait_until_blocked_by,
)

DAY = datetime.timedelta(days=1)


class World:
    """Сотрудник с согласованным отпуском (через 60 дней) и действия над его датами `free`."""

    def __init__(self, factory, marker: str) -> None:
        self.factory, self.marker = factory, marker
        self.leave = seeded_business_today() + 60 * DAY
        self.free = self.leave + 60 * DAY

    async def seed(self) -> None:
        self.original_id, self.own_id, self.hr_id = await _seed(
            self.factory, self.marker, "approved", kind_code="unpaid", start=self.leave
        )
        async with self.factory() as session:
            original = await session.get_one(LeaveRequest, self.original_id)
            self.employee_id, self.kind_id = original.employee_id, original.leave_type_id
            self.manager_id = (await session.get_one(Employee, self.employee_id)).manager_id
            manager = Account(employee_id=self.manager_id, auth_type="ldap", role="employee")
            session.add(manager)
            await session.commit()
            self.manager_account_id = manager.id

    async def submit(
        self,
        session: AsyncSession,
        employee_id: int | None = None,
        *,
        actor_id: int | None = None,
    ) -> None:
        await create_leave_request(
            session,
            LeaveRequestCreate(
                employee_id=employee_id or self.employee_id,
                leave_type_id=self.kind_id,
                start_date=self.free,
                end_date=self.free + 13 * DAY,
            ),
            actor=await session.get_one(Account, actor_id or self.hr_id),
        )

    async def submit_by_the_manager(self, session: AsyncSession) -> None:
        await self.submit(session, actor_id=self.manager_account_id)

    async def move_to_another_team(self, session: AsyncSession) -> None:
        (await session.get_one(Employee, self.employee_id)).manager_id = None
        await session.flush()

    async def submit_for_the_manager(self, session: AsyncSession) -> None:
        await self.submit(session, self.manager_id)

    async def transfer(self, session: AsyncSession) -> None:
        await create_transfer_request(
            session,
            self.original_id,
            LeaveTransferCreate(start_date=self.free + 13 * DAY, quantity=14),
            actor=await session.get_one(Account, self.own_id),
        )

    async def deactivate(self, session: AsyncSession) -> None:
        await deactivate_employee(
            session,
            self.employee_id,
            EmployeeDeactivate(termination_date=seeded_business_today()),
            actor=await session.get_one(Account, self.hr_id),
        )

    async def move_the_hire_date(self, session: AsyncSession) -> None:
        (await session.get_one(Employee, self.employee_id)).hire_date = self.free + 30 * DAY
        await session.flush()

    async def race(self, first, second) -> None:
        """A делает `first` и держит транзакцию, B встаёт на её замок, A коммитит; отказ B
        выходит наружу."""
        b_pid: asyncio.Future = asyncio.get_running_loop().create_future()

        async def b() -> None:
            async with self.factory() as session:
                b_pid.set_result(await _backend_pid(session))
                await second(session)
                await session.commit()

        async def held() -> None:
            """Увольнение коммитит само: до ожидания B его `commit` придержан."""

        async with self.factory() as a:
            a_pid = await _backend_pid(a)
            commit, a.commit = a.commit, held
            await first(a)
            task = asyncio.create_task(b())
            try:
                await _wait_until_blocked_by(self.factory, task, b_pid, a_pid)
                await commit()
                await asyncio.wait_for(asyncio.shield(task), timeout=10)
            finally:
                await _finish(task)

    async def new_requests(self) -> list[str | None]:
        """Вид связи у заявок, появившихся сверх исходной, во всех карточках прогона."""
        async with self.factory() as session:
            return list(
                await session.scalars(
                    select(LeaveRequest.related_kind).where(
                        LeaveRequest.employee_id.in_([self.employee_id, self.manager_id]),
                        LeaveRequest.id != self.original_id,
                    )
                )
            )


@pytest.fixture(name="world")
async def world_fixture():
    engine = create_async_engine(
        get_settings().database_url, pool_size=PARTICIPANTS, max_overflow=0
    )
    factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    marker = uuid.uuid4().hex[:12]
    world = World(factory, marker)
    try:
        await world.seed()
        yield world
    finally:
        async with factory() as session:  # отметку о фиксации остатка пишет увольнение
            employees = select(Employee.id).where(
                Employee.personnel_number.like(f"WCR-%-{marker}")
            )
            await session.execute(
                delete(LeaveBalanceEntry).where(LeaveBalanceEntry.employee_id.in_(employees))
            )
            await session.commit()
        await _cleanup(factory, marker)
        await engine.dispose()


async def test_two_equal_submissions_of_a_kind_without_a_balance_yield_one(world) -> None:
    async with world.factory() as session:
        assert not (await session.get_one(LeaveType, world.kind_id)).balance_tracked

    with pytest.raises(LeaveRequestStateError, match="Даты заняты .* на согласовании"):
        await world.race(world.submit, world.submit)

    assert await world.new_requests() == [None]


@pytest.mark.parametrize("order", ["submission first", "transfer first"])
async def test_a_submission_and_a_transfer_to_the_same_dates_yield_one(world, order) -> None:
    actions = [world.submit, world.transfer]
    if order == "transfer first":
        actions.reverse()

    with pytest.raises(LeaveRequestStateError, match="Даты заняты"):
        await world.race(*actions)

    assert await world.new_requests() == [None if order == "submission first" else "transfer"]


@pytest.mark.parametrize("action", ["submit", "transfer"])
async def test_a_termination_committed_during_the_wait_is_a_refusal(world, action) -> None:
    with pytest.raises(LeaveRequestStateError, match="Сотрудник уволен"):
        await world.race(world.deactivate, getattr(world, action))

    assert await world.new_requests() == []


@pytest.mark.parametrize("action", ["submit", "transfer"])
async def test_a_hire_date_committed_during_the_wait_is_the_border(world, action) -> None:
    with pytest.raises(LeaveRequestError, match="раньше даты приёма"):
        await world.race(world.move_the_hire_date, getattr(world, action))

    assert await world.new_requests() == []


async def test_a_change_of_the_team_committed_during_the_wait_takes_the_right_away(world) -> None:
    with pytest.raises(LeaveRequestPermissionError, match="за свою команду"):
        await world.race(world.move_to_another_team, world.submit_by_the_manager)

    assert await world.new_requests() == []


async def test_known_boundary_a_withdrawal_does_not_wait_for_a_change_of_the_team(world) -> None:
    async with world.factory() as session:
        await world.submit_by_the_manager(session)
        await session.commit()
        request_id = await session.scalar(
            select(LeaveRequest.id).where(
                LeaveRequest.created_by_account_id == world.manager_account_id
            )
        )

    async with world.factory() as moving, world.factory() as session:
        await world.move_to_another_team(moving)
        manager = await session.get_one(Account, world.manager_account_id)
        withdrawn = await asyncio.wait_for(
            withdraw_leave_request(session, request_id, actor=manager), timeout=5
        )
        await moving.commit()
        await session.commit()

    assert (withdrawn.status, withdrawn.withdrawn_by_account_id) == ("cancelled", manager.id)


async def test_the_submission_of_the_manager_only_delays_that_of_the_employee(world) -> None:
    await world.race(world.submit_for_the_manager, world.submit)

    assert await world.new_requests() == [None, None]
