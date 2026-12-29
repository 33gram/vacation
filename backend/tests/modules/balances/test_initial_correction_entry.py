"""Событие «уточнение начального остатка» в журнале (T-M3-46, `FR-BAL-003/3`) и миграция 0019.
Настоящий путь через правку карточки - `tests/modules/requests/test_initial_correction.py`."""

from __future__ import annotations

import importlib.util
from decimal import Decimal
from pathlib import Path

import pytest
import sqlalchemy as sa

from alembic.migration import MigrationContext
from alembic.operations import Operations
from app.models.leave_balance_entry import (
    INITIAL_CORRECTION,
)
from app.modules.balances.service import (
    BalanceEntryError,
    count_entries_after_date,
    get_total_balance,
    recalculate_balance,
)
from tests.modules.balances.helpers import Context
from tests.modules.balances.test_recalculation import (
    AS_OF,
    D,
    _accrue,
    _events,
    _hired,
    _import_event,
    _set_hire,
)

OLD, NEW, ON = D(2026, 3, 10), D(2026, 3, 20), D(2026, 5, 1)


async def _imported(session) -> Context:
    ctx = await _hired(session, OLD)
    session.add(_import_event(ctx, OLD, Decimal(5), ON))
    await session.flush()
    await _accrue(session, ctx, AS_OF)
    return ctx


async def _moved(session, ctx: Context, initial_balance: Decimal | None) -> None:
    await _set_hire(session, ctx, NEW)
    await recalculate_balance(
        session,
        employee_id=ctx.employee_id,
        actor_account_id=ctx.actor_id,
        as_of=AS_OF,
        changes={"hire_date": (OLD, NEW)},
        initial_balance=initial_balance,
    )


async def test_the_difference_is_one_event_of_the_day_of_the_balance(db_session) -> None:
    """`FR-BAL-003/3`: разница, дата остатка, рабочий год по новой дате приёма, автор и причина."""
    ctx = await _imported(db_session)

    await _moved(db_session, ctx, Decimal("7.5"))

    [event] = [e for e in await _events(db_session, ctx) if e.entry_type == INITIAL_CORRECTION]
    assert (event.quantity, event.entry_date) == (Decimal("2.50"), ON)
    assert (event.working_year_start, event.working_year_end) == (NEW, D(2027, 3, 20))
    assert event.actor_account_id == ctx.actor_id
    assert event.reason.endswith("начальный остаток на 01.05.2026 был 5.00, стал 7.50")
    # С 20.03 шаги 03.04 и 03.05 и далее: покрыт только первый, к 24.10 положено семь месяцев.
    total = await get_total_balance(db_session, ctx.employee_id, ctx.leave_type_id)
    assert total == Decimal("7.50") + Decimal("16.33") - Decimal("2.33")


async def test_a_correction_without_an_initial_balance_is_refused(db_session) -> None:
    ctx = await _hired(db_session, OLD)
    await _accrue(db_session, ctx, AS_OF)

    with pytest.raises(BalanceEntryError, match="уточнять нечего"):
        await _moved(db_session, ctx, Decimal(5))


async def test_it_is_counted_among_the_events_after_the_last_day(db_session) -> None:
    """`FR-EMP-004/11`: как `initial_import` - оба требуют внимания HR."""
    ctx = await _imported(db_session)
    before = await count_entries_after_date(db_session, ctx.employee_id, after=D(2026, 4, 1))

    await _moved(db_session, ctx, Decimal(4))

    after = await count_entries_after_date(db_session, ctx.employee_id, after=D(2026, 4, 1))
    assert (before, after) == (1, 2)


# --- миграция 0019 --------------------------------------------------------------------------------


def _migrate(connection: sa.Connection, step: str) -> None:
    path = next((Path(__file__).parents[3] / "alembic" / "versions").glob("0019_*.py"))
    spec = importlib.util.spec_from_file_location("migration_0019", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    with Operations.context(MigrationContext.configure(connection)):
        getattr(migration, step)()


def _checks(connection: sa.Connection) -> dict[str, str]:
    rows = connection.execute(
        sa.text(
            "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint "
            "WHERE conrelid = 'leave_balance_entries'::regclass AND contype = 'c'"
        )
    )
    return dict(rows.tuples().all())


async def test_the_migration_goes_down_and_up(db_session) -> None:
    connection = await db_session.connection()
    new = await connection.run_sync(_checks)

    await connection.run_sync(_migrate, "downgrade")
    old = await connection.run_sync(_checks)
    await connection.run_sync(_migrate, "upgrade")

    assert await connection.run_sync(_checks) == new
    assert old.keys() == new.keys()
    assert not any("initial_correction" in text for text in old.values())
    assert sorted(name for name in new if new[name] != old[name]) == [
        "ck_leave_balance_entries_actor_required",
        "ck_leave_balance_entries_entry_type",
        "ck_leave_balance_entries_nonzero_types",
        "ck_leave_balance_entries_reason_required",
    ]


async def test_the_migration_does_not_go_down_over_a_correction(db_session) -> None:
    ctx = await _imported(db_session)
    await _moved(db_session, ctx, Decimal(4))
    connection = await db_session.connection()
    before = await connection.run_sync(_checks)

    with pytest.raises(RuntimeError, match=r"уточнения начального остатка \(1\)"):
        await connection.run_sync(_migrate, "downgrade")

    assert await connection.run_sync(_checks) == before
