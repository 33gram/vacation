"""Фиксация остатка при увольнении (`T-M1-37`, `FR-EMP-004/5`…`/10`, миграция `0012`).

Отметка `termination_closeout` записывает факт и остатка не меняет; чтение остатка уволенного
заморожено на дате увольнения. Отказ `CHECK` на ненулевую отметку проверяет
`tests/modules/balances/test_constraints.py`, гонку двух деактиваций -
`tests/test_concurrent_org_changes.py`, остановку начисления на дате увольнения -
`test_lazy_accrual.py` (`test_terminated_accrual_stops_at_the_termination_date_even_a_year_later`).
"""

from __future__ import annotations

import datetime
import itertools
from decimal import Decimal

import pytest
from sqlalchemy import select, text

from app.models.employee import Employee
from app.models.leave_balance_entry import (
    MANUAL_ADJUSTMENT,
    TERMINATION_CLOSEOUT,
    LeaveBalanceEntry,
)
from app.modules.balances.accrual import working_year_containing
from tests.business_day import seeded_business_today
from tests.modules.auth.factories import bearer_header, make_account, make_employee

TODAY = seeded_business_today()
HIRED = TODAY - datetime.timedelta(days=200)
LEFT = TODAY - datetime.timedelta(days=30)
_seq = itertools.count(1)


async def _staff(db_session, *, hired: datetime.date = HIRED):
    """Увольняемый (с учётной записью) и HR, который увольняет."""
    n = next(_seq)
    employee = await make_employee(db_session, email=f"closeout-{n}@company.local")
    employee.hire_date = hired
    employee.created_at = datetime.datetime(hired.year, hired.month, hired.day, tzinfo=datetime.UTC)
    await make_account(db_session, employee_id=employee.id, role="employee", auth_type="ldap")
    holder = await make_employee(db_session, email=f"closeout-hr-{n}@company.local")
    admin = await make_account(db_session, employee_id=holder.id, role="hr_admin")
    return employee, admin


async def _deactivate(api_client, employee_id: int, admin, on: datetime.date):
    return await api_client.post(
        f"/api/employees/{employee_id}/deactivate",
        json={"termination_date": on.isoformat()},
        headers=bearer_header(admin),
    )


async def _read(api_client, employee_id: int, admin, as_of: datetime.date | None = None) -> dict:
    response = await api_client.get(
        f"/api/employees/{employee_id}/balances",
        params={} if as_of is None else {"as_of": as_of.isoformat()},
        headers=bearer_header(admin),
    )
    assert response.status_code == 200, response.text
    return response.json()


def _main(body: dict) -> dict:
    return next(item for item in body["balances"] if item["code"] == "annual_paid")


async def _events(db_session, employee_id: int) -> list[LeaveBalanceEntry]:
    result = await db_session.execute(
        select(LeaveBalanceEntry)
        .where(LeaveBalanceEntry.employee_id == employee_id)
        .order_by(LeaveBalanceEntry.id)
    )
    return list(result.scalars())


async def _journal(db_session, employee_id: int) -> list[tuple[int, str, Decimal]]:
    events = await _events(db_session, employee_id)
    return [(e.id, e.entry_type, e.quantity) for e in events]


async def _marks(db_session, employee_id: int) -> list[LeaveBalanceEntry]:
    events = await _events(db_session, employee_id)
    return [e for e in events if e.entry_type == TERMINATION_CLOSEOUT]


async def _adjust(db_session, employee, admin, quantity: str, on: datetime.date) -> None:
    leave_type_id = await db_session.scalar(
        text("SELECT id FROM leave_types WHERE code = 'annual_paid'")
    )
    start, end = working_year_containing(employee.hire_date, on)
    db_session.add(
        LeaveBalanceEntry(
            employee_id=employee.id,
            leave_type_id=leave_type_id,
            working_year_start=start,
            working_year_end=end,
            entry_type=MANUAL_ADJUSTMENT,
            quantity=Decimal(quantity),
            entry_date=on,
            reason="Тестовая корректировка",
            actor_account_id=admin.id,
        )
    )
    await db_session.flush()


