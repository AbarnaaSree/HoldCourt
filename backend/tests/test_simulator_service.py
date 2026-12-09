"""Tests for simulator entities, DB constraints, and query services."""

from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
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
from app.ledger.service import LedgerService  # noqa: E402
from app.schemas.simulator import ScenarioType, SimulationConfig  # noqa: E402
from app.simulator.exceptions import (  # noqa: E402
    DuplicateSimulationRunError,
    InvalidSimulationConfigError,
    SimulationNotFoundError,
)
from app.simulator.models import (  # noqa: E402
    SimBuyer,
    SimCreator,
    SimDeliveryEvent,
    SimProduct,
    SimRefundRecord,
    SimRefundStatus,
    SimTransaction,
    SimTransactionStatus,
    SimulationRunStatus,
)
from app.simulator.repository import SimulatorRepository  # noqa: E402
from app.simulator.service import SimulatorService  # noqa: E402

START = datetime(2026, 7, 1, 0, 0, 0, tzinfo=timezone.utc)
END = START + timedelta(days=5)


def _setup(tmp_path: Path) -> tuple[object, SimulatorService]:
    db_file = tmp_path / "sim_service.db"
    engine = create_db_engine(f"sqlite:///{db_file}")
    init_db(engine)
    session_factory = create_session_factory(engine)
    ledger_service = LedgerService(
        session_factory, high_value_threshold_minor_units=200_000
    )
    return session_factory, SimulatorService(session_factory, ledger_service)


def test_same_seed_runs_persist_uniquely_without_pk_collisions(tmp_path: Path) -> None:
    _, sim = _setup(tmp_path)
    cfg = SimulationConfig(
        seed=555,
        num_creators=2,
        num_buyers=3,
        products_per_creator=2,
        num_transactions=6,
        start_date=START,
        end_date=END,
        currency="INR",
        min_amount_minor_units=5_000,
        max_amount_minor_units=25_000,
    )

    s1 = sim.run_simulation(cfg)
    s2 = sim.run_simulation(cfg)

    assert s1.run_id != s2.run_id
    assert s1.status == SimulationRunStatus.COMPLETED
    assert s2.status == SimulationRunStatus.COMPLETED
    assert s1.total_transaction_attempts == s2.total_transaction_attempts == 6

    t1 = sim.list_transactions_for_run(s1.run_id)
    t2 = sim.list_transactions_for_run(s2.run_id)
    assert [t.logical_id for t in t1] == [t.logical_id for t in t2]
    assert [t.gross_amount for t in t1] == [t.gross_amount for t in t2]
    assert [t.occurred_at for t in t1] == [t.occurred_at for t in t2]
    assert all(a.transaction_id != b.transaction_id for a, b in zip(t1, t2))


def test_duplicate_run_id_rejected(tmp_path: Path) -> None:
    _, sim = _setup(tmp_path)
    cfg = SimulationConfig(
        seed=1,
        num_creators=1,
        num_buyers=1,
        products_per_creator=1,
        num_transactions=1,
        start_date=START,
        end_date=END,
    )
    sim.run_simulation(cfg, run_id="fixed-run")
    with pytest.raises(DuplicateSimulationRunError):
        sim.run_simulation(cfg, run_id="fixed-run")


def test_database_enforces_product_ownership_on_transactions(tmp_path: Path) -> None:
    session_factory, sim = _setup(tmp_path)
    cfg = SimulationConfig(
        seed=7,
        num_creators=2,
        num_buyers=2,
        products_per_creator=1,
        num_transactions=2,
        scenario_distribution={ScenarioType.NORMAL_SINGLE_PURCHASE: 2},
        start_date=START,
        end_date=END,
    )
    summary = sim.run_simulation(cfg, run_id="ownership-run")

    session = session_factory()  # type: ignore[operator]
    try:
        repo = SimulatorRepository()
        creators = repo.list_creators_for_run(session, summary.run_id)
        buyers = repo.list_buyers_for_run(session, summary.run_id)
        products = repo.list_products_for_run(session, summary.run_id)
        scenarios = repo.list_scenarios_for_run(session, summary.run_id)

        prod_c1 = next(p for p in products if p.creator_id == creators[0].creator_id)
        other_creator = creators[1]

        # All persisted transactions match their product owner & product price
        for txn in repo.list_transactions_for_run(session, summary.run_id):
            product = repo.get_product(session, txn.product_id)
            assert product is not None
            assert txn.creator_id == product.creator_id
            assert txn.gross_amount == product.price_minor_units

        # Attempting to insert a transaction with mismatched creator_id fails at DB FK level
        session.add(
            SimTransaction(
                transaction_id="bad-owner-txn",
                run_id=summary.run_id,
                logical_id="bad-txn",
                buyer_id=buyers[0].buyer_id,
                creator_id=other_creator.creator_id,
                product_id=prod_c1.product_id,
                scenario_id=scenarios[0].scenario_id,
                gross_amount=prod_c1.price_minor_units,
                currency="INR",
                occurred_at=START,
                status=SimTransactionStatus.FAILED_ATTEMPT.value,
                idempotency_key="bad-owner-idem",
                metadata_json={},
            )
        )
        with pytest.raises(IntegrityError):
            session.commit()
        session.rollback()

        # Attempting to insert a transaction with mismatched gross_amount vs product price fails at DB FK level
        session.add(
            SimTransaction(
                transaction_id="bad-price-txn",
                run_id=summary.run_id,
                logical_id="bad-price",
                buyer_id=buyers[0].buyer_id,
                creator_id=prod_c1.creator_id,
                product_id=prod_c1.product_id,
                scenario_id=scenarios[0].scenario_id,
                gross_amount=prod_c1.price_minor_units + 100,
                currency=prod_c1.currency,
                occurred_at=START,
                status=SimTransactionStatus.FAILED_ATTEMPT.value,
                idempotency_key="bad-price-idem",
                metadata_json={},
            )
        )
        with pytest.raises(IntegrityError):
            session.commit()
    finally:
        session.rollback()
        session.close()


