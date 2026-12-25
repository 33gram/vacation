"""Эндпоинты заявок (T-M3-21): права, видимость документа, коды и тела отказов, запись.

Правила - `plan.md` §4 v1.53, `requirements.md` §13 п. 58-59. Сами правила подачи и дат проверены
на сервисе (`test_submission_rules.py`); здесь - то, что делает слой API.

«Сегодня» задано подменой `utcnow` у бизнес-дня. Вид по умолчанию - `unpaid`: остаток не ведётся,
календарь не нужен.
"""

from __future__ import annotations

import ast
import dataclasses
import datetime
import json
import logging
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import event, func, select, text
from sqlalchemy.exc import DBAPIError

from app.core.logging import JsonFormatter
from app.db.session import get_engine
from app.main import app
from app.models.account import Account
from app.models.approval_step import ApprovalStep
from app.models.employee import Employee
from app.models.leave_balance_entry import LeaveBalanceEntry
from app.models.leave_request import LeaveRequest
from app.models.production_calendar_day import ProductionCalendarDay
from app.modules.business_rules import business_day
from app.modules.requests import service
from app.modules.requests.reservation import ReservationRuleMissingError
from app.modules.requests.router import _FIELD_PREFIXES
from app.modules.requests.transfer import TransferChainError
from app.schemas.leave_request import (
    LeaveRequestApprove,
    LeaveRequestCreate,
    LeaveRequestReject,
    LeaveTransferCreate,
)
from tests.modules.auth.factories import bearer_header, make_account, make_employee
from tests.modules.requests.helpers import (
    Ctx,
    delete_default_route,
    give_balance,
    kind_by_code,
    load_calendar,
    make_ctx,
    terminate,
)

URL = "/api/leave-requests"
D = datetime.date
DAY = datetime.timedelta(days=1)
TODAY = D(2026, 12, 23)
NOW = datetime.datetime(2026, 12, 23, 9, 0, tzinfo=datetime.UTC)
START = D(2027, 3, 1)
NUMBER = "ЭЛН-900123"


@pytest.fixture(autouse=True)
def _today(monkeypatch) -> None:
    monkeypatch.setattr(business_day, "utcnow", lambda: NOW)


@dataclasses.dataclass(frozen=True)
class Actor:
    """Значения, а не строка сессии: `rollback` в тесте сделал бы её устаревшей."""

    id: int
    employee_id: int | None
    headers: dict[str, str]


@dataclasses.dataclass(frozen=True)
class World:
    """Сотрудник `ctx` и все, кто на него смотрит. `actors` - роль в таблице -> кто это."""

    ctx: Ctx
    actors: dict[str, Actor]

    def headers(self, who: str) -> dict[str, str]:
        return self.actors[who].headers


ACTORS = ("employee", "manager", "top", "stranger", "hr", "accountant", "sysadmin", "cardless")


@pytest.fixture
async def world(db_session) -> World:
    ctx = await make_ctx(db_session)
    top = await make_employee(db_session, email="ep-top@company.local", full_name="Вышестоящий")
    (await db_session.get_one(Employee, ctx.manager_id)).manager_id = top.id

    async def card(name: str, role: str) -> Account:
        holder = await make_employee(db_session, email=f"ep-{name}@company.local")
        return await make_account(db_session, employee_id=holder.id, role=role, auth_type="ldap")

    actors = {
        "employee": await db_session.get_one(Account, ctx.own_account_id),
        "manager": await make_account(db_session, employee_id=ctx.manager_id, auth_type="ldap"),
        "top": await make_account(db_session, employee_id=top.id, auth_type="ldap"),
        "stranger": await card("stranger", "employee"),
        "hr": await db_session.get_one(Account, ctx.hr_account_id),
        "accountant": await card("accountant", "accountant"),
        "sysadmin": await card("sysadmin", "system_admin"),
        "cardless": await make_account(db_session, login="ep-cardless", role="system_admin"),
    }
    await db_session.commit()
    return World(
        ctx, {name: Actor(a.id, a.employee_id, bearer_header(a)) for name, a in actors.items()}
    )


async def _body(session, employee_id: int, code: str = "unpaid", *, start=START, days=14, **extra):
    kind = await kind_by_code(session, code)
    body = {
        "employee_id": employee_id,
        "leave_type_id": kind.id,
        "start_date": start.isoformat(),
        **extra,
    }
    if "end_date" not in body and "quantity" not in body:
        body["end_date"] = (start + (days - 1) * DAY).isoformat()
    return body


async def _leave(session, world: World, code: str = "unpaid", *, status="approved", **extra) -> int:
    kind = await kind_by_code(session, code)
    request = LeaveRequest(
        **{
            "employee_id": world.ctx.employee_id,
            "leave_type_id": kind.id,
            "start_date": START,
            "end_date": START + 13 * DAY,
            "quantity": Decimal(14),
            "status": status,
            "created_by_account_id": world.ctx.hr_account_id,
            **extra,
        }
    )
    session.add(request)
    await session.commit()
    return request.id


TRANSFER = {"start_date": "2027-05-03", "quantity": 14}


