"""Входные схемы подачи заявки (T-M3-05, `FR-REQ-001`) и переноса (T-M3-08, `FR-REQ-004`);
эндпоинты и ответы - `T-M3-21`.

`extra="forbid"`: поле, которого схема не знает, - отказ, а не молчаливое игнорирование. Связанные
заявки (`related_*`) здесь НЕ принимаются: перенос, продление и отмена - отдельные операции
(`T-M3-08`, `T-M3-11`, `T-M3-07`). У вида в днях задаётся дата окончания ИЛИ количество дней
(не обе формы и не ни одной; дату окончания по количеству выводит Система по календарю); у вида в
часах - дата окончания и количество часов.
"""

from __future__ import annotations

import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.models.leave_request import LEAVE_REQUEST_BASES

Basis = Literal[*LEAVE_REQUEST_BASES]


class LeaveRequestCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    employee_id: int
    leave_type_id: int
    start_date: datetime.date
    # Дата окончания ИЛИ количество дней - ровно одно из двух у вида в днях (`FR-REQ-001`); у вида
    # в часах дата окончания обязательна, а количество - это ЧАСЫ (`FR-DAYOFF-001`).
    end_date: datetime.date | None = None
    quantity: Decimal | None = Field(default=None, max_digits=7, decimal_places=2)
    basis: Basis | None = None
    worked_date: datetime.date | None = None
    trip_destination: str | None = None
    trip_purpose: str | None = None
    document_number: str | None = None
    document_date_from: datetime.date | None = None
    document_date_to: datetime.date | None = None
    # Явное подтверждение превышения остатка (`FR-REQ-001`, `requirements.md` §13 п. 49): без
    # превышения значение ни на что не влияет, и в заявке сохраняется ложь.
    confirm_balance_overrun: bool = False


class LeaveTransferCreate(BaseModel):
    """Перенос согласованного отпуска. Вид и сотрудник берутся из исходной заявки, поэтому здесь
    их нет: `extra="forbid"` отклоняет попытку их передать."""

    model_config = ConfigDict(extra="forbid")

    start_date: datetime.date
    # Дата окончания ИЛИ количество дней - ровно одно, как при подаче (проверяет сервис).
    end_date: datetime.date | None = None
    quantity: Decimal | None = Field(default=None, max_digits=7, decimal_places=2)
    # Явное подтверждение выхода за срок использования отпуска (`BR-6`). В базе не хранится:
    # выход за срок вычисляется из дат (`requests/transfer.usage_deadline`).
    confirm_deadline_overrun: bool = False