async def test_fr_emp_004_5_deactivation_writes_one_mark_with_the_date_author_and_year(
    db_session, api_client
) -> None:
    # FR-EMP-004/5. Других событий по сотруднику нет - отметка всё равно пишется.
    employee, admin = await _staff(db_session)
    employee_id = employee.id

    response = await _deactivate(api_client, employee_id, admin, LEFT)

    assert response.status_code == 200
    (mark,) = await _events(db_session, employee_id)
    year_start, year_end = working_year_containing(HIRED, LEFT)
    assert (mark.entry_type, mark.quantity, mark.entry_date) == (TERMINATION_CLOSEOUT, 0, LEFT)
    assert (mark.working_year_start, mark.working_year_end) == (year_start, year_end)
    assert mark.actor_account_id == admin.id
    assert f"{LEFT:%d.%m.%Y}" in mark.reason

    # повторная деактивация отклоняется и второй отметки не даёт
    again = await _deactivate(api_client, employee_id, admin, LEFT)
    assert again.status_code == 400
    assert len(await _marks(db_session, employee_id)) == 1


async def test_fr_emp_004_6_the_mark_changes_no_balance(db_session, api_client) -> None:
    # FR-EMP-004/6: остаток на дату увольнения до и после деактивации один и тот же.
    employee, admin = await _staff(db_session)
    employee_id = employee.id
    before = _main(await _read(api_client, employee_id, admin, LEFT))
    assert Decimal(before["total_balance"]) > 0  # есть что не потерять

    await _deactivate(api_client, employee_id, admin, LEFT)
    after = _main(await _read(api_client, employee_id, admin, LEFT))

    assert (after["balance"], after["total_balance"]) == (
        before["balance"],
        before["total_balance"],
    )


async def test_fr_emp_004_6_a_balance_of_exactly_zero_is_marked_like_any_other(
    db_session, api_client
) -> None:
    # FR-EMP-004/6, прежний дефект: `quantity <> 0` не давал записать фиксацию при нуле.
    employee, admin = await _staff(db_session)
    employee_id = employee.id
    await _adjust(db_session, employee, admin, "10", LEFT)
    earned = Decimal(_main(await _read(api_client, employee_id, admin, LEFT))["total_balance"])
    await _adjust(db_session, employee, admin, str(-earned), LEFT)

    response = await _deactivate(api_client, employee_id, admin, LEFT)

    assert response.status_code == 200
    assert len(await _marks(db_session, employee_id)) == 1
    assert Decimal(_main(await _read(api_client, employee_id, admin))["total_balance"]) == 0


async def test_fr_emp_004_7_a_negative_balance_stays_negative_and_does_not_refuse(
    db_session, api_client
) -> None:
    # FR-EMP-004/7: отпуск авансом - фиксация ничего не прощает.
    employee, admin = await _staff(db_session)
    employee_id = employee.id
    earned = Decimal(_main(await _read(api_client, employee_id, admin, LEFT))["total_balance"])
    await _adjust(db_session, employee, admin, str(-(earned + 3)), LEFT)

    response = await _deactivate(api_client, employee_id, admin, LEFT)

    assert response.status_code == 200
    body = await _read(api_client, employee_id, admin)
    assert Decimal(_main(body)["total_balance"]) == Decimal("-3")
    assert (await _marks(db_session, employee_id))[0].quantity == 0
    events = await _events(db_session, employee_id)
    assert [e.quantity for e in events if e.entry_type == MANUAL_ADJUSTMENT] == [-(earned + 3)]


async def test_fr_emp_004_8_a_read_years_later_answers_for_the_termination_date(
    db_session, api_client
) -> None:
    # FR-EMP-004/8: любая дата позже увольнения читается как дата увольнения, и ответ это называет.
    employee, admin = await _staff(db_session)
    employee_id = employee.id
    await _deactivate(api_client, employee_id, admin, LEFT)
    at_left = await _read(api_client, employee_id, admin, LEFT)

    far = await _read(api_client, employee_id, admin, TODAY + datetime.timedelta(days=3 * 365))
    default = await _read(api_client, employee_id, admin)

    assert (at_left["capped_at_termination"], at_left["as_of"]) == (False, LEFT.isoformat())
    for body in (far, default):
        assert body["capped_at_termination"] is True
        assert body["termination_date"] == body["as_of"] == LEFT.isoformat()
        assert body["is_forecast"] is False
        assert body["balances"] == at_left["balances"]  # ни выдуманного года, ни прогноза
    year_start, year_end = working_year_containing(HIRED, LEFT)
    assert _main(far)["working_year_start"] == year_start.isoformat()
    assert _main(far)["working_year_end"] == year_end.isoformat()
    # дата раньше увольнения не ограничивается
    earlier = await _read(api_client, employee_id, admin, LEFT - datetime.timedelta(days=1))
    assert earlier["capped_at_termination"] is False
    assert earlier["as_of"] == (LEFT - datetime.timedelta(days=1)).isoformat()


