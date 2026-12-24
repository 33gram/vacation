"""Ввод, на который старые эндпоинты отвечали 500 (`T-M1-66`, `plan.md` §4 v1.55): `NUL`, одиночный
суррогат, число за пределом. Каждый случай - 422 на своём поле, без присланного значения в ответе и
в журнале. Перечень - измеренный на `main`; что поле не забыто, проверяет сторож
`test_request_field_types_guard.py`. Файл импорта - `test_import_unsafe_input.py`."""

from __future__ import annotations

import functools
import json
import logging

import pytest
from sqlalchemy import select

from app.core.security import hash_password
from app.core.text_safety import forbidden_character
from app.core.validation_texts import _UNSAFE_TEXT
from app.models.account import Account
from app.models.employee import Employee
from app.models.leave_type import LeaveType
from tests.modules.auth.factories import (
    bearer_header,
    make_account,
    make_department,
    make_employee,
)

_MARK = "Zq7Выдумка"
_BAD = {"NUL": "\x00", "surrogate": "\ud800"}
_PASSWORD = "Qwerty!2345xZ"
_NEW_PASSWORD = "Zx!98765qwAA"

_CARD = {
    "full_name": "Иванов Иван",
    "personnel_number": "PR-1",
    "department_id": "{department}",
    "position": "Инженер",
    "hire_date": "2020-01-01",
    "manager_id": "{boss}",
    "email": "pr-new@company.local",
    "work_schedule_type": "standard",
    "leave_category": None,
}
_CREATE = {**_CARD, "auth_type": "local", "initial_password": _NEW_PASSWORD}
_UPDATE = {**_CARD, "auth_type": "local", "new_password": _NEW_PASSWORD}
_DEPARTMENT = {"name": "Отдел", "parent_id": None, "head_employee_id": None}
_ADJUST = {"leave_type_id": "{kind}", "quantity": "1", "reason": "причина"}
_KIND = {
    "name": "Вид",
    "is_paid": "full",
    "unit": "calendar_days",
    "reduces_main_balance": False,
    "balance_tracked": False,
    "requires_document": False,
    "requires_approval": True,
    "annual_limit": None,
    "carry_over_policy": "none",
    "counted_non_working_days": "all",
    "is_active": True,
}
_LDAP = {
    "server_url": "localhost",
    "port": 1,
    "base_dn": "dc=x",
    "bind_dn": "cn=x",
    "bind_password": "p",
    "user_match_attribute": "mail",
}
_LOGIN = {"login": "nobody", "password": "x"}
_CHANGE = {"current_password": _PASSWORD, "new_password": _NEW_PASSWORD}

_CARD_TEXTS = ("full_name", "personnel_number", "position", "email", "leave_category")
_LDAP_TEXTS = ("server_url", "base_dn", "bind_dn", "bind_password", "user_match_attribute")
_EMPLOYEE = "/api/employees/{employee}"
_LDAP_URL = "/api/admin/ldap-settings"

# (метод, адрес, тело, текстовые поля)
_TEXTS = [
    ("POST", "/api/departments", _DEPARTMENT, ("name",)),
    ("PUT", "/api/departments/{department}", _DEPARTMENT, ("name",)),
    ("POST", "/api/employees", _CREATE, (*_CARD_TEXTS, "initial_password")),
    ("PUT", _EMPLOYEE, _UPDATE, (*_CARD_TEXTS, "new_password")),
    ("POST", _EMPLOYEE + "/balances/adjust", _ADJUST, ("reason",)),
    ("POST", "/api/leave-types", {**_KIND, "code": "pr_kind"}, ("name", "code")),
    ("PUT", "/api/leave-types/{kind}", {**_KIND, "code": "annual_paid"}, ("name",)),
    ("PUT", _LDAP_URL, _LDAP, _LDAP_TEXTS),
    ("POST", _LDAP_URL + "/test", _LDAP, _LDAP_TEXTS),
    ("POST", "/api/auth/login", _LOGIN, ("login", "password")),
    ("POST", "/api/auth/login/local", _LOGIN, ("login", "password")),
    ("POST", "/api/auth/password/change", _CHANGE, ("current_password", "new_password")),
]
_TEXT_CASES = [(m, u, b, f, bad) for m, u, b, fields in _TEXTS for f in fields for bad in _BAD]

