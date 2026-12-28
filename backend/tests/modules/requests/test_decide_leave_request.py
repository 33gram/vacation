"""Согласование и отклонение заявок через HTTP (T-M3-22, `FR-APPR-001`, `FR-APPR-002`,
`FR-APPR-005`; `plan.md` §4 v1.60, `requirements.md` §13 п. 67-72).

    top -> boss -> employee, colleague;   new_top -> new_boss

Заявку подаёт HR через `POST /api/leave-requests`, поэтому шаги пишет рабочий маршрут. Вид -
`unpaid`: остаток не ведётся, календарь не нужен. «Сегодня» задаёт подмена `utcnow` у бизнес-дня.
Случаи права, зависящие от состава цепочки, - `tests/modules/approvals/test_step_right.py`;
одновременные действия - `tests/test_concurrent_decision.py`.
"""

from __future__ import annotations

import dataclasses
import datetime

import pytest
from sqlalchemy import select

from app.models.account import Account
from app.models.approval_step import ApprovalStep
from app.models.employee import Employee
from app.models.leave_balance_entry import LeaveBalanceEntry
from app.models.leave_request import LeaveRequest
from app.modules.business_rules import business_day
from app.modules.requests import decision
from app.modules.requests.decision import CurrentStepMissingError, approve_leave_request
from app.modules.requests.withdrawal import SupersedeError
from tests.modules.auth.factories import (
    bearer_header,
    make_account,
    make_department,
    make_employee,
)
from tests.modules.requests.helpers import give_balance, kind_by_code, make_ctx, make_kind

URL = "/api/leave-requests"
D = datetime.date
DAY = datetime.timedelta(days=1)
START = D(2027, 3, 1)
END = START + 13 * DAY
NEW_START = D(2027, 5, 3)
REASON = "Отпуск совпал с отчётностью"
PEOPLE = {
    "top": (None, "employee"),
    "boss": ("top", "employee"),
    "employee": ("boss", "employee"),
    "colleague": ("boss", "employee"),
    "new_top": (None, "employee"),
    "new_boss": ("new_top", "employee"),
    "hr2": (None, "hr_admin"),
    "accountant": (None, "accountant"),
    "sysadmin": (None, "system_admin"),
}


