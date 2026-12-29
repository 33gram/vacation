"""`/api/employees*` (T-M1-15, FR-EMP-001 в редакции v1.7).

Ведение (`POST`/`PUT`) — `hr_admin`/`system_admin`. Просмотр — любой
аутентифицированный, но что именно видно, решает
`employee_service.can_view_employee`/`list_visible_employees`, а не
`require_roles` (своя карточка, своя команда, либо привилегированная
роль — `plan.md` §5.1).

`POST /import` (T-M1-11): приложение само не пишет загруженный файл ни
на диск, ни в БД (`plan.md` §6, то же решение T-000, что и для вложений
к заявкам) — код читает его в память и работает с байтами напрямую. Это
не гарантия, что файл нигде не касается диска: Starlette выгружает
часть multipart-запроса больше 1 МиБ во временный файл ДО того, как
код приложения вообще получает управление (`starlette.formparsers.
MultiPartParser`, удаляется по завершении запроса) — из кода приложения
это не предотвратить, см. `plan.md` §6, п. 5, `NFR-COMPLY-001`. В лог
попадают только количества и номера строк; `ImportSummary.errors[].
reason` может содержать значения полей (ФИО, e-mail, табельный номер) —
это допустимо в ОТВЕТЕ (его видит загрузивший HR-администратор,
которому эти данные и так доступны), но не в логе (`NFR-SEC-001/002`)."""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_db_session
from app.models.account import Account
from app.modules.auth.rbac import get_current_account, require_roles
from app.modules.balances.service import (
    BalanceConflictError,
    BalanceEntryError,
    count_entries_after_date,
)
from app.modules.employees import employee_service
from app.modules.employees.access_rights import (
    AccessChangeForbiddenError,
    DeactivationForbiddenError,
    LastSystemAdminError,
)
from app.modules.employees.hire_date_change import InitialBalanceForbiddenError
from app.modules.employees.import_parsing import ImportFileError, parse_import_file
from app.modules.employees.import_service import import_employees
from app.modules.employees.unique_violations import UniqueValueConflictError
from app.modules.requests.after_termination import absences_after_termination
from app.modules.requests.before_hire import AbsencesBeforeHireError
from app.schemas.employee import (
    EmployeeCardOut,
    EmployeeCreate,
    EmployeeDeactivate,
    EmployeeDeactivateOut,
    EmployeeOut,
    EmployeeUpdate,
    EmployeeUpdateOut,
    ImportRowError,
    ImportSummary,
)
from app.schemas.errors import AUTH_RESPONSES, error_responses
from app.schemas.types import DbId

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/employees", tags=["employees"], responses=AUTH_RESPONSES)

_require_employee_admin = require_roles("hr_admin", "system_admin")


@router.get("", response_model=list[EmployeeOut])
async def get_employees(
    include_terminated: bool = False,
    session: AsyncSession = Depends(get_db_session),
    account: Account = Depends(get_current_account),
) -> list[EmployeeOut]:
    employees = await employee_service.list_visible_employees(
        session, account, include_terminated=include_terminated
    )
    return await employee_service.to_employee_out_list(session, employees, viewer=account)


@router.post(
    "",
    response_model=EmployeeCardOut,
    status_code=status.HTTP_201_CREATED,
    responses=error_responses(400, 409),
)
async def create_employee(
    payload: EmployeeCreate,
    session: AsyncSession = Depends(get_db_session),
    account: Account = Depends(_require_employee_admin),
) -> EmployeeCardOut:
    # PR #143 review, коммит 1: WeakPasswordError из create_employee (не
    # только ValueError) ловится сеткой уровня приложения (`main.py`),
    # не локально — см. ту же правку в auth/router.change_password.
    try:
        employee = await employee_service.create_employee(session, payload)
    except UniqueValueConflictError as exc:
        # 409 с префиксом поля в тексте (`personnel_number:`/`email:`) - как был при 400.
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    return await employee_service.to_employee_out(session, employee, viewer=account)


