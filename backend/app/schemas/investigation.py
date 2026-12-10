"""Strict Pydantic v2 schemas for the Hold Court Autonomous Investigation Engine (M5)."""

from __future__ import annotations

import re
from datetime import datetime
from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, field_validator

_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,95}$")


def _validate_non_empty(value: str, *, field_name: str, max_len: int | None = None) -> str:
    stripped = value.strip()
    if not stripped:
        raise ValueError(f"{field_name} must not be empty.")
    if max_len is not None and len(stripped) > max_len:
        raise ValueError(f"{field_name} must be <= {max_len} characters.")
    return stripped


def _validate_identifier(value: str, *, field_name: str) -> str:
    stripped = _validate_non_empty(value, field_name=field_name, max_len=96)
    if not _ID_PATTERN.match(stripped):
        raise ValueError(f"{field_name} '{stripped}' contains unsupported characters.")
    return stripped


class InvestigationStatus(str, Enum):
    """Lifecycle status of an autonomous transaction investigation."""

    PENDING = "PENDING"
    RUNNING = "RUNNING"
    AWAITING_RECOVERY = "AWAITING_RECOVERY"
    COMPLETED = "COMPLETED"
    INDETERMINATE = "INDETERMINATE"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


TERMINAL_INVESTIGATION_STATUSES: frozenset[InvestigationStatus] = frozenset(
    {
        InvestigationStatus.COMPLETED,
        InvestigationStatus.INDETERMINATE,
        InvestigationStatus.FAILED,
        InvestigationStatus.CANCELLED,
    }
)


class StepStatus(str, Enum):
    """Lifecycle status of an investigation step."""

    PENDING = "PENDING"
    RUNNING = "RUNNING"
    AWAITING_RECOVERY = "AWAITING_RECOVERY"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    SKIPPED = "SKIPPED"


TERMINAL_STEP_STATUSES: frozenset[StepStatus] = frozenset(
    {
        StepStatus.SUCCEEDED,
        StepStatus.FAILED,
        StepStatus.SKIPPED,
    }
)


class AttemptStatus(str, Enum):
    """Strictly enforced lifecycle status of an investigation_step_attempts row."""

    PLANNED = "PLANNED"
    DISPATCHED = "DISPATCHED"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    UNRESOLVED_ORPHANED = "UNRESOLVED_ORPHANED"


TERMINAL_ATTEMPT_STATUSES: frozenset[AttemptStatus] = frozenset(
    {
        AttemptStatus.SUCCEEDED,
        AttemptStatus.FAILED,
        AttemptStatus.UNRESOLVED_ORPHANED,
    }
)


class RecoveryDisposition(str, Enum):
    """Recorded disposition during step reconciliation and crash recovery."""

    DEFERRED_UNRESOLVED_EXECUTION = "DEFERRED_UNRESOLVED_EXECUTION"
    RECONCILED_M4_SUCCEEDED = "RECONCILED_M4_SUCCEEDED"
    RECONCILED_M4_TERMINAL_FAILURE = "RECONCILED_M4_TERMINAL_FAILURE"
    REUSED_PLANNED_ATTEMPT = "REUSED_PLANNED_ATTEMPT"
    RECONCILED_PLANNED_M4_EXISTS = "RECONCILED_PLANNED_M4_EXISTS"
    SUPERSEDED_VERIFIED_DEAD_RUNTIME = "SUPERSEDED_VERIFIED_DEAD_RUNTIME"
    ATTEMPT_RETRY_LIMIT_EXCEEDED = "ATTEMPT_RETRY_LIMIT_EXCEEDED"


class FindingSeverity(str, Enum):
    """Severity of an observable investigation finding (never a fraud verdict)."""

    INFO = "INFO"
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"
    CRITICAL = "CRITICAL"


class RiskBand(str, Enum):
    """Deterministic integer-scored investigation risk band (not fraud probability)."""

    MINIMAL = "MINIMAL"
    LOW = "LOW"
    MODERATE = "MODERATE"
    ELEVATED = "ELEVATED"
    HIGH = "HIGH"
    INDETERMINATE = "INDETERMINATE"


class RecommendedAction(str, Enum):
    """Non-executing advisory action proposed by deterministic investigation scoring."""

    NO_ACTION_MONITOR = "NO_ACTION_MONITOR"
    STANDARD_HOLD_REVIEW = "STANDARD_HOLD_REVIEW"
    EXTEND_HOLD_RECOMMENDED = "EXTEND_HOLD_RECOMMENDED"
    HUMAN_ESCALATION_RECOMMENDED = "HUMAN_ESCALATION_RECOMMENDED"
    MANUAL_REVIEW_INDETERMINATE = "MANUAL_REVIEW_INDETERMINATE"


class BaselineCoverage(str, Enum):
    """Coverage indicator for deterministic comparable-product baseline sampling."""

    COMPLETE = "COMPLETE"
    INCOMPLETE = "INCOMPLETE"


class EvidenceVerificationStatus(str, Enum):
    """Result of provenance verification against persisted M2/M3 records."""

    VERIFIED = "VERIFIED"
    MISSING = "MISSING"
    RUN_MISMATCH = "RUN_MISMATCH"
    INTEGRITY_MISMATCH = "INTEGRITY_MISMATCH"


