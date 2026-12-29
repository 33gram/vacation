"""Эндпоинты остатка отпуска (T-M2-11): `GET`/`POST /api/employees/{id}/balances*`.

Расчёта остатка в слое API нет: остаток, остаток на дату, сумму по годам, границы
рабочего года и ленивое начисление дают функции модуля `balances`. Здесь только
доступ, сбор ответа и подстановка имени автора по `actor_account_id`.

ДОСТУП (матрица раздела 7 требований; расхождений с правилом карточки нет):
просмотр - `employee_service.can_view_employee` (своя карточка по связи
`accounts.employee_id`, не по роли; руководитель - своя команда по цепочке
подчинения; `hr_admin`/`system_admin`/`accountant` - все); корректировка -
только `hr_admin` (`FR-BAL-004` называет HR-администратора; `accountant` читает, но не
правит; `system_admin` права на корректировку остатка не получает - ВЫБРАНО).

ЧТЕНИЕ ПИШЕТ (`T-M2-19`): `GET` начисляет лениво и коммитит; повтор запроса ничего не
пишет, поэтому безопасен. Начисление всегда идёт до сегодняшней даты (и не дальше даты
увольнения), а `as_of` - только фильтр показа: смотреть историю на дату - не повод менять
журнал задним числом; запрос на будущую дату НЕ пишет вперёд: он показывает ПРОГНОЗ
(`T-M2-33`, `FR-BAL-002/2`) - записанное плюс начисление без записи (`forecast_accrual`,
то же ленивое начисление в режиме `write=False`: формулы шагов те же), с признаком
`is_forecast`. Сборка суммы по видам и годам ниже - своя, в этом слое; покрыта тестами эндпоинта.

ПОРЯДОК 404/403: в `GET` сначала 404, потом 403 (как у `GET /api/employees/{id}`); в
`POST` роль проверяет зависимость FastAPI ДО тела обработчика, поэтому там 403 раньше
404. Выравнивать значило бы тащить проверку роли в тело - не делаем.
"""

from __future__ import annotations

import datetime
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_db_session
from app.models.account import Account
from app.models.leave_type import LeaveType
from app.modules.auth.hr_authority import (
    HR_ADMIN,
    SYSTEM_ADMIN,
    may_edit_balance,
    who_edits_balance,
)
from app.modules.auth.rbac import get_current_account, require_roles
from app.modules.auth.repository import SYSTEM_AUTHOR_LABEL, get_author_display_names
from app.modules.balances.accrual import add_years, working_year_containing
from app.modules.balances.service import (
    FORECAST_HORIZON_YEARS,
    MAIN_LEAVE_TYPE_CODE,
    BalanceEntryError,
    accrue_before_read,
    adjust_balance,
    count_entries_after_date,
    forecast_accrual,
    get_accrual_years,
    get_display_balances,
    get_working_year,
    has_termination_closeout,
    list_entries,
    list_leave_type_ids_with_events,
)
from app.modules.business_rules.business_day import business_today, business_zone
from app.modules.employees import employee_service
from app.modules.requests.after_termination import absences_after_termination
from app.modules.requests.reservation import reserved_quantity
from app.schemas.balance import (
    AccrualYearOut,
    BalanceAdjustOut,
    BalanceAdjustRequest,
    BalanceEntryOut,
    EmployeeBalancesOut,
    LeaveTypeBalanceOut,
)
from app.schemas.errors import AUTH_RESPONSES, error_responses
from app.schemas.types import DbId

router = APIRouter(
    prefix="/api/employees/{employee_id}/balances", tags=["balances"], responses=AUTH_RESPONSES
)

# Роли, у которых право бывает; чей остаток - решает `may_edit_balance` (`FR-BAL-004/3`).
_require_balance_editor = require_roles(HR_ADMIN, SYSTEM_ADMIN)

