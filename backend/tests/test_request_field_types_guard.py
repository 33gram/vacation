"""Сторож типов полей запроса (`T-M1-66`, `plan.md` §4 v1.55): текст без проверки на `NUL` и
одиночный суррогат и целое число без верхнего предела доходят до ошибки драйвера базы - 500 и
присланное значение в журнале (`NFR-SEC-001`, `NFR-SEC-002`).

Поля НАХОДЯТСЯ обходом маршрутов приложения: параметры пути, запроса, заголовков и cookie (вместе с
зависимостями) и тело - вложенные модели, списки, словари (ключи и значения), объединения. Каждое
строковое и целое поле проверяется ПОВЕДЕНИЕМ: его тип со всеми ограничениями обязан отклонить
пробу, поэтому годится и `SafeText`, и шаблон, который этих символов не допускает. Перечисления,
даты, логические и десятичные поля свободного текста и целых чисел не принимают.

ГРАНИЦЫ (правило 8): тип, которого обход не знает, - отказ теста, а не пропуск. Не видны: код,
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
from fastapi import FastAPI, UploadFile
from fastapi.dependencies.utils import get_flat_dependant
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field, SecretStr, TypeAdapter, ValidationError

from app.core.validation_texts import UNSAFE_TEXT_TYPE
from app.main import app
from app.schemas.types import DbId, SafeSecret, SafeText

_TEXT_PROBES = ("a\x00", "\x00a", "a\ud800", "\udfffa")
_TEXT_REFUSALS = {UNSAFE_TEXT_TYPE, "string_unicode", "string_pattern_mismatch"}
_NUMBER_PROBE = 2**31  # первое число, которое не помещается в `INTEGER`
_NUMBER_REFUSALS = {"less_than", "less_than_equal"}
_HARMLESS = (bool, datetime.date, datetime.datetime, datetime.time, Decimal, float, type(None))

# Поле (место, как его называет обход) -> почему безопасного типа нет.
_BY_CLEAN_TEXT = "проверяет сервис: `requests/service.clean_text`, 400 с префиксом поля"
_EXEMPT: dict[str, str] = {
    "POST /api/leave-requests payload.trip_destination": _BY_CLEAN_TEXT,
    "POST /api/leave-requests payload.trip_purpose": _BY_CLEAN_TEXT,
    "POST /api/leave-requests payload.document_number": _BY_CLEAN_TEXT,
}

# ИЗМЕРЕНО: сколько строковых и целых полей нашёл обход. Меньше - сторож ослеп (или поле убрано,
# тогда число правится осознанно); больше - новое поле уже под проверкой.
_MIN_TEXT = 40
_MIN_NUMBERS = 25


@dataclass(frozen=True)
class _Field:
    where: str
    kind: Literal["text", "number"]
    type_: Any

    def is_safe(self) -> bool:
        adapter = TypeAdapter(self.type_)
        if self.kind == "number":
            return _refused(adapter, _NUMBER_PROBE, _NUMBER_REFUSALS)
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
        if tp not in stack:
            for name, field in tp.model_fields.items():
                yield from _walk(
                    field.annotation, field.metadata, f"{where}.{name}", (*stack, tp)
                )
    elif tp is str or tp is SecretStr:
        yield _Field(where, "text", Annotated[tp, *metadata] if metadata else tp)
    elif tp is int:
        yield _Field(where, "number", Annotated[tp, *metadata] if metadata else tp)
    else:
        raise AssertionError(f"{where}: сторож не знает типа {tp!r}")


def _request_fields(application: FastAPI) -> list[_Field]:
    found = []
    for route in application.routes:
        if not isinstance(route, APIRoute):
            continue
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


def test_the_guard_is_not_blind() -> None:
    fields = _request_fields(app)

    assert sum(field.kind == "text" for field in fields) >= _MIN_TEXT
    assert sum(field.kind == "number" for field in fields) >= _MIN_NUMBERS


class _Inner(BaseModel):
    note: str
    good: SafeText


class _Body(BaseModel):
    text: str
    secret: SecretStr | None = None
    number: int
    limited: DbId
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
            "body.inner.note",
            "body.items[].note",
            "body.pairs{ключ}",
            "body.pairs{значение}",
            "body.pattern",
        )
    }


def test_an_unknown_type_is_a_loud_refusal() -> None:
    probe = FastAPI()

    @probe.get("/x")
    async def endpoint(raw: bytes = b"") -> None: ...

    with pytest.raises(AssertionError, match="сторож не знает типа"):
        _request_fields(probe)
