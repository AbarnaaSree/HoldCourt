"""Tests for AgentRegistryService lifecycle, uniqueness, and persistence."""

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
    AgentNotFoundError,
    DuplicateAgentError,
    InvalidLifecycleTransitionError,
)
from app.registry.service import AgentRegistryService  # noqa: E402
from app.schemas.registry import (  # noqa: E402
    AgentStatus,
    RegisterAgentRequest,
    UpdateAgentConfigRequest,
    UpdateAgentStatusRequest,
)


def _setup(tmp_path: Path) -> AgentRegistryService:
    db_file = tmp_path / "registry_agents.db"
    engine = create_db_engine(f"sqlite:///{db_file}")
    init_db(engine)
    return AgentRegistryService(create_session_factory(engine))


def test_register_retrieve_and_list_agents(tmp_path: Path) -> None:
    svc = _setup(tmp_path)
    created = svc.register_agent(
        RegisterAgentRequest(
            agent_id="agent-velocity-1",
            name="Buyer Velocity Analyzer",
            description="Deterministic placeholder registration for velocity analysis.",
            agent_type="INVESTIGATOR",
            version="1.0.0",
            config={"max_window_hours": 24},
            metadata={"team": "risk-intel"},
        )
    )
    assert created.agent_id == "agent-velocity-1"
    assert created.status == AgentStatus.ACTIVE
    assert created.registered_at.tzinfo is not None

    svc.register_agent(
        RegisterAgentRequest(
            agent_id="agent-delivery-1",
            name="Delivery Evidence Analyzer",
            description="Deterministic placeholder registration for delivery checks.",
            agent_type="EVIDENCE_REVIEWER",
            version="1.0.0",
            status=AgentStatus.DISABLED,
        )
    )

    fetched = svc.get_agent("agent-velocity-1")
    assert fetched.name == "Buyer Velocity Analyzer"
    assert len(svc.list_agents()) == 2
    assert len(svc.list_agents(status=AgentStatus.ACTIVE)) == 1
    assert len(svc.list_agents(agent_type="EVIDENCE_REVIEWER")) == 1


def test_reject_duplicate_agent_id_or_name(tmp_path: Path) -> None:
    svc = _setup(tmp_path)
    svc.register_agent(
        RegisterAgentRequest(
            agent_id="agent-1",
            name="Unique Agent Name",
            description="First agent",
            agent_type="INVESTIGATOR",
            version="1.0.0",
        )
    )
    with pytest.raises(DuplicateAgentError):
        svc.register_agent(
            RegisterAgentRequest(
                agent_id="agent-1",
                name="Different Name",
                description="Duplicate ID",
                agent_type="INVESTIGATOR",
                version="1.0.0",
            )
        )
    with pytest.raises(DuplicateAgentError):
        svc.register_agent(
            RegisterAgentRequest(
                agent_id="agent-2",
                name="Unique Agent Name",
                description="Duplicate name",
                agent_type="INVESTIGATOR",
                version="1.0.0",
            )
        )


def test_agent_disable_enable_deprecation_and_config_updates(tmp_path: Path) -> None:
    svc = _setup(tmp_path)
    svc.register_agent(
        RegisterAgentRequest(
            agent_id="agent-life",
            name="Lifecycle Agent",
            description="Tests lifecycle transitions",
            agent_type="INVESTIGATOR",
            version="1.0.0",
        )
    )
    disabled = svc.disable_agent("agent-life", reason="Maintenance pause")
    assert disabled.status == AgentStatus.DISABLED
    assert disabled.metadata["last_status_reason"] == "Maintenance pause"

    enabled = svc.enable_agent("agent-life", reason="Resumed")
    assert enabled.status == AgentStatus.ACTIVE

    updated = svc.update_agent_config(
        "agent-life",
        UpdateAgentConfigRequest(config={"threshold": 5}),
    )
    assert updated.config == {"threshold": 5}

    deprecated = svc.update_agent_status(
        "agent-life",
        UpdateAgentStatusRequest(status=AgentStatus.DEPRECATED, reason="Retired"),
    )
    assert deprecated.status == AgentStatus.DEPRECATED

    with pytest.raises(InvalidLifecycleTransitionError):
        svc.enable_agent("agent-life")
    with pytest.raises(InvalidLifecycleTransitionError):
        svc.update_agent_config("agent-life", UpdateAgentConfigRequest(config={"x": 1}))


def test_missing_agent_raises_not_found(tmp_path: Path) -> None:
    svc = _setup(tmp_path)
    with pytest.raises(AgentNotFoundError):
        svc.get_agent("does-not-exist")
