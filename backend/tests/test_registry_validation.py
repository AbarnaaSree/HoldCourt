"""Tests for input/output validation, allowlist schema checks, and version matching."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel, ConfigDict, StrictInt

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.database.session import (  # noqa: E402
    create_db_engine,
    create_session_factory,
    init_db,
)
from app.registry.exceptions import (  # noqa: E402
    CapabilityInputValidationError,
    CapabilityOutputValidationError,
    InvalidSchemaDefinitionError,
)
from app.registry.handlers import (  # noqa: E402
    CapabilityHandlerRegistry,
    ExecutionContext,
)
from app.registry.permissions import ExecutionPrincipal  # noqa: E402
from app.registry.service import (  # noqa: E402
    AgentRegistryService,
    CapabilityExecutionService,
    CapabilityRegistryService,
)
from app.schemas.registry import (  # noqa: E402
    AssociateAgentCapabilityRequest,
    CapabilityExecutionRequest,
    ExecutionStatus,
    Permission,
    RegisterAgentRequest,
    RegisterCapabilityRequest,
)


class _StrictInputV1(BaseModel):
    model_config = ConfigDict(extra="forbid")
    amount_minor_units: StrictInt
    postal_code: str


class _StrictOutputV1(BaseModel):
    model_config = ConfigDict(extra="forbid")
    evaluation_score: StrictInt
    verdict_note: str


class _StrictInputV2(BaseModel):
    model_config = ConfigDict(extra="forbid")
    amount_minor_units: StrictInt
    postal_code: str
    channel: str


class _StrictHandler:
    handler_key = "strict_handler"
    handler_version = "1.0.0"

    def __init__(
        self,
        *,
        in_model: type[BaseModel],
        out_model: type[BaseModel],
        return_bad_output: bool = False,
    ) -> None:
        self.input_model = in_model
        self.output_model = out_model
        self._bad = return_bad_output
        self.invocations = 0

    def execute(
        self, validated_input: dict[str, Any], context: ExecutionContext
    ) -> dict[str, Any]:
        self.invocations += 1
        if self._bad:
            return {"evaluation_score": "not_an_int", "unexpected": True}
        return {"evaluation_score": 10, "verdict_note": "ok"}


def _principal() -> ExecutionPrincipal:
    return ExecutionPrincipal(
        principal_id="internal-tester",
        principal_type="TEST_PRINCIPAL",
        permissions=frozenset({Permission.READ_TRANSACTION}),
    )


def _setup(tmp_path: Path):
    db_file = tmp_path / "registry_validation.db"
    engine = create_db_engine(f"sqlite:///{db_file}")
    init_db(engine)
    sf = create_session_factory(engine)
    handlers = CapabilityHandlerRegistry()
    return (
        AgentRegistryService(sf),
        CapabilityRegistryService(sf),
        CapabilityExecutionService(sf, handlers),
        handlers,
    )


def test_valid_input_output_and_version_isolation(tmp_path: Path) -> None:
    agent_svc, cap_svc, exec_svc, handlers = _setup(tmp_path)
    agent_svc.register_agent(
        RegisterAgentRequest(
            agent_id="a1",
            name="Validator Agent",
            description="Validation tests",
            agent_type="INVESTIGATOR",
            version="1.0.0",
        )
    )
    cap_svc.register_capability(
        RegisterCapabilityRequest(
            capability_id="pattern_check",
            name="Pattern Check",
            description="v1 schema",
            version="1.0.0",
            input_schema=_StrictInputV1.model_json_schema(),
            output_schema=_StrictOutputV1.model_json_schema(),
            required_permissions=[Permission.READ_TRANSACTION],
        )
    )
    cap_svc.register_capability(
        RegisterCapabilityRequest(
            capability_id="pattern_check",
            name="Pattern Check",
            description="v2 schema requiring channel",
            version="2.0.0",
            input_schema=_StrictInputV2.model_json_schema(),
            output_schema=_StrictOutputV1.model_json_schema(),
            required_permissions=[Permission.READ_TRANSACTION],
        )
    )
    cap_svc.associate_agent_capability(
        AssociateAgentCapabilityRequest(
            agent_id="a1", capability_id="pattern_check", capability_version="1.0.0"
        )
    )
    cap_svc.associate_agent_capability(
        AssociateAgentCapabilityRequest(
            agent_id="a1", capability_id="pattern_check", capability_version="2.0.0"
        )
    )

    h1 = _StrictHandler(in_model=_StrictInputV1, out_model=_StrictOutputV1)
    h2 = _StrictHandler(in_model=_StrictInputV2, out_model=_StrictOutputV1)
    handlers.register("pattern_check", "1.0.0", h1)
    handlers.register("pattern_check", "2.0.0", h2)

    # Valid v1 call works; ordinary field names like postal_code and evaluation_score work
    res_v1 = exec_svc.execute(
        CapabilityExecutionRequest(
            agent_id="a1",
            capability_id="pattern_check",
            capability_version="1.0.0",
            input_payload={"amount_minor_units": 5000, "postal_code": "560001"},
        ),
        principal=_principal(),
    )
    assert res_v1.status == ExecutionStatus.SUCCEEDED
    assert res_v1.capability_version == "1.0.0"
    assert res_v1.output_payload == {"evaluation_score": 10, "verdict_note": "ok"}

    # Missing required field for v2 rejected before handler runs (no silent fallback to v1)
    with pytest.raises(CapabilityInputValidationError):
        exec_svc.execute(
            CapabilityExecutionRequest(
                agent_id="a1",
                capability_id="pattern_check",
                capability_version="2.0.0",
                input_payload={"amount_minor_units": 5000, "postal_code": "560001"},
            ),
            principal=_principal(),
        )
    assert h2.invocations == 0

    # Bool rejected for StrictInt and extra field rejected
    with pytest.raises(CapabilityInputValidationError):
        exec_svc.execute(
            CapabilityExecutionRequest(
                agent_id="a1",
                capability_id="pattern_check",
                capability_version="1.0.0",
                input_payload={"amount_minor_units": True, "postal_code": "560001"},
            ),
            principal=_principal(),
        )
    with pytest.raises(CapabilityInputValidationError):
        exec_svc.execute(
            CapabilityExecutionRequest(
                agent_id="a1",
                capability_id="pattern_check",
                capability_version="1.0.0",
                input_payload={
                    "amount_minor_units": 100,
                    "postal_code": "560001",
                    "extra_field": 1,
                },
            ),
            principal=_principal(),
        )
    assert h1.invocations == 1


def test_invalid_output_never_recorded_as_succeeded(tmp_path: Path) -> None:
    agent_svc, cap_svc, exec_svc, handlers = _setup(tmp_path)
    agent_svc.register_agent(
        RegisterAgentRequest(
            agent_id="a-bad-out",
            name="Bad Output Agent",
            description="Test",
            agent_type="INVESTIGATOR",
            version="1.0.0",
        )
    )
    cap_svc.register_capability(
        RegisterCapabilityRequest(
            capability_id="bad_out_cap",
            name="Bad Out",
            description="Test",
            version="1.0.0",
            input_schema=_StrictInputV1.model_json_schema(),
            output_schema=_StrictOutputV1.model_json_schema(),
        )
    )
    cap_svc.associate_agent_capability(
        AssociateAgentCapabilityRequest(
            agent_id="a-bad-out", capability_id="bad_out_cap", capability_version="1.0.0"
        )
    )
    handlers.register(
        "bad_out_cap",
        "1.0.0",
        _StrictHandler(
            in_model=_StrictInputV1, out_model=_StrictOutputV1, return_bad_output=True
        ),
    )

    with pytest.raises(CapabilityOutputValidationError) as exc_info:
        exec_svc.execute(
            CapabilityExecutionRequest(
                agent_id="a-bad-out",
                capability_id="bad_out_cap",
                capability_version="1.0.0",
                input_payload={"amount_minor_units": 500, "postal_code": "110001"},
            ),
            principal=_principal(),
        )
    assert exc_info.value.execution_id is not None
    persisted = exec_svc.get_execution(exc_info.value.execution_id)
    assert persisted.status == ExecutionStatus.FAILED
    assert persisted.error_code == "INVALID_OUTPUT"
    assert persisted.output_payload is None


def test_malformed_payload_depth_and_unsafe_schema_definitions_rejected(tmp_path: Path) -> None:
    agent_svc, cap_svc, exec_svc, handlers = _setup(tmp_path)
    with pytest.raises(InvalidSchemaDefinitionError):
        cap_svc.register_capability(
            RegisterCapabilityRequest(
                capability_id="bad_schema_ref",
                name="Bad Ref Schema",
                description="Reject $ref",
                version="1.0.0",
                input_schema={
                    "type": "object",
                    "properties": {"x": {"$ref": "https://evil.example/schema.json"}},
                },
                output_schema=_StrictOutputV1.model_json_schema(),
            )
        )

    # Excessively deep payload rejected
    agent_svc.register_agent(
        RegisterAgentRequest(
            agent_id="a-deep",
            name="Deep Agent",
            description="Test",
            agent_type="INVESTIGATOR",
            version="1.0.0",
        )
    )
    cap_svc.register_capability(
        RegisterCapabilityRequest(
            capability_id="deep_cap",
            name="Deep Cap",
            description="Test",
            version="1.0.0",
            input_schema={
                "type": "object",
                "properties": {"nested": {"type": "object"}},
                "required": ["nested"],
                "additionalProperties": False,
            },
            output_schema=_StrictOutputV1.model_json_schema(),
        )
    )
    cap_svc.associate_agent_capability(
        AssociateAgentCapabilityRequest(
            agent_id="a-deep", capability_id="deep_cap", capability_version="1.0.0"
        )
    )
    handlers.register(
        "deep_cap",
        "1.0.0",
        _StrictHandler(in_model=_StrictInputV1, out_model=_StrictOutputV1),
    )

    nested: dict[str, Any] = {"leaf": 1}
    for _ in range(20):
        nested = {"child": nested}

    with pytest.raises(CapabilityInputValidationError):
        exec_svc.execute(
            CapabilityExecutionRequest(
                agent_id="a-deep",
                capability_id="deep_cap",
                capability_version="1.0.0",
                input_payload={"nested": nested},
            ),
            principal=_principal(),
        )


@pytest.mark.parametrize(
    "bad_input_schema",
    [
        {
            "type": "object",
            "properties": {"s": {"type": "string", "minLength": True}},
        },
        {
            "type": "object",
            "properties": {"s": {"type": "string", "minLength": -1}},
        },
        {
            "type": "object",
            "properties": {"s": {"type": "string", "minLength": 10, "maxLength": 3}},
        },
        {
            "type": "object",
            "properties": {"arr": {"type": "array", "minItems": -1}},
        },
        {
            "type": "object",
            "properties": {"arr": {"type": "array", "maxItems": False}},
        },
        {
            "type": "object",
            "properties": {"n": {"type": "integer", "minimum": True}},
        },
        {
            "type": "object",
            "properties": {"n": {"type": "number", "maximum": float("inf")}},
        },
        {
            "type": "object",
            "properties": {"n": {"type": "integer", "minimum": 10, "maximum": 5}},
        },
        {
            "type": "object",
            "properties": {"s": {"type": "string", "enum": []}},
        },
        {
            "type": "object",
            "properties": {"s": {"type": "string", "enum": ["ok", 123]}},
        },
        {
            "type": "object",
            "properties": {"s": {"type": "string", "format": "arbitrary-regex-exec"}},
        },
        {
            "type": "object",
            "properties": {"n": {"type": "integer", "format": "uuid"}},
        },
        {
            "type": "object",
            "properties": {"n": {"type": "integer", "minimum": 10, "default": 5}},
        },
        {
            "type": "object",
            "properties": {"n": {"type": "integer", "minLength": 2}},
        },
    ],
)
def test_malformed_schema_keyword_values_and_combinations_rejected(
    tmp_path: Path, bad_input_schema: dict[str, Any]
) -> None:
    _, cap_svc, _, _ = _setup(tmp_path)
    with pytest.raises(InvalidSchemaDefinitionError):
        cap_svc.register_capability(
            RegisterCapabilityRequest(
                capability_id="malformed_schema_cap",
                name="Malformed",
                description="Should fail schema contract validation",
                version="1.0.0",
                input_schema=bad_input_schema,
                output_schema=_StrictOutputV1.model_json_schema(),
            )
        )


def test_anyof_enforces_sibling_constraints(tmp_path: Path) -> None:
    agent_svc, cap_svc, exec_svc, handlers = _setup(tmp_path)
    agent_svc.register_agent(
        RegisterAgentRequest(
            agent_id="anyof-agent",
            name="AnyOf Agent",
            description="Tests anyOf sibling constraints",
            agent_type="INVESTIGATOR",
            version="1.0.0",
        )
    )
    cap_svc.register_capability(
        RegisterCapabilityRequest(
            capability_id="anyof_sibling_cap",
            name="AnyOf Sibling",
            description="anyOf with sibling minLength and enum",
            version="1.0.0",
            input_schema={
                "type": "object",
                "properties": {
                    "code_or_num": {
                        "anyOf": [{"type": "string"}, {"type": "integer"}],
                        "minLength": 4,
                    },
                    "fmt_uuid": {"type": "string", "format": "uuid"},
                },
                "required": ["code_or_num", "fmt_uuid"],
                "additionalProperties": False,
            },
            output_schema={
                "type": "object",
                "properties": {"ok": {"type": "boolean"}},
                "required": ["ok"],
                "additionalProperties": False,
            },
        )
    )
    cap_svc.associate_agent_capability(
        AssociateAgentCapabilityRequest(
            agent_id="anyof-agent",
            capability_id="anyof_sibling_cap",
            capability_version="1.0.0",
        )
    )

    class _OkHandler:
        handler_key = "ok_h"
        handler_version = "1.0.0"
        input_model = None
        output_model = None

        def execute(
            self, validated_input: dict[str, Any], context: ExecutionContext
        ) -> dict[str, Any]:
            return {"ok": True}

    handlers.register("anyof_sibling_cap", "1.0.0", _OkHandler())

    # String matching anyOf branch {"type": "string"} must STILL satisfy sibling minLength: 4
    with pytest.raises(CapabilityInputValidationError):
        exec_svc.execute(
            CapabilityExecutionRequest(
                agent_id="anyof-agent",
                capability_id="anyof_sibling_cap",
                capability_version="1.0.0",
                input_payload={
                    "code_or_num": "ab",
                    "fmt_uuid": "123e4567-e89b-12d3-a456-426614174000",
                },
            ),
            principal=_principal(),
        )

    # Valid string satisfying both anyOf and sibling minLength succeeds
    res = exec_svc.execute(
        CapabilityExecutionRequest(
            agent_id="anyof-agent",
            capability_id="anyof_sibling_cap",
            capability_version="1.0.0",
            input_payload={
                "code_or_num": "abcd",
                "fmt_uuid": "123e4567-e89b-12d3-a456-426614174000",
            },
        ),
        principal=_principal(),
    )
    assert res.status == ExecutionStatus.SUCCEEDED


def test_output_serialization_failure_records_failed_and_does_not_leak_sensitive_values(
    tmp_path: Path,
) -> None:
    agent_svc, cap_svc, exec_svc, handlers = _setup(tmp_path)
    agent_svc.register_agent(
        RegisterAgentRequest(
            agent_id="ser-agent",
            name="Serialization Agent",
            description="Tests serialization failure and sanitization",
            agent_type="INVESTIGATOR",
            version="1.0.0",
        )
    )
    cap_svc.register_capability(
        RegisterCapabilityRequest(
            capability_id="ser_cap",
            name="Serialization Cap",
            description="Tests output serialization safety",
            version="1.0.0",
            input_schema=_StrictInputV1.model_json_schema(),
            output_schema=_StrictOutputV1.model_json_schema(),
        )
    )
    cap_svc.associate_agent_capability(
        AssociateAgentCapabilityRequest(
            agent_id="ser-agent", capability_id="ser_cap", capability_version="1.0.0"
        )
    )

    from pydantic import model_serializer

    class _ExplodingOutputModel(BaseModel):
        verdict_note: str = "SENSITIVE_NOTE_DO_NOT_LEAK"

        @model_serializer
        def _fail_dump(self) -> dict[str, Any]:
            raise RuntimeError("broken serializer SECRET_SERIALIZATION_LEAK_456")

    class _ExplodingHandler:
        handler_key = "exploding_h"
        handler_version = "1.0.0"
        input_model = _StrictInputV1
        output_model = _StrictOutputV1

        def execute(
            self, validated_input: dict[str, Any], context: ExecutionContext
        ) -> BaseModel:
            return _ExplodingOutputModel()

    handlers.register("ser_cap", "1.0.0", _ExplodingHandler())

    # Sensitive input value in failed Pydantic validation must not appear in error message
    sensitive_secret = "SECRET_PII_TOKEN_999111"
    with pytest.raises(CapabilityInputValidationError) as in_exc:
        exec_svc.execute(
            CapabilityExecutionRequest(
                agent_id="ser-agent",
                capability_id="ser_cap",
                capability_version="1.0.0",
                input_payload={"amount_minor_units": sensitive_secret, "postal_code": "100"},
            ),
            principal=_principal(),
        )
    assert sensitive_secret not in str(in_exc.value)
    assert "amount_minor_units" in str(in_exc.value)

    # Serialization failure inside BaseModel.model_dump() must record FAILED (never remain RUNNING)
    with pytest.raises(CapabilityOutputValidationError) as out_exc:
        exec_svc.execute(
            CapabilityExecutionRequest(
                agent_id="ser-agent",
                capability_id="ser_cap",
                capability_version="1.0.0",
                input_payload={"amount_minor_units": 500, "postal_code": "560001"},
            ),
            principal=_principal(),
        )
    assert out_exc.value.execution_id is not None
    assert "SECRET_SERIALIZATION_LEAK_456" not in str(out_exc.value)
    persisted = exec_svc.get_execution(out_exc.value.execution_id)
    assert persisted.status == ExecutionStatus.FAILED
    assert persisted.error_code == "INVALID_OUTPUT"
    assert "SECRET_SERIALIZATION_LEAK_456" not in (persisted.error_message or "")
    assert "Output serialization failed" in (persisted.error_message or "")

    # Direct validator call preserves raw exception as internal __cause__
    from app.registry.validators import CapabilityOutputValidator

    with pytest.raises(CapabilityOutputValidationError) as direct_exc:
        CapabilityOutputValidator().validate(
            _ExplodingOutputModel(),
            output_schema=_StrictOutputV1.model_json_schema(),
            output_model=_StrictOutputV1,
        )
    assert "SECRET_SERIALIZATION_LEAK_456" not in str(direct_exc.value)
    assert direct_exc.value.__cause__ is not None
    assert "SECRET_SERIALIZATION_LEAK_456" in str(direct_exc.value.__cause__)

    # Sensitive output value causing Pydantic validation failure must not appear in persisted error_message
    class _LeakyInvalidOutputHandler:
        handler_key = "leaky_h"
        handler_version = "1.0.0"
        input_model = _StrictInputV1
        output_model = _StrictOutputV1

        def execute(
            self, validated_input: dict[str, Any], context: ExecutionContext
        ) -> dict[str, Any]:
            return {
                "evaluation_score": "SENSITIVE_OUTPUT_SECRET_777",
                "verdict_note": "ok",
            }

    handlers.register("ser_cap", "1.0.0", _LeakyInvalidOutputHandler(), replace=True)
    with pytest.raises(CapabilityOutputValidationError) as leak_exc:
        exec_svc.execute(
            CapabilityExecutionRequest(
                agent_id="ser-agent",
                capability_id="ser_cap",
                capability_version="1.0.0",
                input_payload={"amount_minor_units": 500, "postal_code": "560001"},
            ),
            principal=_principal(),
        )
    assert leak_exc.value.execution_id is not None
    persisted_leak = exec_svc.get_execution(leak_exc.value.execution_id)
    assert persisted_leak.status == ExecutionStatus.FAILED
    assert "SENSITIVE_OUTPUT_SECRET_777" not in (persisted_leak.error_message or "")
    assert "evaluation_score" in (persisted_leak.error_message or "")