async def test_fr_emp_004_8_an_active_employee_is_not_capped(db_session, api_client) -> None:
    # FR-EMP-004/8, обратное: у работающего ничего не ограничивается.
    employee, admin = await _staff(db_session)

    body = await _read(api_client, employee.id, admin)

    assert body["termination_date"] is None
    assert (body["capped_at_termination"], body["has_termination_closeout"]) == (False, False)


async def test_fr_emp_004_9_a_future_termination_date_is_marked_now_and_read_as_a_forecast(
    db_session, api_client
) -> None:
    # FR-EMP-004/9: отметка пишется сразу, числа в журнале нет; чтение на дату увольнения -
    # прогноз, пока она не наступила.
    employee, admin = await _staff(db_session)
    employee_id = employee.id
    future = TODAY + datetime.timedelta(days=90)

    await _deactivate(api_client, employee_id, admin, future)
    (mark,) = await _marks(db_session, employee_id)
    assert (mark.quantity, mark.entry_date) == (0, future)

    body = await _read(api_client, employee_id, admin, future)
    assert (body["is_forecast"], body["capped_at_termination"]) == (True, False)
    assert Decimal(_main(body)["forecast_accrual"]) > 0
    # прогноз не записан: в журнале кроме отметки нет событий позже бизнес-дня
    events = await _events(db_session, employee_id)
    assert [e for e in events if e.entry_date > TODAY] == [mark]

    beyond = await _read(api_client, employee_id, admin, future + datetime.timedelta(days=400))
    assert (beyond["is_forecast"], beyond["capped_at_termination"]) == (True, True)
    assert beyond["balances"] == body["balances"]

    today = await _read(api_client, employee_id, admin)  # без даты - записанное на сегодня
    assert (today["is_forecast"], today["capped_at_termination"]) == (False, False)


async def test_fr_emp_004_9_once_the_date_has_come_the_forecast_mark_is_gone(
    db_session, api_client
) -> None:
    # FR-EMP-004/9. Часы не переводятся: «дата наступила» - увольнение сегодняшним днём.
    employee, admin = await _staff(db_session)
    employee_id = employee.id

    await _deactivate(api_client, employee_id, admin, TODAY)
    body = await _read(api_client, employee_id, admin, TODAY)

    assert body["is_forecast"] is False
    assert _main(body)["forecast_accrual"] is None


async def test_fr_emp_004_10_the_answer_tells_whether_the_closeout_mark_exists(
    db_session, api_client
) -> None:
    # FR-EMP-004/10: карточка называет остаток зафиксированным только при отметке. У
    # деактивированного до `T-M1-37` (статус и дата есть, отметки нет) - признак ложь.
    employee, admin = await _staff(db_session)
    employee_id = employee.id
    employee.employment_status = "terminated"
    employee.termination_date = LEFT
    await db_session.flush()
    assert (await _read(api_client, employee_id, admin))["has_termination_closeout"] is False

    marked, other_admin = await _staff(db_session)
    await _deactivate(api_client, marked.id, other_admin, LEFT)

    assert (await _read(api_client, marked.id, other_admin))["has_termination_closeout"] is True


async def test_the_mark_does_not_block_a_later_hire_date_correction(
    db_session, api_client
) -> None:
    # `T-M1-37`: нулевая отметка в исчезающем рабочем году не мешает пересчёту (`FR-BAL-003`),
    # иначе дату приёма уволенного было бы нельзя исправить никогда.
    employee, admin = await _staff(db_session)
    employee_id = employee.id
    await _read(api_client, employee_id, admin)  # начисление есть
    await _deactivate(api_client, employee_id, admin, LEFT)
    card = (
        await api_client.get(f"/api/employees/{employee_id}", headers=bearer_header(admin))
    ).json()
    department = await db_session.scalar(
        text("INSERT INTO departments (name) VALUES ('Отдел фиксации') RETURNING id")
    )
    payload = {
        key: card[key]
        for key in (
            "full_name",
            "personnel_number",
            "position",
            "manager_id",
            "email",
            "work_schedule_type",
            "leave_category",
        )
    }
    payload |= {
        "department_id": department,
        "auth_type": "ldap",
        "hire_date": (HIRED + datetime.timedelta(days=10)).isoformat(),
    }

    response = await api_client.put(
        f"/api/employees/{employee_id}", json=payload, headers=bearer_header(admin)
    )

    assert response.status_code == 200, response.text
    assert len(await _marks(db_session, employee_id)) == 1


async def _adjust_via_api(api_client, employee_id: int, admin, leave_type_id: int, **extra):
    return await api_client.post(
        f"/api/employees/{employee_id}/balances/adjust",
        json={"leave_type_id": leave_type_id, "quantity": "5", "reason": "Исправление"} | extra,
        headers=bearer_header(admin),
    )


