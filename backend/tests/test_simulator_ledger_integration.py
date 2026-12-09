"""Integration tests verifying M3 simulator respects all M2 ledger contracts."""

from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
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
from app.ledger.exceptions import HoldActiveError, InvalidRefundError  # noqa: E402
from app.ledger.models import LedgerSale  # noqa: E402
from app.ledger.service import LedgerService  # noqa: E402
from app.schemas.ledger import EvidenceInput, RecordSaleRequest, ReleaseFundsRequest  # noqa: E402
from app.schemas.simulator import ScenarioType, SimulationConfig  # noqa: E402
from app.simulator.exceptions import SimulationLedgerError  # noqa: E402
from app.simulator.models import (  # noqa: E402
    SimRefundStatus,
    SimTransaction,
    SimTransactionStatus,
    SimulationRunStatus,
)
from app.simulator.service import SimulatorService  # noqa: E402

START = datetime(2026, 7, 1, 0, 0, 0, tzinfo=timezone.utc)
END = START + timedelta(days=5)


class _SpyLedgerService(LedgerService):
    """Wraps LedgerService to verify every sale flows through record_sale()."""

    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)  # type: ignore[arg-type]
        self.record_sale_calls: list[str] = []

    def record_sale(self, request: RecordSaleRequest):  # type: ignore[override]
        self.record_sale_calls.append(request.sale_id)
        return super().record_sale(request)


def _setup(
    tmp_path: Path, *, threshold: int | None = 200_000
) -> tuple[object, _SpyLedgerService, SimulatorService]:
    db_file = tmp_path / "sim_ledger_integration.db"
    engine = create_db_engine(f"sqlite:///{db_file}")
    init_db(engine)
    session_factory = create_session_factory(engine)
    ledger_service = _SpyLedgerService(
        session_factory, high_value_threshold_minor_units=threshold
    )
    sim_service = SimulatorService(session_factory, ledger_service)
    return session_factory, ledger_service, sim_service


def test_successful_sales_create_ledger_sales_evidence_and_preserve_seven_day_hold(
    tmp_path: Path,
) -> None:
    session_factory, ledger_service, sim = _setup(tmp_path, threshold=500_000)
    cfg = SimulationConfig(
        seed=1001,
        num_creators=2,
        num_buyers=2,
        products_per_creator=2,
        num_transactions=4,
        scenario_distribution={
            ScenarioType.NORMAL_SINGLE_PURCHASE: 2,
            ScenarioType.SUSPICIOUS_CARD_TESTING: 2,
        },
        start_date=START,
        end_date=END,
        min_amount_minor_units=20_000,
        max_amount_minor_units=60_000,
    )
    summary = sim.run_simulation(cfg, run_id="int-run-1")

    # 2 normal purchases + 1 card-testing probe purchase = 3 recorded sales; 1 failed attempt
    assert summary.successful_purchases == 3
    assert summary.failed_attempts == 1
    assert summary.ledger_recorded_sales == 3
    assert len(ledger_service.record_sale_calls) == 3

    session = session_factory()  # type: ignore[operator]
    try:
        assert session.query(LedgerSale).count() == 3
    finally:
        session.close()

    txns = sim.list_transactions_for_run("int-run-1")
    for txn in txns:
        if txn.status == SimTransactionStatus.FAILED_ATTEMPT:
            assert txn.ledger_sale_id is None
            assert sim.list_generated_evidence(txn.transaction_id) == []
        else:
            assert txn.ledger_sale_id == txn.transaction_id
            ledger_summary = ledger_service.get_sale_summary(txn.transaction_id)
            assert ledger_summary.gross_amount == txn.gross_amount
            assert (
                ledger_summary.platform_fee + ledger_summary.creator_share
                == ledger_summary.gross_amount
            )
            evidence_rows = sim.list_generated_evidence(txn.transaction_id)
            assert len(evidence_rows) >= 1

            # 7-day protected hold remains intact
            with pytest.raises(HoldActiveError):
                ledger_service.release_funds(
                    ReleaseFundsRequest(
                        sale_id=txn.transaction_id,
                        actor="attacker-test",
                        idempotency_key=f"early-rel-{txn.transaction_id}",
                        occurred_at=txn.occurred_at + timedelta(days=6),
                        evidence=[EvidenceInput(evidence_id=evidence_rows[0].evidence_id)],
                    )
                )


