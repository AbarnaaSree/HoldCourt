"""Append-only SQLAlchemy ORM models for the Hold Court financial ledger."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any

from sqlalchemy import (
    JSON,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    TypeDecorator,
    UniqueConstraint,
    event,
)
from sqlalchemy.engine import Dialect
from sqlalchemy.orm import Mapped, Session, mapped_column, relationship

from app.database.session import Base
from app.ledger.exceptions import AppendOnlyViolationError, InvalidTimestampError


class LedgerEventType(str, Enum):
    """Supported append-only ledger event types."""

    HELD = "HELD"
    RELEASED = "RELEASED"
    HOLD_EXTENDED = "HOLD_EXTENDED"
    PARTIAL_RELEASE = "PARTIAL_RELEASE"
    REFUNDED = "REFUNDED"
    ESCALATED = "ESCALATED"


class UTCDateTime(TypeDecorator[datetime]):
    """Store and return timezone-aware UTC datetimes consistently across SQLite and PostgreSQL."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None or value.utcoffset() is None:
            raise InvalidTimestampError("Timestamps must be timezone-aware UTC datetimes.")
        return value.astimezone(timezone.utc)

    def process_result_value(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None or value.utcoffset() is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)


class LedgerSale(Base):
    """Immutable sale anchor recording gross amount and deterministic 90/10 split."""

    __tablename__ = "ledger_sales"
    __table_args__ = (
        CheckConstraint("gross_amount > 0", name="ck_ledger_sales_gross_positive"),
        CheckConstraint("platform_fee >= 0", name="ck_ledger_sales_fee_non_negative"),
        CheckConstraint("creator_share > 0", name="ck_ledger_sales_creator_positive"),
        CheckConstraint(
            "platform_fee + creator_share = gross_amount",
            name="ck_ledger_sales_split_exact",
        ),
    )

    sale_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    gross_amount: Mapped[int] = mapped_column(Integer, nullable=False)
    platform_fee: Mapped[int] = mapped_column(Integer, nullable=False)
    creator_share: Mapped[int] = mapped_column(Integer, nullable=False)
    currency: Mapped[str] = mapped_column(String(8), nullable=False, default="INR")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    initial_hold_until: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)


class LedgerEvidence(Base):
    """Persisted, append-only evidence record supporting ledger actions."""

    __tablename__ = "ledger_evidence"

    evidence_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    sale_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("ledger_sales.sale_id"), nullable=False, index=True
    )
    source_type: Mapped[str] = mapped_column(String(64), nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    reference_uri: Mapped[str | None] = mapped_column(String(512), nullable=True)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)


class ApprovalRecord(Base):
    """Persisted, append-only human approval record for sensitive or high-value actions."""

    __tablename__ = "ledger_approvals"
    __table_args__ = (
        CheckConstraint(
            "max_approved_amount IS NULL OR max_approved_amount > 0",
            name="ck_ledger_approvals_max_positive",
        ),
    )

    approval_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    sale_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("ledger_sales.sale_id"), nullable=False, index=True
    )
    action_type: Mapped[str] = mapped_column(String(32), nullable=False)
    approved_by: Mapped[str] = mapped_column(String(128), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    max_approved_amount: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)


class LedgerEvent(Base):
    """Append-only financial ledger event with database-enforced idempotency."""

    __tablename__ = "ledger_events"
    __table_args__ = (
        UniqueConstraint("idempotency_key", name="uq_ledger_events_idempotency_key"),
        CheckConstraint("amount >= 0", name="ck_ledger_events_amount_non_negative"),
    )

    event_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    sale_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("ledger_sales.sale_id"), nullable=False, index=True
    )
    event_type: Mapped[str] = mapped_column(String(32), nullable=False)
    amount: Mapped[int] = mapped_column(Integer, nullable=False)
    actor: Mapped[str] = mapped_column(String(128), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, index=True)
    previous_event_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("ledger_events.event_id"), nullable=True
    )
    approval_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("ledger_approvals.approval_id"), nullable=True
    )
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)

    evidence_links: Mapped[list[LedgerEventEvidence]] = relationship(
        "LedgerEventEvidence",
        lazy="selectin",
    )


class LedgerEventEvidence(Base):
    """Relational link enforcing that every ledger event cites persisted evidence."""

    __tablename__ = "ledger_event_evidence"

    event_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("ledger_events.event_id"), primary_key=True
    )
    evidence_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("ledger_evidence.evidence_id"), primary_key=True
    )

    evidence: Mapped[LedgerEvidence] = relationship("LedgerEvidence", lazy="selectin")


def _forbid_update(_mapper: Any, _connection: Any, target: Any) -> None:
    raise AppendOnlyViolationError(
        f"Append-only ledger violation: updating {type(target).__name__} is forbidden."
    )


def _forbid_delete(_mapper: Any, _connection: Any, target: Any) -> None:
    raise AppendOnlyViolationError(
        f"Append-only ledger violation: deleting {type(target).__name__} is forbidden."
    )


_IMMUTABLE_MODELS = (
    LedgerSale,
    LedgerEvidence,
    ApprovalRecord,
    LedgerEvent,
    LedgerEventEvidence,
)


@event.listens_for(Session, "before_flush")
def _forbid_session_mutations(
    session: Session, _flush_context: Any, _instances: Any
) -> None:
    for obj in session.deleted:
        if isinstance(obj, _IMMUTABLE_MODELS):
            raise AppendOnlyViolationError(
                f"Append-only ledger violation: deleting {type(obj).__name__} is forbidden."
            )
    for obj in session.dirty:
        if isinstance(obj, _IMMUTABLE_MODELS) and session.is_modified(
            obj, include_collections=False
        ):
            raise AppendOnlyViolationError(
                f"Append-only ledger violation: updating {type(obj).__name__} is forbidden."
            )


for _immutable_model in _IMMUTABLE_MODELS:
    event.listen(_immutable_model, "before_update", _forbid_update)
    event.listen(_immutable_model, "before_delete", _forbid_delete)
