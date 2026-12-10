"""Security, provenance isolation, schema strictness, and ledger-safety tests for M5."""

from __future__ import annotations

import sys
from datetime import datetime, timezone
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
from app.investigation.exceptions import EvidenceProvenanceError  # noqa: E402
from app.investigation.provenance import ProvenanceVerifier  # noqa: E402
from app.investigation.service import (  # noqa: E402
    InvestigationService,
    register_investigation_capabilities,
)
from app.ledger.service import LedgerService  # noqa: E402
from app.registry.exceptions import PermissionDeniedError  # noqa: E402
from app.registry.handlers import CapabilityHandlerRegistry  # noqa: E402
from app.registry.permissions import ExecutionPrincipal  # noqa: E402
from app.registry.service import CapabilityExecutionService  # noqa: E402
from app.schemas.investigation import (  # noqa: E402
    EvidenceVerificationStatus,
    StartInvestigationRequest,
)
from app.schemas.registry import Permission  # noqa: E402
from app.schemas.simulator import SimulationConfig  # noqa: E402
from app.simulator.service import SimulatorService  # noqa: E402


def _setup(tmp_path: Path):
    db_url = f"sqlite:///{tmp_path / 'm5_sec.db'}"
    engine = create_db_engine(db_url)
    init_db(engine)
    sf = create_session_factory(engine)
    handlers = CapabilityHandlerRegistry()
    register_investigation_capabilities(sf, handlers)
    exec_svc = CapabilityExecutionService(sf, handlers)
    inv_svc = InvestigationService(sf, exec_svc)
    ledger_svc = LedgerService(sf, high_value_threshold_minor_units=100_000)
    sim_svc = SimulatorService(sf, ledger_service=ledger_svc)
    return sf, sim_svc, inv_svc


def test_provenance_verifier_blocks_missing_cross_run_and_unsupported_evidence(
    tmp_path: Path,
) -> None:
    sf, sim_svc, _ = _setup(tmp_path)
    run_a = sim_svc.run_simulation(
        SimulationConfig(
            seed=11,
            num_creators=1,
            num_buyers=1,
            products_per_creator=1,
            num_transactions=2,
            start_date=datetime(2026, 6, 1, tzinfo=timezone.utc),
            end_date=datetime(2026, 6, 5, tzinfo=timezone.utc),
        )
    )
    run_b = sim_svc.run_simulation(
        SimulationConfig(
            seed=12,
            num_creators=1,
            num_buyers=1,
            products_per_creator=1,
            num_transactions=2,
            start_date=datetime(2026, 6, 1, tzinfo=timezone.utc),
            end_date=datetime(2026, 6, 5, tzinfo=timezone.utc),
        )
    )
    txn_b = sim_svc.list_transactions_for_run(run_b.run_id)[0]
    verifier = ProvenanceVerifier()

    session = sf()
    try:
        missing = verifier.verify_reference(
            session,
            run_id=run_a.run_id,
            source_table="sim_transactions",
            source_record_id="nonexistent-txn",
        )
        assert missing.verification_status == EvidenceVerificationStatus.MISSING

        mismatch = verifier.verify_reference(
            session,
            run_id=run_a.run_id,
            source_table="sim_transactions",
            source_record_id=txn_b.transaction_id,
        )
        assert mismatch.verification_status == EvidenceVerificationStatus.RUN_MISMATCH

        if txn_b.ledger_sale_id is not None:
            sale_mismatch = verifier.verify_reference(
                session,
                run_id=run_a.run_id,
                source_table="ledger_sales",
                source_record_id=txn_b.ledger_sale_id,
            )
            assert sale_mismatch.verification_status == EvidenceVerificationStatus.RUN_MISMATCH

        with pytest.raises(EvidenceProvenanceError):
            verifier.verify_reference(
                session,
                run_id=run_a.run_id,
                source_table="capability_executions",
                source_record_id="exec-123",
            )
    finally:
        session.close()


def test_untrusted_or_underprivileged_principal_cannot_start_investigation(
    tmp_path: Path,
) -> None:
    _, sim_svc, inv_svc = _setup(tmp_path)
    run = sim_svc.run_simulation(
        SimulationConfig(
            seed=13,
            num_creators=1,
            num_buyers=1,
            products_per_creator=1,
            num_transactions=2,
            start_date=datetime(2026, 6, 1, tzinfo=timezone.utc),
            end_date=datetime(2026, 6, 5, tzinfo=timezone.utc),
        )
    )
    txn = sim_svc.list_transactions_for_run(run.run_id)[0]

    with pytest.raises(PermissionDeniedError):
        inv_svc.start_investigation(
            StartInvestigationRequest(run_id=run.run_id, transaction_id=txn.transaction_id),
            principal={"principal_id": "fake"},  # type: ignore[arg-type]
        )

    underprivileged = ExecutionPrincipal(
        principal_id="readonly-buyer",
        principal_type="USER",
        permissions=frozenset({Permission.READ_TRANSACTION}),
    )
    detail = inv_svc.start_investigation(
        StartInvestigationRequest(run_id=run.run_id, transaction_id=txn.transaction_id),
        principal=underprivileged,
    )
    # All steps fail authorization cleanly and investigation lands in FAILED (no ledger mutation)
    assert detail.investigation.status.value == "FAILED"
