"""Tests for integer minor-unit 90/10 split calculation and validation."""

from __future__ import annotations

from decimal import Decimal
import sys
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.ledger.calculator import (  # noqa: E402
    RevenueSplit,
    calculate_revenue_split,
    validate_non_negative_minor_units,
    validate_positive_minor_units,
)
from app.ledger.exceptions import InvalidAmountError  # noqa: E402


def test_exact_90_10_split() -> None:
    split = calculate_revenue_split(100_000)
    assert isinstance(split, RevenueSplit)
    assert split.sale_amount == 100_000
    assert split.platform_fee == 10_000
    assert split.creator_share == 90_000
    assert type(split.platform_fee) is int
    assert type(split.creator_share) is int
    assert split.platform_fee + split.creator_share == split.sale_amount


@pytest.mark.parametrize(
    ("sale_amount", "expected_fee", "expected_creator"),
    [
        (1, 0, 1),
        (9, 0, 9),
        (10, 1, 9),
        (15, 1, 14),
        (19, 1, 18),
        (99, 9, 90),
        (105, 10, 95),
        (12_345, 1_234, 11_111),
        (999_999, 99_999, 900_000),
    ],
)
def test_odd_amounts_and_floor_fee_remainder_policy(
    sale_amount: int, expected_fee: int, expected_creator: int
) -> None:
    split = calculate_revenue_split(sale_amount)
    assert split.platform_fee == expected_fee
    assert split.creator_share == expected_creator
    assert split.platform_fee + split.creator_share == sale_amount


@pytest.mark.parametrize("bad_amount", [0, -1, -100_000])
def test_reject_zero_and_negative_amounts(bad_amount: int) -> None:
    with pytest.raises(InvalidAmountError):
        calculate_revenue_split(bad_amount)
    with pytest.raises(InvalidAmountError):
        validate_positive_minor_units(bad_amount)


@pytest.mark.parametrize(
    "invalid_type",
    [100.0, 100.5, True, False, "1000", Decimal("100.00"), None],
)
def test_reject_non_integer_and_boolean_amounts(invalid_type: object) -> None:
    with pytest.raises(InvalidAmountError):
        calculate_revenue_split(invalid_type)
    with pytest.raises(InvalidAmountError):
        validate_non_negative_minor_units(invalid_type)


def test_non_negative_validator_allows_zero_and_rejects_negative() -> None:
    assert validate_non_negative_minor_units(0) == 0
    assert validate_non_negative_minor_units(500) == 500
    with pytest.raises(InvalidAmountError):
        validate_non_negative_minor_units(-1)
