"""Сотрудник не может быть своим руководителем: пути записи `manager_id` (T-M3-16, PR #211 review).

Следствие для согласования: шаг `manager` заявки адресуется `employees.manager_id` сотрудника
(`approvals.routing.create_approval_steps`), и если бы `manager_id` указывал на самого сотрудника,
шаг был бы адресован ему самому (самосогласование). Тесты закрепляют, что ДВА пути записи это
отвергают: правка карточки и импорт. Создание карточки (`create_employee`) самоссылки не допускает
по построению: у новой строки ещё нет `id`, на который можно сослаться.
"""

from __future__ import annotations

import itertools

import pytest
from sqlalchemy import select

from app.models.employee import Employee
from app.modules.employees import employee_service
from app.modules.employees.import_parsing import ParsedRow
from app.modules.employees.import_service import import_employees
from app.schemas.employee import EmployeeUpdate
from tests.modules.auth.factories import make_account, make_department, make_employee

_seq = itertools.count(1)


async def test_the_card_cannot_name_its_own_employee_as_the_manager(db_session) -> None:
    department = await make_department(db_session, name="Самоссылка")
    employee = await make_employee(
        db_session, email=f"self-{next(_seq)}@company.local", department_id=department.id
    )
    actor = await make_account(db_session, login=f"self-actor-{next(_seq)}", role="hr_admin")
    await make_account(db_session, employee_id=employee.id, auth_type="ldap")
    payload = EmployeeUpdate(
        full_name=employee.full_name,
        personnel_number=employee.personnel_number,
        department_id=department.id,
        position=employee.position,
        hire_date=employee.hire_date.isoformat(),
        email=employee.email,
        work_schedule_type="standard",
        auth_type="ldap",
        manager_id=employee.id,
    )

    with pytest.raises(ValueError, match="manager_id: сотрудник не может быть руководителем"):
        await employee_service.update_employee(
            db_session, employee.id, payload, actor_account_id=actor.id
        )

    assert employee.manager_id is None


async def test_the_import_rejects_a_row_naming_itself_as_the_manager(db_session) -> None:
    await make_department(db_session, name="IT")
    values: dict[str, str | None] = {
        "full_name": "Сам себе",
        "personnel_number": "SELF-1",
        "department": "IT",
        "position": "Инженер",
        "hire_date": "2024-01-15",
        "email": f"self-import-{next(_seq)}@company.local",
        "work_schedule_type": "standard",
        "manager_personnel_number": "SELF-1",
        "leave_category": None,
    }

    result = await import_employees(db_session, [ParsedRow(row_number=2, values=values)])

    assert result.accepted_count == 0
    assert result.rejected_count == 1
    stored = (
        await db_session.execute(select(Employee).where(Employee.personnel_number == "SELF-1"))
    ).scalar_one_or_none()
    assert stored is None
