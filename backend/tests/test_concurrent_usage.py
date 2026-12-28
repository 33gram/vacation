"""Списание дней на двух НАСТОЯЩИХ соединениях (T-M3-34, `plan.md` §4, «Списание и возврат дней»).
Форма и оснастка - `test_concurrent_overlap.py` (`World.race`): A действует и не коммитит,
наблюдатель видит по `pg_blocking_pids`, что B ждёт именно A, A коммитит. Взаимная блокировка была
бы ошибкой `DBAPIError` у одного из участников.

ЧТО ДОКАЗЫВАЕТ КАЖДЫЙ СЛУЧАЙ:
- два согласования разных заявок одного сотрудника: второе распределяет дни по остатку, который
  оставило первое; по прочитанному до ожидания оба списали бы один и тот же год;
- согласование и корректировка, в обоих порядках: списание видит закоммиченную корректировку;
- согласование и чтение остатка: чтение (оно догоняет начисление под тем же замком) ждёт и отдаёт
  остаток после списания;
- согласование, прошедшее целиком МЕЖДУ чтениями ответа остатка (замка у них нет): дни видны хотя
  бы в одном из двух чисел, резерве или списании, поэтому свободными не показаны;
- согласование и увольнение, в обоих порядках: списание попадает в остаток на дату увольнения.

Вид - отгул в часах: остаток по нему ведётся, а календарь для подачи не нужен."""

from __future__ import annotations

from decimal import Decimal

import pytest
from sqlalchemy import select

from app.models.account import Account
from app.models.leave_balance_entry import USAGE, LeaveBalanceEntry
from app.models.leave_type import LeaveType
from app.modules.balances import router as balances_router
from app.modules.balances.accrual import add_years, working_year_containing
from app.modules.balances.service import accrue_before_read, adjust_balance, get_total_balance
from app.modules.requests.service import create_leave_request
from app.schemas.leave_request import LeaveRequestCreate
from tests.business_day import seeded_business_today
from tests.test_concurrent_decision import _approve, _commit, _on_the_last_step
from tests.test_concurrent_overlap import DAY, World, world_fixture

__all__ = ["world_fixture"]  # фикстура `world`


class Hours:
    """Отгулы сотрудника `world`: по 8 часов в день."""

    def __init__(self, world: World) -> None:
        self.world, self.today = world, seeded_business_today()
        # Рабочий год сотрудника - календарный (принят 1 января).
        self.this_year = working_year_containing(self.today.replace(month=1, day=1), self.today)[0]
        self.last_year = add_years(self.this_year, -1)

    async def seed(self) -> None:
        async with self.world.factory() as session:
            self.kind_id = await session.scalar(
                select(LeaveType.id).where(LeaveType.code == "time_off_hours")
            )

    def submit(self, day):
        async def act(session) -> None:
            await create_leave_request(
                session,
                LeaveRequestCreate(
                    employee_id=self.world.employee_id,
                    leave_type_id=self.kind_id,
                    start_date=day,
                    end_date=day,
                    quantity=Decimal(8),
                    basis="overtime_compensation",
                    confirm_balance_overrun=True,
                ),
                actor=await session.get_one(Account, self.world.hr_id),
            )

        return act

    async def on_the_last_step(self, day):
        """Действие «согласовать последний шаг» новой заявки на день `day`."""
        return _approve(
            await _on_the_last_step(self.world, self.submit(day)), self.world.hr_id, 2
        )

    def adjust(self, year_start, quantity=8):
        async def act(session) -> None:
            # Как эндпоинт корректировки: начисление под замком сотрудника, затем запись.
            await accrue_before_read(
                session, employee_id=self.world.employee_id, as_of=self.today
            )
            await adjust_balance(
                session,
                employee_id=self.world.employee_id,
                leave_type_id=self.kind_id,
                working_year_start=year_start,
                working_year_end=add_years(year_start, 1),
                quantity=Decimal(quantity),
                reason="переработка",
                actor_account_id=self.world.hr_id,
                entry_date=self.today,
            )

        return act

    async def read(self, session) -> None:
        await accrue_before_read(session, employee_id=self.world.employee_id, as_of=self.today)
        self.seen = await self.total(session)

    async def total(self, session) -> Decimal:
        return await get_total_balance(
            session, self.world.employee_id, self.kind_id, as_of=self.today
        )

    async def charged(self) -> list[tuple]:
        """(год, часы) всех списаний, по порядку записи."""
        async with self.world.factory() as session:
            rows = await session.execute(
                select(LeaveBalanceEntry.working_year_start, LeaveBalanceEntry.quantity)
                .where(
                    LeaveBalanceEntry.employee_id == self.world.employee_id,
                    LeaveBalanceEntry.entry_type == USAGE,
                )
                .order_by(LeaveBalanceEntry.id)
            )
            return [tuple(row) for row in rows]


