"""Security and database-level immutability tests for the Agent Capability Registry."""

from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.database.session import (  # noqa: E402
    create_db_engine,
    create_session_factory,
    init_db,
)
from app.registry.exceptions import (  # noqa: E402
    CapabilityImmutabilityError,
    ExecutionImmutabilityError,
    HandlerRegistrationError,
    InvalidSchemaDefinitionError,
)
from app.registry.handlers import CapabilityHandlerRegistry, EchoAnalysisHandler  # noqa: E402
from app.registry.models import AgentCapability, Capability, CapabilityExecution  # noqa: E402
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

SAFE_IN = {
    "type": "object",
    "properties": {
        "postal_code": {"type": "string"},
        "eval_notes": {"type": "string"},
    },
    "required": ["postal_code"],
    "additionalProperties": False,
}
SAFE_OUT = {
    "type": "object",
    "properties": {
        "capability_id": {"type": "string"},
        "capability_version": {"type": "string"},
        "correlation_id": {"type": "string"},
        "echo": {"type": "object"},
    },
    "required": ["capability_id", "capability_version", "correlation_id", "echo"],
    "additionalProperties": False,
}


def _setup(tmp_path: Path):
    db_file = tmp_path / "registry_security.db"
    engine = create_db_engine(f"sqlite:///{db_file}")
    init_db(engine)
    sf = create_session_factory(engine)
    handlers = CapabilityHandlerRegistry()
    return (
        sf,
        AgentRegistryService(sf),
        CapabilityRegistryService(sf),
        CapabilityExecutionService(sf, handlers),
        handlers,
    )


def test_reject_unsafe_handler_registration_and_bad_schemas(tmp_path: Path) -> None:
    _, _, cap_svc, _, handlers = _setup(tmp_path)

    # Dynamic module import string rejected
    with pytest.raises(HandlerRegistrationError):
        handlers.register("any_cap", "1.0.0", "app.registry.handlers.EchoAnalysisHandler")  # type: ignore[arg-type]

    # Non-protocol arbitrary object rejected
    with pytest.raises(HandlerRegistrationError):
        handlers.register("any_cap", "1.0.0", object())  # type: ignore[arg-type]

    # Invalid schema keywords or unknown types rejected
    with pytest.raises(InvalidSchemaDefinitionError):
        cap_svc.register_capability(
            RegisterCapabilityRequest(
                capability_id="unsafe_schema",
                name="Unsafe",
                description="Unknown keyword",
                version="1.0.0",
                input_schema={
                    "type": "object",
                    "properties": {"x": {"type": "string"}},
                    "x_custom_eval": "bad",
                },
                output_schema=SAFE_OUT,
            )
        )


def test_ordinary_field_names_not_blocked_by_false_positive_filters(tmp_path: Path) -> None:
    _, agent_svc, cap_svc, exec_svc, handlers = _setup(tmp_path)
    agent_svc.register_agent(
        RegisterAgentRequest(
            agent_id="safe-agent",
            name="Safe Agent",
            description="Allows ordinary words like postal_code and eval_notes",
            agent_type="INVESTIGATOR",
            version="1.0.0",
        )
    )
    cap_svc.register_capability(
        RegisterCapabilityRequest(
            capability_id="ordinary_fields",
            name="Ordinary Fields",
            description="No keyword false positives",
            version="1.0.0",
            input_schema=SAFE_IN,
            output_schema=SAFE_OUT,
            required_permissions=[Permission.READ_TRANSACTION],
        )
    )
    cap_svc.associate_agent_capability(
        AssociateAgentCapabilityRequest(
            agent_id="safe-agent",
            capability_id="ordinary_fields",
            capability_version="1.0.0",
        )
    )
    handlers.register("ordinary_fields", "1.0.0", EchoAnalysisHandler())

    principal = ExecutionPrincipal(
        principal_id="p-safe",
        principal_type="TEST_PRINCIPAL",
        permissions=frozenset({Permission.READ_TRANSACTION}),
    )
    res = exec_svc.execute(
        CapabilityExecutionRequest(
            agent_id="safe-agent",
            capability_id="ordinary_fields",
            capability_version="1.0.0",
            input_payload={"postal_code": "600001", "eval_notes": "exec summary"},
        ),
        principal=principal,
    )
    assert res.status == ExecutionStatus.SUCCEEDED


