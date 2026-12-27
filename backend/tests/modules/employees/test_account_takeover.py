"""Захват чужой учётной записи через карточку сотрудника (`T-M1-68`): полные пути до входа под
чужой ролью, измеренные до появления права. Каждый обязан кончаться 403, а не входом."""

from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.crypto import encrypt
from app.core.security import hash_password
from app.models.account import Account
from app.models.employee import Employee
from app.models.ldap_settings import LdapSettings
from tests.ldap_guard import LDAP_TEST_HOST, LDAP_TEST_PORT, requires_ldap
from tests.modules.auth.factories import (
    bearer_header,
    make_account,
    make_department,
    make_employee,
)

ATTACKER_PASSWORD = "Zv7!kq#Lm2pR"
DIRECTORY_PASSWORD = "TestPass123!"  # пароль записей тестового каталога (infra/openldap/seed)
PRIVILEGED = ("hr_admin", "accountant", "system_admin")


def card(employee: Employee, account: Account, **changes: object) -> dict[str, object]:
    """Тело `PUT` с прежними значениями карточки и отличиями `changes`."""
    return {
        "full_name": employee.full_name,
        "personnel_number": employee.personnel_number,
        "department_id": employee.department_id,
        "position": employee.position,
        "hire_date": employee.hire_date.isoformat(),
        "manager_id": employee.manager_id,
        "email": employee.email,
        "work_schedule_type": "standard",
        "leave_category": None,
        "auth_type": account.auth_type,
        **changes,
    }


async def _person(
    session: AsyncSession, email: str, role: str, *, auth_type: str = "ldap"
) -> tuple[Employee, Account]:
    department = await make_department(session, name=f"Отдел {email}")
    employee = await make_employee(session, email=email, department_id=department.id)
    account = await make_account(
        session,
        employee_id=employee.id,
        role=role,
        auth_type=auth_type,
        password_hash=hash_password("Old-pass-81!x") if auth_type == "local" else None,
    )
    return employee, account


async def _login(api_client, login: str, password: str) -> int:
    response = await api_client.post(
        "/api/auth/login", json={"login": login, "password": password}
    )
    return response.status_code


@pytest.mark.parametrize("role", PRIVILEGED)
async def test_hr_cannot_take_an_account_by_setting_its_password(
    db_session, api_client, role
) -> None:
    _, hr = await _person(db_session, "attacker@company.local", "hr_admin")
    victim, account = await _person(db_session, "victim@company.local", role)

    response = await api_client.put(
        f"/api/employees/{victim.id}",
        json=card(victim, account, auth_type="local", new_password=ATTACKER_PASSWORD),
        headers=bearer_header(hr),
    )

    assert await _login(api_client, victim.email, ATTACKER_PASSWORD) == 401
    assert response.status_code == 403


@pytest.mark.parametrize("role", PRIVILEGED)
async def test_hr_cannot_reset_a_local_password_in_two_requests(
    db_session, api_client, role
) -> None:
    """Сброс пароля у локальной записи запрещён, но обходился: сначала `ldap`, затем `local`."""
    _, hr = await _person(db_session, "attacker@company.local", "hr_admin")
    victim, account = await _person(db_session, "victim@company.local", role, auth_type="local")
    url = f"/api/employees/{victim.id}"
    to_ldap = card(victim, account, auth_type="ldap")
    to_local = card(victim, account, auth_type="local", new_password=ATTACKER_PASSWORD)

    first = await api_client.put(url, json=to_ldap, headers=bearer_header(hr))
    second = await api_client.put(url, json=to_local, headers=bearer_header(hr))

    assert await _login(api_client, victim.email, ATTACKER_PASSWORD) == 401
    assert (first.status_code, second.status_code) == (403, 403)


@requires_ldap
@pytest.mark.parametrize("role", PRIVILEGED)
async def test_hr_cannot_take_an_account_by_moving_their_own_email_to_it(
    db_session, api_client, role
) -> None:
    """Вход через каталог находит карточку по e-mail: HR освобождал свой адрес, писал его в карточку
    жертвы и входил своим паролем каталога под её ролью."""
    db_session.add(
        LdapSettings(
            server_url=LDAP_TEST_HOST,
            port=LDAP_TEST_PORT,
            base_dn="dc=company,dc=local",
            bind_dn="cn=admin,dc=company,dc=local",
            bind_password_encrypted=encrypt(
                "changeme", key=get_settings().ldap_password_encryption_key
            ),
            user_match_attribute="mail",
            is_active=True,
            last_test_status="success",  # иначе режим внедрения: вход локальный
        )
    )
    own_email = "ivanov@company.local"
    attacker, hr = await _person(db_session, own_email, "hr_admin")
    victim, account = await _person(db_session, "victim@company.local", role)

    freed = await api_client.put(
        f"/api/employees/{attacker.id}",
        json=card(attacker, hr, email="spare@company.local"),
        headers=bearer_header(hr),
    )
    moved = await api_client.put(
        f"/api/employees/{victim.id}",
        json=card(victim, account, email=own_email),
        headers=bearer_header(hr),
    )
    signed_in = await api_client.post(
        "/api/auth/login", json={"login": own_email, "password": DIRECTORY_PASSWORD}
    )
    assert signed_in.status_code == 200, (signed_in.text, freed.text, moved.text)
    me = await api_client.get(
        "/api/auth/me", headers={"Authorization": f"Bearer {signed_in.json()['access_token']}"}
    )

    assert me.json()["employee_id"] == attacker.id, "вход открыл чужую карточку"
    assert (freed.status_code, moved.status_code) == (403, 403)