async def _dismissed_with_type(db_session, api_client, on: datetime.date = LEFT):
    employee, admin = await _staff(db_session)
    employee_id = employee.id
    assert (await _deactivate(api_client, employee_id, admin, on)).status_code == 200
    leave_type_id = _main(await _read(api_client, employee_id, admin, on))["leave_type_id"]
    return employee_id, admin, leave_type_id


async def test_fr_bal_004_2_a_correction_after_the_termination_date_is_refused_and_leaves_no_event(
    db_session, api_client
) -> None:
    # FR-BAL-004/2 (раздел 13 п. 45): дата позже даты увольнения - 400 с префиксом поля, и до
    # любой записи: журнал и остаток те же. Дата в пределах бизнес-дня, поэтому это именно новый
    # отказ, а не «не в будущем».
    employee_id, admin, leave_type_id = await _dismissed_with_type(db_session, api_client)
    before = await _journal(db_session, employee_id)
    frozen = _main(await _read(api_client, employee_id, admin))["total_balance"]
    after_left = LEFT + datetime.timedelta(days=1)

    response = await _adjust_via_api(
        api_client, employee_id, admin, leave_type_id, entry_date=after_left.isoformat()
    )

    assert response.status_code == 400
    detail = response.json()["detail"]
    assert detail.startswith("entry_date: ")
    assert f"{LEFT:%d.%m.%Y}" in detail
    assert await _journal(db_session, employee_id) == before
    assert _main(await _read(api_client, employee_id, admin))["total_balance"] == frozen


async def test_fr_bal_004_2_the_termination_date_itself_and_earlier_are_accepted_and_visible(
    db_session, api_client
) -> None:
    # FR-BAL-004/2: граница включена; раньше - тоже можно. Обе корректировки входят в остаток
    # на дату увольнения (в отличие от события позже неё).
    employee_id, admin, leave_type_id = await _dismissed_with_type(db_session, api_client)
    frozen = Decimal(_main(await _read(api_client, employee_id, admin))["total_balance"])

    exact = await _adjust_via_api(
        api_client, employee_id, admin, leave_type_id, entry_date=LEFT.isoformat()
    )
    earlier = await _adjust_via_api(
        api_client,
        employee_id,
        admin,
        leave_type_id,
        entry_date=(LEFT - datetime.timedelta(days=5)).isoformat(),
    )

    assert (exact.status_code, earlier.status_code) == (200, 200)
    now = Decimal(_main(await _read(api_client, employee_id, admin))["total_balance"])
    assert now == frozen + 10


async def test_fr_bal_004_2_the_default_date_of_a_dismissed_employee_is_the_termination_date(
    db_session, api_client
) -> None:
    # FR-BAL-004/2: дата не указана - у уволенного это дата увольнения, и корректировка видна в
    # замороженном остатке (с бизнес-днём по умолчанию её бы отклонили).
    employee_id, admin, leave_type_id = await _dismissed_with_type(db_session, api_client)
    frozen = Decimal(_main(await _read(api_client, employee_id, admin))["total_balance"])

    response = await _adjust_via_api(api_client, employee_id, admin, leave_type_id)

    assert response.status_code == 200
    adjustment = [
        e for e in await _events(db_session, employee_id) if e.entry_type == MANUAL_ADJUSTMENT
    ]
    assert [e.entry_date for e in adjustment] == [LEFT]
    now = Decimal(_main(await _read(api_client, employee_id, admin))["total_balance"])
    assert now == frozen + 5


async def test_fr_bal_004_2_an_active_employee_and_a_future_termination_date_keep_today(
    db_session, api_client
) -> None:
    # FR-BAL-004/2: работающего правило не касается; дата увольнения в будущем даёт умолчание
    # бизнес-день (дата увольнения была бы «в будущем»).
    employee, admin = await _staff(db_session)
    leave_type_id = _main(await _read(api_client, employee.id, admin))["leave_type_id"]
    active = await _adjust_via_api(api_client, employee.id, admin, leave_type_id)
    assert active.status_code == 200

    leaving, other_admin = await _staff(db_session)
    await _deactivate(api_client, leaving.id, other_admin, TODAY + datetime.timedelta(days=90))
    future = await _adjust_via_api(api_client, leaving.id, other_admin, leave_type_id)
    assert future.status_code == 200

    for employee_id in (employee.id, leaving.id):
        dates = [
            e.entry_date
            for e in await _events(db_session, employee_id)
            if e.entry_type == MANUAL_ADJUSTMENT
        ]
        assert dates == [TODAY]


