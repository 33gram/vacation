"""Ограничения `leave_requests` на уровне БД (T-M3-01, `plan.md` §4, абзац «Заявка»).

Вставка идёт СЫРЫМ SQL, в обход ORM и сервиса: проверяется CHECK/FK базы, а не валидация
приложения (сервиса заявок ещё нет, его пишут `T-M3-05`/`T-M3-21`). У каждого отказа
проверяется ИМЯ ограничения - тест краснеет именно при снятии своего, а не любого другого;
контрольные вставки допустимых значений доказывают, что отказ вызван проверяемым значением.
"""

from __future__ import annotations

import dataclasses
import datetime
import itertools

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from tests.modules.auth.factories import make_account, make_employee

_seq = itertools.count(1)
START = datetime.date(2026, 7, 6)
END = datetime.date(2026, 7, 19)
WITHDRAWN_AT = datetime.datetime(2026, 7, 7, 9, 30, tzinfo=datetime.UTC)

_COLUMNS = (
    "employee_id",
    "leave_type_id",
    "start_date",
    "end_date",
    "quantity",
    "status",
    "basis",
    "worked_date",
    "trip_destination",
    "trip_purpose",
    "document_number",
    "document_date_from",
    "document_date_to",
    "related_request_id",
    "related_kind",
    "created_by_account_id",
    "withdrawn_by_account_id",
    "withdrawn_at",
)
_INSERT = text(
    f"INSERT INTO leave_requests ({', '.join(_COLUMNS)}) "
    f"VALUES ({', '.join(':' + c for c in _COLUMNS)}) RETURNING id"
)


@dataclasses.dataclass(frozen=True)
class Context:
    employee_id: int
    account_id: int
    leave_type_id: int
    time_off_type_id: int


async def _context(db_session) -> Context:
    n = next(_seq)
    employee = await make_employee(db_session, email=f"leave-req-{n}@company.local")
    account = await make_account(db_session, login=f"leave-req-hr-{n}", role="hr_admin")
    ids = {
        row.code: row.id
        for row in await db_session.execute(text("SELECT id, code FROM leave_types"))
    }
    return Context(employee.id, account.id, ids["annual_paid"], ids["time_off"])


def _row(ctx: Context, **overrides: object) -> dict[str, object]:
    """Допустимая заявка на отпуск «На согласовании»; тест меняет то, что проверяет."""
    row: dict[str, object] = {
        "employee_id": ctx.employee_id,
        "leave_type_id": ctx.leave_type_id,
        "start_date": START,
        "end_date": END,
        "quantity": 14,
        "status": "pending",
        "basis": None,
        "worked_date": None,
        "trip_destination": None,
        "trip_purpose": None,
        "document_number": None,
        "document_date_from": None,
        "document_date_to": None,
        "related_request_id": None,
        "related_kind": None,
        "created_by_account_id": ctx.account_id,
        "withdrawn_by_account_id": None,
        "withdrawn_at": None,
    }
    row.update(overrides)
    return row


async def _insert(db_session, row: dict[str, object]) -> int:
    return (await db_session.execute(_INSERT, row)).scalar_one()


async def _rejected(db_session, statement, params: dict[str, object]) -> str:
    """Текст отказа базы. Попытка идёт в SAVEPOINT: после отказа транзакция иначе аборчена, а часть
    тестов делает контрольную вставку следом."""
    with pytest.raises(IntegrityError) as excinfo:
        async with db_session.begin_nested():
            await db_session.execute(statement, params)
    return str(excinfo.value)


async def _rejected_by(db_session, row: dict[str, object]) -> str:
    return await _rejected(db_session, _INSERT, row)


async def test_a_valid_pending_request_is_accepted(db_session) -> None:
    ctx = await _context(db_session)

    assert await _insert(db_session, _row(ctx)) > 0


# --- набор значений --------------------------------------------------------------


@pytest.mark.parametrize("status", ["draft", "done", ""])
async def test_status_outside_the_set_is_rejected_and_draft_is_not_in_it(
    db_session, status: str
) -> None:
    # `draft` - ЯВНЫЙ контроль решения (1): значения без писателя в наборе нет.
    ctx = await _context(db_session)

    message = await _rejected_by(db_session, _row(ctx, status=status))

    assert "ck_leave_requests_status" in message


