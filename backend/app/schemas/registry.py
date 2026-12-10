"""Strict Pydantic v2 schemas for the Hold Court Agent Capability Registry."""

from __future__ import annotations

import re
from datetime import datetime
from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, field_validator

_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,95}$")
_SEMVER_PATTERN = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")

MAX_CAPABILITY_TIMEOUT_SECONDS = 300


class AgentStatus(str, Enum):
    """Lifecycle status of a registered agent."""

    ACTIVE = "ACTIVE"
    DISABLED = "DISABLED"
    DEPRECATED = "DEPRECATED"


class ExecutionType(str, Enum):
    """Execution mode supported by a registered capability."""

    SYNCHRONOUS = "SYNCHRONOUS"
    IN_PROCESS_HANDLER = "IN_PROCESS_HANDLER"


class ExecutionStatus(str, Enum):
    """Lifecycle status of a capability execution record."""

    PENDING = "PENDING"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    TIMED_OUT = "TIMED_OUT"
    CANCELLED = "CANCELLED"


TERMINAL_EXECUTION_STATUSES: frozenset[ExecutionStatus] = frozenset(
    {
        ExecutionStatus.SUCCEEDED,
        ExecutionStatus.FAILED,
        ExecutionStatus.TIMED_OUT,
        ExecutionStatus.CANCELLED,
    }
)


class Permission(str, Enum):
    """Closed deterministic permission vocabulary for Hold Court capabilities."""

    READ_TRANSACTION = "READ_TRANSACTION"
    READ_EVIDENCE = "READ_EVIDENCE"
    READ_BUYER_HISTORY = "READ_BUYER_HISTORY"
    READ_CREATOR_HISTORY = "READ_CREATOR_HISTORY"
    ANALYZE_DELIVERY = "ANALYZE_DELIVERY"
    ANALYZE_REFUNDS = "ANALYZE_REFUNDS"
    PROPOSE_DECISION = "PROPOSE_DECISION"
    REQUEST_LEDGER_ACTION = "REQUEST_LEDGER_ACTION"
    ANALYZE_RISK = "ANALYZE_RISK"


def parse_semver(version: str) -> tuple[int, int, int]:
    """Parse a strict MAJOR.MINOR.PATCH semantic version string."""
    match = _SEMVER_PATTERN.match(version.strip())
    if not match:
        raise ValueError(
            f"Version '{version}' must follow strict MAJOR.MINOR.PATCH semantic versioning."
        )
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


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
        raise ValueError(
            f"{field_name} '{stripped}' contains unsupported characters."
        )
    return stripped


class RegisterAgentRequest(BaseModel):
    """Request to register a new agent in the capability registry."""

    model_config = ConfigDict(extra="forbid")

    agent_id: str
    name: str
    description: str
    agent_type: str
    version: str
    status: AgentStatus = AgentStatus.ACTIVE
    config: dict[str, Any] = Field(default_factory=dict)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("agent_id")
    @classmethod
    def check_agent_id(cls, value: str) -> str:
        return _validate_identifier(value, field_name="agent_id")

    @field_validator("name")
    @classmethod
    def check_name(cls, value: str) -> str:
        return _validate_non_empty(value, field_name="name", max_len=128)

    @field_validator("description")
    @classmethod
    def check_description(cls, value: str) -> str:
        return _validate_non_empty(value, field_name="description")

    @field_validator("agent_type")
    @classmethod
    def check_agent_type(cls, value: str) -> str:
        return _validate_non_empty(value, field_name="agent_type", max_len=64)

    @field_validator("version")
    @classmethod
    def check_version(cls, value: str) -> str:
        stripped = value.strip()
        parse_semver(stripped)
        return stripped


