"""Выбор маршрута согласования и создание шагов заявки (T-M3-16, `FR-APPR-001`).

Критерии - `requirements.md` v1.50 (`FR-APPR-001`, раздел 13, п. 48) и `plan.md` §4 v1.41: по
случаю на каждое правило. Сид маршрута по умолчанию (миграция `0017`) в транзакции теста убирается
фикстурой: тесты сами заводят маршруты, а сид проверяет `test_approval_route_seed.py`.
"""

from __future__ import annotations

import datetime
import itertools

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.approval_route import (
    ROLE_HR_ADMIN,
    ROLE_MANAGER,
    ApprovalRoute,
    ApprovalRouteStep,
)
from app.models.approval_step import STEP_PENDING, ApprovalStep
from app.models.leave_request import PENDING, LeaveRequest
from app.models.leave_type import LeaveType
from app.modules.approvals.routing import (
    MATCH_DEFAULT,
    MATCH_DEPARTMENT_ONLY,
    MATCH_EXACT,
    MATCH_TYPE_ONLY,
    ApprovalRouteAmbiguousError,
    ApprovalRouteInvalidError,
    ApprovalRouteNotFoundError,
    EmployeeNotFoundError,
    create_approval_steps,
    resolve_route,
    validate_route_roles,
)
from tests.modules.auth.factories import make_account, make_department, make_employee

_seq = itertools.count(1)
MANAGER_THEN_HR = (ROLE_MANAGER, ROLE_HR_ADMIN)
HR_ONLY = (ROLE_HR_ADMIN,)
NOW = datetime.datetime(2026, 12, 11, 9, 0, tzinfo=datetime.UTC)


@pytest.fixture(autouse=True)
async def _without_the_seeded_default_route(db_session: AsyncSession) -> None:
    for route in (
        await db_session.execute(
            select(ApprovalRoute).where(
                ApprovalRoute.leave_type_id.is_(None), ApprovalRoute.department_id.is_(None)
            )
        )
    ).scalars():
        await db_session.execute(
            ApprovalRouteStep.__table__.delete().where(ApprovalRouteStep.route_id == route.id)
        )
        await db_session.delete(route)
    await db_session.flush()


async def _type_id(session: AsyncSession, code: str) -> int:
    return (await session.execute(select(LeaveType.id).where(LeaveType.code == code))).scalar_one()


async def _route(
    session: AsyncSession,
    *,
    leave_type_id: int | None = None,
    department_id: int | None = None,
    roles: tuple[str, ...] = MANAGER_THEN_HR,
) -> ApprovalRoute:
    route = ApprovalRoute(leave_type_id=leave_type_id, department_id=department_id)
    session.add(route)
    await session.flush()
    for order, role in enumerate(roles, start=1):
        session.add(ApprovalRouteStep(route_id=route.id, step_order=order, role=role))
    await session.flush()
    return route


async def _request(
    session: AsyncSession, *, employee_id: int, leave_type_id: int
) -> LeaveRequest:
    account = await make_account(session, login=f"routing-{next(_seq)}", role="hr_admin")
    request = LeaveRequest(
        employee_id=employee_id,
        leave_type_id=leave_type_id,
        start_date=datetime.date(2026, 7, 6),
        end_date=datetime.date(2026, 7, 19),
        quantity=14,
        status=PENDING,
        created_by_account_id=account.id,
    )
    session.add(request)
    await session.flush()
    return request


# --- выбор маршрута ---------------------------------------------------------------------------


