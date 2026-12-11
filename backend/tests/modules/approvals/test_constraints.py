"""Ограничения таблиц согласования на уровне БД (T-M3-04, `plan.md` §4, абзац «Согласование»).

Вставка идёт СЫРЫМ SQL, в обход ORM и сервисов (их ещё нет: маршрутизацию пишет `T-M3-16`,
согласование - `T-M3-22`, делегирование - `T-M3-18`): проверяется CHECK/UNIQUE/FK базы. У каждого
отказа проверяется ИМЯ ограничения; у каждого ограничения есть парная ЗАКОННАЯ вставка (ложные
отказы проверены отдельно: шаг без причины при `approved`, делегирование на один день, маршрут по
виду без подразделения и наоборот, шаг HR без адресата, ещё не ставший текущим шаг).
"""

from __future__ import annotations

import dataclasses
import datetime
import itertools

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from tests.modules.auth.factories import make_account, make_department, make_employee

_seq = itertools.count(1)


@pytest.fixture(autouse=True)
async def _without_the_seeded_default_route(db_session) -> None:
    """Миграция `0017` сеет маршрут по умолчанию (`T-M3-16`); тесты ограничений сами заводят ключи,
    в том числе (`NULL`, `NULL`), поэтому в транзакции теста (она откатывается) сид убирается."""
    await db_session.execute(
        text(
            "DELETE FROM approval_route_steps WHERE route_id IN "
            "(SELECT id FROM approval_routes WHERE leave_type_id IS NULL AND department_id IS NULL)"
        )
    )
    await db_session.execute(
        text("DELETE FROM approval_routes WHERE leave_type_id IS NULL AND department_id IS NULL")
    )
START = datetime.date(2026, 7, 6)
END = datetime.date(2026, 7, 19)
ASSIGNED = datetime.datetime(2026, 7, 6, 9, 0, tzinfo=datetime.UTC)
ACTED = datetime.datetime(2026, 7, 7, 9, 0, tzinfo=datetime.UTC)


@dataclasses.dataclass(frozen=True)
class Context:
    employee_id: int
    other_employee_id: int
    account_id: int
    leave_type_id: int
    other_leave_type_id: int
    department_id: int
    request_id: int


async def _context(db_session) -> Context:
    n = next(_seq)
    employee = await make_employee(db_session, email=f"appr-{n}@company.local")
    other = await make_employee(db_session, email=f"appr-other-{n}@company.local")
    account = await make_account(db_session, login=f"appr-hr-{n}", role="hr_admin")
    department = await make_department(db_session, name=f"Отдел согласования {n}")
    ids = {
        row.code: row.id
        for row in await db_session.execute(text("SELECT id, code FROM leave_types"))
    }
    request_id = (
        await db_session.execute(
            text(
                "INSERT INTO leave_requests (employee_id, leave_type_id, start_date, end_date, "
                "quantity, status, created_by_account_id) "
                "VALUES (:e, :t, :s, :f, 14, 'pending', :a) RETURNING id"
            ),
            {"e": employee.id, "t": ids["annual_paid"], "s": START, "f": END, "a": account.id},
        )
    ).scalar_one()
    return Context(
        employee.id,
        other.id,
        account.id,
        ids["annual_paid"],
        ids["unpaid"],
        department.id,
        request_id,
    )


async def _rejected(db_session, statement: str, params: dict[str, object]) -> str:
    """Текст отказа базы; попытка идёт в SAVEPOINT, чтобы транзакция теста пережила отказ."""
    with pytest.raises(IntegrityError) as excinfo:
        async with db_session.begin_nested():
            await db_session.execute(text(statement), params)
    return str(excinfo.value)


async def _insert(db_session, statement: str, params: dict[str, object]) -> int:
    return (await db_session.execute(text(statement + " RETURNING id"), params)).scalar_one()


# --- approval_routes -----------------------------------------------------------------------

