"""Правка карточки сотрудника с начальным остатком (T-M3-46, `FR-BAL-003/3`-`/6`, `FR-EMP-001/10`):
отказы, права по ролям и ответ API. Числа остатка - `tests/modules/requests/
test_initial_correction.py`."""

from __future__ import annotations

import datetime
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.models.account import ROLES, Account
from app.models.leave_balance_entry import LeaveBalanceEntry
from app.modules.balances.service import BALANCE_EDITOR_ROLES, import_initial_balance
from app.modules.employees.employee_service import PRIVILEGED_VIEW_ROLES
from app.modules.employees.import_service import _parse_balance
from tests.modules.auth.factories import bearer_header, make_account, make_employee
from tests.modules.employees.test_absences_before_hire import Card, card  # noqa: F401
from tests.modules.requests.test_leave_usage import DAY, D

HIRED, ON, MOVED = D(2026, 1, 1), D(2026, 6, 10), D(2026, 1, 12)
TEXT = "Дата приёма меняется: введите начальный остаток на 10.06.2026 заново. Сейчас он равен 5."


@pytest.fixture
async def imported(card) -> Card:  # noqa: F811
    """Приём 01.01.2026, начальный остаток 5 на 10.06.2026; сегодня 16.11.2026."""
    (await card.employee()).created_at = datetime.datetime(2026, 6, 10, tzinfo=datetime.UTC)
    await import_initial_balance(
        card.session,
        employee_id=card.case.ctx.employee_id,
        leave_type_id=card.case.kind.id,
        quantity=Decimal(5),
        actor_account_id=card.case.ctx.hr_account_id,
        entry_date=ON,
    )
    return card


async def _state(card: Card) -> tuple:  # noqa: F811
    """Карточка, учётная запись и ВСЕ события журнала сотрудника."""
    entries = await card.session.scalars(
        select(LeaveBalanceEntry.id)
        .where(LeaveBalanceEntry.employee_id == card.case.ctx.employee_id)
        .order_by(LeaveBalanceEntry.id)
    )
    return await card.state(), list(entries)


async def _actor(card: Card, role: str) -> Account:  # noqa: F811
    employee = await make_employee(card.session, email=f"actor-{role}@company.local")
    return await make_account(card.session, employee_id=employee.id, auth_type="local", role=role)


async def _refused(card: Card, hired: datetime.date, *, actor=None, **fields):  # noqa: F811
    """Правка с отказом: карточка, учётная запись и журнал прежние."""
    before = await _state(card)
    await card.session.commit()
    response = await card.put(hired, actor=actor, position="Другая", **fields)
    await card.session.rollback()  # остаётся только то, что запрос закоммитил бы
    card.session.expire_all()
    assert await _state(card) == before
    if actor is not None:
        await card.session.refresh(actor)
    return response


@pytest.mark.parametrize(
    "hired", [MOVED, HIRED - DAY, D(2025, 1, 1), D(2020, 1, 1)], ids=lambda day: day.isoformat()
)
async def test_the_initial_balance_is_required_with_any_new_hire_date(imported, hired) -> None:
    """`FR-BAL-003/3`: и при сдвиге на целые годы; текст называет день и действующее значение."""
    response = await _refused(imported, hired)

    assert (response.status_code, response.json()["detail"]) == (400, f"initial_balance: {TEXT}")


async def test_the_refusal_names_the_corrected_value(imported) -> None:
    """`FR-BAL-003/3`: действующее значение - с учётом прежних уточнений."""
    assert (await imported.put(MOVED, initial_balance="3.50")).status_code == 200

    response = await _refused(imported, HIRED)

    assert response.json()["detail"].endswith("Сейчас он равен 3.5.")


async def test_the_initial_balance_without_a_new_hire_date_is_refused(imported) -> None:
    response = await _refused(imported, HIRED, initial_balance=5)

    assert response.status_code == 400
    assert response.json()["detail"] == (
        "initial_balance: Начальный остаток вводится только при смене даты приёма."
    )


async def test_the_initial_balance_of_a_person_without_one_is_refused(card) -> None:  # noqa: F811
    response = await _refused(card, MOVED, initial_balance=5)

    assert response.status_code == 400
    assert response.json()["detail"] == (
        "initial_balance: Начального остатка у сотрудника нет: уточнять нечего."
    )


@pytest.mark.parametrize("entered", [{"initial_balance": 5}, {}])
async def test_a_hire_date_after_the_day_of_the_balance_is_a_conflict(imported, entered) -> None:
    """`FR-BAL-003/4`: день остатка назван, введено число или нет."""
    response = await _refused(imported, ON + DAY, **entered)

    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail.startswith("hire_date: Дату приёма изменить нельзя") and "10.06.2026" in detail


async def test_the_day_of_the_balance_may_be_the_hire_date(imported) -> None:
    """`FR-BAL-003/4`."""
    assert (await imported.put(ON, initial_balance=0)).status_code == 200


