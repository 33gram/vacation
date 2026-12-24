"""Pydantic-схемы для `/api/auth/*` (T-M1-13)."""

from __future__ import annotations

import datetime

from pydantic import BaseModel, Field

from app.modules.auth.password_policy import MAX_PASSWORD_LENGTH_CHARS
from app.schemas.types import SafeSecret, SafeText


class LoginRequest(BaseModel):
    login: SafeText
    # PR #140 review: без границы запрос с паролем размером в мегабайты
    # доходил бы до bcrypt-хэширования нетронутым. Значение — грубый
    # запас поверх точной границы в 72 БАЙТА (`password_policy.
    # MAX_PASSWORD_BYTES`), а не сама эта граница: здесь только символы
    # отсекаются до бизнес-логики, точная проверка в байтах — в ней.
    # SecretStr (PR #140 review, третий круг) — маскирует repr()/str(),
    # симметрично `PasswordChangeRequest` и схемам карточки сотрудника;
    # коммит 4b47556 объявил эту асимметрию закрытой, пропустив именно
    # это поле — самое массовое из всех (каждый `/api/auth/login*`).
    password: SafeSecret = Field(max_length=MAX_PASSWORD_LENGTH_CHARS)


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    role: str
    must_change_password: bool


class MeResponse(BaseModel):
    id: int
    role: str
    is_active: bool
    must_change_password: bool
    employee_id: int | None
    login: str | None
    embedded_mode: bool
    # Бизнес-день сервера на момент ответа (`NFR-LOC-002`, `T-M2-36`/`T-M2-38`): интерфейс берёт из
    # него значения дат по умолчанию и держит на сессию. Не то же, что `today` в ответе остатка.
    today: datetime.date


class PasswordChangeRequest(BaseModel):
    # SecretStr — симметрично `EmployeeCreate.initial_password`/
    # `EmployeeUpdate.new_password` (T-M1-33, PR #140 review, п. 1
    # коммита 5): маскирует repr()/str(), чтобы случайный `logger.info
    # (payload)` не утёк пароль в лог целиком.
    current_password: SafeSecret = Field(max_length=MAX_PASSWORD_LENGTH_CHARS)
    new_password: SafeSecret = Field(max_length=MAX_PASSWORD_LENGTH_CHARS)


class PasswordPolicyHintOut(BaseModel):
    """Один пункт ответа `GET /api/auth/password-policy` (T-M1-45):
    `code` — тот же стабильный идентификатор, что и в `ErrorDetail.
    detail` при отказе `WeakPasswordError` (см. `schemas.errors.
    PasswordPolicyViolationOut`), `hint` — готовая русская
    формулировка правила с уже подставленными параметрами (например,
    минимальной длиной) — интерфейс не хардкодит ни то, ни другое."""

    code: str
    hint: str
