"""Tests covering all five normal and eight suspicious synthetic scenarios."""

from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.database.session import (  # noqa: E402
    create_db_engine,
    create_session_factory,
    init_db,
)
from app.ledger.service import LedgerService  # noqa: E402
from app.schemas.simulator import (  # noqa: E402
    ScenarioType,
    SimulationConfig,
    SuspiciousIntensity,
)
from app.simulator.models import SimTransactionStatus  # noqa: E402
from app.simulator.scenarios import (  # noqa: E402
    NORMAL_SCENARIO_TYPES,
    SUSPICIOUS_SCENARIO_TYPES,
)
from app.simulator.service import SimulatorService  # noqa: E402

START = datetime(2026, 7, 1, 0, 0, 0, tzinfo=timezone.utc)
END = START + timedelta(days=10)


def _setup_services(tmp_path: Path, *, threshold: int = 500_000) -> SimulatorService:
    db_file = tmp_path / "sim_scenarios.db"
    engine = create_db_engine(f"sqlite:///{db_file}")
    init_db(engine)
    session_factory = create_session_factory(engine)
    ledger_service = LedgerService(
        session_factory, high_value_threshold_minor_units=threshold
    )
    return SimulatorService(session_factory, ledger_service)


def test_all_five_normal_scenarios_produce_expected_signals(tmp_path: Path) -> None:
    sim = _setup_services(tmp_path)
    summary = sim.generate_normal_transactions(
        seed=11,
        num_transactions=10,
        start_date=START,
        end_date=END,
        run_id="run-normal-all",
    )

    assert summary.total_transaction_attempts == 10
    assert summary.failed_attempts == 0
    assert summary.successful_purchases == 10
    assert summary.ledger_recorded_sales == 10

    scenarios = sim.list_scenarios_for_run("run-normal-all")
    found_types = {s.scenario_type for s in scenarios}
    assert found_types == set(NORMAL_SCENARIO_TYPES)

    for scenario in scenarios:
        assert scenario.is_suspicious_pattern is False
        assert scenario.seed == 11
        assert len(scenario.expected_signals) > 0
        assert len(scenario.transaction_ids) == 2

    # Legitimate partial refund scenario generated refund records
    partial_ref_scen = next(
        s for s in scenarios if s.scenario_type == ScenarioType.NORMAL_LEGITIMATE_PARTIAL_REFUND
    )
    refunds_found = 0
    for txn_id in partial_ref_scen.transaction_ids:
        refunds = sim.list_refund_records(txn_id)
        refunds_found += len(refunds)
    assert refunds_found == 2


def test_all_eight_suspicious_scenarios_produce_observable_signals_not_fraud_labels(
    tmp_path: Path,
) -> None:
    sim = _setup_services(tmp_path, threshold=500_000)
    dist = {st: 3 for st in SUSPICIOUS_SCENARIO_TYPES}
    config = SimulationConfig(
        seed=99,
        num_creators=4,
        num_buyers=5,
        products_per_creator=2,
        num_transactions=sum(dist.values()),
        scenario_distribution=dist,
        start_date=START,
        end_date=END,
        currency="INR",
        min_amount_minor_units=10_000,
        max_amount_minor_units=50_000,
        suspicious_intensity=SuspiciousIntensity.HIGH,
    )
    summary = sim.run_simulation(config, run_id="run-suspicious-all")
    assert summary.total_transaction_attempts == 24

    scenarios = sim.list_scenarios_for_run("run-suspicious-all")
    assert {s.scenario_type for s in scenarios} == set(SUSPICIOUS_SCENARIO_TYPES)

    by_type = {s.scenario_type: s for s in scenarios}

    # 1. Card testing includes failed attempts + short window + probe purchase
    card_txns = sim.list_transactions_by_scenario(
        by_type[ScenarioType.SUSPICIOUS_CARD_TESTING].scenario_id
    )
    assert any(t.status == SimTransactionStatus.FAILED_ATTEMPT for t in card_txns)
    assert any(t.status == SimTransactionStatus.RECORDED for t in card_txns)

    # 2. Velocity spike concentrates transactions on one creator in a tight window
    vel_txns = sim.list_transactions_by_scenario(
        by_type[ScenarioType.SUSPICIOUS_VELOCITY_SPIKE].scenario_id
    )
    assert len({t.creator_id for t in vel_txns}) == 1
    vel_times = [t.occurred_at for t in vel_txns]
    assert (max(vel_times) - min(vel_times)) <= timedelta(minutes=10)

    # 3. Refund abuse generates refund requests
    ref_txns = sim.list_transactions_by_scenario(
        by_type[ScenarioType.SUSPICIOUS_REFUND_ABUSE].scenario_id
    )
    assert all(len(sim.list_refund_records(t.transaction_id)) == 1 for t in ref_txns)

    # 4. Delivery anomaly has paid transactions with zero delivery events
    anom_txns = sim.list_transactions_by_scenario(
        by_type[ScenarioType.SUSPICIOUS_DELIVERY_ANOMALY].scenario_id
    )
    assert all(t.status == SimTransactionStatus.RECORDED for t in anom_txns)
    assert all(len(sim.list_delivery_history(t.transaction_id)) == 0 for t in anom_txns)

    # 5. Repeated downloads records high download_count
    rep_txns = sim.list_transactions_by_scenario(
        by_type[ScenarioType.SUSPICIOUS_REPEATED_DOWNLOADS].scenario_id
    )
    for txn in rep_txns:
        deliveries = sim.list_delivery_history(txn.transaction_id)
        assert len(deliveries) == 1
        assert deliveries[0].download_count >= 30

    # 6. Shared buyer signals: distinct buyers share device_id & synthetic_ip
    shared_txns = sim.list_transactions_by_scenario(
        by_type[ScenarioType.SUSPICIOUS_SHARED_BUYER_SIGNALS].scenario_id
    )
    assert len({t.buyer_id for t in shared_txns}) >= 2
    shared_ips = {
        sim.list_delivery_history(t.transaction_id)[0].synthetic_ip
        for t in shared_txns
    }
    shared_devs = {
        sim.list_delivery_history(t.transaction_id)[0].device_id
        for t in shared_txns
    }
    assert len(shared_ips) == 1
    assert len(shared_devs) == 1

    # 7. New account spike has short buyer_account_age_minutes
    new_acct_txns = sim.list_transactions_by_scenario(
        by_type[ScenarioType.SUSPICIOUS_NEW_ACCOUNT_SPIKE].scenario_id
    )
    assert all(t.metadata["buyer_account_age_minutes"] <= 60 for t in new_acct_txns)

    # 8. Unusual amount creates high-priced outlier product matching transaction gross_amount
    unusual_txns = sim.list_transactions_by_scenario(
        by_type[ScenarioType.SUSPICIOUS_UNUSUAL_AMOUNT].scenario_id
    )
    assert all(t.gross_amount == 50_000 * 10 for t in unusual_txns)

    # Verify synthetic patterns are NOT labeled as confirmed fraud
    for txn in sim.list_transactions_for_run("run-suspicious-all"):
        assert txn.metadata["is_synthetic"] is True
        assert "is_fraud" not in txn.metadata
        assert "confirmed_fraud" not in txn.metadata
