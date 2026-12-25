"""Сторож типов полей запроса (`T-M1-66`, `plan.md` §4 v1.56): текст без проверки на `NUL` и
одиночный суррогат и число без предела доходят до ошибки драйвера базы - 500 и
присланное значение в журнале (`NFR-SEC-001`, `NFR-SEC-002`).

Поля НАХОДЯТСЯ обходом маршрутов приложения: параметры пути, запроса, заголовков и cookie (вместе с
зависимостями) и тело - вложенные модели, списки, словари (ключи и значения), объединения. Каждое
строковое и числовое поле проверяется ПОВЕДЕНИЕМ: его тип со всеми ограничениями обязан
отклонить пробу, поэтому годится и `SafeText`, и шаблон, который этих символов не допускает.
Целое отклоняет числа за int32 В ОБЕ стороны, `Decimal` и `float` - слишком большие по модулю.
Перечисления, даты и логические поля свободного текста и чисел не принимают. Модель с
`extra="allow"` - нарушение: лишних полей не проверил бы никто.

ГРАНИЦЫ (правило 8): тип поля и класс маршрута (`Mount`, `WebSocket`), которых обход не знает, -
отказ теста, а не пропуск. Не видны: код,
читающий запрос мимо схемы (`Request.json()`; сегодня в `app/` такого нет), содержимое
загруженного файла (`UploadFile`) и заголовок `Authorization` (его разбирает схема безопасности)."""

from __future__ import annotations

import datetime
import enum
import types
import typing
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from decimal import Decimal
from typing import Annotated, Any, Literal

import pytest
from fastapi import FastAPI, UploadFile, WebSocket
from fastapi.dependencies.utils import get_flat_dependant
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, SecretStr, TypeAdapter, ValidationError
from starlette.routing import Route

from app.core.validation_texts import UNSAFE_TEXT_TYPE
from app.main import app
from app.schemas.types import DbId, SafeSecret, SafeText

_TEXT_PROBES = ("a\x00", "\x00a", "a\ud800", "\udfffa")
_TEXT_REFUSALS = {UNSAFE_TEXT_TYPE, "string_unicode", "string_pattern_mismatch"}
_TOO_BIG = {"less_than", "less_than_equal", "decimal_max_digits", "decimal_whole_digits"}
_TOO_SMALL = {"greater_than", "greater_than_equal", "decimal_max_digits", "decimal_whole_digits"}
# Первые числа, которые не помещаются в `INTEGER`, и дробное, которое не вместит ни один столбец.
_NUMBER_PROBES = {
    int: (2**31, -(2**31) - 1),
    float: (1e300, -1e300),
    Decimal: (Decimal("1e300"), Decimal("-1e300")),
}
_HARMLESS = (bool, datetime.date, datetime.datetime, datetime.time, type(None))
# Маршруты без ввода: документация OpenAPI самого FastAPI.
_DOCUMENTATION = {"openapi", "swagger_ui_html", "swagger_ui_redirect", "redoc_html"}

# Поле (место, как его называет обход) -> почему безопасного типа нет.
_BY_CLEAN_TEXT = "проверяет сервис: `requests/service.clean_text`, 400 с префиксом поля"
_EXEMPT: dict[str, str] = {
    "POST /api/leave-requests payload.trip_destination": _BY_CLEAN_TEXT,
    "POST /api/leave-requests payload.trip_purpose": _BY_CLEAN_TEXT,
    "POST /api/leave-requests payload.document_number": _BY_CLEAN_TEXT,
    "POST /api/leave-requests/{request_id}/approve payload.comment": _BY_CLEAN_TEXT,
    "POST /api/leave-requests/{request_id}/reject payload.comment": _BY_CLEAN_TEXT,
}

# ИЗМЕРЕНО: сколько строковых и числовых полей нашёл обход. Сверяется точно: меньше - сторож ослеп
# или поле убрано, больше - поле добавлено; число правится осознанно.
_TEXT_FIELDS = 42
_NUMBER_FIELDS = 34


@dataclass(frozen=True)
class _Field:
    where: str
    base: type  # `str`, `SecretStr`, `int`, `float`, `Decimal`; модель - у `extra="allow"`
    type_: Any

    def is_safe(self) -> bool:
        if issubclass(self.base, BaseModel):
            return False
        adapter = TypeAdapter(self.type_)
        if self.base in _NUMBER_PROBES:
            big, small = _NUMBER_PROBES[self.base]
            return _refused(adapter, big, _TOO_BIG) and _refused(adapter, small, _TOO_SMALL)
        return all(_refused(adapter, probe, _TEXT_REFUSALS) for probe in _TEXT_PROBES)


def _refused(adapter: TypeAdapter, probe: object, expected: set[str]) -> bool:
    """Отклонено именно за символ или предел, а не за длину или что-то ещё."""
    try:
        adapter.validate_python(probe)
    except ValidationError as error:
        return bool({item["type"] for item in error.errors()} & expected)
    return False


