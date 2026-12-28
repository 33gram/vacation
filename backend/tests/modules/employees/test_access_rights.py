"""Кто меняет доступ чужой учётной записи и кто увольняет (`T-M1-68`; `requirements.md` раздел 13
п. 73-76). Пути захвата до входа под чужой ролью - `test_account_takeover.py`, действия на двух
соединениях - `tests/test_concurrent_account_access.py`."""

from __future__ import annotations

import dataclasses
import datetime
import logging

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.core.security import hash_password
from app.models.account import Account
from app.models.employee import Employee
from app.modules.employees.access_rights import AccessChangeForbiddenError
from app.modules.employees.employee_service import deactivate_employee, update_employee
from app.modules.employees.unique_violations import UniqueValueConflictError
from app.schemas.employee import EmployeeDeactivate, EmployeeUpdate
from tests.fake_integrity_error import fake_integrity_error
from tests.modules.auth.factories import (
    bearer_header,
    make_account,
    make_department,
    make_employee,
)
from tests.modules.employees.test_account_takeover import card

OLD_HASH = hash_password("Old-pass-81!x")
NEW_PASSWORD = "Zv7!kq#Lm2pR"
LOGGER = "app.modules.employees.access_rights"
PEOPLE = {  # имя -> роль; «boss» - руководитель «worker»
    "boss": "employee",
    "worker": "employee",
    "hr": "hr_admin",
    "hr2": "hr_admin",
    "accountant": "accountant",
    "sysadmin": "system_admin",
    "gone_hr": "hr_admin",
    "gone_admin": "system_admin",
}
DISMISSED = ("gone_hr", "gone_admin")


@dataclasses.dataclass
class World:
    session: object
    client: object
    cards: dict[str, Employee]
    accounts: dict[str, Account]

    def body(self, whose: str, **changes) -> dict[str, object]:
        return card(self.cards[whose], self.accounts[whose], **changes)

    async def put(self, who: str, whose: str, **changes):
        return await self.client.put(
            f"/api/employees/{self.cards[whose].id}",
            json=self.body(whose, **changes),
            headers=bearer_header(self.accounts[who]),
        )

    async def dismiss(self, who: str, whose: str):
        return await self.client.post(
            f"/api/employees/{self.cards[whose].id}/deactivate",
            json={"termination_date": "2026-12-01"},
            headers=bearer_header(self.accounts[who]),
        )

    async def stored(self, whose: str) -> list[object]:
        """Карточка и запись, как их видит база, а не память сессии."""
        keys = ((Employee, self.cards[whose].id), (Account, self.accounts[whose].id))
        await self.session.rollback()
        found = []
        for table, key in keys:
            row = (await self.session.execute(select(table.__table__).filter_by(id=key))).one()
            found.append(tuple(row))
        for loaded in (*self.cards.values(), *self.accounts.values()):  # откат их сбросил
            await self.session.refresh(loaded)
        return found


@pytest.fixture
async def world(db_session, api_client) -> World:
    department = await make_department(db_session, name="Права")
    cards, accounts = {}, {}
    for name, role in PEOPLE.items():
        cards[name] = await make_employee(
            db_session,
            email=f"rights-{name}@company.local",
            full_name=f"Тест {name}",
            department_id=department.id,
            manager_id=cards["boss"].id if name == "worker" else None,
            employment_status="terminated" if name in DISMISSED else "active",
        )
        accounts[name] = await make_account(
            db_session,
            employee_id=cards[name].id,
            role=role,
            password_hash=OLD_HASH,
            is_active=name not in DISMISSED,
        )
    accounts["service"] = await make_account(
        db_session, login="rights-service", role="system_admin", password_hash=OLD_HASH
    )
    await db_session.commit()
    return World(db_session, api_client, cards, accounts)


# --- кто вправе -----------------------------------------------------------------------------------

EVERYTHING = {"position", "email", "auth_type", "new_password", "dismiss"}
BY_HR = {
    "worker": EVERYTHING,
    "hr": {"position", "dismiss"},
    "hr2": {"position", "dismiss"},
    "accountant": {"position", "dismiss"},
    "sysadmin": {"position"},
    # запись уволенного могут включить снова (`T-M1-69`): права на неё те же
    "gone_hr": {"position", "dismiss"},
    "gone_admin": {"position"},
}
CARDS = tuple(BY_HR)
TABLE = {
    "hr": BY_HR,
    "hr2": BY_HR,
    "sysadmin": dict.fromkeys(CARDS, EVERYTHING),
    "service": dict.fromkeys(CARDS, EVERYTHING),
    "accountant": {},
    "boss": {},
    "worker": {},
}


