"""Пересечение дат заявок одного сотрудника (T-M3-42, `FR-REQ-001/6`; `requirements.md` §13 п. 61
и 64, правило таблицей - `plan.md` §4 v1.57). Два соединения - `tests/test_concurrent_overlap.py`.

«Сегодня» задано подменой `utcnow` у бизнес-дня.
"""

from __future__ import annotations

import contextlib
import datetime
from decimal import Decimal

import pytest
from sqlalchemy import event, func, select

from app.db.session import get_engine
from app.models.account import Account
from app.models.approval_step import ApprovalStep
from app.models.leave_request import (
    LEAVE_REQUEST_RELATED_KINDS,
    LEAVE_REQUEST_STATUSES,
    LeaveRequest,
)
from app.modules.business_rules import business_day
from app.modules.requests.service import (
    BalanceOverrunNotConfirmedError,
    LeaveRequestPermissionError,
    LeaveRequestStateError,
    create_leave_request,
)
from app.modules.requests.transfer import (
    TransferDeadlineNotConfirmedError,
    create_transfer_request,
)
from app.modules.requests.withdrawal import create_cancellation_request, supersede_original_request
from app.schemas.leave_request import LeaveRequestCreate, LeaveTransferCreate
from tests.modules.auth.factories import bearer_header
from tests.modules.requests.helpers import (
    Ctx,
    kind_by_code,
    load_calendar,
    make_ctx,
)

D = datetime.date
# Конец любого отказа о пересечении: что делать.
WHAT_TO_DO = (
    ". Выберите другие даты. Чтобы занять эти, мешающую заявку нужно отозвать, а согласованную - "
    "отменить: даты освободятся, когда отмену согласуют"
)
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
            "quantity": Decimal(14),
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


# --- таблица правила ------------------------------------------------------------------------------

_EXTRA = {
    "sick": {},
    "unpaid": {},
    "time_off": {"basis": "personal"},
    "time_off_hours": {"basis": "personal", "quantity": Decimal(4)},
    "business_trip": {"trip_destination": "Казань", "trip_purpose": "Переговоры"},
}


async def _submit(session, ctx: Ctx, code: str = "unpaid", *, start=START, end=END, **extra):
    return await create_leave_request(
        session,
        LeaveRequestCreate(
            employee_id=ctx.employee_id,
            leave_type_id=(await kind_by_code(session, code)).id,
            start_date=start,
            end_date=end,
            **{**_EXTRA.get(code, {}), **extra},
        ),
        actor=await session.get_one(Account, ctx.hr_account_id),
    )


async def _rows(session) -> tuple[int, int]:
    return (
        await session.scalar(select(func.count()).select_from(LeaveRequest)),
        await session.scalar(select(func.count()).select_from(ApprovalStep)),
    )


async def _refused(session, action) -> str:
    """Отказ о пересечении: тип ТОЧНО, поле не названо, строк не прибавилось. Возвращает текст."""
    before = await _rows(session)
    with pytest.raises(LeaveRequestStateError, match="Даты заняты другой заявкой") as excinfo:
        await action
    assert type(excinfo.value) is LeaveRequestStateError
    assert [field for field, _ in excinfo.value.problems] == [None]
    assert await _rows(session) == before
    return str(excinfo.value)


@pytest.mark.parametrize(
    ("new", "existing", "allowed"),
    [
        ("sick", "sick", False),
        ("sick", "time_off_hours", True),
        ("sick", "unpaid", True),
        ("time_off_hours", "sick", False),
        ("time_off_hours", "time_off_hours", True),
        ("time_off_hours", "unpaid", False),
        ("unpaid", "sick", False),
        ("unpaid", "time_off_hours", False),
        ("unpaid", "unpaid", False),
        # «Прочее» - это не только отпуск: отгул в ДНЯХ и командировка
        ("time_off", "time_off_hours", False),
        ("time_off_hours", "time_off", False),
        ("business_trip", "sick", False),
        ("sick", "business_trip", True),
        ("business_trip", "time_off", False),
    ],
)
async def test_fr_req_001_6_the_table_of_kinds(db_session, new, existing, allowed) -> None:
    ctx = await make_ctx(db_session)
    await load_calendar(db_session)
    await _submit(db_session, ctx, existing, confirm_balance_overrun=True)

    action = _submit(db_session, ctx, new, confirm_balance_overrun=True)
    if allowed:
        assert (await action).request.status == "pending"
    else:
        await _refused(db_session, action)