_OUT_OF_ID = (2**31, 0, -1)
# (метод, адрес, тело, поле, числа за пределом)
_NUMBERS = [
    ("POST", "/api/departments", _DEPARTMENT, "parent_id", _OUT_OF_ID),
    ("PUT", "/api/departments/{department}", _DEPARTMENT, "parent_id", _OUT_OF_ID),
    ("PUT", "/api/departments/{department}", _DEPARTMENT, "head_employee_id", _OUT_OF_ID),
    ("POST", "/api/employees", _CREATE, "department_id", _OUT_OF_ID),
    ("POST", "/api/employees", _CREATE, "manager_id", _OUT_OF_ID),
    ("PUT", _EMPLOYEE, _UPDATE, "department_id", _OUT_OF_ID),
    ("PUT", _EMPLOYEE, _UPDATE, "manager_id", _OUT_OF_ID),
    ("POST", _EMPLOYEE + "/balances/adjust", _ADJUST, "leave_type_id", _OUT_OF_ID),
    ("PUT", _LDAP_URL, _LDAP, "port", (2**31, 65536, 0, -1)),
    ("POST", _LDAP_URL + "/test", _LDAP, "port", (2**31, 65536, 0, -1)),
]
_NUMBER_CASES = [(m, u, b, f, n) for m, u, b, f, numbers in _NUMBERS for n in numbers]

_CALENDAR = "/api/admin/production-calendar/{bad}"
_PATHS = [
    ("GET", "/api/employees/{bad}", None),
    ("PUT", "/api/employees/{bad}", _UPDATE),
    ("POST", "/api/employees/{bad}/deactivate", {"termination_date": "2026-12-23"}),
    ("GET", "/api/employees/{bad}/balances", None),
    ("POST", "/api/employees/{bad}/balances/adjust", _ADJUST),
    ("PUT", "/api/departments/{bad}", _DEPARTMENT),
    ("PUT", "/api/leave-types/{bad}", _KIND),
]
_PATH_CASES = [(m, u, b, n) for m, u, b in _PATHS for n in _OUT_OF_ID] + [
    (m, _CALENDAR, b, n)
    for m, b in (("GET", None), ("PUT", {"days": []}))
    for n in (2**31, 10000, 0, -1)
]


@functools.cache
def _password_hash() -> str:  # bcrypt намеренно медленный, хэш один на все случаи
    return hash_password(_PASSWORD)


@pytest.fixture
async def send(db_session, api_client):
    """Отправляет запрос администратором; `{имя}` в адресе и теле - `id` записи. Корректировку
    остатка вправе делать только HR, остальное из перечня - системный администратор."""
    admin = await make_account(
        db_session, login="pr-admin", role="system_admin", password_hash=_password_hash()
    )
    hr = await make_account(db_session, login="pr-hr", role="hr_admin")
    boss = await make_employee(db_session, email="pr-boss@company.local")
    employee = await make_employee(db_session, email="pr-emp@company.local", manager_id=boss.id)
    await make_account(db_session, employee_id=employee.id, auth_type="ldap")
    department = await make_department(db_session, name="PR отдел")
    kind = (
        await db_session.execute(select(LeaveType).where(LeaveType.code == "annual_paid"))
    ).scalar_one()
    ids = {
        "boss": boss.id,
        "employee": employee.id,
        "department": department.id,
        "kind": kind.id,
    }

    async def _send(method: str, url: str, body: dict | None, **path):
        if body is not None:
            body = {
                key: ids[value[1:-1]] if isinstance(value, str) and value[:1] == "{" else value
                for key, value in body.items()
            }
        account = hr if url.endswith("/balances/adjust") else admin
        return await api_client.request(
            method,
            url.format(**ids, **path),
            # `json.dumps`, а не `json=`: httpx суррогат не кодирует, а клиент шлёт `\\ud800`.
            content=None if body is None else json.dumps(body),
            headers={"content-type": "application/json", **bearer_header(account)},
        )

    return _send


