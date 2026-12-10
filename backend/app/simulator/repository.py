"""Persistence repository for Hold Court synthetic transaction simulator entities."""

from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.simulator.models import (
    SimBuyer,
    SimCreator,
    SimDeliveryEvent,
    SimProduct,
    SimRefundRecord,
    SimRun,
    SimScenario,
    SimTransaction,
)


class SimulatorRepository:
    """SQLAlchemy persistence gateway for simulator runs, entities, and signals."""

    def add_run(self, session: Session, run: SimRun) -> None:
        session.add(run)

    def get_run(self, session: Session, run_id: str) -> SimRun | None:
        return session.get(SimRun, run_id)

    def add_creator(self, session: Session, creator: SimCreator) -> None:
        session.add(creator)

    def list_creators_for_run(self, session: Session, run_id: str) -> list[SimCreator]:
        stmt = (
            select(SimCreator)
            .where(SimCreator.run_id == run_id)
            .order_by(SimCreator.logical_id.asc())
        )
        return list(session.scalars(stmt).all())

    def add_buyer(self, session: Session, buyer: SimBuyer) -> None:
        session.add(buyer)

    def list_buyers_for_run(self, session: Session, run_id: str) -> list[SimBuyer]:
        stmt = (
            select(SimBuyer)
            .where(SimBuyer.run_id == run_id)
            .order_by(SimBuyer.logical_id.asc())
        )
        return list(session.scalars(stmt).all())

    def add_product(self, session: Session, product: SimProduct) -> None:
        session.add(product)

    def get_product(self, session: Session, product_id: str) -> SimProduct | None:
        return session.get(SimProduct, product_id)

    def list_products_for_run(self, session: Session, run_id: str) -> list[SimProduct]:
        stmt = (
            select(SimProduct)
            .where(SimProduct.run_id == run_id)
            .order_by(SimProduct.logical_id.asc())
        )
        return list(session.scalars(stmt).all())

    def add_scenario(self, session: Session, scenario: SimScenario) -> None:
        session.add(scenario)

    def get_scenario(self, session: Session, scenario_id: str) -> SimScenario | None:
        return session.get(SimScenario, scenario_id)

    def list_scenarios_for_run(self, session: Session, run_id: str) -> list[SimScenario]:
        stmt = (
            select(SimScenario)
            .where(SimScenario.run_id == run_id)
            .order_by(SimScenario.logical_id.asc())
        )
        return list(session.scalars(stmt).all())

    def add_transaction(self, session: Session, txn: SimTransaction) -> None:
        session.add(txn)

    def get_transaction(
        self, session: Session, transaction_id: str
    ) -> SimTransaction | None:
        return session.get(SimTransaction, transaction_id)

    def delete_unlinked_transaction(
        self, session: Session, transaction_id: str
    ) -> None:
        txn = session.get(SimTransaction, transaction_id)
        if txn is not None and txn.ledger_sale_id is None:
            session.delete(txn)

    def list_transactions_for_run(
        self, session: Session, run_id: str
    ) -> list[SimTransaction]:
        stmt = (
            select(SimTransaction)
            .where(SimTransaction.run_id == run_id)
            .order_by(SimTransaction.logical_id.asc())
        )
        return list(session.scalars(stmt).all())

    def list_transactions_for_scenario(
        self, session: Session, scenario_id: str
    ) -> list[SimTransaction]:
        stmt = (
            select(SimTransaction)
            .where(SimTransaction.scenario_id == scenario_id)
            .order_by(SimTransaction.logical_id.asc())
        )
        return list(session.scalars(stmt).all())

    def add_delivery_event(
        self, session: Session, delivery: SimDeliveryEvent
    ) -> None:
        session.add(delivery)

    def list_delivery_events_for_transaction(
        self, session: Session, transaction_id: str
    ) -> list[SimDeliveryEvent]:
        stmt = (
            select(SimDeliveryEvent)
            .where(SimDeliveryEvent.transaction_id == transaction_id)
            .order_by(SimDeliveryEvent.occurred_at.asc(), SimDeliveryEvent.logical_id.asc())
        )
        return list(session.scalars(stmt).all())

    def list_delivery_events_for_run(
        self, session: Session, run_id: str
    ) -> list[SimDeliveryEvent]:
        stmt = (
            select(SimDeliveryEvent)
            .where(SimDeliveryEvent.run_id == run_id)
            .order_by(SimDeliveryEvent.logical_id.asc())
        )
        return list(session.scalars(stmt).all())

    def add_refund_record(self, session: Session, refund: SimRefundRecord) -> None:
        session.add(refund)

    def get_refund_record(
        self, session: Session, refund_record_id: str
    ) -> SimRefundRecord | None:
        return session.get(SimRefundRecord, refund_record_id)

    def list_refund_records_for_transaction(
        self, session: Session, transaction_id: str
    ) -> list[SimRefundRecord]:
        stmt = (
            select(SimRefundRecord)
            .where(SimRefundRecord.transaction_id == transaction_id)
            .order_by(SimRefundRecord.occurred_at.asc(), SimRefundRecord.logical_id.asc())
        )
        return list(session.scalars(stmt).all())

    def list_refund_records_for_run(
        self, session: Session, run_id: str
    ) -> list[SimRefundRecord]:
        stmt = (
            select(SimRefundRecord)
            .where(SimRefundRecord.run_id == run_id)
            .order_by(SimRefundRecord.logical_id.asc())
        )
        return list(session.scalars(stmt).all())

    # --- Bounded, deterministic run-scoped investigation read queries (M5) ---

    @staticmethod
    def _validate_limit(limit: int) -> int:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1 or limit > 1000:
            raise ValueError("Bounded query limit must be an integer between 1 and 1000.")
        return limit

    def get_creator(self, session: Session, creator_id: str) -> SimCreator | None:
        return session.get(SimCreator, creator_id)

    def get_buyer(self, session: Session, buyer_id: str) -> SimBuyer | None:
        return session.get(SimBuyer, buyer_id)

    def list_transactions_for_buyer_in_run(
        self,
        session: Session,
        run_id: str,
        buyer_id: str,
        *,
        limit: int = 200,
    ) -> tuple[list[SimTransaction], int]:
        bounded_limit = self._validate_limit(limit)
        where_clause = (
            SimTransaction.run_id == run_id,
            SimTransaction.buyer_id == buyer_id,
        )
        total = int(
            session.scalar(select(func.count()).select_from(SimTransaction).where(*where_clause))
            or 0
        )
        stmt = (
            select(SimTransaction)
            .where(*where_clause)
            .order_by(SimTransaction.occurred_at.asc(), SimTransaction.transaction_id.asc())
            .limit(bounded_limit)
        )
        return list(session.scalars(stmt).all()), total

    def list_transactions_for_creator_in_run(
        self,
        session: Session,
        run_id: str,
        creator_id: str,
        *,
        limit: int = 200,
    ) -> tuple[list[SimTransaction], int]:
        bounded_limit = self._validate_limit(limit)
        where_clause = (
            SimTransaction.run_id == run_id,
            SimTransaction.creator_id == creator_id,
        )
        total = int(
            session.scalar(select(func.count()).select_from(SimTransaction).where(*where_clause))
            or 0
        )
        stmt = (
            select(SimTransaction)
            .where(*where_clause)
            .order_by(SimTransaction.occurred_at.asc(), SimTransaction.transaction_id.asc())
            .limit(bounded_limit)
        )
        return list(session.scalars(stmt).all()), total

    def get_transactions_by_ids_in_run(
        self,
        session: Session,
        run_id: str,
        transaction_ids: list[str],
        *,
        limit: int = 200,
    ) -> list[SimTransaction]:
        bounded_limit = self._validate_limit(limit)
        if not transaction_ids:
            return []
        unique_ids = sorted(set(transaction_ids))[:bounded_limit]
        stmt = (
            select(SimTransaction)
            .where(
                SimTransaction.run_id == run_id,
                SimTransaction.transaction_id.in_(unique_ids),
            )
            .order_by(SimTransaction.occurred_at.asc(), SimTransaction.transaction_id.asc())
            .limit(bounded_limit)
        )
        return list(session.scalars(stmt).all())

    def list_delivery_events_for_transactions_in_run(
        self,
        session: Session,
        run_id: str,
        transaction_ids: list[str],
        *,
        limit: int = 200,
    ) -> tuple[list[SimDeliveryEvent], int]:
        bounded_limit = self._validate_limit(limit)
        if not transaction_ids:
            return [], 0
        unique_ids = sorted(set(transaction_ids))
        where_clause = (
            SimDeliveryEvent.run_id == run_id,
            SimDeliveryEvent.transaction_id.in_(unique_ids),
        )
        total = int(
            session.scalar(
                select(func.count()).select_from(SimDeliveryEvent).where(*where_clause)
            )
            or 0
        )
        stmt = (
            select(SimDeliveryEvent)
            .where(*where_clause)
            .order_by(
                SimDeliveryEvent.occurred_at.asc(),
                SimDeliveryEvent.delivery_event_id.asc(),
            )
            .limit(bounded_limit)
        )
        return list(session.scalars(stmt).all()), total

    def list_delivery_events_by_device_in_run(
        self,
        session: Session,
        run_id: str,
        device_id: str,
        *,
        limit: int = 200,
    ) -> tuple[list[SimDeliveryEvent], int]:
        bounded_limit = self._validate_limit(limit)
        where_clause = (
            SimDeliveryEvent.run_id == run_id,
            SimDeliveryEvent.device_id == device_id,
        )
        total = int(
            session.scalar(
                select(func.count()).select_from(SimDeliveryEvent).where(*where_clause)
            )
            or 0
        )
        stmt = (
            select(SimDeliveryEvent)
            .where(*where_clause)
            .order_by(
                SimDeliveryEvent.occurred_at.asc(),
                SimDeliveryEvent.delivery_event_id.asc(),
            )
            .limit(bounded_limit)
        )
        return list(session.scalars(stmt).all()), total

    def list_delivery_events_by_ip_in_run(
        self,
        session: Session,
        run_id: str,
        synthetic_ip: str,
        *,
        limit: int = 200,
    ) -> tuple[list[SimDeliveryEvent], int]:
        bounded_limit = self._validate_limit(limit)
        where_clause = (
            SimDeliveryEvent.run_id == run_id,
            SimDeliveryEvent.synthetic_ip == synthetic_ip,
        )
        total = int(
            session.scalar(
                select(func.count()).select_from(SimDeliveryEvent).where(*where_clause)
            )
            or 0
        )
        stmt = (
            select(SimDeliveryEvent)
            .where(*where_clause)
            .order_by(
                SimDeliveryEvent.occurred_at.asc(),
                SimDeliveryEvent.delivery_event_id.asc(),
            )
            .limit(bounded_limit)
        )
        return list(session.scalars(stmt).all()), total

    def list_refund_records_for_transactions_in_run(
        self,
        session: Session,
        run_id: str,
        transaction_ids: list[str],
        *,
        limit: int = 200,
    ) -> tuple[list[SimRefundRecord], int]:
        bounded_limit = self._validate_limit(limit)
        if not transaction_ids:
            return [], 0
        unique_ids = sorted(set(transaction_ids))
        where_clause = (
            SimRefundRecord.run_id == run_id,
            SimRefundRecord.transaction_id.in_(unique_ids),
        )
        total = int(
            session.scalar(
                select(func.count()).select_from(SimRefundRecord).where(*where_clause)
            )
            or 0
        )
        stmt = (
            select(SimRefundRecord)
            .where(*where_clause)
            .order_by(
                SimRefundRecord.occurred_at.asc(),
                SimRefundRecord.refund_record_id.asc(),
            )
            .limit(bounded_limit)
        )
        return list(session.scalars(stmt).all()), total

    def sample_comparable_products_for_run(
        self,
        session: Session,
        run_id: str,
        *,
        currency: str,
        category: str | None = None,
        status: str = "ACTIVE",
        limit: int = 200,
    ) -> tuple[list[SimProduct], int]:
        """Deterministically sample comparable products with ORDER BY before SQL LIMIT and exact COUNT(*)."""
        bounded_limit = self._validate_limit(limit)
        filters = [
            SimProduct.run_id == run_id,
            SimProduct.currency == currency,
            SimProduct.status == status,
        ]
        if category is not None:
            filters.append(SimProduct.category == category)

        total_comparable = int(
            session.scalar(select(func.count()).select_from(SimProduct).where(*filters))
            or 0
        )
        stmt = (
            select(SimProduct)
            .where(*filters)
            .order_by(SimProduct.created_at.asc(), SimProduct.product_id.asc())
            .limit(bounded_limit)
        )
        return list(session.scalars(stmt).all()), total_comparable