class UpdateAgentStatusRequest(BaseModel):
    """Request to transition an agent's lifecycle status."""

    model_config = ConfigDict(extra="forbid")

    status: AgentStatus
    reason: str | None = None

    @field_validator("reason")
    @classmethod
    def check_reason(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _validate_non_empty(value, field_name="reason", max_len=500)


class UpdateAgentConfigRequest(BaseModel):
    """Request to update mutable configuration or metadata on an active/disabled agent."""

    model_config = ConfigDict(extra="forbid")

    config: dict[str, Any] | None = None
    metadata: dict[str, Any] | None = None


class AgentResponse(BaseModel):
    """Persisted agent identity and lifecycle state."""

    agent_id: str
    name: str
    description: str
    agent_type: str
    version: str
    status: AgentStatus
    registered_at: datetime
    updated_at: datetime
    config: dict[str, Any]
    metadata: dict[str, Any]


class RegisterCapabilityRequest(BaseModel):
    """Request to register an immutable versioned capability contract."""

    model_config = ConfigDict(extra="forbid")

    capability_id: str
    name: str
    description: str
    version: str
    input_schema: dict[str, Any]
    output_schema: dict[str, Any]
    execution_type: ExecutionType = ExecutionType.IN_PROCESS_HANDLER
    required_permissions: list[Permission] = Field(default_factory=list)
    timeout_seconds: StrictInt = 10
    is_enabled: StrictBool = True
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("capability_id")
    @classmethod
    def check_capability_id(cls, value: str) -> str:
        return _validate_identifier(value, field_name="capability_id")

    @field_validator("name")
    @classmethod
    def check_name(cls, value: str) -> str:
        return _validate_non_empty(value, field_name="name", max_len=128)

    @field_validator("description")
    @classmethod
    def check_description(cls, value: str) -> str:
        return _validate_non_empty(value, field_name="description")

    @field_validator("version")
    @classmethod
    def check_version(cls, value: str) -> str:
        stripped = value.strip()
        parse_semver(stripped)
        return stripped

    @field_validator("timeout_seconds")
    @classmethod
    def check_timeout(cls, value: StrictInt) -> int:
        if value <= 0 or value > MAX_CAPABILITY_TIMEOUT_SECONDS:
            raise ValueError(
                f"timeout_seconds must be between 1 and {MAX_CAPABILITY_TIMEOUT_SECONDS}."
            )
        return value


class CapabilityResponse(BaseModel):
    """Persisted immutable versioned capability contract."""

    capability_id: str
    version: str
    name: str
    description: str
    input_schema: dict[str, Any]
    output_schema: dict[str, Any]
    execution_type: ExecutionType
    required_permissions: list[Permission]
    timeout_seconds: int
    is_enabled: bool
    created_at: datetime
    updated_at: datetime
    metadata: dict[str, Any]


class AssociateAgentCapabilityRequest(BaseModel):
    """Request to bind an agent to an exact registered capability version."""

    model_config = ConfigDict(extra="forbid")

    agent_id: str
    capability_id: str
    capability_version: str
    is_enabled: StrictBool = True
    config_overrides: dict[str, Any] = Field(default_factory=dict)

    @field_validator("agent_id", "capability_id")
    @classmethod
    def check_ids(cls, value: str, info: Any) -> str:
        return _validate_identifier(value, field_name=info.field_name)

    @field_validator("capability_version")
    @classmethod
    def check_version(cls, value: str) -> str:
        stripped = value.strip()
        parse_semver(stripped)
        return stripped


class AgentCapabilityResponse(BaseModel):
    """Persisted many-to-many association linking agent and exact capability version."""

    agent_id: str
    capability_id: str
    capability_version: str
    is_enabled: bool
    disabled_at: datetime | None
    config_overrides: dict[str, Any]
    registered_at: datetime
    updated_at: datetime


class CapabilityExecutionRequest(BaseModel):
    """Invocation payload for executing a registered capability.

    Note: Permissions are NEVER supplied in this request payload; authorization
    is evaluated exclusively against a trusted internal ExecutionPrincipal.
    """

    model_config = ConfigDict(extra="forbid")

    agent_id: str
    capability_id: str
    capability_version: str | None = None
    input_payload: dict[str, Any]
    correlation_id: str | None = None
    idempotency_key: str | None = None

    @field_validator("agent_id", "capability_id")
    @classmethod
    def check_ids(cls, value: str, info: Any) -> str:
        return _validate_identifier(value, field_name=info.field_name)

    @field_validator("capability_version")
    @classmethod
    def check_version(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        parse_semver(stripped)
        return stripped

    @field_validator("correlation_id")
    @classmethod
    def check_correlation_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _validate_non_empty(value, field_name="correlation_id", max_len=128)

    @field_validator("idempotency_key")
    @classmethod
    def check_idempotency_key(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _validate_non_empty(value, field_name="idempotency_key", max_len=160)


class CapabilityExecutionResponse(BaseModel):
    """Immutable-once-terminal execution audit snapshot."""

    execution_id: str
    agent_id: str
    agent_version: str
    capability_id: str
    capability_version: str
    handler_key: str
    handler_version: str
    input_payload: dict[str, Any]
    output_payload: dict[str, Any] | None
    status: ExecutionStatus
    started_at: datetime | None
    completed_at: datetime | None
    duration_ms: int | None
    error_code: str | None
    error_message: str | None
    correlation_id: str
    idempotency_key: str | None
    request_fingerprint: str | None
    caller_principal_id: str
    caller_principal_type: str
    caller_issued_by: str
    granted_permissions: list[Permission]
    required_permissions: list[Permission]
    created_at: datetime


class M3TransactionReferenceInput(BaseModel):
    """Validated input schema referencing M3 synthetic transaction/evidence IDs (read-only)."""

    model_config = ConfigDict(extra="forbid")

    run_id: str
    transaction_id: str
    evidence_ids: list[str] = Field(default_factory=list)
    notes: str | None = None

    @field_validator("run_id", "transaction_id")
    @classmethod
    def check_ref_ids(cls, value: str, info: Any) -> str:
        return _validate_non_empty(value, field_name=info.field_name, max_len=96)


class M3TransactionReferenceOutput(BaseModel):
    """Structured output schema returned by the M4 read-only M3 reference handler."""

    model_config = ConfigDict(extra="forbid")

    run_id: str
    transaction_id: str
    transaction_status: str
    gross_amount_minor_units: StrictInt
    currency: str
    delivery_event_count: StrictInt
    evidence_count: StrictInt
    is_synthetic: StrictBool
    summary: str
