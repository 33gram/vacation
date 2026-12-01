"""termination_closeout is a mark: its quantity is exactly zero (T-M1-37)

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-01

ЧТО МЕНЯЕТ. Решение заказчика (`requirements.md` раздел 13 п. 44, `FR-EMP-004/5`, `/6`):
остаток уволенного не обнуляется, а `termination_closeout` - ОТМЕТКА факта фиксации, остатка не
меняющая. Обнуление, выбранное в `0008` (`quantity` = минус остаток), отменено:
  - `ck_leave_balance_entries_nonzero_types` пересоздаётся без `termination_closeout`;
  - новый `ck_leave_balance_entries_zero_types`: `termination_closeout` - ровно ноль.
Остальные CHECK (автор обязателен) не меняются.

СТРОКИ. Писателя `termination_closeout` до этой ревизии не было, поэтому ненулевых строк этого
типа в базе быть не должно; если они есть (вставка в обход сервиса), `upgrade` откажет на
создании CHECK и ничего не изменит: DDL PostgreSQL транзакционный. Строки не переписываются -
журнал добавляемый.

`downgrade` возвращает CHECK из `0008`, а тот отвергает `quantity = 0`: на базе, где записана
хотя бы одна отметка, `downgrade` ОТКАЗЫВАЕТ (проверено прогоном, `docs/tasks.md`, `T-M1-37`).
Отметки миграция не удаляет и не переписывает: это записи о том, кто и когда оформил
увольнение. Откат такой базы - решение человека, а не этой ревизии.

Наборы типов записаны литералами: миграция - замороженный снимок; расхождение с моделью ловит
`backend/tests/test_schema_drift_guard.py`.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0012"
down_revision: str | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "leave_balance_entries"
_NONZERO = "ck_leave_balance_entries_nonzero_types"
_ZERO = "ck_leave_balance_entries_zero_types"


def upgrade() -> None:
    op.drop_constraint(_NONZERO, _TABLE, type_="check")
    op.create_check_constraint(
        _NONZERO,
        _TABLE,
        "entry_type NOT IN ('manual_adjustment', 'recalculation') OR quantity <> 0",
    )
    op.create_check_constraint(
        _ZERO,
        _TABLE,
        "entry_type NOT IN ('termination_closeout') OR quantity = 0",
    )


def downgrade() -> None:
    op.drop_constraint(_ZERO, _TABLE, type_="check")
    op.drop_constraint(_NONZERO, _TABLE, type_="check")
    op.create_check_constraint(
        _NONZERO,
        _TABLE,
        "entry_type NOT IN ('manual_adjustment', 'recalculation', 'termination_closeout') "
        "OR quantity <> 0",
    )
