"""Право закрыть шаг (T-M3-22, `FR-APPR-001`, `FR-APPR-002`; `plan.md` §4 v1.59).

Здесь - случаи, где право зависит от состава цепочки и от того, кто действует. Таблица «кто x шаг»
проверена через HTTP (`tests/modules/requests/test_decide_leave_request.py`).

    top -> middle -> boss -> employee;   new_top -> new_boss
"""

from __future__ import annotations

import dataclasses
import datetime
from decimal import Decimal

import pytest
from sqlalchemy import select, text

from app.models.account import Account
from app.models.approval_step import STEP_PENDING, ApprovalStep
from app.models.employee import Employee
from app.models.leave_request import LeaveRequest
from app.models.leave_type import LeaveType
from app.modules.approvals.routing import create_approval_steps
from app.modules.approvals.step_right import (
    can_close_current_step,
    can_close_step,
    closable_by,
    current_step_id,
)
from tests.modules.auth.factories import make_account, make_employee

D = datetime.date
NOW = datetime.datetime(2026, 12, 25, 9, 0, tzinfo=datetime.UTC)
PEOPLE = {
    "top": None,
    "middle": "top",
    "boss": "middle",
    "employee": "boss",
    "new_top": None,
    "new_boss": "new_top",
}


@dataclasses.dataclass
class World:
    session: object
    cards: dict[str, Employee]
    accounts: dict[str, Account]
    steps: list[ApprovalStep]
    request: LeaveRequest

    async def who(self, order: int = 1) -> set[str]:
        """Кто вправе закрыть шаг с этим номером."""
        await self.session.flush()
        step = self.steps[order - 1]
        return {
            name
            for name, account in self.accounts.items()
            if await can_close_step(self.session, account, step.id)
        }

    def fire(self, name: str) -> None:
        self.cards[name].employment_status = "terminated"
        self.accounts[name].is_active = False

    async def limit_the_time(self) -> None:
        """Бесконечный обход цикла - ошибка теста через 3 секунды, а не зависший набор."""
        await self.session.flush()
        await self.session.execute(text("SET LOCAL statement_timeout = '3s'"))

    def switch(self, name: str, on: bool) -> None:
        self.accounts[name].is_active = on

    def move(self, name: str, manager: str | None) -> None:
        self.cards[name].manager_id = None if manager is None else self.cards[manager].id


@pytest.fixture
async def world(db_session) -> World:
    cards, accounts = {}, {}
    for name, manager in PEOPLE.items():
        cards[name] = await make_employee(
            db_session,
            email=f"right-{name}@company.local",
            manager_id=None if manager is None else cards[manager].id,
        )
        accounts[name] = await make_account(
            db_session, employee_id=cards[name].id, auth_type="ldap"
        )
    accounts["hr"] = await make_account(db_session, login="right-hr", role="hr_admin")
    accounts["admin"] = await make_account(db_session, login="right-admin", role="system_admin")
    kind_id = await db_session.scalar(select(LeaveType.id).where(LeaveType.code == "unpaid"))
    request = LeaveRequest(
        employee_id=cards["employee"].id,
        leave_type_id=kind_id,
        start_date=D(2027, 3, 1),
        end_date=D(2027, 3, 14),
        quantity=Decimal(14),
        status="pending",
        created_by_account_id=accounts["hr"].id,
    )
    db_session.add(request)
    await db_session.flush()
    steps = await create_approval_steps(db_session, request, now=NOW)
    return World(db_session, cards, accounts, steps, request)


async def test_the_addressee_and_everyone_above_close_the_step_of_the_manager(world) -> None:
    assert await world.who() == {"boss", "middle", "top"}
    assert await world.who(2) == {"hr"}


async def test_fr_appr_001_4_a_working_addressee_keeps_the_step_after_a_transfer(world) -> None:
    world.move("employee", "new_boss")

    assert await world.who() == {"boss", "middle", "top"}