@pytest.mark.parametrize("value", ["-1", "1.234", "100000", "NaN", "5 дней"])
async def test_the_values_the_import_refuses_are_refused(imported, value) -> None:
    """`FR-BAL-003/3`: допустимое то же, что у импорта (`FR-EMP-003/6`)."""
    assert _parse_balance(value)[1] is not None
    before = await _state(imported)
    body = {"initial_balance": value, "hire_date": MOVED.isoformat()}
    employee = await imported.employee()
    response = await imported.client.put(
        f"/api/employees/{employee.id}",
        json=body,
        headers=bearer_header(await imported.case.actor()),
    )

    assert response.status_code == 422
    assert ["body", "initial_balance"] in [error["loc"] for error in response.json()["detail"]]
    assert await _state(imported) == before


@pytest.mark.parametrize("value", ["0", "0.01", "99999.99"])
async def test_the_values_the_import_accepts_are_accepted(imported, value) -> None:
    assert _parse_balance(value)[1] is None
    response = await imported.put(MOVED, initial_balance=value)

    assert response.status_code == 200
    assert Decimal(response.json()["initial_balance"]["quantity"]) == Decimal(value)


# --- права ----------------------------------------------------------------------------------------


@pytest.mark.parametrize("role", ROLES)
async def test_who_may_change_the_hire_date_with_an_initial_balance(imported, role) -> None:
    """`FR-BAL-003/5`: вводит только тот, кто корректирует остаток (раздел 7); прочим правящим
    карточку - 403 без значения остатка, с введённым числом и без него."""
    actor = await _actor(imported, role)
    if role in BALANCE_EDITOR_ROLES:
        assert (await imported.put(MOVED, actor=actor, initial_balance=4)).status_code == 200
        return

    for entered in ({}, {"initial_balance": 4}):
        response = await _refused(imported, MOVED, actor=actor, **entered)
        assert response.status_code == 403
        detail = response.json()["detail"]
        assert "10.06.2026" not in detail and "5" not in detail
        if role == "system_admin":
            field = "initial_balance" if entered else "hire_date"
            assert detail.startswith(f"{field}: ") and "HR-администратор" in detail


async def test_a_system_admin_edits_the_other_fields_as_before(imported) -> None:
    """`FR-BAL-003/5`: остальные поля правятся, значение остатка ответ не несёт."""
    actor = await _actor(imported, "system_admin")

    response = await imported.put(HIRED, actor=actor, position="Инженер")

    assert response.status_code == 200
    body = response.json()
    assert (body["position"], body["initial_balance"]) == ("Инженер", None)
    assert body["balance_change"] is None


async def test_a_system_admin_moves_the_hire_date_without_an_initial_balance(
    card,  # noqa: F811
) -> None:
    """`FR-BAL-003/6`: числа до и после он видит - остаток любого сотрудника ему доступен."""
    response = await card.put(MOVED, actor=await _actor(card, "system_admin"))

    assert response.status_code == 200
    change = response.json()["balance_change"]
    assert change == {
        "as_of": "2026-11-16",
        "before": "25.67",
        "after": "23.33",
        "has_initial_balance": False,
        "has_adjustments": False,
    }


@pytest.mark.parametrize("role", ROLES)
async def test_everyone_who_edits_a_card_may_see_the_balance(card, role) -> None:  # noqa: F811
    """`FR-BAL-003/6`: числа до и после ответ отдаёт без отдельного условия: оно не нужно, пока
    правящие карточку входят в тех, кто видит остаток любого сотрудника."""
    response = await card.put(MOVED, actor=await _actor(card, role))

    assert response.status_code == (200 if role in ("hr_admin", "system_admin") else 403)
    assert response.status_code == 403 or role in PRIVILEGED_VIEW_ROLES


@pytest.mark.parametrize("role", ROLES)
async def test_who_receives_the_initial_balance_with_the_card(imported, role) -> None:
    """`FR-EMP-001/10`: дату и значение для формы получает только тот, кто вправе их вводить."""
    employee_id = imported.case.ctx.employee_id
    response = await imported.client.get(
        f"/api/employees/{employee_id}", headers=bearer_header(await _actor(imported, role))
    )

    if role in BALANCE_EDITOR_ROLES:
        assert response.json()["initial_balance"] == {"on_date": "2026-06-10", "quantity": "5.00"}
    else:
        assert response.json().get("initial_balance") is None


# --- ответ ----------------------------------------------------------------------------------------


async def test_the_answer_shows_the_balance_even_if_it_is_the_same(card) -> None:  # noqa: F811
    """`FR-BAL-003/6`: сдвиг на год назад при карточке с 01.01.2026 остатка не меняет."""
    response = await card.put(D(2025, 1, 1))

    change = response.json()["balance_change"]
    assert change["before"] == change["after"] == "25.67"


async def test_the_answer_without_a_new_hire_date_has_no_change(imported) -> None:
    response = await imported.put(HIRED, position="Инженер")

    body = response.json()
    assert (response.status_code, body["balance_change"]) == (200, None)
    assert body["initial_balance"] == {"on_date": "2026-06-10", "quantity": "5.00"}
