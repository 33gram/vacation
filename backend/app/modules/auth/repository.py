from __future__ import annotations

from collections.abc import Collection

from sqlalchemy import ARRAY, ColumnElement, Text, and_, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.employee import Employee
from app.models.ldap_settings import LdapSettings


async def get_employee_by_email(session: AsyncSession, email: str) -> Employee | None:
    result = await session.execute(
        select(Employee).where(func.lower(Employee.email) == email.lower())
    )
    return result.scalar_one_or_none()


async def get_account_by_employee_id(session: AsyncSession, employee_id: int) -> Account | None:
    result = await session.execute(select(Account).where(Account.employee_id == employee_id))
    return result.scalar_one_or_none()


async def get_account_by_login(session: AsyncSession, login: str) -> Account | None:
    result = await session.execute(select(Account).where(Account.login == login))
    return result.scalar_one_or_none()


async def emails_equal_to_service_logins(
    session: AsyncSession, emails: Collection[str]
) -> set[str]:
    """Какие из `emails` без учёта регистра совпадают с чьим-либо `accounts.login` (`T-M1-70`).
    Регистр приводит база с обеих сторон: у неё и у Python правила разные («İ»). `NUL` и суррогаты
    вызывающий отсеивает сам: драйвер их не примет."""
    if not emails:
        return set()
    email = func.unnest(cast(list(emails), ARRAY(Text))).column_valued("email")
    taken = select(Account.id).where(func.lower(Account.login) == func.lower(email)).exists()
    return set(await session.scalars(select(email).where(taken)))


async def get_active_ldap_settings(session: AsyncSession) -> LdapSettings | None:
    result = await session.execute(select(LdapSettings).where(LdapSettings.is_active.is_(True)))
    return result.scalars().first()


def account_acts(account: type[Account], card: type[Employee]) -> ColumnElement[bool]:
    """«Действующий» - одно определение на согласование (`approvals/step_right.py`) и на системных
    администраторов (`acting_system_admins` ниже): запись включена, карточка, если она есть, не
    уволена. Наличие записи обеспечивает соединение с ней."""
    return and_(account.is_active, or_(card.id.is_(None), card.employment_status == "active"))


async def acting_system_admins(session: AsyncSession) -> dict[int, str]:
    """`id` действующих системных администраторов и их способ входа, со служебными записями."""
    rows = await session.execute(
        select(Account.id, Account.auth_type)
        .outerjoin(Employee, Employee.id == Account.employee_id)
        .where(Account.role == "system_admin", account_acts(Account, Employee))
    )
    return {row.id: row.auth_type for row in rows}


async def count_active_system_admins(session: AsyncSession) -> int:
    return len(await acting_system_admins(session))


SYSTEM_AUTHOR_LABEL = "Система"
_ADMIN_AUTHOR_LABEL = "Администратор"
_USER_AUTHOR_LABEL = "Пользователь системы"


async def get_author_display_names(session: AsyncSession, account_ids: set[int]) -> dict[int, str]:
    """Подпись автора записи по аккаунту (`T-M2-11`): ФИО связанной карточки; у
    аккаунта БЕЗ карточки - НЕЙТРАЛЬНАЯ подпись (логин чужого пользователя в
    ответе рядовому сотруднику не нужен - ВЫБРАНО): «Администратор» для ролей
    `hr_admin`/`system_admin`, иначе «Пользователь системы». События без автора
    (начисляет система) подписывает вызывающий значением `SYSTEM_AUTHOR_LABEL`.
    Данные двух таблиц собирает этот модуль, слой API - нет."""
    if not account_ids:
        return {}
    rows = await session.execute(
        select(Account.id, Account.role, Employee.full_name)
        .outerjoin(Employee, Employee.id == Account.employee_id)
        .where(Account.id.in_(account_ids))
    )
    names: dict[int, str] = {}
    for row in rows:
        if row.full_name:
            names[row.id] = row.full_name
        elif row.role in ("hr_admin", "system_admin"):
            names[row.id] = _ADMIN_AUTHOR_LABEL
        else:
            names[row.id] = _USER_AUTHOR_LABEL
    return names
