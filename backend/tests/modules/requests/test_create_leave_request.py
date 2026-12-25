"""Создание заявки на отсутствие: количество, остаток с резервом, запись, маршрут (T-M3-05).

Критерии - `FR-REQ-001` (`requirements.md` v1.52, раздел 13 п. 49-50), `FR-DAYOFF-001`,
`FR-DAYOFF-002`, `FR-EMP-004` (подача от имени уволенного закрыта), `plan.md` §4 v1.44: по случаю
на каждое правило. Остаток задаётся ВИДОМ теста без начисления (`helpers.make_kind`), поэтому
числа точные; начисление основного вида проверяет отдельный тест.
"""

from __future__ import annotations

import datetime
from decimal import Decimal

import pytest
from sqlalchemy import func, select, text

from app.models.account import Account
from app.models.approval_step import ApprovalStep
from app.models.employee import Employee
from app.models.leave_request import LeaveRequest
from app.modules.approvals.routing import (
    ApprovalRouteInvalidError,
    ApprovalRouteNotFoundError,
)
from app.modules.balances.service import get_total_balance
from app.modules.calendar.day_count import ProductionCalendarNotLoadedError, count_leave_days
from app.modules.requests.reservation import ReservationRuleMissingError, reserved_quantity
from app.modules.requests.service import (
    BalanceOverrunNotConfirmedError,
    LeaveRequestError,
    clean_text,
    create_leave_request,
)
from app.schemas.leave_request import LeaveRequestCreate
from tests.business_day import seeded_business_today
from tests.modules.requests.helpers import (
    Ctx,
    delete_default_route,
    give_balance,
    kind_by_code,
    load_calendar,
    make_ctx,
    make_kind,
    terminate,
)

D = datetime.date
START = D(2026, 7, 1)
NEXT = D(2026, 9, 1)  # вторая заявка того же сотрудника: даты не пересекаются (`T-M3-42`)
THIRD = D(2026, 11, 1)


def _payload(ctx: Ctx, kind, *, days: int = 28, start: D = START, **extra) -> LeaveRequestCreate:
    return LeaveRequestCreate(
        employee_id=ctx.employee_id,
        leave_type_id=kind.id,
        start_date=start,
        end_date=start + datetime.timedelta(days=days - 1),
        **extra,
    )


async def _submit(session, ctx: Ctx, kind, *, days: int = 28, **extra):
    return await create_leave_request(
        session,
        _payload(ctx, kind, days=days, **extra),
        actor=await session.get_one(Account, ctx.hr_account_id),
    )


async def _count(session, model) -> int:
    return await session.scalar(select(func.count()).select_from(model))


# --- резерв: заявки на согласовании заняты --------------------------------------------------


async def test_three_requests_of_28_days_on_one_balance_the_second_needs_a_confirmation(
    db_session,
) -> None:
    # Дыра, ради которой принято решение п. 50: без резерва каждая из трёх заявок прошла бы
    # проверку против одного и того же остатка.
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session)
    await give_balance(db_session, ctx, kind, 28)

    first = await _submit(db_session, ctx, kind)
    with pytest.raises(BalanceOverrunNotConfirmedError) as second:
        await _submit(db_session, ctx, kind, start=NEXT)
    confirmed = await _submit(db_session, ctx, kind, start=NEXT, confirm_balance_overrun=True)
    with pytest.raises(BalanceOverrunNotConfirmedError) as third:
        await _submit(db_session, ctx, kind, start=THIRD)

    assert first.request.balance_overrun_confirmed is False
    assert (second.value.requested, second.value.available) == (Decimal(28), Decimal(0))
    assert confirmed.request.balance_overrun_confirmed is True
    assert third.value.available == Decimal(-28)  # две заявки по 28 на остаток 28
    assert await reserved_quantity(db_session, ctx.employee_id, kind.id) == Decimal(56)


async def test_only_requests_on_approval_hold_days(db_session) -> None:
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session)
    await give_balance(db_session, ctx, kind, 28)
    first = await _submit(db_session, ctx, kind)
    assert await reserved_quantity(db_session, ctx.employee_id, kind.id) == Decimal(28)

    for status in ("approved", "rejected", "superseded"):
        first.request.status = status
        await db_session.flush()
        assert await reserved_quantity(db_session, ctx.employee_id, kind.id) == Decimal(0), status
    first.request.status = "cancelled"
    first.request.withdrawn_by_account_id = ctx.hr_account_id
    first.request.withdrawn_at = datetime.datetime(2026, 7, 2, tzinfo=datetime.UTC)
    await db_session.flush()
    assert await reserved_quantity(db_session, ctx.employee_id, kind.id) == Decimal(0)


async def test_a_rejected_and_a_cancelled_request_free_the_days_for_a_new_one(db_session) -> None:
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session)
    await give_balance(db_session, ctx, kind, 28)
    rejected = await _submit(db_session, ctx, kind)
    rejected.request.status = "rejected"
    await db_session.flush()

    again = await _submit(db_session, ctx, kind)  # без подтверждения: дни свободны

    assert again.request.balance_overrun_confirmed is False


