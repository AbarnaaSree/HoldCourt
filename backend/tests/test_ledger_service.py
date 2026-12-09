"""Tests for Hold Court ledger service lifecycle, 7-day hold, and idempotency."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys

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
from app.ledger.exceptions import (  # noqa: E402
    ApprovalRequiredError,
    DuplicateSaleError,
    HoldActiveError,
    IdempotencyConflictError,
    PolicyExceptionRequiredError,
)
from app.ledger.models import LedgerEventType  # noqa: E402
from app.ledger.service import LedgerService  # noqa: E402
from app.schemas.ledger import (  # noqa: E402
    CreateApprovalRequest,
    EscalateSaleRequest,
    EvidenceInput,
    ExtendHoldRequest,
    PolicyExceptionInput,
    RecordSaleRequest,
    RefundFundsRequest,
    ReleaseFundsRequest,
)

T0 = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)


def _evidence(tag: str = "1") -> list[EvidenceInput]:
    return [
        EvidenceInput(
            source_type="synthetic_webhook",
            summary=f"Synthetic verification signal #{tag}",
            reference_uri=f"synthetic://evidence/{tag}",
        )
    ]


def _make_service(
    tmp_path: Path, *, threshold: int | None = 200_000
) -> LedgerService:
    db_file = tmp_path / "ledger_service_test.db"
    engine = create_db_engine(f"sqlite:///{db_file}")
    init_db(engine)
    session_factory = create_session_factory(engine)
    return LedgerService(
        session_factory, high_value_threshold_minor_units=threshold
    )


def test_record_sale_and_seven_day_hold_eligibility(tmp_path: Path) -> None:
    service = _make_service(tmp_path)
    held_event = service.record_sale(
        RecordSaleRequest(
            sale_id="sale-001",
            sale_amount=100_000,
            actor="settlement-engine",
            idempotency_key="idem-sale-001",
            occurred_at=T0,
            evidence=_evidence("sale-001"),
        )
    )

    assert held_event.event_type == LedgerEventType.HELD
    assert held_event.amount == 100_000
    assert held_event.previous_event_id is None
    assert len(held_event.evidence_ids) == 1

    # One minute before 7 days -> blocked
    with pytest.raises(HoldActiveError):
        service.release_funds(
            ReleaseFundsRequest(
                sale_id="sale-001",
                actor="settlement-engine",
                idempotency_key="idem-early-fail",
                occurred_at=T0 + timedelta(days=7) - timedelta(minutes=1),
                evidence=_evidence("early-attempt"),
            )
        )

    # Exactly 7 days -> succeeds
    release_event = service.release_funds(
        ReleaseFundsRequest(
            sale_id="sale-001",
            actor="settlement-engine",
            idempotency_key="idem-release-001",
            occurred_at=T0 + timedelta(days=7),
            evidence=_evidence("release-001"),
        )
    )
    assert release_event.event_type == LedgerEventType.RELEASED
    assert release_event.amount == 90_000
    assert release_event.previous_event_id == held_event.event_id

    summary = service.get_sale_summary("sale-001")
    assert summary.gross_amount == 100_000
    assert summary.platform_fee == 10_000
    assert summary.creator_share == 90_000
    assert summary.total_released == 90_000
    assert summary.held_balance == 10_000
    assert summary.remaining_releasable == 0


def test_hold_extension_delays_release_eligibility(tmp_path: Path) -> None:
    service = _make_service(tmp_path)
    service.record_sale(
        RecordSaleRequest(
            sale_id="sale-ext-1",
            sale_amount=50_000,
            actor="settlement-engine",
            idempotency_key="idem-sale-ext-1",
            occurred_at=T0,
            evidence=_evidence("sale-ext"),
        )
    )

    ext_event = service.extend_hold(
        ExtendHoldRequest(
            sale_id="sale-ext-1",
            extension_days=5,
            actor="risk-reviewer",
            idempotency_key="idem-ext-1",
            reason="Manual velocity review",
            occurred_at=T0 + timedelta(days=3),
            evidence=_evidence("ext-reason"),
        )
    )
    assert ext_event.event_type == LedgerEventType.HOLD_EXTENDED

    # Day 8 is past original 7 days, but still before extended 12-day hold
    with pytest.raises(HoldActiveError):
        service.release_funds(
            ReleaseFundsRequest(
                sale_id="sale-ext-1",
                actor="settlement-engine",
                idempotency_key="idem-ext-early",
                occurred_at=T0 + timedelta(days=8),
                evidence=_evidence("day8"),
            )
        )

    # Day 12 meets extended hold expiry
    released = service.release_funds(
        ReleaseFundsRequest(
            sale_id="sale-ext-1",
            actor="settlement-engine",
            idempotency_key="idem-ext-release",
            occurred_at=T0 + timedelta(days=12),
            evidence=_evidence("day12"),
        )
    )
    assert released.amount == 45_000


def test_early_release_requires_both_policy_exception_and_approval(tmp_path: Path) -> None:
    service = _make_service(tmp_path)
    service.record_sale(
        RecordSaleRequest(
            sale_id="sale-early-1",
            sale_amount=80_000,
            actor="settlement-engine",
            idempotency_key="idem-sale-early-1",
            occurred_at=T0,
            evidence=_evidence("sale-early"),
        )
    )

    policy_exc = PolicyExceptionInput(
        exception_code="TRUSTED_CREATOR_OVERRIDE",
        reason="Verified enterprise campaign delivery",
        authorized_by="ops-lead",
    )

    # Policy exception without approval fails
    with pytest.raises(PolicyExceptionRequiredError):
        service.release_funds(
            ReleaseFundsRequest(
                sale_id="sale-early-1",
                actor="ops-lead",
                idempotency_key="idem-early-no-approval",
                occurred_at=T0 + timedelta(days=2),
                policy_exception=policy_exc,
                evidence=_evidence("exc-only"),
            )
        )

    approval = service.record_approval(
        CreateApprovalRequest(
            sale_id="sale-early-1",
            action_type=LedgerEventType.RELEASED,
            approved_by="finance-director",
            reason="Verified early payout exception",
            occurred_at=T0 + timedelta(days=2),
            evidence=_evidence("approval-ev"),
        )
    )

    # Approval without policy exception fails during active hold
    with pytest.raises(HoldActiveError):
        service.release_funds(
            ReleaseFundsRequest(
                sale_id="sale-early-1",
                actor="ops-lead",
                idempotency_key="idem-early-no-exc",
                occurred_at=T0 + timedelta(days=2),
                approval_id=approval.approval_id,
                evidence=_evidence("approval-only"),
            )
        )

    # Both policy exception and recorded approval succeeds
    released = service.release_funds(
        ReleaseFundsRequest(
            sale_id="sale-early-1",
            actor="ops-lead",
            idempotency_key="idem-early-ok",
            occurred_at=T0 + timedelta(days=2),
            approval_id=approval.approval_id,
            policy_exception=policy_exc,
            evidence=_evidence("both-ok"),
        )
    )
    assert released.event_type == LedgerEventType.RELEASED
    assert released.amount == 72_000
    assert released.approval_id == approval.approval_id


def test_partial_releases_and_escalation_gate(tmp_path: Path) -> None:
    service = _make_service(tmp_path)
    service.record_sale(
        RecordSaleRequest(
            sale_id="sale-part-1",
            sale_amount=100_000,
            actor="settlement-engine",
            idempotency_key="idem-part-sale",
            occurred_at=T0,
            evidence=_evidence("part-sale"),
        )
    )

    p1 = service.release_funds(
        ReleaseFundsRequest(
            sale_id="sale-part-1",
            amount=30_000,
            actor="settlement-engine",
            idempotency_key="idem-part-1",
            occurred_at=T0 + timedelta(days=7),
            evidence=_evidence("part-1"),
        )
    )
    assert p1.event_type == LedgerEventType.PARTIAL_RELEASE
    assert p1.amount == 30_000

    # Escalate sale
    service.escalate_sale(
        EscalateSaleRequest(
            sale_id="sale-part-1",
            actor="risk-monitor",
            idempotency_key="idem-esc-1",
            reason="Chargeback alert triggered",
            occurred_at=T0 + timedelta(days=8),
            evidence=_evidence("esc-ev"),
        )
    )

    # Unapproved release after escalation fails
    with pytest.raises(ApprovalRequiredError):
        service.release_funds(
            ReleaseFundsRequest(
                sale_id="sale-part-1",
                amount=60_000,
                actor="settlement-engine",
                idempotency_key="idem-part-2-fail",
                occurred_at=T0 + timedelta(days=9),
                evidence=_evidence("unapproved"),
            )
        )

    approval = service.record_approval(
        CreateApprovalRequest(
            sale_id="sale-part-1",
            action_type=LedgerEventType.RELEASED,
            approved_by="compliance-officer",
            reason="Alert cleared after merchant confirmation",
            max_approved_amount=60_000,
            occurred_at=T0 + timedelta(days=9),
            evidence=_evidence("cleared"),
        )
    )

    p2 = service.release_funds(
        ReleaseFundsRequest(
            sale_id="sale-part-1",
            amount=60_000,
            actor="compliance-officer",
            idempotency_key="idem-part-2-ok",
            occurred_at=T0 + timedelta(days=9, minutes=5),
            approval_id=approval.approval_id,
            evidence=_evidence("part-2"),
        )
    )
    assert p2.event_type == LedgerEventType.RELEASED
    assert p2.amount == 60_000


def test_idempotency_replay_conflict_and_concurrent_requests(tmp_path: Path) -> None:
    service = _make_service(tmp_path)
    req = RecordSaleRequest(
        sale_id="sale-idem-1",
        sale_amount=60_000,
        actor="settlement-engine",
        idempotency_key="idem-key-shared",
        occurred_at=T0,
        evidence=_evidence("idem"),
    )

    first = service.record_sale(req)
    second = service.record_sale(req)
    assert second.event_id == first.event_id
    assert len(service.list_sale_events("sale-idem-1")) == 1

    # Same idempotency key with different payload raises conflict
    with pytest.raises(IdempotencyConflictError):
        service.record_sale(
            RecordSaleRequest(
                sale_id="sale-idem-1",
                sale_amount=70_000,
                actor="settlement-engine",
                idempotency_key="idem-key-shared",
                occurred_at=T0,
                evidence=_evidence("idem-conflict"),
            )
        )

    # Same sale_id with different idempotency key raises DuplicateSaleError
    with pytest.raises(DuplicateSaleError):
        service.record_sale(
            RecordSaleRequest(
                sale_id="sale-idem-1",
                sale_amount=60_000,
                actor="settlement-engine",
                idempotency_key="idem-key-different",
                occurred_at=T0,
                evidence=_evidence("dup-sale"),
            )
        )

    # Concurrent duplicate refund requests using the same idempotency key
    def run_concurrent_refund(idx: int) -> str:
        res = service.refund_funds(
            RefundFundsRequest(
                sale_id="sale-idem-1",
                amount=10_000,
                actor=f"worker-{idx}",
                idempotency_key="idem-concurrent-refund",
                reason="Partial dispute settlement",
                occurred_at=T0 + timedelta(days=1),
                evidence=_evidence(f"conc-{idx}"),
            )
        )
        return res.event_id

    with ThreadPoolExecutor(max_workers=6) as pool:
        event_ids = list(pool.map(run_concurrent_refund, range(6)))

    assert len(set(event_ids)) == 1
    events = service.list_sale_events("sale-idem-1")
    assert len(events) == 2


def test_schema_rejects_float_naive_datetime_and_empty_evidence() -> None:
    with pytest.raises(ValidationError):
        RecordSaleRequest(
            sale_id="bad-float",
            sale_amount=100.5,  # type: ignore[arg-type]
            actor="tester",
            idempotency_key="k1",
            occurred_at=T0,
            evidence=_evidence("1"),
        )

    with pytest.raises(ValidationError):
        RecordSaleRequest(
            sale_id="bad-naive",
            sale_amount=1000,
            actor="tester",
            idempotency_key="k2",
            occurred_at=datetime(2026, 6, 1, 12, 0, 0),
            evidence=_evidence("1"),
        )

    with pytest.raises(ValidationError):
        RecordSaleRequest(
            sale_id="bad-no-ev",
            sale_amount=1000,
            actor="tester",
            idempotency_key="k3",
            occurred_at=T0,
            evidence=[],
        )