async def _rows(session) -> list[int]:
    return [
        await session.scalar(select(func.count()).select_from(model))
        for model in (LeaveRequest, ApprovalStep, LeaveBalanceEntry)
    ]


async def _refused(session, response_of, status: int):
    """Код отказа и ни одной строки: ни заявки, ни шагов, ни событий журнала (сессия запроса
    закрывается без `commit`, в тесте это `rollback`)."""
    await session.commit()
    before = await _rows(session)
    response = await response_of
    assert response.status_code == status, response.text
    await session.rollback()
    assert await _rows(session) == before
    return response.json()["detail"]


# --- таблица прав ---------------------------------------------------------------------------------

# Действия над данными сотрудника `ctx`; `self` - подача за себя (None - карточки нет).
RIGHTS = {
    #             self  submit list view cancel transfer
    "employee": (201, 201, 200, 200, 200, 201),
    "manager": (201, 201, 200, 200, 404, 404),
    "top": (201, 201, 200, 200, 404, 404),
    "stranger": (201, 403, 403, 404, 404, 404),
    "hr": (None, 201, 200, 200, 200, 201),
    "accountant": (201, 403, 200, 200, 404, 404),
    "sysadmin": (201, 403, 200, 200, 404, 404),
    "cardless": (None, 403, 200, 200, 404, 404),
}


@pytest.mark.parametrize("who", ACTORS)
async def test_the_table_of_rights(db_session, api_client, world, who) -> None:
    ctx, headers = world.ctx, world.headers(who)
    own_card = world.actors[who].employee_id
    on_self, submit, listing, view, cancel, transfer = RIGHTS[who]
    pending = await _leave(db_session, world, status="pending")
    approved = await _leave(db_session, world)

    if on_self is not None:
        body = await _body(db_session, own_card, start=D(2027, 7, 1))
        assert (await api_client.post(URL, json=body, headers=headers)).status_code == on_self
    body = await _body(db_session, ctx.employee_id, start=D(2027, 9, 1))
    got = {
        "submit": await api_client.post(URL, json=body, headers=headers),
        "list": await api_client.get(
            URL, params={"employee_id": ctx.employee_id}, headers=headers
        ),
        "view": await api_client.get(f"{URL}/{pending}", headers=headers),
        "transfer": await api_client.post(
            f"{URL}/{approved}/transfer", json=TRANSFER, headers=headers
        ),
        "cancel": await api_client.post(f"{URL}/{pending}/cancel", headers=headers),
    }

    assert {name: response.status_code for name, response in got.items()} == {
        "submit": submit,
        "list": listing,
        "view": view,
        "transfer": transfer,
        "cancel": cancel,
    }


# Заявка, которую учётная запись подала САМА (`FR-REQ-003/4`, п. 51 и 66): отзыв и отмена через
# `/cancel`, третье - перенос.
OWN_RIGHTS = {
    #         отзыв, отмена, перенос
    "employee": (200, 200, 201),
    "manager": (200, 404, 404),
    "top": (200, 404, 404),
    "stranger": (404, 404, 404),  # автор, но не из команды (сотрудника перевели)
    "hr": (200, 200, 201),
    "accountant": (404, 404, 404),
    "sysadmin": (404, 404, 404),
    "cardless": (404, 404, 404),
}


@pytest.mark.parametrize("who", ACTORS)
async def test_fr_req_003_4_the_author_withdraws_but_does_not_cancel_or_transfer(
    db_session, api_client, world, who
) -> None:
    author, headers = {"created_by_account_id": world.actors[who].id}, world.headers(who)
    pending = await _leave(db_session, world, status="pending", **author)
    approved = await _leave(db_session, world, **author)

    another = await _leave(db_session, world, **author)

    got = [await api_client.post(f"{URL}/{n}/cancel", headers=headers) for n in (pending, approved)]
    got.append(
        await api_client.post(f"{URL}/{another}/transfer", json=TRANSFER, headers=headers)
    )

    assert tuple(response.status_code for response in got) == OWN_RIGHTS[who]
    for response in got:
        if response.status_code == 404:
            assert response.json() == {"detail": "Заявка не найдена"}


@pytest.mark.parametrize("author", ["employee", "hr", "top"])
async def test_fr_req_003_4_the_manager_does_not_withdraw_the_request_of_another_author(
    db_session, api_client, world, author
) -> None:
    pending = await _leave(
        db_session, world, status="pending", created_by_account_id=world.actors[author].id
    )
    response = api_client.post(f"{URL}/{pending}/cancel", headers=world.headers("manager"))
    assert await _refused(db_session, response, 404) == "Заявка не найдена"


async def test_the_withdrawal_by_the_manager_is_signed_with_their_name(
    db_session, api_client, world
) -> None:
    body = await _body(db_session, world.ctx.employee_id)
    created = await api_client.post(URL, json=body, headers=world.headers("top"))
    url = f"{URL}/{created.json()['id']}"

    withdrawn = await api_client.post(f"{url}/cancel", headers=world.headers("top"))
    await db_session.rollback()
    listed = await api_client.get(
        URL, params={"employee_id": world.ctx.employee_id}, headers=world.headers("employee")
    )

    assert (withdrawn.status_code, withdrawn.json()["status"]) == (200, "cancelled")
    assert withdrawn.json()["withdrawn_by_name"] == "Вышестоящий"
    assert listed.json() == [withdrawn.json()]
    # повторное нажатие: заявка уже закрыта, права на неё у автора больше нет
    again = await api_client.post(f"{url}/cancel", headers=world.headers("top"))
    assert (again.status_code, again.json()) == (404, {"detail": "Заявка не найдена"})


