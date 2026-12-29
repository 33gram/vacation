"""Перенос согласованного отпуска (T-M3-08, `FR-REQ-004`, `BR-6`; `requirements.md` v1.56 раздел 13
п. 54-57, `plan.md` §4 v1.51): по случаю на каждую проверку, срок использования, резерв, замещение.

«Сегодня» задано (`TODAY`, подмена `utcnow` у бизнес-дня), чтобы границы «начался / не начался»
были точными. Вид по умолчанию - `unpaid`: считаются все дни, календарь не нужен. Исходная
заявка пишется строкой сразу `approved`: сам переход - `test_decide_leave_request.py`.
"""

from __future__ import annotations

import datetime
from decimal import Decimal

import pytest
from pydantic import ValidationError
from sqlalchemy import func, select, text

from app.models.account import Account
from app.models.approval_step import ApprovalStep
from app.models.employee import Employee
from app.models.leave_request import LeaveRequest
from app.modules.approvals.routing import ApprovalRouteNotFoundError
from app.modules.business_rules import business_day
from app.modules.requests.reservation import reserved_quantity
from app.modules.requests.service import (
    BalanceOverrunNotConfirmedError,
    LeaveRequestError,
    create_leave_request,
)
from app.modules.requests.transfer import (
    TransferChainError,
    TransferDeadlineNotConfirmedError,
    create_transfer_request,
    usage_deadline,
)
from app.modules.requests.withdrawal import (
    LeaveRequestPermissionError,
    create_cancellation_request,
    supersede_original_request,
    withdraw_leave_request,
)
from app.schemas.leave_request import LeaveRequestCreate, LeaveTransferCreate
from tests.modules.auth.factories import make_account
from tests.modules.requests.helpers import (
    Ctx,
    delete_default_route,
    kind_by_code,
    load_calendar,
    make_ctx,
    terminate,
)

D = datetime.date
TODAY = D(2026, 12, 22)
NOW = datetime.datetime(2026, 12, 22, 9, 0, tzinfo=datetime.UTC)
START = D(2027, 3, 1)
END = D(2027, 3, 14)  # 14 дней


@pytest.fixture(autouse=True)
def _today(monkeypatch) -> None:
    monkeypatch.setattr(business_day, "utcnow", lambda: NOW)


async def _acc(session, account_id: int) -> Account:
    return await session.get_one(Account, account_id)


async def _leave(session, ctx: Ctx, code: str = "unpaid", *, start=START, end=END, **extra):
    kind = await kind_by_code(session, code)
    request = LeaveRequest(
        **{
            "employee_id": ctx.employee_id,
            "leave_type_id": kind.id,
            "start_date": start,
            "end_date": end,
            "quantity": Decimal((end - start).days + 1),
            "status": "approved",
            "created_by_account_id": ctx.hr_account_id,
            **extra,
        }
    )
    session.add(request)
    await session.flush()
    return request


async def _transfer(session, ctx: Ctx, original: LeaveRequest, start, end=None, **extra):
    return await create_transfer_request(
        session,
        original.id,
        LeaveTransferCreate(start_date=start, end_date=end, **extra),
        actor=await _acc(session, ctx.hr_account_id),
        now=NOW,
    )


async def _approve(session, transfer: LeaveRequest) -> LeaveRequest:
    """То, что сделает `T-M3-22`: согласовать связанную и заместить исходную."""
    transfer.status = "approved"
    await session.flush()
    await supersede_original_request(session, transfer)
    return transfer


async def _snapshot(session) -> tuple:
    rows = (
        await session.execute(
            select(LeaveRequest.id, LeaveRequest.status, LeaveRequest.start_date).order_by(
                LeaveRequest.id
            )
        )
    ).all()
    return rows, await session.scalar(select(func.count()).select_from(ApprovalStep))


async def _refused(session, ctx: Ctx, original, start, end=None, *, match: str, **extra) -> None:
    """Отказ не оставляет ни заявки, ни шагов."""
    before = await _snapshot(session)
    with pytest.raises(LeaveRequestError, match=match):
        await _transfer(session, ctx, original, start, end, **extra)
    assert await _snapshot(session) == before


# --- запись -------------------------------------------------------------------------------------