class QueryCoverageMetadata(BaseModel):
    """Explicit bounded query coverage metadata for deterministic inspection."""

    model_config = ConfigDict(extra="forbid")

    records_examined: StrictInt
    total_available: StrictInt
    query_limit: StrictInt
    truncated: StrictBool


class BaselineSamplingMetadata(BaseModel):
    """Explicit coverage and truncation disclosure for comparable-product sampling."""

    model_config = ConfigDict(extra="forbid")

    baseline_sample_size: StrictInt
    baseline_query_limit: StrictInt
    baseline_total_comparable_count: StrictInt
    baseline_truncated: StrictBool
    baseline_coverage: BaselineCoverage
    baseline_ordering: str
    baseline_scope: str
    confidence_penalty_applied: StrictInt
    confidence_adjustment_reason: str | None = None


class EvidenceRefSchema(BaseModel):
    """Canonical reference to a persisted M2 or M3 source record."""

    model_config = ConfigDict(extra="forbid")

    source_table: str
    source_record_id: str

    @field_validator("source_table", "source_record_id")
    @classmethod
    def check_non_empty(cls, value: str, info: Any) -> str:
        return _validate_non_empty(value, field_name=info.field_name, max_len=96)


class EvidenceItemSchema(BaseModel):
    """Verified or verifiable supporting evidence snapshot returned by a handler."""

    model_config = ConfigDict(extra="forbid")

    source_table: str
    source_record_id: str
    summary: str
    attributes: dict[str, Any] = Field(default_factory=dict)

    @field_validator("source_table", "source_record_id")
    @classmethod
    def check_ids(cls, value: str, info: Any) -> str:
        return _validate_non_empty(value, field_name=info.field_name, max_len=96)

    @field_validator("summary")
    @classmethod
    def check_summary(cls, value: str) -> str:
        return _validate_non_empty(value, field_name="summary", max_len=500)


class FindingCandidateSchema(BaseModel):
    """Deterministic observable finding emitted by an M5 capability handler."""

    model_config = ConfigDict(extra="forbid")

    finding_code: str
    category: str
    severity: FindingSeverity
    is_benign_signal: StrictBool = False
    score_contribution: StrictInt
    confidence_score: StrictInt
    subject_identifiers: dict[str, str]
    evidence_refs: list[EvidenceRefSchema] = Field(min_length=1)
    metrics: dict[str, Any] = Field(default_factory=dict)
    summary: str

    @field_validator("finding_code", "category")
    @classmethod
    def check_codes(cls, value: str, info: Any) -> str:
        return _validate_non_empty(value, field_name=info.field_name, max_len=64)

    @field_validator("confidence_score")
    @classmethod
    def check_confidence(cls, value: StrictInt) -> int:
        if value < 0 or value > 100:
            raise ValueError("confidence_score must be between 0 and 100.")
        return value

    @field_validator("summary")
    @classmethod
    def check_finding_summary(cls, value: str) -> str:
        return _validate_non_empty(value, field_name="summary", max_len=1000)


