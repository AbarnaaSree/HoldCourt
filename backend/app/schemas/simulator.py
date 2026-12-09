"""Strict Pydantic v2 schemas for the Hold Court synthetic transaction simulator."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator, model_validator

SUPPORTED_CURRENCIES = frozenset({"INR"})


class SimulationRunStatus(str, Enum):
    """Lifecycle status of a persisted simulation run."""

    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


class SimTransactionStatus(str, Enum):
    """Lifecycle status of a synthetic transaction."""

    PENDING_LEDGER = "PENDING_LEDGER"
    RECORDED = "RECORDED"
    FAILED_ATTEMPT = "FAILED_ATTEMPT"
    FAILED_LEDGER = "FAILED_LEDGER"


class SimRefundStatus(str, Enum):
    """Status of a simulated refund request relative to the M2 ledger."""

    REQUESTED = "REQUESTED"
    PENDING_APPROVAL = "PENDING_APPROVAL"
    REJECTED = "REJECTED"
    RECORDED = "RECORDED"


class ScenarioType(str, Enum):
    """All supported normal and suspicious synthetic scenario patterns."""

    NORMAL_SINGLE_PURCHASE = "NORMAL_SINGLE_PURCHASE"
    NORMAL_RETURNING_BUYER = "NORMAL_RETURNING_BUYER"
    NORMAL_SUCCESSFUL_DOWNLOAD = "NORMAL_SUCCESSFUL_DOWNLOAD"
    NORMAL_CREATOR_STEADY_SALES = "NORMAL_CREATOR_STEADY_SALES"
    NORMAL_LEGITIMATE_PARTIAL_REFUND = "NORMAL_LEGITIMATE_PARTIAL_REFUND"

    SUSPICIOUS_CARD_TESTING = "SUSPICIOUS_CARD_TESTING"
    SUSPICIOUS_VELOCITY_SPIKE = "SUSPICIOUS_VELOCITY_SPIKE"
    SUSPICIOUS_REFUND_ABUSE = "SUSPICIOUS_REFUND_ABUSE"
    SUSPICIOUS_DELIVERY_ANOMALY = "SUSPICIOUS_DELIVERY_ANOMALY"
    SUSPICIOUS_REPEATED_DOWNLOADS = "SUSPICIOUS_REPEATED_DOWNLOADS"
    SUSPICIOUS_SHARED_BUYER_SIGNALS = "SUSPICIOUS_SHARED_BUYER_SIGNALS"
    SUSPICIOUS_NEW_ACCOUNT_SPIKE = "SUSPICIOUS_NEW_ACCOUNT_SPIKE"
    SUSPICIOUS_UNUSUAL_AMOUNT = "SUSPICIOUS_UNUSUAL_AMOUNT"


class SuspiciousIntensity(str, Enum):
    """Configurable intensity controlling suspicious scenario share and burst size."""

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


def _validate_utc_datetime(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Timestamps must be timezone-aware UTC datetimes.")
    return value.astimezone(timezone.utc)


class SimulationConfig(BaseModel):
    """Validated configuration for a reproducible synthetic simulation run."""

    model_config = ConfigDict(extra="forbid")

    seed: StrictInt
    num_creators: StrictInt
    num_buyers: StrictInt
    products_per_creator: StrictInt
    num_transactions: StrictInt
    scenario_distribution: dict[ScenarioType, StrictInt] | None = None
    start_date: datetime
    end_date: datetime
    currency: str = "INR"
    min_amount_minor_units: StrictInt = 10_000
    max_amount_minor_units: StrictInt = 250_000
    suspicious_intensity: SuspiciousIntensity = SuspiciousIntensity.MEDIUM

    @field_validator(
        "num_creators",
        "num_buyers",
        "products_per_creator",
        "num_transactions",
        "min_amount_minor_units",
        "max_amount_minor_units",
    )
    @classmethod
    def check_strictly_positive(cls, value: StrictInt, info: Any) -> int:
        if value <= 0:
            raise ValueError(f"{info.field_name} must be strictly positive (> 0).")
        return value

    @field_validator("currency")
    @classmethod
    def check_currency(cls, value: str) -> str:
        normalized = value.strip().upper()
        if normalized not in SUPPORTED_CURRENCIES:
            raise ValueError(
                f"Unsupported currency '{value}'. Supported: {sorted(SUPPORTED_CURRENCIES)}."
            )
        return normalized

    @field_validator("start_date", "end_date")
    @classmethod
    def check_utc(cls, value: datetime) -> datetime:
        return _validate_utc_datetime(value)

    @model_validator(mode="after")
    def validate_cross_field_consistency(self) -> SimulationConfig:
        if self.end_date <= self.start_date:
            raise ValueError("end_date must be strictly after start_date.")
        if self.max_amount_minor_units < self.min_amount_minor_units:
            raise ValueError(
                "max_amount_minor_units must be >= min_amount_minor_units."
            )
        if self.scenario_distribution is not None:
            if not self.scenario_distribution:
                raise ValueError("scenario_distribution cannot be an empty mapping.")
            total = 0
            for scenario_type, count in self.scenario_distribution.items():
                if count < 0:
                    raise ValueError(
                        f"Count for scenario {scenario_type.value} must be >= 0."
                    )
                total += count
            if total == 0:
                raise ValueError(
                    "scenario_distribution must allocate at least 1 transaction."
                )
            if total > self.num_transactions:
                raise ValueError(
                    f"scenario_distribution total ({total}) exceeds num_transactions ({self.num_transactions})."
                )
        return self


class SimulationRunResponse(BaseModel):
    """Persisted simulation run metadata."""

    run_id: str
    seed: int
    status: SimulationRunStatus
    config: dict[str, Any]
    error_message: str | None
    created_at: datetime
    completed_at: datetime | None


class SimScenarioResponse(BaseModel):
    """Persisted synthetic scenario details and observable signals."""

    scenario_id: str
    run_id: str
    logical_id: str
    scenario_type: ScenarioType
    is_suspicious_pattern: bool
    description: str
    config: dict[str, Any]
    expected_signals: list[str]
    transaction_ids: list[str]
    seed: int
    created_at: datetime


class SimTransactionResponse(BaseModel):
    """Persisted synthetic transaction record."""

    transaction_id: str
    run_id: str
    logical_id: str
    buyer_id: str
    creator_id: str
    product_id: str
    scenario_id: str
    gross_amount: int
    currency: str
    occurred_at: datetime
    status: SimTransactionStatus
    idempotency_key: str
    ledger_sale_id: str | None
    ledger_event_id: str | None
    metadata: dict[str, Any]


class SimDeliveryEventResponse(BaseModel):
    """Persisted synthetic delivery event."""

    delivery_event_id: str
    run_id: str
    logical_id: str
    transaction_id: str
    event_type: str
    occurred_at: datetime
    delivery_status: str
    download_count: int
    synthetic_ip: str
    device_id: str
    metadata: dict[str, Any]


class SimRefundRecordResponse(BaseModel):
    """Persisted simulated refund request record."""

    refund_record_id: str
    run_id: str
    logical_id: str
    transaction_id: str
    scenario_id: str
    refund_amount: int
    reason: str
    occurred_at: datetime
    status: SimRefundStatus
    ledger_event_id: str | None
    metadata: dict[str, Any]


class SimulationSummary(BaseModel):
    """Aggregate summary of a simulation run and its M2 ledger linkage."""

    run_id: str
    seed: int
    status: SimulationRunStatus
    num_creators: int
    num_buyers: int
    num_products: int
    num_scenarios: int
    total_transaction_attempts: int
    successful_purchases: int
    failed_attempts: int
    ledger_recorded_sales: int
    num_delivery_events: int
    pending_refund_requests: int
    rejected_refund_requests: int
    recorded_refunds: int
    refund_requests_by_status: dict[str, int]
    scenario_distribution: dict[str, int]
    created_at: datetime
    completed_at: datetime | None