@pytest.mark.parametrize("reverse_insertion", [False, True], ids=["specific_last", "default_last"])
@pytest.mark.parametrize(
    ("present", "expected_match"),
    [
        ({"exact", "type", "department", "default"}, MATCH_EXACT),
        ({"type", "department", "default"}, MATCH_TYPE_ONLY),
        ({"department", "default"}, MATCH_DEPARTMENT_ONLY),
        ({"default"}, MATCH_DEFAULT),
    ],
    ids=["all_four", "no_exact", "no_exact_no_type", "only_default"],
)
async def test_the_most_specific_matching_route_is_chosen(
    db_session, present: set[str], expected_match: str, reverse_insertion: bool
) -> None:
    # Все четыре пары ключей; у каждого маршрута своя форма шагов, чтобы по ролям было видно, какой
    # выбран, а порядок вставки не влияет на выбор. Посторонние ключи (другой вид, другое
    # подразделение) подходящими не считаются.
    kind = await _type_id(db_session, "annual_paid")
    other_kind = await _type_id(db_session, "unpaid")
    department = await make_department(db_session, name="Отдел А")
    other_department = await make_department(db_session, name="Отдел Б")
    keys = {
        "exact": (kind, department.id),
        "type": (kind, None),
        "department": (None, department.id),
        "default": (None, None),
    }
    order = list(keys)
    if reverse_insertion:
        order.reverse()
    routes = {}
    for name in order:
        if name in present:
            routes[name] = await _route(
                db_session, leave_type_id=keys[name][0], department_id=keys[name][1]
            )
    await _route(db_session, leave_type_id=other_kind, department_id=department.id, roles=HR_ONLY)
    await _route(db_session, leave_type_id=kind, department_id=other_department.id, roles=HR_ONLY)
    await _route(db_session, leave_type_id=other_kind, department_id=None, roles=HR_ONLY)
    await _route(db_session, leave_type_id=None, department_id=other_department.id, roles=HR_ONLY)

    resolved = await resolve_route(db_session, leave_type_id=kind, department_id=department.id)

    assert resolved.match == expected_match
    expected_name = {
        MATCH_EXACT: "exact",
        MATCH_TYPE_ONLY: "type",
        MATCH_DEPARTMENT_ONLY: "department",
        MATCH_DEFAULT: "default",
    }[expected_match]
    assert resolved.route_id == routes[expected_name].id
    assert resolved.roles == MANAGER_THEN_HR


async def test_a_child_department_does_not_inherit_the_route_of_its_parent(db_session) -> None:
    # Измеренное следствие решения заказчика: подразделение сравнивается ТОЧНО. Тест закрепляет
    # цену, чтобы следующий не «починил» её молча (`requirements.md` §13, п. 48).
    kind = await _type_id(db_session, "annual_paid")
    parent = await make_department(db_session, name="Департамент")
    child = await make_department(db_session, name="Отдел", parent_id=parent.id)
    default = await _route(db_session)
    parent_route = await _route(db_session, department_id=parent.id, roles=HR_ONLY)

    for_parent = await resolve_route(db_session, leave_type_id=kind, department_id=parent.id)
    for_child = await resolve_route(db_session, leave_type_id=kind, department_id=child.id)

    assert for_parent.route_id == parent_route.id
    assert for_child.route_id == default.id
    assert for_child.match == MATCH_DEFAULT
    assert for_child.roles == MANAGER_THEN_HR


async def test_a_child_with_its_own_route_gets_it_and_the_parent_keeps_its_own(db_session) -> None:
    kind = await _type_id(db_session, "annual_paid")
    parent = await make_department(db_session, name="Департамент")
    child = await make_department(db_session, name="Отдел", parent_id=parent.id)
    await _route(db_session)
    parent_route = await _route(db_session, department_id=parent.id)
    child_route = await _route(db_session, department_id=child.id, roles=HR_ONLY)

    for_child = await resolve_route(db_session, leave_type_id=kind, department_id=child.id)
    for_parent = await resolve_route(db_session, leave_type_id=kind, department_id=parent.id)

    assert for_child.route_id == child_route.id and for_child.roles == HR_ONLY
    assert for_parent.route_id == parent_route.id


async def test_an_employee_without_a_department_gets_only_routes_without_a_department(
    db_session,
) -> None:
    kind = await _type_id(db_session, "annual_paid")
    department = await make_department(db_session, name="Отдел")
    await _route(db_session, department_id=department.id, roles=HR_ONLY)
    by_type = await _route(db_session, leave_type_id=kind)
    await _route(db_session, roles=HR_ONLY)

    resolved = await resolve_route(db_session, leave_type_id=kind, department_id=None)

    assert resolved.route_id == by_type.id
    assert resolved.match == MATCH_TYPE_ONLY


async def test_without_a_matching_route_the_refusal_is_loud(db_session) -> None:
    # Умолчания нет (удалено): заявка не должна пройти без согласования.
    kind = await _type_id(db_session, "annual_paid")
    other_kind = await _type_id(db_session, "unpaid")
    department = await make_department(db_session, name="Отдел")
    await _route(db_session, leave_type_id=other_kind, department_id=department.id)

    with pytest.raises(ApprovalRouteNotFoundError) as excinfo:
        await resolve_route(db_session, leave_type_id=kind, department_id=department.id)

    assert "маршрут по умолчанию" in str(excinfo.value)


