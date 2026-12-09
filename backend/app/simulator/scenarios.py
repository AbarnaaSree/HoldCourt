"""Normal and suspicious synthetic transaction scenario definitions."""

from __future__ import annotations

from dataclasses import dataclass

from app.schemas.simulator import ScenarioType, SimulationConfig, SuspiciousIntensity


@dataclass(frozen=True, slots=True)
class ScenarioSpec:
    """Static definition and expected observable signals for a synthetic scenario."""

    scenario_type: ScenarioType
    is_suspicious_pattern: bool
    description: str
    expected_signals: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class IntensityProfile:
    """Deterministic scaling factors controlled by SuspiciousIntensity."""

    suspicious_share_percent: int
    velocity_window_minutes: int
    repeated_download_min: int
    repeated_download_max: int
    unusual_amount_multiplier: int


INTENSITY_PROFILES: dict[SuspiciousIntensity, IntensityProfile] = {
    SuspiciousIntensity.LOW: IntensityProfile(
        suspicious_share_percent=20,
        velocity_window_minutes=30,
        repeated_download_min=10,
        repeated_download_max=15,
        unusual_amount_multiplier=4,
    ),
    SuspiciousIntensity.MEDIUM: IntensityProfile(
        suspicious_share_percent=40,
        velocity_window_minutes=15,
        repeated_download_min=16,
        repeated_download_max=28,
        unusual_amount_multiplier=6,
    ),
    SuspiciousIntensity.HIGH: IntensityProfile(
        suspicious_share_percent=60,
        velocity_window_minutes=5,
        repeated_download_min=30,
        repeated_download_max=50,
        unusual_amount_multiplier=10,
    ),
}


NORMAL_SCENARIO_TYPES: tuple[ScenarioType, ...] = (
    ScenarioType.NORMAL_SINGLE_PURCHASE,
    ScenarioType.NORMAL_RETURNING_BUYER,
    ScenarioType.NORMAL_SUCCESSFUL_DOWNLOAD,
    ScenarioType.NORMAL_CREATOR_STEADY_SALES,
    ScenarioType.NORMAL_LEGITIMATE_PARTIAL_REFUND,
)

SUSPICIOUS_SCENARIO_TYPES: tuple[ScenarioType, ...] = (
    ScenarioType.SUSPICIOUS_CARD_TESTING,
    ScenarioType.SUSPICIOUS_VELOCITY_SPIKE,
    ScenarioType.SUSPICIOUS_REFUND_ABUSE,
    ScenarioType.SUSPICIOUS_DELIVERY_ANOMALY,
    ScenarioType.SUSPICIOUS_REPEATED_DOWNLOADS,
    ScenarioType.SUSPICIOUS_SHARED_BUYER_SIGNALS,
    ScenarioType.SUSPICIOUS_NEW_ACCOUNT_SPIKE,
    ScenarioType.SUSPICIOUS_UNUSUAL_AMOUNT,
)


