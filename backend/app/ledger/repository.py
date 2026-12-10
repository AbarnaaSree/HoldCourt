"""Append-only repository for Hold Court ledger persistence.

Intentionally provides only creation and read queries. Update and delete methods
for ledger records do not exist.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.ledger.models import (
    ApprovalRecord,
    LedgerEvent,
    LedgerEventEvidence,
    LedgerEvidence,
    LedgerSale,
)


class LedgerRepository:
    """Append-only persistence gateway for sales, events, evidence, and approvals."""

    def add_sale(self, session: Session, sale: LedgerSale) -> None:
        session.add(sale)

    def get_sale(self, session: Session, sale_id: str) -> LedgerSale | None:
        return session.get(LedgerSale, sale_id)

    def add_evidence(self, session: Session, evidence: LedgerEvidence) -> None:
        session.add(evidence)

    def get_evidence(self, session: Session, evidence_id: str) -> LedgerEvidence | None:
        return session.get(LedgerEvidence, evidence_id)

    def add_approval(self, session: Session, approval: ApprovalRecord) -> None:
        session.add(approval)

    def get_approval(self, session: Session, approval_id: str) -> ApprovalRecord | None:
        return session.get(ApprovalRecord, approval_id)

    def add_event(self, session: Session, ledger_event: LedgerEvent) -> None:
        session.add(ledger_event)

    def add_event_evidence_link(
        self, session: Session, link: LedgerEventEvidence
    ) -> None:
        session.add(link)

    def get_event_by_id(self, session: Session, event_id: str) -> LedgerEvent | None:
        return session.get(LedgerEvent, event_id)

    def get_event_by_idempotency_key(
        self, session: Session, idempotency_key: str
    ) -> LedgerEvent | None:
        stmt = select(LedgerEvent).where(LedgerEvent.idempotency_key == idempotency_key)
        return session.scalar(stmt)

    def list_events_for_sale(
        self, session: Session, sale_id: str, *, limit: int | None = None
    ) -> list[LedgerEvent]:
        stmt = (
            select(LedgerEvent)
            .where(LedgerEvent.sale_id == sale_id)
            .order_by(LedgerEvent.created_at.asc(), LedgerEvent.event_id.asc())
        )
        if limit is not None:
            stmt = stmt.limit(limit)
        return list(session.scalars(stmt).all())

    def list_evidence_for_sale(
        self, session: Session, sale_id: str, *, limit: int | None = None
    ) -> list[LedgerEvidence]:
        stmt = (
            select(LedgerEvidence)
            .where(LedgerEvidence.sale_id == sale_id)
            .order_by(LedgerEvidence.created_at.asc(), LedgerEvidence.evidence_id.asc())
        )
        if limit is not None:
            stmt = stmt.limit(limit)
        return list(session.scalars(stmt).all())

    def list_approvals_for_sale(
        self, session: Session, sale_id: str, *, limit: int = 100
    ) -> list[ApprovalRecord]:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1 or limit > 1000:
            raise ValueError("Bounded approval query limit must be an integer between 1 and 1000.")
        stmt = (
            select(ApprovalRecord)
            .where(ApprovalRecord.sale_id == sale_id)
            .order_by(ApprovalRecord.created_at.asc(), ApprovalRecord.approval_id.asc())
            .limit(limit)
        )
        return list(session.scalars(stmt).all())