def test_transaction_count_semantics_and_synthetic_markers(tmp_path: Path) -> None:
    session_factory, sim = _setup(tmp_path)
    cfg = SimulationConfig(
        seed=33,
        num_creators=2,
        num_buyers=2,
        products_per_creator=2,
        num_transactions=5,
        scenario_distribution={ScenarioType.SUSPICIOUS_CARD_TESTING: 5},
        start_date=START,
        end_date=END,
    )
    summary = sim.run_simulation(cfg, run_id="counts-run")

    assert summary.total_transaction_attempts == 5
    assert summary.failed_attempts == 4
    assert summary.successful_purchases == 1
    assert summary.ledger_recorded_sales == 1
    assert summary.successful_purchases + summary.failed_attempts == summary.total_transaction_attempts
    assert summary.scenario_distribution == {ScenarioType.SUSPICIOUS_CARD_TESTING.value: 5}
    assert summary.pending_refund_requests == 0
    assert summary.rejected_refund_requests == 0
    assert summary.recorded_refunds == 0

    run_meta = sim.get_simulation_run("counts-run")
    assert run_meta.seed == 33
    assert run_meta.status == SimulationRunStatus.COMPLETED

    session = session_factory()  # type: ignore[operator]
    try:
        creators = session.query(SimCreator).all()
        buyers = session.query(SimBuyer).all()
        assert all(c.is_synthetic and c.synthetic_email.endswith("@synthetic.holdcourt.local") for c in creators)
        assert all(b.is_synthetic and b.synthetic_email.endswith("@synthetic.holdcourt.local") for b in buyers)
    finally:
        session.close()


def test_missing_run_or_transaction_raises_not_found(tmp_path: Path) -> None:
    _, sim = _setup(tmp_path)
    with pytest.raises(SimulationNotFoundError):
        sim.get_simulation_run("missing-run")
    with pytest.raises(SimulationNotFoundError):
        sim.list_delivery_history("missing-txn")
    with pytest.raises(SimulationNotFoundError):
        sim.list_generated_evidence("missing-txn")


def test_overlong_run_id_rejected(tmp_path: Path) -> None:
    _, sim = _setup(tmp_path)
    cfg = SimulationConfig(
        seed=1,
        num_creators=1,
        num_buyers=1,
        products_per_creator=1,
        num_transactions=1,
        start_date=START,
        end_date=END,
    )
    with pytest.raises(InvalidSimulationConfigError):
        sim.run_simulation(cfg, run_id="r" * 49)


