"""Strict Pydantic v2 schemas for Hold Court ledger requests and responses."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator, model_validator

from app.ledger.models import LedgerEventType


def _validate_non_empty_str(value: str, *, field_name: str) -> str:
    stripped = value.strip()
    if not stripped:
        raise ValueError(f"{field_name} must not be empty.")
    return stripped


def _validate_utc_datetime(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Timestamps must be timezone-aware UTC datetimes.")
    return value.astimezone(timezone.utc)


class EvidenceInput(BaseModel):
    """Either references an existing persisted evidence_id or provides new evidence to persist."""

    model_config = ConfigDict(extra="forbid")

    evidence_id: str | None = None
    source_type: str | None = None
    summary: str | None = None
    reference_uri: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_reference_or_payload(self) -> EvidenceInput:
        has_id = self.evidence_id is not None and bool(self.evidence_id.strip())
        has_new = (
            self.source_type is not None
            and bool(self.source_type.strip())
            and self.summary is not None
            and bool(self.summary.strip())
        )
        if not has_id and not has_new:
            raise ValueError(
                "EvidenceInput requires either a non-empty evidence_id or both source_type and summary."
            )
        if self.evidence_id is not None:
            self.evidence_id = _validate_non_empty_str(
                self.evidence_id, field_name="evidence_id"
            )
        if self.source_type is not None:
            self.source_type = _validate_non_empty_str(
                self.source_type, field_name="source_type"
            )
        if self.summary is not None:
            self.summary = _validate_non_empty_str(self.summary, field_name="summary")
        return self


class PolicyExceptionInput(BaseModel):
    """Explicitly authorized policy exception permitting an early release."""

    model_config = ConfigDict(extra="forbid")

    exception_code: str
    reason: str
    authorized_by: str

    @field_validator("exception_code", "reason", "authorized_by")
    @classmethod
    def check_non_empty(cls, v: str, info: Any) -> str:
        return _validate_non_empty_str(v, field_name=info.field_name)


class CreateApprovalRequest(BaseModel):
    """Request to persist a human approval record for a sale action."""

    model_config = ConfigDict(extra="forbid")

    sale_id: str
    action_type: LedgerEventType
    approved_by: str
    reason: str
    max_approved_amount: StrictInt | None = None
    occurred_at: datetime | None = None
    evidence: list[EvidenceInput] = Field(min_length=1)
    approval_id: str | None = None

    @field_validator("sale_id", "approved_by", "reason")
    @classmethod
    def check_non_empty(cls, v: str, info: Any) -> str:
        return _validate_non_empty_str(v, field_name=info.field_name)

    @field_validator("max_approved_amount")
    @classmethod
    def check_max_positive(cls, v: StrictInt | None) -> int | None:
        if v is not None and v <= 0:
            raise ValueError("max_approved_amount must be > 0 minor units.")
        return v

    @field_validator("occurred_at")
    @classmethod
    def check_utc(cls, v: datetime | None) -> datetime | None:
        return _validate_utc_datetime(v)


class RecordSaleRequest(BaseModel):
    """Request to record a synthetic sale and initial HELD event."""

    model_config = ConfigDict(extra="forbid")

    sale_id: str
    sale_amount: StrictInt
    currency: str = "INR"
    actor: str
    idempotency_key: str
    occurred_at: datetime | None = None
    evidence: list[EvidenceInput] = Field(min_length=1)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("sale_id", "currency", "actor", "idempotency_key")
    @classmethod
    def check_non_empty(cls, v: str, info: Any) -> str:
        return _validate_non_empty_str(v, field_name=info.field_name)

    @field_validator("occurred_at")
    @classmethod
    def check_utc(cls, v: datetime | None) -> datetime | None:
        return _validate_utc_datetime(v)


class ExtendHoldRequest(BaseModel):
    """Request to extend the protected hold window by appending HOLD_EXTENDED."""

    model_config = ConfigDict(extra="forbid")

    sale_id: str
    extension_days: StrictInt
    actor: str
    idempotency_key: str
    reason: str
    occurred_at: datetime | None = None
    previous_event_id: str | None = None
    evidence: list[EvidenceInput] = Field(min_length=1)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("sale_id", "actor", "idempotency_key", "reason")
    @classmethod
    def check_non_empty(cls, v: str, info: Any) -> str:
        return _validate_non_empty_str(v, field_name=info.field_name)

    @field_validator("extension_days")
    @classmethod
    def check_extension_days(cls, v: StrictInt) -> int:
        if v <= 0:
            raise ValueError("extension_days must be > 0.")
        return v

    @field_validator("occurred_at")
    @classmethod
    def check_utc(cls, v: datetime | None) -> datetime | None:
        return _validate_utc_datetime(v)


class ReleaseFundsRequest(BaseModel):
    """Request to emit RELEASED or PARTIAL_RELEASE for an eligible sale."""

    model_config = ConfigDict(extra="forbid")

    sale_id: str
    amount: StrictInt | None = None
    actor: str
    idempotency_key: str
    occurred_at: datetime | None = None
    previous_event_id: str | None = None
    approval_id: str | None = None
    policy_exception: PolicyExceptionInput | None = None
    evidence: list[EvidenceInput] = Field(min_length=1)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("sale_id", "actor", "idempotency_key")
    @classmethod
    def check_non_empty(cls, v: str, info: Any) -> str:
        return _validate_non_empty_str(v, field_name=info.field_name)

    @field_validator("occurred_at")
    @classmethod
    def check_utc(cls, v: datetime | None) -> datetime | None:
        return _validate_utc_datetime(v)


class RefundFundsRequest(BaseModel):
    """Request to record a compensating REFUNDED event against held sale funds."""

    model_config = ConfigDict(extra="forbid")

    sale_id: str
    amount: StrictInt
    actor: str
    idempotency_key: str
    reason: str
    occurred_at: datetime | None = None
    previous_event_id: str | None = None
    approval_id: str | None = None
    evidence: list[EvidenceInput] = Field(min_length=1)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("sale_id", "actor", "idempotency_key", "reason")
    @classmethod
    def check_non_empty(cls, v: str, info: Any) -> str:
        return _validate_non_empty_str(v, field_name=info.field_name)

    @field_validator("occurred_at")
    @classmethod
    def check_utc(cls, v: datetime | None) -> datetime | None:
        return _validate_utc_datetime(v)


class EscalateSaleRequest(BaseModel):
    """Request to record an ESCALATED event requiring subsequent human review."""

    model_config = ConfigDict(extra="forbid")

    sale_id: str
    actor: str
    idempotency_key: str
    reason: str
    occurred_at: datetime | None = None
    previous_event_id: str | None = None
    evidence: list[EvidenceInput] = Field(min_length=1)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("sale_id", "actor", "idempotency_key", "reason")
    @classmethod
    def check_non_empty(cls, v: str, info: Any) -> str:
        return _validate_non_empty_str(v, field_name=info.field_name)

    @field_validator("occurred_at")
    @classmethod
    def check_utc(cls, v: datetime | None) -> datetime | None:
        return _validate_utc_datetime(v)


class SplitBreakdown(BaseModel):
    """Integer-unit 90/10 revenue split breakdown."""

    sale_amount: StrictInt
    platform_fee: StrictInt
    creator_share: StrictInt
    currency: str


class EvidenceRecordResponse(BaseModel):
    """Serialized persisted evidence record."""

    evidence_id: str
    sale_id: str
    source_type: str
    summary: str
    reference_uri: str | None
    created_at: datetime


class ApprovalRecordResponse(BaseModel):
    """Serialized persisted human approval record."""

    approval_id: str
    sale_id: str
    action_type: LedgerEventType
    approved_by: str
    reason: str
    max_approved_amount: int | None
    created_at: datetime


class LedgerEventResponse(BaseModel):
    """Serialized append-only ledger event."""

    event_id: str
    sale_id: str
    event_type: LedgerEventType
    amount: int
    actor: str
    idempotency_key: str
    created_at: datetime
    previous_event_id: str | None
    approval_id: str | None
    evidence_ids: list[str]
    metadata: dict[str, Any]


class SaleLedgerSummary(BaseModel):
    """Deterministic state derived from a sale and its append-only event stream."""

    sale_id: str
    gross_amount: int
    platform_fee: int
    creator_share: int
    currency: str
    total_released: int
    total_refunded: int
    held_balance: int
    remaining_releasable: int
    is_escalated: bool
    created_at: datetime
    hold_until: datetime
    event_count: int
