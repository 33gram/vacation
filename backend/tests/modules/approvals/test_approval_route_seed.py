"""Сид маршрута по умолчанию - миграция `0017` (T-M3-16, `FR-APPR-001`).

Нет автоматического удаления сида (в отличие от `test_routing.py`): проверяется состояние базы
после миграций и повторный вызов `seed_default_route`.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

from sqlalchemy import text

_MIGRATION = (
    Path(__file__).resolve().parents[3] / "alembic" / "versions" / "0017_default_approval_route.py"
)


def _load_seed():
    spec = importlib.util.spec_from_file_location("migration_0017", _MIGRATION)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.seed_default_route


async def _run_seed(db_session) -> None:
    seed = _load_seed()
    await db_session.run_sync(lambda session: seed(session.connection()))


async def _default_routes(db_session) -> list[int]:
    rows = await db_session.execute(
        text(
            "SELECT id FROM approval_routes "
            "WHERE leave_type_id IS NULL AND department_id IS NULL"
        )
    )
    return [row.id for row in rows]


async def _steps_of(db_session, route_id: int) -> list[tuple[int, str]]:
    rows = await db_session.execute(
        text(
            "SELECT step_order, role FROM approval_route_steps "
            "WHERE route_id = :r ORDER BY step_order"
        ),
        {"r": route_id},
    )
    return [(row.step_order, row.role) for row in rows]


async def test_after_the_migrations_there_is_one_default_route_manager_then_hr(db_session) -> None:
    routes = await _default_routes(db_session)

    assert len(routes) == 1
    assert await _steps_of(db_session, routes[0]) == [(1, "manager"), (2, "hr_admin")]


async def test_the_seed_does_not_duplicate_on_a_repeated_call(db_session) -> None:
    before = await _default_routes(db_session)

    await _run_seed(db_session)
    await _run_seed(db_session)

    after = await _default_routes(db_session)
    assert after == before
    assert await _steps_of(db_session, after[0]) == [(1, "manager"), (2, "hr_admin")]
    total = await db_session.scalar(text("SELECT count(*) FROM approval_route_steps"))
    assert total == 2


async def test_the_seed_does_not_overwrite_the_edit_of_the_administrator(db_session) -> None:
    route_id = (await _default_routes(db_session))[0]
    await db_session.execute(
        text("DELETE FROM approval_route_steps WHERE route_id = :r AND role = 'manager'"),
        {"r": route_id},
    )

    await _run_seed(db_session)

    assert await _steps_of(db_session, route_id) == [(2, "hr_admin")]


async def test_the_seed_restores_the_route_when_it_was_deleted(db_session) -> None:
    # Свежая база (сид ещё не выполнялся) и удалённое умолчание - один и тот же случай для сида.
    route_id = (await _default_routes(db_session))[0]
    await db_session.execute(
        text("DELETE FROM approval_route_steps WHERE route_id = :r"), {"r": route_id}
    )
    await db_session.execute(text("DELETE FROM approval_routes WHERE id = :r"), {"r": route_id})

    await _run_seed(db_session)

    routes = await _default_routes(db_session)
    assert len(routes) == 1
    assert await _steps_of(db_session, routes[0]) == [(1, "manager"), (2, "hr_admin")]