@pytest.fixture
async def hours(world) -> Hours:
    hours = Hours(world)
    await hours.seed()
    return hours


async def test_two_approvals_share_the_years_and_do_not_take_one_twice(world, hours) -> None:
    await _commit(world, hours.adjust(hours.last_year))
    await _commit(world, hours.adjust(hours.this_year))
    first = await hours.on_the_last_step(world.free)
    second = await hours.on_the_last_step(world.free + DAY)

    await world.race(first, second)

    assert await hours.charged() == [(hours.last_year, -8), (hours.this_year, -8)]


@pytest.mark.parametrize("first", ["approval", "adjustment"])
async def test_an_approval_and_an_adjustment_wait_for_each_other(world, hours, first) -> None:
    actions = [await hours.on_the_last_step(world.free), hours.adjust(hours.last_year)]
    if first == "adjustment":
        actions.reverse()

    await world.race(*actions)

    # Списание после корректировки берёт её часы, до неё - уходит в минус текущего года.
    year = hours.this_year if first == "approval" else hours.last_year
    assert await hours.charged() == [(year, -8)]


async def test_a_reading_waits_for_the_approval_and_shows_the_charge(world, hours) -> None:
    await _commit(world, hours.adjust(hours.this_year, 10))

    await world.race(await hours.on_the_last_step(world.free), hours.read)

    assert hours.seen == 2


async def test_an_approval_waits_for_the_reading(world, hours) -> None:
    await _commit(world, hours.adjust(hours.this_year, 10))

    await world.race(hours.read, await hours.on_the_last_step(world.free))

    assert (hours.seen, await hours.charged()) == (10, [(hours.this_year, -8)])


async def test_an_approval_between_the_reads_never_shows_the_days_as_free(
    world, hours, monkeypatch
) -> None:
    """Ревью PR #221, находка 6. Согласование коммитится сразу после ПЕРВОГО из двух чтений, резерва
    или остатка, какое бы ни шло первым."""
    await _commit(world, hours.adjust(hours.this_year, 10))
    approve = await hours.on_the_last_step(world.free)
    approved = []

    def then_approve(name):
        read = getattr(balances_router, name)

        async def wrapped(session, employee_id, leave_type_id, **kwargs):
            result = await read(session, employee_id, leave_type_id, **kwargs)
            if leave_type_id == hours.kind_id and not approved:
                approved.append(name)
                await _commit(world, approve)
            return result

        monkeypatch.setattr(balances_router, name, wrapped)

    then_approve("reserved_quantity")
    then_approve("get_display_balances")
    async with world.factory() as session:
        answer = await balances_router.get_employee_balances(
            world.employee_id,
            as_of=None,
            session=session,
            account=await session.get_one(Account, world.hr_id),
        )

    [block] = [b for b in answer.balances if b.leave_type_id == hours.kind_id]
    assert len(approved) == 1
    assert block.total_balance - block.reserved_by_requests <= 2  # 10 часов, 8 из них заняты
    assert (block.total_balance, block.reserved_by_requests) == (2, 8)  # на мгновение - дважды


@pytest.mark.parametrize("first", ["approval", "termination"])
async def test_a_dismissal_and_an_approval_wait_for_each_other(world, hours, first) -> None:
    """Отгул в день увольнения: согласовать его можно и после (п. 69)."""
    await _commit(world, hours.adjust(hours.this_year, 10))
    actions = [await hours.on_the_last_step(hours.today), world.deactivate]
    if first == "termination":
        actions.reverse()

    await world.race(*actions)

    async with world.factory() as session:
        assert await hours.total(session) == 2