def _logged(caplog) -> str:
    """Журнал приложения; `httpx` - журнал самого тестового клиента."""
    return "\n".join(
        caplog.handler.format(r) for r in caplog.records if not r.name.startswith("httpx")
    )


@pytest.mark.parametrize(("method", "url", "body", "field", "bad"), _TEXT_CASES)
async def test_a_forbidden_character_is_refused_on_its_field(
    send, caplog, method, url, body, field, bad
) -> None:
    caplog.set_level(logging.INFO)

    response = await send(method, url, {**body, field: _MARK + _BAD[bad]})

    assert response.status_code == 422
    [error] = response.json()["detail"]
    assert error["loc"] == ["body", field]
    if (field, bad) != ("code", "NUL"):  # у кода вида отпуска свой шаблон, он и отвечает
        assert error["msg"] == _UNSAFE_TEXT
    assert _MARK not in response.text
    assert _MARK.lower() not in _logged(caplog).lower()


@pytest.mark.parametrize("bad", _BAD)
@pytest.mark.parametrize("value", ["28", 28])
async def test_a_forbidden_key_of_the_rules_is_refused_and_not_repeated(
    send, caplog, bad, value
) -> None:
    # Ключ попал бы в `loc`; с негодным значением ошибок две, и ключ стоит в `loc` обеих.
    caplog.set_level(logging.INFO)

    response = await send(
        "PUT", "/api/admin/business-rules", {"values": {_MARK + _BAD[bad]: value}}
    )

    assert response.status_code == 422
    errors = response.json()["detail"]
    assert _UNSAFE_TEXT in {error["msg"] for error in errors}
    assert all(error["loc"][:3] == ["body", "values", "[недопустимый ключ]"] for error in errors)
    assert "Zq7" not in response.text
    assert "Zq7" not in _logged(caplog)


@pytest.mark.parametrize("bad", _BAD)
async def test_a_forbidden_value_of_a_rule_is_refused_under_its_key(send, bad) -> None:
    response = await send(
        "PUT", "/api/admin/business-rules", {"values": {"annual_leave_days": _MARK + _BAD[bad]}}
    )

    assert response.status_code == 422
    [error] = response.json()["detail"]
    assert error["loc"] == ["body", "values", "annual_leave_days"]
    assert error["msg"] == _UNSAFE_TEXT
    assert _MARK not in response.text


@pytest.mark.parametrize(("method", "url", "body", "field", "number"), _NUMBER_CASES)
async def test_a_number_out_of_range_is_refused_on_its_field(
    send, caplog, method, url, body, field, number
) -> None:
    caplog.set_level(logging.INFO)

    response = await send(method, url, {**body, field: number})

    assert response.status_code == 422
    [error] = response.json()["detail"]
    assert error["loc"] == ["body", field]
    if number > 1:
        assert str(number) not in response.text
        assert str(number) not in _logged(caplog)


@pytest.mark.parametrize(("method", "url", "body", "number"), _PATH_CASES)
async def test_a_number_out_of_range_in_the_path_is_refused(
    send, caplog, method, url, body, number
) -> None:
    caplog.set_level(logging.INFO)

    response = await send(method, url, body, bad=number)

    assert response.status_code == 422
    [error] = response.json()["detail"]
    assert error["loc"][0] == "path"
    if number > 1:
        assert str(number) not in response.text
        assert str(number) not in _logged(caplog)