async def test_the_reserve_is_per_employee_and_per_kind(db_session) -> None:
    ctx = await make_ctx(db_session)
    other = await make_ctx(db_session)
    kind = await make_kind(db_session)
    other_kind = await make_kind(db_session)
    for who, k in ((ctx, kind), (other, kind), (ctx, other_kind)):
        await give_balance(db_session, who, k, 28)
    await _submit(db_session, ctx, kind)

    # Чужой сотрудник и другой вид резерва не видят: оба укладываются в свой остаток.
    await _submit(db_session, other, kind)
    await _submit(db_session, ctx, other_kind, start=NEXT)

    assert await reserved_quantity(db_session, ctx.employee_id, kind.id) == Decimal(28)
    assert await reserved_quantity(db_session, other.employee_id, kind.id) == Decimal(28)
    assert await reserved_quantity(db_session, ctx.employee_id, other_kind.id) == Decimal(28)


async def test_the_request_equal_to_the_available_balance_is_not_an_overrun(db_session) -> None:
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session)
    await give_balance(db_session, ctx, kind, 14)

    # Подтверждение у заявки без превышения ни на что не влияет: в заявке остаётся ложь.
    created = await _submit(db_session, ctx, kind, days=14, confirm_balance_overrun=True)

    assert created.request.balance_overrun_confirmed is False


async def test_one_day_over_the_balance_is_an_overrun(db_session) -> None:
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session)
    await give_balance(db_session, ctx, kind, 14)

    with pytest.raises(BalanceOverrunNotConfirmedError) as excinfo:
        await _submit(db_session, ctx, kind, days=15)

    assert (excinfo.value.requested, excinfo.value.available) == (Decimal(15), Decimal(14))
    assert excinfo.value.unit == "calendar_days"
    assert "подтвердите превышение" in str(excinfo.value)
    assert await _count(db_session, LeaveRequest) == 0


async def test_a_kind_without_the_balance_flag_is_not_checked_at_all(db_session) -> None:
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session, tracked=False)

    created = await _submit(db_session, ctx, kind, days=300)

    assert created.request.balance_overrun_confirmed is False
    assert created.request.quantity == Decimal(300)


async def test_the_overrun_does_not_block_any_kind_it_asks_for_the_confirmation(db_session) -> None:
    # Единое поведение (п. 49): и вид в днях, и вид в часах подаются с подтверждением.
    ctx = await make_ctx(db_session)
    days_kind = await make_kind(db_session)
    hours_kind = await make_kind(db_session, unit="hours", counted="none")

    by_days = await _submit(db_session, ctx, days_kind, confirm_balance_overrun=True)
    by_hours = await _submit(
        db_session,
        ctx,
        hours_kind,
        days=1,
        start=NEXT,
        quantity=Decimal("4.50"),
        confirm_balance_overrun=True,
    )

    assert by_days.request.balance_overrun_confirmed is True
    assert by_hours.request.balance_overrun_confirmed is True


async def test_the_main_kind_is_accrued_before_the_balance_is_read(db_session) -> None:
    # Без ленивого начисления (`T-M2-19`) остаток основного вида ноль, и заявку отказали бы за
    # дни, которые просто не были начислены.
    ctx = await make_ctx(db_session)
    await load_calendar(db_session)
    employee = await db_session.get(Employee, ctx.employee_id)
    today = seeded_business_today()
    employee.hire_date = today - datetime.timedelta(days=300)
    employee.created_at = datetime.datetime(
        employee.hire_date.year, employee.hire_date.month, employee.hire_date.day,
        tzinfo=datetime.UTC,
    )
    await db_session.flush()
    main = await kind_by_code(db_session, "annual_paid")
    assert await get_total_balance(db_session, ctx.employee_id, main.id) == Decimal(0)

    created = await _submit(db_session, ctx, main, days=7)
    with pytest.raises(BalanceOverrunNotConfirmedError):
        await _submit(db_session, ctx, main, days=28, start=NEXT)

    assert created.request.balance_overrun_confirmed is False
    assert await get_total_balance(db_session, ctx.employee_id, main.id) > Decimal(0)


# --- количество ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("counted", "expected"), [("all", 5), ("weekends_only", 4), ("none", 2)]
)
async def test_the_quantity_is_counted_by_the_rule_of_the_kind(
    db_session, counted: str, expected: int
) -> None:
    # 1-5 мая 2026: праздник, суббота, воскресенье, два рабочих дня.
    ctx = await make_ctx(db_session)
    await load_calendar(db_session)
    kind = await make_kind(db_session, counted=counted, tracked=False)

    created = await create_leave_request(
        db_session,
        LeaveRequestCreate(
            employee_id=ctx.employee_id,
            leave_type_id=kind.id,
            start_date=D(2026, 5, 1),
            end_date=D(2026, 5, 5),
        ),
        actor=await db_session.get_one(Account, ctx.hr_account_id),
    )

    assert created.request.quantity == Decimal(expected)