@pytest.mark.parametrize("whose", CARDS)
@pytest.mark.parametrize("who", TABLE)
async def test_fr_auth_002_16_and_emp_004_12_the_table_of_rights(world, who, whose) -> None:
    """`FR-AUTH-002/16`, `FR-EMP-004/12`: кто × чья карточка × действие, через HTTP. Отказ не меняет
    в базе ничего. Увольнение последним: после него администратор себе уже не ответит. Право раньше,
    чем «уже уволен»: у кого оно есть, получает 400, остальные 403."""
    allowed = TABLE[who].get(whose, set())
    changes = {
        "position": {"position": "Старший инженер"},
        "email": {"email": f"new-{whose}@company.local"},
        "auth_type": {"auth_type": "ldap"},
        "new_password": {"auth_type": "local", "new_password": NEW_PASSWORD},
    }

    for action, change in changes.items():
        before = await world.stored(whose)
        response = await world.put(who, whose, **change)
        expected = 200 if action in allowed else 403
        assert (action, response.status_code) == (action, expected), response.text
        if expected == 403:
            assert await world.stored(whose) == before
            if who in ("hr", "hr2"):
                assert response.json()["detail"].startswith(f"{action}: ")
        if action == "new_password" and expected == 200:
            # `must_change_password` закрыл бы администратору следующее действие над собой
            world.accounts[whose].must_change_password = False
            await world.session.commit()

    before = await world.stored(whose)
    response = await world.dismiss(who, whose)
    done = 400 if whose in DISMISSED else 200
    assert response.status_code == (done if "dismiss" in allowed else 403), response.text
    if response.status_code != 200:
        assert await world.stored(whose) == before


@pytest.mark.parametrize("whose", CARDS)
@pytest.mark.parametrize("who", TABLE)
async def test_fr_emp_001_8_the_card_tells_the_viewer_the_same_rights(world, who, whose) -> None:
    """`FR-EMP-001/8`: признаки карточки - та же таблица; список и карточка говорят одно."""
    allowed = TABLE[who].get(whose, set())
    expected = (who in ("sysadmin", "service") or "email" in allowed, "dismiss" in allowed)
    headers, key = bearer_header(world.accounts[who]), world.cards[whose].id

    one = await world.client.get(f"/api/employees/{key}", headers=headers)
    listed = await world.client.get(
        "/api/employees", params={"include_terminated": True}, headers=headers
    )

    found = [item for item in listed.json() if item["id"] == key]
    if one.status_code == 403:  # чужая карточка сотруднику и руководителю не видна
        assert found == []
        return
    for item in (one.json(), *found):
        assert (item["can_change_access"], item["can_deactivate"]) == expected
    assert len(found) == 1


# --- отказ ----------------------------------------------------------------------------------------


async def test_fr_auth_002_16_the_refusal_names_every_field_and_writes_nothing(world) -> None:
    world.accounts["hr2"].auth_type = "ldap"
    await world.session.commit()
    before = await world.stored("hr2")

    response = await world.put(
        "hr",
        "hr2",
        position="Директор",
        email="other@company.local",
        auth_type="local",
        new_password=NEW_PASSWORD,
    )

    assert response.status_code == 403
    assert response.json()["detail"] == (
        "email: E-mail этой учётной записи меняет системный администратор.; "
        "auth_type: Способ входа этой учётной записи меняет системный администратор.; "
        "new_password: Пароль этой учётной записи меняет системный администратор."
    )
    assert await world.stored("hr2") == before


async def test_fr_auth_002_16_another_letter_case_of_the_email_is_a_change(world) -> None:
    refused = await world.put("hr", "hr2", email="Rights-HR2@company.local")
    ordinary = await world.put("hr", "worker", email="Rights-Worker@company.local")

    assert (refused.status_code, ordinary.status_code) == (403, 200)


async def test_fr_auth_002_16_a_space_at_the_edge_of_the_email_is_a_change(world) -> None:
    refused = await world.put("hr", "hr2", email="rights-hr2@company.local ")

    assert refused.status_code == 403


async def test_the_right_is_checked_before_the_other_refusals(world) -> None:
    """Занятый e-mail, слабый пароль и дата приёма ответили бы 409 и 400."""
    taken = await world.put("hr", "hr2", email="rights-worker@company.local")
    weak = await world.put("hr", "hr2", new_password="слабый")
    missing = await world.client.put(
        "/api/employees/2147483647",
        json=world.body("hr2", email="x@company.local"),
        headers=bearer_header(world.accounts["hr"]),
    )

    assert (taken.status_code, weak.status_code, missing.status_code) == (403, 403, 404)