_ROUTE = "INSERT INTO approval_routes (leave_type_id, department_id) VALUES (:t, :d)"


async def test_the_second_default_route_is_rejected_because_nulls_are_not_distinct(
    db_session,
) -> None:
    # Без `NULLS NOT DISTINCT` два маршрута (`NULL`, `NULL`) прошли бы молча.
    await _insert(db_session, _ROUTE, {"t": None, "d": None})

    message = await _rejected(db_session, _ROUTE + " RETURNING id", {"t": None, "d": None})

    assert "uq_approval_routes_key" in message


async def test_routes_by_type_only_and_by_department_only_may_coexist_with_the_default(
    db_session,
) -> None:
    # Ложные отказы: маршрут по виду без подразделения и наоборот - разные ключи.
    ctx = await _context(db_session)

    for key in (
        {"t": None, "d": None},
        {"t": ctx.leave_type_id, "d": None},
        {"t": None, "d": ctx.department_id},
        {"t": ctx.leave_type_id, "d": ctx.department_id},
        {"t": ctx.other_leave_type_id, "d": None},
    ):
        await _insert(db_session, _ROUTE, key)


@pytest.mark.parametrize("key", ["type_only", "department_only", "both"])
async def test_a_repeated_route_key_is_rejected_in_every_form(db_session, key: str) -> None:
    ctx = await _context(db_session)
    params = {
        "type_only": {"t": ctx.leave_type_id, "d": None},
        "department_only": {"t": None, "d": ctx.department_id},
        "both": {"t": ctx.leave_type_id, "d": ctx.department_id},
    }[key]
    await _insert(db_session, _ROUTE, params)

    message = await _rejected(db_session, _ROUTE + " RETURNING id", params)

    assert "uq_approval_routes_key" in message


@pytest.mark.parametrize(
    ("params", "constraint"),
    [
        ({"t": 987654321, "d": None}, "approval_routes_leave_type_id_fkey"),
        ({"t": None, "d": 987654321}, "approval_routes_department_id_fkey"),
    ],
)
async def test_a_route_refers_to_existing_rows(db_session, params, constraint: str) -> None:
    message = await _rejected(db_session, _ROUTE + " RETURNING id", params)

    assert constraint in message


# --- approval_route_steps ------------------------------------------------------------------

_ROUTE_STEP = (
    "INSERT INTO approval_route_steps (route_id, step_order, role) VALUES (:r, :o, :role)"
)


async def _route(db_session) -> int:
    return await _insert(db_session, _ROUTE, {"t": None, "d": None})


@pytest.mark.parametrize("order", [0, -1])
async def test_a_route_step_order_must_be_positive(db_session, order: int) -> None:
    route_id = await _route(db_session)

    message = await _rejected(
        db_session, _ROUTE_STEP, {"r": route_id, "o": order, "role": "manager"}
    )
    await _insert(db_session, _ROUTE_STEP, {"r": route_id, "o": 1, "role": "manager"})  # законно

    assert "ck_approval_route_steps_order" in message


@pytest.mark.parametrize("role", ["ceo", "employee", ""])
async def test_a_route_step_role_outside_the_set_is_rejected(db_session, role: str) -> None:
    route_id = await _route(db_session)

    message = await _rejected(db_session, _ROUTE_STEP, {"r": route_id, "o": 1, "role": role})

    assert "ck_approval_route_steps_role" in message


async def test_a_route_step_position_is_unique_within_a_route_not_across_routes(
    db_session,
) -> None:
    ctx = await _context(db_session)
    first = await _route(db_session)
    second = await _insert(db_session, _ROUTE, {"t": ctx.leave_type_id, "d": None})
    await _insert(db_session, _ROUTE_STEP, {"r": first, "o": 1, "role": "manager"})

    message = await _rejected(
        db_session, _ROUTE_STEP + " RETURNING id", {"r": first, "o": 1, "role": "hr_admin"}
    )
    # тот же порядок в другом маршруте - законно
    await _insert(db_session, _ROUTE_STEP, {"r": second, "o": 1, "role": "manager"})

    assert "uq_approval_route_steps_order" in message


