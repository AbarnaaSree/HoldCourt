"""Transactional business logic for the Hold Court append-only financial ledger."""

from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.ledger.calculator import (
    calculate_revenue_split,
    validate_positive_minor_units,
)
from app.ledger.exceptions import (
    ApprovalRequiredError,
    ConfigurationError,
    DuplicateSaleError,
    EvidenceRequiredError,
    HoldActiveError,
    IdempotencyConflictError,
    InvalidAmountError,
    InvalidRefundError,
    InvalidTimestampError,
    LedgerError,
    OverReleaseError,
    PolicyExceptionRequiredError,
    SaleNotFoundError,
)
from app.ledger.models import (
    ApprovalRecord,
    LedgerEvent,
    LedgerEventEvidence,
    LedgerEventType,
    LedgerEvidence,
    LedgerSale,
)
from app.ledger.repository import LedgerRepository
from app.schemas.ledger import (
    ApprovalRecordResponse,
    CreateApprovalRequest,
    EscalateSaleRequest,
    EvidenceInput,
    EvidenceRecordResponse,
    ExtendHoldRequest,
    LedgerEventResponse,
    RecordSaleRequest,
    RefundFundsRequest,
    ReleaseFundsRequest,
    SaleLedgerSummary,
)

HOLD_PERIOD_DAYS = 7
PROTECTED_HOLD_DURATION = timedelta(days=HOLD_PERIOD_DAYS)
HIGH_VALUE_THRESHOLD_ENV = "HUMAN_APPROVAL_THRESHOLD_MINOR_UNITS"
LEGACY_HIGH_VALUE_THRESHOLD_ENV = "HUMAN_APPROVAL_THRESHOLD_CENTS"


def _resolve_utc_now(occurred_at: datetime | None) -> datetime:
    if occurred_at is None:
        return datetime.now(timezone.utc)
    if occurred_at.tzinfo is None or occurred_at.utcoffset() is None:
        raise InvalidTimestampError("occurred_at must be timezone-aware.")
    return occurred_at.astimezone(timezone.utc)


def _compute_fingerprint(payload: dict[str, Any]) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _to_event_response(ledger_event: LedgerEvent) -> LedgerEventResponse:
    evidence_ids = sorted(link.evidence_id for link in ledger_event.evidence_links)
    metadata = {
        k: v
        for k, v in (ledger_event.metadata_json or {}).items()
        if k != "_request_fingerprint"
    }
    return LedgerEventResponse(
        event_id=ledger_event.event_id,
        sale_id=ledger_event.sale_id,
        event_type=LedgerEventType(ledger_event.event_type),
        amount=ledger_event.amount,
        actor=ledger_event.actor,
        idempotency_key=ledger_event.idempotency_key,
        created_at=ledger_event.created_at,
        previous_event_id=ledger_event.previous_event_id,
        approval_id=ledger_event.approval_id,
        evidence_ids=evidence_ids,
        metadata=metadata,
    )


def _derive_sale_state(
    sale: LedgerSale, events: list[LedgerEvent]
) -> tuple[int, int, int, int, datetime, bool, datetime | None, LedgerEvent | None]:
    """Compute deterministic balances, effective hold expiry, and escalation state."""
    total_released = 0
    total_refunded = 0
    hold_until = sale.initial_hold_until
    is_escalated = False
    latest_escalated_at: datetime | None = None
    latest_event: LedgerEvent | None = events[-1] if events else None

    for item in events:
        etype = LedgerEventType(item.event_type)
        if etype in (LedgerEventType.RELEASED, LedgerEventType.PARTIAL_RELEASE):
            total_released += item.amount
        elif etype == LedgerEventType.REFUNDED:
            total_refunded += item.amount
        elif etype == LedgerEventType.HOLD_EXTENDED:
            new_hold_raw = (item.metadata_json or {}).get("new_hold_until")
            if isinstance(new_hold_raw, str):
                candidate = datetime.fromisoformat(new_hold_raw).astimezone(timezone.utc)
                if candidate > hold_until:
                    hold_until = candidate
        elif etype == LedgerEventType.ESCALATED:
            is_escalated = True
            latest_escalated_at = item.created_at

    held_balance = sale.gross_amount - total_released - total_refunded
    net_gross = sale.gross_amount - total_refunded
    if net_gross > 0:
        net_split = calculate_revenue_split(net_gross)
        net_creator_share = net_split.creator_share
    else:
        net_creator_share = 0
    remaining_releasable = max(0, net_creator_share - total_released)
    return (
        total_released,
        total_refunded,
        held_balance,
        remaining_releasable,
        hold_until,
        is_escalated,
        latest_escalated_at,
        latest_event,
    )


