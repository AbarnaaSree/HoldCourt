"""Deterministic integer minor-unit calculations for Hold Court (INR paise).

Rounding policy:
    All monetary values are represented strictly as Python ``int`` values in
    minor units (paise for INR). Floating-point arithmetic is never used.

    For the 90/10 revenue split:
        - ``platform_fee = (sale_amount * 10) // 100`` (integer floor division of 10%).
        - ``creator_share = sale_amount - platform_fee`` (exact remainder allocated
          to the creator).

    Because ``creator_share`` receives any sub-10-paise remainder, the identity
    ``platform_fee + creator_share == sale_amount`` holds exactly for every
    positive integer ``sale_amount`` without rounding drift or lost paise.
"""

from __future__ import annotations

from dataclasses import dataclass

from app.ledger.exceptions import InvalidAmountError

PLATFORM_FEE_PERCENT = 10
PERCENT_DENOMINATOR = 100


@dataclass(frozen=True, slots=True)
class RevenueSplit:
    """Immutable integer breakdown of a sale into platform fee and creator share."""

    sale_amount: int
    platform_fee: int
    creator_share: int


def validate_positive_minor_units(amount: object, *, field_name: str = "amount") -> int:
    """Validate that ``amount`` is a strict positive integer in minor units."""
    if isinstance(amount, bool) or not isinstance(amount, int):
        raise InvalidAmountError(
            f"{field_name} must be an integer in minor units, got {type(amount).__name__}."
        )
    if amount <= 0:
        raise InvalidAmountError(
            f"{field_name} must be strictly positive (> 0 minor units), got {amount}."
        )
    return amount


def validate_non_negative_minor_units(amount: object, *, field_name: str = "amount") -> int:
    """Validate that ``amount`` is a strict non-negative integer in minor units."""
    if isinstance(amount, bool) or not isinstance(amount, int):
        raise InvalidAmountError(
            f"{field_name} must be an integer in minor units, got {type(amount).__name__}."
        )
    if amount < 0:
        raise InvalidAmountError(
            f"{field_name} must be non-negative (>= 0 minor units), got {amount}."
        )
    return amount


def calculate_revenue_split(sale_amount: object) -> RevenueSplit:
    """Compute the deterministic 90/10 creator/platform split in integer minor units."""
    validated_sale = validate_positive_minor_units(sale_amount, field_name="sale_amount")
    platform_fee = (validated_sale * PLATFORM_FEE_PERCENT) // PERCENT_DENOMINATOR
    creator_share = validated_sale - platform_fee
    return RevenueSplit(
        sale_amount=validated_sale,
        platform_fee=platform_fee,
        creator_share=creator_share,
    )
