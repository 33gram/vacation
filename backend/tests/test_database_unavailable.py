"""Недоступная база (`T-M1-66`, `plan.md` §4 v1.56, (4а)): 503, одна запись в журнале без текста
ошибки, пользователя и базы - на настоящем uvicorn. Ошибки настоящие: приложение получает движок,
который соединиться не может. Восстановление проверено через TCP-посредника: его выключение рвёт
соединения пула, как остановка базы."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import traceback
from collections.abc import AsyncIterator

import pytest
from sqlalchemy import text
from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

import app.db.session as db
from tests.live_server import served

_USER = "vydumannyi_user"
_BASE = "vydumannaya_baza"
_HOST = "net-takogo-servera.invalid"
_UNAVAILABLE = {"detail": "Сервис временно недоступен. Повторите попытку позже."}


def _url(**changes) -> URL:
    return db.get_engine().url.set(**changes)


@contextlib.asynccontextmanager
async def _application_uses(
    monkeypatch, url: URL, **options
) -> AsyncIterator[AsyncEngine]:
    engine = db.create_engine(url.render_as_string(hide_password=False), **options)
    factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    with monkeypatch.context() as patch:
        patch.setattr(db, "_session_factory", factory)
        try:
            yield engine
        finally:
            await engine.dispose()


def _assert_one_clean_record(caplog, *classes: str) -> None:
    [record] = [r for r in caplog.records if r.levelno >= logging.WARNING]
    message = record.getMessage()
    assert "request=GET /healthz" in message and "in healthz" in message
    for name in classes:
        assert name in message
    assert record.exc_info is None
    assert "Exception in ASGI application" not in caplog.text
    for secret in (_USER, _BASE, _HOST, "authentication failed", "does not exist"):
        assert secret not in caplog.text


@pytest.mark.parametrize(
    ("changes", "classes"),
    [
        ({"host": "127.0.0.1", "port": 1}, ("ConnectionRefusedError", "sqlstate=None")),
        ({"host": _HOST}, ("gaierror", "sqlstate=None")),
        ({"username": _USER}, ("InvalidPasswordError", "sqlstate=28P01")),
        ({"database": _BASE}, ("InvalidCatalogNameError", "sqlstate=3D000")),
    ],
    ids=["no connection", "dns", "login", "no database"],
)
async def test_a_connection_that_cannot_be_opened_is_503(
    monkeypatch, caplog, changes, classes
) -> None:
    async with _application_uses(monkeypatch, _url(**changes)), served() as client:
        response = await client.get("/healthz")

    assert (response.status_code, response.json()) == (503, _UNAVAILABLE)
    _assert_one_clean_record(caplog, "class=DatabaseUnavailableError", *classes)


async def test_an_exhausted_pool_is_503_and_works_again_when_released(
    monkeypatch, caplog
) -> None:
    options = {"pool_size": 1, "max_overflow": 0, "pool_timeout": 0.1}
    async with (
        _application_uses(monkeypatch, _url(), **options) as engine,
        served() as client,
    ):
        async with engine.connect() as busy:
            await busy.execute(text("SELECT 1"))
            refused = await client.get("/healthz")
        released = await client.get("/healthz")

    assert (refused.status_code, refused.json()) == (503, _UNAVAILABLE)
    assert released.status_code == 200
    _assert_one_clean_record(caplog, "class=TimeoutError")


class _Proxy:
    """TCP-посредник перед настоящей базой: `stop` рвёт соединения и перестаёт слушать порт."""

    def __init__(self, host: str, port: int) -> None:
        self._target = (host, port)
        self._writers: list[asyncio.StreamWriter] = []
        self.port = 0

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._accept, "127.0.0.1", self.port)
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        self._server.close()
        for writer in self._writers:
            writer.close()
        self._writers.clear()

    async def _accept(self, reader, writer) -> None:
        base_reader, base_writer = await asyncio.open_connection(*self._target)
        self._writers += [writer, base_writer]
        await asyncio.gather(self._copy(reader, base_writer), self._copy(base_reader, writer))

    @staticmethod
    async def _copy(reader, writer) -> None:
        with contextlib.suppress(OSError):
            while data := await reader.read(65536):
                writer.write(data)
                await writer.drain()
        writer.close()


async def test_the_same_pool_works_after_the_database_comes_back(monkeypatch) -> None:
    url = _url()
    proxy = _Proxy(url.host, url.port or 5432)
    await proxy.start()
    codes = []
    try:
        async with (
            _application_uses(monkeypatch, url.set(host="127.0.0.1", port=proxy.port)),
            served() as client,
        ):
            codes.append((await client.get("/healthz")).status_code)
            await proxy.stop()
            codes += [(await client.get("/healthz")).status_code for _ in range(2)]
            await proxy.start()
            codes += [(await client.get("/healthz")).status_code for _ in range(2)]
    finally:
        await proxy.stop()

    assert codes == [200, 503, 503, 200, 200]


async def test_the_connection_error_itself_carries_no_name(monkeypatch) -> None:
    # Вне HTTP-запроса (старт приложения) обработчика нет: трассировку пишет сервер, поэтому
    # чистым обязан быть сам текст, вместе с цепочкой исключений.
    async with _application_uses(monkeypatch, _url(username=_USER)) as engine:
        with pytest.raises(db.DatabaseUnavailableError) as excinfo:
            async with engine.connect():
                pass

    printed = "".join(traceback.format_exception(excinfo.value))
    assert "InvalidPasswordError, SQLSTATE 28P01" in printed
    assert _USER not in printed
