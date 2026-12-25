"""Предел длины заявки (T-M3-42, `FR-REQ-001/7`; `requirements.md` §13 п. 65, `plan.md` §4,
«Эндпоинты заявок», (10)): 366 календарных дней от начала до конца включительно, у отпуска по
беременности, родам и уходу за ребёнком - 1461. Одна проверка на подачу и перенос.
"""

from __future__ import annotations

import datetime
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from app.models.account import Account
from app.models.leave_request import LeaveRequest
from app.modules.business_rules import business_day
from app.modules.requests.service import (
    MAX_MATERNITY_PERIOD_DAYS,
    MAX_PERIOD_DAYS,
    LeaveRequestError,
    create_leave_request,
)
from app.modules.requests.transfer import create_transfer_request
from app.schemas.leave_request import LeaveRequestCreate, LeaveTransferCreate
from tests.modules.auth.factories import bearer_header
from tests.modules.requests.helpers import Ctx, kind_by_code, load_calendar, make_ctx

D = datetime.date
DAY = datetime.timedelta(days=1)
START = D(2027, 3, 1)
NOW = datetime.datetime(2026, 12, 25, 9, 0, tzinfo=datetime.UTC)
MATERNITY = "maternity_childcare"


@pytest.fixture(autouse=True)
def _today(monkeypatch) -> None:
    monkeypatch.setattr(business_day, "utcnow", lambda: NOW)


async def _submit(session, ctx: Ctx, code: str, **extra) -> LeaveRequest:
    created = await create_leave_request(
        session,
        LeaveRequestCreate(
            employee_id=ctx.employee_id,
            leave_type_id=(await kind_by_code(session, code)).id,
            **{"start_date": START, "confirm_balance_overrun": True, **extra},
        ),
        actor=await session.get_one(Account, ctx.hr_account_id),
    )
    return created.request


async def _refused(session, action, *problems: tuple[str, str]) -> None:
    """Отказ называет ровно эти поля, текст каждого содержит указанное; строк не прибавилось."""
    count = select(func.count()).select_from(LeaveRequest)
    before = await session.scalar(count)
    with pytest.raises(LeaveRequestError) as excinfo:
        await action
    assert type(excinfo.value) is LeaveRequestError
    assert [field for field, _ in excinfo.value.problems] == [field for field, _ in problems]
    for (_, text), (_, part) in zip(excinfo.value.problems, problems, strict=True):
        assert part in text
    assert await session.scalar(count) == before


def _ends(days: int) -> dict[str, object]:
    return {"end_date": START + (days - 1) * DAY}


@pytest.mark.parametrize(("code", "limit"), [("unpaid", 366), (MATERNITY, 1461)])
@pytest.mark.parametrize("form", ["end_date", "quantity"])
async def test_fr_req_001_7_the_limit_passes_and_one_day_more_does_not(
    db_session, code, limit, form
) -> None:
    ctx = await make_ctx(db_session)

    def period(days: int) -> dict[str, object]:
        return _ends(days) if form == "end_date" else {"quantity": days}

    too_long = _submit(db_session, ctx, code, **period(limit + 1))
    await _refused(db_session, too_long, (form, f"предел для заявки - {limit}"))
    request = await _submit(db_session, ctx, code, **period(limit))
    assert (request.quantity, request.end_date) == (limit, START + (limit - 1) * DAY)


async def test_fr_req_001_7_hours_have_the_same_limit(db_session) -> None:
    ctx = await make_ctx(db_session)
    extra = {"basis": "personal", "quantity": 24 * 366}

    too_long = _submit(db_session, ctx, "time_off_hours", **extra, **_ends(367))
    await _refused(db_session, too_long, ("end_date", "предел для заявки - 366"))
    request = await _submit(db_session, ctx, "time_off_hours", **extra, **_ends(366))
    assert request.quantity == 24 * 366