@dataclasses.dataclass
class World:
    session: object
    client: object
    cards: dict[str, int]
    accounts: dict[str, int]
    headers: dict[str, dict[str, str]]

    async def submit(self, who="hr", target="employee", start=START, days=14, code="unpaid", **x):
        kind = await kind_by_code(self.session, code)
        body = {
            "employee_id": self.cards[target],
            "leave_type_id": kind.id,
            "start_date": start.isoformat(),
            "end_date": (start + (days - 1) * DAY).isoformat(),
            **x,
        }
        return await self.client.post(URL, json=body, headers=self.headers[who])

    async def new(self, *args, **kwargs) -> int:
        response = await self.submit(*args, **kwargs)
        assert response.status_code == 201, response.text
        return response.json()["id"]

    async def act(self, action: str, request_id: int, who: str, step=1, **body):
        if action == "reject":
            body = {"comment": REASON, **body}
        return await self.client.post(
            f"{URL}/{request_id}/{action}",
            json={"step_order": step, **body},
            headers=self.headers[who],
        )

    async def approve(self, request_id: int, *who: str, first=1) -> dict:
        """Согласование шагов по очереди, начиная с `first`; ответ на последнее."""
        for step, name in enumerate(who, start=first):
            response = await self.act("approve", request_id, name, step)
            assert response.status_code == 200, response.text
        await self.session.rollback()  # остаётся то, что записал `commit`
        return response.json()

    async def linked(self, kind: str, who="employee", start=NEW_START) -> tuple[int, int]:
        """Согласованная заявка и открытая связанная с ней: отмена или перенос."""
        original = await self.new()
        await self.approve(original, "boss", "hr")
        return original, await self.link(kind, original, who, start)

    async def link(self, kind: str, original: int, who="employee", start=NEW_START) -> int:
        url, body = f"{URL}/{original}/cancel", None
        if kind == "transfer":
            url = f"{URL}/{original}/transfer"
            body = {"start_date": start.isoformat(), "quantity": 14}
        response = await self.client.post(url, json=body, headers=self.headers[who])
        assert response.status_code in (200, 201), response.text
        return response.json()["id"]

    async def view(self, request_id: int, who: str):
        return await self.client.get(f"{URL}/{request_id}", headers=self.headers[who])

    async def status(self, request_id: int) -> str:
        return await self.session.scalar(
            select(LeaveRequest.status).where(LeaveRequest.id == request_id)
        )

    async def steps(self, request_id: int) -> list[ApprovalStep]:
        return list(
            await self.session.scalars(
                select(ApprovalStep)
                .where(ApprovalStep.leave_request_id == request_id)
                .order_by(ApprovalStep.step_order)
                .execution_options(populate_existing=True)
            )
        )

    async def everything(self) -> list[tuple]:
        """Все строки заявок, шагов и журнала - по столбцам."""
        return [
            tuple(row)
            for model in (LeaveRequest, ApprovalStep, LeaveBalanceEntry)
            for row in await self.session.execute(
                select(*model.__table__.columns).order_by(model.id)
            )
        ]

    async def refused(self, code: int, action: str, request_id: int, who: str, step=1, **body):
        """Отказ с кодом `code`; в базе после него то же, что было."""
        await self.session.commit()
        before = await self.everything()
        response = await self.act(action, request_id, who, step, **body)
        assert response.status_code == code, response.text
        await self.session.rollback()
        assert await self.everything() == before
        return response.json()["detail"]

    async def card(self, name: str, **values) -> None:
        card = await self.session.get_one(Employee, self.cards[name])
        for field, value in values.items():
            setattr(card, field, value)
        await self.session.commit()

    async def account(self, name: str, **values) -> None:
        account = await self.session.get_one(Account, self.accounts[name])
        for field, value in values.items():
            setattr(account, field, value)
        await self.session.commit()

    async def move(self, manager: str | None) -> None:
        await self.card("employee", manager_id=None if manager is None else self.cards[manager])

    async def fire(self, name: str, last_day: datetime.date | None = D(2026, 12, 24)) -> None:
        await self.card(name, employment_status="terminated", termination_date=last_day)
        await self.account(name, is_active=False)


def _clock(monkeypatch, *moment: int) -> None:
    now = datetime.datetime(*moment, tzinfo=datetime.UTC)
    monkeypatch.setattr(business_day, "utcnow", lambda: now)


@pytest.fixture(autouse=True)
def _today(monkeypatch) -> None:
    _clock(monkeypatch, 2026, 12, 25, 9)


@pytest.fixture
async def world(db_session, api_client) -> World:
    cards, accounts = {}, {}
    for name, (manager, role) in PEOPLE.items():
        holder = await make_employee(
            db_session,
            email=f"decide-{name}@company.local",
            full_name=f"Тест {name}",
            manager_id=None if manager is None else cards[manager],
        )
        cards[name] = holder.id
        accounts[name] = await make_account(
            db_session, employee_id=holder.id, role=role, auth_type="ldap"
        )
    accounts["hr"] = await make_account(db_session, login="decide-hr", role="hr_admin")
    accounts["cardless"] = await make_account(
        db_session, login="decide-cardless", role="system_admin"
    )
    await db_session.commit()
    return World(
        db_session,
        api_client,
        cards,
        {name: account.id for name, account in accounts.items()},
        {name: bearer_header(account) for name, account in accounts.items()},
    )


# --- кто вправе -----------------------------------------------------------------------------------

