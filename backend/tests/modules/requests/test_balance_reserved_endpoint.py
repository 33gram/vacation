"""Эндпоинт остатка отдаёт «зарезервировано заявками» (T-M3-05, `requirements.md` §13 п. 50).

Число называет ТА ЖЕ функция, что и проверка остатка при подаче (`reserved_quantity`); из остатка
и прогноза оно не вычтено. Остаток вида в этих тестах задан событием корректировки, поэтому вид
попадает в ответ (по нему есть события журнала).
"""

from __future__ import annotations

import datetime
from decimal import Decimal

from app.models.account import Account
from app.modules.requests.service import create_leave_request
from app.schemas.leave_request import LeaveRequestCreate
from tests.modules.auth.factories import bearer_header, make_account
from tests.modules.requests.helpers import give_balance, make_ctx, make_kind

START = datetime.date(2026, 7, 1)


async def _setup(db_session):
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session)
    await give_balance(db_session, ctx, kind, 40)
    return ctx, kind


async def _submit(db_session, ctx, kind, days: int, *, start=START, **extra):
    return await create_leave_request(
        db_session,
        LeaveRequestCreate(
            employee_id=ctx.employee_id,
            leave_type_id=kind.id,
            start_date=start,
            end_date=start + datetime.timedelta(days=days - 1),
            **extra,
        ),
        actor=await db_session.get_one(Account, ctx.hr_account_id),
    )


async def _block(api_client, db_session, ctx, kind, **query):
    from app.models.account import Account

    own = await db_session.get(Account, ctx.own_account_id)
    response = await api_client.get(
        f"/api/employees/{ctx.employee_id}/balances", headers=bearer_header(own), params=query
    )
    assert response.status_code == 200, response.text
    body = response.json()
    return body, next(b for b in body["balances"] if b["leave_type_id"] == kind.id)


async def test_the_balance_shows_the_sum_of_the_requests_on_approval(
    api_client, db_session
) -> None:
    ctx, kind = await _setup(db_session)
    await _submit(db_session, ctx, kind, 10)
    await _submit(db_session, ctx, kind, 5, start=START + datetime.timedelta(days=30))

    _, block = await _block(api_client, db_session, ctx, kind)

    assert Decimal(block["reserved_by_requests"]) == Decimal(15)
    # Резерв отдельной величиной: остаток записанный, из него резерв не вычтен.
    assert Decimal(block["total_balance"]) == Decimal(40)


async def test_without_requests_the_reserved_value_is_zero_not_absent(
    api_client, db_session
) -> None:
    ctx, kind = await _setup(db_session)

    _, block = await _block(api_client, db_session, ctx, kind)

    assert Decimal(block["reserved_by_requests"]) == Decimal(0)


async def test_a_rejected_request_is_not_in_the_reserved_value(api_client, db_session) -> None:
    ctx, kind = await _setup(db_session)
    kept = await _submit(db_session, ctx, kind, 10)
    dropped = await _submit(
        db_session, ctx, kind, 7, start=START + datetime.timedelta(days=30)
    )
    dropped.request.status = "rejected"
    await db_session.flush()

    _, block = await _block(api_client, db_session, ctx, kind)

    assert kept.request.status == "pending"
    assert Decimal(block["reserved_by_requests"]) == Decimal(10)


async def test_the_reserved_value_does_not_depend_on_the_date_of_the_view_and_the_forecast(
    api_client, db_session
) -> None:
    ctx, kind = await _setup(db_session)
    await _submit(db_session, ctx, kind, 10)
    future = (datetime.date.today() + datetime.timedelta(days=400)).isoformat()
    past = "2026-02-01"

    body_future, block_future = await _block(api_client, db_session, ctx, kind, as_of=future)
    _, block_past = await _block(api_client, db_session, ctx, kind, as_of=past)

    assert body_future["is_forecast"] is True
    assert Decimal(block_future["reserved_by_requests"]) == Decimal(10)
    assert Decimal(block_past["reserved_by_requests"]) == Decimal(10)
    # Прогноз - только начисление; по виду без начисления число остаётся записанным.
    assert Decimal(block_future["total_balance"]) == Decimal(40)


async def test_another_employee_requests_do_not_enter_my_reserved_value(
    api_client, db_session
) -> None:
    ctx, kind = await _setup(db_session)
    other = await make_ctx(db_session)
    await give_balance(db_session, other, kind, 40)
    await _submit(db_session, other, kind, 12)
    await make_account(db_session, login="reserved-viewer", role="hr_admin")

    _, block = await _block(api_client, db_session, ctx, kind)

    assert Decimal(block["reserved_by_requests"]) == Decimal(0)
