"""Согласование и отклонение на двух НАСТОЯЩИХ соединениях (T-M3-22, `plan.md` §4 v1.59,
«Согласование и отклонение», (6)). Форма и оснастка - `test_concurrent_overlap.py` (`World.race`): A
действует и не коммитит; наблюдатель видит по `pg_blocking_pids`, что B ждёт именно A; A коммитит.
Взаимная блокировка была бы ошибкой `DBAPIError` у одного из участников, а отказ ждётся своим типом.

ЧТО ДОКАЗЫВАЕТ КАЖДЫЙ СЛУЧАЙ:
- согласование против отзыва, отклонения и второго согласования: решение принимается по
  состоянию, закоммиченному за время ожидания, поэтому проходит ровно одно действие;
- согласование переноса против подачи на освободившиеся даты: подача ждёт замок сотрудника и
  проходит, увидев замену; в обратном порядке ждёт согласование, взаимной блокировки нет;
- порядок «исходная -> сотрудник»: пока согласование ждёт исходную, сотрудник свободен;
- человек без права получает отказ, не дожидаясь занятого замка сотрудника;
- увольнение и перевод сотрудника: п. 69 и право (п. 68) проверяются по карточке ПОСЛЕ замка.
ГРАНИЦА: если первым прошло согласование, увольнение проходит следом - заявок оно не проверяет."""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import select

from app.models.account import Account
from app.models.approval_step import ApprovalStep
from app.models.employee import Employee
from app.models.leave_request import LeaveRequest
from app.modules.balances.service import lock_employee
from app.modules.requests.decision import approve_leave_request, reject_leave_request
from app.modules.requests.service import (
    LeaveRequestPermissionError,
    LeaveRequestStateError,
    create_leave_request,
)
from app.modules.requests.withdrawal import lock_request, withdraw_leave_request
from app.schemas.leave_request import LeaveRequestCreate
from tests.test_concurrent_overlap import DAY, World, world_fixture
from tests.test_concurrent_withdraw_cancel import _backend_pid, _finish, _wait_until_blocked_by

__all__ = ["world_fixture"]  # фикстура `world`


def _approve(request_id: int, account_id: int, step: int):
    async def act(session) -> None:
        actor = await session.get_one(Account, account_id)
        await approve_leave_request(session, request_id, actor=actor, step_order=step)

    return act


def _reject(request_id: int, account_id: int, step: int):
    async def act(session) -> None:
        actor = await session.get_one(Account, account_id)
        await reject_leave_request(
            session, request_id, actor=actor, step_order=step, comment="причина"
        )

    return act


def _withdraw(request_id: int, account_id: int):
    async def act(session) -> None:
        actor = await session.get_one(Account, account_id)
        await withdraw_leave_request(session, request_id, actor=actor)

    return act


async def _commit(world: World, action) -> None:
    async with world.factory() as session:
        await action(session)
        await session.commit()


async def _created(world: World, action) -> int:
    """`id` заявки, которую записало действие."""
    await _commit(world, action)
    async with world.factory() as session:
        return await session.scalar(
            select(LeaveRequest.id)
            .where(LeaveRequest.employee_id == world.employee_id)
            .order_by(LeaveRequest.id.desc())
            .limit(1)
        )


async def _state(world: World, request_id: int) -> tuple[str, list[str]]:
    async with world.factory() as session:
        status = (await session.get_one(LeaveRequest, request_id)).status
        steps = await session.scalars(
            select(ApprovalStep.status)
            .where(ApprovalStep.leave_request_id == request_id)
            .order_by(ApprovalStep.step_order)
        )
        return status, list(steps)


async def _on_the_last_step(world: World, action) -> int:
    request_id = await _created(world, action)
    await _commit(world, _approve(request_id, world.manager_account_id, 1))
    return request_id


@pytest.mark.parametrize("first", ["approval", "withdrawal"])
async def test_an_approval_and_a_withdrawal_yield_one(world, first) -> None:
    request_id = await _on_the_last_step(world, world.submit)
    actions = [_approve(request_id, world.hr_id, 2), _withdraw(request_id, world.own_id)]
    text = "Отозвать можно только"
    if first == "withdrawal":
        actions.reverse()
        text = "Заявка отозвана"

    with pytest.raises(LeaveRequestStateError, match=text):
        await world.race(*actions)

    expected = ("approved", "approved") if first == "approval" else ("cancelled", "pending")
    assert await _state(world, request_id) == (expected[0], ["approved", expected[1]])


async def test_two_approvals_of_one_step_close_one_step(world) -> None:
    """Действует руководитель с ролью HR: оба шага открыты ему, и второй не закрывается сам."""
    async with world.factory() as session:
        (await session.get_one(Account, world.manager_account_id)).role = "hr_admin"
        await session.commit()
    request_id = await _created(world, world.submit)
    approve = _approve(request_id, world.manager_account_id, 1)

    with pytest.raises(LeaveRequestStateError, match="Шаг 1 сейчас решения не ждёт"):
        await world.race(approve, approve)

    assert await _state(world, request_id) == ("pending", ["approved", "pending"])


