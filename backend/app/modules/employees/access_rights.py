"""Кто меняет доступ чужой учётной записи и кто увольняет (`T-M1-68`, `FR-AUTH-002/16`-`/17`,
`FR-EMP-004/12`; `plan.md` §5.1, «Доступ чужой учётной записи»; `requirements.md` раздел 13
п. 73-75).

Правило по ролям - только здесь: его зовут сервис карточки и ответ карточки (признаки
`can_change_access`, `can_deactivate`). Кто вообще правит карточки, решает `require_roles` роутера.
"""

from __future__ import annotations

import logging

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.employee import Employee
from app.modules.auth.repository import account_acts
from app.schemas.employee import EmployeeUpdate

logger = logging.getLogger(__name__)

HR_ADMIN = "hr_admin"
SYSTEM_ADMIN = "system_admin"
ORDINARY = "employee"

# Поле запроса -> текст отказа с машиночитаемым префиксом (`CLAUDE.md` «Соглашения»).
_REFUSALS = {
    "email": "email: E-mail этой учётной записи меняет системный администратор.",
    "auth_type": "auth_type: Способ входа этой учётной записи меняет системный администратор.",
    "new_password": "new_password: Пароль этой учётной записи меняет системный администратор.",
}


class AccessChangeForbiddenError(Exception):
    """403: `actor` не вправе менять доступ этой записи; текст называет все запрещённые поля."""


class DeactivationForbiddenError(Exception):
    """403: системного администратора увольняет только системный администратор."""


class LastSystemAdminError(Exception):
    """409: увольняемый - последний действующий системный администратор."""


def may_change_access(actor: Account, account: Account) -> bool:
    """Вправе ли `actor` менять способ входа, пароль и e-mail записи `account` (и своей тоже)."""
    if actor.role == SYSTEM_ADMIN:
        return True
    return actor.role == HR_ADMIN and account.role == ORDINARY


def may_deactivate(actor: Account, account: Account) -> bool:
    if actor.role == SYSTEM_ADMIN:
        return True
    return actor.role == HR_ADMIN and account.role != SYSTEM_ADMIN


def changed_access_fields(
    employee: Employee, account: Account, payload: EmployeeUpdate
) -> list[str]:
    """Поля доступа, которые запрос меняет. `PUT` присылает карточку целиком, поэтому прежнее
    значение - не изменение; присланный пароль - изменение всегда: сравнить его не с чем."""
    changed = {
        "email": payload.email != employee.email,
        "auth_type": payload.auth_type != account.auth_type,
        "new_password": payload.new_password is not None,
    }
    return [field for field, is_changed in changed.items() if is_changed]


def require_access_change(actor: Account, account: Account, fields: list[str]) -> None:
    if fields and not may_change_access(actor, account):
        log_access_change(actor.id, account, fields, refused=True)
        raise AccessChangeForbiddenError("; ".join(_REFUSALS[field] for field in fields))


def log_access_change(
    actor_id: int, account: Account, fields: list[str], *, refused: bool = False
) -> None:
    """Одна запись на действие с записью повышенных прав, до `audit_log` (`T-M6-02`). Только
    идентификаторы и имена полей: значений, ФИО и паролей здесь быть не должно (`NFR-SEC-002`)."""
    if fields and account.role != ORDINARY:
        logger.log(
            logging.WARNING if refused else logging.INFO,
            "Privileged account access change %s: actor_account_id=%d account_id=%d fields=%s",
            "refused" if refused else "done",
            actor_id,
            account.id,
            ",".join(fields),
        )


async def require_deactivation(session: AsyncSession, actor: Account, account: Account) -> None:
    """Зовётся под `lock_management_chain`: его берёт каждая деактивация, поэтому два администратора
    не уволят друг друга одновременно."""
    if not may_deactivate(actor, account):
        raise DeactivationForbiddenError(
            "Системного администратора увольняет только системный администратор."
        )
    if account.role != SYSTEM_ADMIN:
        return
    another = (
        select(Account.id)
        .outerjoin(Employee, Employee.id == Account.employee_id)
        .where(
            Account.role == SYSTEM_ADMIN,
            Account.id != account.id,
            account_acts(Account, Employee),
        )
        .limit(1)
    )
    if await session.scalar(another) is None:
        raise LastSystemAdminError(
            "Это последний действующий системный администратор: сначала нужен другой."
        )