async def test_a_period_over_the_turn_of_the_year_is_counted_over_both_years(db_session) -> None:
    ctx = await make_ctx(db_session)
    await load_calendar(db_session)
    kind = await make_kind(db_session, counted="none", tracked=False)

    # 31.12.2026 - четверг (рабочий), 01.01 - праздник, 02.01 - суббота, 03.01 - воскресенье,
    # 04.01 - понедельник (рабочий): рабочих два.
    created = await create_leave_request(
        db_session,
        LeaveRequestCreate(
            employee_id=ctx.employee_id,
            leave_type_id=kind.id,
            start_date=D(2026, 12, 31),
            end_date=D(2027, 1, 4),
        ),
        actor=await db_session.get_one(Account, ctx.hr_account_id),
    )

    assert created.request.quantity == Decimal(2)


async def test_a_year_that_is_not_loaded_refuses_and_writes_nothing(db_session) -> None:
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session, counted="weekends_only", tracked=False)

    with pytest.raises(ProductionCalendarNotLoadedError) as excinfo:
        await _submit(db_session, ctx, kind, days=7)

    assert "не загружен" in str(excinfo.value)
    assert await _count(db_session, LeaveRequest) == 0
    assert await _count(db_session, ApprovalStep) == 0


async def test_an_hours_kind_takes_the_quantity_from_the_input_not_from_the_dates(
    db_session,
) -> None:
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session, unit="hours", counted="none", tracked=False)

    created = await _submit(db_session, ctx, kind, days=1, quantity=Decimal("3.50"))

    assert created.request.quantity == Decimal("3.50")


@pytest.mark.parametrize("quantity", [None, Decimal(0), Decimal(-2)])
async def test_an_hours_kind_without_a_positive_quantity_is_refused(
    db_session, quantity
) -> None:
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session, unit="hours", counted="none", tracked=False)

    with pytest.raises(LeaveRequestError, match="количество часов"):
        await _submit(db_session, ctx, kind, days=1, quantity=quantity)


async def test_an_hours_kind_refuses_an_end_date_before_the_start(db_session) -> None:
    # Текст называет настоящую причину: без проверки порядка дат ту же заявку отверг бы потолок
    # часов («больше, чем часов в сутках за период»), а не база.
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session, unit="hours", counted="none", tracked=False)

    with pytest.raises(LeaveRequestError, match="Дата окончания раньше даты начала"):
        await _submit(db_session, ctx, kind, days=0, quantity=Decimal(4))

    assert await _count(db_session, LeaveRequest) == 0


async def test_a_days_kind_refuses_both_forms_together_and_neither(db_session) -> None:
    # Два источника истины недопустимы (`plan.md` v1.45): дата окончания И количество - отказ;
    # ни той, ни другого - тоже.
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session, tracked=False)

    with pytest.raises(LeaveRequestError, match="либо дату окончания, либо количество"):
        await _submit(db_session, ctx, kind, days=3, quantity=Decimal(3))
    with pytest.raises(LeaveRequestError, match="Укажите дату окончания или количество"):
        await create_leave_request(
            db_session,
            LeaveRequestCreate(
                employee_id=ctx.employee_id, leave_type_id=kind.id, start_date=START
            ),
            actor=await db_session.get_one(Account, ctx.hr_account_id),
        )
    assert await _count(db_session, LeaveRequest) == 0


async def _submit_by_count(session, ctx, kind, quantity, *, start=START, **extra):
    return await create_leave_request(
        session,
        LeaveRequestCreate(
            employee_id=ctx.employee_id,
            leave_type_id=kind.id,
            start_date=start,
            quantity=quantity,
            **extra,
        ),
        actor=await session.get_one(Account, ctx.hr_account_id),
    )


@pytest.mark.parametrize("counted", ["all", "weekends_only", "none"])
async def test_the_number_of_days_instead_of_the_end_date_gives_exactly_that_number(
    db_session, counted: str
) -> None:
    # ИНВАРИАНТ, связывающий обе формы: дата окончания, выведенная из N, при прямом подсчёте даёт
    # ровно N. Период с 1 мая 2026 (праздник, выходные внутри) и с началом на празднике.
    await load_calendar(db_session)
    kind = await make_kind(db_session, counted=counted, tracked=False)

    for n in (1, 2, 5, 14):
        # Начало на празднике нужно каждому случаю, поэтому сотрудник у каждого свой (`T-M3-42`).
        ctx = await make_ctx(db_session)
        created = await _submit_by_count(db_session, ctx, kind, Decimal(n), start=D(2026, 5, 1))
        request = created.request
        assert request.quantity == Decimal(n)
        assert request.end_date >= request.start_date
        forward = await count_leave_days(
            db_session, request.start_date, request.end_date, counted
        )
        assert forward == n, (counted, n, request.end_date)


