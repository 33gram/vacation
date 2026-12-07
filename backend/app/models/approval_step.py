from __future__ import annotations

import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.models.approval_route import APPROVER_ROLES

# Статус шага: только значения с писателем (`T-M3-04`). `delegated` убрано: делегирование передаёт
# право вбок (`FR-APPR-003`), заместитель закрывает шаг обычным `approved`/`rejected`, а кто
# действовал, хранит `acted_by_account_id`.
STEP_PENDING = "pending"  # шаг создан (`T-M3-16`), ждёт либо уже текущий (см. `assigned_at`)
STEP_APPROVED = "approved"  # `T-M3-22`, `/approve`
STEP_REJECTED = "rejected"  # `T-M3-22`, `/reject`, причина обязательна (`FR-APPR-001`)
APPROVAL_STEP_STATUSES = (STEP_PENDING, STEP_APPROVED, STEP_REJECTED)


def _values(values: tuple[str, ...]) -> str:
    return ", ".join(repr(value) for value in values)


class ApprovalStep(Base):
    """Шаг согласования конкретной заявки (`T-M3-04`, `FR-APPR-001…005`). Все шаги заявки создаются
    при определении маршрута сразу (`T-M3-16`): история и экран статуса показывают весь путь.

    Читатели и форма - `plan.md` §4, абзац «Согласование». Читать «На согласовании» нужно
    соединением с заявкой и фильтром её статуса `pending`: шаги, не ставшие текущими из-за
    отклонения или отзыва, остаются `pending`. Что НЕ выражено и лежит на сервисе: порядок и
    допустимость переходов статуса (база проверяет набор значений), что закрывает шаг тот, кому
    положено (адресат, вышестоящий по цепочке, заместитель по делегированию), и то, что
    предыдущий шаг закрыт до начала следующего.
    """

    __tablename__ = "approval_steps"
    __table_args__ = (
        UniqueConstraint("leave_request_id", "step_order", name="uq_approval_steps_request_order"),
        CheckConstraint("step_order > 0", name="ck_approval_steps_order"),
        CheckConstraint(
            f"status IN ({_values(APPROVAL_STEP_STATUSES)})", name="ck_approval_steps_status"
        ),
        CheckConstraint(
            f"approver_role IN ({_values(APPROVER_ROLES)})", name="ck_approval_steps_role"
        ),
        # Адресат задан тогда и только тогда, когда шаг `manager`: шаг `hr_admin` адресован роли, и
        # с адресатом он попал бы через частичный индекс в «На согласовании» постороннего.
        CheckConstraint(
            "(approver_role = 'manager') = (approver_employee_id IS NOT NULL)",
            name="ck_approval_steps_addressee_role",
        ),
        # Шаг «руководитель» в заявке один (`FR-APPR-001`).
        Index(
            "uq_approval_steps_one_manager",
            "leave_request_id",
            unique=True,
            postgresql_where=text("approver_role = 'manager'"),
        ),
        # Кто и когда действовал - вместе; шаг закрыт тогда и только тогда, когда действие записано.
        CheckConstraint(
            "(acted_at IS NULL) = (acted_by_account_id IS NULL)",
            name="ck_approval_steps_acted_pair",
        ),
        CheckConstraint(
            "(status = 'pending') = (acted_at IS NULL)", name="ck_approval_steps_acted_status"
        ),
        # Закрыть можно только ставший текущим шаг, и не раньше, чем он им стал.
        CheckConstraint(
            "acted_at IS NULL OR (assigned_at IS NOT NULL AND acted_at >= assigned_at)",
            name="ck_approval_steps_assigned_before_acted",
        ),
        # Отклонённый шаг обязан нести причину (`FR-APPR-001`); «не пустая» ловит пробелы,
        # табуляцию и перевод строки, но НЕ неразрывный пробел U+00A0 и пробел нулевой ширины
        # U+200B (граница `T-M3-01`, нормализует сервис).
        CheckConstraint(
            "status <> 'rejected' OR (comment IS NOT NULL AND comment ~ '\\S')",
            name="ck_approval_steps_reject_reason",
        ),
        CheckConstraint(
            "comment IS NULL OR comment ~ '\\S'", name="ck_approval_steps_comment_not_blank"
        ),
        # Читатель - «На согласовании» руководителя (T-M3-27): ожидающие ТЕКУЩИЕ шаги адресата,
        # с соединением заявки и фильтром её статуса. Частичный: ожидающих шагов около 3 %.
        # Измерено в `plan.md` §4 (PostgreSQL 16.15, синтетика, медиана; воркеры 0 и 2): список
        # руководителя 26 -> 0,07 и 13 -> 0,04 мс на 400 000 шагов, на 40 000 - 2,5 -> 0,05 мс.
        # Обслуживает и выборку эскалации, и список HR (выигрыш там меньше).
        Index(
            "ix_approval_steps_pending_approver",
            "approver_employee_id",
            "assigned_at",
            postgresql_where=text("status = 'pending' AND assigned_at IS NOT NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    leave_request_id: Mapped[int] = mapped_column(
        ForeignKey("leave_requests.id"), nullable=False
    )
    step_order: Mapped[int] = mapped_column(nullable=False)
    # Роль шага запоминается в шаге: маршруты - настройки, и после их правки шаг заявки должен
    # помнить, чем он был.
    approver_role: Mapped[str] = mapped_column(nullable=False)
    # АДРЕСАТ шага (кому направлен), а не тот, кто действовал.
    approver_employee_id: Mapped[int | None] = mapped_column(
        ForeignKey("employees.id"), nullable=True
    )
    status: Mapped[str] = mapped_column(nullable=False)
    # Момент, когда шаг СТАЛ ТЕКУЩИМ (срок эскалации, `FR-APPR-004`, `T-M3-19`, считается от него):
    # `NULL`, пока очередь не дошла. Умолчания нет - его задаёт писатель (`T-M3-16`, `T-M3-22`).
    assigned_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    acted_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # ФАКТИЧЕСКИ действовавший (`FR-APPR-005`): вышестоящий по цепочке или заместитель, а не
    # адресат. Учётная запись, а не сотрудник: шаг HR закрывает и администратор без карточки.
    acted_by_account_id: Mapped[int | None] = mapped_column(
        ForeignKey("accounts.id"), nullable=True
    )
    comment: Mapped[str | None] = mapped_column(nullable=True)
