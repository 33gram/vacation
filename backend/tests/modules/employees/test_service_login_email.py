"""E-mail карточки, равный логину служебной записи (`T-M1-70`, `FR-AUTH-002/19`): создание, правка,
импорт. Порядок поиска при входе - `tests/modules/auth/test_local_service.py`, bootstrap -
`test_bootstrap.py`."""

from __future__ import annotations

import pytest
from sqlalchemy import func, select

from app.models.employee import Employee
from app.modules.employees.import_service import import_employees
from tests.modules.auth.factories import (
    bearer_header,
    make_account,
    make_department,
    make_employee,
)
from tests.modules.employees.test_account_takeover import card
from tests.modules.employees.test_import_service import _row

LOGIN = "Service-Root"
SAME = ("Service-Root", "service-root", "SERVICE-ROOT")


@pytest.fixture
async def people(db_session):
    """Служебный администратор с логином `LOGIN` и сотрудник."""
    department = await make_department(db_session, name="IT")
    service = await make_account(db_session, login=LOGIN, role="system_admin")
    employee = await make_employee(
        db_session, email="worker@company.local", department_id=department.id
    )
    account = await make_account(db_session, employee_id=employee.id, auth_type="ldap")
    await db_session.commit()
    return service, employee, account


def _refusal(email: str) -> str:
    return f"email: адрес «{email}» недоступен, укажите другой"


@pytest.mark.parametrize("email", SAME)
async def test_a_new_card_is_refused(db_session, api_client, people, email) -> None:
    service, employee, account = people
    body = card(employee, account, email=email, personnel_number="SVC-1")

    response = await api_client.post("/api/employees", json=body, headers=bearer_header(service))

    assert (response.status_code, response.json()["detail"]) == (409, _refusal(email))
    assert await db_session.scalar(
        select(func.count()).select_from(Employee).where(Employee.personnel_number == "SVC-1")
    ) == 0


@pytest.mark.parametrize("email", SAME)
async def test_a_changed_email_is_refused(api_client, people, email) -> None:
    service, employee, account = people

    response = await api_client.put(
        f"/api/employees/{employee.id}",
        json=card(employee, account, email=email),
        headers=bearer_header(service),
    )

    assert (response.status_code, response.json()["detail"]) == (409, _refusal(email))


async def test_an_old_coincidence_does_not_lock_the_card(db_session, api_client, people) -> None:
    """Совпадение появилось раньше проверки: должность правится, сам e-mail можно сменить."""
    service, employee, account = people
    employee.email = "service-root"
    await db_session.commit()
    url, headers = f"/api/employees/{employee.id}", bearer_header(service)

    position = await api_client.put(
        url, json=card(employee, account, position="Старший инженер"), headers=headers
    )
    freed = await api_client.put(
        url, json=card(employee, account, email="free@company.local"), headers=headers
    )

    assert (position.status_code, freed.status_code) == (200, 200), (position.text, freed.text)


async def test_an_import_row_is_refused_and_the_others_are_not(db_session, people) -> None:
    rows = [_row(2, email="SERVICE-root"), _row(3), _row(4, email="bad\x00@company.local")]

    result = await import_employees(db_session, rows)

    assert result.accepted_count == 1
    assert [(e.row_number, e.field) for e in result.errors] == [(2, "email"), (4, "email")]
    assert result.errors[0].reason == "адрес «SERVICE-root» недоступен, укажите другой"