async def test_a_transfer_is_a_new_linked_request_and_the_original_stays(db_session) -> None:
    ctx = await make_ctx(db_session)
    original = await _leave(
        db_session,
        ctx,
        "study",
        document_number="СВ-1",
        document_date_from=START,
        document_date_to=END,
        balance_overrun_confirmed=True,
    )
    own = await _acc(db_session, ctx.own_account_id)

    created = await create_transfer_request(
        db_session,
        original.id,
        LeaveTransferCreate(start_date=D(2027, 5, 1), end_date=D(2027, 5, 14)),
        actor=own,
        now=NOW,
    )

    transfer = created.request
    assert (transfer.related_kind, transfer.related_request_id) == ("transfer", original.id)
    assert (transfer.status, transfer.created_by_account_id) == ("pending", own.id)
    assert (transfer.employee_id, transfer.leave_type_id) == (
        original.employee_id,
        original.leave_type_id,
    )
    assert (transfer.start_date, transfer.end_date) == (D(2027, 5, 1), D(2027, 5, 14))
    assert transfer.quantity == Decimal(14)
    assert transfer.balance_overrun_confirmed is False
    assert (
        transfer.document_number,
        transfer.document_date_from,
        transfer.document_date_to,
    ) == (None, None, None)
    assert [(s.step_order, s.approver_role, s.assigned_at) for s in created.steps] == [
        (1, "manager", NOW),
        (2, "hr_admin", None),
    ]
    await db_session.refresh(original)
    assert (original.status, original.start_date, original.end_date) == ("approved", START, END)


async def test_the_number_of_days_form_finds_the_end_date(db_session) -> None:
    ctx = await make_ctx(db_session)
    original = await _leave(db_session, ctx)

    transfer = (await _transfer(db_session, ctx, original, D(2027, 5, 1), quantity=10)).request

    assert (transfer.end_date, transfer.quantity) == (D(2027, 5, 10), Decimal(10))


@pytest.mark.parametrize("field", ["employee_id", "leave_type_id", "related_request_id"])
def test_the_payload_does_not_take_what_comes_from_the_original(field) -> None:
    with pytest.raises(ValidationError):
        LeaveTransferCreate(**{"start_date": START, "end_date": END, field: 1})


async def test_a_route_failure_leaves_no_transfer_and_no_steps(db_session) -> None:
    ctx = await make_ctx(db_session)
    original = await _leave(db_session, ctx)
    await delete_default_route(db_session)
    before = await _snapshot(db_session)

    with pytest.raises(ApprovalRouteNotFoundError):
        await _transfer(db_session, ctx, original, D(2027, 5, 1), D(2027, 5, 14))

    assert await _snapshot(db_session) == before


# --- проверки: отказ не оставляет ни заявки, ни шагов -------------------------------------------


async def test_only_the_employee_and_hr_may_transfer(db_session) -> None:
    ctx = await make_ctx(db_session)
    original = await _leave(db_session, ctx)
    manager = await make_account(db_session, employee_id=ctx.manager_id, role="employee")
    accountant = await make_account(db_session, login="tr-acc", role="accountant")
    before = await _snapshot(db_session)

    for actor in (manager, accountant):
        with pytest.raises(LeaveRequestPermissionError):
            await create_transfer_request(
                db_session,
                original.id,
                LeaveTransferCreate(start_date=D(2027, 5, 1), quantity=14),
                actor=actor,
            )

    assert await _snapshot(db_session) == before


async def test_a_stranger_learns_nothing_about_the_status_of_the_request(db_session) -> None:
    # Право проверяется ДО статуса: иначе по тексту отказа посторонний узнавал бы статус заявки.
    ctx = await make_ctx(db_session)
    original = await _leave(db_session, ctx, status="pending")
    stranger = await make_ctx(db_session)

    with pytest.raises(LeaveRequestPermissionError):
        await create_transfer_request(
            db_session,
            original.id,
            LeaveTransferCreate(start_date=D(2027, 5, 1), quantity=14),
            actor=await _acc(db_session, stranger.own_account_id),
        )


async def test_a_missing_request_is_a_refusal(db_session) -> None:
    ctx = await make_ctx(db_session)
    with pytest.raises(LeaveRequestError, match="не найдена"):
        await create_transfer_request(
            db_session,
            987654321,
            LeaveTransferCreate(start_date=D(2027, 5, 1), quantity=14),
            actor=await _acc(db_session, ctx.hr_account_id),
        )


@pytest.mark.parametrize("status", ["pending", "rejected", "superseded"])
async def test_only_an_approved_request_is_transferred(db_session, status) -> None:
    ctx = await make_ctx(db_session)
    original = await _leave(db_session, ctx, status=status)
    await _refused(db_session, ctx, original, D(2027, 5, 1), quantity=14, match="согласованную")