async def test_an_employee_does_not_submit_for_the_manager_or_a_stranger(
    db_session, api_client, world
) -> None:
    for target in (world.ctx.manager_id, world.actors["stranger"].employee_id):
        body = await _body(db_session, target)
        detail = await _refused(
            db_session, api_client.post(URL, json=body, headers=world.headers("employee")), 403
        )
        assert detail.startswith("Подать заявку можно за себя")


async def test_the_list_without_a_parameter_is_my_own(db_session, api_client, world) -> None:
    mine = await _leave(db_session, world)

    for who, expected in (("employee", [mine]), ("manager", []), ("hr", []), ("cardless", [])):
        response = await api_client.get(URL, headers=world.headers(who))
        assert response.status_code == 200
        assert [item["id"] for item in response.json()] == expected, who


async def test_the_list_of_a_missing_employee_is_404(api_client, world) -> None:
    response = await api_client.get(
        URL, params={"employee_id": 987654321}, headers=world.headers("stranger")
    )
    assert (response.status_code, response.json()) == (404, {"detail": "Сотрудник не найден"})


async def test_the_list_is_ordered_by_the_start_date_then_by_the_id(
    db_session, api_client, world
) -> None:
    early = await _leave(db_session, world, start_date=START - 9 * DAY)
    first = await _leave(db_session, world)
    second = await _leave(db_session, world)
    late = await _leave(db_session, world, start_date=START + 5 * DAY)

    response = await api_client.get(URL, headers=world.headers("employee"))

    assert [item["id"] for item in response.json()] == [late, second, first, early]


async def test_the_number_of_queries_does_not_depend_on_the_number_of_requests(
    db_session, api_client, world
) -> None:
    statements: list[str] = []

    def capture(_conn, _cursor, statement, *_rest) -> None:
        statements.append(statement)

    async def count() -> tuple[int, int]:
        db_session.expunge_all()  # как в новом запросе: карта объектов сессии пуста
        statements.clear()
        response = await api_client.get(URL, headers=headers)
        return len(response.json()), len(statements)

    headers = world.headers("employee")
    await _leave(db_session, world)
    engine = get_engine().sync_engine
    event.listen(engine, "before_cursor_execute", capture)
    try:
        one = await count()
        for who in ("manager", "top", "accountant"):  # разные авторы и виды
            for code in ("sick", "study"):
                await _leave(
                    db_session, world, code, created_by_account_id=world.actors[who].id
                )
        many = await count()
    finally:
        event.remove(engine, "before_cursor_execute", capture)

    assert (one[0], many[0]) == (1, 7)
    assert one[1] == many[1] > 0


# --- документ (п. 59, `NFR-SEC-002`) --------------------------------------------------------------

SEES_NUMBER = {"employee", "hr", "accountant"}
DOCUMENT = {
    "document_number": NUMBER,
    "document_date_from": "2027-03-01",
    "document_date_to": "2027-03-14",
}
HIDDEN = dict.fromkeys(DOCUMENT)


def _document_of(item: dict) -> dict:
    return {field: item[field] for field in DOCUMENT}


# Кому `/approve` и `/reject` отвечают заявкой: два шага руководителя, два шага HR.
DECIDES = {
    "manager": [200, 200, 403, 403],
    "top": [200, 200, 403, 403],
    "hr": [403, 403, 200, 200],
}


@pytest.mark.parametrize("who", ACTORS)
async def test_who_sees_the_document_in_every_endpoint(db_session, api_client, world, who) -> None:
    ctx, headers = world.ctx, world.headers(who)
    stored = {
        "document_number": NUMBER,
        "document_date_from": START,
        "document_date_to": START + 13 * DAY,
    }
    pending = await _leave(db_session, world, "sick", status="pending", **stored)
    study = await _leave(db_session, world, "study", **stored)
    # на шаге руководителя и на шаге HR: согласовать и отклонить
    decided = []
    for role, addressee in [("manager", ctx.manager_id)] * 2 + [("hr_admin", None)] * 2:
        request_id = await _leave(db_session, world, "sick", status="pending", **stored)
        db_session.add(
            ApprovalStep(
                leave_request_id=request_id,
                step_order=1,
                approver_role=role,
                approver_employee_id=addressee,
                status="pending",
                assigned_at=NOW,
            )
        )
        decided.append(request_id)
    await db_session.commit()
    body = await _body(db_session, ctx.employee_id, "sick", **DOCUMENT)
    responses = [
        await api_client.post(URL, json=body, headers=headers),
        await api_client.get(URL, params={"employee_id": ctx.employee_id}, headers=headers),
        await api_client.get(f"{URL}/{pending}", headers=headers),
        await api_client.post(f"{URL}/{pending}/cancel", headers=headers),
        *[
            await api_client.post(
                f"{URL}/{request_id}/{action}",
                json={"step_order": 1, "comment": "проверено"},
                headers=headers,
            )
            for request_id, action in zip(decided, ("approve", "reject") * 2, strict=True)
        ],
    ]
    passed = [response.status_code for response in responses[4:]]
    assert passed == DECIDES.get(who, [404 if who == "stranger" else 403] * 4)
    expected = DOCUMENT if who in SEES_NUMBER else HIDDEN

    shown = 0
    for response in responses:
        if response.status_code >= 400:
            assert NUMBER not in response.text
            continue
        body = response.json()
        for item in body if isinstance(body, list) else [body]:
            assert item["has_document"] is True
            assert _document_of(item) == expected
            shown += 1
    assert shown or who == "stranger"

    # перенос реквизиты исходной не копирует: номера нет ни у кого
    moved = await api_client.post(f"{URL}/{study}/transfer", json=TRANSFER, headers=headers)
    assert NUMBER not in moved.text
    if moved.status_code == 201:
        assert (moved.json()["has_document"], _document_of(moved.json())) == (False, HIDDEN)


