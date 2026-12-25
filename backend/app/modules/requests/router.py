"""Эндпоинты заявок (T-M3-21, `FR-REQ-001/003/004`; T-M3-22, `FR-APPR-001`; правила - `plan.md` §4
v1.53 и v1.59).

Правила живут в сервисах (`service.py`, `withdrawal.py`, `transfer.py`, `decision.py`), сборка
ответа - в `reading.py`. Здесь: `commit`, перевод отказа в код ответа и его текст.

ОТКАЗЫ разбираются по ТИПУ исключения: ошибка ввода - 400 с префиксами полей; состояние записанных
данных, настройки маршрута и календаря - 409; предупреждения (превышение остатка, выход переноса за
срок) - 409 с телом из чисел, и клиент повторяет запрос с подтверждением. `TransferChainError` и
`ReservationRuleMissingError` НЕ перехватываются: это повреждённые данные или ошибка программы.

404: на `/{id}`, `/cancel` и `/transfer` «не найдена» и «нет доступа» неразличимы (`_NOT_FOUND`),
иначе чужие `id` перебирались бы по разнице ответов. `/approve` и `/reject` отвечают тем же 404,
пока заявка человеку не видна; видна, но права на текущий шаг нет - 403. Подача и список по
`employee_id` отвечают 404 и 403 раздельно, как карточка сотрудника: существование `id` сотрудника
там и так различимо.

ОТКАЗ НИЧЕГО НЕ ЗАПИСЫВАЕТ: `commit` стоит после успешного вызова сервиса, а сессия, закрытая без
него, откатывается (в том числе ленивое начисление, сделанное проверкой остатка).
"""

from __future__ import annotations

import logging
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_db_session
from app.models.account import Account
from app.models.leave_request import LeaveRequest
from app.modules.approvals.routing import (
    ApprovalRouteAmbiguousError,
    ApprovalRouteInvalidError,
    ApprovalRouteNotFoundError,
)
from app.modules.auth.rbac import get_current_account
from app.modules.calendar.day_count import (
    ProductionCalendarGapError,
    ProductionCalendarNotLoadedError,
)
from app.modules.employees import employee_service
from app.modules.requests.decision import approve_leave_request, reject_leave_request
from app.modules.requests.reading import find_visible_request, read_request, read_requests
from app.modules.requests.service import (
    BalanceOverrunNotConfirmedError,
    LeaveRequestError,
    LeaveRequestNotFoundError,
    LeaveRequestPermissionError,
    LeaveRequestStateError,
    create_leave_request,
    format_quantity,
)
from app.modules.requests.transfer import (
    TransferDeadlineNotConfirmedError,
    create_transfer_request,
)
from app.modules.requests.withdrawal import cancel_leave_request
from app.schemas.errors import AUTH_RESPONSES, error_responses
from app.schemas.leave_request import (
    BalanceOverrunWarning,
    LeaveRequestApprove,
    LeaveRequestCreate,
    LeaveRequestOut,
    LeaveRequestReject,
    LeaveSubmitConflict,
    LeaveTransferConflict,
    LeaveTransferCreate,
    TransferDeadlineWarning,
)
from app.schemas.types import DbId

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/leave-requests", tags=["leave-requests"], responses=AUTH_RESPONSES)

_NOT_FOUND = "Заявка не найдена"

# Поле отказа сервиса -> машиночитаемый префикс (`CLAUDE.md`, «Соглашения»). Литералы целиком, а не
# `f"{field}: "`: по ним сторож `test_field_error_prefixes_guard` сверяет перечень клиента. Поле,
# которого здесь нет, - `KeyError`, то есть 500. Два теста: перечень совпадает с полями схем
# (`test_every_field_of_a_refusal_has_a_prefix`), и каждое имя поля, записанное ЛИТЕРАЛОМ в отказах
# пакета `requests`, в нём есть (`test_every_field_named_in_the_services_has_a_prefix`; имя,
# собранное во время выполнения, этот тест отклоняет, а не проверяет).
_FIELD_PREFIXES = {
    "leave_type_id": "leave_type_id: ",
    "start_date": "start_date: ",
    "end_date": "end_date: ",
    "quantity": "quantity: ",
    "basis": "basis: ",
    "worked_date": "worked_date: ",
    "trip_destination": "trip_destination: ",
    "trip_purpose": "trip_purpose: ",
    "document_number": "document_number: ",
    "document_date_from": "document_date_from: ",
    "document_date_to": "document_date_to: ",
    "comment": "comment: ",
}