@router.get("", response_model=EmployeeBalancesOut, responses=error_responses(400, 404))
async def get_employee_balances(
    employee_id: DbId,
    as_of: datetime.date | None = Query(
        default=None,
        description=(
            "Дата показа остатка (BR-8); по умолчанию бизнес-день (NFR-LOC-002). Журнал по ней не "
            "меняется, начисление идёт до бизнес-дня. Дата позже бизнес-дня - ПРОГНОЗ "
            "(FR-BAL-002/2, is_forecast=true): записанное, где согласованные отпуска уже списаны, "
            "плюс начисление без записи; дни заявок на согласовании в числах не вычтены, а "
            "показаны отдельно (reserved_by_requests), "
            "запланированные отпуска не учтены; дальше пяти лет вперёд - отказ 400. У уволенного "
            "дата позже даты увольнения читается как дата увольнения (FR-EMP-004/8, "
            "capped_at_termination=true)."
        ),
    ),
    session: AsyncSession = Depends(get_db_session),
    account: Account = Depends(get_current_account),
) -> EmployeeBalancesOut:
    employee = await employee_service.get_employee(session, employee_id)
    if employee is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Сотрудник не найден")
    if not await employee_service.can_view_employee(session, account, employee_id):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "Недостаточно прав для просмотра остатка сотрудника"
        )
    # Пояс читается ОДИН раз и идёт и в «сегодня», и в барьер начисления (PR #198).
    zone = await business_zone(session)
    today = await business_today(session, zone=zone)
    requested = as_of or today
    # Состояние уволенного заморожено на дате увольнения (`FR-EMP-004/8`): ограничение ДО
    # признака прогноза и предела горизонта - они считаются по дате, на которую дан ответ. Дата
    # увольнения позже бизнес-дня остаётся прогнозом и перестаёт им быть, когда наступит.
    # ГРАНИЦА: событие с `entry_date` позже даты увольнения в замороженное состояние не входит
    # (раздел 13 п. 44). Корректировку с такой датой `adjust_balance` отклоняет (`FR-BAL-004/2`,
    # п. 45), начисление и отметка не идут дальше даты увольнения. Через API такие события
    # всё же появляются: увольнение задним числом оставляет позади себя начальный остаток,
    # корректировки и шаги начисления, а смена даты приёма переносит начальный остаток его же
    # днём (`FR-BAL-003/3`). О них, кроме шагов начисления, предупреждает `FR-EMP-004/11`.
    # «Уволенный» здесь - сотрудник с `termination_date`, как у начисления: дату и
    # статус «уволен» ставит одна операция, `deactivate_employee`, и расхождения через API нет
    # (граница: между ними нет `CHECK`, прямая правка базы может его создать).
    termination = employee.termination_date
    capped = termination is not None and requested > termination
    on_date = termination if capped else requested
    is_forecast = on_date > today
    # Предел горизонта проверяется ДО любой записи: отказ ничего не пишет (`FR-BAL-002/2`).
    if is_forecast and on_date > add_years(today, FORECAST_HORIZON_YEARS):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"as_of: Прогноз считается не дальше чем на {FORECAST_HORIZON_YEARS} лет вперёд.",
        )
    # Ленивое начисление перед чтением (T-M2-19) ВСЕГДА до сегодняшнего дня (и не дальше
    # даты увольнения - это решает модуль): запрос на прошлую дату журнал задним числом
    # не меняет, запрос на будущую - не пишет вперёд (прогноз ниже считается без записи).
    # Отказ начисления не перехватывается: устаревшее число молча не отдаётся.
    await accrue_before_read(session, employee_id=employee_id, as_of=today, zone=zone)
    await session.commit()
    # Прогноз - ТОЛЬКО начисление сверх записанного, по основному виду; журнал не меняется.
    forecast_by_year = (
        (await forecast_accrual(session, employee_id=employee_id, as_of=on_date, zone=zone)).accrued
        if is_forecast
        else {}
    )

    # Набор видов (FR-BAL-002: «по каждому применимому виду оплачиваемого отпуска») -
    # ВЫБРАНО (требования v1.26, раздел 13 п. 32): виды с признаком «по виду ведётся
    # остаток» (`balance_tracked`) и активные, ПЛЮС любой вид, по которому у сотрудника
    # уже есть события журнала: деактивация вида или снятие с него признака не должны
    # прятать записанную историю. Нулевая строка у вида с признаком осмысленна («у вас
    # пока ноль», в том числе накопленной компенсации по отгулу) - в отличие от прежней
    # «Командировка: 0»; вид без признака нулём не показывается. Начисления по отгулу
    # эта выборка не заводит (`FR-DAYOFF-001`, M3).
    with_events = await list_leave_type_ids_with_events(session, employee_id)
    leave_types = (
        (
            await session.execute(
                select(LeaveType)
                .where(
                    or_(
                        and_(LeaveType.balance_tracked.is_(True), LeaveType.is_active.is_(True)),
                        LeaveType.id.in_(with_events),
                    )
                )
                .order_by(LeaveType.id)
            )
        )
        .scalars()
        .all()
    )

    # Резерв читается РАНЬШЕ остатка: замка здесь нет, и согласование может пройти между чтениями.
    # Тогда дни на мгновение видны и в резерве, и в списании; при обратном порядке их не было бы
    # нигде, и ответ показал бы их свободными (ревью PR #221; `plan.md` §4, «Списание и возврат
    # дней», (9)).
    reserved = {
        leave_type.id: await reserved_quantity(session, employee_id, leave_type.id)
        for leave_type in leave_types
    }

    # Рабочий год даты от вида отпуска не зависит. Чистая функция, а не
    # `get_working_year`: сотрудник уже загружен, лишний запрос не нужен (в `POST` берётся
    # `get_working_year`, она оборачивает эту же функцию).
    if employee.hire_date <= on_date:
        year_start, year_end = working_year_containing(employee.hire_date, on_date)
    else:
        year_start = year_end = None

    histories = {
        # Начисления - в `accrual_years`, свёрнутыми (T-M2-30), в историю не входят.
        leave_type.id: await list_entries(
            session, employee_id, leave_type.id, as_of=on_date, include_accruals=False
        )
        for leave_type in leave_types
    }
    author_ids = {
        e.actor_account_id
        for entries in histories.values()
        for e in entries
        if e.actor_account_id is not None
    }
    names = await get_author_display_names(session, author_ids)

    out: list[LeaveTypeBalanceOut] = []
    for leave_type in leave_types:
        # `None` - числа ЗАПИСАНЫ: дата не позже бизнес-дня либо по виду начисления нет (оно есть
        # только у основного вида), и вперёд по нему ничего не считалось (PR #201 check, П-1).
        added: Decimal | None = None
        forecast: dict[datetime.date, Decimal] = {}
        # Прогноз есть только у основного вида: это выбор показа; кому начислять, решает
        # `_require_main_leave_type` в сервисе, здесь второго решения нет.
        if is_forecast and leave_type.code == MAIN_LEAVE_TYPE_CODE:
            forecast = forecast_by_year
            added = sum(forecast.values(), Decimal(0))
        # Минус одних рабочих лет вычтен из других (`FR-BAL-002/3`); `total` от этого не меняется.
        shown = await get_display_balances(
            session,
            employee_id,
            leave_type.id,
            current_year_start=year_start,
            as_of=on_date,
            forecast=forecast,
        )
        out.append(
            LeaveTypeBalanceOut(
                leave_type_id=leave_type.id,
                code=leave_type.code,
                name=leave_type.name,
                unit=leave_type.unit,
                working_year_start=year_start,
                working_year_end=year_end,
                balance=shown.by_year.get(year_start, Decimal(0)) if year_start else Decimal(0),
                total_balance=shown.total,
                netted_between_years=shown.netted,
                forecast_accrual=added,
                reserved_by_requests=reserved[leave_type.id],
                history=[
                    BalanceEntryOut(
                        id=e.id,
                        entry_type=e.entry_type,
                        quantity=e.quantity,
                        entry_date=e.entry_date,
                        working_year_start=e.working_year_start,
                        working_year_end=e.working_year_end,
                        reason=e.reason,
                        # Только подпись: идентификатор аккаунта наружу не отдаётся.
                        actor_name=SYSTEM_AUTHOR_LABEL
                        if e.actor_account_id is None
                        else names.get(e.actor_account_id, SYSTEM_AUTHOR_LABEL),
                    )
                    for e in histories[leave_type.id]
                ],
                accrual_years=[
                    AccrualYearOut(
                        working_year_start=y.working_year_start,
                        working_year_end=y.working_year_end,
                        accrued=y.accrued,
                        last_accrual_date=y.last_accrual_date,
                    )
                    for y in await get_accrual_years(
                        session, employee_id, leave_type.id, as_of=on_date
                    )
                ],
            )
        )
    return EmployeeBalancesOut(
        employee_id=employee_id,
        as_of=on_date,
        today=today,
        is_forecast=is_forecast,
        termination_date=termination,
        capped_at_termination=capped,
        has_termination_closeout=await has_termination_closeout(session, employee_id),
        events_after_termination=(
            await count_entries_after_date(session, employee_id, termination)
            if termination is not None
            else 0
        ),
        absences_after_termination=(
            await absences_after_termination(session, employee_id, termination)
            if termination is not None
            else []
        ),
        balances=out,
    )