async def test_known_boundary_an_event_after_the_termination_date_is_not_in_the_frozen_state(
    db_session, api_client
) -> None:
    # ГРАНИЦА (раздел 13 п. 44), закреплена измерением: через API событие позже даты увольнения
    # больше не создать (`FR-BAL-004/2`), но записанное ДО этого решения или прямой вставкой в
    # журнале остаётся и в замороженное состояние не входит.
    employee, admin = await _staff(db_session)
    employee_id = employee.id
    await _deactivate(api_client, employee_id, admin, LEFT)
    frozen = Decimal(_main(await _read(api_client, employee_id, admin))["total_balance"])

    await _adjust(db_session, employee, admin, "5", TODAY)  # прямая вставка, в обход сервиса

    assert Decimal(_main(await _read(api_client, employee_id, admin))["total_balance"]) == frozen
    assert (await _events(db_session, employee_id))[-1].entry_date == TODAY


async def test_the_service_refuses_a_correction_after_the_termination_date_before_any_write(
    db_session, api_client
) -> None:
    # FR-BAL-004/2 на уровне сервиса: отказ стоит ДО добавления события в сессию, поэтому
    # повторный вызов с верной датой после отказа работает в той же сессии.
    from app.modules.balances.service import BalanceEntryError, adjust_balance

    employee_id, admin, leave_type_id = await _dismissed_with_type(db_session, api_client)
    start, end = working_year_containing(HIRED, LEFT)
    common = {
        "employee_id": employee_id,
        "leave_type_id": leave_type_id,
        "working_year_start": start,
        "working_year_end": end,
        "quantity": Decimal(1),
        "reason": "Тест",
        "actor_account_id": admin.id,
    }
    count = len(await _events(db_session, employee_id))

    try:
        await adjust_balance(
            db_session, **common, entry_date=LEFT + datetime.timedelta(days=1)
        )
    except BalanceEntryError as error:
        assert str(error).startswith("entry_date: ")
    else:
        raise AssertionError("отказа нет")
    assert len(await _events(db_session, employee_id)) == count
    await adjust_balance(db_session, **common, entry_date=LEFT)
    assert len(await _events(db_session, employee_id)) == count + 1


async def _put_hire_date(db_session, api_client, employee_id: int, admin, hire: datetime.date):
    """PUT карточки с полным составом полей и новой датой приёма (как шлёт форма)."""
    card = (
        await api_client.get(f"/api/employees/{employee_id}", headers=bearer_header(admin))
    ).json()
    department = await db_session.scalar(
        text("INSERT INTO departments (name) VALUES (:name) RETURNING id"),
        {"name": f"Отдел {next(_seq)}"},
    )
    payload = {
        key: card[key]
        for key in (
            "full_name",
            "personnel_number",
            "position",
            "manager_id",
            "email",
            "work_schedule_type",
            "leave_category",
        )
    }
    payload |= {"department_id": department, "auth_type": "ldap", "hire_date": hire.isoformat()}
    return await api_client.put(
        f"/api/employees/{employee_id}", json=payload, headers=bearer_header(admin)
    )


async def test_fr_emp_004_3_a_hire_date_after_the_termination_date_is_refused_and_writes_nothing(
    db_session, api_client
) -> None:
    # FR-EMP-004/3, второй путь (ревью PR #207): правка даты приёма уволенного позже даты
    # увольнения отклоняется с префиксом `hire_date:` и датой увольнения в тексте - ДО записи
    # карточки и ДО пересчёта: ни карточка, ни журнал (события пересчёта) не изменены.
    employee, admin = await _staff(db_session)
    employee_id = employee.id
    await _read(api_client, employee_id, admin)  # начисление есть, пересчёту есть что закрывать
    await _deactivate(api_client, employee_id, admin, LEFT)
    events_before = await _journal(db_session, employee_id)
    balance_before = _main(await _read(api_client, employee_id, admin, LEFT))["total_balance"]

    response = await _put_hire_date(
        db_session, api_client, employee_id, admin, LEFT + datetime.timedelta(days=1)
    )

    assert response.status_code == 400
    detail = response.json()["detail"]
    assert detail.startswith("hire_date: ")
    assert f"{LEFT:%d.%m.%Y}" in detail
    row_hire = await db_session.scalar(select(Employee.hire_date).where(Employee.id == employee_id))
    assert row_hire == HIRED
    assert await _journal(db_session, employee_id) == events_before
    after = _main(await _read(api_client, employee_id, admin, LEFT))["total_balance"]
    assert after == balance_before


