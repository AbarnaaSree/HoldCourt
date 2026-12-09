"""Orchestration service for Hold Court synthetic transaction simulations."""

from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4

from sqlalchemy.orm import Session, sessionmaker

from app.ledger.exceptions import (
    ApprovalRequiredError,
    ConfigurationError,
    InvalidRefundError,
    SaleNotFoundError,
)
from app.ledger.models import LedgerEventType
from app.ledger.repository import LedgerRepository
from app.ledger.service import LedgerService
from app.schemas.ledger import (
    EvidenceInput,
    EvidenceRecordResponse,
    LedgerEventResponse,
    RecordSaleRequest,
    RefundFundsRequest,
)
from app.schemas.simulator import (
    ScenarioType,
    SimDeliveryEventResponse,
    SimRefundRecordResponse,
    SimScenarioResponse,
    SimTransactionResponse,
    SimulationConfig,
    SimulationRunResponse,
    SimulationSummary,
    SuspiciousIntensity,
)
from app.simulator.exceptions import (
    DuplicateSimulationRunError,
    InvalidSimulationConfigError,
    SimulationLedgerError,
    SimulationNotFoundError,
)
from app.simulator.factory import SimFactory, SimulationBlueprint, TransactionBlueprint
from app.simulator.models import (
    SimBuyer,
    SimCreator,
    SimDeliveryEvent,
    SimProduct,
    SimRefundRecord,
    SimRefundStatus,
    SimRun,
    SimScenario,
    SimTransaction,
    SimTransactionStatus,
    SimulationRunStatus,
)
from app.simulator.repository import SimulatorRepository
from app.simulator.scenarios import NORMAL_SCENARIO_TYPES, SUSPICIOUS_SCENARIO_TYPES


def _to_transaction_response(txn: SimTransaction) -> SimTransactionResponse:
    return SimTransactionResponse(
        transaction_id=txn.transaction_id,
        run_id=txn.run_id,
        logical_id=txn.logical_id,
        buyer_id=txn.buyer_id,
        creator_id=txn.creator_id,
        product_id=txn.product_id,
        scenario_id=txn.scenario_id,
        gross_amount=txn.gross_amount,
        currency=txn.currency,
        occurred_at=txn.occurred_at,
        status=SimTransactionStatus(txn.status),
        idempotency_key=txn.idempotency_key,
        ledger_sale_id=txn.ledger_sale_id,
        ledger_event_id=txn.ledger_event_id,
        metadata=dict(txn.metadata_json or {}),
    )


def _to_delivery_response(deliv: SimDeliveryEvent) -> SimDeliveryEventResponse:
    return SimDeliveryEventResponse(
        delivery_event_id=deliv.delivery_event_id,
        run_id=deliv.run_id,
        logical_id=deliv.logical_id,
        transaction_id=deliv.transaction_id,
        event_type=deliv.event_type,
        occurred_at=deliv.occurred_at,
        delivery_status=deliv.delivery_status,
        download_count=deliv.download_count,
        synthetic_ip=deliv.synthetic_ip,
        device_id=deliv.device_id,
        metadata=dict(deliv.metadata_json or {}),
    )


def _to_refund_response(refund: SimRefundRecord) -> SimRefundRecordResponse:
    return SimRefundRecordResponse(
        refund_record_id=refund.refund_record_id,
        run_id=refund.run_id,
        logical_id=refund.logical_id,
        transaction_id=refund.transaction_id,
        scenario_id=refund.scenario_id,
        refund_amount=refund.refund_amount,
        reason=refund.reason,
        occurred_at=refund.occurred_at,
        status=SimRefundStatus(refund.status),
        ledger_event_id=refund.ledger_event_id,
        metadata=dict(refund.metadata_json or {}),
    )