async def test_the_accountant_sees_the_document_of_their_own_request(
    db_session, api_client, world
) -> None:
    for who in ("accountant", "sysadmin"):  # сотрудник видит свой документ при любой роли
        body = await _body(db_session, world.actors[who].employee_id, "sick", **DOCUMENT)
        response = await api_client.post(URL, json=body, headers=world.headers(who))
        assert _document_of(response.json()) == DOCUMENT


# --- ответ и запись -------------------------------------------------------------------------------


async def test_the_answer_to_a_submission_is_the_stored_request(
    db_session, api_client, world
) -> None:
    body = await _body(
        db_session,
        world.ctx.employee_id,
        "business_trip",
        trip_destination=" Казань ",
        trip_purpose="Запуск",
    )
    created = await api_client.post(URL, json=body, headers=world.headers("top"))
    await db_session.rollback()  # без commit в эндпоинте строка бы исчезла
    read = await api_client.get(f"{URL}/{created.json()['id']}", headers=world.headers("top"))

    assert created.status_code == 201
    assert read.json() == created.json()
    item = created.json()
    created_at = datetime.datetime.fromisoformat(item.pop("created_at"))
    assert created_at.tzinfo is not None
    assert item == {
        "id": item["id"],
        "employee_id": world.ctx.employee_id,
        "employee_name": "Тестовый Сотрудник",
        "leave_type_code": "business_trip",
        "leave_type_name": "Командировка",
        "unit": item["unit"],
        "start_date": "2027-03-01",
        "end_date": "2027-03-14",
        "quantity": "14.00",
        "status": "pending",
        "current_step": {"step_order": 1, "approver_role": "manager"},
        "basis": None,
        "worked_date": None,
        "trip_destination": "Казань",
        "trip_purpose": "Запуск",
        "has_document": False,
        **HIDDEN,
        "related_request_id": None,
        "related_kind": None,
        "balance_overrun_confirmed": False,
        "created_by_name": "Вышестоящий",
        "withdrawn_by_name": None,
        "withdrawn_at": None,
    }


async def test_cancelling_a_pending_request_withdraws_it(db_session, api_client, world) -> None:
    pending = await _leave(db_session, world, status="pending")

    response = await api_client.post(f"{URL}/{pending}/cancel", headers=world.headers("hr"))
    await db_session.rollback()

    item = response.json()
    assert (response.status_code, item["id"], item["status"]) == (200, pending, "cancelled")
    assert (item["related_kind"], item["withdrawn_by_name"]) == (None, "Администратор")
    assert item["withdrawn_at"] is not None
    stored = select(LeaveRequest.status).where(LeaveRequest.id == pending)
    assert await db_session.scalar(stored) == "cancelled"


async def test_cancelling_an_approved_request_creates_a_linked_one(
    db_session, api_client, world
) -> None:
    approved = await _leave(db_session, world)

    response = await api_client.post(
        f"{URL}/{approved}/cancel", headers=world.headers("employee")
    )
    await db_session.rollback()

    item = response.json()
    assert (response.status_code, item["status"]) == (200, "pending")
    assert (item["related_kind"], item["related_request_id"]) == ("cancellation", approved)
    statuses = dict(
        (await db_session.execute(select(LeaveRequest.id, LeaveRequest.status))).all()
    )
    assert (statuses[approved], statuses[item["id"]]) == ("approved", "pending")


async def test_a_transfer_is_stored(db_session, api_client, world) -> None:
    approved = await _leave(db_session, world)

    response = await api_client.post(
        f"{URL}/{approved}/transfer", json=TRANSFER, headers=world.headers("employee")
    )
    await db_session.rollback()

    item = response.json()
    assert response.status_code == 201
    assert (item["related_kind"], item["related_request_id"]) == ("transfer", approved)
    assert (item["start_date"], item["end_date"]) == ("2027-05-03", "2027-05-16")
    steps = select(func.count()).where(ApprovalStep.leave_request_id == item["id"])
    assert await db_session.scalar(steps) == 2


