"""Общие типы полей запроса (`plan.md` §4 v1.55). Текстовое поле запроса - `SafeText`, пароль -
`SafeSecret`, `id` - `DbId`; что поле объявлено иначе, находит `test_request_field_types_guard`."""

from __future__ import annotations

import datetime
from typing import Annotated

from pydantic import AfterValidator, Field, SecretStr
from pydantic_core import PydanticCustomError

from app.core.text_safety import forbidden_character
from app.core.validation_texts import UNSAFE_TEXT_TYPE

# Первичные ключи в базе - `INTEGER` (int32). Число больше драйвер отвергает своей ошибкой
# (измерено: `value out of int32 range`, ответ был бы 500), поэтому предел ставит схема: 422.
DB_ID_MAX = 2**31 - 1
DbId = Annotated[int, Field(ge=1, le=DB_ID_MAX)]

# Порт TCP: 0 - не порт назначения, больше 65535 не бывает (сокет отвечал `OverflowError`).
Port = Annotated[int, Field(ge=1, le=65535)]

# Год: те же границы, что у любой даты Системы (тип `date`); своего предела требования не задают.
Year = Annotated[int, Field(ge=datetime.MINYEAR, le=datetime.MAXYEAR)]


def _refuse_forbidden(value: str) -> None:
    if forbidden_character(value) is not None:
        # Текст ответа берётся по типу из `core/validation_texts.py`; значения в ошибке нет.
        raise PydanticCustomError(UNSAFE_TEXT_TYPE, "forbidden character")


def _safe_text(value: str) -> str:
    _refuse_forbidden(value)
    return value


def _safe_secret(value: SecretStr) -> SecretStr:
    _refuse_forbidden(value.get_secret_value())
    return value


# Строка без `NUL` и одиночных суррогатов: 422, значение не меняется и не обрезается.
SafeText = Annotated[str, AfterValidator(_safe_text)]
SafeSecret = Annotated[SecretStr, AfterValidator(_safe_secret)]