async def test_the_refusal_text_says_without_a_department_not_none(db_session) -> None:
    kind = await _type_id(db_session, "annual_paid")

    with pytest.raises(ApprovalRouteNotFoundError) as excinfo:
        await resolve_route(db_session, leave_type_id=kind, department_id=None)

    assert "без подразделения" in str(excinfo.value)
    assert "None" not in str(excinfo.value)


async def _drop_the_route_key(session: AsyncSession) -> None:
    # DDL PostgreSQL транзакционен: снятие ограничения откатывается вместе с транзакцией теста.
    await session.execute(
        text("ALTER TABLE approval_routes DROP CONSTRAINT uq_approval_routes_key")
    )


@pytest.mark.parametrize("rank", ["exact", "default"])
async def test_two_rows_of_one_rank_are_a_loud_refusal_not_an_arbitrary_pick(
    db_session, rank: str
) -> None:
    # Единственность ступени держит `uq_approval_routes_key`; после его снятия две строки одной
    # ступени - повреждённый ключ, и выбор отказывает, а не берёт строку с меньшим `id`.
    kind = await _type_id(db_session, "annual_paid")
    department = await make_department(db_session, name="Отдел")
    await _drop_the_route_key(db_session)
    key = (kind, department.id) if rank == "exact" else (None, None)
    await _route(db_session, leave_type_id=key[0], department_id=key[1])
    await _route(db_session, leave_type_id=key[0], department_id=key[1], roles=HR_ONLY)

    with pytest.raises(ApprovalRouteAmbiguousError) as excinfo:
        await resolve_route(db_session, leave_type_id=kind, department_id=department.id)

    assert "повреждён ключ" in str(excinfo.value)


async def test_a_duplicate_of_a_lower_rank_does_not_disturb_a_more_specific_route(
    db_session,
) -> None:
    # Дубль на нижней ступени виден только тому, чей выбор до неё доходит: ступени сравниваются
    # у двух лучших строк. Граница названа в `plan.md` §4 v1.42, а не скрыта.
    kind = await _type_id(db_session, "annual_paid")
    department = await make_department(db_session, name="Отдел")
    await _drop_the_route_key(db_session)
    exact = await _route(db_session, leave_type_id=kind, department_id=department.id)
    await _route(db_session)
    await _route(db_session, roles=HR_ONLY)

    resolved = await resolve_route(db_session, leave_type_id=kind, department_id=department.id)

    assert resolved.route_id == exact.id


# --- проверки формы маршрута, которых база не держит ----------------------------------------


@pytest.mark.parametrize("roles", [MANAGER_THEN_HR, HR_ONLY], ids=["manager_hr", "hr_only"])
def test_the_two_legal_shapes_are_accepted(roles: tuple[str, ...]) -> None:
    validate_route_roles(roles)  # «только HR» законен


@pytest.mark.parametrize(
    ("roles", "fragment"),
    [
        ((), "без шагов"),
        ((ROLE_MANAGER,), "заканчивается"),
        ((ROLE_HR_ADMIN, ROLE_MANAGER), "заканчивается"),
        ((ROLE_MANAGER, ROLE_MANAGER, ROLE_HR_ADMIN), "один"),
        ((ROLE_HR_ADMIN, ROLE_HR_ADMIN), "заканчивается"),
        ((ROLE_MANAGER, ROLE_HR_ADMIN, ROLE_HR_ADMIN), "заканчивается"),
        (("director", ROLE_HR_ADMIN), "неизвестная"),
    ],
    ids=[
        "empty",
        "manager_only",
        "hr_before_manager",
        "two_managers",
        "two_hr",
        "manager_two_hr",
        "unknown_role",
    ],
)
def test_every_illegal_shape_is_rejected(
    roles: tuple[str, ...], fragment: str
) -> None:
    with pytest.raises(ApprovalRouteInvalidError) as excinfo:
        validate_route_roles(roles)

    assert fragment in str(excinfo.value)


