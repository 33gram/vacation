"""create leave_requests, the table of absence requests (T-M3-01)

Revision ID: 0014
Revises: 0013
Create Date: 2026-12-07

ЧТО ЭТО. Таблица заявок на отсутствие ЛЮБОГО вида (отпуск, больничный, отгул, командировка):
одна форма на все виды, вид - `leave_type_id`. Форма, пять решённых вопросов, шестой
(`related_kind`) и измерение индексов - `plan.md` §4, абзац «Заявка» (v1.36); здесь - только то,
что выражено в схеме. Только схема: ни сервиса, ни эндпоинтов, ни данных (их пишут
`T-M3-05`/`T-M3-21`).

ЕДИНИЦЫ В СТРОКЕ НЕТ. `quantity` - дни либо часы по `leave_types.unit` ВИДА заявки: решение
заказчика (`requirements.md` раздел 13 п. 47, `T-M3-31`). Отгул у сменных - отдельный вид
`time_off_hours` (`0013`), а не колонка.

СТАТУС - пять значений, у каждого писатель (`plan.md` §4): `pending` (создание, `T-M3-05`),
`approved`/`rejected` (`T-M3-22`), `cancelled` (отзыв автором до согласования, `T-M3-07`),
`superseded` (согласованная заявка после согласования связанной переноса/отмены,
`T-M3-07`/`T-M3-08`). «Черновика» нет: `FR-REQ-001/3` даёт созданной заявке «На согласовании»
сразу, писателя у него нет. База проверяет НАБОР значений, а не переходы: переходы - сервис.

ОГРАНИЧЕНИЯ БАЗЫ (каждое имеет отрицательный контроль прогоном, `tests/modules/leave_requests`):
набор `status`, `basis`, `related_kind`; `end_date >= start_date`; `quantity > 0`;
`document_date_to >= document_date_from` при обеих заданных; `worked_date` только при основании-
компенсации; `related_request_id` и `related_kind` - вместе или оба `NULL`; заявка не ссылается на
себя; номер документа, место и цель не пустые и не из одних обычных пробельных символов
(неразрывный пробел U+00A0 и пробел нулевой ширины U+200B проверка НЕ ловит - измерено, это
граница; нормализует значения сервис). Наборы значений записаны ЛИТЕРАЛАМИ, а не
берутся из `app.models.leave_request`: миграция - замороженный снимок; расхождение с моделью ловит
`backend/tests/test_schema_drift_guard.py` (`T-M1-62`).

ЧЕГО БАЗА НЕ ВЫРАЖАЕТ (сервис): обязательность `basis` у отгула и отсутствие его у прочих видов,
места и цели у командировки, номера и дат документа у вида с документом, дату в пределах
рабочего года - в строке есть `leave_type_id`, но не код вида, а `CHECK` не читает другую таблицу.

NFR-SEC-002. ФАЙЛ подтверждающего документа и СВЕДЕНИЯ О ДИАГНОЗЕ или причине нетрудоспособности
в таблице НЕ ХРАНЯТСЯ и колонок под них нет: только номер документа и его даты (`FR-SICK-001/3`,
`FR-REQ-005`). Это не оговорка к схеме, а её свойство: поле «диагноз» в заявке завести нельзя, не
изменив требование.

АВТОР: `created_by_account_id` - `NOT NULL` и ОТДЕЛЬНО от `employee_id`: HR регистрирует
больничный от имени сотрудника (`FR-SICK-001`).

ИНДЕКСЫ (измерено, `plan.md` §4): `ix_leave_requests_employee_start` (employee_id, start_date) -
«Мои заявки» и пересечение больничного и отпуска (`FR-SICK-002`); календарь подразделения
(`FR-CAL-001`) - читатель ТОЛЬКО В ОПРЕДЕЛЁННОЙ ФОРМЕ запроса (список сотрудников и нижняя граница
`start_date`: 8,1 -> 0,83 мс; простое пересечение со списком - выигрыш мал; соединение по
подразделению - индекс не используется), числа и условие к `T-M5-01` - `plan.md` §4;
`ix_leave_requests_related_request` - частичный по `related_request_id IS NOT NULL`, читатель -
история переноса/отмены. Индекса по `status` нет, GiST по `daterange` не заведён (читателя
«период без сотрудника» нет, измерение в `plan.md`).

ЗНАЧЕНИЯ ПО УМОЛЧАНИЮ НА СТОРОНЕ БАЗЫ, объявленные и в модели (`T-M1-63`): `created_at`,
`updated_at` (`now()`), `balance_overrun_confirmed` (ложь). У `status` и `basis` умолчания нет:
писатель задаёт их явно. `updated_at` обновляет ORM (`onupdate`), прямой SQL его не трогает.

`downgrade` ОТКАЗЫВАЕТ, если в таблице есть хотя бы одна строка: заявки - данные сотрудников и
основание для записей остатка (после `T-M3-34`), тихое удаление стёрло бы их (тот же подход, что в
`0012` и `0013`; так измерено на временной базе, `docs/tasks.md`, `T-M3-01`). Без строк - снимает
индексы и таблицу. Откат базы с заявками - решение человека.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0014"
down_revision: str | None = "0013"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "leave_requests",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("employee_id", sa.Integer(), sa.ForeignKey("employees.id"), nullable=False),
        sa.Column("leave_type_id", sa.Integer(), sa.ForeignKey("leave_types.id"), nullable=False),
        sa.Column("start_date", sa.Date(), nullable=False),
        sa.Column("end_date", sa.Date(), nullable=False),
        sa.Column("quantity", sa.Numeric(7, 2), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("basis", sa.String(), nullable=True),
        sa.Column("worked_date", sa.Date(), nullable=True),
        sa.Column("trip_destination", sa.String(), nullable=True),
        sa.Column("trip_purpose", sa.String(), nullable=True),
        sa.Column("document_number", sa.String(), nullable=True),
        sa.Column("document_date_from", sa.Date(), nullable=True),
        sa.Column("document_date_to", sa.Date(), nullable=True),
        sa.Column(
            "related_request_id", sa.Integer(), sa.ForeignKey("leave_requests.id"), nullable=True
        ),
        sa.Column("related_kind", sa.String(), nullable=True),
        sa.Column(
            "balance_overrun_confirmed",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
        sa.Column(
            "created_by_account_id", sa.Integer(), sa.ForeignKey("accounts.id"), nullable=False
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'approved', 'rejected', 'cancelled', 'superseded')",
            name="ck_leave_requests_status",
        ),
        sa.CheckConstraint(
            "basis IN ('overtime_compensation', 'weekend_holiday_work', "
            "'shift_compensation', 'personal')",
            name="ck_leave_requests_basis",
        ),
        sa.CheckConstraint(
            "related_kind IN ('transfer', 'extension', 'cancellation')",
            name="ck_leave_requests_related_kind",
        ),
        sa.CheckConstraint("end_date >= start_date", name="ck_leave_requests_period"),
        sa.CheckConstraint("quantity > 0", name="ck_leave_requests_quantity_positive"),
        sa.CheckConstraint(
            "document_date_from IS NULL OR document_date_to IS NULL "
            "OR document_date_to >= document_date_from",
            name="ck_leave_requests_document_dates",
        ),
        sa.CheckConstraint(
            "worked_date IS NULL OR (basis IS NOT NULL "
            "AND basis IN ('overtime_compensation', 'weekend_holiday_work', "
            "'shift_compensation'))",
            name="ck_leave_requests_worked_date_basis",
        ),
        sa.CheckConstraint(
            "(related_request_id IS NULL) = (related_kind IS NULL)",
            name="ck_leave_requests_related_pair",
        ),
        sa.CheckConstraint(
            "related_request_id IS NULL OR related_request_id <> id",
            name="ck_leave_requests_not_self_related",
        ),
        sa.CheckConstraint(
            "document_number IS NULL OR document_number ~ '\\S'",
            name="ck_leave_requests_document_number_not_blank",
        ),
        sa.CheckConstraint(
            "trip_destination IS NULL OR trip_destination ~ '\\S'",
            name="ck_leave_requests_trip_destination_not_blank",
        ),
        sa.CheckConstraint(
            "trip_purpose IS NULL OR trip_purpose ~ '\\S'",
            name="ck_leave_requests_trip_purpose_not_blank",
        ),
    )
    op.create_index(
        "ix_leave_requests_employee_start", "leave_requests", ["employee_id", "start_date"]
    )
    op.create_index(
        "ix_leave_requests_related_request",
        "leave_requests",
        ["related_request_id"],
        postgresql_where=sa.text("related_request_id IS NOT NULL"),
    )


def downgrade() -> None:
    connection = op.get_bind()
    rows = connection.scalar(sa.text("SELECT count(*) FROM leave_requests"))
    if rows:
        raise RuntimeError(
            f"Откат невозможен: в таблице leave_requests есть заявки ({rows}); тихое удаление "
            "стёрло бы данные сотрудников. Разберитесь с ними вручную."
        )
    op.drop_index("ix_leave_requests_related_request", table_name="leave_requests")
    op.drop_index("ix_leave_requests_employee_start", table_name="leave_requests")
    op.drop_table("leave_requests")