async def test_an_approved_cancellation_is_not_transferred(db_session) -> None:
    ctx = await make_ctx(db_session)
    original = await _leave(db_session, ctx)
    hr = await _acc(db_session, ctx.hr_account_id)
    cancellation = (await create_cancellation_request(db_session, original.id, actor=hr)).request
    await _approve(db_session, cancellation)
    await _refused(
        db_session, ctx, cancellation, D(2027, 5, 1), quantity=14, match="не отсутствие"
    )


async def test_the_leave_of_a_terminated_employee_is_not_transferred(db_session) -> None:
    ctx = await make_ctx(db_session)
    original = await _leave(db_session, ctx)
    await terminate(db_session, ctx.employee_id)
    await _refused(db_session, ctx, original, D(2027, 5, 1), quantity=14, match="уволен")


@pytest.mark.parametrize("code", ["sick", "time_off", "time_off_hours", "business_trip"])
async def test_a_kind_that_is_not_a_leave_is_not_transferred(db_session, code) -> None:
    ctx = await make_ctx(db_session)
    original = await _leave(db_session, ctx, code)
    await _refused(db_session, ctx, original, D(2027, 5, 1), quantity=14, match="не переносится")


@pytest.mark.parametrize("code", ["annual_paid", "additional_paid", "unpaid", "study"])
async def test_every_leave_is_transferred_even_a_kind_out_of_use(db_session, code) -> None:
    ctx = await make_ctx(db_session)
    await load_calendar(db_session)
    kind = await kind_by_code(db_session, code)
    kind.is_active = False  # право на отпуск уже согласовано
    original = await _leave(db_session, ctx, code)

    created = await _transfer(db_session, ctx, original, D(2027, 6, 1), quantity=14)

    assert created.request.status == "pending"


@pytest.mark.parametrize("start", [TODAY, TODAY - datetime.timedelta(days=3)])
async def test_a_leave_that_has_started_is_not_transferred(db_session, start) -> None:
    ctx = await make_ctx(db_session)
    end = start + datetime.timedelta(days=13)
    original = await _leave(db_session, ctx, start=start, end=end)
    await _refused(db_session, ctx, original, D(2027, 5, 1), quantity=14, match="уже начался")


async def test_a_leave_that_starts_tomorrow_is_transferred_even_to_today(db_session) -> None:
    ctx = await make_ctx(db_session)
    tomorrow = TODAY + datetime.timedelta(days=1)
    original = await _leave(
        db_session, ctx, start=tomorrow, end=tomorrow + datetime.timedelta(days=13)
    )

    created = await _transfer(db_session, ctx, original, TODAY, quantity=14)

    assert created.request.start_date == TODAY


async def test_the_today_is_the_business_day_not_the_utc_day(db_session, monkeypatch) -> None:
    # 22:00 UTC 22.12 - в Москве уже 23.12: отпуск с 23.12 начался.
    moment = datetime.datetime(2026, 12, 22, 22, 0, tzinfo=datetime.UTC)
    monkeypatch.setattr(business_day, "utcnow", lambda: moment)
    ctx = await make_ctx(db_session)
    original = await _leave(db_session, ctx, start=D(2026, 12, 23), end=D(2026, 12, 30))
    await _refused(db_session, ctx, original, D(2027, 5, 1), quantity=5, match="уже начался")


async def test_an_open_transfer_blocks_a_transfer_and_a_cancellation(db_session) -> None:
    ctx = await make_ctx(db_session)
    original = await _leave(db_session, ctx)
    hr = await _acc(db_session, ctx.hr_account_id)
    first = (await _transfer(db_session, ctx, original, D(2027, 5, 1), quantity=14)).request

    await _refused(db_session, ctx, original, D(2027, 6, 1), quantity=14, match="уже есть")
    with pytest.raises(LeaveRequestError, match="уже есть"):
        await create_cancellation_request(db_session, original.id, actor=hr)

    # отозванный перенос не мешает новому
    await withdraw_leave_request(db_session, first.id, actor=hr, now=NOW)
    again = await _transfer(db_session, ctx, original, D(2027, 6, 1), quantity=14)
    assert again.request.status == "pending"


async def test_an_open_cancellation_blocks_a_transfer(db_session) -> None:
    ctx = await make_ctx(db_session)
    original = await _leave(db_session, ctx)
    hr = await _acc(db_session, ctx.hr_account_id)
    await create_cancellation_request(db_session, original.id, actor=hr)
    await _refused(db_session, ctx, original, D(2027, 6, 1), quantity=14, match="уже есть")