async def test_the_end_date_of_the_number_form_is_the_nth_counted_day_with_a_holiday_inside(
    db_session,
) -> None:
    ctx = await make_ctx(db_session)
    await load_calendar(db_session)
    kind = await make_kind(db_session, counted="none", tracked=False)

    # С 29 апреля 2026 (среда): 29, 30 апреля рабочие, 1 мая - праздник, 2-3 мая - выходные,
    # 4 мая - рабочий: пятый рабочий день - 6 мая; праздник и выходные внутри периода входят.
    created = await _submit_by_count(db_session, ctx, kind, Decimal(5), start=D(2026, 4, 29))

    assert created.request.end_date == D(2026, 5, 6)


async def test_the_number_form_over_the_turn_of_the_year_reads_both_years(db_session) -> None:
    ctx = await make_ctx(db_session)
    await load_calendar(db_session)
    kind = await make_kind(db_session, counted="weekends_only", tracked=False)

    created = await _submit_by_count(db_session, ctx, kind, Decimal(14), start=D(2026, 12, 25))

    # С 25 декабря: 14 дней, 1 января - праздник и не считается: 15 календарных дней.
    assert created.request.end_date == D(2027, 1, 8)
    assert created.request.quantity == Decimal(14)


async def test_the_number_form_into_a_year_that_is_not_loaded_refuses_and_writes_nothing(
    db_session,
) -> None:
    ctx = await make_ctx(db_session)
    await load_calendar(db_session, years=(2026,))
    kind = await make_kind(db_session, counted="none", tracked=False)

    with pytest.raises(ProductionCalendarNotLoadedError) as excinfo:
        await _submit_by_count(db_session, ctx, kind, Decimal(20), start=D(2026, 12, 21))

    assert "2027" in str(excinfo.value)
    assert await _count(db_session, LeaveRequest) == 0
    assert await _count(db_session, ApprovalStep) == 0


@pytest.mark.parametrize(
    ("quantity", "fragment"),
    [(Decimal(0), "больше нуля"), (Decimal(-3), "больше нуля"), (Decimal("2.5"), "целым")],
)
async def test_the_number_of_days_must_be_a_positive_integer(
    db_session, quantity: Decimal, fragment: str
) -> None:
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session, tracked=False)

    with pytest.raises(LeaveRequestError, match=fragment):
        await _submit_by_count(db_session, ctx, kind, quantity)

    assert await _count(db_session, LeaveRequest) == 0


async def test_the_number_form_counts_toward_the_balance_check(db_session) -> None:
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session)
    await give_balance(db_session, ctx, kind, 10)

    with pytest.raises(BalanceOverrunNotConfirmedError) as excinfo:
        await _submit_by_count(db_session, ctx, kind, Decimal(11))
    created = await _submit_by_count(
        db_session, ctx, kind, Decimal(11), confirm_balance_overrun=True
    )

    assert (excinfo.value.requested, excinfo.value.available) == (Decimal(11), Decimal(10))
    assert created.request.balance_overrun_confirmed is True


async def test_the_hours_kind_does_not_take_the_number_of_days_form(db_session) -> None:
    # У вида в часах количество - это ЧАСЫ (`FR-DAYOFF-001`), а не число дней: форма «количество
    # вместо даты окончания» к нему не применяется, дата окончания обязательна.
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session, unit="hours", counted="none", tracked=False)

    with pytest.raises(LeaveRequestError, match="укажите дату окончания периода") as excinfo:
        await _submit_by_count(db_session, ctx, kind, Decimal(4))

    assert "это часы" in str(excinfo.value)
    assert await _count(db_session, LeaveRequest) == 0


async def test_a_period_without_a_counted_day_is_refused(db_session) -> None:
    # Выходные внутри вида «только рабочие дни»: количество ноль, а `CHECK` базы требует > 0.
    ctx = await make_ctx(db_session)
    await load_calendar(db_session)
    kind = await make_kind(db_session, counted="none", tracked=False)

    with pytest.raises(LeaveRequestError, match="ни одного дня"):
        await create_leave_request(
            db_session,
            LeaveRequestCreate(
                employee_id=ctx.employee_id,
                leave_type_id=kind.id,
                start_date=D(2026, 5, 2),
                end_date=D(2026, 5, 3),
            ),
            actor=await db_session.get_one(Account, ctx.hr_account_id),
        )


# --- поля по виду ---------------------------------------------------------------------------


@pytest.mark.parametrize("code", ["time_off", "time_off_hours"])
async def test_a_time_off_without_a_basis_is_refused_and_with_a_basis_accepted(
    db_session, code: str
) -> None:
    ctx = await make_ctx(db_session)
    kind = await kind_by_code(db_session, code)
    await load_calendar(db_session)
    extra = {"quantity": Decimal(4)} if kind.unit == "hours" else {}

    with pytest.raises(LeaveRequestError, match="основание"):
        await _submit(db_session, ctx, kind, days=1, confirm_balance_overrun=True, **extra)
    created = await _submit(
        db_session, ctx, kind, days=1, basis="personal", confirm_balance_overrun=True, **extra
    )

    assert created.request.basis == "personal"