def test_database_enforces_cross_run_isolation_and_sqlite_foreign_keys(
    tmp_path: Path,
) -> None:
    session_factory, sim = _setup(tmp_path)
    cfg = SimulationConfig(
        seed=101,
        num_creators=1,
        num_buyers=1,
        products_per_creator=1,
        num_transactions=1,
        scenario_distribution={ScenarioType.NORMAL_SINGLE_PURCHASE: 1},
        start_date=START,
        end_date=END,
    )
    sim.run_simulation(cfg, run_id="iso-run-a")
    sim.run_simulation(cfg, run_id="iso-run-b")

    session = session_factory()  # type: ignore[operator]
    try:
        fk_enabled = session.execute(text("PRAGMA foreign_keys")).scalar()
        assert fk_enabled == 1

        repo = SimulatorRepository()
        creator_a = repo.list_creators_for_run(session, "iso-run-a")[0]
        buyer_a = repo.list_buyers_for_run(session, "iso-run-a")[0]
        product_a = repo.list_products_for_run(session, "iso-run-a")[0]
        scenario_a = repo.list_scenarios_for_run(session, "iso-run-a")[0]
        txn_a = repo.list_transactions_for_run(session, "iso-run-a")[0]

        creator_b = repo.list_creators_for_run(session, "iso-run-b")[0]
        buyer_b = repo.list_buyers_for_run(session, "iso-run-b")[0]
        product_b = repo.list_products_for_run(session, "iso-run-b")[0]
        scenario_b = repo.list_scenarios_for_run(session, "iso-run-b")[0]
        txn_b = repo.list_transactions_for_run(session, "iso-run-b")[0]

        # 1. Product in run B referencing creator from run A must fail
        session.add(
            SimProduct(
                product_id="cross-prod",
                run_id="iso-run-b",
                logical_id="cross-prod-logical",
                creator_id=creator_a.creator_id,
                product_name="Cross Run Product",
                category="audio_packs",
                price_minor_units=10_000,
                currency="INR",
                created_at=START,
                status="ACTIVE",
            )
        )
        with pytest.raises(IntegrityError):
            session.commit()
        session.rollback()

        # 2a. Transaction in run A referencing buyer from run B must fail
        session.add(
            SimTransaction(
                transaction_id="cross-txn-buyer",
                run_id="iso-run-a",
                logical_id="cross-txn-buyer",
                buyer_id=buyer_b.buyer_id,
                creator_id=creator_a.creator_id,
                product_id=product_a.product_id,
                scenario_id=scenario_a.scenario_id,
                gross_amount=product_a.price_minor_units,
                currency=product_a.currency,
                occurred_at=START,
                status=SimTransactionStatus.FAILED_ATTEMPT.value,
                idempotency_key="cross-idem-buyer",
                metadata_json={},
            )
        )
        with pytest.raises(IntegrityError):
            session.commit()
        session.rollback()

        # 2b. Transaction in run A referencing product+creator from run B must fail
        session.add(
            SimTransaction(
                transaction_id="cross-txn-prod",
                run_id="iso-run-a",
                logical_id="cross-txn-prod",
                buyer_id=buyer_a.buyer_id,
                creator_id=creator_b.creator_id,
                product_id=product_b.product_id,
                scenario_id=scenario_a.scenario_id,
                gross_amount=product_b.price_minor_units,
                currency=product_b.currency,
                occurred_at=START,
                status=SimTransactionStatus.FAILED_ATTEMPT.value,
                idempotency_key="cross-idem-prod",
                metadata_json={},
            )
        )
        with pytest.raises(IntegrityError):
            session.commit()
        session.rollback()

        # 2c. Transaction in run A referencing scenario from run B must fail
        session.add(
            SimTransaction(
                transaction_id="cross-txn-scen",
                run_id="iso-run-a",
                logical_id="cross-txn-scen",
                buyer_id=buyer_a.buyer_id,
                creator_id=creator_a.creator_id,
                product_id=product_a.product_id,
                scenario_id=scenario_b.scenario_id,
                gross_amount=product_a.price_minor_units,
                currency=product_a.currency,
                occurred_at=START,
                status=SimTransactionStatus.FAILED_ATTEMPT.value,
                idempotency_key="cross-idem-scen",
                metadata_json={},
            )
        )
        with pytest.raises(IntegrityError):
            session.commit()
        session.rollback()

        # 3. Delivery event in run A referencing transaction from run B must fail
        session.add(
            SimDeliveryEvent(
                delivery_event_id="cross-deliv",
                run_id="iso-run-a",
                logical_id="cross-deliv",
                transaction_id=txn_b.transaction_id,
                event_type="DIGITAL_DELIVERY",
                occurred_at=START,
                delivery_status="DELIVERED",
                download_count=1,
                synthetic_ip="198.51.100.1",
                device_id="sim-dev-000000000001",
                metadata_json={},
            )
        )
        with pytest.raises(IntegrityError):
            session.commit()
        session.rollback()

        # 4a. Refund record in run A referencing transaction from run B must fail
        session.add(
            SimRefundRecord(
                refund_record_id="cross-ref-txn",
                run_id="iso-run-a",
                logical_id="cross-ref-txn",
                transaction_id=txn_b.transaction_id,
                scenario_id=scenario_a.scenario_id,
                refund_amount=1_000,
                reason="cross-run txn test",
                occurred_at=START,
                status=SimRefundStatus.REQUESTED.value,
                metadata_json={},
            )
        )
        with pytest.raises(IntegrityError):
            session.commit()
        session.rollback()

        # 4b. Refund record in run A referencing scenario from run B must fail
        session.add(
            SimRefundRecord(
                refund_record_id="cross-ref-scen",
                run_id="iso-run-a",
                logical_id="cross-ref-scen",
                transaction_id=txn_a.transaction_id,
                scenario_id=scenario_b.scenario_id,
                refund_amount=1_000,
                reason="cross-run scen test",
                occurred_at=START,
                status=SimRefundStatus.REQUESTED.value,
                metadata_json={},
            )
        )
        with pytest.raises(IntegrityError):
            session.commit()
        session.rollback()
    finally:
        session.rollback()
        session.close()
