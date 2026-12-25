from __future__ import annotations

import datetime
from decimal import Decimal

from sqlalchemy import (
    CheckConstraint,
    ColumnElement,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Numeric,
    false,
    func,
    or_,
    text,
)
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

# Перечисления - VARCHAR + CheckConstraint, как у `LeaveType` и `LeaveBalanceEntry`, а не нативные
# типы PostgreSQL. Только значения с задачей-писателем (`plan.md` §4, абзац «Заявка», `T-M3-01`):
# «черновика» нет - ни одна задача M3 его не пишет (`FR-REQ-001/3`: созданная заявка сразу
# «На согласовании»).
PENDING = "pending"  # создание заявки (T-M3-05, T-M3-21)
APPROVED = "approved"  # последний шаг маршрута согласован (T-M3-22)
REJECTED = "rejected"  # шаг отклонён (T-M3-22, FR-APPR-001)
CANCELLED = "cancelled"  # ОТЗЫВ автором до согласования (T-M3-07, FR-REQ-003/1)
SUPERSEDED = "superseded"  # согласованная заявка заменена согласованным переносом/отменой

LEAVE_REQUEST_STATUSES = (PENDING, APPROVED, REJECTED, CANCELLED, SUPERSEDED)

# Основание ОТГУЛА (`FR-DAYOFF-001/1`); у остальных видов `NULL`.
BASIS_OVERTIME = "overtime_compensation"  # компенсация переработки
BASIS_WEEKEND_HOLIDAY = "weekend_holiday_work"  # работа в выходной или праздничный день
BASIS_SHIFT = "shift_compensation"  # компенсация по сменному графику
BASIS_PERSONAL = "personal"  # личные обстоятельства
LEAVE_REQUEST_BASES = (BASIS_OVERTIME, BASIS_WEEKEND_HOLIDAY, BASIS_SHIFT, BASIS_PERSONAL)
# Основания, при которых имеет смысл связанная дата отработанного дня или смены (`worked_date`).
COMPENSATION_BASES = (BASIS_OVERTIME, BASIS_WEEKEND_HOLIDAY, BASIS_SHIFT)

# Вид связи заявки с исходной (`related_request_id`): перенос (`FR-REQ-004`), продление
# (`FR-SICK-002`), отмена согласованной (`FR-REQ-003/2`).
RELATED_TRANSFER = "transfer"
RELATED_EXTENSION = "extension"
RELATED_CANCELLATION = "cancellation"
LEAVE_REQUEST_RELATED_KINDS = (RELATED_TRANSFER, RELATED_EXTENSION, RELATED_CANCELLATION)
# Связанные заявки, которые отсутствием не являются: их читает `LeaveRequest.is_absence`.
NOT_ABSENCE_KINDS = (RELATED_CANCELLATION,)


def _values(values: tuple[str, ...]) -> str:
    return ", ".join(repr(value) for value in values)


