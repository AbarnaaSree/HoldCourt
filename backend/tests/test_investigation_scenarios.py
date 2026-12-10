"""Tests verifying M5 detects observable suspicious vs normal signals without reading scenario labels."""

from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.database.session import (  # noqa: E402
    create_db_engine,
    create_session_factory,
    init_db,
)
from app.investigation.service import (  # noqa: E402
    InvestigationService,
    register_investigation_capabilities,
)
from app.ledger.service import LedgerService  # noqa: E402
from app.registry.handlers import CapabilityHandlerRegistry  # noqa: E402
from app.registry.permissions import ExecutionPrincipal  # noqa: E402
from app.registry.service import CapabilityExecutionService  # noqa: E402
from app.schemas.investigation import (  # noqa: E402
    InvestigationStatus,
    RiskBand,
    StartInvestigationRequest,
)
from app.schemas.registry import Permission  # noqa: E402
from app.schemas.simulator import (  # noqa: E402
    ScenarioType,
    SimulationConfig,
    SuspiciousIntensity,
)
from app.simulator.models import SimScenario, SimTransaction  # noqa: E402
from app.simulator.service import SimulatorService  # noqa: E402


def _principal() -> ExecutionPrincipal:
    return ExecutionPrincipal(
        principal_id="inv-orch-scenarios",
        principal_type="SYSTEM_ORCHESTRATOR",
        permissions=frozenset(
            {
                Permission.READ_TRANSACTION,
                Permission.READ_EVIDENCE,
                Permission.READ_BUYER_HISTORY,
                Permission.READ_CREATOR_HISTORY,
                Permission.ANALYZE_DELIVERY,
                Permission.ANALYZE_REFUNDS,
                Permission.PROPOSE_DECISION,
                Permission.ANALYZE_RISK,
            }
        ),
        issued_by="test-harness",
    )


def _setup(tmp_path: Path):
    db_url = f"sqlite:///{tmp_path / 'm5_scenarios.db'}"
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


def test_detects_observable_signals_across_suspicious_and_normal_scenarios(
    tmp_path: Path,
) -> None:
    sf, sim_svc, inv_svc = _setup(tmp_path)
    sim_run = sim_svc.run_simulation(
        SimulationConfig(
            seed=2026,
            num_creators=3,
            num_buyers=6,
            products_per_creator=3,
            num_transactions=32,
            scenario_distribution={
                ScenarioType.NORMAL_SINGLE_PURCHASE: 4,
                ScenarioType.SUSPICIOUS_CARD_TESTING: 4,
                ScenarioType.SUSPICIOUS_VELOCITY_SPIKE: 5,
                ScenarioType.SUSPICIOUS_REFUND_ABUSE: 4,
                ScenarioType.SUSPICIOUS_DELIVERY_ANOMALY: 3,
                ScenarioType.SUSPICIOUS_REPEATED_DOWNLOADS: 3,
                ScenarioType.SUSPICIOUS_SHARED_BUYER_SIGNALS: 4,
                ScenarioType.SUSPICIOUS_NEW_ACCOUNT_SPIKE: 3,
                ScenarioType.SUSPICIOUS_UNUSUAL_AMOUNT: 2,
            },
            start_date=datetime(2026, 3, 1, tzinfo=timezone.utc),
            end_date=datetime(2026, 3, 30, tzinfo=timezone.utc),
            suspicious_intensity=SuspiciousIntensity.HIGH,
        )
    )

    # Map transactions by scenario type solely for test assertions
    session = sf()
    try:
        scenarios = {
            s.scenario_id: ScenarioType(s.scenario_type)
            for s in session.query(SimScenario).filter(SimScenario.run_id == sim_run.run_id).all()
        }
        txns = session.query(SimTransaction).filter(SimTransaction.run_id == sim_run.run_id).all()
        by_type: dict[ScenarioType, list[SimTransaction]] = {}
        for t in txns:
            by_type.setdefault(scenarios[t.scenario_id], []).append(t)
    finally:
        session.close()

    expected_codes_by_scenario = {
        ScenarioType.SUSPICIOUS_CARD_TESTING: "CARD_TESTING_BURST",
        ScenarioType.SUSPICIOUS_VELOCITY_SPIKE: "CREATOR_VELOCITY_SPIKE",
        ScenarioType.SUSPICIOUS_REFUND_ABUSE: "REPEAT_REFUND_PATTERN",
        ScenarioType.SUSPICIOUS_DELIVERY_ANOMALY: "MISSING_DELIVERY_EVIDENCE",
        ScenarioType.SUSPICIOUS_REPEATED_DOWNLOADS: "EXCESSIVE_DOWNLOAD_COUNT",
        ScenarioType.SUSPICIOUS_SHARED_BUYER_SIGNALS: "SHARED_DEVICE_ACROSS_BUYERS",
        ScenarioType.SUSPICIOUS_NEW_ACCOUNT_SPIKE: "NEW_ACCOUNT_RAPID_PURCHASES",
        ScenarioType.SUSPICIOUS_UNUSUAL_AMOUNT: "AMOUNT_OUTLIER_DETECTED",
    }

    for stype, expected_code in expected_codes_by_scenario.items():
        target_txn = by_type[stype][0]
        detail = inv_svc.start_investigation(
            StartInvestigationRequest(
                run_id=sim_run.run_id,
                transaction_id=target_txn.transaction_id,
                idempotency_key=f"scen-{stype.value}",
            ),
            principal=_principal(),
        )
        assert detail.investigation.status == InvestigationStatus.COMPLETED
        assert detail.report is not None
        codes = {f.finding_code for f in detail.findings}
        assert expected_code in codes, f"Expected {expected_code} for {stype.value}, got {codes}"
        assert detail.report.risk_score > 0
        # Ensure scenario labels are never echoed into report or findings
        for f in detail.findings:
            assert stype.value not in f.summary

    normal_txn = by_type[ScenarioType.NORMAL_SINGLE_PURCHASE][0]
    normal_detail = inv_svc.start_investigation(
        StartInvestigationRequest(
            run_id=sim_run.run_id,
            transaction_id=normal_txn.transaction_id,
            idempotency_key="scen-normal-1",
        ),
        principal=_principal(),
    )
    assert normal_detail.investigation.status == InvestigationStatus.COMPLETED
    assert normal_detail.report is not None
    assert normal_detail.report.risk_band in (RiskBand.MINIMAL, RiskBand.LOW)