@pytest.mark.parametrize("status", ["pending", "approved", "rejected", "cancelled", "superseded"])
async def test_every_status_of_the_set_is_accepted(db_session, status: str) -> None:
    ctx = await _context(db_session)
    # `cancelled` - отзыв, он несёт, кто и когда (`ck_leave_requests_withdrawn_*`, `T-M3-04`).
    withdrawal = (
        {"withdrawn_by_account_id": ctx.account_id, "withdrawn_at": WITHDRAWN_AT}
        if status == "cancelled"
        else {}
    )

    await _insert(db_session, _row(ctx, status=status, **withdrawal))


async def test_basis_outside_the_set_is_rejected(db_session) -> None:
    ctx = await _context(db_session)

    message = await _rejected_by(db_session, _row(ctx, basis="bonus"))

    assert "ck_leave_requests_basis" in message


@pytest.mark.parametrize(
    "basis", ["overtime_compensation", "weekend_holiday_work", "shift_compensation", "personal"]
)
async def test_every_basis_of_the_set_is_accepted(db_session, basis: str) -> None:
    ctx = await _context(db_session)

    await _insert(db_session, _row(ctx, leave_type_id=ctx.time_off_type_id, basis=basis))


async def test_related_kind_outside_the_set_is_rejected(db_session) -> None:
    ctx = await _context(db_session)
    original = await _insert(db_session, _row(ctx, status="approved"))

    message = await _rejected_by(
        db_session, _row(ctx, related_request_id=original, related_kind="copy")
    )

    assert "ck_leave_requests_related_kind" in message


# --- даты и количество ------------------------------------------------------------


async def test_a_period_ending_before_it_starts_is_rejected_and_one_day_is_accepted(
    db_session,
) -> None:
    ctx = await _context(db_session)

    message = await _rejected_by(
        db_session, _row(ctx, end_date=START - datetime.timedelta(days=1))
    )
    await _insert(db_session, _row(ctx, end_date=START, quantity=1))  # один день допустим

    assert "ck_leave_requests_period" in message


@pytest.mark.parametrize("quantity", [0, -1, "-0.50"])
async def test_a_quantity_that_is_not_positive_is_rejected(db_session, quantity: object) -> None:
    ctx = await _context(db_session)

    message = await _rejected_by(db_session, _row(ctx, quantity=quantity))

    assert "ck_leave_requests_quantity_positive" in message


async def test_a_fractional_quantity_in_hours_is_accepted(db_session) -> None:
    # Часовой отгул: дробное количество (`Numeric(7, 2)`), единица - по виду, не по колонке.
    ctx = await _context(db_session)

    await _insert(db_session, _row(ctx, quantity="2.50", end_date=START))


async def test_document_dates_must_not_run_backwards(db_session) -> None:
    ctx = await _context(db_session)

    message = await _rejected_by(
        db_session,
        _row(ctx, document_date_from=END, document_date_to=START),
    )

    assert "ck_leave_requests_document_dates" in message


@pytest.mark.parametrize(
    ("date_from", "date_to"),
    [(START, START), (START, END), (START, None), (None, END), (None, None)],
)
async def test_document_dates_in_order_or_partly_empty_are_accepted(
    db_session, date_from, date_to
) -> None:
    ctx = await _context(db_session)

    await _insert(db_session, _row(ctx, document_date_from=date_from, document_date_to=date_to))


# --- связанная дата отгула -------------------------------------------------------


@pytest.mark.parametrize("basis", ["personal", None])
async def test_worked_date_without_a_compensation_basis_is_rejected(
    db_session, basis: str | None
) -> None:
    # `basis IS NULL` - отдельный случай: `NULL IN (...)` не ложь, без явной проверки дата при
    # пустом основании проходила бы.
    ctx = await _context(db_session)

    message = await _rejected_by(
        db_session,
        _row(ctx, leave_type_id=ctx.time_off_type_id, basis=basis, worked_date=START),
    )

    assert "ck_leave_requests_worked_date_basis" in message


