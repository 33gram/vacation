"""Отказ в смене даты приёма, если отсутствие начинается раньше неё (T-M3-36, `FR-EMP-001/9`,
раздел 13 п. 86). Заявки проходят настоящий путь. Гонка с подачей и переносом -
`tests/test_concurrent_hire_date.py`."""

from __future__ import annotations

import datetime

import pytest

from app.models.account import Account
from app.models.employee import Employee
from app.modules.requests.decision import reject_leave_request
from tests.modules.auth.factories import bearer_header, make_account, make_department
from tests.modules.requests.helpers import kind_by_code, load_calendar
from tests.modules.requests.test_leave_usage import Case, D, _case, _clock

TODAY = D(2026, 11, 16)
START, HIRED = D(2026, 12, 1), D(2026, 1, 1)
LATER = D(2026, 12, 10)


class Card:
    """Карточка сотрудника с заявкой по основному виду и её правка через API."""

    def __init__(self, case: Case, client, department_id: int) -> None:
        self.case, self.session, self.client = case, case.session, client
        self.department_id = department_id

    async def employee(self) -> Employee:
        return await self.session.get_one(Employee, self.case.ctx.employee_id)

    async def put(self, hired: datetime.date, *, actor: Account | None = None, **fields):
        employee = await self.employee()
        return await self.client.put(
            f"/api/employees/{employee.id}",
            json={
                "full_name": employee.full_name,
                "personnel_number": employee.personnel_number,
                "department_id": self.department_id,
                "position": employee.position,
                "hire_date": hired.isoformat(),
                "manager_id": employee.manager_id,
                "email": employee.email,
                "work_schedule_type": employee.work_schedule_type,
                "auth_type": "ldap",
            }
            | fields,
            headers=bearer_header(actor or await self.case.actor()),
        )

    async def state(self) -> tuple:
        """Карточка, учётная запись и журнал остатка, как они стоят в сессии."""
        employee = await self.employee()
        account = await self.session.get_one(Account, self.case.ctx.own_account_id)
        entries = [
            e.id
            for kind in ("accrual", "usage", "usage_reversal", "recalculation")
            for e in await self.case.entries(kind)
        ]
        return (
            (employee.hire_date, employee.position, employee.email, employee.department_id),
            (account.auth_type, account.local_password_hash, account.must_change_password),
            entries,
        )


@pytest.fixture
async def card(db_session, api_client, monkeypatch) -> Card:
    _clock(monkeypatch, TODAY)
    await load_calendar(db_session)
    case = await _case(db_session, await kind_by_code(db_session, "annual_paid"))
    department = await make_department(db_session)
    employee = await db_session.get_one(Employee, case.ctx.employee_id)
    employee.hire_date, employee.department_id = HIRED, department.id
    employee.created_at = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
    await db_session.flush()
    return Card(case, api_client, department.id)


async def _approved(case: Case) -> None:
    await case.leave(14, START)


async def _pending(case: Case) -> None:
    await case.submit(14, START)


async def _pending_transfer(case: Case) -> None:
    """Исходная начинается позже новой даты приёма, перенос на согласовании - раньше."""
    await case.transfer(await case.leave(14, D(2027, 1, 18)), START, 14)


async def _open_cancellation(case: Case) -> None:
    """Отмена ещё не согласована: само отсутствие действует."""
    await case.cancel(await case.leave(14, START))


async def _cancelled(case: Case) -> None:
    """Исходная заменена, согласованная заявка на отмену отсутствием не является."""
    await case.approve(await case.cancel(await case.leave(14, START)))


async def _transferred(case: Case) -> None:
    await case.approve(await case.transfer(await case.leave(14, START), D(2027, 1, 18), 14))


async def _withdrawn(case: Case) -> None:
    await case.cancel(await case.submit(14, START))


async def _rejected(case: Case) -> None:
    await reject_leave_request(
        case.session,
        (await case.submit(14, START)).id,
        actor=await case.actor(case.manager_account_id),
        step_order=1,
        comment="причина",
    )


