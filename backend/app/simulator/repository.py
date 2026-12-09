"""Persistence repository for Hold Court synthetic transaction simulator entities."""

from __future__ import annotations

from sqlalchemy import select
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
