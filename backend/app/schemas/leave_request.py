"""Схемы заявок: вход подачи (T-M3-05, `FR-REQ-001`), переноса (T-M3-08, `FR-REQ-004`) и решения по
шагу (T-M3-22, `FR-APPR-001`), ответ и тела предупреждений (T-M3-21, `plan.md` §4 v1.53).

`extra="forbid"`: поле, которого схема не знает, - отказ, а не молчаливое игнорирование. Связанные
заявки (`related_*`) здесь НЕ принимаются: перенос, продление и отмена - отдельные операции
(`T-M3-08`, `T-M3-11`, `T-M3-07`). У вида в днях задаётся дата окончания ИЛИ количество дней
(не обе формы и не ни одной; дату окончания по количеству выводит Система по календарю); у вида в
часах - дата окончания и количество часов.
"""

from __future__ import annotations

import datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.models.approval_route import APPROVER_ROLES
from app.models.leave_request import (
    LEAVE_REQUEST_BASES,
    LEAVE_REQUEST_RELATED_KINDS,
    LEAVE_REQUEST_STATUSES,
)
from app.schemas.leave_type import Unit
from app.schemas.types import DB_ID_MAX, DbId

Basis = Literal[*LEAVE_REQUEST_BASES]
Status = Literal[*LEAVE_REQUEST_STATUSES]
RelatedKind = Literal[*LEAVE_REQUEST_RELATED_KINDS]
ApproverRole = Literal[*APPROVER_ROLES]
# Номер шага, который человек видел (`current_step` заявки): не совпал с текущим - 409.
StepOrder = Annotated[int, Field(ge=1, le=DB_ID_MAX)]


class LeaveRequestCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    employee_id: DbId
    leave_type_id: DbId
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


class LeaveRequestApprove(BaseModel):
    model_config = ConfigDict(extra="forbid")

    step_order: StepOrder
    comment: str | None = Field(default=None, description="До 1000 знаков.")


class LeaveRequestReject(BaseModel):
    model_config = ConfigDict(extra="forbid")

    step_order: StepOrder
    comment: str = Field(description="Причина отклонения: не пустая, до 1000 знаков.")


class CurrentStep(BaseModel):
    step_order: int
    approver_role: ApproverRole


class LeaveRequestOut(BaseModel):
    """Заявка в ответе; собирает её только `requests/reading.read_requests`. Из шагов согласования
    отдаётся только текущий: форму истории решает `T-M3-20`."""

    id: int
    employee_id: int
    employee_name: str
    leave_type_code: str
    leave_type_name: str
    unit: Unit
    start_date: datetime.date
    end_date: datetime.date
    quantity: Decimal
    status: Status
    current_step: CurrentStep | None = Field(
        description="Шаг, который ждёт решения; null, если заявка не на согласовании."
    )
    basis: Basis | None
    worked_date: datetime.date | None
    trip_destination: str | None
    trip_purpose: str | None
    has_document: bool = Field(description="Номер подтверждающего документа указан.")
    document_number: str | None = Field(
        description=(
            "Номер документа. Виден сотруднику, HR-администратору и бухгалтеру (NFR-SEC-002); "
            "остальным null, даже если указан (has_document)."
        )
    )
    document_date_from: datetime.date | None = Field(
        description="Виден тем же, кому document_number."
    )
    document_date_to: datetime.date | None = Field(
        description="Виден тем же, кому document_number."
    )
    related_request_id: int | None
    related_kind: RelatedKind | None
    balance_overrun_confirmed: bool
    created_by_name: str
    created_at: datetime.datetime
    withdrawn_by_name: str | None
    withdrawn_at: datetime.datetime | None


class BalanceOverrunWarning(BaseModel):
    """Предупреждение, а не ошибка: подача проходит с `confirm_balance_overrun = true`."""

    code: Literal["balance_overrun"]
    message: str
    requested: Decimal
    available: Decimal
    unit: Unit


class TransferDeadlineWarning(BaseModel):
    """Предупреждение, а не ошибка: перенос проходит с `confirm_deadline_overrun = true`."""

    code: Literal["transfer_deadline"]
    message: str
    last_day: datetime.date
    requested_end: datetime.date


class LeaveSubmitConflict(BaseModel):
    """409 подачи: строка - отказ, объект - предупреждение, которое снимает подтверждение."""

    detail: str | BalanceOverrunWarning


class LeaveTransferConflict(BaseModel):
    """409 переноса: строка - отказ, объект - предупреждение, которое снимает подтверждение."""

    detail: str | TransferDeadlineWarning