async def test_the_new_start_is_not_in_the_past(db_session) -> None:
    ctx = await make_ctx(db_session)
    original = await _leave(db_session, ctx)
    yesterday = TODAY - datetime.timedelta(days=1)
    await _refused(db_session, ctx, original, yesterday, quantity=14, match="раньше сегодняшнего")


async def test_the_same_period_is_not_a_transfer(db_session) -> None:
    ctx = await make_ctx(db_session)
    original = await _leave(db_session, ctx)
    await _refused(db_session, ctx, original, START, END, match="совпадает")
    await _refused(db_session, ctx, original, START, quantity=14, match="совпадает")


@pytest.mark.parametrize(
    ("start", "end"),
    [(D(2027, 3, 3), END), (START, D(2027, 3, 12))],
    ids=["same_end", "same_start"],
)
async def test_one_changed_date_is_enough_for_a_transfer(db_session, start, end) -> None:
    ctx = await make_ctx(db_session)
    original = await _leave(db_session, ctx)

    transfer = (await _transfer(db_session, ctx, original, start, end)).request

    assert (transfer.start_date, transfer.end_date) == (start, end)
    assert transfer.quantity == Decimal(12)


async def test_the_refusal_names_both_numbers_of_days_in_one_form(db_session) -> None:
    # Исходное количество приходит из базы как `14.00`, новое - из расчёта как `15`.
    ctx = await make_ctx(db_session)
    original = await _leave(db_session, ctx)

    with pytest.raises(LeaveRequestError) as excinfo:
        await _transfer(db_session, ctx, original, D(2027, 5, 1), quantity=15)

    assert str(excinfo.value) == (
        "Дней в переносе (15) больше, чем в исходной заявке (14): "
        "дополнительные дни подаются отдельной заявкой"
    )


async def test_the_days_are_not_more_than_in_the_original(db_session) -> None:
    ctx = await make_ctx(db_session)
    original = await _leave(db_session, ctx)
    await _refused(db_session, ctx, original, D(2027, 5, 1), quantity=15, match="больше")
    await _refused(db_session, ctx, original, D(2027, 5, 1), D(2027, 5, 15), match="больше")

    # меньше можно, в том числе с той же датой начала
    created = await _transfer(db_session, ctx, original, START, quantity=13)
    assert created.request.quantity == Decimal(13)


async def test_the_days_are_counted_by_the_rule_of_the_kind(db_session) -> None:
    # Основной отпуск не считает праздники: период 25.04-09.05 - 15 календарных
    # дней, из них 1 мая праздник: 14 дней.
    ctx = await make_ctx(db_session)
    await load_calendar(db_session)
    original = await _leave(db_session, ctx, "annual_paid")

    created = await _transfer(db_session, ctx, original, D(2027, 4, 25), D(2027, 5, 9))

    assert created.request.quantity == Decimal(14)


@pytest.mark.parametrize(
    ("extra", "match"),
    [
        ({}, "дату окончания или количество"),
        ({"end": D(2027, 5, 14), "quantity": 14}, "не оба"),
        ({"end": D(2027, 4, 30)}, "раньше даты начала"),
        ({"quantity": 0}, "больше нуля"),
    ],
)
async def test_the_form_of_the_period_is_the_one_of_the_submission(
    db_session, extra, match
) -> None:
    ctx = await make_ctx(db_session)
    original = await _leave(db_session, ctx)
    await _refused(db_session, ctx, original, D(2027, 5, 1), match=match, **extra)


# --- срок использования (`BR-6`, п. 56): приём 01.01.2020, рабочий год = календарный ------------

LAST_DAY = D(2028, 12, 31)  # рабочий год 2027 кончается 01.01.2028 (исключительно) + 12 месяцев


@pytest.mark.parametrize("code", ["annual_paid", "additional_paid"])
async def test_the_last_day_of_the_deadline_passes_and_the_next_one_asks(db_session, code) -> None:
    ctx = await make_ctx(db_session)
    await load_calendar(db_session, (2027, 2028, 2029))
    original = await _leave(db_session, ctx, code)
    before = await _snapshot(db_session)

    with pytest.raises(TransferDeadlineNotConfirmedError) as excinfo:
        await _transfer(db_session, ctx, original, D(2028, 12, 25), D(2029, 1, 1))
    assert (excinfo.value.last_day, excinfo.value.requested_end) == (LAST_DAY, D(2029, 1, 1))
    assert await _snapshot(db_session) == before

    created = await _transfer(db_session, ctx, original, D(2028, 12, 25), LAST_DAY)
    assert created.request.end_date == LAST_DAY