@pytest.mark.parametrize("status", LEAVE_REQUEST_STATUSES)
async def test_fr_req_001_6_only_pending_and_approved_hold_the_dates(db_session, status) -> None:
    ctx = await make_ctx(db_session)
    await _existing(db_session, ctx, status=status)

    action = _submit(db_session, ctx)
    if status in ("pending", "approved"):
        await _refused(db_session, action)
    else:
        assert (await action).request.id


@pytest.mark.parametrize(
    ("start", "end", "allowed"),
    [
        (START - 5 * DAY, START - DAY, True),  # встык до
        (END + DAY, END + 5 * DAY, True),  # встык после
        (START - 5 * DAY, START, False),  # общий день - первый
        (END, END + 5 * DAY, False),  # общий день - последний
        (START + 3 * DAY, START + 4 * DAY, False),  # внутри
        (START - 5 * DAY, END + 5 * DAY, False),  # охватывает
        (START, END, False),
    ],
)
async def test_fr_req_001_6_one_common_day_is_enough(db_session, start, end, allowed) -> None:
    ctx = await make_ctx(db_session)
    await _existing(db_session, ctx)

    action = _submit(db_session, ctx, start=start, end=end)
    if allowed:
        assert (await action).request.id
    else:
        await _refused(db_session, action)


async def test_the_request_of_another_employee_does_not_hold_the_dates(db_session) -> None:
    ctx, other = await make_ctx(db_session), await make_ctx(db_session)
    await _existing(db_session, other)

    assert (await _submit(db_session, ctx)).request.id


async def test_a_kind_out_of_use_still_holds_the_dates(db_session) -> None:
    ctx = await make_ctx(db_session)
    await _existing(db_session, ctx, "study")
    (await kind_by_code(db_session, "study")).is_active = False
    await db_session.flush()

    await _refused(db_session, _submit(db_session, ctx))


# --- текст и порядок отказа -----------------------------------------------------------------------


async def test_the_refusal_names_the_first_request_and_how_many_more(db_session) -> None:
    ctx = await make_ctx(db_session)
    await _existing(db_session, ctx, "study", start=END, end=END + DAY, document_number="СВ-77")
    await _existing(db_session, ctx, start=START, end=START, status="pending")

    text = await _refused(db_session, _submit(db_session, ctx, end=END + 9 * DAY))
    assert text == (
        "Даты заняты другой заявкой сотрудника: «Отпуск без сохранения заработной платы», "
        "01.03.2027 - 01.03.2027, на согласовании (мешает ещё заявок: 1)" + WHAT_TO_DO
    )

    text = await _refused(db_session, _submit(db_session, ctx, start=END, end=END))
    assert text.endswith("14.03.2027 - 15.03.2027, согласована" + WHAT_TO_DO)
    assert "СВ-77" not in text


async def test_the_end_date_found_from_the_number_of_days_is_compared(db_session) -> None:
    ctx = await make_ctx(db_session)
    await _existing(db_session, ctx)
    before = START - 5 * DAY

    await _refused(db_session, _submit(db_session, ctx, start=before, end=None, quantity=6))
    created = await _submit(db_session, ctx, start=before, end=None, quantity=5)
    assert created.request.end_date == START - DAY


# Праздник внутри периода: 7 дней отпуска с 26 апреля занимают 8 календарных (1 мая не считается) и
# кончаются 3 мая. Период, посчитанный по количеству дней, последнего дня не увидел бы.
SPRING, SPRING_LAST = D(2027, 4, 26), D(2027, 5, 3)