# --- отказы: 404 ----------------------------------------------------------------------------------


@pytest.mark.parametrize("who", ["stranger", "manager"])
async def test_missing_and_forbidden_are_the_same_404(db_session, api_client, world, who) -> None:
    pending = await _leave(db_session, world, status="pending")
    approved = await _leave(db_session, world)
    headers = world.headers(who)

    async def bodies(request_id: int) -> list[tuple[int, str]]:
        responses = [
            await api_client.post(f"{URL}/{request_id}/cancel", headers=headers),
            await api_client.post(f"{URL}/{request_id}/transfer", json=TRANSFER, headers=headers),
        ]
        if who == "stranger":  # руководитель заявку видит
            responses.append(await api_client.get(f"{URL}/{request_id}", headers=headers))
        return [(response.status_code, response.text) for response in responses]

    missing = await bodies(987654321)
    assert set(missing) == {(404, '{"detail":"Заявка не найдена"}')}
    assert await bodies(pending) == missing
    assert await bodies(approved) == missing


async def test_submitting_for_a_missing_employee_is_404(db_session, api_client, world) -> None:
    body = await _body(db_session, 987654321)
    response = api_client.post(URL, json=body, headers=world.headers("stranger"))
    assert await _refused(db_session, response, 404) == "Сотрудник не найден"


# --- отказы: ввод, 400 ----------------------------------------------------------------------------


def test_every_field_of_a_refusal_has_a_prefix() -> None:
    schemas = (LeaveRequestCreate, LeaveTransferCreate, LeaveRequestApprove, LeaveRequestReject)
    fields = {name for schema in schemas for name in schema.model_fields}
    # сотрудника называет 404/403, номер шага - 409, а подтверждение отказом ввода не бывает
    fields -= {"employee_id", "step_order", "confirm_balance_overrun", "confirm_deadline_overrun"}
    assert _FIELD_PREFIXES == {field: f"{field}: " for field in fields}


@pytest.mark.parametrize(
    ("who", "code", "extra", "detail"),
    [
        (
            "employee",
            "unpaid",
            {"start": TODAY - DAY},
            "start_date: Дата начала раньше сегодняшнего дня: задним числом заявку подаёт "
            "HR-администратор",
        ),
        (
            "hr",
            "unpaid",
            {"start": D(2019, 12, 31)},
            "start_date: Дата начала раньше даты приёма сотрудника (01.01.2020)",
        ),
        ("hr", "unpaid", {"days": 0}, "end_date: Дата окончания раньше даты начала"),
        ("hr", "unpaid", {"quantity": 0}, "quantity: Количество дней должно быть больше нуля"),
        ("hr", "time_off", {}, "basis: Для отгула нужно указать основание"),
        (
            "hr",
            "business_trip",
            {},
            "trip_destination: Место командировки: нужно указать; "
            "trip_purpose: Цель командировки: нужно указать",
        ),
        (
            "hr",
            "unpaid",
            {"quantity": 3, "end_date": "2027-03-03"},
            "quantity: Укажите либо дату окончания, либо количество дней, но не оба: два источника "
            "расходились бы",
        ),
    ],
)
async def test_an_input_error_is_400_with_the_prefixes_of_the_fields(
    db_session, api_client, world, who, code, extra, detail
) -> None:
    body = await _body(db_session, world.ctx.employee_id, code, **extra)
    response = api_client.post(URL, json=body, headers=world.headers(who))
    assert await _refused(db_session, response, 400) == detail


def test_every_field_named_in_the_services_has_a_prefix() -> None:
    """Имя поля в отказе - `field=...` или первый аргумент `problems.add(...)` - есть в перечне.
    Переменная допустима только как параметр охватывающей функции: её значение названо у
    вызывающего. Поле, собранное иначе, тест отклоняет: проверить его он не может."""
    named: set[str] = set()

    def visit(node: ast.AST, params: frozenset[str], where: str) -> None:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            spec = node.args
            names = {arg.arg for arg in (*spec.posonlyargs, *spec.args, *spec.kwonlyargs)}
            params = params | names
        if isinstance(node, ast.Call):
            fields = [keyword.value for keyword in node.keywords if keyword.arg == "field"]
            if (
                isinstance(node.func, ast.Attribute)
                and node.func.attr == "add"
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "problems"
            ):
                fields.append(node.args[0])
            for field in fields:
                if isinstance(field, ast.Constant) and isinstance(field.value, str):
                    named.add(field.value)
                else:
                    known = isinstance(field, ast.Name) and field.id in params
                    assert known, f"{where}:{field.lineno}: имя поля не литерал"
        for child in ast.iter_child_nodes(node):
            visit(child, params, where)

    for path in sorted(Path(service.__file__).parent.glob("*.py")):
        visit(ast.parse(path.read_text(encoding="utf-8")), frozenset(), path.name)

    assert named == _FIELD_PREFIXES.keys()