_ROUTE_ERRORS = (ApprovalRouteNotFoundError, ApprovalRouteInvalidError, ApprovalRouteAmbiguousError)
_CALENDAR_ERRORS = (ProductionCalendarNotLoadedError, ProductionCalendarGapError)
# Отказы 409. `LeaveRequestStateError` - подтип `LeaveRequestError`, поэтому ловится раньше него.
_CONFLICTS = (
    LeaveRequestStateError,
    BalanceOverrunNotConfirmedError,
    TransferDeadlineNotConfirmedError,
    *_ROUTE_ERRORS,
    *_CALENDAR_ERRORS,
)


def _input_detail(error: LeaveRequestError) -> str:
    return "; ".join(
        text if field is None else _FIELD_PREFIXES[field] + text for field, text in error.problems
    )


def _conflict_detail(error: Exception) -> str | dict[str, object]:
    if isinstance(error, BalanceOverrunNotConfirmedError):
        return BalanceOverrunWarning(
            code="balance_overrun",
            message=str(error),
            # обычная запись числа: ввод `1e1` иначе ушёл бы клиенту как `1E+1`
            requested=Decimal(format_quantity(error.requested)),
            available=Decimal(format_quantity(error.available)),
            unit=error.unit,
        ).model_dump(mode="json")
    if isinstance(error, TransferDeadlineNotConfirmedError):
        return TransferDeadlineWarning(
            code="transfer_deadline",
            message=str(error),
            last_day=error.last_day,
            requested_end=error.requested_end,
        ).model_dump(mode="json")
    if isinstance(error, _ROUTE_ERRORS):
        # Текст называет только номера вида, подразделения и маршрута - персональных данных нет.
        logger.error("Approval route is misconfigured (%s): %s", type(error).__name__, error)
        return (
            "route: Маршрут согласования для этой заявки не настроен: обратитесь к администратору"
        )
    if isinstance(error, _CALENDAR_ERRORS):
        not_loaded = isinstance(error, ProductionCalendarNotLoadedError)
        year = error.year if not_loaded else error.date.year
        state = "не загружен" if not_loaded else "загружен не полностью"
        return (
            f"Производственный календарь на {year} год {state}: дни отсутствия не посчитать. "
            "Календарь загружает HR-администратор или администратор системы"
        )
    return str(error)


@router.post(
    "",
    response_model=LeaveRequestOut,
    status_code=status.HTTP_201_CREATED,
    responses={**error_responses(400, 404), 409: {"model": LeaveSubmitConflict}},
)
async def submit_leave_request(
    payload: LeaveRequestCreate,
    session: AsyncSession = Depends(get_db_session),
    account: Account = Depends(get_current_account),
) -> LeaveRequestOut:
    try:
        created = await create_leave_request(session, payload, actor=account)
    except LeaveRequestNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except LeaveRequestPermissionError as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from exc
    except _CONFLICTS as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, _conflict_detail(exc)) from exc
    except LeaveRequestError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, _input_detail(exc)) from exc
    await session.commit()
    return await read_request(session, account, created.request.id)


@router.get("", response_model=list[LeaveRequestOut], responses=error_responses(404))
async def list_leave_requests(
    employee_id: DbId | None = Query(
        default=None,
        description=(
            "Чьи заявки. Без параметра - свои; у учётной записи без карточки сотрудника их нет, "
            "и список пуст."
        ),
    ),
    session: AsyncSession = Depends(get_db_session),
    account: Account = Depends(get_current_account),
) -> list[LeaveRequestOut]:
    if employee_id is None:
        if account.employee_id is None:
            return []
        employee_id = account.employee_id
    elif await employee_service.get_employee(session, employee_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Сотрудник не найден")
    elif not await employee_service.can_view_employee(session, account, employee_id):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "Недостаточно прав для просмотра заявок сотрудника"
        )
    return await read_requests(session, account, LeaveRequest.employee_id == employee_id)


