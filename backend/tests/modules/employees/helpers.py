"""Общая сборка правки карточки для тестов смены даты приёма."""

from __future__ import annotations

from app.models.employee import Employee
from app.schemas.employee import EmployeeUpdate


def employee_update(employee: Employee, **changes: object) -> EmployeeUpdate:
    """Правка с прежними значениями карточки и отличиями `changes`; вход - через LDAP."""
    return EmployeeUpdate(
        **{
            "full_name": employee.full_name,
            "personnel_number": employee.personnel_number,
            "department_id": employee.department_id,
            "position": employee.position,
            "hire_date": employee.hire_date,
            "manager_id": employee.manager_id,
            "email": employee.email,
            "work_schedule_type": employee.work_schedule_type,
            "auth_type": "ldap",
            **changes,
        }
    )