@pytest.mark.parametrize(
    "roles",
    [(), (ROLE_MANAGER,), (ROLE_HR_ADMIN, ROLE_MANAGER)],
    ids=["no_steps", "manager_without_hr", "hr_before_manager"],
)
async def test_a_broken_route_in_the_database_is_refused_not_skipped(
    db_session, roles: tuple[str, ...]
) -> None:
    # База такие маршруты принимает (границы `T-M3-04`); выбор отвергает громко и НЕ откатывается
    # молча к менее конкретному маршруту: испорченная настройка - ошибка, а не повод её обойти.
    kind = await _type_id(db_session, "annual_paid")
    department = await make_department(db_session, name="Отдел")
    await _route(db_session)  # здоровое умолчание
    await _route(db_session, leave_type_id=kind, department_id=department.id, roles=roles)

    with pytest.raises(ApprovalRouteInvalidError):
        await resolve_route(db_session, leave_type_id=kind, department_id=department.id)


# --- создание шагов заявки ------------------------------------------------------------------


async def _steps(session: AsyncSession, request_id: int) -> list[ApprovalStep]:
    return list(
        (
            await session.execute(
                select(ApprovalStep)
                .where(ApprovalStep.leave_request_id == request_id)
                .order_by(ApprovalStep.step_order)
            )
        ).scalars()
    )


async def _employee_with_manager(session: AsyncSession, *, department_id: int | None = None):
    n = next(_seq)
    manager = await make_employee(session, email=f"routing-boss-{n}@company.local")
    employee = await make_employee(
        session,
        email=f"routing-emp-{n}@company.local",
        department_id=department_id,
        manager_id=manager.id,
    )
    return employee, manager


async def test_the_steps_are_created_all_at_once_numbered_from_one_and_only_the_first_is_current(
    db_session,
) -> None:
    kind = await _type_id(db_session, "annual_paid")
    await _route(db_session)
    employee, manager = await _employee_with_manager(db_session)
    request = await _request(db_session, employee_id=employee.id, leave_type_id=kind)

    created = await create_approval_steps(db_session, request, now=NOW)
    steps = await _steps(db_session, request.id)

    assert [s.id for s in created] == [s.id for s in steps]
    assert [(s.step_order, s.approver_role) for s in steps] == [
        (1, ROLE_MANAGER),
        (2, ROLE_HR_ADMIN),
    ]
    assert steps[0].approver_employee_id == manager.id  # адресат - непосредственный руководитель
    assert steps[1].approver_employee_id is None  # адресована роль
    assert steps[0].assigned_at == NOW  # первый шаг стал текущим
    assert steps[1].assigned_at is None  # шаг HR ждёт очереди
    assert {s.status for s in steps} == {STEP_PENDING}
    assert all(s.acted_at is None and s.acted_by_account_id is None for s in steps)


async def test_at_the_top_of_the_hierarchy_the_manager_step_is_not_created(db_session) -> None:
    # Вершина иерархии (`FR-EMP-001/2`): руководителя нет, шаг HR - первый и единственный.
    kind = await _type_id(db_session, "annual_paid")
    await _route(db_session)
    top = await make_employee(db_session, email=f"routing-top-{next(_seq)}@company.local")
    request = await _request(db_session, employee_id=top.id, leave_type_id=kind)

    await create_approval_steps(db_session, request, now=NOW)
    steps = await _steps(db_session, request.id)

    assert [(s.step_order, s.approver_role) for s in steps] == [(1, ROLE_HR_ADMIN)]
    assert steps[0].approver_employee_id is None
    assert steps[0].assigned_at == NOW  # единственный шаг сразу текущий


async def test_an_hr_only_route_gives_one_current_hr_step_even_with_a_manager(db_session) -> None:
    kind = await _type_id(db_session, "annual_paid")
    await _route(db_session, leave_type_id=kind, roles=HR_ONLY)
    employee, _ = await _employee_with_manager(db_session)
    request = await _request(db_session, employee_id=employee.id, leave_type_id=kind)

    await create_approval_steps(db_session, request, now=NOW)
    steps = await _steps(db_session, request.id)

    assert [(s.step_order, s.approver_role, s.assigned_at) for s in steps] == [
        (1, ROLE_HR_ADMIN, NOW)
    ]
    assert steps[0].approver_employee_id is None