async def test_the_confirmed_overrun_of_the_deadline_is_created(db_session) -> None:
    ctx = await make_ctx(db_session)
    await load_calendar(db_session, (2027, 2028, 2029))
    original = await _leave(db_session, ctx, "annual_paid")

    created = await _transfer(
        db_session,
        ctx,
        original,
        D(2029, 2, 1),
        D(2029, 2, 10),
        confirm_deadline_overrun=True,
    )

    assert created.request.status == "pending"
    # подтверждение не хранится: показ согласующему вычисляет выход за срок по самому переносу
    assert await usage_deadline(db_session, created.request) == LAST_DAY
    assert created.request.end_date > LAST_DAY


@pytest.mark.parametrize("code", ["unpaid", "study"])
async def test_a_leave_not_given_for_a_working_year_has_no_deadline(db_session, code) -> None:
    ctx = await make_ctx(db_session)
    original = await _leave(db_session, ctx, code)

    created = await _transfer(db_session, ctx, original, D(2035, 1, 1), quantity=14)

    assert created.request.status == "pending"
    assert await usage_deadline(db_session, original) is None


@pytest.mark.parametrize(
    ("start", "last_day"),
    [
        # рабочий год [28.02.2026, 28.02.2027) + 12 месяцев = 28.02.2028: високосный год, день
        # прибавляется к концу года, а не к дате приёма (граница в докстринге usage_deadline)
        (D(2027, 1, 10), D(2028, 2, 27)),
        # рабочий год [28.02.2027, 29.02.2028) + 12 месяцев = 28.02.2029
        (D(2027, 3, 1), D(2029, 2, 27)),
    ],
)
async def test_the_deadline_of_an_employee_hired_on_the_29th_of_february(
    db_session, start, last_day
) -> None:
    ctx = await make_ctx(db_session)
    employee = await db_session.get_one(Employee, ctx.employee_id)
    employee.hire_date = D(2024, 2, 29)
    await load_calendar(db_session, (2027, 2028, 2029))
    original = await _leave(
        db_session, ctx, "annual_paid", start=start, end=start + datetime.timedelta(days=13)
    )
    first = last_day - datetime.timedelta(days=3)

    assert await usage_deadline(db_session, original) == last_day
    with pytest.raises(TransferDeadlineNotConfirmedError):
        await _transfer(db_session, ctx, original, first, last_day + datetime.timedelta(days=1))
    assert (await _transfer(db_session, ctx, original, first, last_day)).request.id


async def test_the_deadline_is_the_parameter_not_a_number_in_the_code(db_session) -> None:
    ctx = await make_ctx(db_session)
    original = await _leave(db_session, ctx, "annual_paid")
    await db_session.execute(
        text(
            "UPDATE business_rules_config SET value = '6' "
            "WHERE key = 'leave_usage_deadline_months'"
        )
    )

    assert await usage_deadline(db_session, original) == D(2028, 6, 30)


async def test_a_leave_before_the_hire_date_has_the_deadline_of_the_first_working_year(
    db_session,
) -> None:
    """П. 56: заявка раньше даты приёма (дату исправили в обход проверки п. 86) переносится, год
    берётся по дате приёма."""
    ctx = await make_ctx(db_session)
    await load_calendar(db_session, (2027, 2028, 2029))
    employee = await db_session.get_one(Employee, ctx.employee_id)
    employee.hire_date = D(2027, 4, 1)
    original = await _leave(db_session, ctx, "annual_paid")

    with pytest.raises(TransferDeadlineNotConfirmedError) as excinfo:
        await _transfer(db_session, ctx, original, D(2029, 3, 26), D(2029, 4, 1))
    assert excinfo.value.last_day == D(2029, 3, 31)
    assert (await _transfer(db_session, ctx, original, D(2027, 6, 1), quantity=7)).request.id


async def test_a_deadline_beyond_the_last_date_is_no_overflow(db_session) -> None:
    ctx = await make_ctx(db_session)
    original = await _leave(
        db_session, ctx, "annual_paid", start=D(9998, 3, 1), end=D(9998, 3, 14)
    )
    assert await usage_deadline(db_session, original) == datetime.date.max


# --- цепочка переносов ----------------------------------------------------------------------------


