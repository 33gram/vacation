"""Выбор маршрута согласования и создание шагов заявки (T-M3-16, `FR-APPR-001`).

Правила записаны в `plan.md` §4 (абзац «Выбор маршрута…», v1.41) и `requirements.md` v1.50
(`FR-APPR-001`, раздел 13, п. 48 - решения заказчика от 11.12.2026):

- маршрут выбирается по убыванию конкретности ключа: (вид и подразделение) -> (только вид) ->
  (только подразделение) -> по умолчанию; подразделение сравнивается ТОЧНО, подъёма по
  `departments.parent_id` нет - маршрут департамента на его отделы не действует;
- если не подошёл ни один маршрут, отказ ГРОМКИЙ (`ApprovalRouteNotFoundError`), а не заявка без
  согласования;
- проверки формы маршрута, которых база не держит (`validate_route_roles`), делает этот модуль:
  допустимы две формы - `[manager, hr_admin]` и `[hr_admin]`.

Тексты отказов - без префикса поля: префиксы (`steps`, `route`) и коды ответов добавляет слой
эндпоинтов (`T-M3-39`, `T-M3-21`) вместе с записью в клиентском перечне префиксов - сторож
`test_field_error_prefixes_guard` требует их в обоих местах сразу.

Что НЕ делает: не пишет заявку и не вызывается эндпоинтами (создание заявки - `T-M3-05`/`T-M3-21`,
они зовут `create_approval_steps` в той же транзакции); не обрабатывает действия по шагам
(`T-M3-22`); отдельное поведение и тесты случая «заявку подаёт сам руководитель» (`FR-APPR-002`) -
`T-M3-17`; не проверяет, действует ли руководитель из `manager_id`.
"""

from __future__ import annotations

import dataclasses
import datetime
from collections.abc import Sequence

from sqlalchemy import case, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.time_utils import utcnow
from app.models.approval_route import (
    ROLE_HR_ADMIN,
    ROLE_MANAGER,
    ApprovalRoute,
    ApprovalRouteStep,
)
from app.models.approval_step import STEP_PENDING, ApprovalStep
from app.models.employee import Employee
from app.models.leave_request import LeaveRequest

# Почему применился именно этот маршрут (источник блока «Разрешение», `T-M3-39`/`T-M3-40`).
MATCH_EXACT = "exact"  # совпали вид и подразделение
MATCH_TYPE_ONLY = "type_only"  # настроен на вид, подразделение не указано
MATCH_DEPARTMENT_ONLY = "department_only"  # настроен на подразделение, вид не указан
MATCH_DEFAULT = "default"  # маршрут по умолчанию


class ApprovalRouteNotFoundError(Exception):
    """Не подошёл ни один маршрут (в том числе удалено умолчание). Подача заявки без маршрута
    не проходит: заявка не должна обойтись без согласования."""


class ApprovalRouteAmbiguousError(Exception):
    """Две строки одной ступени конкретности: повреждён ключ маршрутов. Единственность ступени
    держит `uq_approval_routes_key` (`UNIQUE ... NULLS NOT DISTINCT`, `0015`); если ограничение
    снято или обойдено, выбирать произвольную строку нельзя - отказ громкий."""


class ApprovalRouteInvalidError(ValueError):
    """Маршрут нарушает форму, которую база не держит (`validate_route_roles`)."""


class EmployeeNotFoundError(Exception):
    """У заявки нет сотрудника: шаги некому адресовать."""


@dataclasses.dataclass(frozen=True)
class ResolvedRoute:
    route_id: int
    leave_type_id: int | None
    department_id: int | None
    roles: tuple[str, ...]  # по `step_order`
    match: str


def validate_route_roles(roles: Sequence[str]) -> None:
    """Форма маршрута по ролям шагов в порядке `step_order`. Допустимы две формы -
    `[manager, hr_admin]` и `[hr_admin]` (`plan.md` §4: шаг «руководитель» один и первый, шаг HR
    один и последний; «только HR» законен, `manager` без `hr_admin` - нет). Один валидатор на
    выбор маршрута и на запись настроек (`T-M3-39`): запись не должна создать маршрут, который
    выбор отвергнет."""
    shape = tuple(roles)
    if not shape:
        raise ApprovalRouteInvalidError("маршрут без шагов")
    unknown = [role for role in shape if role not in (ROLE_MANAGER, ROLE_HR_ADMIN)]
    if unknown:
        raise ApprovalRouteInvalidError(f"неизвестная роль шага ({unknown})")
    if shape.count(ROLE_MANAGER) > 1:
        raise ApprovalRouteInvalidError("шаг «руководитель» в маршруте один")
    if shape.count(ROLE_HR_ADMIN) != 1 or shape[-1] != ROLE_HR_ADMIN:
        raise ApprovalRouteInvalidError(
            "маршрут заканчивается ровно одним шагом HR-администратора"
        )


def _match_of(route: ApprovalRoute) -> str:
    if route.leave_type_id is not None and route.department_id is not None:
        return MATCH_EXACT
    if route.leave_type_id is not None:
        return MATCH_TYPE_ONLY
    if route.department_id is not None:
        return MATCH_DEPARTMENT_ONLY
    return MATCH_DEFAULT