@router.get("/{request_id}", response_model=LeaveRequestOut, responses=error_responses(404))
async def get_leave_request(
    request_id: DbId,
    session: AsyncSession = Depends(get_db_session),
    account: Account = Depends(get_current_account),
) -> LeaveRequestOut:
    request = await find_visible_request(session, account, request_id)
    if request is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, _NOT_FOUND)
    return request


@router.post(
    "/{request_id}/cancel",
    response_model=LeaveRequestOut,
    responses=error_responses(404, 409),
    description=(
        "Отменить заявку. «На согласовании» - отзыв: возвращается она же со статусом "
        "`cancelled`. Согласованная - создаётся связанная заявка на отмену "
        "(`related_kind = cancellation`), исходная до её согласования не меняется."
    ),
)
async def cancel_leave_request_endpoint(
    request_id: DbId,
    session: AsyncSession = Depends(get_db_session),
    account: Account = Depends(get_current_account),
) -> LeaveRequestOut:
    try:
        changed = await cancel_leave_request(session, request_id, actor=account)
    except (LeaveRequestNotFoundError, LeaveRequestPermissionError) as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, _NOT_FOUND) from exc
    except _CONFLICTS as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, _conflict_detail(exc)) from exc
    await session.commit()
    return await read_request(session, account, changed.id)


@router.post(
    "/{request_id}/transfer",
    response_model=LeaveRequestOut,
    status_code=status.HTTP_201_CREATED,
    responses={**error_responses(400, 404), 409: {"model": LeaveTransferConflict}},
)
async def transfer_leave_request(
    request_id: DbId,
    payload: LeaveTransferCreate,
    session: AsyncSession = Depends(get_db_session),
    account: Account = Depends(get_current_account),
) -> LeaveRequestOut:
    try:
        created = await create_transfer_request(session, request_id, payload, actor=account)
    except (LeaveRequestNotFoundError, LeaveRequestPermissionError) as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, _NOT_FOUND) from exc
    except _CONFLICTS as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, _conflict_detail(exc)) from exc
    except LeaveRequestError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, _input_detail(exc)) from exc
    await session.commit()
    return await read_request(session, account, created.request.id)


@router.post(
    "/{request_id}/approve",
    response_model=LeaveRequestOut,
    responses=error_responses(400, 404, 409),
    description=(
        "Согласовать текущий шаг. Закрыт последний - заявка согласована; у связанной (перенос, "
        "отмена) исходная заменяется в той же транзакции."
    ),
)
async def approve_leave_request_endpoint(
    request_id: DbId,
    payload: LeaveRequestApprove,
    session: AsyncSession = Depends(get_db_session),
    account: Account = Depends(get_current_account),
) -> LeaveRequestOut:
    try:
        decided = await approve_leave_request(
            session,
            request_id,
            actor=account,
            step_order=payload.step_order,
            comment=payload.comment,
        )
    except LeaveRequestNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, _NOT_FOUND) from exc
    except LeaveRequestPermissionError as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from exc
    except _CONFLICTS as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, _conflict_detail(exc)) from exc
    except LeaveRequestError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, _input_detail(exc)) from exc
    await session.commit()
    return await read_request(session, account, decided.id)


@router.post(
    "/{request_id}/reject",
    response_model=LeaveRequestOut,
    responses=error_responses(400, 404, 409),
    description="Отклонить заявку на текущем шаге; остальные шаги не выполняются.",
)
async def reject_leave_request_endpoint(
    request_id: DbId,
    payload: LeaveRequestReject,
    session: AsyncSession = Depends(get_db_session),
    account: Account = Depends(get_current_account),
) -> LeaveRequestOut:
    try:
        decided = await reject_leave_request(
            session,
            request_id,
            actor=account,
            step_order=payload.step_order,
            comment=payload.comment,
        )
    except LeaveRequestNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, _NOT_FOUND) from exc
    except LeaveRequestPermissionError as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from exc
    except _CONFLICTS as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, _conflict_detail(exc)) from exc
    except LeaveRequestError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, _input_detail(exc)) from exc
    await session.commit()
    return await read_request(session, account, decided.id)