async def test_a_second_transfer_counts_the_deadline_from_the_first_request(db_session) -> None:
    ctx = await make_ctx(db_session)
    await load_calendar(db_session, (2027, 2028, 2029))
    original = await _leave(db_session, ctx, "annual_paid")
    first = await _approve(
        db_session,
        (await _transfer(db_session, ctx, original, D(2028, 2, 1), D(2028, 2, 14))).request,
    )

    # по самому переносу (рабочий год 2028) срок был бы 31.12.2029 и предупреждения не было бы
    with pytest.raises(TransferDeadlineNotConfirmedError) as excinfo:
        await _transfer(db_session, ctx, first, D(2029, 2, 1), D(2029, 2, 10))
    assert excinfo.value.last_day == LAST_DAY

    second = (await _transfer(db_session, ctx, first, D(2028, 6, 1), D(2028, 6, 14))).request
    assert (second.related_kind, second.related_request_id) == ("transfer", first.id)
    for request in (original, first, second):
        assert await usage_deadline(db_session, request) == LAST_DAY


async def test_the_second_transfer_is_limited_by_the_days_of_the_first(db_session) -> None:
    ctx = await make_ctx(db_session)
    original = await _leave(db_session, ctx)
    first = await _approve(
        db_session,
        (await _transfer(db_session, ctx, original, D(2027, 5, 1), quantity=10)).request,
    )
    await _refused(db_session, ctx, first, D(2027, 6, 1), quantity=11, match="больше")


async def test_a_cycle_of_transfers_is_a_loud_refusal_not_a_hang(db_session) -> None:
    ctx = await make_ctx(db_session)
    await load_calendar(db_session)
    original = await _leave(db_session, ctx, "annual_paid")
    transfer = await _approve(
        db_session,
        (await _transfer(db_session, ctx, original, D(2027, 5, 11), quantity=14)).request,
    )
    # в обход сервиса: исходная объявлена переносом своего же переноса
    await db_session.execute(
        text(
            "UPDATE leave_requests SET related_request_id = :parent, related_kind = 'transfer' "
            "WHERE id = :id"
        ),
        {"parent": transfer.id, "id": original.id},
    )
    before = await _snapshot(db_session)

    with pytest.raises(TransferChainError, match="цикл"):
        await _transfer(db_session, ctx, transfer, D(2027, 7, 1), quantity=14)

    assert await _snapshot(db_session) == before


# --- замещение, отмена перенесённого, резерв ------------------------------------------------------


async def test_the_approved_transfer_supersedes_the_original_and_can_be_cancelled(
    db_session,
) -> None:
    ctx = await make_ctx(db_session)
    original = await _leave(db_session, ctx)
    hr = await _acc(db_session, ctx.hr_account_id)
    transfer = await _approve(
        db_session, (await _transfer(db_session, ctx, original, D(2027, 5, 1), quantity=14)).request
    )
    await db_session.refresh(original)
    assert (original.status, transfer.status) == ("superseded", "approved")

    cancellation = (await create_cancellation_request(db_session, transfer.id, actor=hr)).request

    assert (cancellation.related_kind, cancellation.related_request_id) == (
        "cancellation",
        transfer.id,
    )
    await _approve(db_session, cancellation)
    await db_session.refresh(transfer)
    assert transfer.status == "superseded"


async def test_a_pending_transfer_does_not_change_what_is_available(db_session) -> None:
    ctx = await make_ctx(db_session)
    await load_calendar(db_session, years=(2026, 2027, 2028))
    original = await _leave(db_session, ctx, "annual_paid")
    await _leave(  # обычная заявка на согласовании держит 7 дней
        db_session, ctx, "annual_paid", start=D(2027, 9, 1), end=D(2027, 9, 7), status="pending"
    )

    async def available() -> Decimal:
        with pytest.raises(BalanceOverrunNotConfirmedError) as excinfo:
            await create_leave_request(
                db_session,
                LeaveRequestCreate(
                    employee_id=ctx.employee_id,
                    leave_type_id=original.leave_type_id,
                    start_date=D(2028, 1, 11),
                    quantity=300,
                ),
                actor=await db_session.get_one(Account, ctx.hr_account_id),
            )
        return excinfo.value.available

    before = await available()
    await _transfer(db_session, ctx, original, D(2027, 6, 1), quantity=14)

    assert await available() == before
    assert await reserved_quantity(
        db_session, ctx.employee_id, original.leave_type_id
    ) == Decimal(7)