@pytest.mark.parametrize(
    "basis", ["overtime_compensation", "weekend_holiday_work", "shift_compensation"]
)
async def test_worked_date_with_a_compensation_basis_is_accepted(db_session, basis: str) -> None:
    ctx = await _context(db_session)

    await _insert(
        db_session,
        _row(ctx, leave_type_id=ctx.time_off_type_id, basis=basis, worked_date=START),
    )


# --- связанная заявка ---------------------------------------------------------------


@pytest.mark.parametrize("kind", ["transfer", "extension", "cancellation"])
async def test_a_related_request_with_a_kind_is_accepted(db_session, kind: str) -> None:
    ctx = await _context(db_session)
    original = await _insert(db_session, _row(ctx, status="approved"))

    await _insert(db_session, _row(ctx, related_request_id=original, related_kind=kind))


async def test_a_related_request_without_a_kind_is_rejected(db_session) -> None:
    ctx = await _context(db_session)
    original = await _insert(db_session, _row(ctx, status="approved"))

    message = await _rejected_by(db_session, _row(ctx, related_request_id=original))

    assert "ck_leave_requests_related_pair" in message


async def test_a_kind_without_a_related_request_is_rejected(db_session) -> None:
    ctx = await _context(db_session)

    message = await _rejected_by(db_session, _row(ctx, related_kind="transfer"))

    assert "ck_leave_requests_related_pair" in message


async def test_a_request_cannot_be_related_to_itself(db_session) -> None:
    ctx = await _context(db_session)
    request_id = await _insert(db_session, _row(ctx))

    message = await _rejected(
        db_session,
        text(
            "UPDATE leave_requests SET related_request_id = id, related_kind = 'transfer' "
            "WHERE id = :id"
        ),
        {"id": request_id},
    )

    assert "ck_leave_requests_not_self_related" in message


async def test_a_related_request_must_exist(db_session) -> None:
    ctx = await _context(db_session)

    message = await _rejected_by(
        db_session, _row(ctx, related_request_id=987654321, related_kind="transfer")
    )

    assert "leave_requests_related_request_id_fkey" in message


# --- пустые строки ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("column", "constraint"),
    [
        ("document_number", "ck_leave_requests_document_number_not_blank"),
        ("trip_destination", "ck_leave_requests_trip_destination_not_blank"),
        ("trip_purpose", "ck_leave_requests_trip_purpose_not_blank"),
    ],
)
@pytest.mark.parametrize("blank", ["", " ", "\t", " \n "])
async def test_a_blank_string_is_not_a_number_a_place_or_a_purpose(
    db_session, column: str, constraint: str, blank: str
) -> None:
    ctx = await _context(db_session)

    message = await _rejected_by(db_session, _row(ctx, **{column: blank}))

    assert constraint in message


async def test_a_trip_with_a_destination_and_a_purpose_is_accepted(db_session) -> None:
    ctx = await _context(db_session)
    trip = ctx.leave_type_id  # вид не проверяется базой: обязательность по виду - сервис

    await _insert(
        db_session,
        _row(ctx, leave_type_id=trip, trip_destination="Казань", trip_purpose="Переговоры"),
    )


# --- внешние ключи и обязательность -------------------------------------------------


async def test_the_author_is_required_and_is_separate_from_the_employee(db_session) -> None:
    # HR создаёт от имени сотрудника (`FR-SICK-001`): автор - не сотрудник и обязателен.
    ctx = await _context(db_session)

    message = await _rejected_by(db_session, _row(ctx, created_by_account_id=None))
    assert "created_by_account_id" in message
    await _insert(db_session, _row(ctx))  # автор - аккаунт HR, сотрудник - другой человек


@pytest.mark.parametrize(
    ("column", "constraint"),
    [
        ("employee_id", "leave_requests_employee_id_fkey"),
        ("leave_type_id", "leave_requests_leave_type_id_fkey"),
        ("created_by_account_id", "leave_requests_created_by_account_id_fkey"),
    ],
)
async def test_a_reference_to_a_missing_row_is_rejected(
    db_session, column: str, constraint: str
) -> None:
    ctx = await _context(db_session)

    message = await _rejected_by(db_session, _row(ctx, **{column: 987654321}))

    assert constraint in message