async def test_the_service_itself_refuses_a_role_the_router_would_stop(world) -> None:
    """Право - в сервисе: вызов мимо роутера от имени бухгалтера тоже отказан."""
    payload = EmployeeUpdate(**world.body("worker", email="x@company.local"))

    with pytest.raises(AccessChangeForbiddenError, match="^email: "):
        await update_employee(
            world.session, world.cards["worker"].id, payload, actor=world.accounts["accountant"]
        )


async def test_the_role_in_the_body_of_a_new_card_is_ignored(world) -> None:
    body = {
        **world.body("worker"),
        "personnel_number": "RIGHTS-NEW",
        "email": "rights-new@company.local",
        "initial_password": NEW_PASSWORD,
        "role": "system_admin",
    }

    created = await world.client.post(
        "/api/employees", json=body, headers=bearer_header(world.accounts["hr"])
    )

    assert created.status_code == 201, created.text
    role = await world.session.scalar(
        select(Account.role).where(Account.employee_id == created.json()["id"])
    )
    assert role == "employee"


# --- последний системный администратор ------------------------------------------------------------


@pytest.mark.parametrize("other", ["none", "account is off", "card is dismissed"])
async def test_fr_emp_004_12_the_last_acting_system_admin_stays(world, other) -> None:
    """`FR-EMP-004/12`: другой есть, но не действует - увольняемый всё равно последний."""
    if other == "card is dismissed":
        world.accounts["hr2"].role = "system_admin"
        world.cards["hr2"].employment_status = "terminated"
    world.accounts["service"].is_active = False
    if other == "none":
        world.accounts["service"].role = "accountant"
    await world.session.commit()
    before = await world.stored("sysadmin")

    by_self = await world.dismiss("sysadmin", "sysadmin")
    by_hr = await world.dismiss("hr", "sysadmin")

    assert (by_self.status_code, by_hr.status_code) == (409, 403)
    assert "последний действующий системный администратор" in by_self.json()["detail"]
    assert await world.stored("sysadmin") == before


LOCAL_FIRST = "Сначала нужен другой действующий системный администратор с локальным входом."


async def _switch_or_dismiss(world, action: str, who: str, whose: str):
    if action == "dismiss":
        return await world.dismiss(who, whose)
    return await world.put(who, whose, auth_type="ldap")


@pytest.mark.parametrize("action", ["dismiss", "to ldap"])
async def test_fr_auth_002_18_an_administrator_with_a_local_login_always_stays(
    world, action
) -> None:
    """`FR-AUTH-002/18`: второй администратор действует, но входит через каталог, а служебная запись
    отключена. Право по-прежнему раньше: HR получает 403."""
    world.accounts["hr2"].role, world.accounts["hr2"].auth_type = "system_admin", "ldap"
    world.accounts["service"].is_active = False
    await world.session.commit()
    before = await world.stored("sysadmin")

    by_self = await _switch_or_dismiss(world, action, "sysadmin", "sysadmin")
    by_other = await _switch_or_dismiss(world, action, "hr2", "sysadmin")
    by_hr = await _switch_or_dismiss(world, action, "hr", "sysadmin")

    assert (by_self.status_code, by_other.status_code, by_hr.status_code) == (409, 409, 403)
    prefix = "" if action == "dismiss" else "auth_type: "
    assert by_self.json()["detail"] == by_other.json()["detail"] == prefix + LOCAL_FIRST
    assert await world.stored("sysadmin") == before


@pytest.mark.parametrize("action", ["dismiss", "to ldap"])
async def test_fr_auth_002_18_the_service_account_without_a_card_counts(world, action) -> None:
    response = await _switch_or_dismiss(world, action, "sysadmin", "sysadmin")

    assert response.status_code == 200, response.text


async def test_fr_auth_002_18_does_not_hold_those_who_are_not_the_local_administrator(
    world,
) -> None:
    """Локального администратора нет вовсе: администратор каталога увольняется, пока есть другой, а
    запись уволенного администратора и чужая роль переводятся на LDAP."""
    for name in ("sysadmin", "hr2"):
        world.accounts[name].role, world.accounts[name].auth_type = "system_admin", "ldap"
    world.accounts["service"].is_active = False
    world.accounts["boss"].role = "system_admin"
    world.cards["boss"].employment_status = "terminated"
    world.cards["worker"].manager_id = None
    await world.session.commit()

    dismissed_one = await world.put("sysadmin", "boss", auth_type="ldap")
    accountant = await world.put("sysadmin", "accountant", auth_type="ldap")
    gone = await world.dismiss("sysadmin", "hr2")
    last = await world.dismiss("sysadmin", "sysadmin")

    assert [r.status_code for r in (dismissed_one, accountant, gone, last)] == [200, 200, 200, 409]


# --- журнал сервера -------------------------------------------------------------------------------


def _journal(caplog) -> list[tuple[str, str]]:
    return [(r.levelname, r.getMessage()) for r in caplog.records if r.name == LOGGER]