EVERYONE = (*PEOPLE, "hr", "cardless")
# 403 - заявку видит, но шаг не его; 404 - не видит; не названные - 403.
STRANGERS = {"colleague": 404, "new_boss": 404, "new_top": 404}
MOVED = {"colleague": 404, "boss": 404, "top": 404}
TABLE = {
    "manager": {**STRANGERS, "boss": 200, "top": 200},
    # сотрудника перевели, адресат работает: решает он и его вышестоящие
    "manager, moved": {"colleague": 404, "boss": 200, "top": 200},
    "hr": {**STRANGERS, "hr": 200, "hr2": 200},
    "hr, moved": {**MOVED, "hr": 200, "hr2": 200},
    "own request of hr": {**STRANGERS, "hr": 200, "hr2": 200},
    # других HR-администраторов нет: `hr` и `hr2` стали бухгалтерами
    "own request of the only hr": {**STRANGERS, "sysadmin": 200, "cardless": 200},
    # адресата уволили: 403 ему отвечает вход, а не право
    "addressee dismissed": {"colleague": 404, "top": 404, "new_boss": 200, "new_top": 200},
    "addressee dismissed, nobody above": {
        **STRANGERS, "top": 404, "hr": 200, "hr2": 200,
    },
    # п. 71: запись адресата отключена или её нет - то же, что увольнение
    "addressee off": {**STRANGERS, "top": 200},
    "addressee off, moved": {"colleague": 404, "top": 404, "new_boss": 200, "new_top": 200},
    "addressee off, nobody above": {**STRANGERS, "top": 404, "hr": 200, "hr2": 200},
    "addressee without an account, nobody above": {
        **STRANGERS, "top": 404, "hr": 200, "hr2": 200,
    },
}


async def _prepare(world: World, case: str) -> tuple[int, int]:
    """Заявка в положении `case` и номер её текущего шага."""
    if case.startswith("own"):
        await world.account("employee", role="hr_admin")
    request_id, step = await world.new(), 1
    if case.startswith(("hr", "own")):
        await world.approve(request_id, "boss")
        step = 2
    if case == "own request of the only hr":
        await world.account("hr", role="accountant")
        await world.account("hr2", role="accountant")
    if case.endswith("moved") or case == "addressee dismissed":
        await world.move("new_boss")
    if case.startswith("addressee dismissed"):
        await world.fire("boss")
    elif case.startswith("addressee off"):
        await world.account("boss", is_active=False)
    elif case.startswith("addressee without"):
        await world.session.delete(await world.session.get_one(Account, world.accounts["boss"]))
        await world.session.commit()
    if case.endswith("nobody above"):
        await world.move(None)
    return request_id, step


@pytest.mark.parametrize("case", TABLE)
@pytest.mark.parametrize("who", EVERYONE)
async def test_fr_appr_001_4_and_002_2_the_table_of_rights(world, case, who) -> None:
    """`FR-APPR-001/4` (п. 68) и `FR-APPR-002/2` (п. 67). Кто вправе закрыть шаг, тот и видит
    заявку: `GET` отвечает 404 тогда и только тогда, когда действие отвечает 404."""
    request_id, step = await _prepare(world, case)
    expected = TABLE[case].get(who, 403)
    # адресату, который не действует, отвечает вход: запись есть - 403, записи нет - 401
    outside = case.startswith("addressee") and who == "boss"
    if outside and "without" in case:
        expected = 401

    seen = await world.view(request_id, who)
    assert seen.status_code == (expected if outside or expected == 404 else 200)

    if expected == 200:
        assert (await world.act("approve", request_id, who, step)).status_code == 200
        return
    for action in ("approve", "reject"):
        detail = await world.refused(expected, action, request_id, who, step)
        if expected == 404:
            assert detail == "Заявка не найдена"
        elif who == "employee":
            assert detail == "Решение по заявке на своё отсутствие принимает другой"
        elif not outside:
            assert detail.startswith("Недостаточно прав, чтобы закрыть текущий шаг («")