@pytest.mark.parametrize("column", ["start_date", "end_date", "quantity", "status"])
async def test_required_columns_cannot_be_null(db_session, column: str) -> None:
    ctx = await _context(db_session)

    message = await _rejected_by(db_session, _row(ctx, **{column: None}))

    assert column in message


# --- значения по умолчанию на стороне базы -------------------------------------------


async def test_defaults_of_the_database_side(db_session) -> None:
    # `T-M1-63`: умолчания объявлены и в модели; здесь - что они действуют в базе. У `status` и
    # `basis` умолчания НЕТ (писатель задаёт явно): вставка без статуса отвергается.
    ctx = await _context(db_session)
    request_id = await _insert(db_session, _row(ctx))

    row = (
        await db_session.execute(
            text(
                "SELECT balance_overrun_confirmed, created_at IS NOT NULL AS has_created, "
                "updated_at IS NOT NULL AS has_updated, basis FROM leave_requests WHERE id = :id"
            ),
            {"id": request_id},
        )
    ).one()
    assert (row.balance_overrun_confirmed, row.has_created, row.has_updated, row.basis) == (
        False,
        True,
        True,
        None,
    )
    kept = ("employee_id", "leave_type_id", "start_date", "end_date", "quantity")
    kept += ("created_by_account_id",)
    without_status = {k: v for k, v in _row(ctx).items() if k in kept}
    message = await _rejected(
        db_session,
        text(
            "INSERT INTO leave_requests (employee_id, leave_type_id, start_date, end_date, "
            "quantity, created_by_account_id) VALUES (:employee_id, :leave_type_id, "
            ":start_date, :end_date, :quantity, :created_by_account_id)"
        ),
        without_status,
    )
    assert "status" in message


# --- состав столбцов и индексов -------------------------------------------------------------


async def test_the_columns_are_exactly_the_decided_ones_no_unit_no_diagnosis(db_session) -> None:
    # Решение п. 47 (`requirements.md` раздел 13): колонки единицы нет; `NFR-SEC-002`: ни файла
    # документа, ни диагноза. Новый столбец - осознанная правка этого списка, а не случайность.
    rows = await db_session.execute(
        text(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = 'leave_requests' AND table_schema = 'public'"
        )
    )
    columns = {row.column_name for row in rows}

    assert columns == {
        "id",
        "employee_id",
        "leave_type_id",
        "start_date",
        "end_date",
        "quantity",
        "status",
        "basis",
        "worked_date",
        "trip_destination",
        "trip_purpose",
        "document_number",
        "document_date_from",
        "document_date_to",
        "related_request_id",
        "related_kind",
        "balance_overrun_confirmed",
        "created_by_account_id",
        "withdrawn_by_account_id",
        "withdrawn_at",
        "created_at",
        "updated_at",
    }
    assert "unit" not in columns


async def test_the_two_measured_indexes_exist_and_nothing_else_is_indexed(db_session) -> None:
    # `plan.md` §4: индексы заведены по измерению; индексов по `status`, `leave_type_id`,
    # `created_by_account_id` и GiST по периоду нет - у них нет названного читателя.
    rows = await db_session.execute(
        text(
            "SELECT indexname, indexdef FROM pg_indexes "
            "WHERE tablename = 'leave_requests' AND schemaname = 'public'"
        )
    )
    indexes = {row.indexname: row.indexdef for row in rows}

    assert set(indexes) == {
        "leave_requests_pkey",
        "ix_leave_requests_employee_start",
        "ix_leave_requests_related_request",
    }
    assert "(employee_id, start_date)" in indexes["ix_leave_requests_employee_start"]
    partial = indexes["ix_leave_requests_related_request"]
    assert "(related_request_id)" in partial and "related_request_id IS NOT NULL" in partial