@router.post(
    "/adjust",
    response_model=BalanceAdjustOut,
    responses=error_responses(400, 404),
)
async def adjust_employee_balance(
    employee_id: DbId,
    payload: BalanceAdjustRequest,
    session: AsyncSession = Depends(get_db_session),
    account: Account = Depends(_require_balance_editor),
) -> BalanceAdjustOut:
    employee = await employee_service.get_employee(session, employee_id)
    if employee is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Сотрудник не найден")
    # До любой записи, в том числе до начисления перед чтением (раздел 13 п. 90).
    if not await may_edit_balance(session, account, employee_id):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "Править остаток этого сотрудника вы не вправе. Это делает "
            f"{who_edits_balance(account, employee_id)}.",
        )
    if await session.get(LeaveType, payload.leave_type_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Вид отпуска не найден")
    zone = await business_zone(session)
    today = await business_today(session, zone=zone)
    # Дата по умолчанию (`FR-BAL-004/2`, п. 45): бизнес-день, а у сотрудника с датой увольнения,
    # не позже бизнес-дня, - дата увольнения (позже неё `adjust_balance` отклонил бы).
    termination = employee.termination_date
    default_date = min(today, termination) if termination is not None else today
    entry_date = payload.entry_date or default_date
    # Не в будущем: корректировка фиксирует уже случившееся. Проверка здесь, а не в схеме:
    # бизнес-день зависит от параметра в базе (`NFR-LOC-002`), а валидатор схемы синхронный и
    # сессии не имеет (T-M2-34, Ф-4). Префикс `entry_date:` - машиночитаемый (`CLAUDE.md`
    # «Соглашения»); код отказа 400, а не 422: бизнес-правило, не форма запроса.
    if entry_date > today:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "entry_date: Дата корректировки не может быть в будущем."
        )
    try:
        # Корректировка возвращает новый остаток - это чтение, по которому принимается
        # решение, поэтому начисление идёт и перед ней (T-M2-19).
        await accrue_before_read(session, employee_id=employee_id, as_of=today, zone=zone)
        year_start, year_end = await get_working_year(session, employee_id, entry_date)
        balance = await adjust_balance(
            session,
            employee_id=employee_id,
            leave_type_id=payload.leave_type_id,
            working_year_start=year_start,
            working_year_end=year_end,
            quantity=payload.quantity,
            reason=payload.reason,
            actor_account_id=account.id,
            entry_date=entry_date,
        )
    except BalanceEntryError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    await session.commit()
    return BalanceAdjustOut(
        leave_type_id=payload.leave_type_id,
        working_year_start=year_start,
        working_year_end=year_end,
        balance=balance,
    )
