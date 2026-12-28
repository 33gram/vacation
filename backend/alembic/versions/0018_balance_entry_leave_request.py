"""leave_balance_entries.leave_request_id: usage and its reversal name their request (T-M3-34)

Revision ID: 0018
Revises: 0017
Create Date: 2026-12-28

ЧТО ЭТО. Ссылка события журнала на заявку, по которой дни списаны или возвращены (`FR-BAL-005`,
`plan.md` §4, «Списание и возврат дней»).

ОГРАНИЧЕНИЯ БАЗЫ: ссылка есть тогда и только тогда, когда тип `usage` или `usage_reversal`;
частичный уникальный индекс (заявка, тип, рабочий год) - второе списание и второй возврат той же
заявки невозможны. Он же служит чтению по заявке.

СТРОКИ. Писателя `usage` и `usage_reversal` до этой ревизии не было. Если такие строки есть
(вставка в обход сервиса), `upgrade` откажет на создании CHECK и ничего не изменит: DDL PostgreSQL
транзакционный. По заявкам, согласованным раньше, событий нет, и миграция их не создаёт.

`downgrade` ОТКАЗЫВАЕТ, если есть хотя бы одно событие со ссылкой: столбец - единственное место, где
записано, за какую заявку списаны дни (подход `0012`-`0016`). Без таких событий - снимает индекс,
ограничение и столбец.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0018"
down_revision: str | None = "0017"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "leave_balance_entries"
_CHECK = "ck_leave_balance_entries_leave_request"
_INDEX = "uq_leave_balance_entries_request_type_year"


def upgrade() -> None:
    op.add_column(
        _TABLE,
        sa.Column(
            "leave_request_id", sa.Integer(), sa.ForeignKey("leave_requests.id"), nullable=True
        ),
    )
    op.create_check_constraint(
        _CHECK,
        _TABLE,
        "(leave_request_id IS NOT NULL) = (entry_type IN ('usage', 'usage_reversal'))",
    )
    op.create_index(
        _INDEX,
        _TABLE,
        ["leave_request_id", "entry_type", "working_year_start"],
        unique=True,
        postgresql_where=sa.text("leave_request_id IS NOT NULL"),
    )


def downgrade() -> None:
    connection = op.get_bind()
    linked = connection.scalar(
        sa.text("SELECT count(*) FROM leave_balance_entries WHERE leave_request_id IS NOT NULL")
    )
    if linked:
        raise RuntimeError(
            f"Откат невозможен: в журнале остатка есть списания и возвраты по заявкам ({linked}); "
            "столбец - единственное место этой связи. Разберитесь с ними вручную."
        )
    op.drop_index(_INDEX, table_name=_TABLE)
    op.drop_constraint(_CHECK, _TABLE, type_="check")
    op.drop_column(_TABLE, "leave_request_id")
