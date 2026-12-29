"""Кто меняет доступ чужой учётной записи и кто увольняет (`T-M1-68`, `FR-AUTH-002/16`-`/18`,
`FR-EMP-004/12`; `plan.md` §5.1, «Доступ чужой учётной записи»; `requirements.md` раздел 13
п. 73-76).

Правило по ролям - только здесь: его зовут сервис карточки и ответ карточки (признаки
`can_change_access`, `can_deactivate`). Кто вообще правит карточки, решает `require_roles` роутера.
"""

from __future__ import annotations

import logging

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.employee import Employee
from app.modules.auth.hr_authority import HR_ADMIN, SYSTEM_ADMIN
from app.modules.auth.repository import acting_system_admins
from app.schemas.employee import EmployeeUpdate

logger = logging.getLogger(__name__)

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
    """409: не останется действующего системного администратора или такого же с локальным входом."""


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
    if fields:
        _log(actor_id, account, f"access change (fields={','.join(fields)})", refused)


def log_dismissal(actor_id: int, account: Account, *, refused: bool = False) -> None:
    _log(actor_id, account, "dismissal", refused)


def _log(actor_id: int, account: Account, action: str, refused: bool) -> None:
    """Журнал сервера до `audit_log` (`T-M6-02`): одна запись на смену способа входа, пароля или
    e-mail, на увольнение и на отказ в них по праву или по правилу последнего администратора, только
    у записи повышенных прав. Прочие отказы (занятый e-mail, дата, подчинённые) и отказ роутера по
    роли сюда не пишутся. Значений, ФИО и паролей здесь быть не должно (`NFR-SEC-002`)."""
    if account.role != ORDINARY:
        logger.log(
            logging.WARNING if refused else logging.INFO,
            "Privileged account %s %s: actor_account_id=%d account_id=%d",
            action,
            "refused" if refused else "done",
            actor_id,
            account.id,
        )


async def require_deactivation(session: AsyncSession, actor: Account, account: Account) -> None:
    """Зовётся под `lock_management_chain`: его берёт каждая деактивация, поэтому два администратора
    не уволят друг друга одновременно."""
    if not may_deactivate(actor, account):
        log_dismissal(actor.id, account, refused=True)
        raise DeactivationForbiddenError(
            "Системного администратора увольняет только системный администратор."
        )
    try:
        await _require_admins_left(session, account, dismissal=True)
    except LastSystemAdminError:
        log_dismissal(actor.id, account, refused=True)
        raise


async def require_local_admin_left(
    session: AsyncSession, actor: Account, account: Account, payload: EmployeeUpdate
) -> None:
    """`FR-AUTH-002/18` для перехода на LDAP. Зовётся под `lock_management_chain`, как и увольнение:
    `update_employee` берёт его при любом `auth_type = ldap`."""
    if account.auth_type == "local" and payload.auth_type == "ldap":
        try:
            await _require_admins_left(session, account, dismissal=False)
        except LastSystemAdminError:
            log_access_change(actor.id, account, ["auth_type"], refused=True)
            raise


async def _require_admins_left(session: AsyncSession, account: Account, *, dismissal: bool) -> None:
    """Кто останется, если `account` перестанет быть действующим администратором (`dismissal`) или
    администратором с локальным входом. Недействующая запись ничего не отнимает."""
    if account.role != SYSTEM_ADMIN:
        return
    others = await acting_system_admins(session)
    own_auth_type = others.pop(account.id, None)
    if dismissal and own_auth_type is not None and not others:
        raise LastSystemAdminError(
            "Это последний действующий системный администратор: сначала нужен другой."
        )
    if own_auth_type == "local" and "local" not in others.values():
        raise LastSystemAdminError(
            ("" if dismissal else "auth_type: ")
            + "Сначала нужен другой действующий системный администратор с локальным входом."
        )