async def test_fr_emp_004_3_a_hire_date_equal_to_the_termination_date_is_accepted(
    db_session, api_client
) -> None:
    # FR-EMP-004/3: граница включена (дата приёма = дата увольнения), как у деактивации.
    employee, admin = await _staff(db_session)
    employee_id = employee.id
    await _deactivate(api_client, employee_id, admin, LEFT)

    response = await _put_hire_date(db_session, api_client, employee_id, admin, LEFT)

    assert response.status_code == 200, response.text
    assert response.json()["hire_date"] == LEFT.isoformat()


async def test_fr_emp_004_3_an_active_employee_hire_date_edit_is_not_touched(
    db_session, api_client
) -> None:
    # FR-EMP-004/3: у работающего даты увольнения нет, правка даты приёма идёт как раньше.
    employee, admin = await _staff(db_session)

    response = await _put_hire_date(
        db_session, api_client, employee.id, admin, HIRED + datetime.timedelta(days=10)
    )

    assert response.status_code == 200, response.text


async def _insert_late_events(db_session, employee, admin, on: datetime.date) -> None:
    """События ПОЗЖЕ даты увольнения прямой вставкой (через API такое уже не создать,
    `FR-BAL-004/2`): корректировка и начисление, чтобы проверить заморозку каждой части ответа."""
    leave_type_id = await db_session.scalar(
        text("SELECT id FROM leave_types WHERE code = 'annual_paid'")
    )
    start, end = working_year_containing(employee.hire_date, on)
    for entry_type, quantity, reason, actor in (
        (MANUAL_ADJUSTMENT, "7", "Позже увольнения", admin.id),
        ("accrual", "3", None, None),
    ):
        db_session.add(
            LeaveBalanceEntry(
                employee_id=employee.id,
                leave_type_id=leave_type_id,
                working_year_start=start,
                working_year_end=end,
                entry_type=entry_type,
                quantity=Decimal(quantity),
                entry_date=on,
                reason=reason,
                actor_account_id=actor,
            )
        )
    await db_session.flush()


@pytest.mark.parametrize("part", ["history", "accrual_years", "balance", "total_balance"])
async def test_fr_emp_004_8_every_part_of_the_answer_is_frozen_at_the_termination_date(
    db_session, api_client, part: str
) -> None:
    # FR-EMP-004/8 (ревью PR #207, находка 3): заморозку держит КАЖДАЯ часть ответа, а не
    # только `total_balance`. События позже увольнения вставлены прямо; чтение на далёкую дату
    # даёт те же история, начисления по годам, остаток года и сумму, что чтение на дату
    # увольнения до вставки. Параметр - часть, которую красит своя мутация `as_of=requested`.
    employee, admin = await _staff(db_session)
    employee_id = employee.id
    await _deactivate(api_client, employee_id, admin, LEFT)
    at_left = _main(await _read(api_client, employee_id, admin, LEFT))
    assert at_left["history"] and at_left["accrual_years"]  # есть что сравнивать

    await _insert_late_events(db_session, employee, admin, TODAY)
    far = await _read(api_client, employee_id, admin, TODAY + datetime.timedelta(days=3 * 365))

    assert far["capped_at_termination"] is True
    assert _main(far)[part] == at_left[part]


async def test_fr_emp_004_8_the_limit_of_the_date_comes_before_the_forecast_horizon(
    db_session, api_client
) -> None:
    # FR-EMP-004/8 и /9 (ревью PR #207, находка 4): уволенный в прошлом, `as_of` дальше пяти
    # лет - 200 и ответ дан на дату увольнения; предел горизонта применяется к ЭТОЙ дате, а не к
    # запрошенной.
    employee, admin = await _staff(db_session)
    await _deactivate(api_client, employee.id, admin, LEFT)

    body = await _read(api_client, employee.id, admin, TODAY + datetime.timedelta(days=6 * 366))

    assert body["capped_at_termination"] is True
    assert body["as_of"] == LEFT.isoformat()
    assert body["is_forecast"] is False


async def test_fr_emp_004_9_a_termination_date_beyond_the_horizon_refuses_its_own_balance(
    db_session, api_client
) -> None:
    # ИЗМЕРЕНИЕ границы `FR-EMP-004/9` («в том числе его предел горизонта»): дата увольнения
    # дальше пяти лет вперёд допустима (`FR-EMP-004/3`), но чтение остатка НА неё - отказ
    # прогноза 400, в том числе когда запрошена ещё более поздняя дата (ответ дан бы на дату
    # увольнения). Чтение без даты - записанное на сегодня, 200. Новых отказов нет.
    employee, admin = await _staff(db_session)
    employee_id = employee.id
    far = TODAY + datetime.timedelta(days=6 * 366)
    assert (await _deactivate(api_client, employee_id, admin, far)).status_code == 200

    for as_of in (far, far + datetime.timedelta(days=400)):
        response = await api_client.get(
            f"/api/employees/{employee_id}/balances",
            params={"as_of": as_of.isoformat()},
            headers=bearer_header(admin),
        )
        assert response.status_code == 400
        assert response.json()["detail"].startswith("as_of: ")

    default = await _read(api_client, employee_id, admin)
    assert (default["is_forecast"], default["capped_at_termination"]) == (False, False)