async def test_the_end_date_found_from_the_number_of_days_is_limited_too(db_session) -> None:
    # 1 мая и 1 января - праздники: 365 дней отпуска занимают 367 календарных, 364 дня - 366.
    ctx = await make_ctx(db_session)
    await load_calendar(db_session, years=(2027, 2028))

    too_long = _submit(db_session, ctx, "annual_paid", quantity=365)
    await _refused(db_session, too_long, ("quantity", "(367 календарных дней)"))
    request = await _submit(db_session, ctx, "annual_paid", quantity=364)
    assert request.end_date == START + 365 * DAY


async def test_the_limit_comes_before_the_calendar_and_with_the_other_fields(db_session) -> None:
    ctx = await make_ctx(db_session)  # календарь не загружен: расчёт отказал бы своим типом

    await _refused(
        db_session,
        _submit(db_session, ctx, "annual_paid", basis="personal", **_ends(367)),
        ("basis", "только для отгула"),
        ("end_date", "предел для заявки - 366"),
    )
    await _refused(
        db_session,
        _submit(db_session, ctx, "annual_paid", basis="personal", quantity=367),
        ("basis", "только для отгула"),
        ("quantity", "предел для заявки - 366"),
    )


@pytest.mark.parametrize(
    ("too_long", "field", "passes"),
    [
        (_ends(367), "end_date", _ends(366)),
        ({"quantity": 365}, "quantity", {"quantity": 364}),
        ({"quantity": 367}, "quantity", {"quantity": 364}),
    ],
)
async def test_fr_req_001_7_a_transfer_has_the_same_limit(
    db_session, too_long, field, passes
) -> None:
    # Исходная на 400 дней (подана до появления предела): по количеству перенос прошёл бы.
    ctx = await make_ctx(db_session)
    await load_calendar(db_session, years=(2027, 2028))
    original = LeaveRequest(
        employee_id=ctx.employee_id,
        leave_type_id=(await kind_by_code(db_session, "annual_paid")).id,
        start_date=START + 10 * DAY,
        end_date=START + 409 * DAY,
        quantity=Decimal(400),
        status="approved",
        created_by_account_id=ctx.hr_account_id,
    )
    db_session.add(original)
    await db_session.flush()

    async def transfer(form) -> LeaveRequest:
        created = await create_transfer_request(
            db_session,
            original.id,
            LeaveTransferCreate(start_date=START, **form),
            actor=await db_session.get_one(Account, ctx.hr_account_id),
        )
        return created.request

    await _refused(db_session, transfer(too_long), (field, "предел для заявки - 366"))
    assert (await transfer(passes)).end_date == START + 365 * DAY


async def test_no_length_reaches_a_database_error(api_client, db_session) -> None:
    # Раньше `numeric field overflow`: теперь самое большое, что проходит, столбец вмещает.
    column = LeaveRequest.__table__.c.quantity.type
    largest = max(24 * MAX_PERIOD_DAYS, MAX_MATERNITY_PERIOD_DAYS)
    assert largest < 10 ** (column.precision - column.scale)

    ctx = await make_ctx(db_session)
    headers = bearer_header(await db_session.get_one(Account, ctx.hr_account_id))
    forms = {
        "unpaid": [{"end_date": "9999-12-31"}, {"quantity": 99999}],
        MATERNITY: [{"end_date": "9999-12-31"}, {"quantity": 99999}],
        "time_off_hours": [
            {"end_date": "9999-12-31", "quantity": "99999.99", "basis": "personal"}
        ],
    }
    bodies = [
        {"employee_id": ctx.employee_id, "leave_type_id": (await kind_by_code(db_session, c)).id,
         "start_date": START.isoformat(), **form}
        for c, several in forms.items()
        for form in several
    ]
    await db_session.commit()
    for body in bodies:
        response = await api_client.post("/api/leave-requests", json=body, headers=headers)
        assert response.status_code == 400, response.text
        assert "предел для заявки" in response.json()["detail"]
