"""Чтение заявок и ЕДИНСТВЕННАЯ сборка ответа (T-M3-21, `plan.md` §4 v1.53, п. (9)).

Кто видит заявку - тот же предикат, что у остатка и карточки (`can_view_employee`). Кто видит номер
и даты документа (`NFR-SEC-002`, `requirements.md` §13 п. 59) - `can_view_document`; применяется
только в `read_requests`. Через неё отвечают пять эндпоинтов `router.py`, и для них правило
проверено тестом по ролям. ГРАНИЦА: новый эндпоинт, который соберёт ответ сам, правило обойдёт -
это ничем не проверяется.

Ответ читается из базы одним запросом (заявка, сотрудник, вид) плюс один запрос подписей авторов:
число запросов не зависит от числа заявок, а ответ на запись совпадает с последующим чтением.
"""

from __future__ import annotations

from sqlalchemy import ColumnElement, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.employee import Employee
from app.models.leave_request import LeaveRequest
from app.models.leave_type import LeaveType
from app.modules.auth.repository import get_author_display_names
from app.modules.employees.employee_service import can_view_employee
from app.schemas.leave_request import LeaveRequestOut

# Роли, которым реквизиты документа видны у любого сотрудника. `system_admin` сюда не входит
# намеренно, хотя саму заявку видит.
DOCUMENT_VIEW_ROLES = frozenset({"hr_admin", "accountant"})


def can_view_document(account: Account, employee_id: int) -> bool:
    """Номер и даты документа: сам сотрудник, HR-администратор и бухгалтер. Руководитель их не
    видит, даже если сам подал заявку за сотрудника."""
    return account.role in DOCUMENT_VIEW_ROLES or account.employee_id == employee_id


async def read_requests(
    session: AsyncSession, account: Account, *where: ColumnElement[bool]
) -> list[LeaveRequestOut]:
    """Заявки по условию, новые сверху. Право видеть САМИ заявки проверяет вызывающий."""
    rows = (
        await session.execute(
            select(LeaveRequest, Employee.full_name, LeaveType)
            .join(Employee, Employee.id == LeaveRequest.employee_id)
            .join(LeaveType, LeaveType.id == LeaveRequest.leave_type_id)
            .where(*where)
            .order_by(LeaveRequest.start_date.desc(), LeaveRequest.id.desc())
            .execution_options(populate_existing=True)
        )
    ).all()
    authors = {request.created_by_account_id for request, _, _ in rows}
    authors |= {
        request.withdrawn_by_account_id
        for request, _, _ in rows
        if request.withdrawn_by_account_id is not None
    }
    names = await get_author_display_names(session, authors)
    result = []
    for request, employee_name, leave_type in rows:
        document = can_view_document(account, request.employee_id)
        result.append(
            LeaveRequestOut(
                id=request.id,
                employee_id=request.employee_id,
                employee_name=employee_name,
                leave_type_code=leave_type.code,
                leave_type_name=leave_type.name,
                unit=leave_type.unit,
                start_date=request.start_date,
                end_date=request.end_date,
                quantity=request.quantity,
                status=request.status,
                basis=request.basis,
                worked_date=request.worked_date,
                trip_destination=request.trip_destination,
                trip_purpose=request.trip_purpose,
                has_document=request.document_number is not None,
                document_number=request.document_number if document else None,
                document_date_from=request.document_date_from if document else None,
                document_date_to=request.document_date_to if document else None,
                related_request_id=request.related_request_id,
                related_kind=request.related_kind,
                balance_overrun_confirmed=request.balance_overrun_confirmed,
                created_by_name=names[request.created_by_account_id],
                created_at=request.created_at,
                withdrawn_by_name=(
                    None
                    if request.withdrawn_by_account_id is None
                    else names[request.withdrawn_by_account_id]
                ),
                withdrawn_at=request.withdrawn_at,
            )
        )
    return result


async def read_request(session: AsyncSession, account: Account, request_id: int) -> LeaveRequestOut:
    """Одна существующая заявка - ответ на действие, право на которое уже проверено."""
    [request] = await read_requests(session, account, LeaveRequest.id == request_id)
    return request


async def find_visible_request(
    session: AsyncSession, account: Account, request_id: int
) -> LeaveRequestOut | None:
    """`None` - заявки нет ИЛИ она не видна: вызывающий эти случаи не различает."""
    employee_id = await session.scalar(
        select(LeaveRequest.employee_id).where(LeaveRequest.id == request_id)
    )
    if employee_id is None or not await can_view_employee(session, account, employee_id):
        return None
    return await read_request(session, account, request_id)