async def test_the_last_day_after_a_holiday_is_compared_for_a_new_request(db_session) -> None:
    ctx = await make_ctx(db_session)
    await load_calendar(db_session)
    await _existing(db_session, ctx, start=SPRING_LAST, end=SPRING_LAST)
    leave = {"start": SPRING, "end": None, "confirm_balance_overrun": True}

    await _refused(db_session, _submit(db_session, ctx, "annual_paid", quantity=7, **leave))
    created = await _submit(db_session, ctx, "annual_paid", quantity=6, **leave)
    assert created.request.end_date == SPRING_LAST - DAY


async def test_the_last_day_after_a_holiday_is_held_by_an_existing_request(db_session) -> None:
    ctx = await make_ctx(db_session)
    await load_calendar(db_session)
    existing = await _submit(
        db_session, ctx, "annual_paid", start=SPRING, end=SPRING_LAST, confirm_balance_overrun=True
    )
    assert existing.request.quantity == 7

    await _refused(db_session, _submit(db_session, ctx, start=SPRING_LAST, end=SPRING_LAST))
    after = SPRING_LAST + DAY
    assert (await _submit(db_session, ctx, start=after, end=after)).request.id


async def test_the_overlap_comes_before_the_warning_about_the_balance(db_session) -> None:
    ctx = await make_ctx(db_session)
    await load_calendar(db_session)
    await _existing(db_session, ctx)
    long = {"code": "annual_paid", "end": START + 200 * DAY}

    await _refused(db_session, _submit(db_session, ctx, **long))
    with pytest.raises(BalanceOverrunNotConfirmedError):  # на свободных датах - предупреждение
        await _submit(db_session, ctx, "annual_paid", start=END + DAY, end=START + 200 * DAY)


# --- перенос --------------------------------------------------------------------------------------


async def _transfer(session, ctx: Ctx, original: LeaveRequest, start, end, **extra):
    return await create_transfer_request(
        session,
        original.id,
        LeaveTransferCreate(start_date=start, end_date=end, **extra),
        actor=await session.get_one(Account, ctx.hr_account_id),
        now=NOW,
    )


async def _approve(session, related: LeaveRequest) -> None:
    """То, что сделает `T-M3-22`: согласовать связанную и заместить исходную."""
    related.status = "approved"
    await session.flush()
    await supersede_original_request(session, related)


async def test_fr_req_001_6_a_transfer_is_compared_with_all_but_its_original(db_session) -> None:
    ctx = await make_ctx(db_session)
    original = await _existing(db_session, ctx)
    await _existing(db_session, ctx, "study", start=END + 20 * DAY, end=END + 25 * DAY)

    await _refused(
        db_session, _transfer(db_session, ctx, original, END + 10 * DAY, END + 20 * DAY)
    )
    moved = await _transfer(db_session, ctx, original, START + 5 * DAY, END + 5 * DAY)
    assert moved.request.related_request_id == original.id


async def test_the_last_day_after_a_holiday_is_compared_for_a_transfer(db_session) -> None:
    ctx = await make_ctx(db_session)
    await load_calendar(db_session)
    original = await _existing(db_session, ctx, "annual_paid")
    await _existing(db_session, ctx, start=SPRING_LAST, end=SPRING_LAST)

    await _refused(
        db_session, _transfer(db_session, ctx, original, SPRING, None, quantity=7)
    )
    moved = await _transfer(db_session, ctx, original, SPRING, None, quantity=6)
    assert moved.request.end_date == SPRING_LAST - DAY


async def test_a_second_transfer_may_return_to_the_dates_of_the_first_request(db_session) -> None:
    ctx = await make_ctx(db_session)
    original = await _existing(db_session, ctx)
    first = (await _transfer(db_session, ctx, original, START + 5 * DAY, END + 5 * DAY)).request
    # Перенос ждёт: заняты и прежние даты, и новые.
    await _refused(db_session, _submit(db_session, ctx, start=START, end=START))
    await _refused(db_session, _submit(db_session, ctx, start=END + 5 * DAY, end=END + 5 * DAY))

    await _approve(db_session, first)
    second = (await _transfer(db_session, ctx, first, START, END)).request

    assert second.related_request_id == first.id