async def test_fr_appr_001_4_the_right_returns_to_the_addressee_with_the_account(world) -> None:
    request_id = await world.new()
    await world.move("new_boss")
    await world.account("boss", is_active=False)
    assert (await world.view(request_id, "new_boss")).status_code == 200

    await world.account("boss", is_active=True)

    await world.refused(403, "approve", request_id, "new_boss")
    assert (await world.act("approve", request_id, "boss")).status_code == 200


async def test_a_missing_request_is_the_same_404(world) -> None:
    for action in ("approve", "reject"):
        response = await world.act(action, 987654321, "hr")
        assert (response.status_code, response.json()) == (404, {"detail": "Заявка не найдена"})


async def test_fr_appr_002_the_request_of_a_manager_goes_to_the_one_above(world) -> None:
    request_id = await world.new("boss", "boss")

    first, second = await world.steps(request_id)
    assert (first.approver_role, first.approver_employee_id) == ("manager", world.cards["top"])
    assert second.approver_role == "hr_admin"
    await world.refused(403, "approve", request_id, "boss")
    assert (await world.approve(request_id, "top", "hr"))["status"] == "approved"


async def test_fr_appr_002_the_request_from_the_top_goes_straight_to_hr(world) -> None:
    request_id = await world.new("top", "top")

    assert [step.approver_role for step in await world.steps(request_id)] == ["hr_admin"]
    seen = (await world.view(request_id, "top")).json()
    assert seen["current_step"] == {"step_order": 1, "approver_role": "hr_admin"}
    assert (await world.approve(request_id, "hr"))["status"] == "approved"


async def test_the_former_manager_sees_only_the_request_that_waits_for_them(world) -> None:
    request_id = await world.new(code="sick", document_number="ЭЛН-900777")
    await world.move("new_boss")

    seen = (await world.view(request_id, "boss")).json()
    assert (seen["has_document"], seen["document_number"]) == (True, None)
    listed = await world.client.get(
        URL, params={"employee_id": world.cards["employee"]}, headers=world.headers["boss"]
    )
    assert listed.status_code == 403

    decided = await world.approve(request_id, "boss")
    assert (decided["document_number"], decided["current_step"]["step_order"]) == (None, 2)
    # ГРАНИЦА (`plan.md` §4 v1.59, (7)): шаг закрыт, и заявка ему больше не видна
    assert (await world.view(request_id, "boss")).status_code == 404
    assert await world.refused(404, "approve", request_id, "boss") == "Заявка не найдена"


# --- шаги -----------------------------------------------------------------------------------------


async def test_two_approvals_make_the_request_approved(world) -> None:
    request_id = await world.new()
    seen = (await world.view(request_id, "employee")).json()
    assert seen["current_step"] == {"step_order": 1, "approver_role": "manager"}
    assert (await world.steps(request_id))[1].assigned_at is None

    # действует вышестоящий, а не адресат
    after_first = await world.approve(request_id, "top")

    first, second = await world.steps(request_id)
    assert (after_first["status"], await world.status(request_id)) == ("pending", "pending")
    assert after_first["current_step"] == {"step_order": 2, "approver_role": "hr_admin"}
    assert (first.status, first.comment) == ("approved", None)
    assert first.acted_by_account_id == world.accounts["top"]
    assert first.approver_employee_id == world.cards["boss"]
    assert (second.status, second.acted_at) == ("pending", None)
    assert second.assigned_at == first.acted_at is not None

    after_second = await world.approve(request_id, "hr", first=2)

    first, second = await world.steps(request_id)
    assert (after_second["status"], await world.status(request_id)) == ("approved", "approved")
    assert after_second["current_step"] is None
    assert (second.status, second.acted_by_account_id) == ("approved", world.accounts["hr"])
    assert (await world.view(request_id, "employee")).json() == after_second


