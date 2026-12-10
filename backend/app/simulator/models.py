"""SQLAlchemy ORM models for the Hold Court synthetic transaction simulator."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.database.session import Base
from app.ledger.models import UTCDateTime
from app.schemas.simulator import (
    SimRefundStatus,
    SimTransactionStatus,
    SimulationRunStatus,
)


class SimRun(Base):
    """Persisted metadata and seed configuration for a synthetic simulation run."""

    __tablename__ = "sim_runs"

    run_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    seed: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    config_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)


class SimCreator(Base):
    """Synthetic creator account."""

    __tablename__ = "sim_creators"
    __table_args__ = (
        UniqueConstraint("run_id", "logical_id", name="uq_sim_creators_run_logical"),
        UniqueConstraint("run_id", "creator_id", name="uq_sim_creators_run_creator"),
        UniqueConstraint("synthetic_email", name="uq_sim_creators_email"),
    )

    creator_id: Mapped[str] = mapped_column(String(96), primary_key=True)
    run_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("sim_runs.run_id"), nullable=False, index=True
    )
    logical_id: Mapped[str] = mapped_column(String(64), nullable=False)
    display_name: Mapped[str] = mapped_column(String(128), nullable=False)
    synthetic_email: Mapped[str] = mapped_column(String(192), nullable=False)
    account_created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    account_status: Mapped[str] = mapped_column(String(32), nullable=False)
    category: Mapped[str] = mapped_column(String(64), nullable=False)
    is_synthetic: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)


class SimBuyer(Base):
    """Synthetic buyer account."""

    __tablename__ = "sim_buyers"
    __table_args__ = (
        UniqueConstraint("run_id", "logical_id", name="uq_sim_buyers_run_logical"),
        UniqueConstraint("run_id", "buyer_id", name="uq_sim_buyers_run_buyer"),
        UniqueConstraint("synthetic_email", name="uq_sim_buyers_email"),
    )

    buyer_id: Mapped[str] = mapped_column(String(96), primary_key=True)
    run_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("sim_runs.run_id"), nullable=False, index=True
    )
    logical_id: Mapped[str] = mapped_column(String(64), nullable=False)
    display_name: Mapped[str] = mapped_column(String(128), nullable=False)
    synthetic_email: Mapped[str] = mapped_column(String(192), nullable=False)
    account_created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    account_status: Mapped[str] = mapped_column(String(32), nullable=False)
    is_synthetic: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)


class SimProduct(Base):
    """Synthetic creator digital product with DB-enforced creator ownership key."""

    __tablename__ = "sim_products"
    __table_args__ = (
        UniqueConstraint("run_id", "logical_id", name="uq_sim_products_run_logical"),
        UniqueConstraint(
            "product_id", "creator_id", name="uq_sim_products_product_creator"
        ),
        UniqueConstraint(
            "product_id",
            "creator_id",
            "price_minor_units",
            "currency",
            name="uq_sim_products_owner_price_currency",
        ),
        UniqueConstraint(
            "run_id",
            "product_id",
            "creator_id",
            "price_minor_units",
            "currency",
            name="uq_sim_products_run_owner_price_currency",
        ),
        CheckConstraint("price_minor_units > 0", name="ck_sim_products_price_positive"),
        ForeignKeyConstraint(
            ["run_id", "creator_id"],
            ["sim_creators.run_id", "sim_creators.creator_id"],
            name="fk_sim_products_run_creator",
        ),
        Index(
            "ix_sim_products_run_curr_cat_created",
            "run_id",
            "currency",
            "category",
            "created_at",
            "product_id",
        ),
        Index(
            "ix_sim_products_run_curr_status_created",
            "run_id",
            "currency",
            "status",
            "created_at",
            "product_id",
        ),
    )

    product_id: Mapped[str] = mapped_column(String(96), primary_key=True)
    run_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("sim_runs.run_id"), nullable=False, index=True
    )
    logical_id: Mapped[str] = mapped_column(String(64), nullable=False)
    creator_id: Mapped[str] = mapped_column(
        String(96), ForeignKey("sim_creators.creator_id"), nullable=False, index=True
    )
    product_name: Mapped[str] = mapped_column(String(160), nullable=False)
    category: Mapped[str] = mapped_column(String(64), nullable=False)
    price_minor_units: Mapped[int] = mapped_column(Integer, nullable=False)
    currency: Mapped[str] = mapped_column(String(8), nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)


class SimScenario(Base):
    """Synthetic scenario group describing expected observable signals."""

    __tablename__ = "sim_scenarios"
    __table_args__ = (
        UniqueConstraint("run_id", "logical_id", name="uq_sim_scenarios_run_logical"),
        UniqueConstraint("run_id", "scenario_id", name="uq_sim_scenarios_run_scenario"),
    )

    scenario_id: Mapped[str] = mapped_column(String(96), primary_key=True)
    run_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("sim_runs.run_id"), nullable=False, index=True
    )
    logical_id: Mapped[str] = mapped_column(String(64), nullable=False)
    scenario_type: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    is_suspicious_pattern: Mapped[bool] = mapped_column(Boolean, nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    config_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    expected_signals: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    seed: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)


class SimTransaction(Base):
    """Synthetic transaction attempt linked to product owner and optional M2 ledger sale."""

    __tablename__ = "sim_transactions"
    __table_args__ = (
        UniqueConstraint("run_id", "logical_id", name="uq_sim_transactions_run_logical"),
        UniqueConstraint("run_id", "transaction_id", name="uq_sim_transactions_run_txn"),
        UniqueConstraint("idempotency_key", name="uq_sim_transactions_idempotency"),
        UniqueConstraint("ledger_sale_id", name="uq_sim_transactions_ledger_sale"),
        CheckConstraint("gross_amount > 0", name="ck_sim_transactions_amount_positive"),
        ForeignKeyConstraint(
            ["product_id", "creator_id"],
            ["sim_products.product_id", "sim_products.creator_id"],
            name="fk_sim_transactions_product_owner",
        ),
        ForeignKeyConstraint(
            ["product_id", "creator_id", "gross_amount", "currency"],
            [
                "sim_products.product_id",
                "sim_products.creator_id",
                "sim_products.price_minor_units",
                "sim_products.currency",
            ],
            name="fk_sim_transactions_product_owner_price_currency",
        ),
        ForeignKeyConstraint(
            ["run_id", "buyer_id"],
            ["sim_buyers.run_id", "sim_buyers.buyer_id"],
            name="fk_sim_transactions_run_buyer",
        ),
        ForeignKeyConstraint(
            ["run_id", "creator_id"],
            ["sim_creators.run_id", "sim_creators.creator_id"],
            name="fk_sim_transactions_run_creator",
        ),
        ForeignKeyConstraint(
            ["run_id", "scenario_id"],
            ["sim_scenarios.run_id", "sim_scenarios.scenario_id"],
            name="fk_sim_transactions_run_scenario",
        ),
        ForeignKeyConstraint(
            ["run_id", "product_id", "creator_id", "gross_amount", "currency"],
            [
                "sim_products.run_id",
                "sim_products.product_id",
                "sim_products.creator_id",
                "sim_products.price_minor_units",
                "sim_products.currency",
            ],
            name="fk_sim_transactions_run_product_owner_price_currency",
        ),
        Index(
            "ix_sim_transactions_run_buyer_occurred",
            "run_id",
            "buyer_id",
            "occurred_at",
            "transaction_id",
        ),
        Index(
            "ix_sim_transactions_run_creator_occurred",
            "run_id",
            "creator_id",
            "occurred_at",
            "transaction_id",
        ),
    )

    transaction_id: Mapped[str] = mapped_column(String(96), primary_key=True)
    run_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("sim_runs.run_id"), nullable=False, index=True
    )
    logical_id: Mapped[str] = mapped_column(String(64), nullable=False)
    buyer_id: Mapped[str] = mapped_column(
        String(96), ForeignKey("sim_buyers.buyer_id"), nullable=False, index=True
    )
    creator_id: Mapped[str] = mapped_column(
        String(96), ForeignKey("sim_creators.creator_id"), nullable=False, index=True
    )
    product_id: Mapped[str] = mapped_column(String(96), nullable=False, index=True)
    scenario_id: Mapped[str] = mapped_column(
        String(96), ForeignKey("sim_scenarios.scenario_id"), nullable=False, index=True
    )
    gross_amount: Mapped[int] = mapped_column(Integer, nullable=False)
    currency: Mapped[str] = mapped_column(String(8), nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    idempotency_key: Mapped[str] = mapped_column(String(160), nullable=False)
    ledger_sale_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("ledger_sales.sale_id"), nullable=True
    )
    ledger_event_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("ledger_events.event_id"), nullable=True
    )
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)


class SimDeliveryEvent(Base):
    """Synthetic digital delivery or download event for a simulated transaction."""

    __tablename__ = "sim_delivery_events"
    __table_args__ = (
        UniqueConstraint("run_id", "logical_id", name="uq_sim_delivery_run_logical"),
        CheckConstraint("download_count >= 0", name="ck_sim_delivery_downloads_non_neg"),
        ForeignKeyConstraint(
            ["run_id", "transaction_id"],
            ["sim_transactions.run_id", "sim_transactions.transaction_id"],
            name="fk_sim_delivery_run_transaction",
        ),
        Index(
            "ix_sim_delivery_run_txn_occurred",
            "run_id",
            "transaction_id",
            "occurred_at",
        ),
        Index(
            "ix_sim_delivery_run_device_occurred",
            "run_id",
            "device_id",
            "occurred_at",
        ),
        Index(
            "ix_sim_delivery_run_ip_occurred",
            "run_id",
            "synthetic_ip",
            "occurred_at",
        ),
    )

    delivery_event_id: Mapped[str] = mapped_column(String(96), primary_key=True)
    run_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("sim_runs.run_id"), nullable=False, index=True
    )
    logical_id: Mapped[str] = mapped_column(String(64), nullable=False)
    transaction_id: Mapped[str] = mapped_column(
        String(96),
        ForeignKey("sim_transactions.transaction_id"),
        nullable=False,
        index=True,
    )
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    delivery_status: Mapped[str] = mapped_column(String(32), nullable=False)
    download_count: Mapped[int] = mapped_column(Integer, nullable=False)
    synthetic_ip: Mapped[str] = mapped_column(String(64), nullable=False)
    device_id: Mapped[str] = mapped_column(String(64), nullable=False)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)


class SimRefundRecord(Base):
    """Simulated refund request tracked distinctly from authoritative M2 ledger refunds."""

    __tablename__ = "sim_refund_records"
    __table_args__ = (
        UniqueConstraint("run_id", "logical_id", name="uq_sim_refund_run_logical"),
        CheckConstraint("refund_amount > 0", name="ck_sim_refund_amount_positive"),
        ForeignKeyConstraint(
            ["run_id", "transaction_id"],
            ["sim_transactions.run_id", "sim_transactions.transaction_id"],
            name="fk_sim_refund_run_transaction",
        ),
        ForeignKeyConstraint(
            ["run_id", "scenario_id"],
            ["sim_scenarios.run_id", "sim_scenarios.scenario_id"],
            name="fk_sim_refund_run_scenario",
        ),
        Index(
            "ix_sim_refund_run_txn_occurred",
            "run_id",
            "transaction_id",
            "occurred_at",
        ),
    )

    refund_record_id: Mapped[str] = mapped_column(String(96), primary_key=True)
    run_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("sim_runs.run_id"), nullable=False, index=True
    )
    logical_id: Mapped[str] = mapped_column(String(64), nullable=False)
    transaction_id: Mapped[str] = mapped_column(
        String(96),
        ForeignKey("sim_transactions.transaction_id"),
        nullable=False,
        index=True,
    )
    scenario_id: Mapped[str] = mapped_column(
        String(96), ForeignKey("sim_scenarios.scenario_id"), nullable=False, index=True
    )
    refund_amount: Mapped[int] = mapped_column(Integer, nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    ledger_event_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("ledger_events.event_id"), nullable=True
    )
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