async def test_known_boundary_a_cycle_of_related_requests_is_accepted_by_the_database(
    db_session,
) -> None:
    # ГРАНИЦА (проверка PR #209, измерено): `ck_leave_requests_not_self_related` ловит только
    # ссылку на себя; цикл A -> B -> A база ПРИНИМАЕТ - `CHECK` цикла не видит, а триггеров в
    # проекте нет (`T-M1-62`). Как с `manager_id` (`T-M1-11`), цикл ловит сервис при создании
    # связанной заявки либо предел длины обхода у читателя (условие в `T-M3-07`/`T-M3-08`/
    # `T-M3-11`). Тест закрепляет ПОВЕДЕНИЕ базы: если появится ограничение или триггер, он
    # покраснеет и границу в отметке `T-M3-01` придётся пересмотреть.
    ctx = await _context(db_session)
    first = await _insert(db_session, _row(ctx, status="approved"))
    second = await _insert(
        db_session, _row(ctx, related_request_id=first, related_kind="transfer")
    )

    await db_session.execute(
        text(
            "UPDATE leave_requests SET related_request_id = :second, related_kind = 'transfer' "
            "WHERE id = :first"
        ),
        {"first": first, "second": second},
    )

    links = {
        row.id: row.related_request_id
        for row in await db_session.execute(
            text("SELECT id, related_request_id FROM leave_requests WHERE id IN (:a, :b)"),
            {"a": first, "b": second},
        )
    }
    assert links == {first: second, second: first}


@pytest.mark.parametrize("invisible", [" ", "​"])
async def test_known_boundary_a_non_breaking_or_zero_width_space_passes_the_not_blank_check(
    db_session, invisible: str
) -> None:
    # ГРАНИЦА (отчёт ревью PR #209, измерено): регулярное выражение PostgreSQL для не-пробельного
    # символа считает неразрывный пробел (U+00A0) и пробел нулевой ширины (U+200B)
    # не-пробельными, поэтому строка из одного такого символа проходит `ck_*_not_blank`; обычные
    # пробелы, табуляция, перевод строки и, например, U+2003 ловятся. Выражение не усложняется
    # (хрупко и зависит от локали): значения нормализует сервис (`T-M3-05`/`T-M3-21`), строка,
    # пустая после нормализации, отклоняется. Тест закрепляет ПОВЕДЕНИЕ базы.
    ctx = await _context(db_session)

    await _insert(
        db_session,
        _row(ctx, document_number=invisible, trip_destination=invisible, trip_purpose=invisible),
    )


# --- отзыв заявки (T-M3-04, `plan.md` §4, абзац «Согласование», вопрос 3) -------------------


async def test_a_withdrawal_names_who_and_when_together(db_session) -> None:
    ctx = await _context(db_session)
    both = {"withdrawn_by_account_id": ctx.account_id, "withdrawn_at": WITHDRAWN_AT}

    only_who = await _rejected_by(
        db_session, _row(ctx, status="cancelled", withdrawn_by_account_id=ctx.account_id)
    )
    only_when = await _rejected_by(
        db_session, _row(ctx, status="cancelled", withdrawn_at=WITHDRAWN_AT)
    )
    await _insert(db_session, _row(ctx, status="cancelled", **both))  # вместе - допустимо

    assert "ck_leave_requests_withdrawn_pair" in only_who
    assert "ck_leave_requests_withdrawn_pair" in only_when


async def test_a_withdrawal_exists_exactly_when_the_status_is_cancelled(db_session) -> None:
    # Отзыв - единственный писатель статуса `cancelled`: статус без отзыва и отзыв без статуса
    # база отвергает; ложный отказ - любой другой статус без отзыва - принимается (см. тест
    # `test_every_status_of_the_set_is_accepted`).
    ctx = await _context(db_session)
    both = {"withdrawn_by_account_id": ctx.account_id, "withdrawn_at": WITHDRAWN_AT}

    cancelled_without = await _rejected_by(db_session, _row(ctx, status="cancelled"))
    withdrawn_but_pending = await _rejected_by(db_session, _row(ctx, status="pending", **both))
    withdrawn_but_superseded = await _rejected_by(
        db_session, _row(ctx, status="superseded", **both)
    )

    for message in (cancelled_without, withdrawn_but_pending, withdrawn_but_superseded):
        assert "ck_leave_requests_withdrawn_status" in message


async def test_the_withdrawing_account_must_exist(db_session) -> None:
    ctx = await _context(db_session)

    message = await _rejected_by(
        db_session,
        _row(
            ctx,
            status="cancelled",
            withdrawn_by_account_id=987654321,
            withdrawn_at=WITHDRAWN_AT,
        ),
    )

    assert "leave_requests_withdrawn_by_account_id_fkey" in message