async def test_the_limits_themselves_are_accepted(send) -> None:
    # 2^31 - 1 доходит до поиска записи, а не до отказа схемы и не до ошибки базы.
    assert (await send("GET", "/api/employees/{bad}", None, bad=2**31 - 1)).status_code == 404
    for year in (1, 9999):
        assert (await send("GET", _CALENDAR, None, bad=year)).status_code == 200
    for port in (1, 65535):
        assert (await send("PUT", _LDAP_URL, {**_LDAP, "port": port})).status_code == 200


@pytest.mark.parametrize("url", ["/api/auth/login", "/api/auth/login/local"])
@pytest.mark.parametrize("bad", _BAD)
@pytest.mark.parametrize("where", ["login", "password"])
async def test_the_login_refusal_does_not_tell_whether_the_login_exists(
    send, db_session, url, bad, where
) -> None:
    answers = []
    for login in ("pr-admin", "pr-nobody"):  # первый существует (создан в `send`)
        body = {"login": login, "password": _PASSWORD}
        body[where] += _BAD[bad]
        response = await send("POST", url, body)
        answers.append((response.status_code, response.json()))

    assert answers[0] == answers[1]
    assert answers[0][0] == 422
    account = (
        await db_session.execute(select(Account).where(Account.login == "pr-admin"))
    ).scalar_one()
    assert account.failed_login_attempts == 0


async def test_ordinary_text_is_stored_exactly_as_sent(send, db_session) -> None:
    # Эмодзи в JSON - законная ПАРА суррогатов: `json.dumps` пишет её `\\ud83d\\ude00`.
    name = "  Щёлкин-Ёжиков  Пётр 😀 O’Нил\u200b "
    assert "\\ud83d\\ude00" in json.dumps(name)

    response = await send(
        "POST", "/api/employees", {**_CARD, "full_name": name, "leave_category": "е́ — «ё»"}
    )

    assert response.status_code == 201, response.text
    assert response.json()["full_name"] == name
    stored = await db_session.get(Employee, response.json()["id"])
    assert (stored.full_name, stored.leave_category) == (name, "е́ — «ё»")


async def test_a_password_with_unusual_characters_still_works(send) -> None:
    password = "Пъ😀\\\"<&'%_ё9Zq"

    changed = await send(
        "POST",
        "/api/auth/password/change",
        {"current_password": _PASSWORD, "new_password": password},
    )
    assert changed.status_code == 204, changed.text
    login = {"login": "pr-admin", "password": password}
    assert (await send("POST", "/api/auth/login/local", login)).status_code == 200


async def test_a_replacement_character_in_a_value_is_stored_as_sent(send, db_session) -> None:
    # U+FFFD - обычный символ: подписью заменяется только КЛЮЧ запроса с ним (`_safe_loc`).
    name = "\ufffdИванов\ufffd Иван\ufffd"

    response = await send("POST", "/api/employees", {**_CARD, "full_name": name})

    assert response.status_code == 201, response.text
    assert response.json()["full_name"] == name
    assert (await db_session.get(Employee, response.json()["id"])).full_name == name


async def test_spaces_around_a_password_are_part_of_it(send, db_session) -> None:
    # Политика пробелов в НОВОМ пароле не допускает, поэтому хэш записан напрямую.
    password = " Qwerty!2345xZ "
    await make_account(db_session, login="pr-spaces", password_hash=hash_password(password))

    async def login(value: str) -> int:
        body = {"login": "pr-spaces", "password": value}
        return (await send("POST", "/api/auth/login/local", body)).status_code

    assert await login(password) == 200
    assert await login(password.strip()) == 401


def test_the_predicate_names_the_character() -> None:
    assert forbidden_character("Ёжик 😀\t\n\u200b\ufffd\uffff") is None
    assert forbidden_character("") is None
    assert forbidden_character("\x00") == forbidden_character("\ud800\x00") == "NUL"
    for edge in ("\ud800", "\udbff", "\udc00", "\udfff"):
        assert forbidden_character(f"а{edge}б") == "surrogate"
    for neighbour in ("\ud7ff", "\ue000", "\x01"):
        assert forbidden_character(neighbour) is None