class SimulatorService:
    """Coordinates deterministic synthetic data generation and M2 ledger ingestion."""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        ledger_service: LedgerService,
        *,
        repository: SimulatorRepository | None = None,
        ledger_repository: LedgerRepository | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._ledger_service = ledger_service
        self._repo = repository or SimulatorRepository()
        self._ledger_repo = ledger_repository or LedgerRepository()

    def run_simulation(
        self, config: SimulationConfig, *, run_id: str | None = None
    ) -> SimulationSummary:
        """Generate, persist, and feed a reproducible synthetic run into the M2 ledger."""
        resolved_run_id = run_id.strip() if run_id else f"run-{uuid4().hex[:12]}"
        if not resolved_run_id:
            raise InvalidSimulationConfigError("run_id must not be blank.")
        if len(resolved_run_id) > 48:
            raise InvalidSimulationConfigError(
                "run_id length must be <= 48 characters to fit ledger foreign-key bounds."
            )

        session = self._session_factory()
        try:
            if self._repo.get_run(session, resolved_run_id) is not None:
                raise DuplicateSimulationRunError(
                    f"Simulation run '{resolved_run_id}' already exists."
                )
        finally:
            session.close()

        blueprint = SimFactory.build_blueprint(config, run_id=resolved_run_id)
        self._persist_run_entities(blueprint)

        for txn_bp in blueprint.transactions:
            try:
                self._process_transaction(resolved_run_id, txn_bp)
            except Exception as exc:
                self._mark_run_failed(resolved_run_id, str(exc))
                if isinstance(exc, SimulationLedgerError):
                    raise
                raise SimulationLedgerError(str(exc)) from exc

        session = self._session_factory()
        try:
            run = self._repo.get_run(session, resolved_run_id)
            if run is not None:
                run.status = SimulationRunStatus.COMPLETED.value
                run.completed_at = datetime.now(timezone.utc)
                session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

        return self.get_simulation_summary(resolved_run_id)

    def generate_normal_transactions(
        self,
        *,
        seed: int,
        num_transactions: int,
        start_date: datetime,
        end_date: datetime,
        num_creators: int = 2,
        num_buyers: int = 3,
        products_per_creator: int = 2,
        currency: str = "INR",
        min_amount_minor_units: int = 10_000,
        max_amount_minor_units: int = 100_000,
        run_id: str | None = None,
    ) -> SimulationSummary:
        """Run a simulation restricted exclusively to normal transaction scenarios."""
        dist: dict[ScenarioType, int] = {}
        base = num_transactions // len(NORMAL_SCENARIO_TYPES)
        rem = num_transactions % len(NORMAL_SCENARIO_TYPES)
        for idx, st in enumerate(NORMAL_SCENARIO_TYPES):
            cnt = base + (1 if idx < rem else 0)
            if cnt > 0:
                dist[st] = cnt
        config = SimulationConfig(
            seed=seed,
            num_creators=num_creators,
            num_buyers=num_buyers,
            products_per_creator=products_per_creator,
            num_transactions=num_transactions,
            scenario_distribution=dist,
            start_date=start_date,
            end_date=end_date,
            currency=currency,
            min_amount_minor_units=min_amount_minor_units,
            max_amount_minor_units=max_amount_minor_units,
            suspicious_intensity=SuspiciousIntensity.LOW,
        )
        return self.run_simulation(config, run_id=run_id)

    def generate_suspicious_scenarios(
        self,
        *,
        seed: int,
        num_transactions: int,
        start_date: datetime,
        end_date: datetime,
        scenario_distribution: dict[ScenarioType, int] | None = None,
        suspicious_intensity: SuspiciousIntensity = SuspiciousIntensity.HIGH,
        num_creators: int = 2,
        num_buyers: int = 4,
        products_per_creator: int = 2,
        currency: str = "INR",
        min_amount_minor_units: int = 10_000,
        max_amount_minor_units: int = 100_000,
        run_id: str | None = None,
    ) -> SimulationSummary:
        """Run a simulation focused on suspicious synthetic patterns."""
        if scenario_distribution is None:
            dist: dict[ScenarioType, int] = {}
            base = num_transactions // len(SUSPICIOUS_SCENARIO_TYPES)
            rem = num_transactions % len(SUSPICIOUS_SCENARIO_TYPES)
            for idx, st in enumerate(SUSPICIOUS_SCENARIO_TYPES):
                cnt = base + (1 if idx < rem else 0)
                if cnt > 0:
                    dist[st] = cnt
        else:
            dist = scenario_distribution

        config = SimulationConfig(
            seed=seed,
            num_creators=num_creators,
            num_buyers=num_buyers,
            products_per_creator=products_per_creator,
            num_transactions=num_transactions,
            scenario_distribution=dist,
            start_date=start_date,
            end_date=end_date,
            currency=currency,
            min_amount_minor_units=min_amount_minor_units,
            max_amount_minor_units=max_amount_minor_units,
            suspicious_intensity=suspicious_intensity,
        )
        return self.run_simulation(config, run_id=run_id)

    def get_simulation_run(self, run_id: str) -> SimulationRunResponse:
        session = self._session_factory()
        try:
            run = self._repo.get_run(session, run_id)
            if run is None:
                raise SimulationNotFoundError(f"Simulation run '{run_id}' not found.")
            return SimulationRunResponse(
                run_id=run.run_id,
                seed=run.seed,
                status=SimulationRunStatus(run.status),
                config=dict(run.config_json),
                error_message=run.error_message,
                created_at=run.created_at,
                completed_at=run.completed_at,
            )
        finally:
            session.close()

    def get_simulation_summary(self, run_id: str) -> SimulationSummary:
        session = self._session_factory()
        try:
            run = self._repo.get_run(session, run_id)
            if run is None:
                raise SimulationNotFoundError(f"Simulation run '{run_id}' not found.")
            creators = self._repo.list_creators_for_run(session, run_id)
            buyers = self._repo.list_buyers_for_run(session, run_id)
            products = self._repo.list_products_for_run(session, run_id)
            scenarios = self._repo.list_scenarios_for_run(session, run_id)
            txns = self._repo.list_transactions_for_run(session, run_id)
            deliveries = self._repo.list_delivery_events_for_run(session, run_id)
            refunds = self._repo.list_refund_records_for_run(session, run_id)

            successful = sum(
                1 for t in txns if t.status == SimTransactionStatus.RECORDED.value
            )
            failed = sum(
                1 for t in txns if t.status == SimTransactionStatus.FAILED_ATTEMPT.value
            )
            ledger_recorded = sum(
                1
                for t in txns
                if t.status == SimTransactionStatus.RECORDED.value
                and t.ledger_sale_id is not None
            )
            refund_counts = {status.value: 0 for status in SimRefundStatus}
            for ref in refunds:
                refund_counts[ref.status] = refund_counts.get(ref.status, 0) + 1

            scen_type_by_id = {s.scenario_id: s.scenario_type for s in scenarios}
            scenario_distribution: dict[str, int] = {}
            for txn in txns:
                st = scen_type_by_id.get(txn.scenario_id, "UNKNOWN")
                scenario_distribution[st] = scenario_distribution.get(st, 0) + 1

            pending_refunds = (
                refund_counts[SimRefundStatus.REQUESTED.value]
                + refund_counts[SimRefundStatus.PENDING_APPROVAL.value]
            )
            rejected_refunds = refund_counts[SimRefundStatus.REJECTED.value]
            recorded_refunds = refund_counts[SimRefundStatus.RECORDED.value]

            return SimulationSummary(
                run_id=run.run_id,
                seed=run.seed,
                status=SimulationRunStatus(run.status),
                num_creators=len(creators),
                num_buyers=len(buyers),
                num_products=len(products),
                num_scenarios=len(scenarios),
                total_transaction_attempts=len(txns),
                successful_purchases=successful,
                failed_attempts=failed,
                ledger_recorded_sales=ledger_recorded,
                num_delivery_events=len(deliveries),
                pending_refund_requests=pending_refunds,
                rejected_refund_requests=rejected_refunds,
                recorded_refunds=recorded_refunds,
                refund_requests_by_status=refund_counts,
                scenario_distribution=scenario_distribution,
                created_at=run.created_at,
                completed_at=run.completed_at,
            )
        finally:
            session.close()

    def list_scenarios_for_run(self, run_id: str) -> list[SimScenarioResponse]:
        session = self._session_factory()
        try:
            if self._repo.get_run(session, run_id) is None:
                raise SimulationNotFoundError(f"Simulation run '{run_id}' not found.")
            scenarios = self._repo.list_scenarios_for_run(session, run_id)
            txns = self._repo.list_transactions_for_run(session, run_id)
            txns_by_scen: dict[str, list[str]] = {}
            for txn in txns:
                txns_by_scen.setdefault(txn.scenario_id, []).append(txn.transaction_id)

            return [
                SimScenarioResponse(
                    scenario_id=s.scenario_id,
                    run_id=s.run_id,
                    logical_id=s.logical_id,
                    scenario_type=ScenarioType(s.scenario_type),
                    is_suspicious_pattern=s.is_suspicious_pattern,
                    description=s.description,
                    config=dict(s.config_json),
                    expected_signals=list(s.expected_signals),
                    transaction_ids=txns_by_scen.get(s.scenario_id, []),
                    seed=s.seed,
                    created_at=s.created_at,
                )
                for s in scenarios
            ]
        finally:
            session.close()

    def list_transactions_for_run(self, run_id: str) -> list[SimTransactionResponse]:
        session = self._session_factory()
        try:
            if self._repo.get_run(session, run_id) is None:
                raise SimulationNotFoundError(f"Simulation run '{run_id}' not found.")
            return [
                _to_transaction_response(t)
                for t in self._repo.list_transactions_for_run(session, run_id)
            ]
        finally:
            session.close()

    def list_transactions_by_scenario(
        self, scenario_id: str
    ) -> list[SimTransactionResponse]:
        session = self._session_factory()
        try:
            if self._repo.get_scenario(session, scenario_id) is None:
                raise SimulationNotFoundError(f"Scenario '{scenario_id}' not found.")
            return [
                _to_transaction_response(t)
                for t in self._repo.list_transactions_for_scenario(
                    session, scenario_id
                )
            ]
        finally:
            session.close()

    def list_delivery_history(
        self, transaction_id: str
    ) -> list[SimDeliveryEventResponse]:
        session = self._session_factory()
        try:
            if self._repo.get_transaction(session, transaction_id) is None:
                raise SimulationNotFoundError(
                    f"Transaction '{transaction_id}' not found."
                )
            return [
                _to_delivery_response(d)
                for d in self._repo.list_delivery_events_for_transaction(
                    session, transaction_id
                )
            ]
        finally:
            session.close()

    def list_generated_evidence(
        self, transaction_id: str
    ) -> list[EvidenceRecordResponse]:
        session = self._session_factory()
        try:
            txn = self._repo.get_transaction(session, transaction_id)
            if txn is None:
                raise SimulationNotFoundError(
                    f"Transaction '{transaction_id}' not found."
                )
            if txn.ledger_sale_id is None:
                return []
            records = self._ledger_repo.list_evidence_for_sale(
                session, txn.ledger_sale_id
            )
            return [
                EvidenceRecordResponse(
                    evidence_id=ev.evidence_id,
                    sale_id=ev.sale_id,
                    source_type=ev.source_type,
                    summary=ev.summary,
                    reference_uri=ev.reference_uri,
                    created_at=ev.created_at,
                )
                for ev in records
            ]
        finally:
            session.close()

    def list_refund_records(
        self, transaction_id: str
    ) -> list[SimRefundRecordResponse]:
        session = self._session_factory()
        try:
            if self._repo.get_transaction(session, transaction_id) is None:
                raise SimulationNotFoundError(
                    f"Transaction '{transaction_id}' not found."
                )
            return [
                _to_refund_response(r)
                for r in self._repo.list_refund_records_for_transaction(
                    session, transaction_id
                )
            ]
        finally:
            session.close()

    def ingest_transaction_idempotently(
        self, transaction_id: str
    ) -> LedgerEventResponse:
        """Re-submit an existing synthetic purchase to LedgerService.record_sale()."""
        session = self._session_factory()
        try:
            txn = self._repo.get_transaction(session, transaction_id)
            if txn is None:
                raise SimulationNotFoundError(
                    f"Transaction '{transaction_id}' not found."
                )
            if txn.status == SimTransactionStatus.FAILED_ATTEMPT.value:
                raise SimulationLedgerError(
                    f"Cannot record failed attempt '{transaction_id}' as a ledger sale."
                )
            req = RecordSaleRequest(
                sale_id=txn.transaction_id,
                sale_amount=txn.gross_amount,
                currency=txn.currency,
                actor="simulator-service",
                idempotency_key=txn.idempotency_key,
                occurred_at=txn.occurred_at,
                evidence=[
                    EvidenceInput(
                        source_type="simulator_purchase",
                        summary=(
                            f"Synthetic purchase {txn.logical_id} for product "
                            f"{txn.product_id}"
                        ),
                        reference_uri=f"synthetic://holdcourt/{txn.run_id}/{txn.logical_id}",
                    )
                ],
                metadata=dict(txn.metadata_json or {}),
            )
        finally:
            session.close()

        return self._ledger_service.record_sale(req)

    def reconcile_transaction(self, transaction_id: str) -> SimTransactionResponse:
        """Safely link a PENDING_LEDGER transaction if its M2 ledger sale already committed."""
        session = self._session_factory()
        try:
            txn = self._repo.get_transaction(session, transaction_id)
            if txn is None:
                raise SimulationNotFoundError(
                    f"Transaction '{transaction_id}' not found."
                )
            if txn.status == SimTransactionStatus.FAILED_ATTEMPT.value:
                raise SimulationLedgerError(
                    f"Cannot reconcile failed attempt '{transaction_id}'; failed attempts have no ledger sale."
                )
            if txn.ledger_sale_id is not None:
                return _to_transaction_response(txn)

            try:
                events = self._ledger_service.list_sale_events(txn.transaction_id)
            except SaleNotFoundError as exc:
                raise SimulationLedgerError(
                    f"No committed ledger sale exists for '{transaction_id}'."
                ) from exc

            held = next(
                (e for e in events if e.event_type == LedgerEventType.HELD), None
            )
            if held is None:
                raise SimulationLedgerError(
                    f"Ledger sale '{txn.transaction_id}' is missing its HELD event."
                )
            txn.ledger_sale_id = held.sale_id
            txn.ledger_event_id = held.event_id
            txn.status = SimTransactionStatus.RECORDED.value
            session.commit()
            session.refresh(txn)
            return _to_transaction_response(txn)
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def _persist_run_entities(self, blueprint: SimulationBlueprint) -> None:
        session = self._session_factory()
        try:
            self._repo.add_run(
                session,
                SimRun(
                    run_id=blueprint.run_id,
                    seed=blueprint.seed,
                    config_json=blueprint.config.model_dump(mode="json"),
                    status=SimulationRunStatus.RUNNING.value,
                    created_at=datetime.now(timezone.utc),
                ),
            )
            session.flush()

            for c in blueprint.creators:
                self._repo.add_creator(
                    session,
                    SimCreator(
                        creator_id=c.creator_id,
                        run_id=blueprint.run_id,
                        logical_id=c.logical_id,
                        display_name=c.display_name,
                        synthetic_email=c.synthetic_email,
                        account_created_at=c.account_created_at,
                        account_status=c.account_status,
                        category=c.category,
                        is_synthetic=True,
                        metadata_json=dict(c.metadata),
                    ),
                )

            for b in blueprint.buyers:
                self._repo.add_buyer(
                    session,
                    SimBuyer(
                        buyer_id=b.buyer_id,
                        run_id=blueprint.run_id,
                        logical_id=b.logical_id,
                        display_name=b.display_name,
                        synthetic_email=b.synthetic_email,
                        account_created_at=b.account_created_at,
                        account_status=b.account_status,
                        is_synthetic=True,
                        metadata_json=dict(b.metadata),
                    ),
                )
            session.flush()

            for p in blueprint.products:
                self._repo.add_product(
                    session,
                    SimProduct(
                        product_id=p.product_id,
                        run_id=blueprint.run_id,
                        logical_id=p.logical_id,
                        creator_id=p.creator_id,
                        product_name=p.product_name,
                        category=p.category,
                        price_minor_units=p.price_minor_units,
                        currency=p.currency,
                        created_at=p.created_at,
                        status=p.status,
                    ),
                )

            for s in blueprint.scenarios:
                self._repo.add_scenario(
                    session,
                    SimScenario(
                        scenario_id=s.scenario_id,
                        run_id=blueprint.run_id,
                        logical_id=s.logical_id,
                        scenario_type=s.scenario_type.value,
                        is_suspicious_pattern=s.is_suspicious_pattern,
                        description=s.description,
                        config_json=dict(s.config),
                        expected_signals=list(s.expected_signals),
                        seed=s.seed,
                        created_at=s.created_at,
                    ),
                )

            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def _process_transaction(
        self, run_id: str, txn_bp: TransactionBlueprint
    ) -> None:
        # Failed purchase attempts do not create M2 ledger sales
        if txn_bp.is_failed_attempt:
            session = self._session_factory()
            try:
                self._repo.add_transaction(
                    session,
                    SimTransaction(
                        transaction_id=txn_bp.transaction_id,
                        run_id=run_id,
                        logical_id=txn_bp.logical_id,
                        buyer_id=txn_bp.buyer_id,
                        creator_id=txn_bp.creator_id,
                        product_id=txn_bp.product_id,
                        scenario_id=txn_bp.scenario_id,
                        gross_amount=txn_bp.gross_amount,
                        currency=txn_bp.currency,
                        occurred_at=txn_bp.occurred_at,
                        status=SimTransactionStatus.FAILED_ATTEMPT.value,
                        idempotency_key=txn_bp.idempotency_key,
                        ledger_sale_id=None,
                        ledger_event_id=None,
                        metadata_json=dict(txn_bp.metadata),
                    ),
                )
                session.commit()
            except Exception:
                session.rollback()
                raise
            finally:
                session.close()
            return

        # Step 1: Persist pending transaction
        session = self._session_factory()
        try:
            self._repo.add_transaction(
                session,
                SimTransaction(
                    transaction_id=txn_bp.transaction_id,
                    run_id=run_id,
                    logical_id=txn_bp.logical_id,
                    buyer_id=txn_bp.buyer_id,
                    creator_id=txn_bp.creator_id,
                    product_id=txn_bp.product_id,
                    scenario_id=txn_bp.scenario_id,
                    gross_amount=txn_bp.gross_amount,
                    currency=txn_bp.currency,
                    occurred_at=txn_bp.occurred_at,
                    status=SimTransactionStatus.PENDING_LEDGER.value,
                    idempotency_key=txn_bp.idempotency_key,
                    ledger_sale_id=None,
                    ledger_event_id=None,
                    metadata_json=dict(txn_bp.metadata),
                ),
            )
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

        # Step 2 & 3: Record sale & persisted evidence via public LedgerService.record_sale()
        sale_request = RecordSaleRequest(
            sale_id=txn_bp.transaction_id,
            sale_amount=txn_bp.gross_amount,
            currency=txn_bp.currency,
            actor="simulator-service",
            idempotency_key=txn_bp.idempotency_key,
            occurred_at=txn_bp.occurred_at,
            evidence=[
                EvidenceInput(
                    source_type="simulator_purchase",
                    summary=(
                        f"Synthetic purchase {txn_bp.logical_id} for product "
                        f"{txn_bp.product_id} (scenario {txn_bp.metadata.get('scenario_type')})"
                    ),
                    reference_uri=f"synthetic://holdcourt/{run_id}/{txn_bp.logical_id}",
                    metadata={
                        "is_synthetic": True,
                        "buyer_id": txn_bp.buyer_id,
                        "creator_id": txn_bp.creator_id,
                        "product_id": txn_bp.product_id,
                        "scenario_id": txn_bp.scenario_id,
                    },
                )
            ],
            metadata=dict(txn_bp.metadata),
        )
        try:
            held_event = self._ledger_service.record_sale(sale_request)
        except Exception as exc:
            self._cleanup_failed_pending_transaction(txn_bp.transaction_id)
            raise SimulationLedgerError(
                f"LedgerService.record_sale failed for '{txn_bp.transaction_id}': {exc}"
            ) from exc

        # Step 4: Link transaction to M2 ledger sale and persist delivery events
        session = self._session_factory()
        try:
            txn = self._repo.get_transaction(session, txn_bp.transaction_id)
            if txn is None:
                raise SimulationLedgerError(
                    f"Transaction '{txn_bp.transaction_id}' disappeared before ledger linkage."
                )
            txn.ledger_sale_id = held_event.sale_id
            txn.ledger_event_id = held_event.event_id
            txn.status = SimTransactionStatus.RECORDED.value

            for deliv in txn_bp.deliveries:
                self._repo.add_delivery_event(
                    session,
                    SimDeliveryEvent(
                        delivery_event_id=deliv.delivery_event_id,
                        run_id=run_id,
                        logical_id=deliv.logical_id,
                        transaction_id=deliv.transaction_id,
                        event_type=deliv.event_type,
                        occurred_at=deliv.occurred_at,
                        delivery_status=deliv.delivery_status,
                        download_count=deliv.download_count,
                        synthetic_ip=deliv.synthetic_ip,
                        device_id=deliv.device_id,
                        metadata_json=dict(deliv.metadata),
                    ),
                )
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

        # Step 5: Process optional simulated refund request through M2 LedgerService.refund_funds()
        if txn_bp.refund is not None:
            self._process_refund(run_id, txn_bp)

    def _process_refund(self, run_id: str, txn_bp: TransactionBlueprint) -> None:
        refund_bp = txn_bp.refund
        assert refund_bp is not None

        session = self._session_factory()
        try:
            self._repo.add_refund_record(
                session,
                SimRefundRecord(
                    refund_record_id=refund_bp.refund_record_id,
                    run_id=run_id,
                    logical_id=refund_bp.logical_id,
                    transaction_id=refund_bp.transaction_id,
                    scenario_id=refund_bp.scenario_id,
                    refund_amount=refund_bp.refund_amount,
                    reason=refund_bp.reason,
                    occurred_at=refund_bp.occurred_at,
                    status=SimRefundStatus.REQUESTED.value,
                    ledger_event_id=None,
                    metadata_json=dict(refund_bp.metadata),
                ),
            )
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

        refund_req = RefundFundsRequest(
            sale_id=txn_bp.transaction_id,
            amount=refund_bp.refund_amount,
            actor="simulator-service",
            idempotency_key=f"sim:{run_id}:{refund_bp.logical_id}",
            reason=refund_bp.reason,
            occurred_at=refund_bp.occurred_at,
            evidence=[
                EvidenceInput(
                    source_type="simulator_refund_request",
                    summary=refund_bp.reason,
                    reference_uri=f"synthetic://holdcourt/{run_id}/{refund_bp.logical_id}",
                    metadata={"is_synthetic": True},
                )
            ],
            metadata=dict(refund_bp.metadata),
        )

        new_status: SimRefundStatus
        ledger_event_id: str | None = None
        outcome_note = ""

        try:
            refund_ev = self._ledger_service.refund_funds(refund_req)
            new_status = SimRefundStatus.RECORDED
            ledger_event_id = refund_ev.event_id
            outcome_note = "Recorded in M2 ledger."
        except (ApprovalRequiredError, ConfigurationError) as exc:
            new_status = SimRefundStatus.PENDING_APPROVAL
            outcome_note = str(exc)
        except InvalidRefundError as exc:
            new_status = SimRefundStatus.REJECTED
            outcome_note = str(exc)

        session = self._session_factory()
        try:
            record = self._repo.get_refund_record(session, refund_bp.refund_record_id)
            if record is not None:
                record.status = new_status.value
                record.ledger_event_id = ledger_event_id
                meta = dict(record.metadata_json or {})
                meta["ledger_outcome_note"] = outcome_note
                record.metadata_json = meta
                session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def _cleanup_failed_pending_transaction(self, transaction_id: str) -> None:
        session = self._session_factory()
        try:
            self._repo.delete_unlinked_transaction(session, transaction_id)
            session.commit()
        except Exception:
            session.rollback()
        finally:
            session.close()

    def _mark_run_failed(self, run_id: str, error_message: str) -> None:
        session = self._session_factory()
        try:
            run = self._repo.get_run(session, run_id)
            if run is not None:
                run.status = SimulationRunStatus.FAILED.value
                run.error_message = error_message
                run.completed_at = datetime.now(timezone.utc)
                session.commit()
        except Exception:
            session.rollback()
        finally:
            session.close()
