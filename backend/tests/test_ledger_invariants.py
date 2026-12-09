"""Automated verification of all eight Hold Court financial invariants."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.database.session import (  # noqa: E402
    create_db_engine,
    create_session_factory,
    init_db,
)
from app.ledger.exceptions import (  # noqa: E402
    AppendOnlyViolationError,
    ApprovalRequiredError,
    ConfigurationError,
    EvidenceRequiredError,
    HoldActiveError,
    InvalidRefundError,
    OverReleaseError,
)
from app.ledger.models import LedgerEvent, LedgerEventType, LedgerSale  # noqa: E402
from app.ledger.service import LedgerService  # noqa: E402
from app.schemas.ledger import (  # noqa: E402
    CreateApprovalRequest,
    EscalateSaleRequest,
    EvidenceInput,
    PolicyExceptionInput,
    RecordSaleRequest,
    RefundFundsRequest,
    ReleaseFundsRequest,
)

T0 = datetime(2026, 6, 1, 8, 0, 0, tzinfo=timezone.utc)


def _ev(label: str) -> list[EvidenceInput]:
    return [
        EvidenceInput(
            source_type="audit_signal",
            summary=f"Persisted evidence for {label}",
        )
    ]


def _setup_ledger(
    tmp_path: Path, *, threshold: int = 100_000
) -> tuple[sessionmaker[Session], LedgerService]:
    db_file = tmp_path / "invariants.db"
    engine = create_db_engine(f"sqlite:///{db_file}")
    init_db(engine)
    session_factory = create_session_factory(engine)
    service = LedgerService(
        session_factory, high_value_threshold_minor_units=threshold
    )
    return session_factory, service


def test_invariant_1_platform_fee_plus_creator_share_equals_sale_amount(
    tmp_path: Path,
) -> None:
    session_factory, service = _setup_ledger(tmp_path)
    service.record_sale(
        RecordSaleRequest(
            sale_id="inv-1",
            sale_amount=12_347,
            actor="engine",
            idempotency_key="inv-1-held",
            occurred_at=T0,
            evidence=_ev("inv-1"),
        )
    )
    summary = service.get_sale_summary("inv-1")
    assert summary.platform_fee + summary.creator_share == summary.gross_amount
    assert summary.platform_fee == 1_234
    assert summary.creator_share == 11_113

    # DB CheckConstraint also forbids inconsistent splits
    session = session_factory()
    try:
        session.add(
            LedgerSale(
                sale_id="inv-1-bad-db",
                gross_amount=1000,
                platform_fee=100,
                creator_share=901,
                currency="INR",
                created_at=T0,
                initial_hold_until=T0 + timedelta(days=7),
            )
        )
        with pytest.raises(IntegrityError):
            session.commit()
    finally:
        session.rollback()
        session.close()


def test_invariant_2_no_early_release_without_recorded_policy_exception(
    tmp_path: Path,
) -> None:
    _, service = _setup_ledger(tmp_path)
    service.record_sale(
        RecordSaleRequest(
            sale_id="inv-2",
            sale_amount=50_000,
            actor="engine",
            idempotency_key="inv-2-held",
            occurred_at=T0,
            evidence=_ev("inv-2"),
        )
    )

    with pytest.raises(HoldActiveError):
        service.release_funds(
            ReleaseFundsRequest(
                sale_id="inv-2",
                actor="engine",
                idempotency_key="inv-2-early-fail",
                occurred_at=T0 + timedelta(days=6, hours=23),
                evidence=_ev("early-fail"),
            )
        )

    approval = service.record_approval(
        CreateApprovalRequest(
            sale_id="inv-2",
            action_type=LedgerEventType.RELEASED,
            approved_by="senior-reviewer",
            reason="Authorized early release",
            occurred_at=T0 + timedelta(days=3),
            evidence=_ev("early-approval"),
        )
    )
    released = service.release_funds(
        ReleaseFundsRequest(
            sale_id="inv-2",
            actor="senior-reviewer",
            idempotency_key="inv-2-early-ok",
            occurred_at=T0 + timedelta(days=3),
            approval_id=approval.approval_id,
            policy_exception=PolicyExceptionInput(
                exception_code="CONTRACT_MILESTONE_VERIFIED",
                reason="Delivery verified early",
                authorized_by="senior-reviewer",
            ),
            evidence=_ev("early-ok"),
        )
    )
    assert released.amount == 45_000


def test_invariant_3_idempotency_key_cannot_produce_duplicate_events(
    tmp_path: Path,
) -> None:
    session_factory, service = _setup_ledger(tmp_path)
    req = RecordSaleRequest(
        sale_id="inv-3",
        sale_amount=40_000,
        actor="engine",
        idempotency_key="inv-3-unique-key",
        occurred_at=T0,
        evidence=_ev("inv-3"),
    )
    e1 = service.record_sale(req)
    e2 = service.record_sale(req)
    assert e1.event_id == e2.event_id
    assert len(service.list_sale_events("inv-3")) == 1

    # Verify DB-level unique constraint also rejects duplicate keys directly
    session = session_factory()
    try:
        session.add(
            LedgerEvent(
                event_id="manual-dup-event",
                sale_id="inv-3",
                event_type=LedgerEventType.ESCALATED.value,
                amount=0,
                actor="raw-sql-test",
                idempotency_key="inv-3-unique-key",
                created_at=T0 + timedelta(minutes=1),
                previous_event_id=e1.event_id,
                metadata_json={},
            )
        )
        with pytest.raises(IntegrityError):
            session.commit()
    finally:
        session.rollback()
        session.close()


def test_invariant_4_total_released_cannot_exceed_sale_amount(tmp_path: Path) -> None:
    _, service = _setup_ledger(tmp_path, threshold=500_000)
    service.record_sale(
        RecordSaleRequest(
            sale_id="inv-4",
            sale_amount=100_000,
            actor="engine",
            idempotency_key="inv-4-held",
            occurred_at=T0,
            evidence=_ev("inv-4"),
        )
    )

    service.release_funds(
        ReleaseFundsRequest(
            sale_id="inv-4",
            amount=50_000,
            actor="engine",
            idempotency_key="inv-4-rel-1",
            occurred_at=T0 + timedelta(days=7),
            evidence=_ev("rel-1"),
        )
    )

    # Attempting to release 50_001 would exceed 90_000 creator share AND 100_000 sale amount
    with pytest.raises(OverReleaseError):
        service.release_funds(
            ReleaseFundsRequest(
                sale_id="inv-4",
                amount=50_001,
                actor="engine",
                idempotency_key="inv-4-over",
                occurred_at=T0 + timedelta(days=7, minutes=1),
                evidence=_ev("over"),
            )
        )

    # Exact remaining creator share (40_000) succeeds -> total released 90_000 <= 100_000
    service.release_funds(
        ReleaseFundsRequest(
            sale_id="inv-4",
            amount=40_000,
            actor="engine",
            idempotency_key="inv-4-rel-2",
            occurred_at=T0 + timedelta(days=7, minutes=2),
            evidence=_ev("rel-2"),
        )
    )

    # Any further release is blocked
    with pytest.raises(OverReleaseError):
        service.release_funds(
            ReleaseFundsRequest(
                sale_id="inv-4",
                amount=1,
                actor="engine",
                idempotency_key="inv-4-rel-3",
                occurred_at=T0 + timedelta(days=7, minutes=3),
                evidence=_ev("rel-3"),
            )
        )


def test_invariant_5_high_value_and_post_escalation_require_recorded_approval(
    tmp_path: Path,
) -> None:
    _, service = _setup_ledger(tmp_path, threshold=100_000)
    service.record_sale(
        RecordSaleRequest(
            sale_id="inv-5",
            sale_amount=200_000,
            actor="engine",
            idempotency_key="inv-5-held",
            occurred_at=T0,
            evidence=_ev("inv-5"),
        )
    )

    # Release of 180_000 >= 100_000 threshold fails without recorded approval
    with pytest.raises(ApprovalRequiredError):
        service.release_funds(
            ReleaseFundsRequest(
                sale_id="inv-5",
                actor="engine",
                idempotency_key="inv-5-no-app",
                occurred_at=T0 + timedelta(days=7),
                evidence=_ev("no-app"),
            )
        )

    # Approval with insufficient max_approved_amount is rejected
    small_approval = service.record_approval(
        CreateApprovalRequest(
            sale_id="inv-5",
            action_type=LedgerEventType.RELEASED,
            approved_by="reviewer",
            reason="Partial cap approval",
            max_approved_amount=100_000,
            occurred_at=T0 + timedelta(days=7),
            evidence=_ev("small-app"),
        )
    )
    with pytest.raises(ApprovalRequiredError):
        service.release_funds(
            ReleaseFundsRequest(
                sale_id="inv-5",
                actor="reviewer",
                idempotency_key="inv-5-cap-fail",
                occurred_at=T0 + timedelta(days=7, minutes=1),
                approval_id=small_approval.approval_id,
                evidence=_ev("cap-fail"),
            )
        )

    # Escalate and confirm pre-escalation approval cannot be reused
    pre_esc_approval = service.record_approval(
        CreateApprovalRequest(
            sale_id="inv-5",
            action_type=LedgerEventType.RELEASED,
            approved_by="reviewer",
            reason="Pre-escalation approval",
            max_approved_amount=180_000,
            occurred_at=T0 + timedelta(days=7, minutes=2),
            evidence=_ev("pre-esc"),
        )
    )
    service.escalate_sale(
        EscalateSaleRequest(
            sale_id="inv-5",
            actor="risk-engine",
            idempotency_key="inv-5-esc",
            reason="Late dispute signal",
            occurred_at=T0 + timedelta(days=7, minutes=3),
            evidence=_ev("esc"),
        )
    )
    with pytest.raises(ApprovalRequiredError):
        service.release_funds(
            ReleaseFundsRequest(
                sale_id="inv-5",
                actor="reviewer",
                idempotency_key="inv-5-stale-app",
                occurred_at=T0 + timedelta(days=7, minutes=4),
                approval_id=pre_esc_approval.approval_id,
                evidence=_ev("stale"),
            )
        )

    # Fresh post-escalation approval succeeds
    final_approval = service.record_approval(
        CreateApprovalRequest(
            sale_id="inv-5",
            action_type=LedgerEventType.RELEASED,
            approved_by="risk-director",
            reason="Final post-escalation signoff",
            max_approved_amount=180_000,
            occurred_at=T0 + timedelta(days=7, minutes=5),
            evidence=_ev("final-app"),
        )
    )
    released = service.release_funds(
        ReleaseFundsRequest(
            sale_id="inv-5",
            actor="risk-director",
            idempotency_key="inv-5-ok",
            occurred_at=T0 + timedelta(days=7, minutes=6),
            approval_id=final_approval.approval_id,
            evidence=_ev("final-rel"),
        )
    )
    assert released.amount == 180_000


def test_invariant_6_every_action_references_persisted_evidence(tmp_path: Path) -> None:
    _, service = _setup_ledger(tmp_path)

    # Referencing a non-existent evidence_id fails
    with pytest.raises(EvidenceRequiredError):
        service.record_sale(
            RecordSaleRequest(
                sale_id="inv-6",
                sale_amount=25_000,
                actor="engine",
                idempotency_key="inv-6-bad-ev",
                occurred_at=T0,
                evidence=[EvidenceInput(evidence_id="does-not-exist")],
            )
        )

    # Create sale with persisted evidence, then reuse its evidence_id safely
    held = service.record_sale(
        RecordSaleRequest(
            sale_id="inv-6",
            sale_amount=25_000,
            actor="engine",
            idempotency_key="inv-6-held",
            occurred_at=T0,
            evidence=_ev("inv-6-persisted"),
        )
    )
    reused_id = held.evidence_ids[0]
    released = service.release_funds(
        ReleaseFundsRequest(
            sale_id="inv-6",
            actor="engine",
            idempotency_key="inv-6-rel",
            occurred_at=T0 + timedelta(days=7),
            evidence=[EvidenceInput(evidence_id=reused_id)],
        )
    )
    assert released.evidence_ids == [reused_id]


def test_invariant_7_refunded_and_released_reconcile_correctly(tmp_path: Path) -> None:
    _, service = _setup_ledger(tmp_path, threshold=500_000)
    service.record_sale(
        RecordSaleRequest(
            sale_id="inv-7",
            sale_amount=100_000,
            actor="engine",
            idempotency_key="inv-7-held",
            occurred_at=T0,
            evidence=_ev("inv-7"),
        )
    )

    # Partial release 40_000 -> remaining held = 60_000, remaining releasable = 50_000
    service.release_funds(
        ReleaseFundsRequest(
            sale_id="inv-7",
            amount=40_000,
            actor="engine",
            idempotency_key="inv-7-part",
            occurred_at=T0 + timedelta(days=7),
            evidence=_ev("part"),
        )
    )

    # Refund 25_000 -> net_gross=75_000, net_fee=7_500, net_creator=67_500
    refund_ev = service.refund_funds(
        RefundFundsRequest(
            sale_id="inv-7",
            amount=25_000,
            actor="support",
            idempotency_key="inv-7-ref-1",
            reason="Partial buyer adjustment",
            occurred_at=T0 + timedelta(days=8),
            evidence=_ev("ref-1"),
        )
    )
    assert refund_ev.metadata["platform_fee_reversed"] == 2_500
    assert refund_ev.metadata["net_gross_after_refund"] == 75_000
    assert refund_ev.metadata["net_platform_fee_after_refund"] == 7_500
    assert refund_ev.metadata["net_creator_share_after_refund"] == 67_500

    summary = service.get_sale_summary("inv-7")
    assert summary.total_released == 40_000
    assert summary.total_refunded == 25_000
    assert summary.held_balance == 35_000
    assert (
        summary.total_released + summary.total_refunded + summary.held_balance
        == summary.gross_amount
    )
    # Net creator share is 67_500, so remaining releasable is 67_500 - 40_000 = 27_500
    # (leaving 7_500 net platform fee in held_balance)
    assert summary.remaining_releasable == 27_500

    # Refunding more than held_balance (35_001) fails
    with pytest.raises(InvalidRefundError):
        service.refund_funds(
            RefundFundsRequest(
                sale_id="inv-7",
                amount=35_001,
                actor="support",
                idempotency_key="inv-7-over-ref",
                reason="Invalid over-refund",
                occurred_at=T0 + timedelta(days=9),
                evidence=_ev("over-ref"),
            )
        )

    # Refunding 35_000 (within held_balance) is also rejected because net creator share
    # (90% of 40_000 = 36_000) would fall below already released 40_000
    with pytest.raises(InvalidRefundError):
        service.refund_funds(
            RefundFundsRequest(
                sale_id="inv-7",
                amount=35_000,
                actor="support",
                idempotency_key="inv-7-creator-floor",
                reason="Would violate net 90/10 split",
                occurred_at=T0 + timedelta(days=9, minutes=1),
                evidence=_ev("floor-ref"),
            )
        )


def test_invariant_8_failed_operations_roll_back_cleanly(tmp_path: Path) -> None:
    session_factory, service = _setup_ledger(tmp_path)

    # Failed record_sale (missing persisted evidence_id) must leave zero rows
    with pytest.raises(EvidenceRequiredError):
        service.record_sale(
            RecordSaleRequest(
                sale_id="inv-8-rollback",
                sale_amount=30_000,
                actor="engine",
                idempotency_key="inv-8-fail",
                occurred_at=T0,
                evidence=[EvidenceInput(evidence_id="missing-ev")],
            )
        )

    session = session_factory()
    try:
        assert session.get(LedgerSale, "inv-8-rollback") is None
        assert session.query(LedgerEvent).count() == 0
    finally:
        session.close()


def test_append_only_blocks_direct_orm_and_sqlite_mutations(tmp_path: Path) -> None:
    session_factory, service = _setup_ledger(tmp_path)
    event_resp = service.record_sale(
        RecordSaleRequest(
            sale_id="inv-append",
            sale_amount=50_000,
            actor="engine",
            idempotency_key="inv-append-key",
            occurred_at=T0,
            evidence=_ev("append"),
        )
    )

    # Direct ORM update fails with AppendOnlyViolationError
    session = session_factory()
    try:
        orm_event = session.get(LedgerEvent, event_resp.event_id)
        assert orm_event is not None
        orm_event.amount = 1
        with pytest.raises(AppendOnlyViolationError):
            session.commit()
    finally:
        session.rollback()
        session.close()

    # Direct ORM delete fails with AppendOnlyViolationError
    session = session_factory()
    try:
        orm_event = session.get(LedgerEvent, event_resp.event_id)
        assert orm_event is not None
        session.delete(orm_event)
        with pytest.raises(AppendOnlyViolationError):
            session.commit()
    finally:
        session.rollback()
        session.close()

    # Direct SQLite SQL UPDATE / DELETE blocked by database triggers
    session = session_factory()
    try:
        with pytest.raises(Exception, match="Append-only violation"):
            session.execute(
                text("UPDATE ledger_events SET amount = 1 WHERE event_id = :eid"),
                {"eid": event_resp.event_id},
            )
            session.commit()
    finally:
        session.rollback()
        session.close()

    session = session_factory()
    try:
        with pytest.raises(Exception, match="Append-only violation"):
            session.execute(
                text("DELETE FROM ledger_events WHERE event_id = :eid"),
                {"eid": event_resp.event_id},
            )
            session.commit()
    finally:
        session.rollback()
        session.close()

    # Original record remains intact
    events = service.list_sale_events("inv-append")
    assert len(events) == 1
    assert events[0].amount == 50_000


def test_threshold_configuration_missing_valid_and_invalid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_file = tmp_path / "threshold_config.db"
    engine = create_db_engine(f"sqlite:///{db_file}")
    init_db(engine)
    session_factory = create_session_factory(engine)

    # 1. Missing configuration: record_sale works, but release/refund fail safely
    monkeypatch.delenv("HUMAN_APPROVAL_THRESHOLD_MINOR_UNITS", raising=False)
    monkeypatch.delenv("HUMAN_APPROVAL_THRESHOLD_CENTS", raising=False)
    unconfigured_service = LedgerService(session_factory)
    assert unconfigured_service.high_value_threshold_minor_units is None

    unconfigured_service.record_sale(
        RecordSaleRequest(
            sale_id="cfg-1",
            sale_amount=50_000,
            actor="engine",
            idempotency_key="cfg-1-held",
            occurred_at=T0,
            evidence=_ev("cfg-1"),
        )
    )

    with pytest.raises(ConfigurationError):
        unconfigured_service.release_funds(
            ReleaseFundsRequest(
                sale_id="cfg-1",
                actor="engine",
                idempotency_key="cfg-1-rel-fail",
                occurred_at=T0 + timedelta(days=7),
                evidence=_ev("cfg-1-rel"),
            )
        )

    with pytest.raises(ConfigurationError):
        unconfigured_service.refund_funds(
            RefundFundsRequest(
                sale_id="cfg-1",
                amount=10_000,
                actor="support",
                idempotency_key="cfg-1-ref-fail",
                reason="Test missing threshold",
                occurred_at=T0 + timedelta(days=1),
                evidence=_ev("cfg-1-ref"),
            )
        )

    assert len(unconfigured_service.list_sale_events("cfg-1")) == 1

    # 2. Invalid constructor and environment thresholds fail at initialization
    for bad_constructor in (0, -1, 100.5, True):
        with pytest.raises(ConfigurationError):
            LedgerService(
                session_factory,
                high_value_threshold_minor_units=bad_constructor,  # type: ignore[arg-type]
            )

    for bad_env in ("not-an-int", "0", "-500"):
        monkeypatch.setenv("HUMAN_APPROVAL_THRESHOLD_MINOR_UNITS", bad_env)
        with pytest.raises(ConfigurationError):
            LedgerService(session_factory)

    # Legacy HUMAN_APPROVAL_THRESHOLD_CENTS must be rejected explicitly
    monkeypatch.delenv("HUMAN_APPROVAL_THRESHOLD_MINOR_UNITS", raising=False)
    monkeypatch.setenv("HUMAN_APPROVAL_THRESHOLD_CENTS", "40000")
    with pytest.raises(ConfigurationError, match="HUMAN_APPROVAL_THRESHOLD_MINOR_UNITS"):
        LedgerService(session_factory)
    monkeypatch.delenv("HUMAN_APPROVAL_THRESHOLD_CENTS", raising=False)

    # 3. Valid environment threshold enables high-value enforcement cleanly
    monkeypatch.setenv("HUMAN_APPROVAL_THRESHOLD_MINOR_UNITS", "40000")
    env_service = LedgerService(session_factory)
    assert env_service.high_value_threshold_minor_units == 40_000

    # Release of 45_000 >= 40_000 requires approval
    with pytest.raises(ApprovalRequiredError):
        env_service.release_funds(
            ReleaseFundsRequest(
                sale_id="cfg-1",
                actor="engine",
                idempotency_key="cfg-1-env-no-app",
                occurred_at=T0 + timedelta(days=7),
                evidence=_ev("cfg-1-env"),
            )
        )


def test_post_payout_refund_rejected_and_leaves_ledger_unchanged(
    tmp_path: Path,
) -> None:
    _, service = _setup_ledger(tmp_path, threshold=500_000)
    service.record_sale(
        RecordSaleRequest(
            sale_id="post-payout-1",
            sale_amount=100_000,
            actor="engine",
            idempotency_key="pp-held",
            occurred_at=T0,
            evidence=_ev("pp-held"),
        )
    )
    released = service.release_funds(
        ReleaseFundsRequest(
            sale_id="post-payout-1",
            actor="engine",
            idempotency_key="pp-rel",
            occurred_at=T0 + timedelta(days=7),
            evidence=_ev("pp-rel"),
        )
    )
    assert released.amount == 90_000

    events_before = service.list_sale_events("post-payout-1")
    summary_before = service.get_sale_summary("post-payout-1")

    # Attempting post-payout refund (either full gross or remaining platform fee) is rejected
    for idx, refund_amt in enumerate((100_000, 10_000), start=1):
        with pytest.raises(InvalidRefundError, match="Post-payout refunds are unsupported"):
            service.refund_funds(
                RefundFundsRequest(
                    sale_id="post-payout-1",
                    amount=refund_amt,
                    actor="support",
                    idempotency_key=f"pp-ref-{idx}",
                    reason="Buyer dispute after creator payout",
                    occurred_at=T0 + timedelta(days=10),
                    evidence=_ev(f"pp-ref-{idx}"),
                )
            )

    events_after = service.list_sale_events("post-payout-1")
    summary_after = service.get_sale_summary("post-payout-1")
    assert [e.event_id for e in events_after] == [e.event_id for e in events_before]
    assert summary_after == summary_before
    assert summary_after.total_refunded == 0
    assert summary_after.total_released == 90_000

    # Partial release followed by refund exceeding held balance is also rejected cleanly
    service.record_sale(
        RecordSaleRequest(
            sale_id="post-payout-2",
            sale_amount=100_000,
            actor="engine",
            idempotency_key="pp2-held",
            occurred_at=T0,
            evidence=_ev("pp2-held"),
        )
    )
    service.release_funds(
        ReleaseFundsRequest(
            sale_id="post-payout-2",
            amount=40_000,
            actor="engine",
            idempotency_key="pp2-part",
            occurred_at=T0 + timedelta(days=7),
            evidence=_ev("pp2-part"),
        )
    )
    events_before_2 = service.list_sale_events("post-payout-2")
    with pytest.raises(InvalidRefundError, match="Post-payout clawback"):
        service.refund_funds(
            RefundFundsRequest(
                sale_id="post-payout-2",
                amount=60_001,
                actor="support",
                idempotency_key="pp2-over-held",
                reason="Refund exceeds held balance",
                occurred_at=T0 + timedelta(days=8),
                evidence=_ev("pp2-over"),
            )
        )
    assert [e.event_id for e in service.list_sale_events("post-payout-2")] == [
        e.event_id for e in events_before_2
    ]


def test_net_sale_refund_200_from_1000_before_payout(tmp_path: Path) -> None:
    _, service = _setup_ledger(tmp_path, threshold=500)
    service.record_sale(
        RecordSaleRequest(
            sale_id="sale-1000-pre",
            sale_amount=1_000,
            actor="engine",
            idempotency_key="s1000-held",
            occurred_at=T0,
            evidence=_ev("s1000-held"),
        )
    )

    # Refund 200 paise before payout
    refund_req = RefundFundsRequest(
        sale_id="sale-1000-pre",
        amount=200,
        actor="support",
        idempotency_key="s1000-ref-200",
        reason="Pre-payout partial refund",
        occurred_at=T0 + timedelta(days=2),
        evidence=_ev("s1000-ref"),
    )
    ref_event = service.refund_funds(refund_req)
    assert ref_event.amount == 200
    assert ref_event.metadata["platform_fee_reversed"] == 20
    assert ref_event.metadata["total_platform_fee_reversed"] == 20
    assert ref_event.metadata["net_gross_after_refund"] == 800
    assert ref_event.metadata["net_platform_fee_after_refund"] == 80
    assert ref_event.metadata["net_creator_share_after_refund"] == 720
    assert ref_event.metadata["remaining_held_after_refund"] == 800

    # Idempotent retry returns identical event without creating duplicate
    retry_event = service.refund_funds(refund_req)
    assert retry_event.event_id == ref_event.event_id
    assert len(service.list_sale_events("sale-1000-pre")) == 2

    summary_mid = service.get_sale_summary("sale-1000-pre")
    assert summary_mid.total_refunded == 200
    assert summary_mid.held_balance == 800
    assert summary_mid.remaining_releasable == 720

    # 7-day hold still enforced after refund
    with pytest.raises(HoldActiveError):
        service.release_funds(
            ReleaseFundsRequest(
                sale_id="sale-1000-pre",
                actor="engine",
                idempotency_key="s1000-early-rel",
                occurred_at=T0 + timedelta(days=6),
                evidence=_ev("s1000-early"),
            )
        )

    # Release of 720 >= threshold 500 still requires recorded approval
    with pytest.raises(ApprovalRequiredError):
        service.release_funds(
            ReleaseFundsRequest(
                sale_id="sale-1000-pre",
                actor="engine",
                idempotency_key="s1000-rel-no-app",
                occurred_at=T0 + timedelta(days=7),
                evidence=_ev("s1000-no-app"),
            )
        )

    approval = service.record_approval(
        CreateApprovalRequest(
            sale_id="sale-1000-pre",
            action_type=LedgerEventType.RELEASED,
            approved_by="finance-reviewer",
            reason="Release recalculated net creator share",
            max_approved_amount=720,
            occurred_at=T0 + timedelta(days=7),
            evidence=_ev("s1000-app"),
        )
    )
    rel_event = service.release_funds(
        ReleaseFundsRequest(
            sale_id="sale-1000-pre",
            actor="engine",
            idempotency_key="s1000-rel-ok",
            occurred_at=T0 + timedelta(days=7, minutes=1),
            approval_id=approval.approval_id,
            evidence=_ev("s1000-rel-ok"),
        )
    )
    assert rel_event.event_type == LedgerEventType.RELEASED
    assert rel_event.amount == 720

    summary_end = service.get_sale_summary("sale-1000-pre")
    assert summary_end.total_released == 720
    assert summary_end.total_refunded == 200
    assert summary_end.held_balance == 80  # exact retained net platform fee (10% of 800)
    assert summary_end.remaining_releasable == 0


def test_net_sale_release_400_then_refund_250_from_1000(tmp_path: Path) -> None:
    _, service = _setup_ledger(tmp_path, threshold=1_000)
    service.record_sale(
        RecordSaleRequest(
            sale_id="sale-1000-part",
            sale_amount=1_000,
            actor="engine",
            idempotency_key="s1000p-held",
            occurred_at=T0,
            evidence=_ev("s1000p-held"),
        )
    )

    p1 = service.release_funds(
        ReleaseFundsRequest(
            sale_id="sale-1000-part",
            amount=400,
            actor="engine",
            idempotency_key="s1000p-rel-400",
            occurred_at=T0 + timedelta(days=7),
            evidence=_ev("s1000p-rel-400"),
        )
    )
    assert p1.event_type == LedgerEventType.PARTIAL_RELEASE
    assert p1.amount == 400

    ref_ev = service.refund_funds(
        RefundFundsRequest(
            sale_id="sale-1000-part",
            amount=250,
            actor="support",
            idempotency_key="s1000p-ref-250",
            reason="Partial refund after partial release",
            occurred_at=T0 + timedelta(days=8),
            evidence=_ev("s1000p-ref-250"),
        )
    )
    assert ref_ev.metadata["platform_fee_reversed"] == 25
    assert ref_ev.metadata["total_platform_fee_reversed"] == 25
    assert ref_ev.metadata["net_gross_after_refund"] == 750
    assert ref_ev.metadata["net_platform_fee_after_refund"] == 75
    assert ref_ev.metadata["net_creator_share_after_refund"] == 675

    summary = service.get_sale_summary("sale-1000-part")
    assert summary.total_released == 400
    assert summary.total_refunded == 250
    assert summary.held_balance == 350
    assert summary.remaining_releasable == 275

    # Remaining 275 creator share can be released cleanly, leaving 75 net platform fee
    p2 = service.release_funds(
        ReleaseFundsRequest(
            sale_id="sale-1000-part",
            actor="engine",
            idempotency_key="s1000p-rel-275",
            occurred_at=T0 + timedelta(days=9),
            evidence=_ev("s1000p-rel-275"),
        )
    )
    assert p2.event_type == LedgerEventType.RELEASED
    assert p2.amount == 275

    summary_end = service.get_sale_summary("sale-1000-part")
    assert summary_end.total_released == 675
    assert summary_end.total_refunded == 250
    assert summary_end.held_balance == 75
    assert summary_end.remaining_releasable == 0


def test_net_sale_release_400_then_reject_refund_600_leaves_ledger_unchanged(
    tmp_path: Path,
) -> None:
    _, service = _setup_ledger(tmp_path, threshold=1_000)
    service.record_sale(
        RecordSaleRequest(
            sale_id="sale-1000-reject",
            sale_amount=1_000,
            actor="engine",
            idempotency_key="s1000r-held",
            occurred_at=T0,
            evidence=_ev("s1000r-held"),
        )
    )
    service.release_funds(
        ReleaseFundsRequest(
            sale_id="sale-1000-reject",
            amount=400,
            actor="engine",
            idempotency_key="s1000r-rel-400",
            occurred_at=T0 + timedelta(days=7),
            evidence=_ev("s1000r-rel-400"),
        )
    )

    events_before = service.list_sale_events("sale-1000-reject")
    summary_before = service.get_sale_summary("sale-1000-reject")

    with pytest.raises(InvalidRefundError, match="net creator share would drop to 360"):
        service.refund_funds(
            RefundFundsRequest(
                sale_id="sale-1000-reject",
                amount=600,
                actor="support",
                idempotency_key="s1000r-ref-600",
                reason="Refund would break net 90/10 creator bound",
                occurred_at=T0 + timedelta(days=8),
                evidence=_ev("s1000r-ref-600"),
            )
        )

    assert [e.event_id for e in service.list_sale_events("sale-1000-reject")] == [
        e.event_id for e in events_before
    ]
    assert service.get_sale_summary("sale-1000-reject") == summary_before