@pytest.mark.parametrize("first", ["approved", "rejected"])
async def test_an_approval_and_a_rejection_yield_one(world, first) -> None:
    request_id = await _on_the_last_step(world, world.submit)
    actions = [_approve(request_id, world.hr_id, 2), _reject(request_id, world.hr_id, 2)]
    if first == "rejected":
        actions.reverse()

    with pytest.raises(LeaveRequestStateError, match="Заявка уже"):
        await world.race(*actions)

    assert await _state(world, request_id) == (first, ["approved", first])


def _submit(world: World, start):
    async def act(session) -> None:
        await create_leave_request(
            session,
            LeaveRequestCreate(
                employee_id=world.employee_id,
                leave_type_id=world.kind_id,
                start_date=start,
                end_date=start + 13 * DAY,
            ),
            actor=await session.get_one(Account, world.hr_id),
        )

    return act


async def test_a_submission_waits_for_the_approval_of_a_transfer_and_takes_the_freed_dates(
    world,
) -> None:
    transfer_id = await _on_the_last_step(world, world.transfer)
    freed = _submit(world, world.leave)
    with pytest.raises(LeaveRequestStateError, match="Даты заняты"):
        await _commit(world, freed)

    await world.race(_approve(transfer_id, world.hr_id, 2), freed)

    assert (await _state(world, world.original_id))[0] == "superseded"
    assert (await _state(world, transfer_id))[0] == "approved"
    assert sorted(await world.new_requests(), key=str) == [None, "transfer"]


async def test_the_approval_of_a_transfer_waits_for_a_submission_and_passes(world) -> None:
    transfer_id = await _on_the_last_step(world, world.transfer)

    await world.race(
        _submit(world, world.leave + 20 * DAY), _approve(transfer_id, world.hr_id, 2)
    )

    assert (await _state(world, transfer_id))[0] == "approved"
    assert (await _state(world, world.original_id))[0] == "superseded"


async def test_the_approval_waits_for_the_original_without_holding_the_employee(world) -> None:
    """Тот, кто держит исходную, берёт сотрудника вторым (`create_transfer_request`). Обратный
    порядок у согласования дал бы взаимную блокировку - ошибку у одного из двоих."""
    transfer_id = await _on_the_last_step(world, world.transfer)
    b_pid: asyncio.Future = asyncio.get_running_loop().create_future()

    async def approval() -> None:
        async with world.factory() as session:
            b_pid.set_result(await _backend_pid(session))
            await _approve(transfer_id, world.hr_id, 2)(session)
            await session.commit()

    async with world.factory() as holder:
        await lock_request(holder, world.original_id)
        task = asyncio.create_task(approval())
        try:
            await _wait_until_blocked_by(world.factory, task, b_pid, await _backend_pid(holder))
            await lock_employee(holder, world.employee_id)
            await holder.commit()
            await asyncio.wait_for(asyncio.shield(task), timeout=10)
        finally:
            await _finish(task)

    assert (await _state(world, world.original_id))[0] == "superseded"


async def test_a_person_without_the_right_does_not_wait_for_the_employee(world) -> None:
    request_id = await _created(world, world.submit)

    async with world.factory() as holder:
        await lock_employee(holder, world.employee_id)
        with pytest.raises(LeaveRequestPermissionError):
            await asyncio.wait_for(_commit(world, _approve(request_id, world.own_id, 1)), timeout=5)
        await holder.rollback()


@pytest.mark.parametrize("step", [1, 2])
async def test_a_termination_committed_during_the_wait_stops_the_approval(world, step) -> None:
    on_step = _created if step == 1 else _on_the_last_step
    request_id = await on_step(world, world.submit)
    before = await _state(world, request_id)
    actor = world.manager_account_id if step == 1 else world.hr_id

    with pytest.raises(LeaveRequestStateError, match="Сотрудник уволен"):
        await world.race(world.deactivate, _approve(request_id, actor, step))

    assert await _state(world, request_id) == before


async def test_known_boundary_a_termination_after_the_approval_passes(world) -> None:
    request_id = await _on_the_last_step(world, world.submit)

    await world.race(_approve(request_id, world.hr_id, 2), world.deactivate)

    assert (await _state(world, request_id))[0] == "approved"
    async with world.factory() as session:
        assert (
            await session.get_one(Employee, world.employee_id)
        ).employment_status == "terminated"


async def test_a_change_of_the_team_committed_during_the_wait_takes_the_right_away(world) -> None:
    """Адресат уволен, решает нынешний руководитель; пока он ждал, сотрудника у него забрали."""
    request_id = await _created(world, world.submit)
    async with world.factory() as session:
        addressee = await session.get_one(Employee, world.manager_id)
        addressee.employment_status = "terminated"
        successor = Employee(
            full_name="Новый Руководитель",
            personnel_number=f"WCR-N-{world.marker}",
            position="Руководитель",
            hire_date=addressee.hire_date,
            email=f"wcr-n-{world.marker}@company.local",
        )
        session.add(successor)
        await session.flush()
        account = Account(employee_id=successor.id, auth_type="ldap", role="employee")
        session.add(account)
        (await session.get_one(Employee, world.employee_id)).manager_id = successor.id
        await session.commit()

    with pytest.raises(LeaveRequestPermissionError, match="Недостаточно прав"):
        await world.race(world.move_to_another_team, _approve(request_id, account.id, 1))

    assert await _state(world, request_id) == ("pending", ["pending", "pending"])