async def test_known_boundary_an_adjustment_made_before_the_deactivation_may_fall_after_the_date(
    db_session, api_client
) -> None:
    # ГРАНИЦА (ревью PR #207, находка 7, измерено): это НЕ гонка, а последовательность без неё.
    # Корректировка работающего сотрудника датирована бизнес-днём, потом его увольняют ЗАДНИМ
    # числом (дата увольнения раньше): событие оказывается позже даты увольнения и в замороженный
    # остаток не входит. Отказ `FR-BAL-004/2` его не касается - на момент записи сотрудник
    # работал. Параллельная деактивация даёт тот же результат по тому же механизму.
    employee, admin = await _staff(db_session)
    employee_id = employee.id
    leave_type_id = _main(await _read(api_client, employee_id, admin))["leave_type_id"]
    done = await _adjust_via_api(api_client, employee_id, admin, leave_type_id)
    assert done.status_code == 200
    await _deactivate(api_client, employee_id, admin, LEFT)
    late = [
        e
        for e in await _events(db_session, employee_id)
        if e.entry_type == MANUAL_ADJUSTMENT and e.entry_date > LEFT
    ]
    assert [e.entry_date for e in late] == [TODAY]

    frozen = await _read(api_client, employee_id, admin)
    assert all(item["entry_date"] <= LEFT.isoformat() for item in _main(frozen)["history"])


async def _deactivate_json(api_client, employee_id: int, admin, on: datetime.date) -> dict:
    response = await _deactivate(api_client, employee_id, admin, on)
    assert response.status_code == 200, response.text
    return response.json()


async def _late_types(db_session, employee_id: int, on: datetime.date) -> list[str]:
    events = await _events(db_session, employee_id)
    return sorted(e.entry_type for e in events if e.entry_date > on)


async def _insert_event(
    db_session, employee, admin, entry_type: str, quantity: str, on: datetime.date
) -> None:
    """Событие напрямую, в рабочий год даты `on`: типы, которые через API позже даты увольнения
    не создать (начальный остаток, пересчёт)."""
    leave_type_id = await db_session.scalar(
        text("SELECT id FROM leave_types WHERE code = 'annual_paid'")
    )
    start, end = working_year_containing(employee.hire_date, on)
    needs_reason = entry_type in ("manual_adjustment", "recalculation")
    db_session.add(
        LeaveBalanceEntry(
            employee_id=employee.id,
            leave_type_id=leave_type_id,
            working_year_start=start,
            working_year_end=end,
            entry_type=entry_type,
            quantity=Decimal(quantity),
            entry_date=on,
            reason="Тест" if needs_reason else None,
            actor_account_id=admin.id if entry_type != "accrual" else None,
        )
    )
    await db_session.flush()


async def test_fr_emp_004_11_the_review_sequence_gives_one_warning_not_two(
    db_session, api_client
) -> None:
    # FR-EMP-004/11 (решение заказчика, раздел 13 п. 46, уточнено измерением): последовательность
    # ревью - корректировка работающего датирована бизнес-днём, потом увольнение ЗАДНИМ числом.
    # В журнале позже даты остаются шаг начисления И ручная корректировка (измерено: `accrual`
    # 30.11 и `manual_adjustment` 02.12 при дате увольнения 02.11); предупреждение называет ОДИН:
    # автоматическое начисление не считается. Деактивация проходит, остаток на дату не меняется.
    employee, admin = await _staff(db_session)
    employee_id = employee.id
    leave_type_id = _main(await _read(api_client, employee_id, admin))["leave_type_id"]
    at_left = _main(await _read(api_client, employee_id, admin, LEFT))["total_balance"]
    adjusted = await _adjust_via_api(api_client, employee_id, admin, leave_type_id)
    assert adjusted.status_code == 200  # работающему: датировано бизнес-днём

    body = await _deactivate_json(api_client, employee_id, admin, LEFT)

    late = await _late_types(db_session, employee_id, LEFT)
    assert late.count("manual_adjustment") == 1
    assert "accrual" in late  # шаг начисления тоже позже даты - и именно он не считается
    assert set(late) <= {"manual_adjustment", "accrual", "recalculation"}
    assert body["employment_status"] == "terminated"
    assert body["events_after_termination"] == 1
    assert len(await _marks(db_session, employee_id)) == 1  # деактивация прошла целиком
    read = await _read(api_client, employee_id, admin)
    assert read["events_after_termination"] == 1
    assert _main(read)["total_balance"] == at_left  # события в остаток не входят


