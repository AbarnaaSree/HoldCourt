"""Deterministic fingerprinting and read-only M2/M3 evidence provenance verification."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.investigation.exceptions import EvidenceProvenanceError
from app.ledger.models import ApprovalRecord, LedgerEvent, LedgerEvidence, LedgerSale
from app.schemas.investigation import EvidenceVerificationStatus
from app.simulator.models import (
    SimBuyer,
    SimCreator,
    SimDeliveryEvent,
    SimProduct,
    SimRefundRecord,
    SimTransaction,
)

SUPPORTED_EVIDENCE_TABLES: frozenset[str] = frozenset(
    {
        "sim_transactions",
        "sim_delivery_events",
        "sim_refund_records",
        "sim_products",
        "sim_buyers",
        "sim_creators",
        "ledger_sales",
        "ledger_events",
        "ledger_evidence",
        "ledger_approvals",
    }
)


def compute_canonical_sha256(payload: Any) -> str:
    """Compute a deterministic SHA-256 hex digest over canonical JSON."""
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def build_evidence_key(source_table: str, source_record_id: str) -> str:
    """Build canonical evidence identifier string."""
    return f"{source_table.strip()}:{source_record_id.strip()}"


def normalize_subject_identifiers(subject_identifiers: dict[str, str]) -> dict[str, str]:
    """Normalize subject/entity identifiers into a sorted deterministic mapping."""
    return {
        str(k).strip(): str(v).strip()
        for k, v in sorted(subject_identifiers.items(), key=lambda item: str(item[0]))
        if str(k).strip() and str(v).strip()
    }


def normalize_evidence_identifiers(evidence_identifiers: list[str]) -> list[str]:
    """Normalize and deduplicate supporting evidence identifiers deterministically."""
    return sorted({str(item).strip() for item in evidence_identifiers if str(item).strip()})


def compute_finding_fingerprint(
    *,
    investigation_id: str,
    capability_id: str,
    finding_code: str,
    category: str,
    subject_identifiers: dict[str, str],
    evidence_identifiers: list[str],
) -> str:
    """Compute deterministic finding fingerprint without volatile execution metadata."""
    canonical = {
        "investigation_id": investigation_id.strip(),
        "capability_id": capability_id.strip(),
        "finding_code": finding_code.strip(),
        "category": category.strip(),
        "subject_identifiers": normalize_subject_identifiers(subject_identifiers),
        "evidence_identifiers": normalize_evidence_identifiers(evidence_identifiers),
    }
    return compute_canonical_sha256(canonical)


def compute_evidence_fingerprint(
    *,
    investigation_id: str,
    run_id: str,
    source_table: str,
    source_record_id: str,
) -> str:
    """Compute deterministic evidence fingerprint scoped to an investigation and run."""
    canonical = {
        "investigation_id": investigation_id.strip(),
        "run_id": run_id.strip(),
        "source_table": source_table.strip(),
        "source_record_id": source_record_id.strip(),
    }
    return compute_canonical_sha256(canonical)


@dataclass(frozen=True, slots=True)
class VerifiedEvidenceRecord:
    """Result of verifying a single M2/M3 source record."""

    evidence_key: str
    source_table: str
    source_record_id: str
    run_id: str
    verification_status: EvidenceVerificationStatus
    payload_snapshot: dict[str, Any]
    default_summary: str


class ProvenanceVerifier:
    """Read-only provenance checker validating cited M2/M3 evidence inside the run scope."""

    def _sale_belongs_to_run(self, session: Session, *, run_id: str, sale_id: str) -> bool:
        stmt = (
            select(SimTransaction.transaction_id)
            .where(
                SimTransaction.run_id == run_id,
                SimTransaction.ledger_sale_id == sale_id,
            )
            .limit(1)
        )
        return session.scalar(stmt) is not None

    def verify_reference(
        self,
        session: Session,
        *,
        run_id: str,
        source_table: str,
        source_record_id: str,
    ) -> VerifiedEvidenceRecord:
        """Verify that (source_table, source_record_id) exists and belongs to run_id."""
        table = source_table.strip()
        rec_id = source_record_id.strip()
        evidence_key = build_evidence_key(table, rec_id)

        if table not in SUPPORTED_EVIDENCE_TABLES:
            raise EvidenceProvenanceError(
                f"Unsupported evidence source table '{table}' for record '{rec_id}'."
            )

        if table == "sim_transactions":
            row = session.get(SimTransaction, rec_id)
            if row is None:
                return VerifiedEvidenceRecord(
                    evidence_key=evidence_key,
                    source_table=table,
                    source_record_id=rec_id,
                    run_id=run_id,
                    verification_status=EvidenceVerificationStatus.MISSING,
                    payload_snapshot={},
                    default_summary=f"Missing transaction {rec_id}.",
                )
            if row.run_id != run_id:
                return VerifiedEvidenceRecord(
                    evidence_key=evidence_key,
                    source_table=table,
                    source_record_id=rec_id,
                    run_id=run_id,
                    verification_status=EvidenceVerificationStatus.RUN_MISMATCH,
                    payload_snapshot={},
                    default_summary=f"Transaction {rec_id} belongs to another simulation run.",
                )
            snapshot = {
                "transaction_id": row.transaction_id,
                "run_id": row.run_id,
                "buyer_id": row.buyer_id,
                "creator_id": row.creator_id,
                "product_id": row.product_id,
                "gross_amount": row.gross_amount,
                "currency": row.currency,
                "status": row.status,
                "occurred_at": row.occurred_at.isoformat(),
                "ledger_sale_id": row.ledger_sale_id,
            }
            return VerifiedEvidenceRecord(
                evidence_key=evidence_key,
                source_table=table,
                source_record_id=rec_id,
                run_id=run_id,
                verification_status=EvidenceVerificationStatus.VERIFIED,
                payload_snapshot=snapshot,
                default_summary=(
                    f"Verified transaction {row.transaction_id} "
                    f"({row.status}, {row.gross_amount} {row.currency})."
                ),
            )

        if table == "sim_delivery_events":
            row = session.get(SimDeliveryEvent, rec_id)
            if row is None:
                return VerifiedEvidenceRecord(
                    evidence_key=evidence_key,
                    source_table=table,
                    source_record_id=rec_id,
                    run_id=run_id,
                    verification_status=EvidenceVerificationStatus.MISSING,
                    payload_snapshot={},
                    default_summary=f"Missing delivery event {rec_id}.",
                )
            if row.run_id != run_id:
                return VerifiedEvidenceRecord(
                    evidence_key=evidence_key,
                    source_table=table,
                    source_record_id=rec_id,
                    run_id=run_id,
                    verification_status=EvidenceVerificationStatus.RUN_MISMATCH,
                    payload_snapshot={},
                    default_summary=f"Delivery event {rec_id} belongs to another simulation run.",
                )
            snapshot = {
                "delivery_event_id": row.delivery_event_id,
                "run_id": row.run_id,
                "transaction_id": row.transaction_id,
                "delivery_status": row.delivery_status,
                "download_count": row.download_count,
                "device_id": row.device_id,
                "synthetic_ip": row.synthetic_ip,
                "occurred_at": row.occurred_at.isoformat(),
            }
            return VerifiedEvidenceRecord(
                evidence_key=evidence_key,
                source_table=table,
                source_record_id=rec_id,
                run_id=run_id,
                verification_status=EvidenceVerificationStatus.VERIFIED,
                payload_snapshot=snapshot,
                default_summary=(
                    f"Verified delivery event {row.delivery_event_id} "
                    f"(status={row.delivery_status}, downloads={row.download_count})."
                ),
            )

        if table == "sim_refund_records":
            row = session.get(SimRefundRecord, rec_id)
            if row is None:
                return VerifiedEvidenceRecord(
                    evidence_key=evidence_key,
                    source_table=table,
                    source_record_id=rec_id,
                    run_id=run_id,
                    verification_status=EvidenceVerificationStatus.MISSING,
                    payload_snapshot={},
                    default_summary=f"Missing refund record {rec_id}.",
                )
            if row.run_id != run_id:
                return VerifiedEvidenceRecord(
                    evidence_key=evidence_key,
                    source_table=table,
                    source_record_id=rec_id,
                    run_id=run_id,
                    verification_status=EvidenceVerificationStatus.RUN_MISMATCH,
                    payload_snapshot={},
                    default_summary=f"Refund record {rec_id} belongs to another simulation run.",
                )
            snapshot = {
                "refund_record_id": row.refund_record_id,
                "run_id": row.run_id,
                "transaction_id": row.transaction_id,
                "refund_amount": row.refund_amount,
                "status": row.status,
                "occurred_at": row.occurred_at.isoformat(),
                "ledger_event_id": row.ledger_event_id,
            }
            return VerifiedEvidenceRecord(
                evidence_key=evidence_key,
                source_table=table,
                source_record_id=rec_id,
                run_id=run_id,
                verification_status=EvidenceVerificationStatus.VERIFIED,
                payload_snapshot=snapshot,
                default_summary=(
                    f"Verified refund record {row.refund_record_id} "
                    f"({row.status}, {row.refund_amount} minor units)."
                ),
            )

        if table == "sim_products":
            row = session.get(SimProduct, rec_id)
            if row is None:
                return VerifiedEvidenceRecord(
                    evidence_key=evidence_key,
                    source_table=table,
                    source_record_id=rec_id,
                    run_id=run_id,
                    verification_status=EvidenceVerificationStatus.MISSING,
                    payload_snapshot={},
                    default_summary=f"Missing product {rec_id}.",
                )
            if row.run_id != run_id:
                return VerifiedEvidenceRecord(
                    evidence_key=evidence_key,
                    source_table=table,
                    source_record_id=rec_id,
                    run_id=run_id,
                    verification_status=EvidenceVerificationStatus.RUN_MISMATCH,
                    payload_snapshot={},
                    default_summary=f"Product {rec_id} belongs to another simulation run.",
                )
            snapshot = {
                "product_id": row.product_id,
                "run_id": row.run_id,
                "creator_id": row.creator_id,
                "category": row.category,
                "price_minor_units": row.price_minor_units,
                "currency": row.currency,
                "status": row.status,
            }
            return VerifiedEvidenceRecord(
                evidence_key=evidence_key,
                source_table=table,
                source_record_id=rec_id,
                run_id=run_id,
                verification_status=EvidenceVerificationStatus.VERIFIED,
                payload_snapshot=snapshot,
                default_summary=(
                    f"Verified product {row.product_id} "
                    f"({row.price_minor_units} {row.currency}, category={row.category})."
                ),
            )

        if table == "sim_buyers":
            row = session.get(SimBuyer, rec_id)
            if row is None:
                return VerifiedEvidenceRecord(
                    evidence_key=evidence_key,
                    source_table=table,
                    source_record_id=rec_id,
                    run_id=run_id,
                    verification_status=EvidenceVerificationStatus.MISSING,
                    payload_snapshot={},
                    default_summary=f"Missing buyer {rec_id}.",
                )
            if row.run_id != run_id:
                return VerifiedEvidenceRecord(
                    evidence_key=evidence_key,
                    source_table=table,
                    source_record_id=rec_id,
                    run_id=run_id,
                    verification_status=EvidenceVerificationStatus.RUN_MISMATCH,
                    payload_snapshot={},
                    default_summary=f"Buyer {rec_id} belongs to another simulation run.",
                )
            snapshot = {
                "buyer_id": row.buyer_id,
                "run_id": row.run_id,
                "account_status": row.account_status,
                "account_created_at": row.account_created_at.isoformat(),
                "is_synthetic": row.is_synthetic,
            }
            return VerifiedEvidenceRecord(
                evidence_key=evidence_key,
                source_table=table,
                source_record_id=rec_id,
                run_id=run_id,
                verification_status=EvidenceVerificationStatus.VERIFIED,
                payload_snapshot=snapshot,
                default_summary=f"Verified synthetic buyer {row.buyer_id} ({row.account_status}).",
            )

        if table == "sim_creators":
            row = session.get(SimCreator, rec_id)
            if row is None:
                return VerifiedEvidenceRecord(
                    evidence_key=evidence_key,
                    source_table=table,
                    source_record_id=rec_id,
                    run_id=run_id,
                    verification_status=EvidenceVerificationStatus.MISSING,
                    payload_snapshot={},
                    default_summary=f"Missing creator {rec_id}.",
                )
            if row.run_id != run_id:
                return VerifiedEvidenceRecord(
                    evidence_key=evidence_key,
                    source_table=table,
                    source_record_id=rec_id,
                    run_id=run_id,
                    verification_status=EvidenceVerificationStatus.RUN_MISMATCH,
                    payload_snapshot={},
                    default_summary=f"Creator {rec_id} belongs to another simulation run.",
                )
            snapshot = {
                "creator_id": row.creator_id,
                "run_id": row.run_id,
                "account_status": row.account_status,
                "category": row.category,
                "account_created_at": row.account_created_at.isoformat(),
                "is_synthetic": row.is_synthetic,
            }
            return VerifiedEvidenceRecord(
                evidence_key=evidence_key,
                source_table=table,
                source_record_id=rec_id,
                run_id=run_id,
                verification_status=EvidenceVerificationStatus.VERIFIED,
                payload_snapshot=snapshot,
                default_summary=f"Verified synthetic creator {row.creator_id} ({row.account_status}).",
            )

        if table == "ledger_sales":
            row = session.get(LedgerSale, rec_id)
            if row is None:
                return VerifiedEvidenceRecord(
                    evidence_key=evidence_key,
                    source_table=table,
                    source_record_id=rec_id,
                    run_id=run_id,
                    verification_status=EvidenceVerificationStatus.MISSING,
                    payload_snapshot={},
                    default_summary=f"Missing ledger sale {rec_id}.",
                )
            if not self._sale_belongs_to_run(session, run_id=run_id, sale_id=row.sale_id):
                return VerifiedEvidenceRecord(
                    evidence_key=evidence_key,
                    source_table=table,
                    source_record_id=rec_id,
                    run_id=run_id,
                    verification_status=EvidenceVerificationStatus.RUN_MISMATCH,
                    payload_snapshot={},
                    default_summary=f"Ledger sale {rec_id} is not linked to run {run_id}.",
                )
            snapshot = {
                "sale_id": row.sale_id,
                "gross_amount": row.gross_amount,
                "platform_fee": row.platform_fee,
                "creator_share": row.creator_share,
                "currency": row.currency,
                "initial_hold_until": row.initial_hold_until.isoformat(),
            }
            return VerifiedEvidenceRecord(
                evidence_key=evidence_key,
                source_table=table,
                source_record_id=rec_id,
                run_id=run_id,
                verification_status=EvidenceVerificationStatus.VERIFIED,
                payload_snapshot=snapshot,
                default_summary=f"Verified ledger sale {row.sale_id} ({row.gross_amount} {row.currency}).",
            )

        if table == "ledger_events":
            row = session.get(LedgerEvent, rec_id)
            if row is None:
                return VerifiedEvidenceRecord(
                    evidence_key=evidence_key,
                    source_table=table,
                    source_record_id=rec_id,
                    run_id=run_id,
                    verification_status=EvidenceVerificationStatus.MISSING,
                    payload_snapshot={},
                    default_summary=f"Missing ledger event {rec_id}.",
                )
            if not self._sale_belongs_to_run(session, run_id=run_id, sale_id=row.sale_id):
                return VerifiedEvidenceRecord(
                    evidence_key=evidence_key,
                    source_table=table,
                    source_record_id=rec_id,
                    run_id=run_id,
                    verification_status=EvidenceVerificationStatus.RUN_MISMATCH,
                    payload_snapshot={},
                    default_summary=f"Ledger event {rec_id} is not linked to run {run_id}.",
                )
            snapshot = {
                "event_id": row.event_id,
                "sale_id": row.sale_id,
                "event_type": row.event_type,
                "amount": row.amount,
                "created_at": row.created_at.isoformat(),
            }
            return VerifiedEvidenceRecord(
                evidence_key=evidence_key,
                source_table=table,
                source_record_id=rec_id,
                run_id=run_id,
                verification_status=EvidenceVerificationStatus.VERIFIED,
                payload_snapshot=snapshot,
                default_summary=f"Verified ledger event {row.event_id} ({row.event_type}, {row.amount}).",
            )

        if table == "ledger_evidence":
            row = session.get(LedgerEvidence, rec_id)
            if row is None:
                return VerifiedEvidenceRecord(
                    evidence_key=evidence_key,
                    source_table=table,
                    source_record_id=rec_id,
                    run_id=run_id,
                    verification_status=EvidenceVerificationStatus.MISSING,
                    payload_snapshot={},
                    default_summary=f"Missing ledger evidence {rec_id}.",
                )
            if not self._sale_belongs_to_run(session, run_id=run_id, sale_id=row.sale_id):
                return VerifiedEvidenceRecord(
                    evidence_key=evidence_key,
                    source_table=table,
                    source_record_id=rec_id,
                    run_id=run_id,
                    verification_status=EvidenceVerificationStatus.RUN_MISMATCH,
                    payload_snapshot={},
                    default_summary=f"Ledger evidence {rec_id} is not linked to run {run_id}.",
                )
            snapshot = {
                "evidence_id": row.evidence_id,
                "sale_id": row.sale_id,
                "source_type": row.source_type,
                "created_at": row.created_at.isoformat(),
            }
            return VerifiedEvidenceRecord(
                evidence_key=evidence_key,
                source_table=table,
                source_record_id=rec_id,
                run_id=run_id,
                verification_status=EvidenceVerificationStatus.VERIFIED,
                payload_snapshot=snapshot,
                default_summary=f"Verified ledger evidence {row.evidence_id} ({row.source_type}).",
            )

        # table == "ledger_approvals"
        row = session.get(ApprovalRecord, rec_id)
        if row is None:
            return VerifiedEvidenceRecord(
                evidence_key=evidence_key,
                source_table=table,
                source_record_id=rec_id,
                run_id=run_id,
                verification_status=EvidenceVerificationStatus.MISSING,
                payload_snapshot={},
                default_summary=f"Missing ledger approval {rec_id}.",
            )
        if not self._sale_belongs_to_run(session, run_id=run_id, sale_id=row.sale_id):
            return VerifiedEvidenceRecord(
                evidence_key=evidence_key,
                source_table=table,
                source_record_id=rec_id,
                run_id=run_id,
                verification_status=EvidenceVerificationStatus.RUN_MISMATCH,
                payload_snapshot={},
                default_summary=f"Ledger approval {rec_id} is not linked to run {run_id}.",
            )
        snapshot = {
            "approval_id": row.approval_id,
            "sale_id": row.sale_id,
            "action_type": row.action_type,
            "max_approved_amount": row.max_approved_amount,
            "created_at": row.created_at.isoformat(),
        }
        return VerifiedEvidenceRecord(
            evidence_key=evidence_key,
            source_table=table,
            source_record_id=rec_id,
            run_id=run_id,
            verification_status=EvidenceVerificationStatus.VERIFIED,
            payload_snapshot=snapshot,
            default_summary=f"Verified ledger approval {row.approval_id} ({row.action_type}).",
        )