async def test_deleting_a_route_deletes_its_steps(db_session) -> None:
    route_id = await _route(db_session)
    await _insert(db_session, _ROUTE_STEP, {"r": route_id, "o": 1, "role": "manager"})
    await _insert(db_session, _ROUTE_STEP, {"r": route_id, "o": 2, "role": "hr_admin"})

    await db_session.execute(text("DELETE FROM approval_routes WHERE id = :r"), {"r": route_id})

    left = await db_session.scalar(
        text("SELECT count(*) FROM approval_route_steps WHERE route_id = :r"), {"r": route_id}
    )
    assert left == 0


async def test_a_route_step_refers_to_an_existing_route(db_session) -> None:
    message = await _rejected(
        db_session, _ROUTE_STEP + " RETURNING id", {"r": 987654321, "o": 1, "role": "manager"}
    )

    assert "approval_route_steps_route_id_fkey" in message


# --- approval_steps --------------------------------------------------------------------------

_STEP_COLUMNS = (
    "leave_request_id",
    "step_order",
    "approver_role",
    "approver_employee_id",
    "status",
    "assigned_at",
    "acted_at",
    "acted_by_account_id",
    "comment",
)
_STEP = (
    f"INSERT INTO approval_steps ({', '.join(_STEP_COLUMNS)}) "
    f"VALUES ({', '.join(':' + c for c in _STEP_COLUMNS)})"
)


def _step(ctx: Context, **overrides: object) -> dict[str, object]:
    """Допустимый ТЕКУЩИЙ ожидающий шаг руководителя; тест меняет то, что проверяет."""
    row: dict[str, object] = {
        "leave_request_id": ctx.request_id,
        "step_order": 1,
        "approver_role": "manager",
        "approver_employee_id": ctx.other_employee_id,
        "status": "pending",
        "assigned_at": ASSIGNED,
        "acted_at": None,
        "acted_by_account_id": None,
        "comment": None,
    }
    row.update(overrides)
    return row


def _hr(ctx: Context, **overrides: object) -> dict[str, object]:
    """Шаг HR: адресована роль, адресата нет."""
    return _step(ctx, **({"approver_role": "hr_admin", "approver_employee_id": None} | overrides))


def _closed(ctx: Context, status: str = "approved", **overrides: object) -> dict[str, object]:
    """Закрытый шаг: действие записано (кто и когда), статус не `pending`."""
    closed: dict[str, object] = {
        "status": status,
        "acted_at": ACTED,
        "acted_by_account_id": ctx.account_id,
    }
    return _step(ctx, **(closed | overrides))


async def _insert_step(db_session, row: dict[str, object]) -> None:
    await db_session.execute(text(_STEP), row)


async def _rejected_step(db_session, row: dict[str, object]) -> str:
    return await _rejected(db_session, _STEP + " RETURNING id", row)


async def test_a_current_pending_step_and_a_closed_one_are_accepted(db_session) -> None:
    ctx = await _context(db_session)

    await _insert_step(db_session, _step(ctx))
    await _insert_step(
        db_session,
        _closed(ctx, step_order=2, approver_role="hr_admin", approver_employee_id=None),
    )


@pytest.mark.parametrize("order", [0, -3])
async def test_a_step_order_must_be_positive(db_session, order: int) -> None:
    ctx = await _context(db_session)

    message = await _rejected_step(db_session, _step(ctx, step_order=order))

    assert "ck_approval_steps_order" in message


async def test_a_step_position_is_unique_within_a_request(db_session) -> None:
    ctx = await _context(db_session)
    await _insert_step(db_session, _step(ctx))

    message = await _rejected_step(db_session, _hr(ctx))
    await _insert_step(db_session, _hr(ctx, step_order=2))  # следующая позиция - законно

    assert "uq_approval_steps_request_order" in message