async def test_fr_emp_004_11_a_backdated_termination_without_manual_records_gives_no_warning(
    db_session, api_client
) -> None:
    # FR-EMP-004/11, ГЛАВНЫЙ случай фильтра: увольнение задним числом БЕЗ ручных записей. Шаг
    # начисления после даты в журнале есть (записан, пока сотрудник работал), но предупреждения
    # нет - ни в ответе деактивации, ни в ответе остатка.
    employee, admin = await _staff(db_session)
    employee_id = employee.id
    await _read(api_client, employee_id, admin)  # начисление до сегодняшнего дня записано
    assert "accrual" in [
        e.entry_type for e in await _events(db_session, employee_id) if e.entry_date > LEFT
    ]

    body = await _deactivate_json(api_client, employee_id, admin, LEFT)

    assert set(await _late_types(db_session, employee_id, LEFT)) == {"accrual"}  # только оно
    assert body["events_after_termination"] == 0
    assert (await _read(api_client, employee_id, admin))["events_after_termination"] == 0


async def test_fr_emp_004_11_there_is_no_warning_without_events_after_the_termination_date(
    db_session, api_client
) -> None:
    # FR-EMP-004/11, обратное: событий позже даты нет вовсе - 0. Увольнение сегодняшним днём.
    employee, admin = await _staff(db_session)
    employee_id = employee.id
    assert (await _read(api_client, employee_id, admin))["events_after_termination"] == 0

    body = await _deactivate_json(api_client, employee_id, admin, TODAY)

    assert await _late_types(db_session, employee_id, TODAY) == []
    assert body["events_after_termination"] == 0
    assert (await _read(api_client, employee_id, admin))["events_after_termination"] == 0


async def test_fr_emp_004_11_the_warning_counts_every_kind_except_the_automatic_ones(
    db_session, api_client
) -> None:
    # FR-EMP-004/11: считаются корректировка и начальный остаток (и будущие `usage`), не
    # считаются начисление и пересчёт - даже вставленные напрямую позже даты. Остаток уволенного
    # нулей не получает: события в замороженное состояние не входят.
    employee, admin = await _staff(db_session)
    employee_id = employee.id
    await _read(api_client, employee_id, admin)
    await _deactivate_json(api_client, employee_id, admin, LEFT)
    assert (await _read(api_client, employee_id, admin))["events_after_termination"] == 0

    await _insert_event(db_session, employee, admin, "accrual", "3", TODAY)
    await _insert_event(db_session, employee, admin, "recalculation", "-1", TODAY)
    assert (await _read(api_client, employee_id, admin))["events_after_termination"] == 0

    await _insert_event(db_session, employee, admin, "manual_adjustment", "7", TODAY)
    assert (await _read(api_client, employee_id, admin))["events_after_termination"] == 1

    await _insert_event(db_session, employee, admin, "initial_import", "5", TODAY)
    assert (await _read(api_client, employee_id, admin))["events_after_termination"] == 2


async def test_measured_nothing_new_is_written_after_the_termination_date_once_deactivated(
    db_session, api_client
) -> None:
    # ИЗМЕРЕНИЕ (раздел 13 п. 46): ПОСЛЕ деактивации ничего нового за дату увольнения не пишется:
    # начисление идёт по `min(as_of, termination_date)`, закрытия пересчёта датированы прежними
    # шагами. После чтения на далёкую дату и сдвига даты приёма (допустимого, не позже увольнения)
    # событий позже даты нет. Те, что есть при ЗАДНЕМ увольнении, записаны ДО деактивации.
    employee, admin = await _staff(db_session)
    employee_id = employee.id
    await _deactivate(api_client, employee_id, admin, LEFT)
    await _read(api_client, employee_id, admin, TODAY + datetime.timedelta(days=3 * 365))
    moved = await _put_hire_date(
        db_session, api_client, employee_id, admin, HIRED + datetime.timedelta(days=10)
    )
    assert moved.status_code == 200, moved.text
    await _read(api_client, employee_id, admin, TODAY + datetime.timedelta(days=3 * 365))

    late = [e.entry_type for e in await _events(db_session, employee_id) if e.entry_date > LEFT]

    assert late == []
    assert (await _read(api_client, employee_id, admin))["events_after_termination"] == 0
