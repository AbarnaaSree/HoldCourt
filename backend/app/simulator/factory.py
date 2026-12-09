"""Deterministic in-memory factory building validated synthetic entity blueprints."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from app.schemas.simulator import ScenarioType, SimulationConfig
from app.simulator.generator import DeterministicGenerator
from app.simulator.models import SimTransactionStatus
from app.simulator.scenarios import (
    INTENSITY_PROFILES,
    SCENARIO_SPECS,
    allocate_scenario_counts,
)


@dataclass(frozen=True, slots=True)
class CreatorBlueprint:
    creator_id: str
    logical_id: str
    display_name: str
    synthetic_email: str
    account_created_at: datetime
    account_status: str
    category: str
    metadata: dict[str, Any]


@dataclass(frozen=True, slots=True)
class BuyerBlueprint:
    buyer_id: str
    logical_id: str
    display_name: str
    synthetic_email: str
    account_created_at: datetime
    account_status: str
    metadata: dict[str, Any]


@dataclass(frozen=True, slots=True)
class ProductBlueprint:
    product_id: str
    logical_id: str
    creator_id: str
    product_name: str
    category: str
    price_minor_units: int
    currency: str
    created_at: datetime
    status: str


@dataclass(frozen=True, slots=True)
class ScenarioBlueprint:
    scenario_id: str
    logical_id: str
    scenario_type: ScenarioType
    is_suspicious_pattern: bool
    description: str
    config: dict[str, Any]
    expected_signals: list[str]
    seed: int
    created_at: datetime


@dataclass(frozen=True, slots=True)
class DeliveryEventBlueprint:
    delivery_event_id: str
    logical_id: str
    transaction_id: str
    event_type: str
    occurred_at: datetime
    delivery_status: str
    download_count: int
    synthetic_ip: str
    device_id: str
    metadata: dict[str, Any]


@dataclass(frozen=True, slots=True)
class RefundBlueprint:
    refund_record_id: str
    logical_id: str
    transaction_id: str
    scenario_id: str
    refund_amount: int
    reason: str
    occurred_at: datetime
    metadata: dict[str, Any]


@dataclass(frozen=True, slots=True)
class TransactionBlueprint:
    transaction_id: str
    logical_id: str
    buyer_id: str
    creator_id: str
    product_id: str
    scenario_id: str
    gross_amount: int
    currency: str
    occurred_at: datetime
    initial_status: SimTransactionStatus
    idempotency_key: str
    is_failed_attempt: bool
    deliveries: tuple[DeliveryEventBlueprint, ...]
    refund: RefundBlueprint | None
    metadata: dict[str, Any]


@dataclass(frozen=True, slots=True)
class SimulationBlueprint:
    run_id: str
    seed: int
    config: SimulationConfig
    creators: tuple[CreatorBlueprint, ...]
    buyers: tuple[BuyerBlueprint, ...]
    products: tuple[ProductBlueprint, ...]
    scenarios: tuple[ScenarioBlueprint, ...]
    transactions: tuple[TransactionBlueprint, ...]


def _clamp_timestamp(ts: datetime, start: datetime, end: datetime) -> datetime:
    if ts < start:
        return start
    if ts > end:
        return end
    return ts


class SimFactory:
    """Constructs reproducible synthetic datasets decoupled from database run IDs."""

    @staticmethod
    def build_blueprint(config: SimulationConfig, *, run_id: str) -> SimulationBlueprint:
        rng = DeterministicGenerator(config.seed)
        profile = INTENSITY_PROFILES[config.suspicious_intensity]

        # 1. Creators
        creators: list[CreatorBlueprint] = []
        for idx in range(1, config.num_creators + 1):
            logical_id = f"creator-{idx:04d}"
            created_at = config.start_date - timedelta(days=rng.randint(30, 365))
            creators.append(
                CreatorBlueprint(
                    creator_id=f"{run_id}:{logical_id}",
                    logical_id=logical_id,
                    display_name=rng.creator_display_name(idx),
                    synthetic_email=f"{logical_id}.{run_id}@synthetic.holdcourt.local",
                    account_created_at=created_at,
                    account_status="ACTIVE",
                    category=rng.category(),
                    metadata={"is_synthetic": True, "logical_id": logical_id},
                )
            )

        # 2. Buyers
        buyers: list[BuyerBlueprint] = []
        for idx in range(1, config.num_buyers + 1):
            logical_id = f"buyer-{idx:04d}"
            created_at = config.start_date - timedelta(days=rng.randint(15, 300))
            buyers.append(
                BuyerBlueprint(
                    buyer_id=f"{run_id}:{logical_id}",
                    logical_id=logical_id,
                    display_name=rng.buyer_display_name(idx),
                    synthetic_email=f"{logical_id}.{run_id}@synthetic.holdcourt.local",
                    account_created_at=created_at,
                    account_status="ACTIVE",
                    metadata={"is_synthetic": True, "logical_id": logical_id},
                )
            )

        # 3. Baseline Products (owned by creators)
        products: list[ProductBlueprint] = []
        products_by_creator: dict[str, list[ProductBlueprint]] = {
            c.creator_id: [] for c in creators
        }
        prod_counter = 0
        for creator in creators:
            for _ in range(config.products_per_creator):
                prod_counter += 1
                logical_id = f"product-{prod_counter:05d}"
                price = rng.sample_minor_units(
                    config.min_amount_minor_units, config.max_amount_minor_units
                )
                product = ProductBlueprint(
                    product_id=f"{run_id}:{logical_id}",
                    logical_id=logical_id,
                    creator_id=creator.creator_id,
                    product_name=rng.product_name(creator.category, prod_counter),
                    category=creator.category,
                    price_minor_units=price,
                    currency=config.currency,
                    created_at=creator.account_created_at + timedelta(days=1),
                    status="ACTIVE",
                )
                products.append(product)
                products_by_creator[creator.creator_id].append(product)

        # 4. Scenarios & Transactions
        allocations = allocate_scenario_counts(config)
        scenarios: list[ScenarioBlueprint] = []
        transactions: list[TransactionBlueprint] = []

        txn_counter = 0
        deliv_counter = 0
        refund_counter = 0
        extra_buyer_counter = config.num_buyers
        shared_ip = rng.synthetic_ip()
        shared_device = rng.device_id()

        for scen_idx, (scenario_type, count) in enumerate(allocations, start=1):
            spec = SCENARIO_SPECS[scenario_type]
            scen_logical = f"scenario-{scen_idx:04d}"
            scen_id = f"{run_id}:{scen_logical}"

            target_creator = rng.choice(creators)
            target_buyer = rng.choice(buyers)
            scenario_products = products_by_creator[target_creator.creator_id]
            base_time = rng.sample_utc_datetime(config.start_date, config.end_date)

            # Prepare specialized synthetic entities for specific scenarios
            outlier_product: ProductBlueprint | None = None
            new_spike_buyer: BuyerBlueprint | None = None
            shared_buyers: list[BuyerBlueprint] = []

            if scenario_type == ScenarioType.SUSPICIOUS_UNUSUAL_AMOUNT:
                prod_counter += 1
                p_logical = f"product-{prod_counter:05d}"
                outlier_price = (
                    config.max_amount_minor_units * profile.unusual_amount_multiplier
                )
                outlier_product = ProductBlueprint(
                    product_id=f"{run_id}:{p_logical}",
                    logical_id=p_logical,
                    creator_id=target_creator.creator_id,
                    product_name=f"Enterprise Outlier Bundle #{prod_counter:05d}",
                    category=target_creator.category,
                    price_minor_units=outlier_price,
                    currency=config.currency,
                    created_at=target_creator.account_created_at + timedelta(days=2),
                    status="ACTIVE",
                )
                products.append(outlier_product)
                products_by_creator[target_creator.creator_id].append(outlier_product)

            if scenario_type == ScenarioType.SUSPICIOUS_NEW_ACCOUNT_SPIKE:
                extra_buyer_counter += 1
                b_logical = f"buyer-{extra_buyer_counter:04d}"
                signup_time = _clamp_timestamp(
                    base_time - timedelta(minutes=rng.randint(5, 30)),
                    config.start_date,
                    config.end_date,
                )
                new_spike_buyer = BuyerBlueprint(
                    buyer_id=f"{run_id}:{b_logical}",
                    logical_id=b_logical,
                    display_name=rng.buyer_display_name(extra_buyer_counter),
                    synthetic_email=f"{b_logical}.{run_id}@synthetic.holdcourt.local",
                    account_created_at=signup_time,
                    account_status="ACTIVE",
                    metadata={
                        "is_synthetic": True,
                        "logical_id": b_logical,
                        "new_account_cohort": True,
                    },
                )
                buyers.append(new_spike_buyer)

            if scenario_type == ScenarioType.SUSPICIOUS_SHARED_BUYER_SIGNALS:
                num_shared = min(max(2, count), 4)
                for _ in range(num_shared):
                    extra_buyer_counter += 1
                    b_logical = f"buyer-{extra_buyer_counter:04d}"
                    sb = BuyerBlueprint(
                        buyer_id=f"{run_id}:{b_logical}",
                        logical_id=b_logical,
                        display_name=rng.buyer_display_name(extra_buyer_counter),
                        synthetic_email=f"{b_logical}.{run_id}@synthetic.holdcourt.local",
                        account_created_at=config.start_date
                        - timedelta(days=rng.randint(1, 30)),
                        account_status="ACTIVE",
                        metadata={"is_synthetic": True, "logical_id": b_logical},
                    )
                    buyers.append(sb)
                    shared_buyers.append(sb)

            scenarios.append(
                ScenarioBlueprint(
                    scenario_id=scen_id,
                    logical_id=scen_logical,
                    scenario_type=scenario_type,
                    is_suspicious_pattern=spec.is_suspicious_pattern,
                    description=spec.description,
                    config={
                        "allocated_attempts": count,
                        "suspicious_intensity": config.suspicious_intensity.value,
                    },
                    expected_signals=list(spec.expected_signals),
                    seed=config.seed,
                    created_at=config.start_date,
                )
            )

            for step in range(count):
                txn_counter += 1
                txn_logical = f"txn-{txn_counter:05d}"
                txn_id = f"{run_id}:{txn_logical}"

                # Select buyer, creator, product, and timestamp per scenario
                is_failed_attempt = False
                if scenario_type == ScenarioType.NORMAL_RETURNING_BUYER:
                    buyer = target_buyer
                    product = rng.choice(products)
                    occurred_at = _clamp_timestamp(
                        config.start_date + timedelta(hours=12 * (step + 1)),
                        config.start_date,
                        config.end_date,
                    )
                elif scenario_type == ScenarioType.NORMAL_CREATOR_STEADY_SALES:
                    buyer = buyers[(step + scen_idx) % len(buyers)]
                    product = rng.choice(scenario_products)
                    occurred_at = rng.sample_utc_datetime(
                        config.start_date, config.end_date
                    )
                elif scenario_type == ScenarioType.SUSPICIOUS_CARD_TESTING:
                    buyer = target_buyer
                    product = min(
                        scenario_products, key=lambda p: p.price_minor_units
                    )
                    occurred_at = _clamp_timestamp(
                        base_time + timedelta(seconds=45 * step),
                        config.start_date,
                        config.end_date,
                    )
                    # Rapid failed attempts followed by at least one probe purchase when count >= 2
                    is_failed_attempt = count == 1 or step < count - 1
                elif scenario_type == ScenarioType.SUSPICIOUS_VELOCITY_SPIKE:
                    buyer = buyers[(step + scen_idx) % len(buyers)]
                    product = rng.choice(scenario_products)
                    occurred_at = _clamp_timestamp(
                        base_time
                        + timedelta(
                            seconds=rng.randint(
                                10, profile.velocity_window_minutes * 60
                            )
                        ),
                        config.start_date,
                        config.end_date,
                    )
                elif scenario_type == ScenarioType.SUSPICIOUS_SHARED_BUYER_SIGNALS:
                    buyer = shared_buyers[step % len(shared_buyers)]
                    product = rng.choice(products)
                    occurred_at = _clamp_timestamp(
                        base_time + timedelta(minutes=5 * step),
                        config.start_date,
                        config.end_date,
                    )
                elif scenario_type == ScenarioType.SUSPICIOUS_NEW_ACCOUNT_SPIKE:
                    assert new_spike_buyer is not None
                    buyer = new_spike_buyer
                    product = rng.choice(products)
                    occurred_at = _clamp_timestamp(
                        new_spike_buyer.account_created_at
                        + timedelta(minutes=5 + 3 * step),
                        config.start_date,
                        config.end_date,
                    )
                elif scenario_type == ScenarioType.SUSPICIOUS_UNUSUAL_AMOUNT:
                    assert outlier_product is not None
                    buyer = rng.choice(buyers)
                    product = outlier_product
                    occurred_at = rng.sample_utc_datetime(
                        config.start_date, config.end_date
                    )
                else:
                    buyer = target_buyer if scenario_type == ScenarioType.SUSPICIOUS_REFUND_ABUSE else rng.choice(buyers)
                    product = rng.choice(products)
                    occurred_at = rng.sample_utc_datetime(
                        config.start_date, config.end_date
                    )

                creator_id = product.creator_id
                gross_amount = product.price_minor_units

                # Delivery events
                deliveries: list[DeliveryEventBlueprint] = []
                if not is_failed_attempt and scenario_type != ScenarioType.SUSPICIOUS_DELIVERY_ANOMALY:
                    deliv_counter += 1
                    d_logical = f"deliv-{deliv_counter:05d}"
                    ip_addr = (
                        shared_ip
                        if scenario_type == ScenarioType.SUSPICIOUS_SHARED_BUYER_SIGNALS
                        else rng.synthetic_ip()
                    )
                    dev_id = (
                        shared_device
                        if scenario_type == ScenarioType.SUSPICIOUS_SHARED_BUYER_SIGNALS
                        else rng.device_id()
                    )
                    if scenario_type == ScenarioType.SUSPICIOUS_REPEATED_DOWNLOADS:
                        dl_count = rng.randint(
                            profile.repeated_download_min,
                            profile.repeated_download_max,
                        )
                        evt_type = "REPEATED_DOWNLOAD"
                    elif scenario_type == ScenarioType.NORMAL_SUCCESSFUL_DOWNLOAD:
                        dl_count = rng.randint(1, 2)
                        evt_type = "DOWNLOAD_COMPLETED"
                    else:
                        dl_count = 1
                        evt_type = "DIGITAL_DELIVERY"

                    deliveries.append(
                        DeliveryEventBlueprint(
                            delivery_event_id=f"{run_id}:{d_logical}",
                            logical_id=d_logical,
                            transaction_id=txn_id,
                            event_type=evt_type,
                            occurred_at=occurred_at + timedelta(minutes=2),
                            delivery_status="DELIVERED",
                            download_count=dl_count,
                            synthetic_ip=ip_addr,
                            device_id=dev_id,
                            metadata={
                                "is_synthetic": True,
                                "scenario_type": scenario_type.value,
                            },
                        )
                    )

                # Refund blueprint
                refund_bp: RefundBlueprint | None = None
                if not is_failed_attempt and scenario_type in (
                    ScenarioType.NORMAL_LEGITIMATE_PARTIAL_REFUND,
                    ScenarioType.SUSPICIOUS_REFUND_ABUSE,
                ):
                    refund_counter += 1
                    r_logical = f"refund-{refund_counter:05d}"
                    if scenario_type == ScenarioType.NORMAL_LEGITIMATE_PARTIAL_REFUND:
                        pct = rng.randint(15, 35)
                        refund_amt = max(1, (gross_amount * pct) // 100)
                        reason = "Synthetic legitimate partial refund request"
                    else:
                        pct = rng.randint(60, 100)
                        refund_amt = max(1, (gross_amount * pct) // 100)
                        reason = "Synthetic repeated refund request pattern"

                    refund_bp = RefundBlueprint(
                        refund_record_id=f"{run_id}:{r_logical}",
                        logical_id=r_logical,
                        transaction_id=txn_id,
                        scenario_id=scen_id,
                        refund_amount=refund_amt,
                        reason=reason,
                        occurred_at=occurred_at + timedelta(hours=1),
                        metadata={"is_synthetic": True},
                    )

                transactions.append(
                    TransactionBlueprint(
                        transaction_id=txn_id,
                        logical_id=txn_logical,
                        buyer_id=buyer.buyer_id,
                        creator_id=creator_id,
                        product_id=product.product_id,
                        scenario_id=scen_id,
                        gross_amount=gross_amount,
                        currency=product.currency,
                        occurred_at=occurred_at,
                        initial_status=(
                            SimTransactionStatus.FAILED_ATTEMPT
                            if is_failed_attempt
                            else SimTransactionStatus.PENDING_LEDGER
                        ),
                        idempotency_key=f"sim:{run_id}:{txn_logical}",
                        is_failed_attempt=is_failed_attempt,
                        deliveries=tuple(deliveries),
                        refund=refund_bp,
                        metadata={
                            "is_synthetic": True,
                            "scenario_type": scenario_type.value,
                            "logical_id": txn_logical,
                            "seed": config.seed,
                            "buyer_account_age_minutes": int(
                                max(
                                    0,
                                    (occurred_at - buyer.account_created_at).total_seconds()
                                    // 60,
                                )
                            ),
                        },
                    )
                )

        return SimulationBlueprint(
            run_id=run_id,
            seed=config.seed,
            config=config,
            creators=tuple(creators),
            buyers=tuple(buyers),
            products=tuple(products),
            scenarios=tuple(scenarios),
            transactions=tuple(transactions),
        )