@pytest.mark.parametrize(("step", "who"), [(1, "boss"), (2, "hr")])
async def test_a_rejection_closes_the_request_and_leaves_the_other_steps(world, step, who) -> None:
    request_id = await world.new()
    if step == 2:
        await world.approve(request_id, "boss")
    before = await world.steps(request_id)
    untouched = [(s.status, s.assigned_at, s.acted_at) for s in before if s.step_order != step]

    response = await world.act("reject", request_id, who, step)
    await world.session.rollback()

    assert (response.status_code, response.json()["status"]) == (200, "rejected")
    assert response.json()["current_step"] is None
    assert await world.status(request_id) == "rejected"
    steps = await world.steps(request_id)
    closed = steps[step - 1]
    assert (closed.status, closed.comment) == ("rejected", REASON)
    assert closed.acted_by_account_id == world.accounts[who]
    assert closed.acted_at is not None
    assert [
        (s.status, s.assigned_at, s.acted_at) for s in steps if s.step_order != step
    ] == untouched


@pytest.mark.parametrize("action", ["approve", "reject"])
async def test_the_clock_that_stepped_back_does_not_stop_the_decision(
    world, monkeypatch, action
) -> None:
    request_id = await world.new()
    first, _ = await world.steps(request_id)
    earlier = first.assigned_at - datetime.timedelta(minutes=5)
    monkeypatch.setattr(decision, "utcnow", lambda: earlier)

    assert (await world.act(action, request_id, "boss")).status_code == 200
    await world.session.rollback()

    first, second = await world.steps(request_id)
    assert first.acted_at == first.assigned_at == earlier + datetime.timedelta(minutes=5)
    assert second.assigned_at == (first.acted_at if action == "approve" else None)


async def test_a_double_click_does_not_close_the_next_step(world) -> None:
    """Руководитель с ролью HR вправе закрыть оба шага - но двумя действиями."""
    await world.account("boss", role="hr_admin")
    request_id = await world.new()
    await world.approve(request_id, "boss")

    for action in ("approve", "reject"):
        detail = await world.refused(409, action, request_id, "boss", 1)
        assert detail.startswith("Шаг 1 сейчас решения не ждёт: текущий шаг - 2 («HR-администратор")
    assert (await world.approve(request_id, "boss", first=2))["status"] == "approved"


async def test_a_step_ahead_of_the_current_one_is_409(world) -> None:
    request_id = await world.new()

    detail = await world.refused(409, "approve", request_id, "hr", 2)

    assert "текущий шаг - 1 («руководитель»)" in detail


@pytest.mark.parametrize(
    ("how", "text"),
    [
        ("approved", "Заявка уже согласована"),
        ("rejected", "Заявка уже отклонена"),
        ("cancelled", "Заявка отозвана"),
        ("superseded", "Заявка заменена переносом или отменой"),
    ],
)
async def test_a_decided_request_is_409(world, how, text) -> None:
    request_id = await world.new()
    if how == "rejected":
        await world.act("reject", request_id, "boss")
    elif how == "cancelled":
        await world.link("cancellation", request_id)
    else:
        await world.approve(request_id, "boss", "hr")
    if how == "superseded":
        await world.approve(await world.link("cancellation", request_id), "boss", "hr")
    assert await world.status(request_id) == how

    for action, step in (("approve", 1), ("reject", 2)):
        assert (await world.refused(409, action, request_id, "hr", step)).startswith(text)


# --- комментарий ----------------------------------------------------------------------------------


@pytest.mark.parametrize("comment", ["", "  \n\t", "\u200b\u00a0"])
async def test_fr_appr_001_an_empty_reason_is_refused(world, comment) -> None:
    request_id = await world.new()

    detail = await world.refused(400, "reject", request_id, "boss", comment=comment)
    assert detail == "comment: Укажите причину отклонения"

    await world.act("approve", request_id, "boss", comment=comment)
    assert (await world.steps(request_id))[0].comment is None


