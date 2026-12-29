"""leave_balance_entries: the initial_correction entry type (T-M3-46)

Revision ID: 0019
Revises: 0018
Create Date: 2026-12-29

ЧТО ЭТО. Новый тип события журнала - «уточнение начального остатка» (`FR-BAL-003/3`, `plan.md` §4,
«Смена даты приёма при начальном остатке»): при смене даты приёма HR вводит начальный остаток
заново, в журнал пишется разница.

ОГРАНИЧЕНИЯ БАЗЫ: тип допустим; количество не ноль; причина и автор обязательны, как у пересчёта и
корректировки.

`downgrade` ОТКАЗЫВАЕТ, если есть хотя бы одно такое событие: прежние ограничения его не допускают,
а журнал добавляемый (подход `0012`-`0018`). Без таких событий возвращает прежние ограничения.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0019"
down_revision: str | None = "0018"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "leave_balance_entries"
_NEW = "initial_correction"
# Ограничение -> (типы до этой ревизии, выражение вокруг перечня).
_CHECKS = {
    "ck_leave_balance_entries_entry_type": (
        (
            "accrual",
            "usage",
            "usage_reversal",
            "manual_adjustment",
            "recalculation",
            "initial_import",
            "termination_closeout",
        ),
        "entry_type IN ({types})",
    ),
    "ck_leave_balance_entries_nonzero_types": (
        ("manual_adjustment", "recalculation"),
        "entry_type NOT IN ({types}) OR quantity <> 0",
    ),
    "ck_leave_balance_entries_reason_required": (
        ("manual_adjustment", "recalculation"),
        "entry_type NOT IN ({types}) OR reason IS NOT NULL",
    ),
    "ck_leave_balance_entries_actor_required": (
        ("manual_adjustment", "recalculation", "initial_import", "termination_closeout"),
        "entry_type NOT IN ({types}) OR actor_account_id IS NOT NULL",
    ),
}


def _replace_checks(*added: str) -> None:
    for name, (types, expression) in _CHECKS.items():
        listed = ", ".join(repr(value) for value in (*types, *added))
        op.drop_constraint(name, _TABLE, type_="check")
        op.create_check_constraint(name, _TABLE, expression.format(types=listed))


def upgrade() -> None:
    _replace_checks(_NEW)


def downgrade() -> None:
    written = op.get_bind().scalar(
        sa.text("SELECT count(*) FROM leave_balance_entries WHERE entry_type = :new_type"),
        {"new_type": _NEW},
    )
    if written:
        raise RuntimeError(
            f"Откат невозможен: в журнале остатка есть уточнения начального остатка ({written}), "
            "прежние ограничения их не допускают. Разберитесь с ними вручную."
        )
    _replace_checks()