class LeaveRequest(Base):
    """Заявка на отсутствие любого вида (T-M3-01, `FR-REQ-001…005`, `FR-SICK-001…003`,
    `FR-DAYOFF-001…002`). Форма и её обоснование - `plan.md` §4, абзац «Заявка».

    ЕДИНИЦЫ В СТРОКЕ НЕТ: `quantity` - дни либо часы по `leave_types.unit` ВИДА заявки
    (решение заказчика, `requirements.md` раздел 13 п. 47, `T-M3-31`).

    Модель и миграция - без сервиса и эндпоинтов (их пишут `T-M3-05`/`T-M3-21`): ограничения
    базы - набор значений, порядок дат, знак количества и связность столбцов. Что НЕ выражено и
    лежит на сервисе: переходы статусов (база проверяет только набор значений); обязательность
    `basis` у отгула и места/цели у командировки, номера документа у вида с документом (в строке
    нет кода вида, а `CHECK` не читает другую таблицу); исключение дат вне рабочего года.

    ФАЙЛ документа и сведения о диагнозе или причине нетрудоспособности НЕ хранятся - только номер
    и даты (`FR-SICK-001/3`, `NFR-SEC-002`): колонок под них нет и не будет.
    """

    __tablename__ = "leave_requests"
    __table_args__ = (
        CheckConstraint(
            f"status IN ({_values(LEAVE_REQUEST_STATUSES)})",
            name="ck_leave_requests_status",
        ),
        CheckConstraint(
            f"basis IN ({_values(LEAVE_REQUEST_BASES)})",
            name="ck_leave_requests_basis",
        ),
        CheckConstraint(
            f"related_kind IN ({_values(LEAVE_REQUEST_RELATED_KINDS)})",
            name="ck_leave_requests_related_kind",
        ),
        CheckConstraint("end_date >= start_date", name="ck_leave_requests_period"),
        # Отзыв (`T-M3-04`, `plan.md` §4): кто и когда - вместе, и заданы тогда и только тогда,
        # когда статус `cancelled` (отзыв автором до согласования - единственный писатель
        # этого статуса, `T-M3-07`).
        CheckConstraint(
            "(withdrawn_by_account_id IS NULL) = (withdrawn_at IS NULL)",
            name="ck_leave_requests_withdrawn_pair",
        ),
        CheckConstraint(
            "(status = 'cancelled') = (withdrawn_at IS NOT NULL)",
            name="ck_leave_requests_withdrawn_status",
        ),
        CheckConstraint("quantity > 0", name="ck_leave_requests_quantity_positive"),
        CheckConstraint(
            "document_date_from IS NULL OR document_date_to IS NULL "
            "OR document_date_to >= document_date_from",
            name="ck_leave_requests_document_dates",
        ),
        # Связанная дата - только при основании-компенсации: у `personal` и у заявки без
        # основания она бессмысленна. `basis IS NOT NULL` явно: `NULL IN (...)` - не ложь, и без
        # этого дата при пустом основании проходила бы.
        CheckConstraint(
            "worked_date IS NULL OR (basis IS NOT NULL "
            f"AND basis IN ({_values(COMPENSATION_BASES)}))",
            name="ck_leave_requests_worked_date_basis",
        ),
        CheckConstraint(
            "(related_request_id IS NULL) = (related_kind IS NULL)",
            name="ck_leave_requests_related_pair",
        ),
        CheckConstraint(
            "related_request_id IS NULL OR related_request_id <> id",
            name="ck_leave_requests_not_self_related",
        ),
        # Пустая строка и обычные пробельные символы (пробел, табуляция, перевод строки,
        # U+2003) - не номер, не место и не цель. НЕ ловит неразрывный пробел (U+00A0) и пробел
        # нулевой ширины (U+200B): для PostgreSQL они не-пробельные (измерено, тест
        # `test_known_boundary_...`); значения нормализует и пустые после нормализации
        # отклоняет сервис (`T-M3-05`/`T-M3-21`), регулярное выражение не усложняется.
        CheckConstraint(
            "document_number IS NULL OR document_number ~ '\\S'",
            name="ck_leave_requests_document_number_not_blank",
        ),
        CheckConstraint(
            "trip_destination IS NULL OR trip_destination ~ '\\S'",
            name="ck_leave_requests_trip_destination_not_blank",
        ),
        CheckConstraint(
            "trip_purpose IS NULL OR trip_purpose ~ '\\S'",
            name="ck_leave_requests_trip_purpose_not_blank",
        ),
        # Читатели - «Мои заявки» (T-M3-26) и пересечение больничного и отпуска одного сотрудника
        # (FR-SICK-002, T-M3-11): измерено, на 200 000 строк 8,0 -> 0,15 и 8,5 -> 0,56 мс.
        # Календарь подразделения (FR-CAL-001) - читатель ТОЛЬКО В ОПРЕДЕЛЁННОЙ ФОРМЕ запроса:
        # список сотрудников + нижняя граница start_date - 8,1 -> 0,83 мс (x10); тот же список с
        # простым пересечением (start_date <= to AND end_date >= from) - выигрыш мал и нестабилен;
        # фильтр подразделения СОЕДИНЕНИЕМ - индекс не используется (8,5 -> 7,7 мс). Синтетика,
        # равномерные данные; числа и условие к T-M5-01 - `plan.md` §4.
        Index("ix_leave_requests_employee_start", "employee_id", "start_date"),
        # Читатель - просмотр заявки и история переноса/отмены (T-M3-08, T-M3-20, T-M3-26):
        # связанные заявки исходной. Частичный: связанных заявок около 2,5 % строк.
        Index(
            "ix_leave_requests_related_request",
            "related_request_id",
            postgresql_where=text("related_request_id IS NOT NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    employee_id: Mapped[int] = mapped_column(ForeignKey("employees.id"), nullable=False)
    leave_type_id: Mapped[int] = mapped_column(ForeignKey("leave_types.id"), nullable=False)
    start_date: Mapped[datetime.date] = mapped_column(Date, nullable=False)
    # ВКЛЮЧИТЕЛЬНЫЙ последний день отсутствия (в отличие от `working_year_end` журнала): заявка
    # на один день - `end_date = start_date`.
    end_date: Mapped[datetime.date] = mapped_column(Date, nullable=False)
    # Дни или часы - по `leave_types.unit` вида заявки; отдельной колонки единицы нет.
    quantity: Mapped[Decimal] = mapped_column(Numeric(7, 2), nullable=False)
    # Без значения по умолчанию: писатель задаёт статус явно (создание - `pending`).
    status: Mapped[str] = mapped_column(nullable=False)
    # Основание ОТГУЛА (`FR-DAYOFF-001/1`); у остальных видов `NULL`. Основание НАКОПЛЕНИЯ
    # компенсации - не здесь, а в журнале остатка (`T-M3-13`).
    basis: Mapped[str | None] = mapped_column(nullable=True)
    # Связанная дата отработанного выходного дня или смены, «при наличии».
    worked_date: Mapped[datetime.date | None] = mapped_column(Date, nullable=True)
    # Командировка (`FR-DAYOFF-002/1`): место назначения и цель; обязательность по виду - сервис.
    trip_destination: Mapped[str | None] = mapped_column(nullable=True)
    trip_purpose: Mapped[str | None] = mapped_column(nullable=True)
    # Реквизиты подтверждающего документа (`FR-REQ-005`, `FR-SICK-001`): номер (напр. ЭЛН) и
    # даты. Файл и сведения о диагнозе не хранятся (`NFR-SEC-002`).
    document_number: Mapped[str | None] = mapped_column(nullable=True)
    document_date_from: Mapped[datetime.date | None] = mapped_column(Date, nullable=True)
    document_date_to: Mapped[datetime.date | None] = mapped_column(Date, nullable=True)
    # Исходная заявка и вид связи (перенос / продление / отмена); заданы только вместе.
    related_request_id: Mapped[int | None] = mapped_column(
        ForeignKey("leave_requests.id"), nullable=True
    )
    related_kind: Mapped[str | None] = mapped_column(nullable=True)
    # Автор в момент создания явно подтвердил превышение остатка (`FR-REQ-001/2`): кто и когда -
    # `created_by_account_id` и `created_at`. Метка «отпуск авансом» и подтверждение HR
    # (`FR-BAL-001/3`) - не здесь, это `T-M3-35`.
    balance_overrun_confirmed: Mapped[bool] = mapped_column(
        nullable=False, server_default=false()
    )
    # Кто создал заявку: HR создаёт от имени сотрудника (`FR-SICK-001`), поэтому не то же, что
    # `employee_id`.
    created_by_account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"), nullable=False)
    # Кто и когда ОТОЗВАЛ заявку (`FR-REQ-003`, `FR-APPR-005`: история «создал/отозвал»); создание
    # - `created_by_account_id`/`created_at`, согласование и отклонение - `approval_steps`.
    withdrawn_by_account_id: Mapped[int | None] = mapped_column(
        ForeignKey("accounts.id"), nullable=True
    )
    withdrawn_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    @hybrid_property
    def is_absence(self) -> bool:
        """«Это отсутствие» (`plan.md` §4 v1.57): заявка на ОТМЕНУ им не является, даже
        согласованная (статус тот же `approved`). ОДИН предикат на загруженную строку
        (`request.is_absence`) и на запрос (`.where(LeaveRequest.is_absence)`): обе формы читают
        `NOT_ABSENCE_KINDS`, тест сверяет их на всех видах связи. Статуса не касается: какие
        статусы ему нужны, выбирает читатель."""
        return self.related_kind not in NOT_ABSENCE_KINDS

    @is_absence.inplace.expression
    @classmethod
    def _is_absence_expression(cls) -> ColumnElement[bool]:
        # `NULL NOT IN (...)` - не истина, поэтому заявка без связи названа явно.
        return or_(cls.related_kind.is_(None), cls.related_kind.not_in(NOT_ABSENCE_KINDS))
