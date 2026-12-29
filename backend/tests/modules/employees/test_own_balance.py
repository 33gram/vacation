"""Кто правит остаток сотрудника (T-M3-47, `FR-BAL-004/3`, `FR-BAL-003/5`; раздел 13 п. 90): таблица
прав через API. Каждый отказ сверяет карточки, учётные записи и ВЕСЬ журнал остатка."""

from __future__ import annotations

import datetime
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.models.account import Account
from app.models.employee import Employee
from app.models.leave_balance_entry import LeaveBalanceEntry
from app.modules.balances.service import import_initial_balance
from tests.modules.auth.factories import (
    bearer_header,
    make_account,
    make_department,
    make_employee,
)
from tests.modules.employees.helpers import employee_update
from tests.modules.requests.helpers import kind_by_code
from tests.modules.requests.test_leave_usage import D, _clock

TODAY, CREATED, ON = D(2026, 11, 16), D(2026, 1, 1), D(2026, 6, 10)
HIRED, MOVED = D(2020, 1, 1), D(2020, 2, 1)
# Имя -> роль. `hr2` и `admin2` - «другие»; у `service_hr` нет карточки.
PEOPLE = {
    "person": "employee",
    "colleague": "employee",
    "accountant": "accountant",
    "hr": "hr_admin",
    "hr2": "hr_admin",
    "admin": "system_admin",
    "admin2": "system_admin",
}
SUBJECTS = ("person", "hr", "admin")


class Office:
    def __init__(self, session, client, department_id: int, kind_id: int) -> None:
        self.session, self.client = session, client
        self.department_id, self.kind_id = department_id, kind_id
        self.cards: dict[str, int] = {}
        self.accounts: dict[str, int] = {}

    async def account(self, name: str) -> Account:
        return await self.session.get_one(Account, self.accounts[name])

    async def switch(self, name: str, how: str) -> None:
        """`off` - запись отключена, `fired` - уволена карточка (запись включена: признак сам)."""
        if how == "off":
            (await self.account(name)).is_active = False
        elif how == "fired":
            card = await self.session.get_one(Employee, self.cards[name])
            card.employment_status, card.termination_date = "terminated", D(2026, 10, 1)
        else:
            (await self.account(name)).is_active = True
            card = await self.session.get_one(Employee, self.cards[name])
            card.employment_status, card.termination_date = "active", None
        await self.session.flush()

    async def import_balance(self, subject: str) -> None:
        await import_initial_balance(
            self.session,
            employee_id=self.cards[subject],
            leave_type_id=self.kind_id,
            quantity=Decimal("7.77"),
            actor_account_id=self.accounts["hr2"],
            entry_date=ON,
        )

    async def adjust(self, actor: str, subject: str):
        return await self.client.post(
            f"/api/employees/{self.cards[subject]}/balances/adjust",
            json={"leave_type_id": self.kind_id, "quantity": "1", "reason": "Причина"},
            headers=bearer_header(await self.account(actor)),
        )

    async def put(self, actor: str, subject: str, hired: datetime.date = MOVED, **fields):
        employee = await self.session.get_one(Employee, self.cards[subject])
        subject_account = await self.account(subject)
        return await self.client.put(
            f"/api/employees/{employee.id}",
            json=employee_update(
                employee,
                department_id=self.department_id,
                auth_type=subject_account.auth_type,
                **{"hire_date": hired, **fields},
            ).model_dump(mode="json"),
            headers=bearer_header(await self.account(actor)),
        )

    async def get(self, actor: str, subject: str):
        return await self.client.get(
            f"/api/employees/{self.cards[subject]}",
            headers=bearer_header(await self.account(actor)),
        )

    async def state(self) -> list:
        """Все карточки, учётные записи и события журнала, все столбцы."""
        return [
            (await self.session.execute(select(table).order_by(table.c.id))).all()
            for table in (Employee.__table__, Account.__table__, LeaveBalanceEntry.__table__)
        ]

    async def refused(self, send) -> str:
        """Текст отказа 403; не записано ничего - ни в сессии запроса (она общая с тестом, поэтому
        видна и незакоммиченная запись), ни в базе после отката."""
        await self.session.commit()
        before = await self.state()
        response = await send
        self.session.expire_all()
        assert await self.state() == before
        await self.session.rollback()  # остаётся только то, что запрос закоммитил бы
        self.session.expire_all()
        assert response.status_code == 403, response.text
        assert await self.state() == before
        assert "7.77" not in response.text and "7,77" not in response.text
        return response.json()["detail"]


@pytest.fixture
async def office(db_session, api_client, monkeypatch) -> Office:
    _clock(monkeypatch, TODAY)
    department = await make_department(db_session)
    kind = await kind_by_code(db_session, "annual_paid")
    office = Office(db_session, api_client, department.id, kind.id)
    for name, role in PEOPLE.items():
        card = await make_employee(
            db_session, email=f"own-{name}@company.local", department_id=department.id
        )
        card.hire_date = HIRED
        card.created_at = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        account = await make_account(db_session, employee_id=card.id, role=role)
        office.cards[name], office.accounts[name] = card.id, account.id
    await db_session.flush()
    return office