def _walk(tp: Any, metadata: Iterable[Any], where: str, stack: tuple = ()) -> Iterator[_Field]:
    metadata = list(metadata)
    origin = typing.get_origin(tp)
    if origin is Annotated:
        inner, *own = typing.get_args(tp)
        yield from _walk(inner, [*own, *metadata], where, stack)
    elif origin in (typing.Union, types.UnionType):
        for arm in typing.get_args(tp):
            yield from _walk(arm, metadata, where, stack)
    elif origin is dict:
        key, value = typing.get_args(tp)
        yield from _walk(key, [], f"{where}{{ключ}}", stack)
        yield from _walk(value, [], f"{where}{{значение}}", stack)
    elif origin in (list, set, frozenset, tuple):
        for item in typing.get_args(tp):
            if item is not Ellipsis:
                yield from _walk(item, [], f"{where}[]", stack)
    elif origin is Literal or tp in _HARMLESS:
        return
    elif isinstance(tp, type) and issubclass(tp, enum.Enum | UploadFile):
        return
    elif isinstance(tp, type) and issubclass(tp, BaseModel):
        if tp.model_config.get("extra") == "allow":
            yield _Field(f"{where}{{лишние поля}}", tp, tp)
        if tp not in stack:
            for name, field in tp.model_fields.items():
                yield from _walk(
                    field.annotation, field.metadata, f"{where}.{name}", (*stack, tp)
                )
    elif tp in (str, SecretStr, *_NUMBER_PROBES):
        yield _Field(where, tp, Annotated[tp, *metadata] if metadata else tp)
    else:
        raise AssertionError(f"{where}: сторож не знает типа {tp!r}")


def _request_fields(application: FastAPI) -> list[_Field]:
    found = []
    for route in application.routes:
        if type(route) is Route and route.name in _DOCUMENTATION:
            continue
        assert isinstance(route, APIRoute), f"сторож не знает маршрута {route!r}"
        flat = get_flat_dependant(route.dependant)
        params = [
            *flat.path_params,
            *flat.query_params,
            *flat.header_params,
            *flat.cookie_params,
            *flat.body_params,
        ]
        for method in sorted(route.methods):
            for param in params:
                info = param.field_info
                where = f"{method} {route.path} {param.name}"
                found += _walk(info.annotation, info.metadata, where)
    return found


def _unsafe(application: FastAPI) -> set[str]:
    return {field.where for field in _request_fields(application) if not field.is_safe()}


def test_every_text_and_number_of_a_request_is_limited() -> None:
    unsafe = _unsafe(app)

    assert unsafe - _EXEMPT.keys() == set(), (
        "поле запроса без безопасного типа: текст - `SafeText`, пароль - `SafeSecret`, `id` - "
        "`DbId`, прочее целое - с верхним пределом (`app/schemas/types.py`)"
    )
    assert _EXEMPT.keys() - unsafe == set(), "исключение устарело: поля нет или оно уже проверяется"
    assert all(_EXEMPT.values())


def test_the_guard_finds_exactly_the_measured_number_of_fields() -> None:
    fields = _request_fields(app)

    assert sum(field.base in (str, SecretStr) for field in fields) == _TEXT_FIELDS
    assert sum(field.base in _NUMBER_PROBES for field in fields) == _NUMBER_FIELDS


class _Inner(BaseModel):
    note: str
    good: SafeText


class _Open(BaseModel):
    model_config = ConfigDict(extra="allow")


class _Body(BaseModel):
    text: str
    secret: SecretStr | None = None
    number: int
    limited: DbId
    only_upper: Annotated[int, Field(le=100)]
    only_lower: Annotated[int, Field(ge=1)]
    amount: Decimal
    rate: float
    limited_amount: Decimal = Field(max_digits=7, decimal_places=2)
    open: _Open
    safe_secret: SafeSecret | None = None
    kind: Literal["a", "b"] = "a"
    inner: _Inner
    items: list[_Inner]
    pairs: dict[str, int]
    pattern: Annotated[str, Field(pattern=r"(?s)^.+$")]


def test_a_bare_field_anywhere_in_a_request_is_found() -> None:
    # Контроль: сторож краснеет на голых `str` и `int` в каждом месте, которое он обещает обойти.
    probe = FastAPI()

    @probe.post("/x/{path_id}/{safe_id}")
    async def endpoint(
        path_id: int, safe_id: DbId, body: _Body, q: str = "", n: int | None = None
    ) -> None: ...

    prefix = "POST /x/{path_id}/{safe_id} "
    assert _unsafe(probe) == {
        prefix + where
        for where in (
            "path_id",
            "q",
            "n",
            "body.text",
            "body.secret",
            "body.number",
            "body.only_upper",
            "body.only_lower",
            "body.amount",
            "body.rate",
            "body.open{лишние поля}",
            "body.inner.note",
            "body.items[].note",
            "body.pairs{ключ}",
            "body.pairs{значение}",
            "body.pattern",
        )
    }


def test_an_unknown_kind_of_route_is_a_loud_refusal() -> None:
    mounted, socket = FastAPI(), FastAPI()
    mounted.mount("/files", FastAPI())

    @socket.websocket("/ws")
    async def endpoint(ws: WebSocket) -> None: ...

    for application in (mounted, socket):
        with pytest.raises(AssertionError, match="сторож не знает маршрута"):
            _request_fields(application)


def test_an_unknown_type_is_a_loud_refusal() -> None:
    probe = FastAPI()

    @probe.get("/x")
    async def endpoint(raw: bytes = b"") -> None: ...

    with pytest.raises(AssertionError, match="сторож не знает типа"):
        _request_fields(probe)