@pytest.mark.parametrize("status", ["delegated", "skipped", ""])
async def test_a_step_status_outside_the_set_is_rejected_and_delegated_is_not_in_it(
    db_session, status: str
) -> None:
    # `delegated` - ЯВНЫЙ контроль решения (4): писателя нет, значения в наборе нет.
    # Шаг ЗАКРЫТ (действие записано), чтобы отказал именно набор значений, а не связность статуса
    # и действия (`ck_approval_steps_acted_status` по алфавиту идёт раньше).
    ctx = await _context(db_session)

    message = await _rejected_step(db_session, _closed(ctx, status=status))

    assert "ck_approval_steps_status" in message


async def test_a_step_role_outside_the_set_is_rejected(db_session) -> None:
    ctx = await _context(db_session)

    message = await _rejected_step(
        db_session, _step(ctx, approver_role="director", approver_employee_id=None)
    )

    assert "ck_approval_steps_role" in message


async def test_the_addressee_is_set_exactly_when_the_step_is_the_managers(db_session) -> None:
    # Двустороннее ограничение: `manager` без адресата и `hr_admin` С адресатом отвергаются; иначе
    # шаг HR с адресатом попал бы через частичный индекс в «На согласовании» постороннего.
    ctx = await _context(db_session)

    manager_without = await _rejected_step(db_session, _step(ctx, approver_employee_id=None))
    hr_with = await _rejected_step(
        db_session, _step(ctx, approver_role="hr_admin", approver_employee_id=ctx.other_employee_id)
    )
    await _insert_step(db_session, _step(ctx))  # шаг руководителя с адресатом - законно
    await _insert_step(db_session, _hr(ctx, step_order=2))  # шаг HR без адресата - законно

    assert "ck_approval_steps_addressee_role" in manager_without
    assert "ck_approval_steps_addressee_role" in hr_with


async def test_a_request_has_one_manager_step_and_any_number_of_hr_steps(db_session) -> None:
    ctx = await _context(db_session)
    await _insert_step(db_session, _step(ctx))

    second_manager = await _rejected_step(db_session, _step(ctx, step_order=2))
    await _insert_step(db_session, _hr(ctx, step_order=2))  # другая роль - законно
    await _insert_step(db_session, _hr(ctx, step_order=3))

    assert "uq_approval_steps_one_manager" in second_manager


async def test_the_one_manager_step_is_per_request_not_global(db_session) -> None:
    first = await _context(db_session)
    second = await _context(db_session)

    await _insert_step(db_session, _step(first))
    await _insert_step(db_session, _step(second))  # шаг руководителя другой заявки - законно


async def test_a_route_has_one_manager_step_and_any_number_of_hr_steps(db_session) -> None:
    ctx = await _context(db_session)
    first = await _route(db_session)
    second = await _insert(db_session, _ROUTE, {"t": ctx.leave_type_id, "d": None})
    await _insert(db_session, _ROUTE_STEP, {"r": first, "o": 1, "role": "manager"})

    second_manager = await _rejected(
        db_session, _ROUTE_STEP + " RETURNING id", {"r": first, "o": 2, "role": "manager"}
    )
    await _insert(db_session, _ROUTE_STEP, {"r": first, "o": 2, "role": "hr_admin"})
    await _insert(db_session, _ROUTE_STEP, {"r": first, "o": 3, "role": "hr_admin"})
    # шаг руководителя другого маршрута - законно
    await _insert(db_session, _ROUTE_STEP, {"r": second, "o": 1, "role": "manager"})

    assert "uq_approval_route_steps_one_manager" in second_manager