def test_duplicate_transaction_ingestion_is_idempotent(tmp_path: Path) -> None:
    _, ledger_service, sim = _setup(tmp_path)
    summary = sim.generate_normal_transactions(
        seed=88,
        num_transactions=2,
        start_date=START,
        end_date=END,
        run_id="idem-run",
    )
    assert summary.ledger_recorded_sales == 2

    txns = sim.list_transactions_for_run("idem-run")
    first_txn = txns[0]

    replayed = sim.ingest_transaction_idempotently(first_txn.transaction_id)
    assert replayed.event_id == first_txn.ledger_event_id
    assert len(ledger_service.list_sale_events(first_txn.transaction_id)) == 1


def test_refund_requests_obey_m2_threshold_and_approval_rules(tmp_path: Path) -> None:
    # Low threshold (10_000) ensures all generated refunds (min 15% of 80_000 = 12_000)
    # require human approval and remain PENDING_APPROVAL
    _, ledger_service, sim = _setup(tmp_path, threshold=10_000)
    cfg = SimulationConfig(
        seed=202,
        num_creators=1,
        num_buyers=2,
        products_per_creator=1,
        num_transactions=2,
        scenario_distribution={
            ScenarioType.NORMAL_LEGITIMATE_PARTIAL_REFUND: 1,
            ScenarioType.SUSPICIOUS_REFUND_ABUSE: 1,
        },
        start_date=START,
        end_date=END,
        min_amount_minor_units=80_000,
        max_amount_minor_units=80_000,
    )
    summary = sim.run_simulation(cfg, run_id="refund-gated")

    # Threshold 15_000 triggered on 80_000 * (15..35%) -> PENDING_APPROVAL (no false RECORDED)
    assert summary.refund_requests_by_status["PENDING_APPROVAL"] >= 1
    assert summary.refund_requests_by_status["RECORDED"] == 0
    assert summary.pending_refund_requests == summary.refund_requests_by_status["PENDING_APPROVAL"]
    assert summary.rejected_refund_requests == 0
    assert summary.recorded_refunds == 0

    for txn in sim.list_transactions_for_run("refund-gated"):
        sale_summary = ledger_service.get_sale_summary(txn.transaction_id)
        assert sale_summary.total_refunded == 0
        for refund in sim.list_refund_records(txn.transaction_id):
            assert refund.status == SimRefundStatus.PENDING_APPROVAL
            assert refund.ledger_event_id is None

    # With high threshold (200_000), small legitimate partial refund records in M2 ledger
    sub_dir = tmp_path / "sub"
    sub_dir.mkdir()
    _, ledger_high, sim_high = _setup(sub_dir, threshold=200_000)
    cfg_ok = SimulationConfig(
        seed=202,
        num_creators=1,
        num_buyers=2,
        products_per_creator=1,
        num_transactions=1,
        scenario_distribution={ScenarioType.NORMAL_LEGITIMATE_PARTIAL_REFUND: 1},
        start_date=START,
        end_date=END,
        min_amount_minor_units=80_000,
        max_amount_minor_units=80_000,
    )
    summary_ok = sim_high.run_simulation(cfg_ok, run_id="refund-recorded")
    assert summary_ok.refund_requests_by_status["RECORDED"] == 1
    assert summary_ok.recorded_refunds == 1
    txn_ok = sim_high.list_transactions_for_run("refund-recorded")[0]
    assert ledger_high.get_sale_summary(txn_ok.transaction_id).total_refunded > 0