async def test_a_worked_date_needs_a_compensation_basis(db_session) -> None:
    ctx = await make_ctx(db_session)
    kind = await kind_by_code(db_session, "time_off")
    await load_calendar(db_session)

    with pytest.raises(LeaveRequestError, match="основании-компенсации"):
        await _submit(
            db_session, ctx, kind, days=1, basis="personal", worked_date=D(2026, 6, 6),
            confirm_balance_overrun=True,
        )
    created = await _submit(
        db_session, ctx, kind, days=1, basis="weekend_holiday_work", worked_date=D(2026, 6, 6),
        confirm_balance_overrun=True,
    )

    assert created.request.worked_date == D(2026, 6, 6)


async def test_a_basis_on_a_kind_that_is_not_a_time_off_is_refused(db_session) -> None:
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session, tracked=False)

    with pytest.raises(LeaveRequestError, match="только для отгула"):
        await _submit(db_session, ctx, kind, days=2, basis="personal")


async def test_a_business_trip_needs_the_place_and_the_purpose(db_session) -> None:
    ctx = await make_ctx(db_session)
    kind = await kind_by_code(db_session, "business_trip")

    with pytest.raises(LeaveRequestError) as both:
        await _submit(db_session, ctx, kind, days=3)
    assert [field for field, _ in both.value.problems] == ["trip_destination", "trip_purpose"]
    with pytest.raises(LeaveRequestError, match="Цель командировки: нужно указать") as one:
        await _submit(db_session, ctx, kind, days=3, trip_destination="Казань")
    assert [field for field, _ in one.value.problems] == ["trip_purpose"]
    created = await _submit(
        db_session, ctx, kind, days=3, trip_destination="Казань", trip_purpose="Переговоры"
    )

    assert (created.request.trip_destination, created.request.trip_purpose) == (
        "Казань",
        "Переговоры",
    )


@pytest.mark.parametrize("blank", ["", "   ", "\u00a0", "\u200b", " \u00a0\u200b \t"])
async def test_a_value_empty_after_the_normalization_is_refused(db_session, blank: str) -> None:
    # `CHECK` базы неразрывный пробел и пробел нулевой ширины не ловит (измерено, PR #209):
    # отказывает сервис. Поле ОБЯЗАТЕЛЬНО для командировки: пустое - отказ «значение пустое».
    ctx = await make_ctx(db_session)
    kind = await kind_by_code(db_session, "business_trip")

    with pytest.raises(LeaveRequestError, match="пустое"):
        await _submit(db_session, ctx, kind, days=3, trip_destination=blank, trip_purpose="Цель")
    with pytest.raises(LeaveRequestError, match="пустое"):
        await _submit(db_session, ctx, kind, days=3, trip_destination="Место", trip_purpose=blank)


async def test_the_values_are_stored_normalized(db_session) -> None:
    ctx = await make_ctx(db_session)
    kind = await kind_by_code(db_session, "business_trip")

    created = await _submit(
        db_session,
        ctx,
        kind,
        days=3,
        trip_destination="\u200b  Казань\u00a0",
        trip_purpose="\tПереговоры \u200b",
    )

    assert created.request.trip_destination == "Казань"
    assert created.request.trip_purpose == "Переговоры"
    assert clean_text(None, what="x", field="document_number") is None


async def test_an_empty_document_number_is_accepted_at_the_submission(db_session) -> None:
    # `FR-REQ-005` блокирует ФИНАЛЬНОЕ согласование без реквизитов, а не подачу (T-M3-22).
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session, requires_document=True, tracked=False)

    created = await _submit(db_session, ctx, kind, days=5)

    assert created.request.document_number is None


async def test_the_document_requisites_are_accepted_and_normalized(db_session) -> None:
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session, requires_document=True, tracked=False)

    created = await _submit(
        db_session,
        ctx,
        kind,
        days=5,
        document_number=" \u200b910-123\u00a0",
        document_date_from=D(2026, 7, 1),
        document_date_to=D(2026, 7, 5),
    )

    assert created.request.document_number == "910-123"
    assert created.request.document_date_to == D(2026, 7, 5)


async def test_document_requisites_on_a_kind_without_a_document_are_refused(
    db_session,
) -> None:
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session, tracked=False)

    with pytest.raises(LeaveRequestError, match="вида с документом"):
        await _submit(db_session, ctx, kind, days=2, document_number="1")


async def test_the_document_period_running_backwards_is_refused(db_session) -> None:
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session, requires_document=True, tracked=False)

    with pytest.raises(LeaveRequestError, match="документа раньше"):
        await _submit(
            db_session, ctx, kind, days=2, document_date_from=D(2026, 7, 5),
            document_date_to=D(2026, 7, 1),
        )


# --- кто и на что ---------------------------------------------------------------------------


async def test_the_request_is_pending_and_the_author_is_the_actor_not_the_employee(
    db_session,
) -> None:
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session, tracked=False)

    created = await _submit(db_session, ctx, kind, days=3)

    assert created.request.status == "pending"
    assert created.request.created_by_account_id == ctx.hr_account_id  # HR от имени сотрудника
    assert created.request.employee_id == ctx.employee_id
    assert created.request.balance_overrun_confirmed is False
    assert created.request.related_request_id is None