async def test_known_boundary_gaps_in_step_order_and_a_route_without_a_manager_are_accepted(
    db_session,
) -> None:
    # ГРАНИЦЫ (`plan.md` §4): разрывы `step_order` допустимы намеренно (следующий шаг - минимальный
    # `pending`); маршрут только из `hr_admin` и шаг HR раньше руководителя база не отвергает - это
    # `T-M3-16`. Тест закрепляет поведение: если появится ограничение, границу надо пересмотреть.
    ctx = await _context(db_session)
    route_id = await _route(db_session)

    await _insert(db_session, _ROUTE_STEP, {"r": route_id, "o": 5, "role": "hr_admin"})
    await _insert(db_session, _ROUTE_STEP, {"r": route_id, "o": 9, "role": "manager"})
    await _insert_step(db_session, _hr(ctx, step_order=1))
    await _insert_step(db_session, _step(ctx, step_order=4))


@pytest.mark.parametrize(
    "row",
    [
        {"acted_at": ACTED},
        {"acted_by_account_id": 1},
    ],
    ids=["when_without_who", "who_without_when"],
)
async def test_who_and_when_of_an_action_come_together(db_session, row) -> None:
    ctx = await _context(db_session)
    overrides = dict(row)
    if "acted_by_account_id" in overrides:
        overrides["acted_by_account_id"] = ctx.account_id

    message = await _rejected_step(db_session, _step(ctx, **overrides))

    assert "ck_approval_steps_acted_pair" in message


async def test_a_step_is_closed_exactly_when_its_status_is_not_pending(db_session) -> None:
    ctx = await _context(db_session)

    approved_without_action = await _rejected_step(db_session, _step(ctx, status="approved"))
    pending_with_action = await _rejected_step(
        db_session, _step(ctx, acted_at=ACTED, acted_by_account_id=ctx.account_id)
    )

    assert "ck_approval_steps_acted_status" in approved_without_action
    assert "ck_approval_steps_acted_status" in pending_with_action


async def test_only_a_step_that_became_current_can_be_closed_and_not_before_that(
    db_session,
) -> None:
    ctx = await _context(db_session)

    never_assigned = await _rejected_step(db_session, _closed(ctx, assigned_at=None))
    acted_before_assigned = await _rejected_step(
        db_session, _closed(ctx, acted_at=ASSIGNED - datetime.timedelta(seconds=1))
    )
    await _insert_step(db_session, _closed(ctx, acted_at=ASSIGNED))  # ровно в момент - законно

    assert "ck_approval_steps_assigned_before_acted" in never_assigned
    assert "ck_approval_steps_assigned_before_acted" in acted_before_assigned


async def test_a_step_that_has_not_become_current_has_no_assigned_at(db_session) -> None:
    # Ложный отказ: шаг HR создан вместе с шагом руководителя и ждёт очереди - `assigned_at` пуст.
    ctx = await _context(db_session)

    await _insert_step(
        db_session,
        _step(
            ctx,
            step_order=2,
            approver_role="hr_admin",
            approver_employee_id=None,
            assigned_at=None,
        ),
    )


async def test_a_rejected_step_must_carry_a_reason_and_an_approved_one_need_not(
    db_session,
) -> None:
    ctx = await _context(db_session)

    rejected_without_reason = await _rejected_step(db_session, _closed(ctx, "rejected"))
    await _insert_step(db_session, _closed(ctx, "approved"))  # без причины - законно
    await _insert_step(
        db_session,
        _closed(
            ctx,
            "approved",
            step_order=2,
            approver_role="hr_admin",
            approver_employee_id=None,
            comment="Согласовано, хорошего отпуска",
        ),
    )
    await _insert_step(
        db_session,
        _closed(
            ctx,
            "rejected",
            step_order=3,
            approver_role="hr_admin",
            approver_employee_id=None,
            comment="Пересекается с проектом",
        ),
    )

    assert "ck_approval_steps_reject_reason" in rejected_without_reason