@pytest.mark.parametrize(
    ("code", "field", "extra"),
    [
        ("sick", "document_number", {}),
        ("business_trip", "trip_destination", {"trip_purpose": "Запуск"}),
        ("business_trip", "trip_purpose", {"trip_destination": "Казань"}),
    ],
)
@pytest.mark.parametrize("bad", ["\ud800", "\udfff"])
async def test_a_lone_surrogate_is_400_and_the_value_is_nowhere(
    db_session, api_client, world, caplog, code, field, extra, bad
) -> None:
    body = await _body(db_session, world.ctx.employee_id, code, **extra, **{field: NUMBER + bad})
    headers = {**world.headers("hr"), "content-type": "application/json"}
    with caplog.at_level(logging.DEBUG):
        response = api_client.post(URL, content=json.dumps(body), headers=headers)
        detail = await _refused(db_session, response, 400)
    assert detail.startswith(f"{field}: ") and "недопустимый символ" in detail
    assert NUMBER not in detail
    assert NUMBER not in "\n".join(map(JsonFormatter().format, caplog.records))


async def test_a_database_failure_does_not_put_the_parameters_into_the_log(
    db_session, api_client, world, monkeypatch, caplog
) -> None:
    # Отказ базы на `INSERT` устроен снятием предела длины: `numeric field overflow`.
    # Отвечает и пишет в журнал общий обработчик `DBAPIError` (`T-M1-66`).
    monkeypatch.setattr(service, "MAX_PERIOD_DAYS", 10**9)
    body = await _body(db_session, world.ctx.employee_id, "sick", days=100_001, **DOCUMENT)
    with caplog.at_level(logging.INFO):
        response = await api_client.post(URL, json=body, headers=world.headers("hr"))
    written = "\n".join(map(JsonFormatter().format, caplog.records))

    assert response.status_code == 500
    assert "sqlstate=22003, request=POST /api/leave-requests" in written
    assert NUMBER not in written + response.text
    assert "datetime.date(" not in written and "100001" not in written


async def test_the_text_of_a_database_error_hides_the_parameters(db_session) -> None:
    # `hide_parameters` у движка: вне HTTP-запроса (старт приложения, Celery) обработчика нет, и
    # текст ошибки попал бы в журнал.
    with pytest.raises(DBAPIError, match="division by zero") as excinfo:
        await db_session.execute(text("SELECT 1 / 0, CAST(:number AS text)"), {"number": NUMBER})

    assert "SELECT 1 / 0" in str(excinfo.value)
    assert NUMBER not in str(excinfo.value)


async def test_a_violated_constraint_does_not_put_the_row_into_the_log(
    db_session, api_client, world, monkeypatch, caplog
) -> None:
    # Текст драйвера у `CHECK` несёт строку целиком (`Failing row contains`), и `hide_parameters`
    # его не скрывает: держит общий обработчик `IntegrityError`, который текста не пишет.
    monkeypatch.setattr(service, "PENDING", "bogus")
    body = await _body(db_session, world.ctx.employee_id, "sick", **DOCUMENT)
    with caplog.at_level(logging.DEBUG):
        response = await api_client.post(URL, json=body, headers=world.headers("hr"))
    written = "\n".join(map(JsonFormatter().format, caplog.records))

    assert response.status_code == 409
    assert "Unhandled IntegrityError" in written
    assert NUMBER not in written + response.text


async def test_an_id_beyond_int32_is_422_in_all_six_places(db_session, api_client, world) -> None:
    headers = world.headers("hr")

    async def codes(value: int) -> list[int]:
        body = await _body(db_session, world.ctx.employee_id)
        responses = [
            await api_client.get(f"{URL}/{value}", headers=headers),
            await api_client.post(f"{URL}/{value}/cancel", headers=headers),
            await api_client.post(f"{URL}/{value}/transfer", json=TRANSFER, headers=headers),
            await api_client.get(URL, params={"employee_id": value}, headers=headers),
            await api_client.post(URL, json={**body, "employee_id": value}, headers=headers),
            await api_client.post(URL, json={**body, "leave_type_id": value}, headers=headers),
        ]
        return [response.status_code for response in responses]

    assert await codes(2**31 - 1) == [404, 404, 404, 404, 404, 400]
    assert await codes(2**31) == [422] * 6
    assert await codes(0) == [422] * 6


async def test_an_input_error_of_a_transfer_names_the_field_that_was_sent(
    db_session, api_client, world
) -> None:
    url, headers = f"{URL}/{await _leave(db_session, world)}/transfer", world.headers("employee")
    for payload, prefix in (
        ({"start_date": "2026-12-22", "quantity": 14}, "start_date: Новая дата начала раньше"),
        ({"start_date": "2027-05-03", "quantity": 15}, "quantity: Дней в переносе (15) больше"),
        (
            {"start_date": "2027-05-03", "end_date": "2027-05-17"},
            "end_date: Дней в переносе (15) больше",
        ),
        ({"start_date": "2027-03-01", "quantity": 14}, "Новый период совпадает с исходным"),
    ):
        response = api_client.post(url, json=payload, headers=headers)
        assert (await _refused(db_session, response, 400)).startswith(prefix)


# --- отказы: состояние, 409 -----------------------------------------------------------------------