async def test_the_chain_goes_through_a_dismissed_manager_in_the_middle(world) -> None:
    world.fire("middle")

    # сам уволенный в систему не войдёт (`enforce_access`); выше него право остаётся
    assert await world.who() - {"middle"} == {"boss", "top"}


async def test_fr_appr_001_4_the_step_of_a_dismissed_addressee_passes_to_the_new_chain(
    world,
) -> None:
    world.move("employee", "new_boss")
    world.fire("boss")

    assert await world.who() == {"new_boss", "new_top"}


@pytest.mark.parametrize("how", ["account is off", "card is dismissed", "no account"])
async def test_fr_appr_001_4_an_addressee_who_does_not_act_gives_the_step_away(world, how) -> None:
    """П. 71: отключённая запись или её отсутствие - то же, что увольнение; каждый признак сам."""
    world.move("employee", "new_boss")
    if how == "account is off":
        world.switch("boss", False)
    elif how == "card is dismissed":
        world.cards["boss"].employment_status = "terminated"
    else:
        await world.session.delete(world.accounts.pop("boss"))

    assert await world.who() == {"new_boss", "new_top"}


async def test_fr_appr_001_4_the_right_returns_when_the_account_is_on_again(world) -> None:
    world.move("employee", None)
    world.switch("boss", False)
    assert await world.who() == {"hr"}

    world.switch("boss", True)

    assert await world.who() == {"boss", "middle", "top"}


async def test_fr_appr_001_4_without_a_transfer_those_above_the_dismissed_close_it(world) -> None:
    world.fire("boss")

    assert await world.who() - {"boss"} == {"middle", "top"}


@pytest.mark.parametrize(
    "how", ["no manager", "all dismissed", "cards are dismissed", "accounts are off"]
)
async def test_fr_appr_001_4_hr_closes_it_when_nobody_above_is_active(world, how) -> None:
    world.fire("boss")
    if how == "no manager":
        world.move("employee", None)
    else:
        world.move("employee", "new_boss")
        for name in ("new_boss", "new_top"):
            if how == "all dismissed":
                world.fire(name)
            elif how == "cards are dismissed":  # а записи остались включёнными
                world.cards[name].employment_status = "terminated"
            else:
                world.accounts[name].is_active = False

    # тех, кто уволен или отключён, не пускает вход (`enforce_access`)
    assert await world.who() - {"boss", "new_boss", "new_top"} == {"hr"}


async def test_fr_appr_001_4_hr_waits_while_someone_far_above_is_active(world) -> None:
    world.move("employee", "new_boss")
    world.fire("boss")
    world.fire("new_boss")

    assert await world.who() - {"new_boss"} == {"new_top"}


async def test_fr_appr_002_2_the_employee_promoted_above_the_addressee_does_not_decide(
    world,
) -> None:
    world.move("employee", None)
    world.move("top", "employee")

    assert await world.who() == {"boss", "middle", "top"}


async def test_fr_appr_002_2_the_step_that_passed_to_hr_is_not_closed_by_the_hr_employee(
    world,
) -> None:
    world.accounts["employee"].role = "hr_admin"
    world.move("employee", None)
    world.fire("boss")
    assert await world.who() == {"hr"}

    world.accounts["hr"].is_active = False
    assert await world.who() - {"hr"} == {"admin"}


@pytest.mark.parametrize("other", ["none", "off", "dismissed", "active card", "active login"])
async def test_fr_appr_002_2_the_request_of_an_hr_admin_goes_to_another_or_to_the_system_admin(
    world, other
) -> None:
    world.accounts["employee"].role = "hr_admin"
    second = world.accounts.pop("hr")
    if other == "none":
        second.role = "accountant"
    elif other == "off":
        second.is_active = False
    elif other in ("dismissed", "active card"):
        second.is_active = False
        # карточка уволена, а запись осталась включённой: действующим он от этого не стал
        world.accounts["top"].role = "hr_admin"
        if other == "dismissed":
            world.cards["top"].employment_status = "terminated"
    expected = {"none": {"admin"}, "off": {"admin"}, "dismissed": {"admin"}}

    who = await world.who(2) - ({"top"} if other == "dismissed" else set())

    if other == "active login":
        assert who == set()  # другой есть (его здесь не спрашивают), и администратор не нужен
        assert await can_close_step(world.session, second, world.steps[1].id)
    else:
        assert who == expected.get(other, {"top"})


