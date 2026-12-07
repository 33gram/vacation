from __future__ import annotations

import datetime

from sqlalchemy import CheckConstraint, Date, ForeignKey, Index
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class ApprovalDelegation(Base):
    """Делегирование согласования на период (`T-M3-04`, `FR-APPR-003`): руководитель передаёт право
    согласования заместителю - вбок, не вверх по цепочке (наследование по цепочке от этого не
    зависит и не поглощается).

    ГРАНИЦА (`plan.md` §4, абзац «Согласование», вопрос 6): пересечение делегирований одного
    руководителя по датам базой НЕ запрещено - это запрет сервиса (`T-M3-18`). Исключающее
    ограничение требует расширения `btree_gist` (первое в проекте), и сторож дрейфа не сверяет
    ограничения типа `x`; без него две одновременные записи могут обе пройти проверку сервиса
    (сервис берёт блокировку), а пересечение в обход сервиса делает выбор делегата неопределённым.
    Даты ВКЛЮЧИТЕЛЬНЫЕ: делегирование на один день - `date_to = date_from`.
    """

    __tablename__ = "approval_delegations"
    __table_args__ = (
        CheckConstraint("date_to >= date_from", name="ck_approval_delegations_period"),
        CheckConstraint(
            "delegator_employee_id <> delegate_employee_id",
            name="ck_approval_delegations_distinct",
        ),
        # Читатели - действующее делегирование руководителя на дату (при назначении шага,
        # `T-M3-18`) и проверка пересечения сервисом. Измерено в `plan.md` §4: 2,7 -> 0,24 мс на
        # 50 000 строк; на реалистичных 5 000 - 0,43 -> 0,11 мс (выигрыш в абсолюте мал).
        Index("ix_approval_delegations_delegator_from", "delegator_employee_id", "date_from"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    delegator_employee_id: Mapped[int] = mapped_column(
        ForeignKey("employees.id"), nullable=False
    )
    delegate_employee_id: Mapped[int] = mapped_column(ForeignKey("employees.id"), nullable=False)
    date_from: Mapped[datetime.date] = mapped_column(Date, nullable=False)
    date_to: Mapped[datetime.date] = mapped_column(Date, nullable=False)
