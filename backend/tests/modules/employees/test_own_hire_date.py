"""Дата приёма в своей карточке (T-M3-47, `FR-EMP-001/11`; раздел 13 п. 91). Стенд и проверка
«ничего не изменилось» - `test_own_balance.py`."""

from __future__ import annotations

import pytest

from app.models.employee import Employee
from tests.modules.employees.test_own_balance import (  # noqa: F401
    HIRED,
    MOVED,
    PEOPLE,
    SUBJECTS,
    Office,
    office,
)
from tests.modules.requests.test_leave_usage import D

EDITORS = ("hr_admin", "system_admin")


@pytest.mark.parametrize("subject", SUBJECTS)
@pytest.mark.parametrize("actor", PEOPLE)
async def test_who_changes_the_hire_date_without_an_initial_balance(
    office: Office,  # noqa: F811
    subject,
    actor,
) -> None:
    """`FR-EMP-001/11`: любой, кто правит карточки, кроме хозяина карточки."""
    if PEOPLE[actor] in EDITORS and actor != subject:
        response = await office.put(actor, subject)
        assert response.status_code == 200, response.text
        assert response.json()["hire_date"] == MOVED.isoformat()
    else:
        await office.refused(office.put(actor, subject))


@pytest.mark.parametrize("imported", [False, True])
@pytest.mark.parametrize("entered", [{}, {"initial_balance": 5}])
@pytest.mark.parametrize(
    ("actor", "who"),
    [
        ("hr", "другой HR-администратор, а если его нет - системный администратор"),
        ("admin", "HR-администратор"),
    ],
)
async def test_the_own_hire_date_is_refused_first(
    office: Office,  # noqa: F811
    actor,
    who,
    imported,
    entered,
) -> None:
    """`FR-EMP-001/11`: один и тот же отказ, есть начальный остаток или нет, введён он или нет, и
    раньше отказов о самой дате (новая - позже начального остатка)."""
    if imported:
        await office.import_balance(actor)

    for hired in (MOVED, D(2026, 6, 11)):
        detail = await office.refused(office.put(actor, actor, hired, **entered))
        assert detail == (
            "hire_date: Дату приёма в своей карточке изменить нельзя. "
            f"Это делает {who}. Остальные поля можно менять."
        )


@pytest.mark.parametrize("imported", [False, True])
@pytest.mark.parametrize("actor", ["hr", "admin"])
async def test_the_other_fields_of_the_own_card_are_saved(
    office: Office,  # noqa: F811
    actor,
    imported,
) -> None:
    """`FR-EMP-001/11`: `PUT` присылает карточку целиком, прежняя дата - не изменение."""
    if imported:
        await office.import_balance(actor)

    response = await office.put(actor, actor, HIRED, position="Другая")

    assert response.status_code == 200, response.text
    card = await office.session.get_one(Employee, office.cards[actor])
    assert (card.position, card.hire_date) == ("Другая", HIRED)


async def test_the_only_hr_admin_does_not_change_the_own_hire_date(
    office: Office,  # noqa: F811
) -> None:
    """`FR-EMP-001/11`, `FR-BAL-003/5`: другого HR нет - дату вместе с начальным остатком меняет
    системный администратор, сам HR по-прежнему нет."""
    await office.import_balance("hr")
    await office.switch("hr2", "off")

    await office.refused(office.put("hr", "hr", initial_balance=5))
    response = await office.put("admin", "hr", initial_balance=5)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["hire_date"] == MOVED.isoformat()
    assert body["initial_balance"] == {"on_date": "2026-06-10", "quantity": "5.00"}
    assert body["balance_change"]["has_initial_balance"] is True


async def test_an_editor_without_a_card_has_no_own_one(office: Office) -> None:  # noqa: F811
    """`FR-EMP-001/11`: своя карточка - связанная с записью; служебная запись правит любую."""
    account = await office.account("admin2")
    account.employee_id, account.login = None, "own-date-service"
    await office.session.flush()

    for subject in SUBJECTS:
        assert (await office.put("admin2", subject)).status_code == 200


@pytest.mark.parametrize("imported", [False, True])
@pytest.mark.parametrize("only_hr", [False, True])
@pytest.mark.parametrize("subject", SUBJECTS)
async def test_the_card_says_why_the_hire_date_is_locked(
    office: Office,  # noqa: F811
    subject,
    only_hr,
    imported,
) -> None:
    """`FR-EMP-001/12`: причина в карточке и отказ сервера совпадают; тому, кто карточки не
    правит, о начальном остатке не сообщается."""
    if imported:
        await office.import_balance(subject)
    if only_hr:
        await office.switch("hr2", "off")
    entered = {"initial_balance": 5} if imported else {}

    for actor in ("hr", "admin", "admin2", "accountant", subject):
        lock = (await office.get(actor, subject)).json()["hire_date_lock"]
        if PEOPLE[actor] not in EDITORS:
            expected = "role"
        elif actor == subject:
            expected = "own_card"
        elif imported and actor != "hr" and not (only_hr and subject == "hr"):
            expected = "initial_balance"
        else:
            expected = None
        assert lock == expected, actor
        if lock is None:
            continue
        await office.refused(office.put(actor, subject, **entered))
        await office.refused(office.put(actor, subject))
    if not (subject == "hr" and imported and not only_hr):
        allowed = "admin" if subject == "hr" else "hr"
        response = await office.put(allowed, subject, **entered)
        assert (response.status_code, response.json()["hire_date_lock"]) == (200, None)
