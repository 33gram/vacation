"""create the approval tables: routes, route steps, request steps, delegations (T-M3-04)

Revision ID: 0015
Revises: 0014
Create Date: 2026-12-07

ЧТО ЭТО. Четыре таблицы согласования: `approval_routes` (НАСТРОЙКИ маршрутов, не снимки, `T-M3-16`),
`approval_route_steps` (упорядоченный список ролей маршрута - вместо прежнего `steps_config` JSONB),
`approval_steps` (шаги конкретной заявки) и `approval_delegations` (делегирование на период).
Форма, шесть решённых вопросов, седьмой (роль шага) и измерение индексов - `plan.md` §4, абзац
«Согласование» (v1.39); здесь - только то, что выражено в схеме. Только схема: ни сервисов, ни
эндпоинтов, ни данных (маршрутизацию пишет `T-M3-16`, согласование - `T-M3-22`, делегирование -
`T-M3-18`). Столбцы отзыва заявки - отдельная ревизия `0016`.

ЧТО РЕШЕНО (подробности - `plan.md`):
  - фактический согласующий - `acted_by_account_id` (УЧЁТНАЯ ЗАПИСЬ, а не сотрудник: шаг HR
    закрывает и администратор без карточки; `FR-APPR-005`);
  - начало ожидания - `assigned_at`, nullable: все шаги заявки создаются сразу, поэтому момент,
    когда шаг стал ТЕКУЩИМ, задаёт писатель (срок эскалации `FR-APPR-004` - от него);
  - статус шага: `pending`/`approved`/`rejected`; `delegated` НЕТ - писателя у него нет;
  - роль шага хранится в самом шаге (`approver_role`: маршруты - настройки, а не снимки), адресат
    `approver_employee_id` nullable и задан ТОГДА И ТОЛЬКО ТОГДА, когда роль шага `manager`: шаг
    `hr_admin` адресован роли (с адресатом он попал бы в «На согласовании» постороннего).

ОГРАНИЧЕНИЯ БАЗЫ (каждое имеет отрицательный контроль прогоном, `tests/modules/approvals`):
  - `approval_routes`: уникальность (`leave_type_id`, `department_id`) с `NULLS NOT DISTINCT`
    (PostgreSQL 15+; на 16.15 измерено: вторая вставка (`NULL`, `NULL`) отвергается; без этого
    `NULL`-ы в уникальном индексе различны, и два маршрута по умолчанию прошли бы молча);
  - `approval_route_steps`: `step_order > 0`, роль из набора, уникальность (`route_id`,
    `step_order`), шаг `manager` в маршруте один (частичный уникальный индекс), удаление
    маршрута удаляет его шаги (`ON DELETE CASCADE`);
  - `approval_steps`: `step_order > 0`, наборы `status` и `approver_role`, уникальность
    (`leave_request_id`, `step_order`); шаг `manager` в заявке один (частичный уникальный
    индекс); адресат задан тогда и только тогда, когда шаг `manager`; `acted_at` и
    `acted_by_account_id` заданы вместе, а `acted_at` задан тогда и только тогда, когда статус не
    `pending`; закрытый шаг был текущим (`assigned_at` задан, `acted_at >= assigned_at`);
    отклонённый шаг несёт непустую причину (`FR-APPR-001`); `comment` не пустая строка;
  - `approval_delegations`: `date_to >= date_from`, делегирующий и заместитель - разные сотрудники.
Наборы значений записаны ЛИТЕРАЛАМИ, а не берутся из `app.models`: миграция - замороженный снимок;
расхождение с моделями ловит `backend/tests/test_schema_drift_guard.py` (`T-M1-62`).

ЧЕГО БАЗА НЕ ВЫРАЖАЕТ (сервис): допустимость переходов статуса шага; что шаг закрывает тот, кому
положено (адресат, вышестоящий по цепочке, заместитель); что предыдущий шаг закрыт до начала
следующего (владелец - `T-M3-22`); есть ли у маршрута хотя бы один шаг, нет ли маршрута только
из `hr_admin` и стоит ли HR раньше руководителя (`T-M3-16`); РАЗРЫВЫ `step_order` база допускает
намеренно (следующий шаг - минимальный `pending`); ПЕРЕСЕЧЕНИЕ делегирований одного руководителя по
датам - запрет сервиса (`T-M3-18`), потому что исключающее ограничение требует расширения
`btree_gist` (первое в проекте; цена и измерение - `plan.md`), а сторож дрейфа не сверяет
ограничения типа `x`; граница: без него две одновременные записи могут обе пройти проверку сервиса.
`NOT BLANK` ловит пробелы, табуляцию и перевод строки, но НЕ неразрывный пробел U+00A0 и пробел
нулевой ширины U+200B (граница `T-M3-01`): нормализует сервис.

ИНДЕКСЫ (измерено, `plan.md` §4): частичный `ix_approval_steps_pending_approver
(approver_employee_id, assigned_at) WHERE status = 'pending' AND assigned_at IS NOT NULL` -
«На согласовании»
руководителя (`T-M3-27`): 26 -> 0,07 мс на 400 000 шагов (PostgreSQL 16.15, синтетика, без
параллельных воркеров; с двумя 13 -> 0,04), обслуживает и эскалацию, и список HR;
`ix_approval_delegations_delegator_from
(delegator_employee_id, date_from)` - действующее делегирование на дату и проверка пересечения.
Шаги заявки читает `UNIQUE (leave_request_id, step_order)`. Читать «На согласовании» надо
соединением с заявкой и фильтром её статуса `pending`: шаги, не ставшие текущими из-за отклонения
или отзыва, остаются `pending`.

ЗНАЧЕНИЙ ПО УМОЛЧАНИЮ НА СТОРОНЕ БАЗЫ у этих таблиц нет: писатель задаёт всё явно.

`downgrade` ОТКАЗЫВАЕТ, если в любой из четырёх таблиц есть хотя бы одна строка: маршруты -
настройка администратора, шаги и делегирования - данные согласования, тихое удаление стёрло бы
их (тот же подход, что в `0012`-`0014`; измерено на временной базе, `docs/tasks.md`,
`T-M3-04`). Без строк - снимает индексы и таблицы в обратном порядке зависимостей.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0015"
down_revision: str | None = "0014"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLES = ("approval_route_steps", "approval_routes", "approval_steps", "approval_delegations")


def upgrade() -> None:
    op.create_table(
        "approval_routes",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("leave_type_id", sa.Integer(), sa.ForeignKey("leave_types.id"), nullable=True),
        sa.Column("department_id", sa.Integer(), sa.ForeignKey("departments.id"), nullable=True),
        sa.UniqueConstraint(
            "leave_type_id",
            "department_id",
            name="uq_approval_routes_key",
            postgresql_nulls_not_distinct=True,
        ),
    )
    op.create_table(
        "approval_route_steps",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "route_id",
            sa.Integer(),
            sa.ForeignKey("approval_routes.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("step_order", sa.Integer(), nullable=False),
        sa.Column("role", sa.String(), nullable=False),
        sa.UniqueConstraint("route_id", "step_order", name="uq_approval_route_steps_order"),
        sa.CheckConstraint("step_order > 0", name="ck_approval_route_steps_order"),
        sa.CheckConstraint("role IN ('manager', 'hr_admin')", name="ck_approval_route_steps_role"),
    )
    op.create_index(
        "uq_approval_route_steps_one_manager",
        "approval_route_steps",
        ["route_id"],
        unique=True,
        postgresql_where=sa.text("role = 'manager'"),
    )
    op.create_table(
        "approval_steps",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "leave_request_id", sa.Integer(), sa.ForeignKey("leave_requests.id"), nullable=False
        ),
        sa.Column("step_order", sa.Integer(), nullable=False),
        sa.Column("approver_role", sa.String(), nullable=False),
        sa.Column(
            "approver_employee_id", sa.Integer(), sa.ForeignKey("employees.id"), nullable=True
        ),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("assigned_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("acted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "acted_by_account_id", sa.Integer(), sa.ForeignKey("accounts.id"), nullable=True
        ),
        sa.Column("comment", sa.String(), nullable=True),
        sa.UniqueConstraint(
            "leave_request_id", "step_order", name="uq_approval_steps_request_order"
        ),
        sa.CheckConstraint("step_order > 0", name="ck_approval_steps_order"),
        sa.CheckConstraint(
            "status IN ('pending', 'approved', 'rejected')", name="ck_approval_steps_status"
        ),
        sa.CheckConstraint(
            "approver_role IN ('manager', 'hr_admin')", name="ck_approval_steps_role"
        ),
        sa.CheckConstraint(
            "(approver_role = 'manager') = (approver_employee_id IS NOT NULL)",
            name="ck_approval_steps_addressee_role",
        ),
        sa.CheckConstraint(
            "(acted_at IS NULL) = (acted_by_account_id IS NULL)",
            name="ck_approval_steps_acted_pair",
        ),
        sa.CheckConstraint(
            "(status = 'pending') = (acted_at IS NULL)", name="ck_approval_steps_acted_status"
        ),
        sa.CheckConstraint(
            "acted_at IS NULL OR (assigned_at IS NOT NULL AND acted_at >= assigned_at)",
            name="ck_approval_steps_assigned_before_acted",
        ),
        sa.CheckConstraint(
            "status <> 'rejected' OR (comment IS NOT NULL AND comment ~ '\\S')",
            name="ck_approval_steps_reject_reason",
        ),
        sa.CheckConstraint(
            "comment IS NULL OR comment ~ '\\S'", name="ck_approval_steps_comment_not_blank"
        ),
    )
    op.create_index(
        "uq_approval_steps_one_manager",
        "approval_steps",
        ["leave_request_id"],
        unique=True,
        postgresql_where=sa.text("approver_role = 'manager'"),
    )
    op.create_index(
        "ix_approval_steps_pending_approver",
        "approval_steps",
        ["approver_employee_id", "assigned_at"],
        postgresql_where=sa.text("status = 'pending' AND assigned_at IS NOT NULL"),
    )
    op.create_table(
        "approval_delegations",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "delegator_employee_id", sa.Integer(), sa.ForeignKey("employees.id"), nullable=False
        ),
        sa.Column(
            "delegate_employee_id", sa.Integer(), sa.ForeignKey("employees.id"), nullable=False
        ),
        sa.Column("date_from", sa.Date(), nullable=False),
        sa.Column("date_to", sa.Date(), nullable=False),
        sa.CheckConstraint("date_to >= date_from", name="ck_approval_delegations_period"),
        sa.CheckConstraint(
            "delegator_employee_id <> delegate_employee_id",
            name="ck_approval_delegations_distinct",
        ),
    )
    op.create_index(
        "ix_approval_delegations_delegator_from",
        "approval_delegations",
        ["delegator_employee_id", "date_from"],
    )


def downgrade() -> None:
    connection = op.get_bind()
    counts = {
        table: connection.scalar(sa.text(f"SELECT count(*) FROM {table}")) for table in _TABLES
    }
    filled = {table: count for table, count in counts.items() if count}
    if filled:
        raise RuntimeError(
            f"Откат невозможен: в таблицах согласования есть строки ({filled}); тихое удаление "
            "стёрло бы настройки маршрутов и данные согласования. Разберитесь с ними вручную."
        )
    op.drop_index("ix_approval_delegations_delegator_from", table_name="approval_delegations")
    op.drop_table("approval_delegations")
    op.drop_index("ix_approval_steps_pending_approver", table_name="approval_steps")
    op.drop_table("approval_steps")
    op.drop_table("approval_route_steps")
    op.drop_table("approval_routes")