@pytest.mark.parametrize("action", ["approve", "reject"])
async def test_the_comment_is_cleaned_and_limited(world, action) -> None:
    request_id = await world.new()

    detail = await world.refused(400, action, request_id, "boss", comment="я" * 1001)
    assert detail == "comment: Комментарий слишком длинный (1001 знаков): предел - 1000"
    detail = await world.refused(400, action, request_id, "boss", comment="до\x00после")
    assert detail.startswith("comment: ")

    response = await world.act(action, request_id, "boss", comment=" " + "я" * 1000 + "\n")
    assert response.status_code == 200
    assert (await world.steps(request_id))[0].comment == "я" * 1000


@pytest.mark.parametrize(
    ("action", "body"),
    [
        ("approve", {}),
        ("approve", {"step_order": 0}),
        ("approve", {"step_order": 2**31}),
        ("approve", {"step_order": 1, "status": "approved"}),
        ("reject", {"step_order": 1}),
        ("reject", {"step_order": 1, "comment": None}),
        ("reject", {"comment": REASON}),
    ],
)
async def test_an_incomplete_body_is_422(world, action, body) -> None:
    request_id = await world.new()

    response = await world.client.post(
        f"{URL}/{request_id}/{action}", json=body, headers=world.headers["boss"]
    )

    assert response.status_code == 422
    assert await world.status(request_id) == "pending"


# --- связанные заявки -----------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["cancellation", "transfer"])
async def test_the_full_path_of_a_linked_request_replaces_the_original(world, kind) -> None:
    original, linked = await world.linked(kind)
    assert (await world.submit()).status_code == 409  # даты заняты исходной

    after_first = await world.approve(linked, "boss")
    assert (after_first["status"], await world.status(original)) == ("pending", "approved")

    after_second = await world.approve(linked, "hr", first=2)
    assert (after_second["status"], await world.status(original)) == ("approved", "superseded")

    if kind == "transfer":
        assert (await world.submit(start=NEW_START)).status_code == 409  # заняты переносом
    assert (await world.submit()).status_code == 201


@pytest.mark.parametrize("kind", ["cancellation", "transfer"])
async def test_a_rejected_linked_request_leaves_the_original(world, kind) -> None:
    original, linked = await world.linked(kind)

    assert (await world.act("reject", linked, "boss")).status_code == 200
    await world.session.rollback()

    assert (await world.status(linked), await world.status(original)) == ("rejected", "approved")


async def test_an_extension_is_refused_loudly_until_its_rule_is_written(world) -> None:
    """Правило продления - `T-M3-11`; эндпоинта, который его создаёт, ещё нет."""
    original = await world.new()
    await world.approve(original, "boss", "hr")
    linked = await world.new(start=END + DAY)
    await world.approve(linked, "boss")
    row = await world.session.get_one(LeaveRequest, linked)
    row.related_request_id, row.related_kind = original, "extension"
    await world.session.flush()

    with pytest.raises(SupersedeError, match="T-M3-11"):
        await approve_leave_request(
            world.session,
            linked,
            actor=await world.session.get_one(Account, world.accounts["hr"]),
            step_order=2,
        )


async def test_a_pending_request_without_steps_is_a_loud_error(world) -> None:
    request_id = await world.new()
    for step in await world.steps(request_id):
        await world.session.delete(step)
    await world.session.flush()

    with pytest.raises(CurrentStepMissingError):
        await approve_leave_request(
            world.session,
            request_id,
            actor=await world.session.get_one(Account, world.accounts["hr"]),
            step_order=1,
        )


# --- п. 69: сотрудник уволен до решения -----------------------------------------------------------


async def _on_step(world: World, kind: str, step: int) -> int:
    """Обычная заявка, перенос или отмена, ждущие шага `step`."""
    request_id = await world.new() if kind == "leave" else (await world.linked(kind))[1]
    if step == 2:
        await world.approve(request_id, "boss")
    return request_id