async def test_submitting_for_a_terminated_employee_is_409(db_session, api_client, world) -> None:
    await terminate(db_session, world.ctx.employee_id)
    body = await _body(db_session, world.ctx.employee_id)
    response = api_client.post(URL, json=body, headers=world.headers("hr"))
    detail = await _refused(db_session, response, 409)
    assert detail == "Сотрудник уволен: подача новых заявок от его имени закрыта"


@pytest.mark.parametrize("status", ["rejected", "superseded"])
async def test_a_closed_request_is_409_for_both_actions(
    db_session, api_client, world, status
) -> None:
    url, headers = f"{URL}/{await _leave(db_session, world, status=status)}", world.headers("hr")
    cancel = await _refused(db_session, api_client.post(f"{url}/cancel", headers=headers), 409)
    assert cancel == "Отменить можно только заявку «На согласовании» или согласованную"
    response = api_client.post(f"{url}/transfer", json=TRANSFER, headers=headers)
    assert await _refused(db_session, response, 409) == (
        "Перенести можно только согласованную заявку"
    )


async def test_the_state_of_the_leave_is_409(db_session, api_client, world) -> None:
    headers = world.headers("hr")

    async def transfer(request_id: int) -> str:
        response = api_client.post(
            f"{URL}/{request_id}/transfer", json=TRANSFER, headers=headers
        )
        return await _refused(db_session, response, 409)

    assert (await transfer(await _leave(db_session, world, start_date=TODAY))).startswith(
        "Отпуск уже начался"
    )
    assert "не переносится" in await transfer(await _leave(db_session, world, "sick"))

    original = await _leave(db_session, world)
    linked = await api_client.post(f"{URL}/{original}/cancel", headers=headers)
    assert "уже есть связанная заявка" in await transfer(original)
    again = api_client.post(f"{URL}/{original}/cancel", headers=headers)
    assert "уже есть связанная заявка" in await _refused(db_session, again, 409)

    # согласованная заявка на отмену - не отсутствие
    row = await db_session.get_one(LeaveRequest, linked.json()["id"], populate_existing=True)
    row.status = "approved"
    assert "не отсутствие" in await transfer(linked.json()["id"])

    await terminate(db_session, world.ctx.employee_id)
    assert "уволен" in await transfer(await _leave(db_session, world))


async def test_cancelling_a_started_absence_is_409_for_the_employee_and_passes_for_hr(
    db_session, api_client, world
) -> None:
    url = f"{URL}/{await _leave(db_session, world, start_date=TODAY)}/cancel"

    own = api_client.post(url, headers=world.headers("employee"))
    assert await _refused(db_session, own, 409) == (
        "Отсутствие уже началось: его отмену оформляет HR-администратор"
    )
    assert (await api_client.post(url, headers=world.headers("hr"))).status_code == 200


# --- предупреждения: 409 с числами, повтор с подтверждением ---------------------------------------


async def test_the_overrun_of_the_balance_is_a_warning_and_passes_when_confirmed(
    db_session, api_client, world
) -> None:
    await load_calendar(db_session)
    headers = world.headers("employee")
    body = await _body(db_session, world.ctx.employee_id, "annual_paid", quantity=300)
    detail = await _refused(db_session, api_client.post(URL, json=body, headers=headers), 409)

    assert detail.keys() == {"code", "message", "requested", "available", "unit"}
    assert (detail["code"], detail["unit"]) == ("balance_overrun", "calendar_days")
    assert Decimal(detail["requested"]) == 300
    assert 0 < Decimal(detail["available"]) < 300
    assert detail["message"].startswith("Запрошено 300, доступно ")

    confirmed = await api_client.post(
        URL, json={**body, "confirm_balance_overrun": True}, headers=headers
    )
    assert confirmed.status_code == 201
    assert confirmed.json()["balance_overrun_confirmed"] is True


async def test_the_numbers_of_the_warning_are_written_plainly(
    db_session, api_client, world
) -> None:
    # `1e1` - допустимая запись десяти, но `Decimal` повторил бы её клиенту как `1E+1`
    # (`available` из базы - как `5.00`)
    day = START.isoformat()
    hours = await kind_by_code(db_session, "time_off_hours")
    await give_balance(db_session, world.ctx, hours, 5)
    body = await _body(
        db_session,
        world.ctx.employee_id,
        "time_off_hours",
        end_date=day,
        quantity="1e1",
        basis="personal",
    )
    response = api_client.post(URL, json=body, headers=world.headers("hr"))
    detail = await _refused(db_session, response, 409)
    assert (detail["requested"], detail["available"]) == ("10", "5")
    assert detail["message"].startswith("Запрошено 10, доступно 5 ")


async def test_an_employee_hired_in_the_future_gets_the_warning_not_an_error(
    db_session, api_client, world
) -> None:
    await load_calendar(db_session)
    (await db_session.get_one(Employee, world.ctx.employee_id)).hire_date = D(2027, 2, 1)
    body = await _body(db_session, world.ctx.employee_id, "annual_paid")
    response = api_client.post(URL, json=body, headers=world.headers("hr"))
    detail = await _refused(db_session, response, 409)
    assert (detail["code"], Decimal(detail["available"])) == ("balance_overrun", 0)