@pytest.mark.parametrize(
    "case", ["unknown_employee", "terminated", "unknown_kind", "inactive_kind", "dates_backwards"]
)
async def test_a_request_that_cannot_be_submitted_is_refused_and_writes_nothing(
    db_session, case: str
) -> None:
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session, tracked=False)
    payload = _payload(ctx, kind, days=3)
    if case == "unknown_employee":
        payload = payload.model_copy(update={"employee_id": 987654321})
    elif case == "terminated":
        await terminate(db_session, ctx.employee_id)
    elif case == "unknown_kind":
        payload = payload.model_copy(update={"leave_type_id": 987654321})
    elif case == "inactive_kind":
        kind.is_active = False
        await db_session.flush()
    else:
        payload = payload.model_copy(update={"end_date": START - datetime.timedelta(days=1)})

    with pytest.raises(LeaveRequestError):
        await create_leave_request(
            db_session, payload, actor=await db_session.get_one(Account, ctx.hr_account_id)
        )

    assert await _count(db_session, LeaveRequest) == 0


# --- маршрут: заявка и шаги вместе -----------------------------------------------------------


async def test_the_request_and_its_steps_appear_together(db_session) -> None:
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session, tracked=False)

    created = await _submit(db_session, ctx, kind, days=3)

    steps = (
        (
            await db_session.execute(
                select(ApprovalStep)
                .where(ApprovalStep.leave_request_id == created.request.id)
                .order_by(ApprovalStep.step_order)
            )
        )
        .scalars()
        .all()
    )
    assert [(s.step_order, s.approver_role) for s in steps] == [(1, "manager"), (2, "hr_admin")]
    assert steps[0].approver_employee_id == ctx.manager_id
    assert [s.id for s in created.steps] == [s.id for s in steps]


async def test_no_route_means_no_request_and_no_steps_even_if_the_caller_goes_on(
    db_session,
) -> None:
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session, tracked=False)
    await delete_default_route(db_session)

    with pytest.raises(ApprovalRouteNotFoundError):
        await _submit(db_session, ctx, kind, days=3)
    await db_session.commit()  # вызывающий проглотил отказ и продолжил: заявки всё равно нет

    assert await _count(db_session, LeaveRequest) == 0
    assert await _count(db_session, ApprovalStep) == 0


async def test_a_broken_route_means_no_request_and_no_steps(db_session) -> None:
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session, tracked=False)
    await db_session.execute(text("DELETE FROM approval_route_steps WHERE role = 'hr_admin'"))

    with pytest.raises(ApprovalRouteInvalidError):
        await _submit(db_session, ctx, kind, days=3)

    assert await _count(db_session, LeaveRequest) == 0
    assert await _count(db_session, ApprovalStep) == 0


# --- круг PR #213 review: пустые строки, невидимые символы, часы, предельные даты ---------------


@pytest.mark.parametrize("blank", ["", "   ", "\u00a0", "\u200b", " \u00a0\u200b \t"])
async def test_a_blank_string_on_a_field_the_kind_does_not_use_is_the_same_as_not_passed(
    db_session, blank: str
) -> None:
    # Форма, присылающая "" вместо null, не получает ложного отказа на обычном отпуске.
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session, tracked=False)

    created = await _submit(
        db_session, ctx, kind, days=3, trip_destination=blank, trip_purpose=blank,
        document_number=blank,
    )

    request = created.request
    assert (request.trip_destination, request.trip_purpose, request.document_number) == (
        None,
        None,
        None,
    )


async def test_a_non_blank_value_on_a_field_the_kind_does_not_use_is_still_refused(
    db_session,
) -> None:
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session, tracked=False)

    with pytest.raises(LeaveRequestError, match="только для командировки"):
        await _submit(db_session, ctx, kind, days=3, trip_destination="Казань")
    with pytest.raises(LeaveRequestError, match="вида с документом"):
        await _submit(db_session, ctx, kind, days=3, document_number="910")


@pytest.mark.parametrize("blank", ["", " \u00a0\u200b "])
async def test_a_blank_document_number_on_a_document_kind_is_not_passed_not_refused(
    db_session, blank: str
) -> None:
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session, requires_document=True, tracked=False)

    created = await _submit(db_session, ctx, kind, days=3, document_number=blank)

    assert created.request.document_number is None


