"""the default approval route: manager, then HR administrator (T-M3-16)

Revision ID: 0017
Revises: 0016
Create Date: 2026-12-11

ЧТО ЭТО. Данные, не схема: ни одной колонки, ни одного ограничения. Маршрут по умолчанию
(`leave_type_id` и `department_id` пусты) и два его шага: `manager` (1), `hr_admin` (2) -
«руководитель, затем HR-администратор» (`FR-APPR-001`). Без него выбор маршрута (`T-M3-16`)
отказывает громко для любой заявки без собственной настройки (`requirements.md` раздел 13, п. 48,
`plan.md` §4), а настройка маршрутов появится только с `T-M3-39`/`T-M3-40`.

ИДЕМПОТЕНТНОСТЬ (`ON CONFLICT ON CONSTRAINT uq_approval_routes_key DO NOTHING`, как `0006`/`0013`):
если маршрут по умолчанию уже есть (повторный вызов или заведён администратором), строка не
вставляется и шаги НЕ добавляются: правка администратора не перетирается, а повтор не дублирует.
Ограничение уникальности с `NULLS NOT DISTINCT` (`0015`) как раз и делает конфликт по паре
(`NULL`, `NULL`) возможным; измерено тестом `test_approval_route_seed.py`.

`downgrade` УДАЛЯЕТ маршрут по умолчанию и его шаги, но ОТКАЗЫВАЕТ в двух случаях (по образцу
`0012`-`0016`): (1) шаги маршрута по умолчанию отличаются от посеянных - администратор их правил,
и тихое удаление стёрло бы настройку; (2) в `approval_steps` есть строки - заявки уже прошли
выбор маршрута. Связи «шаг заявки -> маршрут» в схеме нет (шаги заявки копируют роли, маршруты -
настройки, а не снимки, `plan.md` §4), поэтому «по маршруту ли эти заявки» миграция определить не
может и отказывает при любых шагах заявок. Без отказа удаляется только то, что посеяно здесь.
ГРАНИЦА: если администратор ЗАРАНЕЕ завёл маршрут по умолчанию с теми же шагами, `upgrade` его не
трогает, а `downgrade` его удалит - миграция не отличает свою строку от чужой с тем же ключом (тот
же компромисс, что в `0013`). Прочие маршруты (по виду, по подразделению) `downgrade` не трогает,
а `0015` при откате откажет, пока они есть.

Наборы значений записаны литералами, миграция не импортирует код приложения (замороженный снимок).
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0017"
down_revision: str | None = "0016"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ROUTES = sa.table(
    "approval_routes",
    sa.column("id", sa.Integer),
    sa.column("leave_type_id", sa.Integer),
    sa.column("department_id", sa.Integer),
)
_ROUTE_STEPS = sa.table(
    "approval_route_steps",
    sa.column("id", sa.Integer),
    sa.column("route_id", sa.Integer),
    sa.column("step_order", sa.Integer),
    sa.column("role", sa.String),
)
_REQUEST_STEPS = sa.table("approval_steps", sa.column("id", sa.Integer))

_SEED_STEPS = ((1, "manager"), (2, "hr_admin"))
_UNIQUE_KEY = "uq_approval_routes_key"


def seed_default_route(connection: sa.Connection) -> None:
    """Вставка маршрута по умолчанию и его шагов - вынесена из `upgrade`, чтобы тест вызвал её
    повторно (как `seed_preset` в `0006`): повтор не дублирует и не затирает правку."""
    statement = (
        postgresql.insert(_ROUTES)
        .values(leave_type_id=None, department_id=None)
        .on_conflict_do_nothing(constraint=_UNIQUE_KEY)
        .returning(_ROUTES.c.id)
    )
    route_id = connection.execute(statement).scalar()
    if route_id is None:  # маршрут по умолчанию уже есть: его шаги не трогаем
        return
    connection.execute(
        sa.insert(_ROUTE_STEPS),
        [{"route_id": route_id, "step_order": order, "role": role} for order, role in _SEED_STEPS],
    )


def upgrade() -> None:
    seed_default_route(op.get_bind())


def downgrade() -> None:
    connection = op.get_bind()
    route_id = connection.scalar(
        sa.select(_ROUTES.c.id).where(
            _ROUTES.c.leave_type_id.is_(None), _ROUTES.c.department_id.is_(None)
        )
    )
    if route_id is None:
        return
    steps = tuple(
        (order, role)
        for order, role in connection.execute(
            sa.select(_ROUTE_STEPS.c.step_order, _ROUTE_STEPS.c.role)
            .where(_ROUTE_STEPS.c.route_id == route_id)
            .order_by(_ROUTE_STEPS.c.step_order)
        )
    )
    if steps != _SEED_STEPS:
        raise RuntimeError(
            "Откат невозможен: шаги маршрута по умолчанию отличаются от посеянных миграцией "
            f"({list(steps)}); их правил администратор, тихое удаление стёрло бы настройку. "
            "Разберитесь с ними вручную."
        )
    requests = connection.scalar(sa.select(sa.func.count()).select_from(_REQUEST_STEPS))
    if requests:
        raise RuntimeError(
            f"Откат невозможен: в approval_steps есть строки ({requests}) - заявки уже прошли "
            "выбор маршрута; связи шага заявки с маршрутом в схеме нет, поэтому миграция "
            "отказывает при любых шагах заявок. Разберитесь с ними вручную."
        )
    connection.execute(sa.delete(_ROUTE_STEPS).where(_ROUTE_STEPS.c.route_id == route_id))
    connection.execute(sa.delete(_ROUTES).where(_ROUTES.c.id == route_id))
