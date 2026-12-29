"""Кто решает за HR и кто правит остаток сотрудника (T-M3-47, `FR-APPR-002/2`, `FR-BAL-004/3`;
`requirements.md` раздел 13 п. 67, 90; `plan.md` §4, «Остаток самому себе не правят»).

Правило «решает за HR» - ОДНО (`decides_for_hr`): его берут согласование заявок
(`approvals/step_right.py`) и право править остаток. Второй копии не заводить.
"""

from __future__ import annotations

from sqlalchemy import ColumnElement, and_, exists, false, not_, select, true
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute, aliased

from app.models.account import Account
from app.models.employee import Employee
from app.modules.auth.repository import account_acts

HR_ADMIN = "hr_admin"
SYSTEM_ADMIN = "system_admin"


def decides_for_hr(
    actor: Account, employee_id: int | InstrumentedAttribute[int]
) -> ColumnElement[bool]:
    """Решает ли `actor` о сотруднике там, где решает HR: любой `hr_admin`; о самом
    HR-администраторе, когда другого действующего нет, - ещё и `system_admin` (п. 67). Своего
    сотрудника условие НЕ исключает: это делает вызывающий."""
    if actor.role == HR_ADMIN:
        return true()
    if actor.role != SYSTEM_ADMIN:
        return false()
    own, other, card = aliased(Account), aliased(Account), aliased(Employee)
    about_hr = exists().where(own.employee_id == employee_id, own.role == HR_ADMIN)
    another_hr = (
        select(other.id)
        .outerjoin(card, card.id == other.employee_id)
        .where(
            other.role == HR_ADMIN,
            other.employee_id.is_distinct_from(employee_id),
            account_acts(other, card),
        )
        .exists()
    )
    return and_(about_hr, not_(another_hr))


def is_own_card(actor: Account, employee_id: int) -> bool:
    """По связи учётной записи с карточкой, не по роли; у записи без карточки своей нет."""
    return actor.employee_id == employee_id


async def may_edit_balance(session: AsyncSession, actor: Account, employee_id: int) -> bool:
    """Вправе ли `actor` править остаток этого сотрудника: корректировкой и начальным остатком."""
    if is_own_card(actor, employee_id):
        return False
    return bool(await session.scalar(select(decides_for_hr(actor, employee_id))))


def who_edits_balance(actor: Account, employee_id: int) -> str:
    """Кто сделает то, в чём отказано `actor`; продолжение фразы «Это делает ...»."""
    if is_own_card(actor, employee_id) and actor.role == HR_ADMIN:
        return "другой HR-администратор, а если его нет - системный администратор"
    return "HR-администратор"
