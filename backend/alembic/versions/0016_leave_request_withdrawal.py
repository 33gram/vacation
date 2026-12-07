"""leave_requests: who and when withdrew a request (T-M3-04)

Revision ID: 0016
Revises: 0015
Create Date: 2026-12-07

ЧТО ЭТО. Два столбца заявки - `withdrawn_by_account_id` и `withdrawn_at` (оба nullable): кто и
когда ОТОЗВАЛ заявку (`FR-REQ-003`: автор отзывает заявку «На согласовании»; `FR-APPR-005`: история
«создал / согласовал / отклонил / отозвал»). Создание уже записано (`created_by_account_id`,
`created_at`), согласование и отклонение - `approval_steps` (`0015`); не записан нигде только отзыв.
Решение и довод против таблицы событий - `plan.md` §4, абзац «Согласование», вопрос 3: единственный
факт, которого нет в других местах, - один, а таблица событий либо дублировала бы `approval_steps`,
либо хранила бы значения без писателя.

ОГРАНИЧЕНИЯ БАЗЫ: оба столбца заданы вместе (`ck_leave_requests_withdrawn_pair`) и заданы тогда и
только тогда, когда статус заявки `cancelled` (`ck_leave_requests_withdrawn_status`): отзыв
автором до
согласования (`T-M3-07`) - единственный писатель этого статуса. Ссылка на УЧЁТНУЮ ЗАПИСЬ, как у
`created_by_account_id`. Данных миграция не меняет и не заполняет; таблица на этой ревизии писателей
не имеет, строк в ней быть не должно - если они есть (запись в обход сервиса), `upgrade` на
`cancelled` без отзыва откажет на создании `CHECK` и ничего не изменит (DDL PostgreSQL
транзакционный).

`downgrade` ОТКАЗЫВАЕТ, если хотя бы у одной заявки отзыв записан (`withdrawn_at` не пуст): столбцы
- единственное место этого факта, тихое удаление стёрло бы историю (подход `0012`-`0015`). Без
записанных отзывов - снимает ограничения и столбцы.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0016"
down_revision: str | None = "0015"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "leave_requests",
        sa.Column(
            "withdrawn_by_account_id", sa.Integer(), sa.ForeignKey("accounts.id"), nullable=True
        ),
    )
    op.add_column(
        "leave_requests", sa.Column("withdrawn_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.create_check_constraint(
        "ck_leave_requests_withdrawn_pair",
        "leave_requests",
        "(withdrawn_by_account_id IS NULL) = (withdrawn_at IS NULL)",
    )
    op.create_check_constraint(
        "ck_leave_requests_withdrawn_status",
        "leave_requests",
        "(status = 'cancelled') = (withdrawn_at IS NOT NULL)",
    )


def downgrade() -> None:
    connection = op.get_bind()
    recorded = connection.scalar(
        sa.text("SELECT count(*) FROM leave_requests WHERE withdrawn_at IS NOT NULL")
    )
    if recorded:
        raise RuntimeError(
            f"Откат невозможен: у заявок записан отзыв ({recorded}); столбцы - единственное место "
            "этого факта, тихое удаление стёрло бы историю. Разберитесь с ними вручную."
        )
    op.drop_constraint("ck_leave_requests_withdrawn_status", "leave_requests", type_="check")
    op.drop_constraint("ck_leave_requests_withdrawn_pair", "leave_requests", type_="check")
    op.drop_column("leave_requests", "withdrawn_at")
    op.drop_column("leave_requests", "withdrawn_by_account_id")