@pytest.mark.parametrize("blank", ["", " ", "\t", " \n "])
async def test_a_blank_comment_is_not_a_reason_and_not_a_comment(db_session, blank: str) -> None:
    # Проверок две (`comment_not_blank` и `reject_reason`): база называет первую по алфавиту.
    ctx = await _context(db_session)

    rejected_blank = await _rejected_step(db_session, _closed(ctx, "rejected", comment=blank))
    approved_blank = await _rejected_step(
        db_session, _closed(ctx, "approved", step_order=2, comment=blank)
    )

    assert "ck_approval_steps_comment_not_blank" in rejected_blank
    assert "ck_approval_steps_comment_not_blank" in approved_blank


@pytest.mark.parametrize("invisible", [" ", "​"])
async def test_known_boundary_a_non_breaking_or_zero_width_space_passes_as_a_reason(
    db_session, invisible: str
) -> None:
    # ГРАНИЦА (`T-M3-01`, измерено): для PostgreSQL эти два символа не-пробельные, и «причина» из
    # них проходит; нормализует и отклоняет такую строку сервис (`T-M3-22`).
    ctx = await _context(db_session)

    await _insert_step(db_session, _closed(ctx, "rejected", comment=invisible))


@pytest.mark.parametrize(
    ("column", "constraint"),
    [
        ("leave_request_id", "approval_steps_leave_request_id_fkey"),
        ("approver_employee_id", "approval_steps_approver_employee_id_fkey"),
    ],
)
async def test_a_step_refers_to_existing_rows(db_session, column: str, constraint: str) -> None:
    ctx = await _context(db_session)

    message = await _rejected_step(db_session, _step(ctx, **{column: 987654321}))

    assert constraint in message


async def test_the_actor_of_a_step_is_an_existing_account_not_an_employee(db_session) -> None:
    ctx = await _context(db_session)

    message = await _rejected_step(db_session, _closed(ctx, acted_by_account_id=987654321))

    assert "approval_steps_acted_by_account_id_fkey" in message


# --- approval_delegations -----------------------------------------------------------------

_DELEGATION = (
    "INSERT INTO approval_delegations (delegator_employee_id, delegate_employee_id, date_from, "
    "date_to) VALUES (:a, :b, :f, :t)"
)


async def test_a_delegation_period_must_not_run_backwards_and_one_day_is_accepted(
    db_session,
) -> None:
    ctx = await _context(db_session)
    base = {"a": ctx.employee_id, "b": ctx.other_employee_id}

    message = await _rejected(
        db_session,
        _DELEGATION + " RETURNING id",
        base | {"f": END, "t": START},
    )
    # на один день - законно
    await _insert(db_session, _DELEGATION, base | {"f": START, "t": START})

    assert "ck_approval_delegations_period" in message


async def test_a_manager_cannot_delegate_to_himself(db_session) -> None:
    ctx = await _context(db_session)

    message = await _rejected(
        db_session,
        _DELEGATION + " RETURNING id",
        {"a": ctx.employee_id, "b": ctx.employee_id, "f": START, "t": END},
    )

    assert "ck_approval_delegations_distinct" in message


@pytest.mark.parametrize(
    ("column", "constraint"),
    [
        ("a", "approval_delegations_delegator_employee_id_fkey"),
        ("b", "approval_delegations_delegate_employee_id_fkey"),
    ],
)
async def test_a_delegation_refers_to_existing_employees(
    db_session, column: str, constraint: str
) -> None:
    ctx = await _context(db_session)
    params = {"a": ctx.employee_id, "b": ctx.other_employee_id, "f": START, "t": END}
    params[column] = 987654321

    message = await _rejected(db_session, _DELEGATION + " RETURNING id", params)

    assert constraint in message


