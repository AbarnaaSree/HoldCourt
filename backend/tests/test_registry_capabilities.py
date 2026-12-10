"""Tests for CapabilityRegistryService, versioning, associations, and discovery."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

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
    CapabilityNotFoundError,
    DuplicateCapabilityError,
)
from app.registry.service import (  # noqa: E402
    AgentRegistryService,
    CapabilityRegistryService,
)
from app.schemas.registry import (  # noqa: E402
    AgentStatus,
    AssociateAgentCapabilityRequest,
    Permission,
    RegisterAgentRequest,
    RegisterCapabilityRequest,
    UpdateAgentStatusRequest,
)

SIMPLE_IN_SCHEMA = {
    "type": "object",
    "properties": {"transaction_id": {"type": "string", "minLength": 1}},
    "required": ["transaction_id"],
    "additionalProperties": False,
}

SIMPLE_OUT_SCHEMA = {
    "type": "object",
    "properties": {"status": {"type": "string"}},
    "required": ["status"],
    "additionalProperties": False,
}


def _setup(tmp_path: Path) -> tuple[AgentRegistryService, CapabilityRegistryService]:
    db_file = tmp_path / "registry_caps.db"
    engine = create_db_engine(f"sqlite:///{db_file}")
    init_db(engine)
    sf = create_session_factory(engine)
    return AgentRegistryService(sf), CapabilityRegistryService(sf)


def test_register_multiple_capability_versions_and_reject_duplicates(tmp_path: Path) -> None:
    _, cap_svc = _setup(tmp_path)
    v1 = cap_svc.register_capability(
        RegisterCapabilityRequest(
            capability_id="buyer_velocity_analysis",
            name="Buyer Velocity Analysis",
            description="v1 capability contract",
            version="1.0.0",
            input_schema=SIMPLE_IN_SCHEMA,
            output_schema=SIMPLE_OUT_SCHEMA,
            required_permissions=[Permission.READ_TRANSACTION, Permission.READ_BUYER_HISTORY],
            timeout_seconds=10,
        )
    )
    v2 = cap_svc.register_capability(
        RegisterCapabilityRequest(
            capability_id="buyer_velocity_analysis",
            name="Buyer Velocity Analysis",
            description="v2 capability contract",
            version="2.0.0",
            input_schema=SIMPLE_IN_SCHEMA,
            output_schema=SIMPLE_OUT_SCHEMA,
            required_permissions=[Permission.READ_TRANSACTION],
            timeout_seconds=15,
        )
    )
    assert v1.version == "1.0.0"
    assert v2.version == "2.0.0"
    assert len(cap_svc.list_capabilities(capability_id="buyer_velocity_analysis")) == 2

    with pytest.raises(DuplicateCapabilityError):
        cap_svc.register_capability(
            RegisterCapabilityRequest(
                capability_id="buyer_velocity_analysis",
                name="Another Name",
                description="duplicate id+version",
                version="1.0.0",
                input_schema=SIMPLE_IN_SCHEMA,
                output_schema=SIMPLE_OUT_SCHEMA,
            )
        )

    with pytest.raises(DuplicateCapabilityError):
        cap_svc.register_capability(
            RegisterCapabilityRequest(
                capability_id="other_capability_id",
                name="Buyer Velocity Analysis",
                description="duplicate name+version",
                version="1.0.0",
                input_schema=SIMPLE_IN_SCHEMA,
                output_schema=SIMPLE_OUT_SCHEMA,
            )
        )


def test_associations_soft_disable_and_discovery(tmp_path: Path) -> None:
    agent_svc, cap_svc = _setup(tmp_path)
    agent_svc.register_agent(
        RegisterAgentRequest(
            agent_id="agent-a",
            name="Agent A",
            description="Active agent",
            agent_type="INVESTIGATOR",
            version="1.0.0",
        )
    )
    agent_svc.register_agent(
        RegisterAgentRequest(
            agent_id="agent-b",
            name="Agent B",
            description="Disabled agent",
            agent_type="INVESTIGATOR",
            version="1.0.0",
            status=AgentStatus.DISABLED,
        )
    )
    agent_svc.register_agent(
        RegisterAgentRequest(
            agent_id="agent-dep",
            name="Agent Deprecated",
            description="Deprecated agent",
            agent_type="INVESTIGATOR",
            version="1.0.0",
        )
    )
    agent_svc.update_agent_status(
        "agent-dep", UpdateAgentStatusRequest(status=AgentStatus.DEPRECATED)
    )

    cap_svc.register_capability(
        RegisterCapabilityRequest(
            capability_id="delivery_evidence_analysis",
            name="Delivery Evidence Analysis",
            description="Checks delivery logs",
            version="1.0.0",
            input_schema=SIMPLE_IN_SCHEMA,
            output_schema=SIMPLE_OUT_SCHEMA,
            required_permissions=[Permission.ANALYZE_DELIVERY],
        )
    )

    assoc_a = cap_svc.associate_agent_capability(
        AssociateAgentCapabilityRequest(
            agent_id="agent-a",
            capability_id="delivery_evidence_analysis",
            capability_version="1.0.0",
            config_overrides={"strict": True},
        )
    )
    assert assoc_a.is_enabled is True
    cap_svc.associate_agent_capability(
        AssociateAgentCapabilityRequest(
            agent_id="agent-b",
            capability_id="delivery_evidence_analysis",
            capability_version="1.0.0",
        )
    )

    # Deprecated agent cannot associate
    with pytest.raises(AgentInactiveError):
        cap_svc.associate_agent_capability(
            AssociateAgentCapabilityRequest(
                agent_id="agent-dep",
                capability_id="delivery_evidence_analysis",
                capability_version="1.0.0",
            )
        )

    # Duplicate or missing capability rejected
    with pytest.raises(CapabilityAssociationError):
        cap_svc.associate_agent_capability(
            AssociateAgentCapabilityRequest(
                agent_id="agent-a",
                capability_id="delivery_evidence_analysis",
                capability_version="1.0.0",
            )
        )
    with pytest.raises(CapabilityNotFoundError):
        cap_svc.associate_agent_capability(
            AssociateAgentCapabilityRequest(
                agent_id="agent-a",
                capability_id="missing_cap",
                capability_version="1.0.0",
            )
        )

    # Active discovery excludes disabled agent-b
    active = cap_svc.discover_agents_for_capability(
        "delivery_evidence_analysis", capability_version="1.0.0", only_active=True
    )
    assert [a.agent_id for a in active] == ["agent-a"]
    all_bound = cap_svc.discover_agents_for_capability(
        "delivery_evidence_analysis", capability_version="1.0.0", only_active=False
    )
    assert {a.agent_id for a in all_bound} == {"agent-a", "agent-b"}

    # Soft-disable association preserves record and removes from active discovery
    soft_disabled = cap_svc.disable_agent_capability(
        "agent-a", "delivery_evidence_analysis", "1.0.0"
    )
    assert soft_disabled.is_enabled is False
    assert soft_disabled.disabled_at is not None
    assert (
        cap_svc.discover_agents_for_capability(
            "delivery_evidence_analysis", capability_version="1.0.0", only_active=True
        )
        == []
    )
    assert len(cap_svc.list_agent_capabilities("agent-a")) == 1

    # Re-enable association, then disable capability
    cap_svc.enable_agent_capability("agent-a", "delivery_evidence_analysis", "1.0.0")
    cap_svc.disable_capability("delivery_evidence_analysis", "1.0.0")
    assert (
        cap_svc.discover_agents_for_capability(
            "delivery_evidence_analysis", capability_version="1.0.0", only_active=True
        )
        == []
    )