async def test_the_route_is_chosen_by_the_kind_and_the_department_of_the_employee(
    db_session,
) -> None:
    kind = await _type_id(db_session, "annual_paid")
    other_kind = await _type_id(db_session, "unpaid")
    department = await make_department(db_session, name="Отдел")
    await _route(db_session)
    await _route(db_session, leave_type_id=kind, department_id=department.id, roles=HR_ONLY)
    employee, _ = await _employee_with_manager(db_session, department_id=department.id)

    specific = await _request(db_session, employee_id=employee.id, leave_type_id=kind)
    other = await _request(db_session, employee_id=employee.id, leave_type_id=other_kind)
    await create_approval_steps(db_session, specific, now=NOW)
    await create_approval_steps(db_session, other, now=NOW)

    assert [s.approver_role for s in await _steps(db_session, specific.id)] == [ROLE_HR_ADMIN]
    assert [s.approver_role for s in await _steps(db_session, other.id)] == [
        ROLE_MANAGER,
        ROLE_HR_ADMIN,
    ]


async def test_the_addressee_is_the_manager_of_the_requests_employee_not_of_its_author(
    db_session,
) -> None:
    # Заявку может подать за сотрудника руководитель или HR: адресат шага - руководитель того, на
    # чьё отсутствие заявка (`employee_id`), а не автора (`created_by_account_id`).
    kind = await _type_id(db_session, "annual_paid")
    await _route(db_session)
    employee, manager = await _employee_with_manager(db_session)
    outsider = await make_employee(db_session, email=f"routing-out-{next(_seq)}@company.local")
    request = await _request(db_session, employee_id=employee.id, leave_type_id=kind)
    request.created_by_account_id = (
        await make_account(db_session, employee_id=outsider.id, role="employee")
    ).id
    await db_session.flush()

    await create_approval_steps(db_session, request, now=NOW)
    steps = await _steps(db_session, request.id)

    assert steps[0].approver_employee_id == manager.id


async def test_a_broken_route_at_the_entry_point_writes_no_step_and_is_not_replaced(
    db_session,
) -> None:
    # Обещание «громкий отказ, ни одной строки» держится на точке входа, которую зовут писатели
    # заявки, а не только в `resolve_route`: испорченная настройка (`[manager]` без HR) не
    # заменяется здоровым маршрутом по умолчанию.
    kind = await _type_id(db_session, "annual_paid")
    department = await make_department(db_session, name="Отдел")
    await _route(db_session)  # здоровое умолчание
    await _route(
        db_session, leave_type_id=kind, department_id=department.id, roles=(ROLE_MANAGER,)
    )
    employee, _ = await _employee_with_manager(db_session, department_id=department.id)
    request = await _request(db_session, employee_id=employee.id, leave_type_id=kind)

    with pytest.raises(ApprovalRouteInvalidError):
        await create_approval_steps(db_session, request, now=NOW)

    count = await db_session.scalar(select(func.count()).select_from(ApprovalStep))
    assert count == 0


async def test_without_a_route_no_step_is_written(db_session) -> None:
    kind = await _type_id(db_session, "annual_paid")
    employee, _ = await _employee_with_manager(db_session)
    request = await _request(db_session, employee_id=employee.id, leave_type_id=kind)

    with pytest.raises(ApprovalRouteNotFoundError):
        await create_approval_steps(db_session, request, now=NOW)

    count = await db_session.scalar(select(func.count()).select_from(ApprovalStep))
    assert count == 0


async def test_a_request_of_an_unknown_employee_is_refused(db_session) -> None:
    kind = await _type_id(db_session, "annual_paid")
    await _route(db_session)
    ghost = LeaveRequest(employee_id=987654321, leave_type_id=kind)

    with pytest.raises(EmployeeNotFoundError):
        await create_approval_steps(db_session, ghost, now=NOW)


async def test_the_moment_defaults_to_the_current_time(db_session) -> None:
    kind = await _type_id(db_session, "annual_paid")
    await _route(db_session)
    employee, _ = await _employee_with_manager(db_session)
    request = await _request(db_session, employee_id=employee.id, leave_type_id=kind)
    before = datetime.datetime.now(datetime.UTC)

    await create_approval_steps(db_session, request)
    steps = await _steps(db_session, request.id)

    assert steps[0].assigned_at is not None and steps[0].assigned_at >= before
    assert steps[1].assigned_at is None
