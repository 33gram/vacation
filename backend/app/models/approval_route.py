from __future__ import annotations

from sqlalchemy import CheckConstraint, ForeignKey, Index, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

# Роль шага маршрута: замкнутый набор (`plan.md` §4, абзац «Согласование», `T-M3-04`).
# `manager` - непосредственный руководитель сотрудника (отношение `employees.manager_id`, а не роль
# учётной записи), `hr_admin` - финальное согласование HR-администратором (`FR-APPR-001`).
ROLE_MANAGER = "manager"
ROLE_HR_ADMIN = "hr_admin"
APPROVER_ROLES = (ROLE_MANAGER, ROLE_HR_ADMIN)


def _values(values: tuple[str, ...]) -> str:
    return ", ".join(repr(value) for value in values)


class ApprovalRoute(Base):
    """Настройки маршрута согласования (`T-M3-04`, `FR-APPR-001`: «маршрут настраивается по виду
    отсутствия и подразделению»). НАСТРОЙКА, а не снимок маршрута заявки: что случилось с
    конкретной заявкой, хранят её `approval_steps` (`T-M3-16`).

    Ключ - пара (`leave_type_id`, `department_id`); `NULL` означает «любой»: (`NULL`, `NULL`) -
    маршрут по умолчанию. `NULL`-ы в уникальном индексе PostgreSQL по умолчанию РАЗЛИЧНЫ, и два
    маршрута по умолчанию прошли бы молча, поэтому `NULLS NOT DISTINCT` (PostgreSQL 15+, у нас
    16; измерено, `plan.md` §4). Какой из подходящих маршрутов выбрать, решает `T-M3-16`.
    """

    __tablename__ = "approval_routes"
    __table_args__ = (
        UniqueConstraint(
            "leave_type_id",
            "department_id",
            name="uq_approval_routes_key",
            postgresql_nulls_not_distinct=True,
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    leave_type_id: Mapped[int | None] = mapped_column(ForeignKey("leave_types.id"), nullable=True)
    department_id: Mapped[int | None] = mapped_column(ForeignKey("departments.id"), nullable=True)


class ApprovalRouteStep(Base):
    """Шаг маршрута: упорядоченный список ролей (прежний `steps_config` JSONB, `T-M3-04`):
    структура известна заранее, `CHECK` набора ролей по JSONB не сделать, а сторож дрейфа JSONB
    внутрь не видит. Есть ли в маршруте хотя бы один шаг, `CHECK` не выразит - это сервис
    (`T-M3-16`)."""

    __tablename__ = "approval_route_steps"
    __table_args__ = (
        UniqueConstraint("route_id", "step_order", name="uq_approval_route_steps_order"),
        CheckConstraint("step_order > 0", name="ck_approval_route_steps_order"),
        CheckConstraint(
            f"role IN ({_values(APPROVER_ROLES)})", name="ck_approval_route_steps_role"
        ),
        # Шаг «руководитель» в маршруте один (`FR-APPR-001`, решено заранее). Маршрут без шагов,
        # только из `hr_admin` и HR первым база не закрывает: это `T-M3-16`.
        Index(
            "uq_approval_route_steps_one_manager",
            "route_id",
            unique=True,
            postgresql_where=text("role = 'manager'"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    route_id: Mapped[int] = mapped_column(
        ForeignKey("approval_routes.id", ondelete="CASCADE"), nullable=False
    )
    step_order: Mapped[int] = mapped_column(nullable=False)
    role: Mapped[str] = mapped_column(nullable=False)
