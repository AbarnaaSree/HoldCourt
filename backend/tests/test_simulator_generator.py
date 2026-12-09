"""Tests for deterministic generator, reproducibility, and config validation."""

from __future__ import annotations

import random
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from pydantic import ValidationError

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.schemas.simulator import (  # noqa: E402
    ScenarioType,
    SimulationConfig,
    SuspiciousIntensity,
)
from app.simulator.factory import SimFactory  # noqa: E402
from app.simulator.generator import DeterministicGenerator  # noqa: E402

START = datetime(2026, 7, 1, 0, 0, 0, tzinfo=timezone.utc)
END = START + timedelta(days=7)


def _base_config(seed: int = 42) -> SimulationConfig:
    return SimulationConfig(
        seed=seed,
        num_creators=3,
        num_buyers=5,
        products_per_creator=2,
        num_transactions=12,
        start_date=START,
        end_date=END,
        currency="INR",
        min_amount_minor_units=10_000,
        max_amount_minor_units=100_000,
        suspicious_intensity=SuspiciousIntensity.MEDIUM,
    )


def _logical_projection(bp: object) -> dict[str, object]:
    from app.simulator.factory import SimulationBlueprint

    assert isinstance(bp, SimulationBlueprint)
    return {
        "creators": [
            (c.logical_id, c.display_name, c.category, c.account_created_at)
            for c in bp.creators
        ],
        "buyers": [
            (b.logical_id, b.display_name, b.account_created_at) for b in bp.buyers
        ],
        "products": [
            (p.logical_id, p.product_name, p.price_minor_units, p.currency)
            for p in bp.products
        ],
        "scenarios": [
            (s.logical_id, s.scenario_type, s.expected_signals) for s in bp.scenarios
        ],
        "transactions": [
            (
                t.logical_id,
                t.gross_amount,
                t.occurred_at,
                t.is_failed_attempt,
                [(d.logical_id, d.download_count, d.synthetic_ip, d.device_id) for d in t.deliveries],
                (t.refund.logical_id, t.refund.refund_amount) if t.refund else None,
            )
            for t in bp.transactions
        ],
    }


def test_same_seed_reproduces_identical_logical_dataset() -> None:
    cfg = _base_config(seed=2026)
    bp1 = SimFactory.build_blueprint(cfg, run_id="run-alpha")
    bp2 = SimFactory.build_blueprint(cfg, run_id="run-beta")

    assert _logical_projection(bp1) == _logical_projection(bp2)
    assert bp1.creators[0].creator_id != bp2.creators[0].creator_id
    assert bp1.transactions[0].idempotency_key != bp2.transactions[0].idempotency_key


def test_different_seeds_produce_different_datasets() -> None:
    bp1 = SimFactory.build_blueprint(_base_config(seed=101), run_id="run-1")
    bp2 = SimFactory.build_blueprint(_base_config(seed=202), run_id="run-2")

    assert _logical_projection(bp1) != _logical_projection(bp2)


def test_generator_does_not_touch_global_random_state() -> None:
    random.seed(999)
    expected_global = [random.random() for _ in range(3)]

    random.seed(999)
    gen = DeterministicGenerator(seed=12345)
    _ = gen.sample_minor_units(100, 1000)
    _ = gen.synthetic_ip()
    _ = gen.device_id()
    after_global = [random.random() for _ in range(3)]

    assert after_global == expected_global


def test_amounts_and_timestamps_are_valid_integer_utc() -> None:
    cfg = _base_config(seed=77)
    bp = SimFactory.build_blueprint(cfg, run_id="run-valid")

    for product in bp.products:
        assert type(product.price_minor_units) is int
        assert product.price_minor_units > 0
        assert product.created_at.tzinfo == timezone.utc

    for txn in bp.transactions:
        assert type(txn.gross_amount) is int
        assert txn.gross_amount > 0
        assert txn.occurred_at.tzinfo == timezone.utc
        assert START <= txn.occurred_at <= END


@pytest.mark.parametrize(
    "kwargs",
    [
        {"num_creators": 0},
        {"num_buyers": -1},
        {"products_per_creator": 0},
        {"num_transactions": 0},
        {"min_amount_minor_units": 0},
        {"min_amount_minor_units": 50_000, "max_amount_minor_units": 10_000},
        {"currency": "USD"},
        {"start_date": END, "end_date": START},
        {"start_date": datetime(2026, 7, 1, 0, 0, 0)},
        {"scenario_distribution": {}},
        {"scenario_distribution": {ScenarioType.NORMAL_SINGLE_PURCHASE: 100}},
        {"scenario_distribution": {ScenarioType.NORMAL_SINGLE_PURCHASE: 0}},
        {"num_transactions": 10.5},
        {"num_transactions": True},
        {"min_amount_minor_units": True},
        {"end_date": datetime(2026, 7, 8, 0, 0, 0)},
    ],
)
def test_invalid_simulation_configurations_rejected(kwargs: dict[str, object]) -> None:
    params: dict[str, object] = {
        "seed": 1,
        "num_creators": 2,
        "num_buyers": 2,
        "products_per_creator": 2,
        "num_transactions": 5,
        "start_date": START,
        "end_date": END,
        "currency": "INR",
        "min_amount_minor_units": 1_000,
        "max_amount_minor_units": 10_000,
    }
    params.update(kwargs)
    with pytest.raises(ValidationError):
        SimulationConfig(**params)  # type: ignore[arg-type]