@pytest.mark.parametrize(
    "char",
    ["\ufeff", "\u2060", "\u200c", "\u200d", "\u00ad", "\u2007", "\u202f", "\u180e", "\x01"],
    ids=["feff", "word_joiner", "zwnj", "zwj", "soft_hyphen", "figure_space", "narrow_nbsp",
         "mongolian_separator", "control_01"],
)
async def test_the_invisible_characters_of_the_unicode_categories_are_stripped_and_refused_if_alone(
    db_session, char: str
) -> None:
    # Названные ревью символы (U+FEFF, U+2060, U+200C, U+200D, U+00AD) и другие из категорий Cf, Zs,
    # Cc: по краям снимаются, одни - «значение пустое» на обязательном поле.
    ctx = await make_ctx(db_session)
    kind = await kind_by_code(db_session, "business_trip")

    created = await _submit(
        db_session, ctx, kind, days=3, trip_destination=f"{char}Казань{char}",
        trip_purpose=f"{char}{char}Цель{char}",
    )
    with pytest.raises(LeaveRequestError, match="пустое"):
        await _submit(db_session, ctx, kind, days=3, trip_destination=char, trip_purpose="Цель")

    assert (created.request.trip_destination, created.request.trip_purpose) == ("Казань", "Цель")


async def test_known_boundary_visible_blanks_outside_the_categories_pass_as_non_empty(
    db_session,
) -> None:
    # ОСТАТОЧНЫЙ РИСК (измерено, `plan.md` §4 v1.46): «пустышки», которые Юникод не относит к
    # невидимым категориям (Hangul filler U+3164, Braille blank U+2800, U+034F), проходят как
    # непустые. Тест закрепляет границу: если её решат закрыть, он покраснеет.
    ctx = await make_ctx(db_session)
    kind = await kind_by_code(db_session, "business_trip")

    created = await _submit(
        db_session, ctx, kind, days=3, trip_destination="\u3164\u2800", trip_purpose="Цель"
    )

    assert created.request.trip_destination == "\u3164\u2800"


async def test_a_nul_character_is_refused_by_the_service_not_by_the_driver(db_session) -> None:
    # Драйвер базы отвергает NUL своей ошибкой (измерено: asyncpg `CharacterNotInRepertoireError`),
    # без проверки сервиса ответ эндпоинта был бы 500.
    ctx = await make_ctx(db_session)
    kind = await kind_by_code(db_session, "business_trip")

    with pytest.raises(LeaveRequestError, match="NUL"):
        await _submit(
            db_session, ctx, kind, days=3, trip_destination="Ка\x00зань", trip_purpose="Цель"
        )
    assert await _count(db_session, LeaveRequest) == 0


@pytest.mark.parametrize(
    ("quantity", "fragment"),
    [(Decimal(0), "больше нуля"), (Decimal(-1), "больше нуля"), (Decimal("2.5"), "целым")],
)
async def test_a_zero_quantity_with_an_end_date_names_the_zero_not_the_two_forms(
    db_session, quantity: Decimal, fragment: str
) -> None:
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session, tracked=False)

    with pytest.raises(LeaveRequestError, match=fragment) as excinfo:
        await _submit(db_session, ctx, kind, days=3, quantity=quantity)

    assert "либо" not in str(excinfo.value)


@pytest.mark.parametrize(
    ("hours", "days", "accepted"),
    [
        (Decimal(24), 1, True),
        (Decimal("24.01"), 1, False),
        (Decimal(1000), 1, False),
        (Decimal(48), 2, True),
        (Decimal(49), 2, False),
        (Decimal("0.5"), 1, True),
    ],
)
async def test_the_hours_have_a_ceiling_of_24_per_calendar_day_of_the_period(
    db_session, hours: Decimal, days: int, accepted: bool
) -> None:
    # Потолок здравого смысла, а не бизнес-правило: длина смены - `T-M3-14`.
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session, unit="hours", counted="none", tracked=False)

    if accepted:
        created = await _submit(db_session, ctx, kind, days=days, quantity=hours)
        assert created.request.quantity == hours
    else:
        with pytest.raises(LeaveRequestError, match="часов в сутках"):
            await _submit(db_session, ctx, kind, days=days, quantity=hours)
        assert await _count(db_session, LeaveRequest) == 0


@pytest.mark.parametrize("counted", ["all", "none"])
async def test_the_reverse_count_at_the_limit_of_dates_is_a_refusal_of_the_service(
    db_session, counted: str
) -> None:
    # `OverflowError` Python на 9999-12-31 раньше уходил наружу необработанным (ответ был бы 500).
    ctx = await make_ctx(db_session)
    await load_calendar(db_session, years=(9999,))
    kind = await make_kind(db_session, counted=counted, tracked=False)

    with pytest.raises(LeaveRequestError, match="предел допустимых дат"):
        await _submit_by_count(db_session, ctx, kind, Decimal(100), start=D(9999, 12, 20))
    assert await _count(db_session, LeaveRequest) == 0