@router.post("/import", response_model=ImportSummary, responses=error_responses(400))
async def import_employees_endpoint(
    file: UploadFile = File(...),
    session: AsyncSession = Depends(get_db_session),
    account: Account = Depends(_require_employee_admin),
) -> ImportSummary:
    content = await file.read()
    try:
        rows = parse_import_file(file.filename or "", content)
        # Автор начальных остатков - запустившая импорт учётная запись (`FR-EMP-003/8`).
        result = await import_employees(session, rows, actor_account_id=account.id)
    except (ImportFileError, BalanceEntryError) as exc:
        # PR #139 review, коммит 1, п. 4: раньше `try` покрывал только
        # разбор файла — исчерпание повторов записи (`import_employees`)
        # поднимает тот же `ImportFileError`, но снаружи блока, поэтому
        # доходило до клиента как 500. Локальный отлов здесь и
        # `main.py`'s обработчик того же типа — оба дают один и тот же
        # ответ; локальный явно называет намерение на месте вызова,
        # `main.py` — сетка на путь, который его забудет.
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc

    # NFR-SEC-001/002: ни одно значение поля файла (ФИО, e-mail,
    # табельный номер) сюда не попадает — только количества и номера
    # строк, отсутствие/причина ошибки не логируется по значению.
    logger.info(
        "Employee import finished: accepted=%d rejected=%d error_rows=%s warning_rows=%s",
        result.accepted_count,
        result.rejected_count,
        sorted({error.row_number for error in result.errors}),
        result.warning_rows,
    )

    return ImportSummary(
        accepted_count=result.accepted_count,
        rejected_count=result.rejected_count,
        errors=[
            ImportRowError(row_number=e.row_number, field=e.field, reason=e.reason)
            for e in result.errors
        ],
        warning_rows=result.warning_rows,
    )


@router.get("/{employee_id}", response_model=EmployeeCardOut, responses=error_responses(404))
async def get_employee(
    employee_id: DbId,
    session: AsyncSession = Depends(get_db_session),
    account: Account = Depends(get_current_account),
) -> EmployeeCardOut:
    employee = await employee_service.get_employee(session, employee_id)
    if employee is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Сотрудник не найден")
    if not await employee_service.can_view_employee(session, account, employee_id):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "Недостаточно прав для просмотра карточки сотрудника"
        )
    return await employee_service.to_employee_out(session, employee, viewer=account)


@router.put(
    "/{employee_id}",
    response_model=EmployeeUpdateOut,
    responses=error_responses(400, 404, 409),
)
async def update_employee(
    employee_id: DbId,
    payload: EmployeeUpdate,
    session: AsyncSession = Depends(get_db_session),
    account: Account = Depends(_require_employee_admin),
) -> EmployeeUpdateOut:
    # PR #143 review, коммит 1: WeakPasswordError из update_employee
    # (путь `_apply_auth_type_change`, T-M1-34/T-M1-38) ловится сеткой
    # уровня приложения (`main.py`), не локально — проверено прогоном
    # (`test_main_exception_handlers.py`), что это не оставляет
    # частично применённых изменений в БД, см. тело коммита.
    try:
        edit = await employee_service.update_employee(
            session, employee_id, payload, actor=account
        )
    except employee_service.EmployeeNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except (AccessChangeForbiddenError, InitialBalanceForbiddenError) as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from exc
    except (
        AbsencesBeforeHireError,
        BalanceConflictError,
        LastSystemAdminError,
        UniqueValueConflictError,
    ) as exc:
        # 409: правка конфликтует с уже записанными заявками или событиями журнала (правило
        # кодов отказа, `CLAUDE.md`) - тот же класс, что дубль уникального поля.
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    except (ValueError, BalanceEntryError) as exc:
        # 400: запрос недопустим сам по себе (бизнес-правило, не связанное с записями).
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    card = await employee_service.to_employee_out(session, edit.employee, viewer=account)
    return EmployeeUpdateOut(**card.model_dump(), balance_change=edit.balance_change)


@router.post(
    "/{employee_id}/deactivate",
    response_model=EmployeeDeactivateOut,
    responses=error_responses(400, 404, 409),
)
async def deactivate_employee(
    employee_id: DbId,
    payload: EmployeeDeactivate,
    session: AsyncSession = Depends(get_db_session),
    account: Account = Depends(_require_employee_admin),
) -> EmployeeDeactivateOut:
    try:
        employee = await employee_service.deactivate_employee(
            session, employee_id, payload, actor=account
        )
    except employee_service.EmployeeNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except DeactivationForbiddenError as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from exc
    except LastSystemAdminError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    card = await employee_service.to_employee_out(session, employee, viewer=account)
    # Предупреждение `FR-EMP-004/11` (раздел 13 п. 46): деактивация уже прошла и закоммичена,
    # события позже даты увольнения только называются; ту же функцию зовёт ответ остатка.
    # `termination_date` у только что уволенного задан всегда.
    late = await count_entries_after_date(session, employee.id, employee.termination_date)
    # `FR-EMP-004/13` (п. 81): согласованное раньше уже видно, более позднее отклонит п. 69.
    absences = await absences_after_termination(session, employee.id, employee.termination_date)
    return EmployeeDeactivateOut(
        **card.model_dump(),
        events_after_termination=late,
        absences_after_termination=absences,
    )