# Кто вправе править остаток, когда действуют оба HR-администратора: только «другой» HR.
@pytest.mark.parametrize("action", ["adjust", "initial"])
@pytest.mark.parametrize("subject", SUBJECTS)
@pytest.mark.parametrize("actor", PEOPLE)
async def test_who_edits_the_balance_of_whom(office, action, subject, actor) -> None:
    """`FR-BAL-004/3`, `FR-BAL-003/5`: HR - любого, кроме себя; прочие - ничей."""
    await office.import_balance(subject)

    def send():
        if action == "adjust":
            return office.adjust(actor, subject)
        return office.put(actor, subject, initial_balance=5)

    if PEOPLE[actor] == "hr_admin" and actor != subject:
        response = await send()
        assert response.status_code == 200, response.text
    else:
        await office.refused(send())


@pytest.mark.parametrize("how", ["off", "fired"])
@pytest.mark.parametrize("action", ["adjust", "initial"])
async def test_a_system_admin_stands_in_for_the_only_hr_admin(office, action, how) -> None:
    """`FR-BAL-004/3`: право на остаток HR появляется, когда другой HR не действует, и пропадает,
    когда тот действует снова. Обычный сотрудник и системные администраторы в него не входят."""

    async def send(actor: str, subject: str):
        if action == "adjust":
            return await office.adjust(actor, subject)
        return await office.put(actor, subject, initial_balance=5)

    for subject in SUBJECTS:
        await office.import_balance(subject)
    await office.refused(send("admin", "hr"))

    await office.switch("hr2", how)
    for actor, subject in [
        ("hr", "hr"),
        ("admin", "admin"),
        ("admin2", "admin"),
        ("admin", "person"),
        ("accountant", "hr"),
        ("person", "hr"),
    ]:
        await office.refused(send(actor, subject))
    response = await send("admin", "hr")
    assert response.status_code == 200, response.text

    await office.switch("hr2", "on")
    await office.refused(office.adjust("admin", "hr"))


async def test_without_any_hr_admin_an_ordinary_balance_still_waits(office) -> None:
    """`FR-BAL-004/3`: действующего HR нет совсем - остаток обычного сотрудника системный
    администратор не правит, остаток HR-администратора правит."""
    await office.switch("hr", "off")
    await office.switch("hr2", "off")

    await office.refused(office.adjust("admin", "person"))
    await office.refused(office.adjust("admin", "accountant"))
    assert (await office.adjust("admin", "hr")).status_code == 200


async def test_an_hr_admin_without_a_card_acts(office) -> None:
    """`FR-BAL-004/3`: служебная запись HR без карточки - действующий «другой»; своей карточки у неё
    нет, она правит любого."""
    await office.switch("hr2", "off")
    service = await make_account(office.session, login="own-service-hr", role="hr_admin")
    office.accounts["service_hr"] = service.id

    await office.refused(office.adjust("admin", "hr"))
    for subject in SUBJECTS:
        assert (await office.adjust("service_hr", subject)).status_code == 200


async def test_the_own_card_is_the_linked_one_not_the_role(office) -> None:
    """`FR-BAL-004/3`: у системного администратора без карточки своей нет, и на остаток HR он
    вправе, когда другого HR нет."""
    await office.switch("hr2", "off")
    service = await make_account(office.session, login="own-service-admin", role="system_admin")
    office.accounts["service_admin"] = service.id

    assert (await office.adjust("service_admin", "hr")).status_code == 200
    await office.refused(office.adjust("service_admin", "admin"))


@pytest.mark.parametrize(
    ("actor", "who"),
    [
        ("hr", "другой HR-администратор, а если его нет - системный администратор."),
        ("admin", "Это делает HR-администратор."),
    ],
)
async def test_the_refusal_says_who_does_it(office, actor, who) -> None:
    """`FR-BAL-004/3`."""
    detail = await office.refused(office.adjust(actor, actor))

    assert detail.startswith("Править остаток этого сотрудника вы не вправе.")
    assert detail.endswith(who)


async def test_the_refused_adjustment_does_not_write_the_accrual(office) -> None:
    """`FR-BAL-004/3`: начисление ещё не записано; отказ его не пишет, разрешённая правка пишет."""
    journal = LeaveBalanceEntry.__table__
    await office.refused(office.adjust("hr", "hr"))
    assert (await office.session.execute(select(journal))).all() == []

    assert (await office.adjust("hr2", "hr")).status_code == 200
    rows = (await office.session.execute(select(journal.c.entry_type))).scalars().all()
    assert "accrual" in rows and "manual_adjustment" in rows


@pytest.mark.parametrize("subject", SUBJECTS)
@pytest.mark.parametrize("viewer", PEOPLE)
async def test_who_sees_the_initial_balance_in_the_card(office, subject, viewer) -> None:
    """`FR-BAL-003/5`: дату и значение отдаёт только тому, кто вправе их вводить; своё - никому."""
    await office.import_balance(subject)

    response = await office.get(viewer, subject)

    if PEOPLE[viewer] == "hr_admin" and viewer != subject:
        assert response.json()["initial_balance"] == {"on_date": "2026-06-10", "quantity": "7.77"}
    else:
        assert response.json().get("initial_balance") is None
        assert "7.77" not in response.text


async def test_the_stand_in_sees_the_initial_balance(office) -> None:
    """`FR-BAL-003/5`: системный администратор - только пока другого действующего HR нет."""
    await office.import_balance("hr")
    assert (await office.get("admin", "hr")).json()["initial_balance"] is None

    await office.switch("hr2", "off")

    assert (await office.get("admin", "hr")).json()["initial_balance"]["quantity"] == "7.77"
