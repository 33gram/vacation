"""Общие типы полей запроса."""

from __future__ import annotations

from typing import Annotated

from pydantic import Field

# Первичные ключи в базе - `INTEGER` (int32). Число больше драйвер отвергает своей ошибкой
# (измерено: `value out of int32 range`, ответ был бы 500), поэтому предел ставит схема: 422.
DB_ID_MAX = 2**31 - 1
DbId = Annotated[int, Field(ge=1, le=DB_ID_MAX)]
