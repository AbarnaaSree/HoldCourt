"""Pure deterministic M5 behavioral, financial, baseline, and risk analyzers.

All functions in this module are strictly read-only, deterministic, integer-only
for monetary/ratio/risk arithmetic, and NEVER read simulator scenario labels or
is_suspicious_pattern flags as evidence.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from sqlalchemy.orm import Session

from app.investigation.contracts import (
    BuyerVelocityAnalysisOutput,
    DeliveryEvidenceAnalysisOutput,
    EntityRelationshipAnalysisOutput,
    EvidenceSummarizationOutput,
    RefundHistoryAnalysisOutput,
    RiskAssessmentInput,
    RiskAssessmentOutput,
    TransactionPatternAnalysisOutput,
)
from app.investigation.provenance import ProvenanceVerifier, build_evidence_key
from app.ledger.models import LedgerEventType
from app.ledger.repository import LedgerRepository
from app.schemas.investigation import (
    BaselineCoverage,
    BaselineSamplingMetadata,
    EvidenceItemSchema,
    EvidenceRefSchema,
    EvidenceVerificationStatus,
    FindingCandidateSchema,
    FindingSeverity,
    QueryCoverageMetadata,
    RecommendedAction,
    RiskBand,
)
from app.schemas.simulator import SimTransactionStatus
from app.simulator.repository import SimulatorRepository

BASELINE_ORDERING = "created_at ASC, product_id ASC"
INCOMPLETE_BASELINE_CONFIDENCE_PENALTY = 30
INCOMPLETE_BASELINE_MAX_CONFIDENCE = 65

CATEGORY_CAPS: dict[str, int] = {
    "velocity": 35,
    "delivery": 30,
    "refund": 30,
    "amount_pattern": 30,
    "entity_link": 35,
    "ledger_integrity": 20,
}

INTERPRETATION_NOTICE = (
    "risk_score measures aggregated deterministic investigation signals (0-100), not fraud probability; "
    "confidence_score measures supporting evidence completeness and quality (0-100), not risk severity."
)


def _integer_median(sorted_values: list[int]) -> int:
    n = len(sorted_values)
    if n == 0:
        return 0
    mid = n // 2
    if n % 2 == 1:
        return sorted_values[mid]
    return (sorted_values[mid - 1] + sorted_values[mid]) // 2


def _integer_p75(sorted_values: list[int]) -> int:
    n = len(sorted_values)
    if n == 0:
        return 0
    idx = (3 * (n - 1)) // 4
    return sorted_values[idx]


def _require_run_transaction(
    session: Session,
    sim_repo: SimulatorRepository,
    *,
    run_id: str,
    transaction_id: str,
) -> Any:
    txn = sim_repo.get_transaction(session, transaction_id)
    if txn is None or txn.run_id != run_id:
        raise ValueError(
            f"Transaction '{transaction_id}' was not found in simulation run '{run_id}'."
        )
    return txn


def analyze_buyer_velocity(
    session: Session,
    *,
    run_id: str,
    transaction_id: str,
    query_limit: int = 200,
    sim_repo: SimulatorRepository | None = None,
) -> BuyerVelocityAnalysisOutput:
    """Analyze buyer purchase cadence, declined bursts, and account-age timing."""
    repo = sim_repo or SimulatorRepository()
    txn = _require_run_transaction(session, repo, run_id=run_id, transaction_id=transaction_id)
    buyer = repo.get_buyer(session, txn.buyer_id)
    if buyer is None or buyer.run_id != run_id:
        raise ValueError(f"Buyer '{txn.buyer_id}' not found in run '{run_id}'.")

    buyer_txns, total_buyer_txns = repo.list_transactions_for_buyer_in_run(
        session, run_id, txn.buyer_id, limit=query_limit
    )

    age_minutes = max(
        0, int((txn.occurred_at - buyer.account_created_at).total_seconds() // 60)
    )
    window_start = txn.occurred_at - timedelta(minutes=30)
    window_end = txn.occurred_at + timedelta(minutes=30)

    failed_total = [
        t for t in buyer_txns if t.status == SimTransactionStatus.FAILED_ATTEMPT.value
    ]
    in_window = [t for t in buyer_txns if window_start <= t.occurred_at <= window_end]
    failed_in_window = [
        t for t in in_window if t.status == SimTransactionStatus.FAILED_ATTEMPT.value
    ]
    post_signup_2h = [
        t
        for t in buyer_txns
        if t.occurred_at <= buyer.account_created_at + timedelta(minutes=120)
    ]

    evidence_items: list[EvidenceItemSchema] = [
        EvidenceItemSchema(
            source_table="sim_transactions",
            source_record_id=txn.transaction_id,
            summary=f"Subject transaction {txn.transaction_id} status={txn.status} at {txn.occurred_at.isoformat()}.",
            attributes={
                "buyer_id": txn.buyer_id,
                "status": txn.status,
                "gross_amount": txn.gross_amount,
            },
        ),
        EvidenceItemSchema(
            source_table="sim_buyers",
            source_record_id=buyer.buyer_id,
            summary=f"Buyer {buyer.buyer_id} created at {buyer.account_created_at.isoformat()} (age={age_minutes}m at txn).",
            attributes={
                "account_status": buyer.account_status,
                "account_age_minutes": age_minutes,
            },
        ),
    ]
    for item in buyer_txns:
        if item.transaction_id != txn.transaction_id and (
            item in in_window or item in failed_total or item in post_signup_2h
        ):
            evidence_items.append(
                EvidenceItemSchema(
                    source_table="sim_transactions",
                    source_record_id=item.transaction_id,
                    summary=f"Related buyer attempt {item.transaction_id} status={item.status} at {item.occurred_at.isoformat()}.",
                    attributes={"status": item.status, "gross_amount": item.gross_amount},
                )
            )

    findings: list[FindingCandidateSchema] = []
    truncated = total_buyer_txns > len(buyer_txns)
    base_confidence = 75 if truncated else 90

    if len(failed_in_window) >= 2 or len(failed_total) >= 3:
        refs = [
            EvidenceRefSchema(source_table="sim_transactions", source_record_id=t.transaction_id)
            for t in (failed_in_window or failed_total)[:10]
        ]
        if all(r.source_record_id != txn.transaction_id for r in refs):
            refs.append(
                EvidenceRefSchema(source_table="sim_transactions", source_record_id=txn.transaction_id)
            )
        findings.append(
            FindingCandidateSchema(
                finding_code="CARD_TESTING_BURST",
                category="velocity",
                severity=FindingSeverity.HIGH,
                is_benign_signal=False,
                score_contribution=30,
                confidence_score=base_confidence,
                subject_identifiers={"buyer_id": txn.buyer_id, "transaction_id": txn.transaction_id},
                evidence_refs=refs,
                metrics={
                    "failed_in_window": len(failed_in_window),
                    "total_failed_attempts": len(failed_total),
                    "attempts_in_window": len(in_window),
                },
                summary=(
                    f"Buyer {txn.buyer_id} recorded {len(failed_in_window)} declined attempts within 60m "
                    f"and {len(failed_total)} declined attempts overall in run {run_id}."
                ),
            )
        )

    if age_minutes <= 90 and len(post_signup_2h) >= 2:
        refs = [
            EvidenceRefSchema(source_table="sim_buyers", source_record_id=buyer.buyer_id),
            *[
                EvidenceRefSchema(source_table="sim_transactions", source_record_id=t.transaction_id)
                for t in post_signup_2h[:10]
            ],
        ]
        findings.append(
            FindingCandidateSchema(
                finding_code="NEW_ACCOUNT_RAPID_PURCHASES",
                category="velocity",
                severity=FindingSeverity.HIGH if len(post_signup_2h) >= 3 else FindingSeverity.MEDIUM,
                is_benign_signal=False,
                score_contribution=25,
                confidence_score=base_confidence,
                subject_identifiers={"buyer_id": txn.buyer_id, "transaction_id": txn.transaction_id},
                evidence_refs=refs,
                metrics={
                    "buyer_account_age_minutes": age_minutes,
                    "post_signup_2h_attempts": len(post_signup_2h),
                },
                summary=(
                    f"Buyer {txn.buyer_id} executed {len(post_signup_2h)} purchase attempts within "
                    f"120 minutes of account creation (subject age={age_minutes}m)."
                ),
            )
        )
    elif len(in_window) >= 4 and not failed_in_window:
        refs = [
            EvidenceRefSchema(source_table="sim_transactions", source_record_id=t.transaction_id)
            for t in in_window[:10]
        ]
        findings.append(
            FindingCandidateSchema(
                finding_code="BUYER_HIGH_VELOCITY_WINDOW",
                category="velocity",
                severity=FindingSeverity.MEDIUM,
                is_benign_signal=False,
                score_contribution=20,
                confidence_score=base_confidence,
                subject_identifiers={"buyer_id": txn.buyer_id, "transaction_id": txn.transaction_id},
                evidence_refs=refs,
                metrics={"attempts_in_window": len(in_window)},
                summary=(
                    f"Buyer {txn.buyer_id} initiated {len(in_window)} attempts within a 60-minute window."
                ),
            )
        )

    if not findings and age_minutes >= 7 * 24 * 60 and len(failed_total) == 0:
        findings.append(
            FindingCandidateSchema(
                finding_code="ESTABLISHED_BUYER_CADENCE",
                category="velocity",
                severity=FindingSeverity.INFO,
                is_benign_signal=True,
                score_contribution=-5,
                confidence_score=base_confidence,
                subject_identifiers={"buyer_id": txn.buyer_id, "transaction_id": txn.transaction_id},
                evidence_refs=[
                    EvidenceRefSchema(source_table="sim_buyers", source_record_id=buyer.buyer_id),
                    EvidenceRefSchema(
                        source_table="sim_transactions", source_record_id=txn.transaction_id
                    ),
                ],
                metrics={
                    "buyer_account_age_minutes": age_minutes,
                    "total_buyer_attempts": len(buyer_txns),
                },
                summary=(
                    f"Buyer {txn.buyer_id} has an established account ({age_minutes}m old) "
                    "with zero failed attempts."
                ),
            )
        )

    return BuyerVelocityAnalysisOutput(
        run_id=run_id,
        transaction_id=txn.transaction_id,
        buyer_id=txn.buyer_id,
        buyer_account_age_minutes=age_minutes,
        total_buyer_attempts=len(buyer_txns),
        failed_buyer_attempts=len(failed_total),
        attempts_in_window=len(in_window),
        failed_in_window=len(failed_in_window),
        coverage=QueryCoverageMetadata(
            records_examined=len(buyer_txns),
            total_available=total_buyer_txns,
            query_limit=query_limit,
            truncated=truncated,
        ),
        findings=findings,
        evidence_items=evidence_items,
        summary=(
            f"Buyer {txn.buyer_id}: {len(buyer_txns)}/{total_buyer_txns} attempts examined, "
            f"{len(failed_total)} failed, {len(in_window)} in 60m window."
        ),
    )


def analyze_delivery_evidence(
    session: Session,
    *,
    run_id: str,
    transaction_id: str,
    query_limit: int = 200,
    sim_repo: SimulatorRepository | None = None,
) -> DeliveryEvidenceAnalysisOutput:
    """Inspect digital delivery events and download volume for the subject transaction."""
    repo = sim_repo or SimulatorRepository()
    txn = _require_run_transaction(session, repo, run_id=run_id, transaction_id=transaction_id)

    deliveries, total_deliveries = repo.list_delivery_events_for_transactions_in_run(
        session, run_id, [txn.transaction_id], limit=query_limit
    )
    total_downloads = sum(d.download_count for d in deliveries)
    max_downloads = max((d.download_count for d in deliveries), default=0)
    has_completed = any(d.delivery_status == "DELIVERED" for d in deliveries)
    truncated = total_deliveries > len(deliveries)
    base_confidence = 75 if truncated else 95

    evidence_items: list[EvidenceItemSchema] = [
        EvidenceItemSchema(
            source_table="sim_transactions",
            source_record_id=txn.transaction_id,
            summary=f"Subject transaction {txn.transaction_id} status={txn.status}.",
            attributes={"status": txn.status, "gross_amount": txn.gross_amount},
        )
    ]
    for d in deliveries:
        evidence_items.append(
            EvidenceItemSchema(
                source_table="sim_delivery_events",
                source_record_id=d.delivery_event_id,
                summary=(
                    f"Delivery event {d.delivery_event_id}: status={d.delivery_status}, "
                    f"download_count={d.download_count}."
                ),
                attributes={
                    "delivery_status": d.delivery_status,
                    "download_count": d.download_count,
                    "device_id": d.device_id,
                    "synthetic_ip": d.synthetic_ip,
                },
            )
        )

    findings: list[FindingCandidateSchema] = []
    is_paid = txn.status in (
        SimTransactionStatus.RECORDED.value,
        SimTransactionStatus.PENDING_LEDGER.value,
    )
    if is_paid and len(deliveries) == 0:
        findings.append(
            FindingCandidateSchema(
                finding_code="MISSING_DELIVERY_EVIDENCE",
                category="delivery",
                severity=FindingSeverity.HIGH,
                is_benign_signal=False,
                score_contribution=28,
                confidence_score=base_confidence,
                subject_identifiers={"transaction_id": txn.transaction_id},
                evidence_refs=[
                    EvidenceRefSchema(
                        source_table="sim_transactions", source_record_id=txn.transaction_id
                    )
                ],
                metrics={"transaction_status": txn.status, "delivery_event_count": 0},
                summary=(
                    f"Paid transaction {txn.transaction_id} ({txn.status}) has zero recorded delivery events."
                ),
            )
        )
    elif max_downloads >= 10 or total_downloads >= 10:
        refs = [
            EvidenceRefSchema(
                source_table="sim_delivery_events", source_record_id=d.delivery_event_id
            )
            for d in deliveries[:10]
        ]
        findings.append(
            FindingCandidateSchema(
                finding_code="EXCESSIVE_DOWNLOAD_COUNT",
                category="delivery",
                severity=FindingSeverity.HIGH if max_downloads >= 20 else FindingSeverity.MEDIUM,
                is_benign_signal=False,
                score_contribution=24 if max_downloads >= 20 else 18,
                confidence_score=base_confidence,
                subject_identifiers={"transaction_id": txn.transaction_id},
                evidence_refs=refs,
                metrics={
                    "total_download_count": total_downloads,
                    "max_single_event_downloads": max_downloads,
                },
                summary=(
                    f"Transaction {txn.transaction_id} recorded {total_downloads} total downloads "
                    f"(max single event={max_downloads})."
                ),
            )
        )
    elif has_completed and 1 <= total_downloads <= 5:
        refs = [
            EvidenceRefSchema(
                source_table="sim_delivery_events", source_record_id=d.delivery_event_id
            )
            for d in deliveries[:5]
        ]
        findings.append(
            FindingCandidateSchema(
                finding_code="NORMAL_DELIVERY_CONFIRMED",
                category="delivery",
                severity=FindingSeverity.INFO,
                is_benign_signal=True,
                score_contribution=-5,
                confidence_score=base_confidence,
                subject_identifiers={"transaction_id": txn.transaction_id},
                evidence_refs=refs,
                metrics={
                    "delivery_event_count": len(deliveries),
                    "total_download_count": total_downloads,
                },
                summary=(
                    f"Transaction {txn.transaction_id} has confirmed delivery ({total_downloads} downloads)."
                ),
            )
        )

    return DeliveryEvidenceAnalysisOutput(
        run_id=run_id,
        transaction_id=txn.transaction_id,
        transaction_status=txn.status,
        delivery_event_count=len(deliveries),
        total_download_count=total_downloads,
        max_single_event_downloads=max_downloads,
        has_completed_delivery=has_completed,
        coverage=QueryCoverageMetadata(
            records_examined=len(deliveries),
            total_available=total_deliveries,
            query_limit=query_limit,
            truncated=truncated,
        ),
        findings=findings,
        evidence_items=evidence_items,
        summary=(
            f"Delivery inspection for {txn.transaction_id}: {len(deliveries)} events, "
            f"total_downloads={total_downloads}, completed={has_completed}."
        ),
    )


def analyze_refund_history(
    session: Session,
    *,
    run_id: str,
    transaction_id: str,
    query_limit: int = 200,
    sim_repo: SimulatorRepository | None = None,
    ledger_repo: LedgerRepository | None = None,
) -> RefundHistoryAnalysisOutput:
    """Analyze buyer and transaction refund history alongside bounded M2 ledger records."""
    s_repo = sim_repo or SimulatorRepository()
    l_repo = ledger_repo or LedgerRepository()
    txn = _require_run_transaction(session, s_repo, run_id=run_id, transaction_id=transaction_id)

    buyer_txns, total_buyer_txns = s_repo.list_transactions_for_buyer_in_run(
        session, run_id, txn.buyer_id, limit=query_limit
    )
    recorded_buyer_txns = [
        t for t in buyer_txns if t.status == SimTransactionStatus.RECORDED.value
    ]
    buyer_txn_ids = [t.transaction_id for t in buyer_txns]
    refunds, total_refunds = s_repo.list_refund_records_for_transactions_in_run(
        session, run_id, buyer_txn_ids, limit=query_limit
    )
    subject_refunds = [r for r in refunds if r.transaction_id == txn.transaction_id]
    subject_refund_total = sum(r.refund_amount for r in subject_refunds)

    recorded_count = len(recorded_buyer_txns)
    refund_count = len(refunds)
    buyer_refund_ratio_bps = (
        (refund_count * 10_000) // recorded_count if recorded_count > 0 else 0
    )

    ledger_escalated = False
    ledger_approvals: list[Any] = []
    ledger_events: list[Any] = []
    if txn.ledger_sale_id is not None:
        ledger_events = l_repo.list_events_for_sale(
            session, txn.ledger_sale_id, limit=query_limit
        )
        ledger_approvals = l_repo.list_approvals_for_sale(
            session, txn.ledger_sale_id, limit=query_limit
        )
        ledger_escalated = any(
            ev.event_type == LedgerEventType.ESCALATED.value for ev in ledger_events
        )

    evidence_items: list[EvidenceItemSchema] = [
        EvidenceItemSchema(
            source_table="sim_transactions",
            source_record_id=txn.transaction_id,
            summary=f"Subject transaction {txn.transaction_id} gross_amount={txn.gross_amount}.",
            attributes={"gross_amount": txn.gross_amount, "ledger_sale_id": txn.ledger_sale_id},
        )
    ]
    for r in refunds:
        evidence_items.append(
            EvidenceItemSchema(
                source_table="sim_refund_records",
                source_record_id=r.refund_record_id,
                summary=f"Refund {r.refund_record_id} on {r.transaction_id}: amount={r.refund_amount}, status={r.status}.",
                attributes={"refund_amount": r.refund_amount, "status": r.status},
            )
        )
    for ev in ledger_events:
        if ev.event_type in (
            LedgerEventType.REFUNDED.value,
            LedgerEventType.ESCALATED.value,
            LedgerEventType.HOLD_EXTENDED.value,
        ):
            evidence_items.append(
                EvidenceItemSchema(
                    source_table="ledger_events",
                    source_record_id=ev.event_id,
                    summary=f"Ledger event {ev.event_id} ({ev.event_type}, amount={ev.amount}).",
                    attributes={"event_type": ev.event_type, "amount": ev.amount},
                )
            )
    for appr in ledger_approvals:
        evidence_items.append(
            EvidenceItemSchema(
                source_table="ledger_approvals",
                source_record_id=appr.approval_id,
                summary=f"Ledger approval {appr.approval_id} ({appr.action_type}).",
                attributes={"action_type": appr.action_type},
            )
        )

    truncated = (total_buyer_txns > len(buyer_txns)) or (total_refunds > len(refunds))
    base_confidence = 75 if truncated else 90
    findings: list[FindingCandidateSchema] = []

    if refund_count >= 2 or (recorded_count >= 2 and buyer_refund_ratio_bps >= 5_000):
        refs = [
            EvidenceRefSchema(source_table="sim_refund_records", source_record_id=r.refund_record_id)
            for r in refunds[:10]
        ]
        findings.append(
            FindingCandidateSchema(
                finding_code="REPEAT_REFUND_PATTERN",
                category="refund",
                severity=FindingSeverity.HIGH,
                is_benign_signal=False,
                score_contribution=28,
                confidence_score=base_confidence,
                subject_identifiers={"buyer_id": txn.buyer_id, "transaction_id": txn.transaction_id},
                evidence_refs=refs,
                metrics={
                    "buyer_refund_count": refund_count,
                    "buyer_recorded_purchase_count": recorded_count,
                    "buyer_refund_ratio_bps": buyer_refund_ratio_bps,
                },
                summary=(
                    f"Buyer {txn.buyer_id} submitted {refund_count} refund requests across "
                    f"{recorded_count} recorded purchases (ratio={buyer_refund_ratio_bps} bps)."
                ),
            )
        )

    subject_refund_bps = (
        (subject_refund_total * 10_000) // txn.gross_amount if txn.gross_amount > 0 else 0
    )
    if subject_refunds and subject_refund_bps >= 5_000:
        refs = [
            EvidenceRefSchema(source_table="sim_refund_records", source_record_id=r.refund_record_id)
            for r in subject_refunds[:5]
        ]
        findings.append(
            FindingCandidateSchema(
                finding_code="HIGH_RATIO_REFUND_REQUEST",
                category="refund",
                severity=FindingSeverity.MEDIUM,
                is_benign_signal=False,
                score_contribution=18,
                confidence_score=base_confidence,
                subject_identifiers={"transaction_id": txn.transaction_id},
                evidence_refs=refs,
                metrics={
                    "subject_refund_total_minor_units": subject_refund_total,
                    "gross_amount_minor_units": txn.gross_amount,
                    "subject_refund_ratio_bps": subject_refund_bps,
                },
                summary=(
                    f"Subject transaction {txn.transaction_id} has refund requests totaling "
                    f"{subject_refund_total} of {txn.gross_amount} minor units ({subject_refund_bps} bps)."
                ),
            )
        )
    elif len(subject_refunds) == 1 and refund_count == 1 and subject_refund_bps < 5_000:
        findings.append(
            FindingCandidateSchema(
                finding_code="ISOLATED_MODEST_PARTIAL_REFUND",
                category="refund",
                severity=FindingSeverity.INFO,
                is_benign_signal=True,
                score_contribution=-4,
                confidence_score=base_confidence,
                subject_identifiers={"transaction_id": txn.transaction_id},
                evidence_refs=[
                    EvidenceRefSchema(
                        source_table="sim_refund_records",
                        source_record_id=subject_refunds[0].refund_record_id,
                    )
                ],
                metrics={"subject_refund_ratio_bps": subject_refund_bps},
                summary=(
                    f"Transaction {txn.transaction_id} has an isolated partial refund request "
                    f"({subject_refund_bps} bps of gross amount)."
                ),
            )
        )

    if ledger_escalated:
        esc_events = [
            ev for ev in ledger_events if ev.event_type == LedgerEventType.ESCALATED.value
        ]
        findings.append(
            FindingCandidateSchema(
                finding_code="LEDGER_SALE_ESCALATED",
                category="ledger_integrity",
                severity=FindingSeverity.HIGH,
                is_benign_signal=False,
                score_contribution=18,
                confidence_score=base_confidence,
                subject_identifiers={
                    "transaction_id": txn.transaction_id,
                    "sale_id": txn.ledger_sale_id or "",
                },
                evidence_refs=[
                    EvidenceRefSchema(source_table="ledger_events", source_record_id=ev.event_id)
                    for ev in esc_events[:5]
                ],
                metrics={"approval_count": len(ledger_approvals)},
                summary=f"Linked ledger sale {txn.ledger_sale_id} has an ESCALATED ledger event.",
            )
        )

    return RefundHistoryAnalysisOutput(
        run_id=run_id,
        transaction_id=txn.transaction_id,
        buyer_id=txn.buyer_id,
        ledger_sale_id=txn.ledger_sale_id,
        subject_refund_count=len(subject_refunds),
        subject_refund_total_minor_units=subject_refund_total,
        buyer_refund_count=refund_count,
        buyer_recorded_purchase_count=recorded_count,
        buyer_refund_ratio_bps=buyer_refund_ratio_bps,
        ledger_escalated=ledger_escalated,
        ledger_approval_count=len(ledger_approvals),
        coverage=QueryCoverageMetadata(
            records_examined=len(refunds),
            total_available=total_refunds,
            query_limit=query_limit,
            truncated=truncated,
        ),
        findings=findings,
        evidence_items=evidence_items,
        summary=(
            f"Refund analysis for {txn.transaction_id}: {len(subject_refunds)} subject refunds, "
            f"{refund_count} buyer refunds across {recorded_count} recorded sales."
        ),
    )


def analyze_transaction_pattern(
    session: Session,
    *,
    run_id: str,
    transaction_id: str,
    query_limit: int = 200,
    sim_repo: SimulatorRepository | None = None,
) -> TransactionPatternAnalysisOutput:
    """Analyze creator velocity bursts and amount outliers using deterministic bounded baselines."""
    repo = sim_repo or SimulatorRepository()
    txn = _require_run_transaction(session, repo, run_id=run_id, transaction_id=transaction_id)
    product = repo.get_product(session, txn.product_id)
    if product is None or product.run_id != run_id:
        raise ValueError(f"Product '{txn.product_id}' not found in run '{run_id}'.")

    creator_txns, total_creator_txns = repo.list_transactions_for_creator_in_run(
        session, run_id, txn.creator_id, limit=query_limit
    )

    window_start = txn.occurred_at - timedelta(minutes=15)
    window_end = txn.occurred_at + timedelta(minutes=15)
    txns_in_window = [
        t
        for t in creator_txns
        if window_start <= t.occurred_at <= window_end
        and t.status != SimTransactionStatus.FAILED_ATTEMPT.value
    ]
    distinct_buyers = sorted({t.buyer_id for t in creator_txns})

    # Deterministic comparable-product baseline sampling:
    # Prefer same currency + category when at least 3 comparable products exist;
    # otherwise fall back to run-wide same-currency ACTIVE products.
    cat_rows, cat_total = repo.sample_comparable_products_for_run(
        session,
        run_id,
        currency=txn.currency,
        category=product.category,
        status="ACTIVE",
        limit=query_limit,
    )
    if cat_total >= 3:
        baseline_rows, baseline_total = cat_rows, cat_total
        baseline_scope = "run_currency_same_category"
    else:
        baseline_rows, baseline_total = repo.sample_comparable_products_for_run(
            session,
            run_id,
            currency=txn.currency,
            category=None,
            status="ACTIVE",
            limit=query_limit,
        )
        baseline_scope = "run_currency_all_categories"

    baseline_sample_size = len(baseline_rows)
    baseline_truncated = baseline_total > query_limit
    baseline_coverage = (
        BaselineCoverage.INCOMPLETE if baseline_truncated else BaselineCoverage.COMPLETE
    )
    confidence_penalty = INCOMPLETE_BASELINE_CONFIDENCE_PENALTY if baseline_truncated else 0
    confidence_reason = "INCOMPLETE_BASELINE_COVERAGE" if baseline_truncated else None

    baseline_sampling = BaselineSamplingMetadata(
        baseline_sample_size=baseline_sample_size,
        baseline_query_limit=query_limit,
        baseline_total_comparable_count=baseline_total,
        baseline_truncated=baseline_truncated,
        baseline_coverage=baseline_coverage,
        baseline_ordering=BASELINE_ORDERING,
        baseline_scope=baseline_scope,
        confidence_penalty_applied=confidence_penalty,
        confidence_adjustment_reason=confidence_reason,
    )

    sorted_prices = sorted(p.price_minor_units for p in baseline_rows)
    baseline_median = _integer_median(sorted_prices)
    baseline_p75 = _integer_p75(sorted_prices)
    price_ratio_bps = (
        (txn.gross_amount * 10_000) // baseline_median if baseline_median > 0 else 0
    )

    evidence_items: list[EvidenceItemSchema] = [
        EvidenceItemSchema(
            source_table="sim_transactions",
            source_record_id=txn.transaction_id,
            summary=f"Subject transaction {txn.transaction_id}: {txn.gross_amount} {txn.currency}.",
            attributes={
                "creator_id": txn.creator_id,
                "product_id": txn.product_id,
                "gross_amount": txn.gross_amount,
            },
        ),
        EvidenceItemSchema(
            source_table="sim_products",
            source_record_id=product.product_id,
            summary=f"Product {product.product_id}: {product.price_minor_units} {product.currency}, category={product.category}.",
            attributes={
                "price_minor_units": product.price_minor_units,
                "category": product.category,
            },
        ),
    ]
    for p in baseline_rows[:5]:
        if p.product_id != product.product_id:
            evidence_items.append(
                EvidenceItemSchema(
                    source_table="sim_products",
                    source_record_id=p.product_id,
                    summary=f"Comparable baseline product {p.product_id}: {p.price_minor_units} {p.currency}.",
                    attributes={"price_minor_units": p.price_minor_units},
                )
            )
    for t in txns_in_window[:10]:
        if t.transaction_id != txn.transaction_id:
            evidence_items.append(
                EvidenceItemSchema(
                    source_table="sim_transactions",
                    source_record_id=t.transaction_id,
                    summary=f"Creator burst transaction {t.transaction_id} at {t.occurred_at.isoformat()}.",
                    attributes={"gross_amount": t.gross_amount},
                )
            )

    creator_truncated = total_creator_txns > len(creator_txns)
    creator_confidence = 75 if creator_truncated else 90
    findings: list[FindingCandidateSchema] = []

    if len(txns_in_window) >= 4:
        findings.append(
            FindingCandidateSchema(
                finding_code="CREATOR_VELOCITY_SPIKE",
                category="velocity",
                severity=FindingSeverity.HIGH if len(txns_in_window) >= 6 else FindingSeverity.MEDIUM,
                is_benign_signal=False,
                score_contribution=24,
                confidence_score=creator_confidence,
                subject_identifiers={"creator_id": txn.creator_id, "transaction_id": txn.transaction_id},
                evidence_refs=[
                    EvidenceRefSchema(
                        source_table="sim_transactions", source_record_id=t.transaction_id
                    )
                    for t in txns_in_window[:10]
                ],
                metrics={"creator_txns_in_30m_window": len(txns_in_window)},
                summary=(
                    f"Creator {txn.creator_id} received {len(txns_in_window)} non-declined "
                    "transactions within a 30-minute window."
                ),
            )
        )

    # Outlier detection with explicit incomplete-coverage confidence reduction
    if baseline_sample_size >= 3 and price_ratio_bps >= 25_000 and txn.gross_amount >= baseline_p75 * 2:
        outlier_conf = 90 - confidence_penalty
        if baseline_truncated:
            outlier_conf = min(outlier_conf, INCOMPLETE_BASELINE_MAX_CONFIDENCE)
        coverage_clause = (
            f"evaluated over a deterministic sample of {baseline_sample_size} of {baseline_total} "
            "comparable products (incomplete baseline coverage; sample does not represent the entire product population)"
            if baseline_truncated
            else f"evaluated across all {baseline_sample_size} comparable products in scope"
        )
        findings.append(
            FindingCandidateSchema(
                finding_code="AMOUNT_OUTLIER_DETECTED",
                category="amount_pattern",
                severity=FindingSeverity.HIGH if price_ratio_bps >= 50_000 else FindingSeverity.MEDIUM,
                is_benign_signal=False,
                score_contribution=26 if price_ratio_bps >= 50_000 else 20,
                confidence_score=max(0, outlier_conf),
                subject_identifiers={
                    "transaction_id": txn.transaction_id,
                    "product_id": txn.product_id,
                },
                evidence_refs=[
                    EvidenceRefSchema(
                        source_table="sim_transactions", source_record_id=txn.transaction_id
                    ),
                    EvidenceRefSchema(
                        source_table="sim_products", source_record_id=product.product_id
                    ),
                ],
                metrics={
                    "gross_amount_minor_units": txn.gross_amount,
                    "baseline_median_minor_units": baseline_median,
                    "baseline_p75_minor_units": baseline_p75,
                    "price_ratio_bps": price_ratio_bps,
                    "baseline_sample_size": baseline_sample_size,
                    "baseline_total_comparable_count": baseline_total,
                    "baseline_query_limit": query_limit,
                    "baseline_truncated": baseline_truncated,
                    "baseline_coverage": baseline_coverage.value,
                    "baseline_ordering": BASELINE_ORDERING,
                },
                summary=(
                    f"Transaction {txn.transaction_id} amount ({txn.gross_amount} {txn.currency}) is "
                    f"{price_ratio_bps} bps of comparable median ({baseline_median} {txn.currency}), {coverage_clause}."
                ),
            )
        )
    elif not findings and len(distinct_buyers) >= 2 and price_ratio_bps < 20_000:
        benign_conf = min(90 - confidence_penalty, INCOMPLETE_BASELINE_MAX_CONFIDENCE if baseline_truncated else 90)
        findings.append(
            FindingCandidateSchema(
                finding_code="STEADY_CREATOR_PRICING_AND_CADENCE",
                category="amount_pattern",
                severity=FindingSeverity.INFO,
                is_benign_signal=True,
                score_contribution=-4,
                confidence_score=max(0, benign_conf),
                subject_identifiers={"creator_id": txn.creator_id, "transaction_id": txn.transaction_id},
                evidence_refs=[
                    EvidenceRefSchema(
                        source_table="sim_transactions", source_record_id=txn.transaction_id
                    ),
                    EvidenceRefSchema(
                        source_table="sim_products", source_record_id=product.product_id
                    ),
                ],
                metrics={
                    "price_ratio_bps": price_ratio_bps,
                    "baseline_coverage": baseline_coverage.value,
                    "baseline_sample_size": baseline_sample_size,
                    "baseline_total_comparable_count": baseline_total,
                },
                summary=(
                    f"Creator {txn.creator_id} transaction amount and cadence align with sampled "
                    f"comparable products ({baseline_sample_size}/{baseline_total} products, coverage={baseline_coverage.value})."
                ),
            )
        )

    return TransactionPatternAnalysisOutput(
        run_id=run_id,
        transaction_id=txn.transaction_id,
        creator_id=txn.creator_id,
        product_id=txn.product_id,
        gross_amount_minor_units=txn.gross_amount,
        currency=txn.currency,
        creator_txns_in_window=len(txns_in_window),
        creator_distinct_buyers=len(distinct_buyers),
        baseline_median_minor_units=baseline_median,
        baseline_p75_minor_units=baseline_p75,
        price_ratio_bps=price_ratio_bps,
        baseline_sampling=baseline_sampling,
        coverage=QueryCoverageMetadata(
            records_examined=len(creator_txns),
            total_available=total_creator_txns,
            query_limit=query_limit,
            truncated=creator_truncated,
        ),
        findings=findings,
        evidence_items=evidence_items,
        summary=(
            f"Transaction pattern for {txn.transaction_id}: creator window count={len(txns_in_window)}, "
            f"baseline sample={baseline_sample_size}/{baseline_total} ({baseline_coverage.value})."
        ),
    )


def analyze_entity_relationships(
    session: Session,
    *,
    run_id: str,
    transaction_id: str,
    query_limit: int = 200,
    sim_repo: SimulatorRepository | None = None,
) -> EntityRelationshipAnalysisOutput:
    """Detect shared device_id and synthetic_ip links across distinct buyer accounts in the run."""
    repo = sim_repo or SimulatorRepository()
    txn = _require_run_transaction(session, repo, run_id=run_id, transaction_id=transaction_id)

    subject_deliveries, _ = repo.list_delivery_events_for_transactions_in_run(
        session, run_id, [txn.transaction_id], limit=query_limit
    )
    device_ids = sorted({d.device_id for d in subject_deliveries})
    ip_addrs = sorted({d.synthetic_ip for d in subject_deliveries})

    device_events: list[Any] = []
    ip_events: list[Any] = []
    total_related = 0
    for dev_id in device_ids:
        rows, cnt = repo.list_delivery_events_by_device_in_run(
            session, run_id, dev_id, limit=query_limit
        )
        device_events.extend(rows)
        total_related += cnt
    for ip_addr in ip_addrs:
        rows, cnt = repo.list_delivery_events_by_ip_in_run(
            session, run_id, ip_addr, limit=query_limit
        )
        ip_events.extend(rows)
        total_related += cnt

    related_txn_ids = sorted(
        {ev.transaction_id for ev in [*device_events, *ip_events]}
    )
    related_txns = repo.get_transactions_by_ids_in_run(
        session, run_id, related_txn_ids, limit=query_limit
    )
    txn_buyer_map = {t.transaction_id: t.buyer_id for t in related_txns}

    device_buyers: dict[str, set[str]] = {}
    for ev in device_events:
        b_id = txn_buyer_map.get(ev.transaction_id)
        if b_id:
            device_buyers.setdefault(ev.device_id, set()).add(b_id)

    ip_buyers: dict[str, set[str]] = {}
    for ev in ip_events:
        b_id = txn_buyer_map.get(ev.transaction_id)
        if b_id:
            ip_buyers.setdefault(ev.synthetic_ip, set()).add(b_id)

    shared_buyers_all = sorted(
        {
            b_id
            for group in [*device_buyers.values(), *ip_buyers.values()]
            if len(group) >= 2
            for b_id in group
        }
    )

    evidence_items: list[EvidenceItemSchema] = [
        EvidenceItemSchema(
            source_table="sim_transactions",
            source_record_id=txn.transaction_id,
            summary=f"Subject transaction {txn.transaction_id} buyer={txn.buyer_id}.",
            attributes={"buyer_id": txn.buyer_id},
        )
    ]
    seen_ev_ids: set[str] = set()
    for ev in [*subject_deliveries, *device_events, *ip_events]:
        if ev.delivery_event_id not in seen_ev_ids:
            seen_ev_ids.add(ev.delivery_event_id)
            evidence_items.append(
                EvidenceItemSchema(
                    source_table="sim_delivery_events",
                    source_record_id=ev.delivery_event_id,
                    summary=(
                        f"Delivery {ev.delivery_event_id} on {ev.transaction_id}: "
                        f"device={ev.device_id}, ip={ev.synthetic_ip}."
                    ),
                    attributes={"device_id": ev.device_id, "synthetic_ip": ev.synthetic_ip},
                )
            )

    examined_events = len(seen_ev_ids)
    truncated = total_related > (len(device_events) + len(ip_events))
    confidence = 75 if truncated else 95
    findings: list[FindingCandidateSchema] = []

    for dev_id, buyers in sorted(device_buyers.items()):
        if len(buyers) >= 2:
            matching_evs = [e for e in device_events if e.device_id == dev_id]
            findings.append(
                FindingCandidateSchema(
                    finding_code="SHARED_DEVICE_ACROSS_BUYERS",
                    category="entity_link",
                    severity=FindingSeverity.HIGH,
                    is_benign_signal=False,
                    score_contribution=28,
                    confidence_score=confidence,
                    subject_identifiers={"device_id": dev_id, "buyer_id": txn.buyer_id},
                    evidence_refs=[
                        EvidenceRefSchema(
                            source_table="sim_delivery_events",
                            source_record_id=e.delivery_event_id,
                        )
                        for e in matching_evs[:10]
                    ],
                    metrics={
                        "distinct_buyer_count": len(buyers),
                        "shared_buyer_ids": sorted(buyers),
                    },
                    summary=(
                        f"Device '{dev_id}' is shared across {len(buyers)} distinct buyer accounts "
                        f"in run {run_id}."
                    ),
                )
            )

    for ip_addr, buyers in sorted(ip_buyers.items()):
        if len(buyers) >= 2:
            matching_evs = [e for e in ip_events if e.synthetic_ip == ip_addr]
            findings.append(
                FindingCandidateSchema(
                    finding_code="SHARED_IP_ACROSS_BUYERS",
                    category="entity_link",
                    severity=FindingSeverity.MEDIUM,
                    is_benign_signal=False,
                    score_contribution=20,
                    confidence_score=confidence,
                    subject_identifiers={"synthetic_ip": ip_addr, "buyer_id": txn.buyer_id},
                    evidence_refs=[
                        EvidenceRefSchema(
                            source_table="sim_delivery_events",
                            source_record_id=e.delivery_event_id,
                        )
                        for e in matching_evs[:10]
                    ],
                    metrics={
                        "distinct_buyer_count": len(buyers),
                        "shared_buyer_ids": sorted(buyers),
                    },
                    summary=(
                        f"Synthetic IP '{ip_addr}' is shared across {len(buyers)} distinct buyer accounts "
                        f"in run {run_id}."
                    ),
                )
            )

    if not findings and subject_deliveries:
        findings.append(
            FindingCandidateSchema(
                finding_code="ISOLATED_BUYER_DEVICE_IP",
                category="entity_link",
                severity=FindingSeverity.INFO,
                is_benign_signal=True,
                score_contribution=-4,
                confidence_score=confidence,
                subject_identifiers={"buyer_id": txn.buyer_id, "transaction_id": txn.transaction_id},
                evidence_refs=[
                    EvidenceRefSchema(
                        source_table="sim_delivery_events",
                        source_record_id=d.delivery_event_id,
                    )
                    for d in subject_deliveries[:5]
                ],
                metrics={"observed_device_count": len(device_ids)},
                summary=f"Buyer {txn.buyer_id} device/IP identifiers do not overlap with other buyers.",
            )
        )

    max_dev_buyers = max((len(v) for v in device_buyers.values()), default=0)
    max_ip_buyers = max((len(v) for v in ip_buyers.values()), default=0)

    return EntityRelationshipAnalysisOutput(
        run_id=run_id,
        transaction_id=txn.transaction_id,
        buyer_id=txn.buyer_id,
        observed_device_ids=device_ids,
        observed_synthetic_ips=ip_addrs,
        shared_device_buyer_count=max_dev_buyers,
        shared_ip_buyer_count=max_ip_buyers,
        shared_buyer_ids=shared_buyers_all,
        coverage=QueryCoverageMetadata(
            records_examined=examined_events,
            total_available=max(examined_events, total_related),
            query_limit=query_limit,
            truncated=truncated,
        ),
        findings=findings,
        evidence_items=evidence_items,
        summary=(
            f"Entity link inspection for {txn.transaction_id}: {len(shared_buyers_all)} linked buyers "
            f"across {len(device_ids)} devices and {len(ip_addrs)} synthetic IPs."
        ),
    )


def summarize_and_verify_evidence(
    session: Session,
    *,
    run_id: str,
    transaction_id: str,
    query_limit: int = 200,
    collected_evidence_refs: list[EvidenceRefSchema] | None = None,
    collected_findings_count: int = 0,
    sim_repo: SimulatorRepository | None = None,
    ledger_repo: LedgerRepository | None = None,
    verifier: ProvenanceVerifier | None = None,
) -> EvidenceSummarizationOutput:
    """Verify run-scoped M2/M3 provenance for all collected evidence refs and ledger linkage."""
    s_repo = sim_repo or SimulatorRepository()
    l_repo = ledger_repo or LedgerRepository()
    prov = verifier or ProvenanceVerifier()
    txn = _require_run_transaction(session, s_repo, run_id=run_id, transaction_id=transaction_id)

    refs_to_check: list[EvidenceRefSchema] = list(collected_evidence_refs or [])
    refs_to_check.append(
        EvidenceRefSchema(source_table="sim_transactions", source_record_id=txn.transaction_id)
    )

    ledger_linked = False
    ledger_events_count = 0
    ledger_approvals_count = 0
    if txn.ledger_sale_id is not None:
        sale = l_repo.get_sale(session, txn.ledger_sale_id)
        if sale is not None:
            ledger_linked = True
            refs_to_check.append(
                EvidenceRefSchema(source_table="ledger_sales", source_record_id=sale.sale_id)
            )
            events = l_repo.list_events_for_sale(session, sale.sale_id, limit=query_limit)
            approvals = l_repo.list_approvals_for_sale(session, sale.sale_id, limit=query_limit)
            ledger_events_count = len(events)
            ledger_approvals_count = len(approvals)
            for ev in events:
                refs_to_check.append(
                    EvidenceRefSchema(source_table="ledger_events", source_record_id=ev.event_id)
                )
            for appr in approvals:
                refs_to_check.append(
                    EvidenceRefSchema(
                        source_table="ledger_approvals", source_record_id=appr.approval_id
                    )
                )

    seen_keys: set[str] = set()
    verified_keys: list[str] = []
    evidence_items: list[EvidenceItemSchema] = []
    missing_count = 0
    mismatch_count = 0

    for ref in refs_to_check:
        key = build_evidence_key(ref.source_table, ref.source_record_id)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        res = prov.verify_reference(
            session,
            run_id=run_id,
            source_table=ref.source_table,
            source_record_id=ref.source_record_id,
        )
        if res.verification_status == EvidenceVerificationStatus.VERIFIED:
            verified_keys.append(res.evidence_key)
            evidence_items.append(
                EvidenceItemSchema(
                    source_table=res.source_table,
                    source_record_id=res.source_record_id,
                    summary=res.default_summary,
                    attributes=res.payload_snapshot,
                )
            )
        elif res.verification_status == EvidenceVerificationStatus.MISSING:
            missing_count += 1
        else:
            mismatch_count += 1

    findings: list[FindingCandidateSchema] = []
    if txn.status == SimTransactionStatus.RECORDED.value and not ledger_linked:
        findings.append(
            FindingCandidateSchema(
                finding_code="LEDGER_LINKAGE_GAP",
                category="ledger_integrity",
                severity=FindingSeverity.HIGH,
                is_benign_signal=False,
                score_contribution=20,
                confidence_score=95,
                subject_identifiers={"transaction_id": txn.transaction_id},
                evidence_refs=[
                    EvidenceRefSchema(
                        source_table="sim_transactions", source_record_id=txn.transaction_id
                    )
                ],
                metrics={"transaction_status": txn.status, "ledger_sale_id": txn.ledger_sale_id},
                summary=(
                    f"Transaction {txn.transaction_id} is marked RECORDED without a valid linked M2 ledger sale."
                ),
            )
        )

    return EvidenceSummarizationOutput(
        run_id=run_id,
        transaction_id=txn.transaction_id,
        verified_count=len(verified_keys),
        missing_count=missing_count,
        run_mismatch_count=mismatch_count,
        ledger_linked=ledger_linked,
        ledger_sale_id=txn.ledger_sale_id,
        ledger_event_count=ledger_events_count,
        ledger_approval_count=ledger_approvals_count,
        verified_evidence_keys=sorted(verified_keys),
        findings=findings,
        evidence_items=evidence_items,
        summary=(
            f"Verified {len(verified_keys)} evidence items across {collected_findings_count} findings "
            f"(missing={missing_count}, mismatch={mismatch_count}, ledger_linked={ledger_linked})."
        ),
    )


def score_investigation_risk(payload: RiskAssessmentInput) -> RiskAssessmentOutput:
    """Compute integer-only risk score, category caps, duplicate suppression, benign offsets, and confidence."""
    risk_findings = [f for f in payload.findings if not f.is_benign_signal and f.score_contribution > 0]
    benign_findings = [f for f in payload.findings if f.is_benign_signal]

    raw_risk_points = sum(f.score_contribution for f in risk_findings)

    # Deterministic duplicate-signal suppression by (category, finding_code)
    grouped: dict[tuple[str, str], list[FindingCandidateSchema]] = {}
    for f in risk_findings:
        grouped.setdefault((f.category, f.finding_code), []).append(f)

    category_totals: dict[str, int] = {}
    duplicate_suppressed_points = 0
    has_high_or_critical = False

    for (category, _code), items in sorted(grouped.items()):
        ordered = sorted(items, key=lambda item: (-item.score_contribution, item.summary))
        for idx, item in enumerate(ordered):
            if item.severity in (FindingSeverity.HIGH, FindingSeverity.CRITICAL):
                has_high_or_critical = True
            if idx == 0:
                effective = item.score_contribution
            elif idx == 1:
                effective = item.score_contribution // 2
                duplicate_suppressed_points += item.score_contribution - effective
            else:
                effective = 0
                duplicate_suppressed_points += item.score_contribution
            category_totals[category] = category_totals.get(category, 0) + effective

    capped_category_points: dict[str, int] = {}
    for category, raw_cat_total in sorted(category_totals.items()):
        cap = CATEGORY_CAPS.get(category, 25)
        capped_category_points[category] = min(raw_cat_total, cap)

    pre_benign_score = sum(capped_category_points.values())

    # Benign deductions (bounded so benign signals temper mild noise without erasing severe threats)
    raw_benign_magnitude = sum(abs(f.score_contribution) for f in benign_findings)
    max_benign_cap = 15 if has_high_or_critical else 20
    benign_deduction_points = min(raw_benign_magnitude, max_benign_cap, pre_benign_score)

    final_risk_score = max(0, min(100, pre_benign_score - benign_deduction_points))

    # Confidence scoring (evidence completeness & quality, NOT risk severity)
    base_confidence = 95
    penalties: dict[str, int] = {}
    if payload.baseline_sampling is not None and payload.baseline_sampling.baseline_truncated:
        penalties["incomplete_baseline_coverage"] = 25
    if payload.any_query_truncated:
        penalties["truncated_query_coverage"] = 10
    if payload.missing_evidence_count > 0:
        penalties["missing_or_unverified_evidence"] = min(40, payload.missing_evidence_count * 15)
    if payload.upstream_failed_steps > 0:
        penalties["upstream_step_failures"] = min(50, payload.upstream_failed_steps * 25)
    if pre_benign_score > 0 and raw_benign_magnitude > 0:
        penalties["conflicting_signals"] = 10

    final_confidence_score = max(0, min(100, base_confidence - sum(penalties.values())))
    if payload.baseline_sampling is not None and payload.baseline_sampling.baseline_truncated:
        final_confidence_score = min(final_confidence_score, 70)

    # INDETERMINATE conditions
    indeterminate_reasons: list[str] = []
    if payload.upstream_failed_steps > 0:
        indeterminate_reasons.append(
            f"{payload.upstream_failed_steps} upstream investigation step(s) failed or remain unresolved."
        )
    if payload.missing_evidence_count > 0:
        indeterminate_reasons.append(
            f"{payload.missing_evidence_count} referenced evidence record(s) failed provenance verification."
        )
    if payload.verified_evidence_count == 0:
        indeterminate_reasons.append("Zero verified evidence records are available for assessment.")

    is_indeterminate = len(indeterminate_reasons) > 0
    if is_indeterminate:
        risk_band = RiskBand.INDETERMINATE
        recommended_action = RecommendedAction.MANUAL_REVIEW_INDETERMINATE
    elif final_risk_score >= 80:
        risk_band = RiskBand.HIGH
        recommended_action = RecommendedAction.HUMAN_ESCALATION_RECOMMENDED
    elif final_risk_score >= 60:
        risk_band = RiskBand.ELEVATED
        recommended_action = RecommendedAction.EXTEND_HOLD_RECOMMENDED
    elif final_risk_score >= 35:
        risk_band = RiskBand.MODERATE
        recommended_action = RecommendedAction.EXTEND_HOLD_RECOMMENDED
    elif final_risk_score >= 15:
        risk_band = RiskBand.LOW
        recommended_action = RecommendedAction.STANDARD_HOLD_REVIEW
    else:
        risk_band = RiskBand.MINIMAL
        recommended_action = RecommendedAction.NO_ACTION_MONITOR

    baseline_summary = (
        payload.baseline_sampling.model_dump(mode="json")
        if payload.baseline_sampling is not None
        else {"baseline_coverage": "NOT_APPLICABLE"}
    )

    return RiskAssessmentOutput(
        run_id=payload.run_id,
        transaction_id=payload.transaction_id,
        risk_score=final_risk_score,
        confidence_score=final_confidence_score,
        risk_band=risk_band.value,
        recommended_action=recommended_action.value,
        is_indeterminate=is_indeterminate,
        indeterminate_reasons=indeterminate_reasons,
        raw_risk_points=raw_risk_points,
        capped_category_points=capped_category_points,
        category_caps=dict(CATEGORY_CAPS),
        duplicate_suppressed_points=duplicate_suppressed_points,
        benign_deduction_points=benign_deduction_points,
        base_confidence_score=base_confidence,
        confidence_penalties=penalties,
        baseline_coverage_summary=baseline_summary,
        interpretation_notice=INTERPRETATION_NOTICE,
        summary=(
            f"Risk assessment for {payload.transaction_id}: band={risk_band.value}, "
            f"risk_score={final_risk_score}/100, confidence_score={final_confidence_score}/100, "
            f"recommended_action={recommended_action.value}."
        ),
    )