SCENARIO_SPECS: dict[ScenarioType, ScenarioSpec] = {
    ScenarioType.NORMAL_SINGLE_PURCHASE: ScenarioSpec(
        scenario_type=ScenarioType.NORMAL_SINGLE_PURCHASE,
        is_suspicious_pattern=False,
        description="Regular synthetic buyer purchases a single digital product with normal delivery.",
        expected_signals=("single_purchase", "delivery_completed"),
    ),
    ScenarioType.NORMAL_RETURNING_BUYER: ScenarioSpec(
        scenario_type=ScenarioType.NORMAL_RETURNING_BUYER,
        is_suspicious_pattern=False,
        description="Established returning buyer purchases multiple products across spaced timestamps.",
        expected_signals=("established_account", "repeat_legitimate_purchase", "delivery_completed"),
    ),
    ScenarioType.NORMAL_SUCCESSFUL_DOWNLOAD: ScenarioSpec(
        scenario_type=ScenarioType.NORMAL_SUCCESSFUL_DOWNLOAD,
        is_suspicious_pattern=False,
        description="Buyer purchases and successfully completes product download.",
        expected_signals=("download_completed", "consistent_device_ip"),
    ),
    ScenarioType.NORMAL_CREATOR_STEADY_SALES: ScenarioSpec(
        scenario_type=ScenarioType.NORMAL_CREATOR_STEADY_SALES,
        is_suspicious_pattern=False,
        description="Creator receives steady legitimate sales from multiple distinct buyers.",
        expected_signals=("steady_creator_velocity", "distinct_buyers", "delivery_completed"),
    ),
    ScenarioType.NORMAL_LEGITIMATE_PARTIAL_REFUND: ScenarioSpec(
        scenario_type=ScenarioType.NORMAL_LEGITIMATE_PARTIAL_REFUND,
        is_suspicious_pattern=False,
        description="Buyer purchases product, receives delivery, and requests a legitimate partial refund.",
        expected_signals=("delivery_completed", "partial_refund_requested"),
    ),
    ScenarioType.SUSPICIOUS_CARD_TESTING: ScenarioSpec(
        scenario_type=ScenarioType.SUSPICIOUS_CARD_TESTING,
        is_suspicious_pattern=True,
        description="Synthetic buyer generates rapid repeated purchase attempts including declined attempts.",
        expected_signals=("rapid_purchase_attempts", "repeated_failed_attempts", "short_time_window"),
    ),
    ScenarioType.SUSPICIOUS_VELOCITY_SPIKE: ScenarioSpec(
        scenario_type=ScenarioType.SUSPICIOUS_VELOCITY_SPIKE,
        is_suspicious_pattern=True,
        description="Creator suddenly receives a concentrated burst of transactions in a short window.",
        expected_signals=("creator_velocity_spike", "compressed_interarrival_times"),
    ),
    ScenarioType.SUSPICIOUS_REFUND_ABUSE: ScenarioSpec(
        scenario_type=ScenarioType.SUSPICIOUS_REFUND_ABUSE,
        is_suspicious_pattern=True,
        description="Synthetic buyer repeatedly purchases products and submits refund requests.",
        expected_signals=("repeat_refund_requests", "high_refund_to_purchase_ratio"),
    ),
    ScenarioType.SUSPICIOUS_DELIVERY_ANOMALY: ScenarioSpec(
        scenario_type=ScenarioType.SUSPICIOUS_DELIVERY_ANOMALY,
        is_suspicious_pattern=True,
        description="Paid synthetic transaction has zero corresponding delivery or download events.",
        expected_signals=("missing_delivery_events", "zero_download_count"),
    ),
    ScenarioType.SUSPICIOUS_REPEATED_DOWNLOADS: ScenarioSpec(
        scenario_type=ScenarioType.SUSPICIOUS_REPEATED_DOWNLOADS,
        is_suspicious_pattern=True,
        description="Purchased product records an unusually high download count.",
        expected_signals=("excessive_download_count", "repeated_access_events"),
    ),
    ScenarioType.SUSPICIOUS_SHARED_BUYER_SIGNALS: ScenarioSpec(
        scenario_type=ScenarioType.SUSPICIOUS_SHARED_BUYER_SIGNALS,
        is_suspicious_pattern=True,
        description="Multiple distinct synthetic buyer accounts share the same device and network identifiers.",
        expected_signals=("shared_device_id", "shared_synthetic_ip", "multi_account_overlap"),
    ),
    ScenarioType.SUSPICIOUS_NEW_ACCOUNT_SPIKE: ScenarioSpec(
        scenario_type=ScenarioType.SUSPICIOUS_NEW_ACCOUNT_SPIKE,
        is_suspicious_pattern=True,
        description="Newly created buyer account performs multiple purchases shortly after registration.",
        expected_signals=("new_buyer_account", "rapid_post_signup_purchases"),
    ),
    ScenarioType.SUSPICIOUS_UNUSUAL_AMOUNT: ScenarioSpec(
        scenario_type=ScenarioType.SUSPICIOUS_UNUSUAL_AMOUNT,
        is_suspicious_pattern=True,
        description="Transactions involve outlier-priced products significantly above the normal range.",
        expected_signals=("outlier_product_price", "unusual_transaction_amount"),
    ),
}


def _distribute_total(total: int, buckets: tuple[ScenarioType, ...]) -> list[tuple[ScenarioType, int]]:
    if total <= 0:
        return []
    base = total // len(buckets)
    rem = total % len(buckets)
    result: list[tuple[ScenarioType, int]] = []
    for idx, scenario_type in enumerate(buckets):
        count = base + (1 if idx < rem else 0)
        if count > 0:
            result.append((scenario_type, count))
    return result


def allocate_scenario_counts(config: SimulationConfig) -> list[tuple[ScenarioType, int]]:
    """Deterministically allocate config.num_transactions across scenario types."""
    if config.scenario_distribution is not None:
        ordered: list[tuple[ScenarioType, int]] = []
        allocated = 0
        for scenario_type in ScenarioType:
            count = config.scenario_distribution.get(scenario_type, 0)
            if count > 0:
                ordered.append((scenario_type, count))
                allocated += count
        remainder = config.num_transactions - allocated
        if remainder > 0:
            merged = False
            for idx, (st, cnt) in enumerate(ordered):
                if st == ScenarioType.NORMAL_SINGLE_PURCHASE:
                    ordered[idx] = (st, cnt + remainder)
                    merged = True
                    break
            if not merged:
                ordered.append((ScenarioType.NORMAL_SINGLE_PURCHASE, remainder))
        return ordered

    profile = INTENSITY_PROFILES[config.suspicious_intensity]
    suspicious_total = (config.num_transactions * profile.suspicious_share_percent) // 100
    normal_total = config.num_transactions - suspicious_total
    return _distribute_total(normal_total, NORMAL_SCENARIO_TYPES) + _distribute_total(
        suspicious_total, SUSPICIOUS_SCENARIO_TYPES
    )