def test_rejected_refund_and_reconcile_failed_attempt(tmp_path: Path) -> None:
    db_file = tmp_path / "refund_rejected.db"
    engine = create_db_engine(f"sqlite:///{db_file}")
    init_db(engine)
    session_factory = create_session_factory(engine)

    class _RejectingRefundLedger(LedgerService):
        def refund_funds(self, request):  # type: ignore[override]
            raise InvalidRefundError("Simulated M2 refund rejection (e.g. post-payout).")

    ledger_service = _RejectingRefundLedger(
        session_factory, high_value_threshold_minor_units=200_000
    )
    sim = SimulatorService(session_factory, ledger_service)
    cfg = SimulationConfig(
        seed=202,
        num_creators=1,
        num_buyers=2,
        products_per_creator=1,
        num_transactions=3,
        scenario_distribution={
            ScenarioType.NORMAL_LEGITIMATE_PARTIAL_REFUND: 1,
            ScenarioType.SUSPICIOUS_CARD_TESTING: 2,
        },
        start_date=START,
        end_date=END,
        min_amount_minor_units=20_000,
        max_amount_minor_units=40_000,
    )
    summary = sim.run_simulation(cfg, run_id="refund-rejected-run")
    assert summary.rejected_refund_requests == 1
    assert summary.refund_requests_by_status["REJECTED"] == 1
    assert summary.recorded_refunds == 0

    txns = sim.list_transactions_for_run("refund-rejected-run")
    refund_txn = next(
        t for t in txns if t.metadata["scenario_type"] == ScenarioType.NORMAL_LEGITIMATE_PARTIAL_REFUND.value
    )
    refunds = sim.list_refund_records(refund_txn.transaction_id)
    assert len(refunds) == 1
    assert refunds[0].status == SimRefundStatus.REJECTED
    assert refunds[0].ledger_event_id is None

    failed_txn = next(t for t in txns if t.status == SimTransactionStatus.FAILED_ATTEMPT)
    with pytest.raises(SimulationLedgerError):
        sim.reconcile_transaction(failed_txn.transaction_id)


def test_failed_ledger_integration_leaves_no_orphaned_pending_transactions(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "fail_rollback.db"
    engine = create_db_engine(f"sqlite:///{db_file}")
    init_db(engine)
    session_factory = create_session_factory(engine)

    class _FailingLedgerService(LedgerService):
        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs)  # type: ignore[arg-type]
            self.calls = 0

        def record_sale(self, request: RecordSaleRequest):  # type: ignore[override]
            self.calls += 1
            if self.calls == 2:
                raise RuntimeError("Simulated M2 ledger failure on second sale")
            return super().record_sale(request)

    failing_ledger = _FailingLedgerService(
        session_factory, high_value_threshold_minor_units=200_000
    )
    sim = SimulatorService(session_factory, failing_ledger)

    cfg = SimulationConfig(
        seed=12,
        num_creators=1,
        num_buyers=2,
        products_per_creator=1,
        num_transactions=2,
        scenario_distribution={ScenarioType.NORMAL_SINGLE_PURCHASE: 2},
        start_date=START,
        end_date=END,
    )

    with pytest.raises(SimulationLedgerError):
        sim.run_simulation(cfg, run_id="failing-run")

    run_meta = sim.get_simulation_run("failing-run")
    assert run_meta.status == SimulationRunStatus.FAILED

    session = session_factory()  # type: ignore[operator]
    try:
        # No PENDING_LEDGER or unlinked RECORDED transactions remain
        txns = session.query(SimTransaction).all()
        assert len(txns) == 1
        assert txns[0].status == SimTransactionStatus.RECORDED.value
        assert txns[0].ledger_sale_id is not None
        assert session.query(LedgerSale).count() == 1
    finally:
        session.close()


def test_reconcile_pending_transaction_recovers_committed_ledger_sale(
    tmp_path: Path,
) -> None:
    session_factory, ledger_service, sim = _setup(tmp_path)
    summary = sim.generate_normal_transactions(
        seed=5,
        num_transactions=1,
        start_date=START,
        end_date=END,
        run_id="rec-run",
    )
    assert summary.ledger_recorded_sales == 1
    txn = sim.list_transactions_for_run("rec-run")[0]

    # Simulate an unlinked PENDING_LEDGER row whose sale already committed in M2 ledger
    session = session_factory()  # type: ignore[operator]
    try:
        row = session.get(SimTransaction, txn.transaction_id)
        assert row is not None
        row.ledger_sale_id = None
        row.ledger_event_id = None
        row.status = SimTransactionStatus.PENDING_LEDGER.value
        session.commit()
    finally:
        session.close()

    reconciled = sim.reconcile_transaction(txn.transaction_id)
    assert reconciled.status == SimTransactionStatus.RECORDED
    assert reconciled.ledger_sale_id == txn.transaction_id
    assert len(ledger_service.list_sale_events(txn.transaction_id)) == 1

    # Calling reconcile_transaction again is idempotent
    reconciled_again = sim.reconcile_transaction(txn.transaction_id)
    assert reconciled_again == reconciled
    assert len(ledger_service.list_sale_events(txn.transaction_id)) == 1