async def test_the_system_admin_does_not_replace_a_missing_hr_for_others(world) -> None:
    world.accounts["hr"].is_active = False

    assert await world.who(2) - {"hr"} == set()


async def test_the_hr_admin_with_a_card_is_not_an_approver_of_the_step_of_the_manager(
    world,
) -> None:
    world.accounts["new_boss"].role = "hr_admin"

    assert "new_boss" not in await world.who()
    assert "new_boss" in await world.who(2)


async def test_one_person_may_have_both_steps(world) -> None:
    world.accounts["boss"].role = "hr_admin"

    assert "boss" in await world.who() & await world.who(2)


async def test_the_current_step_is_the_first_pending_one_of_a_pending_request(world) -> None:
    session, (first, second) = world.session, world.steps
    query = (
        select(current_step_id()).select_from(LeaveRequest).where(
            LeaveRequest.id == world.request.id
        )
    )
    hr, boss = world.accounts["hr"], world.accounts["boss"]
    assert await session.scalar(query) == first.id
    assert not await can_close_current_step(session, hr, world.request.id)

    first.status, first.acted_at, first.acted_by_account_id = "approved", NOW, boss.id
    await session.flush()
    assert await session.scalar(query) == second.id
    assert await can_close_current_step(session, hr, world.request.id)
    assert not await can_close_current_step(session, boss, world.request.id)

    world.request.status = "rejected"
    await session.flush()
    assert await session.scalar(query) is None
    assert not await can_close_current_step(session, hr, world.request.id)


async def test_the_same_condition_selects_a_list(world) -> None:
    """Форма списка «На согласовании» (`T-M3-27`): текущие шаги, которые вправе закрыть человек."""
    for name, expected in (("top", 1), ("new_top", 0), ("hr", 0), ("employee", 0)):
        found = await world.session.scalars(
            select(ApprovalStep.id)
            .join(LeaveRequest, LeaveRequest.id == ApprovalStep.leave_request_id)
            .where(
                ApprovalStep.id == current_step_id(),
                # отбор по столбцам частичного индекса - ради скорости (`T-M3-27`)
                ApprovalStep.status == STEP_PENDING,
                ApprovalStep.assigned_at.is_not(None),
                LeaveRequest.id == world.request.id,
                await closable_by(world.session, world.accounts[name]),
            )
        )
        assert list(found) == [world.steps[0].id] * expected, name


@pytest.mark.parametrize("active", [True, False])
async def test_a_cycle_in_the_chain_does_not_hang(world, active) -> None:
    """`new_boss` и `new_top` подчинены друг другу. Обход начинается от действующих, поэтому цикл он
    проходит, только если в нём есть действующий."""
    world.move("employee", "new_boss")
    world.move("new_top", "new_boss")
    world.fire("boss")
    world.fire("new_boss")
    if not active:
        world.fire("new_top")
    await world.limit_the_time()

    who = await world.who()

    if active:
        assert who - {"new_boss"} == {"new_top"}
    else:  # уволенных не пускает вход (`enforce_access`)
        assert who - {"new_boss", "new_top"} == {"hr"}


async def test_known_boundary_in_a_cycle_the_employee_is_above_themselves(world) -> None:
    """Единственный действующий в цикле - сам сотрудник: решать ему нельзя, а к HR шаг не переходит.
    Сервис циклов не пропускает (`update_employee`, импорт), здесь он записан прямо."""
    world.move("boss", "employee")
    world.fire("boss")
    await world.limit_the_time()

    assert await world.who() - {"boss"} == set()
