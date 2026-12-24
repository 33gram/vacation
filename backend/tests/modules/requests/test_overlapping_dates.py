"""Пересечение дат заявок одного сотрудника (T-M3-42, `FR-REQ-001/6`; `requirements.md` §13 п. 61
и 64, правило таблицей - `plan.md` §4 v1.57). Два соединения - `tests/test_concurrent_overlap.py`.

«Сегодня» задано подменой `utcnow` у бизнес-дня.
"""

from __future__ import annotations

import datetime
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.models.leave_request import LEAVE_REQUEST_RELATED_KINDS, LeaveRequest
from app.modules.business_rules import business_day
from tests.modules.requests.helpers import Ctx, kind_by_code, make_ctx

D = datetime.date
DAY = datetime.timedelta(days=1)
NOW = datetime.datetime(2026, 12, 24, 9, 0, tzinfo=datetime.UTC)
START = D(2027, 3, 1)
END = D(2027, 3, 14)


@pytest.fixture(autouse=True)
def _today(monkeypatch) -> None:
    monkeypatch.setattr(business_day, "utcnow", lambda: NOW)


async def _existing(
    session, ctx: Ctx, code: str = "unpaid", *, start=START, end=END, status="approved", **extra
) -> LeaveRequest:
    """Заявка строкой в базе: статусы, которые пишет `T-M3-22`, сервисом пока не получить."""
    if status == "cancelled":
        extra |= {"withdrawn_by_account_id": ctx.hr_account_id, "withdrawn_at": NOW}
    request = LeaveRequest(
        **{
            "employee_id": ctx.employee_id,
            "leave_type_id": (await kind_by_code(session, code)).id,
            "start_date": start,
            "end_date": end,
            "quantity": Decimal(1),
            "status": status,
            "created_by_account_id": ctx.hr_account_id,
            **extra,
        }
    )
    session.add(request)
    await session.flush()
    return request


# --- предикат «это отсутствие» --------------------------------------------------------------------


@pytest.mark.parametrize("related_kind", [None, *LEAVE_REQUEST_RELATED_KINDS])
async def test_the_row_and_the_query_agree_on_what_an_absence_is(db_session, related_kind) -> None:
    ctx = await make_ctx(db_session)
    original = await _existing(db_session, ctx)
    link = {"related_kind": related_kind, "related_request_id": original.id}
    row = await _existing(db_session, ctx, **(link if related_kind else {}))

    in_query = await db_session.scalar(
        select(LeaveRequest.is_absence).where(LeaveRequest.id == row.id)
    )

    assert row.is_absence is in_query is (related_kind != "cancellation")