def test_capability_contract_and_execution_immutability_orm_and_raw_sql(
    tmp_path: Path,
) -> None:
    sf, agent_svc, cap_svc, exec_svc, handlers = _setup(tmp_path)
    agent_svc.register_agent(
        RegisterAgentRequest(
            agent_id="sec-agent",
            name="Security Agent",
            description="Immutability tests",
            agent_type="INVESTIGATOR",
            version="1.0.0",
        )
    )
    cap_svc.register_capability(
        RegisterCapabilityRequest(
            capability_id="sec_cap",
            name="Sec Cap",
            description="Immutable contract",
            version="1.0.0",
            input_schema=SAFE_IN,
            output_schema=SAFE_OUT,
            required_permissions=[Permission.READ_TRANSACTION],
            timeout_seconds=10,
        )
    )
    cap_svc.associate_agent_capability(
        AssociateAgentCapabilityRequest(
            agent_id="sec-agent", capability_id="sec_cap", capability_version="1.0.0"
        )
    )
    handlers.register("sec_cap", "1.0.0", EchoAnalysisHandler())

    principal = ExecutionPrincipal(
        principal_id="sec-caller",
        principal_type="TEST_PRINCIPAL",
        permissions=frozenset({Permission.READ_TRANSACTION}),
    )
    res = exec_svc.execute(
        CapabilityExecutionRequest(
            agent_id="sec-agent",
            capability_id="sec_cap",
            capability_version="1.0.0",
            input_payload={"postal_code": "400001"},
        ),
        principal=principal,
    )

    session = sf()
    try:
        # 1. Capability contract immutability (ORM + raw SQL)
        cap = session.get(Capability, ("sec_cap", "1.0.0"))
        assert cap is not None
        cap.timeout_seconds = 99
        with pytest.raises(CapabilityImmutabilityError):
            session.commit()
        session.rollback()

        with pytest.raises(IntegrityError, match="Capability contract fields are immutable"):
            session.execute(
                text(
                    "UPDATE capabilities SET timeout_seconds = 99 WHERE capability_id = 'sec_cap'"
                )
            )
            session.commit()
        session.rollback()

        with pytest.raises(IntegrityError, match="Deleting registered capability versions is forbidden"):
            session.execute(
                text("DELETE FROM capabilities WHERE capability_id = 'sec_cap'")
            )
            session.commit()
        session.rollback()

        # 2. Association deletion forbidden (ORM + raw SQL)
        assoc = session.get(AgentCapability, ("sec-agent", "sec_cap", "1.0.0"))
        assert assoc is not None
        session.delete(assoc)
        with pytest.raises(CapabilityImmutabilityError):
            session.commit()
        session.rollback()

        with pytest.raises(IntegrityError, match="Deleting agent_capabilities is forbidden"):
            session.execute(
                text("DELETE FROM agent_capabilities WHERE agent_id = 'sec-agent'")
            )
            session.commit()
        session.rollback()

        # 3. Terminal execution immutability & delete prohibition (ORM + raw SQL)
        exec_row = session.get(CapabilityExecution, res.execution_id)
        assert exec_row is not None
        exec_row.error_code = "TAMPERED"
        with pytest.raises(ExecutionImmutabilityError):
            session.commit()
        session.rollback()

        with pytest.raises(
            IntegrityError,
            match="(Terminal capability_executions records are immutable|Invalid capability_executions lifecycle transition)",
        ):
            session.execute(
                text(
                    "UPDATE capability_executions SET status = 'FAILED' WHERE execution_id = :eid"
                ),
                {"eid": res.execution_id},
            )
            session.commit()
        session.rollback()

        with pytest.raises(IntegrityError, match="Deleting capability_executions records is forbidden"):
            session.execute(
                text("DELETE FROM capability_executions WHERE execution_id = :eid"),
                {"eid": res.execution_id},
            )
            session.commit()
        session.rollback()

        # 4. BEFORE INSERT safeguard: cannot insert non-PENDING or pre-populated completion fields
        with pytest.raises(IntegrityError, match="must insert in PENDING"):
            session.execute(
                text(
                    """
                    INSERT INTO capability_executions (
                        execution_id, agent_id, agent_version, capability_id, capability_version,
                        handler_key, handler_version, input_payload_json, output_payload_json,
                        status, started_at, completed_at, duration_ms, error_code, error_message,
                        correlation_id, idempotency_key, request_fingerprint,
                        caller_principal_id, caller_principal_type, caller_issued_by,
                        granted_permissions_json, required_permissions_json, created_at
                    ) VALUES (
                        'bad-insert-1', 'sec-agent', '1.0.0', 'sec_cap', '1.0.0',
                        'h', '1.0.0', '{}', :out_json,
                        'SUCCEEDED', NULL, NULL, 5, NULL, NULL,
                        'corr-bad', NULL, 'fp',
                        'sec-caller', 'TEST_PRINCIPAL', 'suite',
                        '[]', '[]', '2026-07-01T00:00:00+00:00'
                    )
                    """
                ),
                {"out_json": '{"ok": true}'},
            )
            session.commit()
        session.rollback()

        # 5. Snapshot immutability while PENDING + invalid transition field checks (raw SQL)
        now_iso = datetime.now(timezone.utc).isoformat()
        pending_row = CapabilityExecution(
            execution_id="pending-guard-1",
            agent_id="sec-agent",
            agent_version="1.0.0",
            capability_id="sec_cap",
            capability_version="1.0.0",
            handler_key="m4_echo_analysis",
            handler_version="1.0.0",
            input_payload_json={"postal_code": "100001"},
            status=ExecutionStatus.PENDING.value,
            correlation_id="corr-pending-guard",
            idempotency_key=None,
            request_fingerprint="fp-pending",
            caller_principal_id="sec-caller",
            caller_principal_type="TEST_PRINCIPAL",
            caller_issued_by="suite",
            granted_permissions_json=["READ_TRANSACTION"],
            required_permissions_json=["READ_TRANSACTION"],
            created_at=datetime.now(timezone.utc),
        )
        session.add(pending_row)
        session.commit()

        # Cannot mutate snapshot field (caller_principal_id) even while PENDING
        with pytest.raises(IntegrityError, match="Execution snapshot fields are immutable"):
            session.execute(
                text(
                    "UPDATE capability_executions SET caller_principal_id = 'attacker', "
                    "status = 'RUNNING', started_at = :ts WHERE execution_id = 'pending-guard-1'"
                ),
                {"ts": now_iso},
            )
            session.commit()
        session.rollback()

        # Cannot jump directly PENDING -> SUCCEEDED
        with pytest.raises(IntegrityError, match="Invalid capability_executions lifecycle transition"):
            session.execute(
                text(
                    "UPDATE capability_executions SET status = 'SUCCEEDED', "
                    "completed_at = :ts, duration_ms = 1, output_payload_json = '{}' "
                    "WHERE execution_id = 'pending-guard-1'"
                ),
                {"ts": now_iso},
            )
            session.commit()
        session.rollback()

        # Cannot transition PENDING -> RUNNING while populating output_payload_json
        with pytest.raises(IntegrityError, match="Invalid capability_executions lifecycle transition"):
            session.execute(
                text(
                    "UPDATE capability_executions SET status = 'RUNNING', "
                    "started_at = :ts, output_payload_json = '{}' "
                    "WHERE execution_id = 'pending-guard-1'"
                ),
                {"ts": now_iso},
            )
            session.commit()
        session.rollback()

        # Composite FK blocks unassociated execution row even in PENDING
        with pytest.raises(IntegrityError):
            session.add(
                CapabilityExecution(
                    execution_id="bad-fk-exec",
                    agent_id="sec-agent",
                    agent_version="1.0.0",
                    capability_id="unregistered_cap",
                    capability_version="1.0.0",
                    handler_key="h",
                    handler_version="1.0.0",
                    input_payload_json={},
                    status=ExecutionStatus.PENDING.value,
                    correlation_id="corr-fk",
                    caller_principal_id="sec-caller",
                    caller_principal_type="TEST_PRINCIPAL",
                    caller_issued_by="suite",
                    granted_permissions_json=[],
                    required_permissions_json=[],
                    created_at=datetime.now(timezone.utc),
                )
            )
            session.commit()
        session.rollback()
    finally:
        session.rollback()
        session.close()