async def resolve_route(
    session: AsyncSession, *, leave_type_id: int, department_id: int | None
) -> ResolvedRoute:
    """Маршрут для вида отсутствия и подразделения сотрудника: один запрос по четырём ключам,
    самый конкретный первым. Подразделение сравнивается точно; сотрудник без подразделения
    (`department_id` пуст) получает только маршруты, не привязанные к подразделению."""
    rank = case(
        (
            ApprovalRoute.leave_type_id.is_not(None) & ApprovalRoute.department_id.is_not(None),
            0,
        ),
        (ApprovalRoute.leave_type_id.is_not(None), 1),
        (ApprovalRoute.department_id.is_not(None), 2),
        else_=3,
    )
    # Единственность ступени держит `uq_approval_routes_key` (`NULLS NOT DISTINCT`): на одну ступень
    # подходит не более одной строки, поэтому вторичного ключа сортировки нет. Берутся ДВЕ строки,
    # чтобы нарушение ключа было отказом, а не случайным выбором (без индекса порядок равных по
    # рангу строк определяет случай, измерено ревью PR #211).
    candidates = (
        await session.execute(
            select(ApprovalRoute, rank)
            .where(
                or_(
                    ApprovalRoute.leave_type_id.is_(None),
                    ApprovalRoute.leave_type_id == leave_type_id,
                ),
                or_(
                    ApprovalRoute.department_id.is_(None),
                    ApprovalRoute.department_id == department_id,
                ),
            )
            .order_by(rank)
            .limit(2)
        )
    ).all()
    if not candidates:
        where = "без подразделения" if department_id is None else f"подразделения {department_id}"
        raise ApprovalRouteNotFoundError(
            f"Для вида отсутствия {leave_type_id} и {where} не найден ни один маршрут "
            "согласования, в том числе маршрут по умолчанию (настройка маршрутов повреждена или "
            "маршрут по умолчанию удалён)"
        )
    if len(candidates) == 2 and candidates[0][1] == candidates[1][1]:
        raise ApprovalRouteAmbiguousError(
            f"Для вида отсутствия {leave_type_id} подходят два маршрута одной ступени "
            f"({candidates[0][0].id} и {candidates[1][0].id}): повреждён ключ маршрутов"
        )
    route = candidates[0][0]
    roles = tuple(
        (
            await session.execute(
                select(ApprovalRouteStep.role)
                .where(ApprovalRouteStep.route_id == route.id)
                .order_by(ApprovalRouteStep.step_order)
            )
        )
        .scalars()
        .all()
    )
    validate_route_roles(roles)
    return ResolvedRoute(
        route_id=route.id,
        leave_type_id=route.leave_type_id,
        department_id=route.department_id,
        roles=roles,
        match=_match_of(route),
    )


async def create_approval_steps(
    session: AsyncSession,
    leave_request: LeaveRequest,
    *,
    now: datetime.datetime | None = None,
) -> list[ApprovalStep]:
    """Создаёт ВСЕ шаги заявки сразу (в транзакции вызывающего, без commit): `step_order` подряд от
    1, `assigned_at` только у первого (момент создания), `approver_role` копируется из маршрута;
    у шага `manager` адресат - `employees.manager_id` сотрудника, на чьё отсутствие заявка, у шага
    `hr_admin` адресата нет. Шаг `manager` не создаётся, и шаг HR получает `step_order = 1` и
    `assigned_at`, в двух случаях: вершина иерархии (`manager_id` пуст) и сотрудник, уволенный к
    моменту создания шагов (`requirements.md` v1.55, раздел 13 п. 53, решение заказчика от
    22.12.2026). Второй случай на деле - заявка на отмену его согласованной заявки (`T-M3-07`):
    подачу новой от имени уволенного закрывает `create_leave_request` (`FR-EMP-004/1`). Причина:
    руководитель уволенного может быть уволен следом, вышестоящего может не быть, и шаг `manager`
    не закрыл бы никто. ГРАНИЦА: правило действует только здесь, при СОЗДАНИИ шагов; шаги,
    созданные до увольнения, не меняются (выход - отозвать заявку и создать заново). Не нашёлся
    маршрут или он испорчен - исключение, ни одной строки не записано."""
    employee = await session.get(Employee, leave_request.employee_id)
    if employee is None:
        raise EmployeeNotFoundError(f"Сотрудника {leave_request.employee_id} нет")
    route = await resolve_route(
        session,
        leave_type_id=leave_request.leave_type_id,
        department_id=employee.department_id,
    )
    moment = now if now is not None else utcnow()
    without_manager = employee.manager_id is None or employee.employment_status == "terminated"
    steps: list[ApprovalStep] = []
    for role in route.roles:
        if role == ROLE_MANAGER and without_manager:
            continue
        steps.append(
            ApprovalStep(
                leave_request_id=leave_request.id,
                step_order=len(steps) + 1,
                approver_role=role,
                approver_employee_id=employee.manager_id if role == ROLE_MANAGER else None,
                status=STEP_PENDING,
                assigned_at=moment if not steps else None,
            )
        )
    session.add_all(steps)
    await session.flush()
    return steps
