"""Tests for trusted ExecutionPrincipal permission enforcement and escalation guards."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.database.session import (  # noqa: E402
    create_db_engine,
    create_session_factory,
    init_db,
)
from app.registry.exceptions import (  # noqa: E402
    AgentInactiveError,
    CapabilityAssociationError,
    CapabilityDisabledError,
    PermissionDeniedError,
)
from app.registry.handlers import CapabilityHandlerRegistry, EchoAnalysisHandler  # noqa: E402
from app.registry.permissions import (  # noqa: E402
    CapabilityPermissionService,
    ExecutionPrincipal,
)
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

ECHO_IN = {
    "type": "object",
    "properties": {"txn_id": {"type": "string"}},
    "required": ["txn_id"],
    "additionalProperties": False,
}
ECHO_OUT = {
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
    db_file = tmp_path / "registry_perms.db"
    engine = create_db_engine(f"sqlite:///{db_file}")
    init_db(engine)
    sf = create_session_factory(engine)
    handlers = CapabilityHandlerRegistry()
    perm_service = CapabilityPermissionService(
        principal_policy_ceilings={
            "trusted-investigator": frozenset(
                {Permission.READ_TRANSACTION, Permission.READ_EVIDENCE}
            ),
            "limited-reader": frozenset({Permission.READ_TRANSACTION}),
        }
    )
    agent_svc = AgentRegistryService(sf)
    cap_svc = CapabilityRegistryService(sf)
    exec_svc = CapabilityExecutionService(
        sf, handlers, permission_service=perm_service
    )

    agent_svc.register_agent(
        RegisterAgentRequest(
            agent_id="perm-agent",
            name="Perm Agent",
            description="Permission tests",
            agent_type="INVESTIGATOR",
            version="1.0.0",
        )
    )
    cap_svc.register_capability(
        RegisterCapabilityRequest(
            capability_id="evidence_summarization",
            name="Evidence Summarization",
            description="Requires READ_TRANSACTION + READ_EVIDENCE",
            version="1.0.0",
            input_schema=ECHO_IN,
            output_schema=ECHO_OUT,
            required_permissions=[
                Permission.READ_TRANSACTION,
                Permission.READ_EVIDENCE,
            ],
        )
    )
    cap_svc.register_capability(
        RegisterCapabilityRequest(
            capability_id="unassociated_cap",
            name="Unassociated Cap",
            description="Not bound to perm-agent",
            version="1.0.0",
            input_schema=ECHO_IN,
            output_schema=ECHO_OUT,
        )
    )
    cap_svc.associate_agent_capability(
        AssociateAgentCapabilityRequest(
            agent_id="perm-agent",
            capability_id="evidence_summarization",
            capability_version="1.0.0",
        )
    )
    handlers.register("evidence_summarization", "1.0.0", EchoAnalysisHandler())
    handlers.register("unassociated_cap", "1.0.0", EchoAnalysisHandler())
    return agent_svc, cap_svc, exec_svc


def test_authorized_and_unauthorized_principals_and_escalation_rejection(
    tmp_path: Path,
) -> None:
    _, _, exec_svc = _setup(tmp_path)

    authorized = ExecutionPrincipal(
        principal_id="trusted-investigator",
        principal_type="INTERNAL_SERVICE",
        permissions=frozenset({Permission.READ_TRANSACTION, Permission.READ_EVIDENCE}),
        issued_by="test-harness",
    )
    result = exec_svc.execute(
        CapabilityExecutionRequest(
            agent_id="perm-agent",
            capability_id="evidence_summarization",
            capability_version="1.0.0",
            input_payload={"txn_id": "t-1"},
        ),
        principal=authorized,
    )
    assert result.status == ExecutionStatus.SUCCEEDED
    assert result.caller_principal_id == "trusted-investigator"
    assert set(result.granted_permissions) == {
        Permission.READ_TRANSACTION,
        Permission.READ_EVIDENCE,
    }

    # Missing READ_EVIDENCE rejected
    insufficient = ExecutionPrincipal(
        principal_id="limited-reader",
        principal_type="INTERNAL_SERVICE",
        permissions=frozenset({Permission.READ_TRANSACTION}),
    )
    with pytest.raises(PermissionDeniedError):
        exec_svc.execute(
            CapabilityExecutionRequest(
                agent_id="perm-agent",
                capability_id="evidence_summarization",
                capability_version="1.0.0",
                input_payload={"txn_id": "t-2"},
            ),
            principal=insufficient,
        )

    # Self-asserted permission escalation exceeding configured ceiling rejected
    escalated = ExecutionPrincipal(
        principal_id="limited-reader",
        principal_type="INTERNAL_SERVICE",
        permissions=frozenset(
            {Permission.READ_TRANSACTION, Permission.READ_EVIDENCE}
        ),
    )
    with pytest.raises(PermissionDeniedError):
        exec_svc.execute(
            CapabilityExecutionRequest(
                agent_id="perm-agent",
                capability_id="evidence_summarization",
                capability_version="1.0.0",
                input_payload={"txn_id": "t-3"},
            ),
            principal=escalated,
        )

    # Unknown principal rejected
    rogue = ExecutionPrincipal(
        principal_id="rogue-caller",
        principal_type="TEST_PRINCIPAL",
        permissions=frozenset(Permission),
    )
    with pytest.raises(PermissionDeniedError):
        exec_svc.execute(
            CapabilityExecutionRequest(
                agent_id="perm-agent",
                capability_id="evidence_summarization",
                capability_version="1.0.0",
                input_payload={"txn_id": "t-4"},
            ),
            principal=rogue,
        )

    # Request schema forbids caller-supplied permission fields
    with pytest.raises(ValidationError):
        CapabilityExecutionRequest(  # type: ignore[call-arg]
            agent_id="perm-agent",
            capability_id="evidence_summarization",
            input_payload={"txn_id": "t-5"},
            granted_permissions=["READ_EVIDENCE"],
        )


def test_disabled_agent_disabled_capability_and_unassociated_blocked(
    tmp_path: Path,
) -> None:
    agent_svc, cap_svc, exec_svc = _setup(tmp_path)
    principal = ExecutionPrincipal(
        principal_id="trusted-investigator",
        principal_type="INTERNAL_SERVICE",
        permissions=frozenset({Permission.READ_TRANSACTION, Permission.READ_EVIDENCE}),
    )

    # Unassociated capability blocked
    with pytest.raises(CapabilityAssociationError):
        exec_svc.execute(
            CapabilityExecutionRequest(
                agent_id="perm-agent",
                capability_id="unassociated_cap",
                capability_version="1.0.0",
                input_payload={"txn_id": "t-1"},
            ),
            principal=principal,
        )

    # Disabled capability blocked
    cap_svc.disable_capability("evidence_summarization", "1.0.0")
    with pytest.raises(CapabilityDisabledError):
        exec_svc.execute(
            CapabilityExecutionRequest(
                agent_id="perm-agent",
                capability_id="evidence_summarization",
                capability_version="1.0.0",
                input_payload={"txn_id": "t-1"},
            ),
            principal=principal,
        )
    cap_svc.enable_capability("evidence_summarization", "1.0.0")

    # Disabled agent blocked
    agent_svc.disable_agent("perm-agent")
    with pytest.raises(AgentInactiveError):
        exec_svc.execute(
            CapabilityExecutionRequest(
                agent_id="perm-agent",
                capability_id="evidence_summarization",
                capability_version="1.0.0",
                input_payload={"txn_id": "t-1"},
            ),
            principal=principal,
        )


def test_cancellation_authorization_owner_admin_and_unrelated(tmp_path: Path) -> None:
    db_file = tmp_path / "registry_cancel_auth.db"
    engine = create_db_engine(f"sqlite:///{db_file}")
    init_db(engine)
    sf = create_session_factory(engine)
    handlers = CapabilityHandlerRegistry()
    perm_service = CapabilityPermissionService(
        admin_principal_ids={"admin-override"}
    )
    agent_svc = AgentRegistryService(sf)
    cap_svc = CapabilityRegistryService(sf)
    exec_svc = CapabilityExecutionService(
        sf, handlers, permission_service=perm_service
    )

    agent_svc.register_agent(
        RegisterAgentRequest(
            agent_id="cancel-agent",
            name="Cancel Agent",
            description="Cancel auth tests",
            agent_type="INVESTIGATOR",
            version="1.0.0",
        )
    )
    cap_svc.register_capability(
        RegisterCapabilityRequest(
            capability_id="cancel_cap",
            name="Cancel Cap",
            description="Echo",
            version="1.0.0",
            input_schema=ECHO_IN,
            output_schema=ECHO_OUT,
            required_permissions=[Permission.READ_TRANSACTION],
        )
    )
    cap_svc.associate_agent_capability(
        AssociateAgentCapabilityRequest(
            agent_id="cancel-agent",
            capability_id="cancel_cap",
            capability_version="1.0.0",
        )
    )

    from datetime import datetime, timezone
    from app.registry.models import CapabilityExecution

    owner = ExecutionPrincipal(
        principal_id="owner-1",
        principal_type="INTERNAL_SERVICE",
        permissions=frozenset({Permission.READ_TRANSACTION}),
    )
    unrelated = ExecutionPrincipal(
        principal_id="unrelated-2",
        principal_type="INTERNAL_SERVICE",
        permissions=frozenset({Permission.READ_TRANSACTION}),
    )
    admin = ExecutionPrincipal(
        principal_id="admin-override",
        principal_type="ADMIN_SERVICE",
        permissions=frozenset({Permission.READ_TRANSACTION}),
    )

    # Create two PENDING executions owned by owner-1
    session = sf()
    try:
        for eid in ("exec-pending-owner", "exec-pending-admin"):
            session.add(
                CapabilityExecution(
                    execution_id=eid,
                    agent_id="cancel-agent",
                    agent_version="1.0.0",
                    capability_id="cancel_cap",
                    capability_version="1.0.0",
                    handler_key="m4_echo_analysis",
                    handler_version="1.0.0",
                    input_payload_json={"txn_id": "t-1"},
                    status="PENDING",
                    correlation_id=f"corr-{eid}",
                    request_fingerprint="fp",
                    caller_principal_id="owner-1",
                    caller_principal_type="INTERNAL_SERVICE",
                    caller_issued_by="suite",
                    granted_permissions_json=["READ_TRANSACTION"],
                    required_permissions_json=["READ_TRANSACTION"],
                    created_at=datetime.now(timezone.utc),
                )
            )
        session.commit()
    finally:
        session.close()

    # Unrelated principal rejected without mutating state
    with pytest.raises(PermissionDeniedError):
        exec_svc.cancel_execution("exec-pending-owner", principal=unrelated)
    assert exec_svc.get_execution("exec-pending-owner").status == ExecutionStatus.PENDING

    # Owner cancels own execution
    res_owner = exec_svc.cancel_execution("exec-pending-owner", principal=owner)
    assert res_owner.status == ExecutionStatus.CANCELLED

    # Configured administrative override cancels another principal's execution
    res_admin = exec_svc.cancel_execution(
        "exec-pending-admin", principal=admin, reason="Admin emergency stop"
    )
    assert res_admin.status == ExecutionStatus.CANCELLED