def test_analyzers_do_not_depend_on_scenario_metadata_labels(tmp_path: Path) -> None:
    """Scrubbing scenario_type/is_suspicious_pattern from metadata/scenarios leaves investigation identical."""
    sf, sim_svc, inv_svc = _setup(tmp_path)
    sim_run = sim_svc.run_simulation(
        SimulationConfig(
            seed=99,
            num_creators=2,
            num_buyers=3,
            products_per_creator=2,
            num_transactions=6,
            scenario_distribution={
                ScenarioType.SUSPICIOUS_DELIVERY_ANOMALY: 2,
                ScenarioType.NORMAL_SINGLE_PURCHASE: 4,
            },
            start_date=datetime(2026, 4, 1, tzinfo=timezone.utc),
            end_date=datetime(2026, 4, 15, tzinfo=timezone.utc),
        )
    )

    session = sf()
    try:
        scenarios = {
            s.scenario_id: s
            for s in session.query(SimScenario).filter(SimScenario.run_id == sim_run.run_id).all()
        }
        txns = session.query(SimTransaction).filter(SimTransaction.run_id == sim_run.run_id).all()
        anomaly_txn = next(
            t
            for t in txns
            if scenarios[t.scenario_id].scenario_type
            == ScenarioType.SUSPICIOUS_DELIVERY_ANOMALY.value
        )
        # Overwrite metadata_json on transaction and scenario label to look completely benign
        anomaly_txn.metadata_json = {"is_synthetic": True, "scenario_type": "NORMAL_SINGLE_PURCHASE"}
        scenarios[anomaly_txn.scenario_id].is_suspicious_pattern = False
        session.commit()
    finally:
        session.close()

    detail = inv_svc.start_investigation(
        StartInvestigationRequest(
            run_id=sim_run.run_id,
            transaction_id=anomaly_txn.transaction_id,
            idempotency_key="label-scrubbed-1",
        ),
        principal=_principal(),
    )
    assert detail.report is not None
    assert any(f.finding_code == "MISSING_DELIVERY_EVIDENCE" for f in detail.findings)