@pytest.mark.parametrize("step", [1, 2])
@pytest.mark.parametrize("kind", ["leave", "transfer"])
async def test_fr_appr_001_5_a_dismissed_employee_gets_only_an_absence_within_the_work(
    world, kind, step
) -> None:
    """`FR-APPR-001/5`: конец в день увольнения согласуется, на день позже - нет."""
    request_id, who = await _on_step(world, kind, step), ("boss", "hr")[step - 1]
    last = END if kind == "leave" else NEW_START + 13 * DAY

    await world.fire("employee", last - DAY)
    detail = await world.refused(409, "approve", request_id, who, step)
    assert detail == (
        f"Сотрудник уволен {last - DAY:%d.%m.%Y}, а отсутствие заканчивается {last:%d.%m.%Y}: "
        "согласовать нельзя. Отклоните заявку, или её отзовёт HR-администратор"
    )
    await world.fire("employee", None)  # даты увольнения в карточке нет - предела нет
    assert "уволен, а" in await world.refused(409, "approve", request_id, who, step)

    await world.fire("employee", last)
    assert (await world.act("approve", request_id, who, step)).status_code == 200


async def test_fr_appr_001_5_the_request_of_a_dismissed_employee_can_be_rejected(world) -> None:
    request_id = await world.new()
    await world.fire("employee")

    assert (await world.act("reject", request_id, "boss")).status_code == 200


async def test_fr_appr_001_5_the_cancellation_of_a_dismissed_employee_is_approved(world) -> None:
    original, linked = await world.linked("cancellation")
    await world.fire("employee")

    await world.approve(linked, "boss", "hr")

    assert await world.status(original) == "superseded"


# --- п. 70: перенос опоздал -----------------------------------------------------------------------


@pytest.mark.parametrize("step", [1, 2])
@pytest.mark.parametrize(
    ("original_start", "new_start", "text"),
    [
        (D(2026, 12, 26), D(2027, 3, 1), "Исходный отпуск уже начался (26.12.2026)"),
        (D(2026, 12, 27), D(2027, 3, 1), None),
        (D(2026, 12, 30), D(2026, 12, 25), "Новая дата начала уже прошла (25.12.2026)"),
        (D(2026, 12, 30), D(2026, 12, 26), None),
    ],
)
async def test_fr_appr_001_6_a_late_transfer_is_not_approved(
    world, monkeypatch, original_start, new_start, text, step
) -> None:
    """`FR-APPR-001/6`. Момент решения - 25.12 22:00 UTC, бизнес-день уже 26.12."""
    _clock(monkeypatch, 2026, 12, 20, 9)
    original = await world.new(start=original_start)
    await world.approve(original, "boss", "hr")
    linked = await world.link("transfer", original, start=new_start)
    if step == 2:
        await world.approve(linked, "boss")
    who = ("boss", "hr")[step - 1]
    _clock(monkeypatch, 2026, 12, 25, 22)

    if text is None:
        assert (await world.act("approve", linked, who, step)).status_code == 200
        return
    detail = await world.refused(409, "approve", linked, who, step)
    assert detail == (
        f"{text}: согласовать перенос нельзя. Отклоните его, или его отзовёт сотрудник либо "
        "HR-администратор"
    )
    assert (await world.act("reject", linked, who, step)).status_code == 200


async def test_fr_appr_001_6_the_past_start_does_not_stop_a_leave_or_a_cancellation(
    world, monkeypatch
) -> None:
    leave = await world.new()
    original, linked = await world.new(start=END + DAY), None
    await world.approve(original, "boss", "hr")
    _clock(monkeypatch, 2027, 3, 20, 9)
    linked = await world.link("cancellation", original, "hr")  # начавшийся отменяет HR (п. 60)

    assert (await world.approve(leave, "boss", "hr"))["status"] == "approved"
    await world.approve(linked, "boss", "hr")
    assert await world.status(original) == "superseded"


# --- граница --------------------------------------------------------------------------------------