class LedgerService:
    """Transactional service enforcing Hold Court financial invariants."""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        *,
        repository: LedgerRepository | None = None,
        high_value_threshold_minor_units: int | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._repo = repository or LedgerRepository()

        if high_value_threshold_minor_units is not None:
            try:
                self._high_value_threshold: int | None = validate_positive_minor_units(
                    high_value_threshold_minor_units,
                    field_name="high_value_threshold_minor_units",
                )
            except InvalidAmountError as exc:
                raise ConfigurationError(str(exc)) from exc
        else:
            if os.getenv(LEGACY_HIGH_VALUE_THRESHOLD_ENV) is not None:
                raise ConfigurationError(
                    f"{LEGACY_HIGH_VALUE_THRESHOLD_ENV} is unsupported; use "
                    f"{HIGH_VALUE_THRESHOLD_ENV} instead."
                )
            env_value = os.getenv(HIGH_VALUE_THRESHOLD_ENV)
            if env_value is not None and env_value.strip():
                try:
                    parsed = int(env_value.strip())
                    self._high_value_threshold = validate_positive_minor_units(
                        parsed, field_name=HIGH_VALUE_THRESHOLD_ENV
                    )
                except (ValueError, InvalidAmountError) as exc:
                    raise ConfigurationError(
                        f"{HIGH_VALUE_THRESHOLD_ENV} must be a positive integer in minor units."
                    ) from exc
            else:
                self._high_value_threshold = None

    @property
    def high_value_threshold_minor_units(self) -> int | None:
        return self._high_value_threshold

    def record_evidence(
        self,
        sale_id: str,
        evidence_input: EvidenceInput,
        *,
        occurred_at: datetime | None = None,
    ) -> EvidenceRecordResponse:
        """Persist an append-only evidence record for a sale inside a transaction."""
        ts = _resolve_utc_now(occurred_at)
        session = self._session_factory()
        try:
            sale = self._repo.get_sale(session, sale_id)
            if sale is None:
                raise SaleNotFoundError(f"Sale '{sale_id}' does not exist.")
            if not evidence_input.source_type or not evidence_input.summary:
                raise EvidenceRequiredError(
                    "New evidence requires both source_type and summary."
                )
            record = LedgerEvidence(
                evidence_id=evidence_input.evidence_id or str(uuid4()),
                sale_id=sale_id,
                source_type=evidence_input.source_type,
                summary=evidence_input.summary,
                reference_uri=evidence_input.reference_uri,
                metadata_json=dict(evidence_input.metadata),
                created_at=ts,
            )
            self._repo.add_evidence(session, record)
            session.commit()
            return EvidenceRecordResponse(
                evidence_id=record.evidence_id,
                sale_id=record.sale_id,
                source_type=record.source_type,
                summary=record.summary,
                reference_uri=record.reference_uri,
                created_at=record.created_at,
            )
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def record_approval(self, request: CreateApprovalRequest) -> ApprovalRecordResponse:
        """Persist an append-only human approval record with supporting evidence."""
        ts = _resolve_utc_now(request.occurred_at)
        session = self._session_factory()
        try:
            sale = self._repo.get_sale(session, request.sale_id)
            if sale is None:
                raise SaleNotFoundError(f"Sale '{request.sale_id}' does not exist.")
            self._resolve_evidence_records(
                session, request.sale_id, request.evidence, occurred_at=ts
            )
            approval = ApprovalRecord(
                approval_id=request.approval_id or str(uuid4()),
                sale_id=request.sale_id,
                action_type=request.action_type.value,
                approved_by=request.approved_by,
                reason=request.reason,
                max_approved_amount=request.max_approved_amount,
                created_at=ts,
            )
            self._repo.add_approval(session, approval)
            session.commit()
            return ApprovalRecordResponse(
                approval_id=approval.approval_id,
                sale_id=approval.sale_id,
                action_type=LedgerEventType(approval.action_type),
                approved_by=approval.approved_by,
                reason=approval.reason,
                max_approved_amount=approval.max_approved_amount,
                created_at=approval.created_at,
            )
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def record_sale(self, request: RecordSaleRequest) -> LedgerEventResponse:
        """Record a synthetic sale, compute 90/10 split, and append the HELD event."""
        ts = _resolve_utc_now(request.occurred_at)
        split = calculate_revenue_split(request.sale_amount)
        fingerprint = _compute_fingerprint(
            {
                "op": "record_sale",
                "sale_id": request.sale_id,
                "sale_amount": split.sale_amount,
                "currency": request.currency,
            }
        )

        existing = self._check_idempotency(request.idempotency_key, fingerprint)
        if existing is not None:
            return existing

        session = self._session_factory()
        try:
            existing_sale = self._repo.get_sale(session, request.sale_id)
            if existing_sale is not None:
                raise DuplicateSaleError(
                    f"Sale '{request.sale_id}' already exists with a different idempotency key."
                )

            hold_until = ts + PROTECTED_HOLD_DURATION
            sale = LedgerSale(
                sale_id=request.sale_id,
                gross_amount=split.sale_amount,
                platform_fee=split.platform_fee,
                creator_share=split.creator_share,
                currency=request.currency,
                created_at=ts,
                initial_hold_until=hold_until,
            )
            self._repo.add_sale(session, sale)
            session.flush()

            evidence_ids = self._resolve_evidence_records(
                session, request.sale_id, request.evidence, occurred_at=ts
            )

            event_id = str(uuid4())
            metadata = {
                **request.metadata,
                "platform_fee": split.platform_fee,
                "creator_share": split.creator_share,
                "currency": request.currency,
                "hold_until": hold_until.isoformat(),
                "_request_fingerprint": fingerprint,
            }
            ledger_event = LedgerEvent(
                event_id=event_id,
                sale_id=request.sale_id,
                event_type=LedgerEventType.HELD.value,
                amount=split.sale_amount,
                actor=request.actor,
                idempotency_key=request.idempotency_key,
                created_at=ts,
                previous_event_id=None,
                approval_id=None,
                metadata_json=metadata,
            )
            self._repo.add_event(session, ledger_event)
            session.flush()
            self._link_evidence(session, event_id, evidence_ids)
            session.commit()
            session.refresh(ledger_event)
            return _to_event_response(ledger_event)
        except IntegrityError as exc:
            session.rollback()
            replayed = self._resolve_race_idempotency(
                request.idempotency_key, fingerprint
            )
            if replayed is not None:
                return replayed
            if self._sale_exists(request.sale_id):
                raise DuplicateSaleError(
                    f"Sale '{request.sale_id}' already exists."
                ) from exc
            raise
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def extend_hold(self, request: ExtendHoldRequest) -> LedgerEventResponse:
        """Append a HOLD_EXTENDED event pushing forward the sale's hold expiration."""
        ts = _resolve_utc_now(request.occurred_at)
        fingerprint = _compute_fingerprint(
            {
                "op": "extend_hold",
                "sale_id": request.sale_id,
                "extension_days": request.extension_days,
                "reason": request.reason,
            }
        )

        existing = self._check_idempotency(request.idempotency_key, fingerprint)
        if existing is not None:
            return existing

        session = self._session_factory()
        try:
            sale, events = self._load_sale_and_events(session, request.sale_id)
            if ts < sale.created_at:
                raise InvalidTimestampError(
                    "Event timestamp cannot precede the sale creation timestamp."
                )
            _, _, _, _, current_hold_until, _, _, latest_event = _derive_sale_state(
                sale, events
            )
            prev_id = self._resolve_previous_event_id(
                session, request.sale_id, request.previous_event_id, latest_event
            )
            new_hold_until = max(current_hold_until, ts) + timedelta(
                days=request.extension_days
            )

            evidence_ids = self._resolve_evidence_records(
                session, request.sale_id, request.evidence, occurred_at=ts
            )

            event_id = str(uuid4())
            metadata = {
                **request.metadata,
                "reason": request.reason,
                "extension_days": request.extension_days,
                "previous_hold_until": current_hold_until.isoformat(),
                "new_hold_until": new_hold_until.isoformat(),
                "_request_fingerprint": fingerprint,
            }
            ledger_event = LedgerEvent(
                event_id=event_id,
                sale_id=request.sale_id,
                event_type=LedgerEventType.HOLD_EXTENDED.value,
                amount=0,
                actor=request.actor,
                idempotency_key=request.idempotency_key,
                created_at=ts,
                previous_event_id=prev_id,
                approval_id=None,
                metadata_json=metadata,
            )
            self._repo.add_event(session, ledger_event)
            session.flush()
            self._link_evidence(session, event_id, evidence_ids)
            session.commit()
            session.refresh(ledger_event)
            return _to_event_response(ledger_event)
        except IntegrityError:
            session.rollback()
            replayed = self._resolve_race_idempotency(
                request.idempotency_key, fingerprint
            )
            if replayed is not None:
                return replayed
            raise
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def release_funds(self, request: ReleaseFundsRequest) -> LedgerEventResponse:
        """Release full or partial creator funds after validating hold, bounds, and approval."""
        ts = _resolve_utc_now(request.occurred_at)
        fingerprint = _compute_fingerprint(
            {
                "op": "release_funds",
                "sale_id": request.sale_id,
                "amount": request.amount,
                "approval_id": request.approval_id,
                "policy_exception": (
                    request.policy_exception.model_dump()
                    if request.policy_exception
                    else None
                ),
            }
        )

        existing = self._check_idempotency(request.idempotency_key, fingerprint)
        if existing is not None:
            return existing

        session = self._session_factory()
        try:
            sale, events = self._load_sale_and_events(session, request.sale_id)
            if ts < sale.created_at:
                raise InvalidTimestampError(
                    "Release timestamp cannot precede the sale creation timestamp."
                )

            (
                total_released,
                total_refunded,
                held_balance,
                remaining_releasable,
                hold_until,
                is_escalated,
                latest_escalated_at,
                latest_event,
            ) = _derive_sale_state(sale, events)

            release_amount = (
                remaining_releasable
                if request.amount is None
                else validate_positive_minor_units(request.amount, field_name="amount")
            )

            if release_amount <= 0 or release_amount > remaining_releasable:
                raise OverReleaseError(
                    f"Cannot release {release_amount} minor units: remaining releasable "
                    f"creator share is {remaining_releasable} "
                    f"(total_released={total_released}, total_refunded={total_refunded}, "
                    f"held_balance={held_balance}, gross={sale.gross_amount})."
                )

            if total_released + release_amount > sale.gross_amount:
                raise OverReleaseError(
                    "Total released funds cannot exceed the gross sale amount."
                )

            event_type = (
                LedgerEventType.RELEASED
                if request.amount is None or release_amount == remaining_releasable
                else LedgerEventType.PARTIAL_RELEASE
            )

            is_early = ts < hold_until
            if is_early and request.policy_exception is None:
                raise HoldActiveError(
                    f"Sale '{request.sale_id}' is under protected hold until "
                    f"{hold_until.isoformat()} (attempted at {ts.isoformat()})."
                )

            threshold = self._require_high_value_threshold()
            needs_approval = (
                is_early
                or is_escalated
                or release_amount >= threshold
            )
            if needs_approval:
                self._validate_approval(
                    session,
                    approval_id=request.approval_id,
                    sale_id=request.sale_id,
                    expected_actions={
                        event_type,
                        LedgerEventType.RELEASED,
                        LedgerEventType.PARTIAL_RELEASE,
                    },
                    amount=release_amount,
                    is_early=is_early,
                    latest_escalated_at=latest_escalated_at,
                )

            prev_id = self._resolve_previous_event_id(
                session, request.sale_id, request.previous_event_id, latest_event
            )
            evidence_ids = self._resolve_evidence_records(
                session, request.sale_id, request.evidence, occurred_at=ts
            )

            event_id = str(uuid4())
            metadata: dict[str, Any] = {
                **request.metadata,
                "hold_until": hold_until.isoformat(),
                "early_release": is_early,
                "_request_fingerprint": fingerprint,
            }
            if request.policy_exception is not None:
                metadata["policy_exception"] = request.policy_exception.model_dump()

            ledger_event = LedgerEvent(
                event_id=event_id,
                sale_id=request.sale_id,
                event_type=event_type.value,
                amount=release_amount,
                actor=request.actor,
                idempotency_key=request.idempotency_key,
                created_at=ts,
                previous_event_id=prev_id,
                approval_id=request.approval_id,
                metadata_json=metadata,
            )
            self._repo.add_event(session, ledger_event)
            session.flush()
            self._link_evidence(session, event_id, evidence_ids)
            session.commit()
            session.refresh(ledger_event)
            return _to_event_response(ledger_event)
        except IntegrityError:
            session.rollback()
            replayed = self._resolve_race_idempotency(
                request.idempotency_key, fingerprint
            )
            if replayed is not None:
                return replayed
            raise
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def refund_funds(self, request: RefundFundsRequest) -> LedgerEventResponse:
        """Append a compensating REFUNDED event against held unreleased sale funds."""
        ts = _resolve_utc_now(request.occurred_at)
        refund_amount = validate_positive_minor_units(request.amount, field_name="amount")
        fingerprint = _compute_fingerprint(
            {
                "op": "refund_funds",
                "sale_id": request.sale_id,
                "amount": refund_amount,
                "reason": request.reason,
                "approval_id": request.approval_id,
            }
        )

        existing = self._check_idempotency(request.idempotency_key, fingerprint)
        if existing is not None:
            return existing

        session = self._session_factory()
        try:
            sale, events = self._load_sale_and_events(session, request.sale_id)
            if ts < sale.created_at:
                raise InvalidTimestampError(
                    "Refund timestamp cannot precede the sale creation timestamp."
                )

            (
                total_released,
                total_refunded,
                held_balance,
                _,
                _,
                is_escalated,
                latest_escalated_at,
                latest_event,
            ) = _derive_sale_state(sale, events)

            if total_released >= sale.creator_share:
                raise InvalidRefundError(
                    "Post-payout refunds are unsupported in Milestone 2: creator share "
                    "has already been fully released; compensating clawback events are "
                    "deferred to a later milestone."
                )

            if refund_amount > held_balance:
                if total_released > 0:
                    raise InvalidRefundError(
                        f"Cannot refund {refund_amount} minor units: only {held_balance} "
                        f"held balance remains after partial release ({total_released}). "
                        "Post-payout clawback of already-released funds is unsupported in Milestone 2."
                    )
                raise InvalidRefundError(
                    f"Cannot refund {refund_amount} minor units: only {held_balance} "
                    f"held balance remains (gross={sale.gross_amount}, "
                    f"released={total_released}, refunded={total_refunded})."
                )

            prev_net_gross = sale.gross_amount - total_refunded
            prev_net_split = calculate_revenue_split(prev_net_gross)
            new_total_refunded = total_refunded + refund_amount
            new_net_gross = sale.gross_amount - new_total_refunded
            if new_net_gross > 0:
                new_net_split = calculate_revenue_split(new_net_gross)
                new_net_platform_fee = new_net_split.platform_fee
                new_net_creator_share = new_net_split.creator_share
            else:
                new_net_platform_fee = 0
                new_net_creator_share = 0

            if new_net_creator_share < total_released:
                raise InvalidRefundError(
                    f"Cannot refund {refund_amount} minor units: net creator share "
                    f"would drop to {new_net_creator_share}, below already released "
                    f"{total_released}. Post-payout clawback is unsupported in Milestone 2."
                )

            platform_fee_reversed = prev_net_split.platform_fee - new_net_platform_fee
            total_platform_fee_reversed = sale.platform_fee - new_net_platform_fee

            threshold = self._require_high_value_threshold()
            needs_approval = is_escalated or refund_amount >= threshold
            if needs_approval:
                self._validate_approval(
                    session,
                    approval_id=request.approval_id,
                    sale_id=request.sale_id,
                    expected_actions={LedgerEventType.REFUNDED},
                    amount=refund_amount,
                    is_early=False,
                    latest_escalated_at=latest_escalated_at,
                )

            prev_id = self._resolve_previous_event_id(
                session, request.sale_id, request.previous_event_id, latest_event
            )
            evidence_ids = self._resolve_evidence_records(
                session, request.sale_id, request.evidence, occurred_at=ts
            )

            event_id = str(uuid4())
            metadata = {
                **request.metadata,
                "reason": request.reason,
                "remaining_held_after_refund": held_balance - refund_amount,
                "platform_fee_reversed": platform_fee_reversed,
                "total_platform_fee_reversed": total_platform_fee_reversed,
                "net_gross_after_refund": new_net_gross,
                "net_platform_fee_after_refund": new_net_platform_fee,
                "net_creator_share_after_refund": new_net_creator_share,
                "_request_fingerprint": fingerprint,
            }
            ledger_event = LedgerEvent(
                event_id=event_id,
                sale_id=request.sale_id,
                event_type=LedgerEventType.REFUNDED.value,
                amount=refund_amount,
                actor=request.actor,
                idempotency_key=request.idempotency_key,
                created_at=ts,
                previous_event_id=prev_id,
                approval_id=request.approval_id,
                metadata_json=metadata,
            )
            self._repo.add_event(session, ledger_event)
            session.flush()
            self._link_evidence(session, event_id, evidence_ids)
            session.commit()
            session.refresh(ledger_event)
            return _to_event_response(ledger_event)
        except IntegrityError:
            session.rollback()
            replayed = self._resolve_race_idempotency(
                request.idempotency_key, fingerprint
            )
            if replayed is not None:
                return replayed
            raise
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def escalate_sale(self, request: EscalateSaleRequest) -> LedgerEventResponse:
        """Append an ESCALATED event requiring human approval for later settlements."""
        ts = _resolve_utc_now(request.occurred_at)
        fingerprint = _compute_fingerprint(
            {
                "op": "escalate_sale",
                "sale_id": request.sale_id,
                "reason": request.reason,
            }
        )

        existing = self._check_idempotency(request.idempotency_key, fingerprint)
        if existing is not None:
            return existing

        session = self._session_factory()
        try:
            sale, events = self._load_sale_and_events(session, request.sale_id)
            if ts < sale.created_at:
                raise InvalidTimestampError(
                    "Escalation timestamp cannot precede the sale creation timestamp."
                )

            _, _, _, _, _, _, _, latest_event = _derive_sale_state(sale, events)
            prev_id = self._resolve_previous_event_id(
                session, request.sale_id, request.previous_event_id, latest_event
            )
            evidence_ids = self._resolve_evidence_records(
                session, request.sale_id, request.evidence, occurred_at=ts
            )

            event_id = str(uuid4())
            metadata = {
                **request.metadata,
                "reason": request.reason,
                "_request_fingerprint": fingerprint,
            }
            ledger_event = LedgerEvent(
                event_id=event_id,
                sale_id=request.sale_id,
                event_type=LedgerEventType.ESCALATED.value,
                amount=0,
                actor=request.actor,
                idempotency_key=request.idempotency_key,
                created_at=ts,
                previous_event_id=prev_id,
                approval_id=None,
                metadata_json=metadata,
            )
            self._repo.add_event(session, ledger_event)
            session.flush()
            self._link_evidence(session, event_id, evidence_ids)
            session.commit()
            session.refresh(ledger_event)
            return _to_event_response(ledger_event)
        except IntegrityError:
            session.rollback()
            replayed = self._resolve_race_idempotency(
                request.idempotency_key, fingerprint
            )
            if replayed is not None:
                return replayed
            raise
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def get_sale_summary(self, sale_id: str) -> SaleLedgerSummary:
        """Return deterministic sale balances and hold status from append-only events."""
        session = self._session_factory()
        try:
            sale, events = self._load_sale_and_events(session, sale_id)
            (
                total_released,
                total_refunded,
                held_balance,
                remaining_releasable,
                hold_until,
                is_escalated,
                _,
                _,
            ) = _derive_sale_state(sale, events)
            return SaleLedgerSummary(
                sale_id=sale.sale_id,
                gross_amount=sale.gross_amount,
                platform_fee=sale.platform_fee,
                creator_share=sale.creator_share,
                currency=sale.currency,
                total_released=total_released,
                total_refunded=total_refunded,
                held_balance=held_balance,
                remaining_releasable=remaining_releasable,
                is_escalated=is_escalated,
                created_at=sale.created_at,
                hold_until=hold_until,
                event_count=len(events),
            )
        finally:
            session.close()

    def list_sale_events(self, sale_id: str) -> list[LedgerEventResponse]:
        """List all append-only ledger events for a sale in chronological order."""
        session = self._session_factory()
        try:
            _, events = self._load_sale_and_events(session, sale_id)
            return [_to_event_response(item) for item in events]
        finally:
            session.close()

    def _load_sale_and_events(
        self, session: Session, sale_id: str
    ) -> tuple[LedgerSale, list[LedgerEvent]]:
        sale = self._repo.get_sale(session, sale_id)
        if sale is None:
            raise SaleNotFoundError(f"Sale '{sale_id}' does not exist.")
        events = self._repo.list_events_for_sale(session, sale_id)
        return sale, events

    def _resolve_previous_event_id(
        self,
        session: Session,
        sale_id: str,
        explicit_previous_event_id: str | None,
        latest_event: LedgerEvent | None,
    ) -> str | None:
        if explicit_previous_event_id is None:
            return latest_event.event_id if latest_event else None
        referenced = self._repo.get_event_by_id(session, explicit_previous_event_id)
        if referenced is None or referenced.sale_id != sale_id:
            raise LedgerError(
                f"previous_event_id '{explicit_previous_event_id}' does not belong to sale '{sale_id}'."
            )
        return referenced.event_id

    def _resolve_evidence_records(
        self,
        session: Session,
        sale_id: str,
        evidence_inputs: list[EvidenceInput],
        *,
        occurred_at: datetime,
    ) -> list[str]:
        if not evidence_inputs:
            raise EvidenceRequiredError(
                "At least one valid evidence reference is required."
            )

        resolved_ids: list[str] = []
        seen_ids: set[str] = set()
        for item in evidence_inputs:
            if item.source_type and item.summary:
                ev_id = item.evidence_id or str(uuid4())
                existing = self._repo.get_evidence(session, ev_id)
                if existing is not None:
                    if existing.sale_id != sale_id:
                        raise EvidenceRequiredError(
                            f"Evidence '{ev_id}' belongs to a different sale."
                        )
                else:
                    record = LedgerEvidence(
                        evidence_id=ev_id,
                        sale_id=sale_id,
                        source_type=item.source_type,
                        summary=item.summary,
                        reference_uri=item.reference_uri,
                        metadata_json=dict(item.metadata),
                        created_at=occurred_at,
                    )
                    self._repo.add_evidence(session, record)
                    session.flush()
            else:
                assert item.evidence_id is not None
                ev_id = item.evidence_id
                existing = self._repo.get_evidence(session, ev_id)
                if existing is None or existing.sale_id != sale_id:
                    raise EvidenceRequiredError(
                        f"Referenced evidence_id '{ev_id}' was not found for sale '{sale_id}'."
                    )

            if ev_id not in seen_ids:
                seen_ids.add(ev_id)
                resolved_ids.append(ev_id)

        return resolved_ids

    def _link_evidence(
        self, session: Session, event_id: str, evidence_ids: list[str]
    ) -> None:
        for ev_id in evidence_ids:
            self._repo.add_event_evidence_link(
                session,
                LedgerEventEvidence(event_id=event_id, evidence_id=ev_id),
            )

    def _validate_approval(
        self,
        session: Session,
        *,
        approval_id: str | None,
        sale_id: str,
        expected_actions: set[LedgerEventType],
        amount: int,
        is_early: bool,
        latest_escalated_at: datetime | None,
    ) -> ApprovalRecord:
        if not approval_id:
            if is_early:
                raise PolicyExceptionRequiredError(
                    "Early release requires both a policy_exception and a recorded approval_id."
                )
            raise ApprovalRequiredError(
                "Action requires a recorded approval_id."
            )
        approval = self._repo.get_approval(session, approval_id)
        if approval is None or approval.sale_id != sale_id:
            raise ApprovalRequiredError(
                f"Recorded approval '{approval_id}' was not found for sale '{sale_id}'."
            )
        if LedgerEventType(approval.action_type) not in expected_actions:
            raise ApprovalRequiredError(
                f"Approval '{approval_id}' is for action '{approval.action_type}', "
                f"not {[a.value for a in sorted(expected_actions, key=lambda x: x.value)]}."
            )
        if (
            latest_escalated_at is not None
            and approval.created_at < latest_escalated_at
        ):
            raise ApprovalRequiredError(
                f"Approval '{approval_id}' predates the latest escalation at "
                f"{latest_escalated_at.isoformat()}."
            )
        if (
            approval.max_approved_amount is not None
            and amount > approval.max_approved_amount
        ):
            raise ApprovalRequiredError(
                f"Requested amount {amount} exceeds max_approved_amount "
                f"{approval.max_approved_amount} on approval '{approval_id}'."
            )
        return approval

    def _check_idempotency(
        self, idempotency_key: str, expected_fingerprint: str
    ) -> LedgerEventResponse | None:
        session = self._session_factory()
        try:
            existing = self._repo.get_event_by_idempotency_key(session, idempotency_key)
            if existing is None:
                return None
            stored_fp = (existing.metadata_json or {}).get("_request_fingerprint")
            if stored_fp != expected_fingerprint:
                raise IdempotencyConflictError(
                    f"Idempotency key '{idempotency_key}' was already used with different parameters."
                )
            return _to_event_response(existing)
        finally:
            session.close()

    def _resolve_race_idempotency(
        self, idempotency_key: str, expected_fingerprint: str
    ) -> LedgerEventResponse | None:
        return self._check_idempotency(idempotency_key, expected_fingerprint)

    def _require_high_value_threshold(self) -> int:
        if self._high_value_threshold is None:
            raise ConfigurationError(
                f"High-value approval threshold is not configured: pass "
                f"high_value_threshold_minor_units or set {HIGH_VALUE_THRESHOLD_ENV}."
            )
        return self._high_value_threshold

    def _sale_exists(self, sale_id: str) -> bool:
        session = self._session_factory()
        try:
            return self._repo.get_sale(session, sale_id) is not None
        finally:
            session.close()