PRIVILEGED_CARDS = ("hr2", "accountant", "sysadmin")


@pytest.mark.parametrize("whose", PRIVILEGED_CARDS)
async def test_fr_auth_002_17_the_log_names_fields_and_never_values(world, caplog, whose) -> None:
    """`FR-AUTH-002/17`: одна запись на изменение и на отказ, без e-mail, ФИО и пароля."""
    caplog.set_level(logging.INFO)
    hr, admin, target = (world.accounts[name].id for name in ("hr", "service", whose))
    secrets = [f"rights-{whose}", "moved@company.local", f"Тест {whose}", NEW_PASSWORD]

    await world.put("service", whose, email="moved@company.local", auth_type="ldap")
    await world.put("service", whose, auth_type="local", new_password=NEW_PASSWORD)
    await world.put("hr", whose, email="moved2@company.local", new_password=NEW_PASSWORD)

    ids = f"actor_account_id={{}} account_id={target}"
    text = "Privileged account access change"
    assert _journal(caplog) == [
        ("INFO", f"{text} (fields=email,auth_type) done: {ids.format(admin)}"),
        ("INFO", f"{text} (fields=auth_type,new_password) done: {ids.format(admin)}"),
        ("WARNING", f"{text} (fields=email,new_password) refused: {ids.format(hr)}"),
    ]
    for secret in secrets:
        assert secret not in caplog.text


@pytest.mark.parametrize("whose", PRIVILEGED_CARDS)
async def test_fr_auth_002_17_a_dismissal_is_in_the_log(world, caplog, whose) -> None:
    """Увольнение и отказ в нём: право (403) - только у администратора, последний (409) - ниже."""
    caplog.set_level(logging.INFO)
    hr, admin, target = (world.accounts[name].id for name in ("hr", "service", whose))
    expected = []
    if whose == "sysadmin":
        await world.dismiss("hr", whose)
        expected.append(("WARNING", "refused", hr))

    await world.dismiss("service", whose)
    expected.append(("INFO", "done", admin))
    await world.dismiss("service", whose)  # «уже уволен» - не отказ в праве, записи нет

    assert _journal(caplog) == [
        (level, f"Privileged account dismissal {outcome}: actor_account_id={actor} "
                f"account_id={target}")
        for level, outcome, actor in expected
    ]
    assert f"rights-{whose}" not in caplog.text and f"Тест {whose}" not in caplog.text


async def test_fr_auth_002_17_the_refusals_to_the_last_administrator_are_in_the_log(
    world, caplog
) -> None:
    caplog.set_level(logging.INFO)
    world.accounts["service"].is_active = False
    await world.session.commit()
    own = world.accounts["sysadmin"].id

    await world.dismiss("sysadmin", "sysadmin")
    await world.put("sysadmin", "sysadmin", auth_type="ldap")

    tail = f"refused: actor_account_id={own} account_id={own}"
    assert _journal(caplog) == [
        ("WARNING", f"Privileged account dismissal {tail}"),
        ("WARNING", f"Privileged account access change (fields=auth_type) {tail}"),
    ]


@pytest.mark.parametrize("action", ["edit", "dismiss"])
async def test_a_refused_commit_leaves_no_done_in_the_log(
    world, caplog, monkeypatch, action
) -> None:
    """Отказывает сам `commit`: изменения нет, и записи о нём тоже."""
    caplog.set_level(logging.INFO)
    session, target = world.session, world.cards["hr2"].id
    actor = world.accounts["service"]
    edit = EmployeeUpdate(**world.body("hr2", email="moved@company.local"))
    dismissal = EmployeeDeactivate(termination_date=datetime.date(2026, 12, 1))

    async def refuse() -> None:
        raise fake_integrity_error("ix_employees_email_lower")

    monkeypatch.setattr(session, "commit", refuse)

    with pytest.raises((UniqueValueConflictError, IntegrityError)):
        if action == "edit":
            await update_employee(session, target, edit, actor=actor)
        else:
            await deactivate_employee(session, target, dismissal, actor=actor)

    assert _journal(caplog) == []


async def test_the_log_is_silent_where_nothing_privileged_changed(world, caplog) -> None:
    caplog.set_level(logging.INFO)

    same = await world.put("hr", "hr2", position="Ведущий специалист")
    ordinary = await world.put("hr", "worker", email="rights-w2@company.local")
    dismissed = await world.dismiss("hr", "worker")
    # право есть, но запрос отклонён дальше: изменения не было, записи о нём тоже
    taken = await world.put("sysadmin", "hr2", email="rights-hr@company.local")

    statuses = [r.status_code for r in (same, ordinary, dismissed, taken)]
    assert statuses == [200, 200, 200, 409]
    assert _journal(caplog) == []
