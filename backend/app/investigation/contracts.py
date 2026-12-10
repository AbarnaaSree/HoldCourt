"""Versioned capability contracts and strict M4-allowlisted schemas for M5 investigation capabilities."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, field_validator

from app.schemas.investigation import (
    BaselineSamplingMetadata,
    EvidenceItemSchema,
    EvidenceRefSchema,
    FindingCandidateSchema,
    QueryCoverageMetadata,
)
from app.schemas.registry import Permission

INVESTIGATION_CAPABILITY_VERSION = "1.0.0"

INVESTIGATION_AGENT_ID = "holdcourt-investigation-agent"
INVESTIGATION_AGENT_VERSION = "1.0.0"


# --- Strict Pydantic v2 Input / Output Models for the 7 Capabilities ---


class TransactionAnalysisInput(BaseModel):
    """Common bounded input payload for M5 transaction signal analysis capabilities."""

    model_config = ConfigDict(extra="forbid")

    run_id: str
    transaction_id: str
    query_limit: StrictInt = 200

    @field_validator("run_id", "transaction_id")
    @classmethod
    def check_non_empty(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped or len(stripped) > 96:
            raise ValueError("Identifier must be 1..96 characters.")
        return stripped

    @field_validator("query_limit")
    @classmethod
    def check_limit(cls, value: StrictInt) -> int:
        if value < 1 or value > 500:
            raise ValueError("query_limit must be between 1 and 500.")
        return value


class EvidenceSummarizationInput(BaseModel):
    """Input payload for deterministic cross-source evidence verification and summarization."""

    model_config = ConfigDict(extra="forbid")

    run_id: str
    transaction_id: str
    query_limit: StrictInt = 200
    collected_evidence_refs: list[EvidenceRefSchema] = Field(default_factory=list)
    collected_findings_count: StrictInt = 0

    @field_validator("run_id", "transaction_id")
    @classmethod
    def check_non_empty(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped or len(stripped) > 96:
            raise ValueError("Identifier must be 1..96 characters.")
        return stripped

    @field_validator("query_limit")
    @classmethod
    def check_limit(cls, value: StrictInt) -> int:
        if value < 1 or value > 500:
            raise ValueError("query_limit must be between 1 and 500.")
        return value

    @field_validator("collected_findings_count")
    @classmethod
    def check_count(cls, value: StrictInt) -> int:
        if value < 0:
            raise ValueError("collected_findings_count must be >= 0.")
        return value


class RiskAssessmentInput(BaseModel):
    """Input payload for deterministic integer-only risk & confidence scoring."""

    model_config = ConfigDict(extra="forbid")

    run_id: str
    transaction_id: str
    findings: list[FindingCandidateSchema] = Field(default_factory=list)
    verified_evidence_count: StrictInt = 0
    missing_evidence_count: StrictInt = 0
    baseline_sampling: BaselineSamplingMetadata | None = None
    any_query_truncated: StrictBool = False
    upstream_failed_steps: StrictInt = 0

    @field_validator("run_id", "transaction_id")
    @classmethod
    def check_non_empty(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped or len(stripped) > 96:
            raise ValueError("Identifier must be 1..96 characters.")
        return stripped

    @field_validator(
        "verified_evidence_count", "missing_evidence_count", "upstream_failed_steps"
    )
    @classmethod
    def check_non_neg(cls, value: StrictInt) -> int:
        if value < 0:
            raise ValueError("Count fields must be >= 0.")
        return value


class BuyerVelocityAnalysisOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str
    transaction_id: str
    buyer_id: str
    buyer_account_age_minutes: StrictInt
    total_buyer_attempts: StrictInt
    failed_buyer_attempts: StrictInt
    attempts_in_window: StrictInt
    failed_in_window: StrictInt
    coverage: QueryCoverageMetadata
    findings: list[FindingCandidateSchema]
    evidence_items: list[EvidenceItemSchema]
    summary: str


class DeliveryEvidenceAnalysisOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str
    transaction_id: str
    transaction_status: str
    delivery_event_count: StrictInt
    total_download_count: StrictInt
    max_single_event_downloads: StrictInt
    has_completed_delivery: StrictBool
    coverage: QueryCoverageMetadata
    findings: list[FindingCandidateSchema]
    evidence_items: list[EvidenceItemSchema]
    summary: str


class RefundHistoryAnalysisOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str
    transaction_id: str
    buyer_id: str
    ledger_sale_id: str | None
    subject_refund_count: StrictInt
    subject_refund_total_minor_units: StrictInt
    buyer_refund_count: StrictInt
    buyer_recorded_purchase_count: StrictInt
    buyer_refund_ratio_bps: StrictInt
    ledger_escalated: StrictBool
    ledger_approval_count: StrictInt
    coverage: QueryCoverageMetadata
    findings: list[FindingCandidateSchema]
    evidence_items: list[EvidenceItemSchema]
    summary: str


class TransactionPatternAnalysisOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str
    transaction_id: str
    creator_id: str
    product_id: str
    gross_amount_minor_units: StrictInt
    currency: str
    creator_txns_in_window: StrictInt
    creator_distinct_buyers: StrictInt
    baseline_median_minor_units: StrictInt
    baseline_p75_minor_units: StrictInt
    price_ratio_bps: StrictInt
    baseline_sampling: BaselineSamplingMetadata
    coverage: QueryCoverageMetadata
    findings: list[FindingCandidateSchema]
    evidence_items: list[EvidenceItemSchema]
    summary: str


class EntityRelationshipAnalysisOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str
    transaction_id: str
    buyer_id: str
    observed_device_ids: list[str]
    observed_synthetic_ips: list[str]
    shared_device_buyer_count: StrictInt
    shared_ip_buyer_count: StrictInt
    shared_buyer_ids: list[str]
    coverage: QueryCoverageMetadata
    findings: list[FindingCandidateSchema]
    evidence_items: list[EvidenceItemSchema]
    summary: str


class EvidenceSummarizationOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str
    transaction_id: str
    verified_count: StrictInt
    missing_count: StrictInt
    run_mismatch_count: StrictInt
    ledger_linked: StrictBool
    ledger_sale_id: str | None
    ledger_event_count: StrictInt
    ledger_approval_count: StrictInt
    verified_evidence_keys: list[str]
    findings: list[FindingCandidateSchema]
    evidence_items: list[EvidenceItemSchema]
    summary: str


class RiskAssessmentOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str
    transaction_id: str
    risk_score: StrictInt
    confidence_score: StrictInt
    risk_band: str
    recommended_action: str
    is_indeterminate: StrictBool
    indeterminate_reasons: list[str]
    raw_risk_points: StrictInt
    capped_category_points: dict[str, StrictInt]
    category_caps: dict[str, StrictInt]
    duplicate_suppressed_points: StrictInt
    benign_deduction_points: StrictInt
    base_confidence_score: StrictInt
    confidence_penalties: dict[str, StrictInt]
    baseline_coverage_summary: dict[str, Any]
    interpretation_notice: str
    summary: str


# --- Shared M4-Allowlist JSON Schema Fragments ---

_EVIDENCE_REF_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "source_table": {"type": "string", "minLength": 1, "maxLength": 96},
        "source_record_id": {"type": "string", "minLength": 1, "maxLength": 96},
    },
    "required": ["source_table", "source_record_id"],
    "additionalProperties": False,
}

_EVIDENCE_ITEM_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "source_table": {"type": "string", "minLength": 1, "maxLength": 96},
        "source_record_id": {"type": "string", "minLength": 1, "maxLength": 96},
        "summary": {"type": "string", "minLength": 1, "maxLength": 500},
        "attributes": {"type": "object", "additionalProperties": True},
    },
    "required": ["source_table", "source_record_id", "summary", "attributes"],
    "additionalProperties": False,
}

_FINDING_CANDIDATE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "finding_code": {"type": "string", "minLength": 1, "maxLength": 64},
        "category": {"type": "string", "minLength": 1, "maxLength": 64},
        "severity": {
            "type": "string",
            "enum": ["INFO", "LOW", "MEDIUM", "HIGH", "CRITICAL"],
        },
        "is_benign_signal": {"type": "boolean"},
        "score_contribution": {"type": "integer"},
        "confidence_score": {"type": "integer", "minimum": 0, "maximum": 100},
        "subject_identifiers": {"type": "object", "additionalProperties": True},
        "evidence_refs": {"type": "array", "items": _EVIDENCE_REF_SCHEMA, "minItems": 1},
        "metrics": {"type": "object", "additionalProperties": True},
        "summary": {"type": "string", "minLength": 1, "maxLength": 1000},
    },
    "required": [
        "finding_code",
        "category",
        "severity",
        "is_benign_signal",
        "score_contribution",
        "confidence_score",
        "subject_identifiers",
        "evidence_refs",
        "metrics",
        "summary",
    ],
    "additionalProperties": False,
}

_QUERY_COVERAGE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "records_examined": {"type": "integer", "minimum": 0},
        "total_available": {"type": "integer", "minimum": 0},
        "query_limit": {"type": "integer", "minimum": 1, "maximum": 500},
        "truncated": {"type": "boolean"},
    },
    "required": ["records_examined", "total_available", "query_limit", "truncated"],
    "additionalProperties": False,
}

_BASELINE_SAMPLING_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "baseline_sample_size": {"type": "integer", "minimum": 0},
        "baseline_query_limit": {"type": "integer", "minimum": 1, "maximum": 500},
        "baseline_total_comparable_count": {"type": "integer", "minimum": 0},
        "baseline_truncated": {"type": "boolean"},
        "baseline_coverage": {"type": "string", "enum": ["COMPLETE", "INCOMPLETE"]},
        "baseline_ordering": {"type": "string", "minLength": 1},
        "baseline_scope": {"type": "string", "minLength": 1},
        "confidence_penalty_applied": {"type": "integer", "minimum": 0},
        "confidence_adjustment_reason": {
            "anyOf": [{"type": "string"}, {"type": "null"}]
        },
    },
    "required": [
        "baseline_sample_size",
        "baseline_query_limit",
        "baseline_total_comparable_count",
        "baseline_truncated",
        "baseline_coverage",
        "baseline_ordering",
        "baseline_scope",
        "confidence_penalty_applied",
        "confidence_adjustment_reason",
    ],
    "additionalProperties": False,
}

_TRANSACTION_ANALYSIS_INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "run_id": {"type": "string", "minLength": 1, "maxLength": 96},
        "transaction_id": {"type": "string", "minLength": 1, "maxLength": 96},
        "query_limit": {"type": "integer", "minimum": 1, "maximum": 500, "default": 200},
    },
    "required": ["run_id", "transaction_id"],
    "additionalProperties": False,
}

_EVIDENCE_SUMMARIZATION_INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "run_id": {"type": "string", "minLength": 1, "maxLength": 96},
        "transaction_id": {"type": "string", "minLength": 1, "maxLength": 96},
        "query_limit": {"type": "integer", "minimum": 1, "maximum": 500, "default": 200},
        "collected_evidence_refs": {
            "type": "array",
            "items": _EVIDENCE_REF_SCHEMA,
            "default": [],
        },
        "collected_findings_count": {"type": "integer", "minimum": 0, "default": 0},
    },
    "required": ["run_id", "transaction_id"],
    "additionalProperties": False,
}

_RISK_ASSESSMENT_INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "run_id": {"type": "string", "minLength": 1, "maxLength": 96},
        "transaction_id": {"type": "string", "minLength": 1, "maxLength": 96},
        "findings": {
            "type": "array",
            "items": _FINDING_CANDIDATE_SCHEMA,
            "default": [],
        },
        "verified_evidence_count": {"type": "integer", "minimum": 0, "default": 0},
        "missing_evidence_count": {"type": "integer", "minimum": 0, "default": 0},
        "baseline_sampling": {
            "anyOf": [_BASELINE_SAMPLING_SCHEMA, {"type": "null"}],
            "default": None,
        },
        "any_query_truncated": {"type": "boolean", "default": False},
        "upstream_failed_steps": {"type": "integer", "minimum": 0, "default": 0},
    },
    "required": ["run_id", "transaction_id"],
    "additionalProperties": False,
}


@dataclass(frozen=True, slots=True)
class InvestigationCapabilitySpec:
    """Declarative specification for registering an M5 investigation capability in M4."""

    step_order: int
    step_name: str
    capability_id: str
    version: str
    name: str
    description: str
    required_permissions: tuple[Permission, ...]
    timeout_seconds: int
    input_schema: dict[str, Any]
    output_schema: dict[str, Any]


INVESTIGATION_CAPABILITY_SPECS: tuple[InvestigationCapabilitySpec, ...] = (
    InvestigationCapabilitySpec(
        step_order=1,
        step_name="buyer_velocity_analysis",
        capability_id="buyer_velocity_analysis",
        version=INVESTIGATION_CAPABILITY_VERSION,
        name="Buyer Velocity Analysis",
        description="Analyzes buyer purchase velocity, declined attempt bursts, and post-signup timing.",
        required_permissions=(
            Permission.READ_TRANSACTION,
            Permission.READ_BUYER_HISTORY,
        ),
        timeout_seconds=15,
        input_schema=_TRANSACTION_ANALYSIS_INPUT_SCHEMA,
        output_schema={
            "type": "object",
            "properties": {
                "run_id": {"type": "string"},
                "transaction_id": {"type": "string"},
                "buyer_id": {"type": "string"},
                "buyer_account_age_minutes": {"type": "integer", "minimum": 0},
                "total_buyer_attempts": {"type": "integer", "minimum": 0},
                "failed_buyer_attempts": {"type": "integer", "minimum": 0},
                "attempts_in_window": {"type": "integer", "minimum": 0},
                "failed_in_window": {"type": "integer", "minimum": 0},
                "coverage": _QUERY_COVERAGE_SCHEMA,
                "findings": {"type": "array", "items": _FINDING_CANDIDATE_SCHEMA},
                "evidence_items": {"type": "array", "items": _EVIDENCE_ITEM_SCHEMA},
                "summary": {"type": "string"},
            },
            "required": [
                "run_id",
                "transaction_id",
                "buyer_id",
                "buyer_account_age_minutes",
                "total_buyer_attempts",
                "failed_buyer_attempts",
                "attempts_in_window",
                "failed_in_window",
                "coverage",
                "findings",
                "evidence_items",
                "summary",
            ],
            "additionalProperties": False,
        },
    ),
    InvestigationCapabilitySpec(
        step_order=2,
        step_name="delivery_evidence_analysis",
        capability_id="delivery_evidence_analysis",
        version=INVESTIGATION_CAPABILITY_VERSION,
        name="Delivery Evidence Analysis",
        description="Inspects digital delivery events, download counts, and missing fulfillment signals.",
        required_permissions=(
            Permission.READ_TRANSACTION,
            Permission.READ_EVIDENCE,
            Permission.ANALYZE_DELIVERY,
        ),
        timeout_seconds=15,
        input_schema=_TRANSACTION_ANALYSIS_INPUT_SCHEMA,
        output_schema={
            "type": "object",
            "properties": {
                "run_id": {"type": "string"},
                "transaction_id": {"type": "string"},
                "transaction_status": {"type": "string"},
                "delivery_event_count": {"type": "integer", "minimum": 0},
                "total_download_count": {"type": "integer", "minimum": 0},
                "max_single_event_downloads": {"type": "integer", "minimum": 0},
                "has_completed_delivery": {"type": "boolean"},
                "coverage": _QUERY_COVERAGE_SCHEMA,
                "findings": {"type": "array", "items": _FINDING_CANDIDATE_SCHEMA},
                "evidence_items": {"type": "array", "items": _EVIDENCE_ITEM_SCHEMA},
                "summary": {"type": "string"},
            },
            "required": [
                "run_id",
                "transaction_id",
                "transaction_status",
                "delivery_event_count",
                "total_download_count",
                "max_single_event_downloads",
                "has_completed_delivery",
                "coverage",
                "findings",
                "evidence_items",
                "summary",
            ],
            "additionalProperties": False,
        },
    ),
    InvestigationCapabilitySpec(
        step_order=3,
        step_name="refund_history_analysis",
        capability_id="refund_history_analysis",
        version=INVESTIGATION_CAPABILITY_VERSION,
        name="Refund History Analysis",
        description="Evaluates refund frequency, refund-to-purchase ratios, and M2 ledger refund/escalation posture.",
        required_permissions=(
            Permission.READ_TRANSACTION,
            Permission.READ_EVIDENCE,
            Permission.READ_BUYER_HISTORY,
            Permission.ANALYZE_REFUNDS,
        ),
        timeout_seconds=15,
        input_schema=_TRANSACTION_ANALYSIS_INPUT_SCHEMA,
        output_schema={
            "type": "object",
            "properties": {
                "run_id": {"type": "string"},
                "transaction_id": {"type": "string"},
                "buyer_id": {"type": "string"},
                "ledger_sale_id": {"anyOf": [{"type": "string"}, {"type": "null"}]},
                "subject_refund_count": {"type": "integer", "minimum": 0},
                "subject_refund_total_minor_units": {"type": "integer", "minimum": 0},
                "buyer_refund_count": {"type": "integer", "minimum": 0},
                "buyer_recorded_purchase_count": {"type": "integer", "minimum": 0},
                "buyer_refund_ratio_bps": {"type": "integer", "minimum": 0},
                "ledger_escalated": {"type": "boolean"},
                "ledger_approval_count": {"type": "integer", "minimum": 0},
                "coverage": _QUERY_COVERAGE_SCHEMA,
                "findings": {"type": "array", "items": _FINDING_CANDIDATE_SCHEMA},
                "evidence_items": {"type": "array", "items": _EVIDENCE_ITEM_SCHEMA},
                "summary": {"type": "string"},
            },
            "required": [
                "run_id",
                "transaction_id",
                "buyer_id",
                "ledger_sale_id",
                "subject_refund_count",
                "subject_refund_total_minor_units",
                "buyer_refund_count",
                "buyer_recorded_purchase_count",
                "buyer_refund_ratio_bps",
                "ledger_escalated",
                "ledger_approval_count",
                "coverage",
                "findings",
                "evidence_items",
                "summary",
            ],
            "additionalProperties": False,
        },
    ),
    InvestigationCapabilitySpec(
        step_order=4,
        step_name="transaction_pattern_analysis",
        capability_id="transaction_pattern_analysis",
        version=INVESTIGATION_CAPABILITY_VERSION,
        name="Transaction Pattern Analysis",
        description="Detects creator transaction bursts and amount outliers via deterministic bounded product baselines.",
        required_permissions=(
            Permission.READ_TRANSACTION,
            Permission.READ_CREATOR_HISTORY,
        ),
        timeout_seconds=15,
        input_schema=_TRANSACTION_ANALYSIS_INPUT_SCHEMA,
        output_schema={
            "type": "object",
            "properties": {
                "run_id": {"type": "string"},
                "transaction_id": {"type": "string"},
                "creator_id": {"type": "string"},
                "product_id": {"type": "string"},
                "gross_amount_minor_units": {"type": "integer", "minimum": 1},
                "currency": {"type": "string"},
                "creator_txns_in_window": {"type": "integer", "minimum": 0},
                "creator_distinct_buyers": {"type": "integer", "minimum": 0},
                "baseline_median_minor_units": {"type": "integer", "minimum": 0},
                "baseline_p75_minor_units": {"type": "integer", "minimum": 0},
                "price_ratio_bps": {"type": "integer", "minimum": 0},
                "baseline_sampling": _BASELINE_SAMPLING_SCHEMA,
                "coverage": _QUERY_COVERAGE_SCHEMA,
                "findings": {"type": "array", "items": _FINDING_CANDIDATE_SCHEMA},
                "evidence_items": {"type": "array", "items": _EVIDENCE_ITEM_SCHEMA},
                "summary": {"type": "string"},
            },
            "required": [
                "run_id",
                "transaction_id",
                "creator_id",
                "product_id",
                "gross_amount_minor_units",
                "currency",
                "creator_txns_in_window",
                "creator_distinct_buyers",
                "baseline_median_minor_units",
                "baseline_p75_minor_units",
                "price_ratio_bps",
                "baseline_sampling",
                "coverage",
                "findings",
                "evidence_items",
                "summary",
            ],
            "additionalProperties": False,
        },
    ),
    InvestigationCapabilitySpec(
        step_order=5,
        step_name="entity_relationship_analysis",
        capability_id="entity_relationship_analysis",
        version=INVESTIGATION_CAPABILITY_VERSION,
        name="Entity Relationship Analysis",
        description="Identifies shared device and synthetic IP relationships across distinct buyer accounts.",
        required_permissions=(
            Permission.READ_TRANSACTION,
            Permission.READ_EVIDENCE,
            Permission.READ_BUYER_HISTORY,
            Permission.READ_CREATOR_HISTORY,
        ),
        timeout_seconds=15,
        input_schema=_TRANSACTION_ANALYSIS_INPUT_SCHEMA,
        output_schema={
            "type": "object",
            "properties": {
                "run_id": {"type": "string"},
                "transaction_id": {"type": "string"},
                "buyer_id": {"type": "string"},
                "observed_device_ids": {"type": "array", "items": {"type": "string"}},
                "observed_synthetic_ips": {"type": "array", "items": {"type": "string"}},
                "shared_device_buyer_count": {"type": "integer", "minimum": 0},
                "shared_ip_buyer_count": {"type": "integer", "minimum": 0},
                "shared_buyer_ids": {"type": "array", "items": {"type": "string"}},
                "coverage": _QUERY_COVERAGE_SCHEMA,
                "findings": {"type": "array", "items": _FINDING_CANDIDATE_SCHEMA},
                "evidence_items": {"type": "array", "items": _EVIDENCE_ITEM_SCHEMA},
                "summary": {"type": "string"},
            },
            "required": [
                "run_id",
                "transaction_id",
                "buyer_id",
                "observed_device_ids",
                "observed_synthetic_ips",
                "shared_device_buyer_count",
                "shared_ip_buyer_count",
                "shared_buyer_ids",
                "coverage",
                "findings",
                "evidence_items",
                "summary",
            ],
            "additionalProperties": False,
        },
    ),
    InvestigationCapabilitySpec(
        step_order=6,
        step_name="evidence_summarization",
        capability_id="evidence_summarization",
        version=INVESTIGATION_CAPABILITY_VERSION,
        name="Evidence Summarization & Verification",
        description="Cross-checks cited M3/M2 evidence provenance and ledger linkage completeness.",
        required_permissions=(
            Permission.READ_TRANSACTION,
            Permission.READ_EVIDENCE,
        ),
        timeout_seconds=15,
        input_schema=_EVIDENCE_SUMMARIZATION_INPUT_SCHEMA,
        output_schema={
            "type": "object",
            "properties": {
                "run_id": {"type": "string"},
                "transaction_id": {"type": "string"},
                "verified_count": {"type": "integer", "minimum": 0},
                "missing_count": {"type": "integer", "minimum": 0},
                "run_mismatch_count": {"type": "integer", "minimum": 0},
                "ledger_linked": {"type": "boolean"},
                "ledger_sale_id": {"anyOf": [{"type": "string"}, {"type": "null"}]},
                "ledger_event_count": {"type": "integer", "minimum": 0},
                "ledger_approval_count": {"type": "integer", "minimum": 0},
                "verified_evidence_keys": {"type": "array", "items": {"type": "string"}},
                "findings": {"type": "array", "items": _FINDING_CANDIDATE_SCHEMA},
                "evidence_items": {"type": "array", "items": _EVIDENCE_ITEM_SCHEMA},
                "summary": {"type": "string"},
            },
            "required": [
                "run_id",
                "transaction_id",
                "verified_count",
                "missing_count",
                "run_mismatch_count",
                "ledger_linked",
                "ledger_sale_id",
                "ledger_event_count",
                "ledger_approval_count",
                "verified_evidence_keys",
                "findings",
                "evidence_items",
                "summary",
            ],
            "additionalProperties": False,
        },
    ),
    InvestigationCapabilitySpec(
        step_order=7,
        step_name="risk_assessment",
        capability_id="risk_assessment",
        version=INVESTIGATION_CAPABILITY_VERSION,
        name="Deterministic Risk Assessment",
        description="Computes integer-only risk and confidence scores with category caps and INDETERMINATE checks.",
        required_permissions=(
            Permission.READ_TRANSACTION,
            Permission.READ_EVIDENCE,
            Permission.ANALYZE_RISK,
            Permission.PROPOSE_DECISION,
        ),
        timeout_seconds=15,
        input_schema=_RISK_ASSESSMENT_INPUT_SCHEMA,
        output_schema={
            "type": "object",
            "properties": {
                "run_id": {"type": "string"},
                "transaction_id": {"type": "string"},
                "risk_score": {"type": "integer", "minimum": 0, "maximum": 100},
                "confidence_score": {"type": "integer", "minimum": 0, "maximum": 100},
                "risk_band": {
                    "type": "string",
                    "enum": ["MINIMAL", "LOW", "MODERATE", "ELEVATED", "HIGH", "INDETERMINATE"],
                },
                "recommended_action": {
                    "type": "string",
                    "enum": [
                        "NO_ACTION_MONITOR",
                        "STANDARD_HOLD_REVIEW",
                        "EXTEND_HOLD_RECOMMENDED",
                        "HUMAN_ESCALATION_RECOMMENDED",
                        "MANUAL_REVIEW_INDETERMINATE",
                    ],
                },
                "is_indeterminate": {"type": "boolean"},
                "indeterminate_reasons": {"type": "array", "items": {"type": "string"}},
                "raw_risk_points": {"type": "integer"},
                "capped_category_points": {"type": "object", "additionalProperties": True},
                "category_caps": {"type": "object", "additionalProperties": True},
                "duplicate_suppressed_points": {"type": "integer", "minimum": 0},
                "benign_deduction_points": {"type": "integer", "minimum": 0},
                "base_confidence_score": {"type": "integer", "minimum": 0, "maximum": 100},
                "confidence_penalties": {"type": "object", "additionalProperties": True},
                "baseline_coverage_summary": {"type": "object", "additionalProperties": True},
                "interpretation_notice": {"type": "string"},
                "summary": {"type": "string"},
            },
            "required": [
                "run_id",
                "transaction_id",
                "risk_score",
                "confidence_score",
                "risk_band",
                "recommended_action",
                "is_indeterminate",
                "indeterminate_reasons",
                "raw_risk_points",
                "capped_category_points",
                "category_caps",
                "duplicate_suppressed_points",
                "benign_deduction_points",
                "base_confidence_score",
                "confidence_penalties",
                "baseline_coverage_summary",
                "interpretation_notice",
                "summary",
            ],
            "additionalProperties": False,
        },
    ),
)