async def test_the_overlap_comes_before_the_warning_about_the_deadline(db_session) -> None:
    ctx = await make_ctx(db_session)
    await load_calendar(db_session, years=(2027, 2029))
    original = await _existing(db_session, ctx, "annual_paid")
    late = D(2029, 9, 3)
    await _existing(db_session, ctx, start=late, end=late)

    await _refused(db_session, _transfer(db_session, ctx, original, late, late + 6 * DAY))
    with pytest.raises(TransferDeadlineNotConfirmedError):
        await _transfer(db_session, ctx, original, late + DAY, late + 6 * DAY)


# --- отмена ---------------------------------------------------------------------------------------


async def test_the_dates_are_held_until_the_cancellation_is_approved(db_session) -> None:
    ctx = await make_ctx(db_session)
    original = await _existing(db_session, ctx)
    # Заявка на отмену создаётся на те же даты: сама она не проверяется.
    cancellation = (
        await create_cancellation_request(
            db_session,
            original.id,
            actor=await db_session.get_one(Account, ctx.hr_account_id),
            now=NOW,
        )
    ).request

    text = await _refused(db_session, _submit(db_session, ctx))
    # мешает одна исходная, заявка на отмену не считается
    assert text.endswith(", согласована" + WHAT_TO_DO)

    await _approve(db_session, cancellation)
    assert (await _submit(db_session, ctx)).request.id


# --- замок и HTTP ---------------------------------------------------------------------------------


@contextlib.contextmanager
def _employee_locks():
    """Запросы, которыми за время блока брали замок строки сотрудника."""
    locked: list[str] = []

    def record(_conn, _cursor, statement, *_args) -> None:
        if "FOR UPDATE" in statement and "FROM employees" in statement:
            locked.append(statement)

    engine = get_engine().sync_engine
    event.listen(engine, "before_cursor_execute", record)
    try:
        yield locked
    finally:
        event.remove(engine, "before_cursor_execute", record)


@pytest.mark.parametrize("action", ["submit", "transfer"])
async def test_a_person_without_the_right_does_not_take_the_lock(db_session, action) -> None:
    ctx, stranger = await make_ctx(db_session), await make_ctx(db_session)
    kind = await kind_by_code(db_session, "unpaid")
    original = await _existing(db_session, ctx, start=END + 30 * DAY, end=END + 43 * DAY)

    async def act(account_id: int) -> None:
        actor = await db_session.get_one(Account, account_id)
        if action == "transfer":
            payload = LeaveTransferCreate(start_date=START, end_date=END)
            await create_transfer_request(db_session, original.id, payload, actor=actor)
        else:
            payload = LeaveRequestCreate(
                employee_id=ctx.employee_id, leave_type_id=kind.id, start_date=START, end_date=END
            )
            await create_leave_request(db_session, payload, actor=actor)

    with _employee_locks() as locked:
        with pytest.raises(LeaveRequestPermissionError):
            await act(stranger.own_account_id)
        assert locked == []
        await act(ctx.own_account_id)
        assert len(locked) == 1  # вид без остатка: замок берёт само действие


async def test_fr_req_001_6_a_double_post_is_201_and_409(api_client, db_session) -> None:
    ctx = await make_ctx(db_session)
    kind = await kind_by_code(db_session, "unpaid")
    headers = bearer_header(await db_session.get_one(Account, ctx.own_account_id))
    body = {
        "employee_id": ctx.employee_id,
        "leave_type_id": kind.id,
        "start_date": START.isoformat(),
        "end_date": END.isoformat(),
    }
    await db_session.commit()

    first = await api_client.post("/api/leave-requests", json=body, headers=headers)
    rows = await _rows(db_session)
    second = await api_client.post("/api/leave-requests", json=body, headers=headers)
    await db_session.rollback()

    assert (first.status_code, second.status_code) == (201, 409)
    assert second.json() == {
        "detail": "Даты заняты другой заявкой сотрудника: «Отпуск без сохранения заработной "
        "платы», 01.03.2027 - 14.03.2027, на согласовании" + WHAT_TO_DO
    }
    assert await _rows(db_session) == rows