async def test_the_direct_count_at_the_limit_of_dates_does_not_overflow(db_session) -> None:
    # Прямое направление на предельной дате не переполняется: период кончается 9999-12-31.
    ctx = await make_ctx(db_session)
    other = await make_ctx(db_session)  # предельная дата нужна обеим заявкам
    await load_calendar(db_session, years=(9999,))
    all_kind = await make_kind(db_session, counted="all", tracked=False)
    none_kind = await make_kind(db_session, counted="none", tracked=False)

    by_all = await create_leave_request(
        db_session,
        LeaveRequestCreate(
            employee_id=ctx.employee_id, leave_type_id=all_kind.id,
            start_date=D(9999, 12, 30), end_date=D(9999, 12, 31),
        ),
        actor=await db_session.get_one(Account, ctx.hr_account_id),
    )
    by_none = await create_leave_request(
        db_session,
        LeaveRequestCreate(
            employee_id=other.employee_id, leave_type_id=none_kind.id,
            start_date=D(9999, 12, 20), end_date=D(9999, 12, 31),
        ),
        actor=await db_session.get_one(Account, ctx.hr_account_id),
    )

    assert by_all.request.quantity == Decimal(2)
    assert by_none.request.end_date == D(9999, 12, 31)


async def test_the_reverse_count_by_the_last_day_exactly_is_still_accepted(db_session) -> None:
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session, counted="all", tracked=False)

    created = await _submit_by_count(db_session, ctx, kind, Decimal(12), start=D(9999, 12, 20))

    assert created.request.end_date == D(9999, 12, 31)


# --- резерв и связанные заявки (для отмены и переноса правило решено, для продления нет) -------


async def test_a_pending_related_request_makes_the_reserve_refuse_loudly(db_session) -> None:
    # Правило участия продления (`T-M3-11`) ещё не решено: отказ остаётся громким. Для отмены
    # (`T-M3-07`) и переноса (`T-M3-08`, `plan.md` §4 v1.51) оно решено - тест ниже.
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session)
    await give_balance(db_session, ctx, kind, 56)
    first = await _submit(db_session, ctx, kind)
    related = await _submit(db_session, ctx, kind, start=NEXT, confirm_balance_overrun=True)
    related.request.related_request_id = first.request.id
    related.request.related_kind = "extension"
    await db_session.flush()

    with pytest.raises(ReservationRuleMissingError) as excinfo:
        await reserved_quantity(db_session, ctx.employee_id, kind.id)
    with pytest.raises(ReservationRuleMissingError):
        await _submit(db_session, ctx, kind, days=1, start=THIRD)

    for adressee in ("T-M3-06", "T-M3-11"):
        assert adressee in str(excinfo.value)
    assert "T-M3-08" not in str(excinfo.value)  # перенос своё правило уже задал


@pytest.mark.parametrize("related_kind", ["cancellation", "transfer"])
async def test_a_pending_cancellation_or_transfer_holds_no_days_and_does_not_refuse(
    db_session, related_kind
) -> None:
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session)
    await give_balance(db_session, ctx, kind, 56)
    first = await _submit(db_session, ctx, kind)
    related = await _submit(
        db_session, ctx, kind, days=7, start=NEXT, confirm_balance_overrun=True
    )
    related.request.related_request_id = first.request.id
    related.request.related_kind = related_kind
    await db_session.flush()

    # держит только обычная заявка на 28 дней; связанная на 7 дней в сумму не входит
    assert await reserved_quantity(db_session, ctx.employee_id, kind.id) == Decimal(28)


async def test_a_related_request_that_is_not_pending_does_not_stop_the_reserve(db_session) -> None:
    ctx = await make_ctx(db_session)
    kind = await make_kind(db_session)
    await give_balance(db_session, ctx, kind, 56)
    first = await _submit(db_session, ctx, kind)
    related = await _submit(db_session, ctx, kind, start=NEXT, confirm_balance_overrun=True)
    related.request.related_request_id = first.request.id
    related.request.related_kind = "cancellation"
    related.request.status = "approved"
    await db_session.flush()

    assert await reserved_quantity(db_session, ctx.employee_id, kind.id) == Decimal(28)


async def test_the_related_request_of_another_employee_or_kind_does_not_stop_the_reserve(
    db_session,
) -> None:
    ctx = await make_ctx(db_session)
    other = await make_ctx(db_session)
    kind = await make_kind(db_session)
    other_kind = await make_kind(db_session)
    for who, k in ((ctx, kind), (other, kind), (ctx, other_kind)):
        await give_balance(db_session, who, k, 56)
    first = await _submit(db_session, other, kind)
    related = await _submit(db_session, other, kind, start=NEXT, confirm_balance_overrun=True)
    related.request.related_request_id = first.request.id
    related.request.related_kind = "extension"
    await db_session.flush()
    own = await _submit(db_session, ctx, other_kind)

    assert await reserved_quantity(db_session, ctx.employee_id, kind.id) == Decimal(0)
    assert await reserved_quantity(db_session, ctx.employee_id, other_kind.id) == Decimal(28)

    # продление по другому виду у ТОГО ЖЕ сотрудника (ревью PR #218, С4)
    extension = await _submit(db_session, ctx, other_kind, start=NEXT, confirm_balance_overrun=True)
    extension.request.related_request_id = own.request.id
    extension.request.related_kind = "extension"
    await db_session.flush()
    assert await reserved_quantity(db_session, ctx.employee_id, kind.id) == Decimal(0)