@pytest.mark.parametrize("prepare", [_approved, _pending, _pending_transfer, _open_cancellation])
async def test_an_absence_before_the_new_hire_date_is_a_409_and_changes_nothing(
    card, prepare
) -> None:
    """`FR-EMP-001/9`: отказ называет вид и даты; карточка, учётная запись и журнал прежние, хотя
    тот же запрос меняет должность и способ входа."""
    await prepare(card.case)
    await card.session.commit()
    before = await card.state()

    response = await card.put(
        LATER, position="Другая должность", auth_type="local", new_password="Zx9!quietRiver42"
    )

    assert response.status_code == 409
    assert response.json()["detail"] == (
        "hire_date: Дату приёма изменить нельзя: раньше 10.12.2026 начинаются отсутствия "
        "сотрудника: «Основной оплачиваемый отпуск» 01.12.2026 - 14.12.2026. Сначала "
        "отмените согласованные и отзовите или отклоните те, что на согласовании. Отмену ещё "
        "нужно согласовать: до этого отсутствие действует. Карточка не изменена."
    )
    # Проверка стоит до любой записи: и до отката в сессии нет ничего нового.
    assert await card.state() == before
    await card.session.rollback()
    assert await card.state() == before


@pytest.mark.parametrize("prepare", [_cancelled, _transferred, _withdrawn, _rejected])
async def test_a_request_that_is_not_in_force_does_not_hinder(card, prepare) -> None:
    await prepare(card.case)

    response = await card.put(LATER)

    assert (response.status_code, (await card.employee()).hire_date) == (200, LATER)


@pytest.mark.parametrize(
    ("hired", "status"), [(START, 200), (START + datetime.timedelta(days=1), 409)]
)
async def test_an_absence_on_the_new_hire_date_itself_does_not_hinder(card, hired, status) -> None:
    await _approved(card.case)

    assert (await card.put(hired)).status_code == status


@pytest.mark.parametrize("hired", [LATER, D(2026, 12, 5)])
async def test_an_unchanged_or_an_earlier_hire_date_is_not_checked(card, hired) -> None:
    """Записанное отсутствие уже раньше даты приёма (через Систему так не бывает): правка других
    полей и перенос даты на более раннюю проходят."""
    await _approved(card.case)
    (await card.employee()).hire_date = LATER
    await card.session.flush()

    response = await card.put(hired, position="Другая должность")

    assert response.status_code == 200
    employee = await card.employee()
    assert (employee.hire_date, employee.position) == (hired, "Другая должность")


async def test_a_dismissed_employee_is_told_about_the_used_days(card) -> None:
    """`FR-EMP-001/9`: отпуск уволенному заново не подать, поэтому отказ называет корректировку.
    Точный текст для работающего, без неё, - в тесте выше."""
    await _approved(card.case)
    await card.case.fire(D(2026, 12, 12))

    response = await card.put(LATER)

    assert response.status_code == 409
    assert response.json()["detail"].endswith(
        " Отмену ещё нужно согласовать: до этого отсутствие действует. Сотрудник уволен, подать "
        "отпуск заново нельзя: дни, использованные с 10.12.2026, после отмены внесите "
        "корректировкой остатка. Карточка не изменена."
    )


@pytest.mark.parametrize("role", ["hr_admin", "system_admin"])
async def test_every_absence_is_named_with_its_kind_to_anyone_who_edits_the_card(
    card, role
) -> None:
    """`FR-EMP-001/9`, `NFR-SEC-002`, п. 59: вид отсутствия видят обе роли."""
    await _approved(card.case)
    main = card.case.kind
    card.case.kind = sick = await kind_by_code(card.session, "sick")
    await card.case.submit(start=D(2026, 11, 17), end_date=D(2026, 11, 18))
    actor = await make_account(card.session, login=f"hire-{role}", role=role)

    detail = (await card.put(LATER, actor=actor)).json()["detail"]

    assert (
        f": «{sick.name}» 17.11.2026 - 18.11.2026, «{main.name}» 01.12.2026 - 14.12.2026. "
    ) in detail