async def test_the_deadline_of_a_transfer_is_a_warning_and_passes_when_confirmed(
    db_session, api_client, world
) -> None:
    await load_calendar(db_session, (2027, 2028, 2029))
    url = f"{URL}/{await _leave(db_session, world, 'annual_paid')}/transfer"
    headers = world.headers("employee")
    body = {"start_date": "2029-02-01", "end_date": "2029-02-10"}
    detail = await _refused(db_session, api_client.post(url, json=body, headers=headers), 409)

    assert detail == {
        "code": "transfer_deadline",
        "message": (
            "Отпуск нужно использовать не позднее 31.12.2028, а перенос заканчивается "
            "10.02.2029: подтвердите выход за срок явно"
        ),
        "last_day": "2028-12-31",
        "requested_end": "2029-02-10",
    }
    confirmed = await api_client.post(
        url, json={**body, "confirm_deadline_overrun": True}, headers=headers
    )
    assert confirmed.status_code == 201


def test_the_bodies_of_the_warnings_are_in_the_schema() -> None:
    schema = app.openapi()
    for path, conflict, warning in (
        (URL, "LeaveSubmitConflict", "BalanceOverrunWarning"),
        (f"{URL}/{{request_id}}/transfer", "LeaveTransferConflict", "TransferDeadlineWarning"),
    ):
        body = schema["paths"][path]["post"]["responses"]["409"]["content"]["application/json"]
        assert body["schema"]["$ref"].endswith(conflict)
        variants = schema["components"]["schemas"][conflict]["properties"]["detail"]["anyOf"]
        assert variants[0] == {"type": "string"}
        assert variants[1]["$ref"].endswith(warning)


# --- настройки и повреждённые данные --------------------------------------------------------------


async def test_a_broken_route_is_409_for_the_person_and_the_details_are_in_the_log(
    db_session, api_client, world, caplog
) -> None:
    approved = await _leave(db_session, world)
    headers = world.headers("employee")
    expected = (
        "route: Маршрут согласования для этой заявки не настроен: обратитесь к администратору"
    )
    body = await _body(db_session, world.ctx.employee_id, start=D(2027, 9, 1))
    calls = (
        lambda: api_client.post(URL, json=body, headers=headers),
        lambda: api_client.post(f"{URL}/{approved}/cancel", headers=headers),
        lambda: api_client.post(f"{URL}/{approved}/transfer", json=TRANSFER, headers=headers),
    )

    await db_session.execute(text("DELETE FROM approval_route_steps"))
    with caplog.at_level(logging.ERROR, logger="app.modules.requests.router"):
        for call in calls:  # маршрут без шагов
            assert await _refused(db_session, call(), 409) == expected
        await delete_default_route(db_session)
        for call in calls:  # маршрута нет
            assert await _refused(db_session, call(), 409) == expected

    kinds = [record.args[0] for record in caplog.records]
    assert kinds == ["ApprovalRouteInvalidError"] * 3 + ["ApprovalRouteNotFoundError"] * 3
    assert "Тестовый Сотрудник" not in caplog.text
    assert "@company.local" not in caplog.text


async def test_a_calendar_that_is_not_loaded_names_the_year_and_who_loads_it(
    db_session, api_client, world
) -> None:
    headers = world.headers("employee")
    body = await _body(db_session, world.ctx.employee_id, "annual_paid")
    detail = await _refused(db_session, api_client.post(URL, json=body, headers=headers), 409)
    assert detail == (
        "Производственный календарь на 2027 год не загружен: дни отсутствия не посчитать. "
        "Календарь загружает HR-администратор или администратор системы"
    )

    await load_calendar(db_session)
    gap = await db_session.scalar(
        select(ProductionCalendarDay).where(ProductionCalendarDay.date == START + DAY)
    )
    await db_session.delete(gap)
    detail = await _refused(db_session, api_client.post(URL, json=body, headers=headers), 409)
    assert detail.startswith("Производственный календарь на 2027 год загружен не полностью")


async def test_damaged_data_is_not_turned_into_a_refusal(db_session, api_client, world) -> None:
    await load_calendar(db_session)
    headers = world.headers("employee")
    first = await _leave(db_session, world, "annual_paid")
    second = await _leave(
        db_session, world, "annual_paid", related_request_id=first, related_kind="transfer"
    )
    await db_session.execute(
        text(
            "UPDATE leave_requests SET related_request_id = :parent, related_kind = 'transfer' "
            "WHERE id = :id"
        ),
        {"parent": second, "id": first},
    )
    await db_session.commit()
    with pytest.raises(TransferChainError):
        await api_client.post(f"{URL}/{second}/transfer", json=TRANSFER, headers=headers)

    await _leave(
        db_session,
        world,
        "annual_paid",
        status="pending",
        related_request_id=first,
        related_kind="extension",
    )
    body = await _body(
        db_session, world.ctx.employee_id, "annual_paid", start=D(2027, 9, 1)
    )
    with pytest.raises(ReservationRuleMissingError):
        await api_client.post(URL, json=body, headers=headers)
