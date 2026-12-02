"""the ninth preset leave type: time off in hours (T-M3-31)

Revision ID: 0013
Revises: 0012
Create Date: 2026-12-02

ЧТО ЭТО. Данные, не схема: ни одной колонки, ни одного ограничения. Решения заказчика
(`requirements.md` раздел 13 п. 47, `FR-DAYOFF-001`, A-7): единица учёта - свойство ВИДА, поэтому
отгул у сотрудников со сменным графиком - ОТДЕЛЬНЫЙ вид, учитываемый в часах, а существующий
`time_off` остаётся в рабочих днях; счётчик накопленной компенсации - остаток по виду в журнале
(`leave_balance_entries`), поэтому у нового вида `balance_tracked = true`. Какой вид доступен
сотруднику, определяет его график - это объём `T-M3-13`/`T-M3-14`, здесь НЕ реализуется: сегодня оба
вида видны в остатке всем.

ДВА ДЕЙСТВИЯ upgrade:
  1. вставка вида `time_off_hours` (`ON CONFLICT (code) DO NOTHING`, как в `0006`: повторный
     вызов не дублирует и не затирает правку администратора, `FR-ADMIN-001`);
  2. переименование `time_off` из «Отгул» в «Отгул (дни)» - ПРИЧИНА: теперь отгулов два, и два
     вида с названием «Отгул» в справочнике и в «Моём отпуске» (блок вида подписан названием)
     не отличить; вид с кодом `time_off` не меняется, меняется только имя (код - часть
     контракта, `0006`).
     Переименование идёт ТОЛЬКО если имя ещё прежнее (`name = 'Отгул'`): администратор мог
     переименовать вид сам, его правка не перетирается.

АТРИБУТЫ НОВОГО ВИДА. Каждое значение помечено: ВЫВЕДЕНО (следует из требований или решения
заказчика) или ВЫБРАНО (решение этой задачи, администратор может его изменить).
  - `code = 'time_off_hours'` - ВЫБРАНО: имя по смыслу и в паре с `time_off`; после заведения не
    меняется.
  - `name = 'Отгул (часы)'` - ВЫБРАНО: пара к «Отгул (дни)».
  - `unit = 'hours'` - ВЫВЕДЕНО: решение заказчика п. 47 (отгул сменных - в часах); значение
    `hours` в `ck_leave_types_unit` с `0006`, новых значений единицы нет (смена отдельной
    единицей не вводится, её выражают часы, A-7).
  - `balance_tracked = true` - ВЫВЕДЕНО: решение заказчика п. 47 (счётчик компенсации - остаток по
    виду отгула; оба вида отгула ведут остаток).
  - `is_paid = 'full'` - ВЫВЕДЕНО: это тот же отгул (раздел 6, п. 9: «то же назначение, что у
    п. 7»), отличается только единицей; у `time_off` значение ВЫБРАНО в `0006` (отгул - день отдыха
    с сохранением оплаты, определение отгула, раздел 2).
  - `reduces_main_balance = false` - ВЫВЕДЕНО: у отгула свой счётчик (`FR-DAYOFF-001`), основной
    остаток он не списывает.
  - `requires_approval = true` - ВЫВЕДЕНО: заявка на отгул идёт по маршруту согласования, как у
    остальных видов (`FR-REQ-001`, `FR-APPR-001`); тот же вывод, что в `0006`.
  - `requires_document = false` - ВЫБРАНО, как у `time_off`: подтверждающий документ отгулу
    требования не называют.
  - `annual_limit = NULL` - ВЫБРАНО: требования не называют лимита отгула; компенсация - накопление,
    а не годовое право.
  - `carry_over_policy = 'none'` - ВЫБРАНО, как у всех видов, кроме основного: перенос не определён
    ни одним `FR` и не читается (`T-M3-30`).
  - `counted_non_working_days = 'none'` - ВЫБРАНО, как у `time_off`: количество часов вводится явно
    (`FR-DAYOFF-001`: «с указанием количества часов»), выходные и праздники внутри периода
    количество не определяют; пересмотреть в `T-M3-13`, если расчёт часов по календарю понадобится.
  - `is_active = true` - ВЫВЕДЕНО: вид нужен сменным сотрудникам с первого дня (A-7).

`downgrade`: переименовывает `time_off` обратно в «Отгул» (только если имя «Отгул (дни)») и УДАЛЯЕТ
вид `time_off_hours`, но ОТКАЗЫВАЕТ, если по нему уже есть события журнала остатка: журнал
добавляемый, а события без вида не существуют, поэтому тихое удаление стёрло бы чей-то остаток
(тот же подход, что в `0012`). Откат такой базы - решение человека.
ГРАНИЦА (измерено прогоном на временной базе, ревью PR #208): если администратор ЗАРАНЕЕ завёл
вид с кодом `time_off_hours` (другие имя, единица, признаки), `upgrade` его не трогает
(`ON CONFLICT (code) DO NOTHING`: строка осталась прежней, «Свой часовой отгул» / `calendar_days` /
`balance_tracked = false`), а `downgrade` при отсутствии событий УДАЛИТ эту строку - то есть откат
может убрать строку, которую завёл человек, а не эта миграция. Миграция не отличает свою строку от
чужой с тем же кодом; ответственность за откат такой базы - на человеке, как в `0012`. Заявок
(`leave_requests`) на этой ревизии нет, поэтому других ссылок на вид нет; после `T-M3-01` такая
проверка для них понадобится в её `downgrade`.

Наборы значений записаны литералами, миграция не импортирует код приложения (замороженный снимок).
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0013"
down_revision: str | None = "0012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_LEAVE_TYPES = sa.table(
    "leave_types",
    sa.column("id", sa.Integer),
    sa.column("code", sa.String),
    sa.column("name", sa.String),
    sa.column("is_paid", sa.String),
    sa.column("unit", sa.String),
    sa.column("reduces_main_balance", sa.Boolean),
    sa.column("requires_document", sa.Boolean),
    sa.column("requires_approval", sa.Boolean),
    sa.column("annual_limit", sa.Numeric),
    sa.column("carry_over_policy", sa.String),
    sa.column("counted_non_working_days", sa.String),
    sa.column("is_active", sa.Boolean),
    sa.column("balance_tracked", sa.Boolean),
)
_ENTRIES = sa.table("leave_balance_entries", sa.column("leave_type_id", sa.Integer))

_HOURS_CODE = "time_off_hours"
_DAYS_CODE = "time_off"
_OLD_DAYS_NAME = "Отгул"
_NEW_DAYS_NAME = "Отгул (дни)"

_HOURS_TYPE: dict[str, object] = {
    "code": _HOURS_CODE,
    "name": "Отгул (часы)",
    "is_paid": "full",
    "unit": "hours",
    "reduces_main_balance": False,
    "requires_document": False,
    "requires_approval": True,
    "annual_limit": None,
    "carry_over_policy": "none",
    "counted_non_working_days": "none",
    "is_active": True,
    "balance_tracked": True,
}


def seed_time_off_hours(connection: sa.Connection) -> None:
    """Вставка вида и переименование дневного отгула - вынесена из `upgrade`, чтобы тест вызвал её
    повторно (как `seed_preset` в `0006`): повтор не дублирует вид и не затирает правку."""
    statement = postgresql.insert(_LEAVE_TYPES).on_conflict_do_nothing(index_elements=["code"])
    connection.execute(statement, [_HOURS_TYPE])
    connection.execute(
        sa.update(_LEAVE_TYPES)
        .where(_LEAVE_TYPES.c.code == _DAYS_CODE, _LEAVE_TYPES.c.name == _OLD_DAYS_NAME)
        .values(name=_NEW_DAYS_NAME)
    )


def upgrade() -> None:
    seed_time_off_hours(op.get_bind())


def downgrade() -> None:
    connection = op.get_bind()
    hours_id = connection.scalar(
        sa.select(_LEAVE_TYPES.c.id).where(_LEAVE_TYPES.c.code == _HOURS_CODE)
    )
    if hours_id is not None:
        events = connection.scalar(
            sa.select(sa.func.count())
            .select_from(_ENTRIES)
            .where(_ENTRIES.c.leave_type_id == hours_id)
        )
        if events:
            raise RuntimeError(
                f"Откат невозможен: по виду отгула «{_HOURS_CODE}» уже есть события журнала "
                f"остатка ({events}); журнал добавляемый, а события без вида не существуют. "
                "Разберитесь с ними вручную."
            )
        connection.execute(sa.delete(_LEAVE_TYPES).where(_LEAVE_TYPES.c.id == hours_id))
    connection.execute(
        sa.update(_LEAVE_TYPES)
        .where(_LEAVE_TYPES.c.code == _DAYS_CODE, _LEAVE_TYPES.c.name == _NEW_DAYS_NAME)
        .values(name=_OLD_DAYS_NAME)
    )
