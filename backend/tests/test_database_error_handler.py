"""Последний рубеж `DBAPIError` (`T-M1-66`, `plan.md` §4 v1.55) на НАСТОЯЩЕМ uvicorn: ответ и
журнал - и запись обработчика, и то, что пишет сам сервер. Тестовый ASGI-клиент второго не видит.

Ошибка настоящая: запрос к базе с одиночным суррогатом, текст драйвера несёт отвергнутое значение
(это показывает контрольный тест без обработчика). Маршрут тоже настоящий, `/healthz`: подменяется
только сессия, которую он получает."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator

import httpx
import pytest
import uvicorn
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError

from app.db.session import get_db_session
from app.main import app
from tests.fake_integrity_error import fake_integrity_error

_VALUE = "Выдуманный Пётр"
_CONTEXT = "значение-из-вложенного-исключения"


class _FailingSession:
    """Сессия, у которой любой запрос падает в драйвере: значение уходит аргументом."""

    def __init__(self, session) -> None:
        self._session = session

    async def execute(self, _statement):
        try:
            raise ValueError(_CONTEXT)
        except ValueError:
            return await self._session.execute(
                text("SELECT CAST(:value AS text)"), {"value": _VALUE + "\ud800"}
            )


@contextlib.asynccontextmanager
async def _served() -> AsyncIterator[httpx.AsyncClient]:
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=0, lifespan="off", ws="none", log_config=None)
    )
    task = asyncio.create_task(server.serve())
    try:
        while not server.started:
            assert not task.done(), "uvicorn не поднялся"
            await asyncio.sleep(0.01)
        port = server.servers[0].sockets[0].getsockname()[1]
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as client:
            yield client
    finally:
        server.should_exit = True
        await task


@pytest.fixture
def failing_session(db_session):
    app.dependency_overrides[get_db_session] = lambda: _FailingSession(db_session)
    try:
        yield
    finally:
        app.dependency_overrides.pop(get_db_session, None)


async def test_a_database_error_leaves_no_value_in_the_answer_or_the_log(
    failing_session, caplog
) -> None:
    caplog.set_level(logging.INFO)
    async with _served() as client:
        response = await client.get("/healthz")

    assert response.status_code == 500
    assert response.json() == {
        "detail": "Внутренняя ошибка сервера. Повторите попытку позже или обратитесь к "
        "администратору."
    }
    for secret in (_VALUE, _CONTEXT, "Выдуманный", "ud800"):
        assert secret not in caplog.text
    assert "Exception in ASGI application" not in caplog.text  # сервер вторым путём не пишет


async def test_the_log_still_says_which_request_failed_and_where(failing_session, caplog) -> None:
    async with _served() as client:
        await client.get("/healthz")

    [record] = [r for r in caplog.records if r.levelno >= logging.ERROR]
    message = record.getMessage()
    assert "class=DBAPIError, driver_class=DataError, sqlstate=22000" in message
    assert "request=GET /healthz" in message
    assert "app/core/health.py" in message and "in healthz" in message
    assert record.exc_info is None


async def test_without_the_handler_the_server_writes_the_value(
    failing_session, caplog, monkeypatch
) -> None:
    # Контроль: проверка выше умеет краснеть - без обработчика значения в журнале есть.
    monkeypatch.delitem(app.exception_handlers, DBAPIError)
    monkeypatch.setattr(app, "middleware_stack", None)
    async with _served() as client:
        assert (await client.get("/healthz")).status_code == 500
    app.middleware_stack = None

    assert _VALUE in caplog.text
    assert _CONTEXT in caplog.text


async def test_an_integrity_error_keeps_its_own_handler(db_session, caplog) -> None:
    class _Conflict:
        async def execute(self, _statement):
            raise fake_integrity_error("uq_something")

    app.dependency_overrides[get_db_session] = _Conflict
    try:
        async with _served() as client:
            response = await client.get("/healthz")
    finally:
        app.dependency_overrides.pop(get_db_session, None)

    assert issubclass(IntegrityError, DBAPIError)
    assert response.status_code == 409
    assert "Unhandled IntegrityError" in caplog.text
    assert "Database error" not in caplog.text