async def test_known_boundary_overlapping_delegations_of_one_manager_are_accepted_by_the_database(
    db_session,
) -> None:
    # ГРАНИЦА (вопрос 6, `plan.md` §4): пересечение делегирований по датам - запрет СЕРВИСА
    # (`T-M3-18`), исключающего ограничения в базе нет (оно требует `btree_gist`). Тест закрепляет
    # ПОВЕДЕНИЕ базы: если ограничение появится, он покраснеет и границу придётся пересмотреть.
    ctx = await _context(db_session)
    base = {"a": ctx.employee_id, "b": ctx.other_employee_id}

    await _insert(db_session, _DELEGATION, base | {"f": START, "t": END})
    await _insert(db_session, _DELEGATION, base | {"f": START, "t": END})  # то же самое
    await _insert(
        db_session, _DELEGATION, base | {"f": END, "t": END + datetime.timedelta(days=5)}
    )  # пересекается одним днём


# --- состав столбцов, индексов и умолчаний --------------------------------------------------


async def _columns(db_session, table: str) -> dict[str, object]:
    rows = await db_session.execute(
        text(
            "SELECT column_name, column_default FROM information_schema.columns "
            "WHERE table_name = :t AND table_schema = 'public'"
        ),
        {"t": table},
    )
    return {row.column_name: row.column_default for row in rows}


async def test_the_columns_are_exactly_the_decided_ones_and_have_no_defaults(db_session) -> None:
    # Решения `plan.md` §4: нет `steps_config` (дочерняя таблица), нет `delegated`-колонок, есть
    # `acted_by_account_id`, `assigned_at`, `approver_role`. Умолчаний у этих таблиц нет:
    # писатель задаёт всё явно (кроме `id`: у него последовательность).
    expected = {
        "approval_routes": {"id", "leave_type_id", "department_id"},
        "approval_route_steps": {"id", "route_id", "step_order", "role"},
        "approval_steps": {
            "id",
            "leave_request_id",
            "step_order",
            "approver_role",
            "approver_employee_id",
            "status",
            "assigned_at",
            "acted_at",
            "acted_by_account_id",
            "comment",
        },
        "approval_delegations": {
            "id",
            "delegator_employee_id",
            "delegate_employee_id",
            "date_from",
            "date_to",
        },
    }
    for table, columns in expected.items():
        found = await _columns(db_session, table)
        assert set(found) == columns, table
        defaults = {name: value for name, value in found.items() if value and name != "id"}
        assert defaults == {}, (table, defaults)


async def test_the_expected_indexes_exist_and_nothing_else_is_indexed(db_session) -> None:
    rows = await db_session.execute(
        text(
            "SELECT tablename, indexname, indexdef FROM pg_indexes "
            "WHERE schemaname = 'public' AND tablename LIKE 'approval%'"
        )
    )
    indexes = {(row.tablename, row.indexname): row.indexdef for row in rows}

    assert set(indexes) == {
        ("approval_routes", "approval_routes_pkey"),
        ("approval_routes", "uq_approval_routes_key"),
        ("approval_route_steps", "approval_route_steps_pkey"),
        ("approval_route_steps", "uq_approval_route_steps_order"),
        ("approval_route_steps", "uq_approval_route_steps_one_manager"),
        ("approval_steps", "approval_steps_pkey"),
        ("approval_steps", "uq_approval_steps_request_order"),
        ("approval_steps", "uq_approval_steps_one_manager"),
        ("approval_steps", "ix_approval_steps_pending_approver"),
        ("approval_delegations", "approval_delegations_pkey"),
        ("approval_delegations", "ix_approval_delegations_delegator_from"),
    }
    assert "NULLS NOT DISTINCT" in indexes[("approval_routes", "uq_approval_routes_key")]
    for key in (
        ("approval_steps", "uq_approval_steps_one_manager"),
        ("approval_route_steps", "uq_approval_route_steps_one_manager"),
    ):
        assert "UNIQUE" in indexes[key] and "'manager'" in indexes[key], key
    partial = indexes[("approval_steps", "ix_approval_steps_pending_approver")]
    assert "(approver_employee_id, assigned_at)" in partial
    assert "status" in partial and "assigned_at IS NOT NULL" in partial
