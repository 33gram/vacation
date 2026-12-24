"""Символы, которые не принимает база (`plan.md` §4 v1.55, `T-M1-66`): один предикат на всех."""

from __future__ import annotations

from typing import Literal

ForbiddenCharacter = Literal["NUL", "surrogate"]


def forbidden_character(value: str) -> ForbiddenCharacter | None:
    """Какой недопустимый символ есть в строке: `NUL` (U+0000) или одиночный суррогат
    (U+D800-U+DFFF, из JSON приходит как `"\\ud800"`); `None` - нет ни одного. Законная ПАРА
    суррогатов в JSON (эмодзи) при разборе становится одним символом и сюда не попадает.

    PostgreSQL не хранит `NUL`, а суррогат не кодируется в UTF-8: без этой проверки запрос
    доходит до ошибки драйвера, и её текст несёт само значение."""
    if "\x00" in value:
        return "NUL"
    if any("\ud800" <= char <= "\udfff" for char in value):
        return "surrogate"
    return None