class StartInvestigationRequest(BaseModel):
    """Request to launch or resume an autonomous investigation for one synthetic transaction."""

    model_config = ConfigDict(extra="forbid")

    run_id: str
    transaction_id: str
    correlation_id: str | None = None
    idempotency_key: str | None = None
    query_limit: StrictInt = 200
    max_step_attempts: StrictInt = 3
    lease_ttl_seconds: StrictInt = 60

    @field_validator("run_id", "transaction_id")
    @classmethod
    def check_ids(cls, value: str, info: Any) -> str:
        return _validate_identifier(value, field_name=info.field_name)

    @field_validator("correlation_id")
    @classmethod
    def check_corr(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _validate_non_empty(value, field_name="correlation_id", max_len=128)

    @field_validator("idempotency_key")
    @classmethod
    def check_idem(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _validate_non_empty(value, field_name="idempotency_key", max_len=160)

    @field_validator("query_limit")
    @classmethod
    def check_query_limit(cls, value: StrictInt) -> int:
        if value < 1 or value > 500:
            raise ValueError("query_limit must be between 1 and 500.")
        return value

    @field_validator("max_step_attempts")
    @classmethod
    def check_max_attempts(cls, value: StrictInt) -> int:
        if value < 1 or value > 10:
            raise ValueError("max_step_attempts must be between 1 and 10.")
        return value

    @field_validator("lease_ttl_seconds")
    @classmethod
    def check_lease_ttl(cls, value: StrictInt) -> int:
        if value < 1 or value > 600:
            raise ValueError("lease_ttl_seconds must be between 1 and 600.")
        return value


class ScoreBreakdownSchema(BaseModel):
    """Transparent integer-only risk & confidence calculation breakdown."""

    model_config = ConfigDict(extra="forbid")

    raw_risk_points: StrictInt
    capped_category_points: dict[str, StrictInt]
    category_caps: dict[str, StrictInt]
    duplicate_suppressed_points: StrictInt
    benign_deduction_points: StrictInt
    final_risk_score: StrictInt
    base_confidence_score: StrictInt
    confidence_penalties: dict[str, StrictInt]
    final_confidence_score: StrictInt
    is_indeterminate: StrictBool
    indeterminate_reasons: list[str]
    risk_band: RiskBand
    recommended_action: RecommendedAction
    interpretation_notice: str


class InvestigationResponse(BaseModel):
    """Persisted investigation header state."""

    investigation_id: str
    run_id: str
    subject_transaction_id: str
    subject_creator_id: str
    subject_buyer_id: str
    subject_sale_id: str | None
    status: InvestigationStatus
    correlation_id: str
    idempotency_key: str | None
    request_fingerprint: str | None
    caller_principal_id: str
    created_by_runtime_instance_id: str
    max_step_attempts: int
    query_limit: int
    error_code: str | None
    error_message: str | None
    created_at: datetime
    started_at: datetime | None
    completed_at: datetime | None
    updated_at: datetime


class InvestigationStepResponse(BaseModel):
    """Persisted investigation workflow step state."""

    step_id: str
    investigation_id: str
    step_order: int
    step_name: str
    agent_id: str
    capability_id: str
    capability_version: str | None
    status: StepStatus
    lease_owner: str | None
    lease_token: str | None
    lease_expires_at: datetime | None
    fencing_token: int
    attempt_count: int
    winning_attempt_id: str | None
    winning_execution_id: str | None
    output_payload: dict[str, Any] | None
    error_code: str | None
    error_message: str | None
    created_at: datetime
    updated_at: datetime
    completed_at: datetime | None


class InvestigationStepAttemptResponse(BaseModel):
    """Persisted investigation step attempt with immutable snapshot & write-once dispatch/execution IDs."""

    attempt_id: str
    investigation_id: str
    step_id: str
    attempt_number: int
    idempotency_key: str
    input_fingerprint: str
    normalized_input: dict[str, Any]
    resolved_agent_id: str
    resolved_capability_id: str
    resolved_capability_version: str
    caller_principal_id: str
    fencing_token: int
    created_by_runtime_instance_id: str
    dispatch_worker_instance_id: str | None
    m4_execution_id: str | None
    status: AttemptStatus
    dispatched_at: datetime | None
    completed_at: datetime | None
    error_code: str | None
    error_message: str | None
    created_at: datetime


class InvestigationRecoveryEventResponse(BaseModel):
    """Immutable append-only recovery/reconciliation decision record."""

    recovery_event_id: str
    investigation_id: str
    step_id: str
    attempt_id: str
    attempt_number: int
    m4_execution_id: str | None
    observed_m4_status: str | None
    observed_m4_started_at: datetime | None
    prior_lease_token: str | None
    recovery_runtime_instance_id: str
    disposition: RecoveryDisposition
    reason: str
    recorded_at: datetime


class InvestigationEvidenceResponse(BaseModel):
    """Verified persisted evidence snapshot scoped to an investigation."""

    evidence_id: str
    investigation_id: str
    evidence_key: str
    evidence_fingerprint: str
    source_table: str
    source_record_id: str
    run_id: str
    verification_status: EvidenceVerificationStatus
    summary: str
    payload_snapshot: dict[str, Any]
    created_at: datetime


class InvestigationFindingResponse(BaseModel):
    """Deduplicated observable investigation finding."""

    finding_id: str
    investigation_id: str
    capability_id: str
    finding_code: str
    category: str
    severity: FindingSeverity
    is_benign_signal: bool
    score_contribution: int
    confidence_score: int
    finding_fingerprint: str
    subject_identifiers: dict[str, str]
    evidence_identifiers: list[str]
    metrics: dict[str, Any]
    summary: str
    first_step_id: str
    first_execution_id: str | None
    created_at: datetime


class FindingExecutionLinkResponse(BaseModel):
    """Provenance link mapping a deduplicated finding to each observing M4 execution."""

    link_id: str
    investigation_id: str
    finding_id: str
    step_id: str
    attempt_id: str
    m4_execution_id: str
    recorded_at: datetime


class InvestigationReportResponse(BaseModel):
    """Persisted, immutable investigation assessment report."""

    report_id: str
    investigation_id: str
    risk_score: int
    confidence_score: int
    risk_band: RiskBand
    recommended_action: RecommendedAction
    is_indeterminate: bool
    indeterminate_reasons: list[str]
    score_breakdown: ScoreBreakdownSchema
    baseline_coverage_summary: dict[str, Any]
    finding_count: int
    verified_evidence_count: int
    summary: str
    report_payload: dict[str, Any]
    created_at: datetime


class InvestigationDetailResponse(BaseModel):
    """Complete read model of an investigation, steps, attempts, findings, evidence, and report."""

    investigation: InvestigationResponse
    steps: list[InvestigationStepResponse]
    attempts: list[InvestigationStepAttemptResponse]
    recovery_events: list[InvestigationRecoveryEventResponse]
    evidence: list[InvestigationEvidenceResponse]
    findings: list[InvestigationFindingResponse]
    finding_links: list[FindingExecutionLinkResponse]
    report: InvestigationReportResponse | None