async def test_an_approved_request_reduces_the_balance_at_once(world) -> None:
    """`FR-BAL-005/1` через API: резерв снят, дни списаны, и запросить их ещё раз нельзя. Правила
    списания - `test_leave_usage.py`."""
    ctx = await make_ctx(world.session)
    kind = await make_kind(world.session)
    await give_balance(world.session, ctx, kind, 14)
    world.cards["ctx"], world.cards["ctx_boss"] = ctx.employee_id, ctx.manager_id
    world.headers["ctx_boss"] = bearer_header(
        await make_account(world.session, employee_id=ctx.manager_id, auth_type="ldap")
    )
    await world.session.commit()
    request_id = await world.new(target="ctx", code=kind.code)
    assert (await world.submit(target="ctx", code=kind.code, start=END + DAY)).status_code == 409

    await world.approve(request_id, "ctx_boss", "hr")

    response = await world.client.get(
        f"/api/employees/{ctx.employee_id}/balances", headers=world.headers["hr"]
    )
    [block] = [b for b in response.json()["balances"] if b["leave_type_id"] == kind.id]
    assert (float(block["reserved_by_requests"]), float(block["total_balance"])) == (0, 0)
    [event] = [e for e in block["history"] if e["entry_type"] == "usage"]
    assert event["reason"] == (
        f"Согласовано отсутствие {START:%d.%m.%Y} - {END:%d.%m.%Y}; рабочий год с 01.01.2026"
    )
    assert (await world.submit(target="ctx", code=kind.code, start=END + DAY)).status_code == 409


async def test_known_boundary_a_sick_leave_is_approved_without_the_document_number(world) -> None:
    """До `T-M3-09`: вид требует документ, а финальное согласование его не проверяет."""
    assert (await kind_by_code(world.session, "sick")).requires_document
    request_id = await world.new(code="sick")

    decided = await world.approve(request_id, "boss", "hr")

    assert (decided["status"], decided["has_document"]) == ("approved", False)


async def test_known_boundary_hr_closes_only_the_step_of_their_ordinary_manager(world) -> None:
    """ГРАНИЦА (`T-M1-68`): HR-администратор по-прежнему задаёт пароль рядовому руководителю и может
    закрыть за него шаг по своей заявке. Шаг HR - нет: его закрывает другой (п. 67)."""
    password, own_password = "Zv7!kq#Lm2pR", "Qx4$wn&Tb9sD"
    department = await make_department(world.session, name="Граница")
    await world.card("hr2", manager_id=world.cards["boss"])
    await world.card("boss", department_id=department.id)
    boss = await world.session.get_one(Employee, world.cards["boss"])
    request_id = await world.new("hr2", "hr2")

    taken = await world.client.put(
        f"/api/employees/{boss.id}",
        json={
            "full_name": boss.full_name,
            "personnel_number": boss.personnel_number,
            "department_id": boss.department_id,
            "position": boss.position,
            "hire_date": boss.hire_date.isoformat(),
            "manager_id": boss.manager_id,
            "email": boss.email,
            "work_schedule_type": "standard",
            "auth_type": "local",
            "new_password": password,
        },
        headers=world.headers["hr2"],
    )
    assert taken.status_code == 200, taken.text
    login = await world.client.post(
        "/api/auth/login", json={"login": boss.email, "password": password}
    )
    world.headers["boss"] = {"Authorization": f"Bearer {login.json()['access_token']}"}
    changed = await world.client.post(
        "/api/auth/password/change",
        json={"current_password": password, "new_password": own_password},
        headers=world.headers["boss"],
    )
    assert changed.status_code == 204, changed.text

    assert (await world.act("approve", request_id, "boss")).status_code == 200
    await world.refused(403, "approve", request_id, "boss", 2)
    await world.refused(403, "approve", request_id, "hr2", 2)
    assert (await world.approve(request_id, "hr", first=2))["status"] == "approved"
