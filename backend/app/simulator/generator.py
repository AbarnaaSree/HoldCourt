"""Isolated deterministic random generator for synthetic Hold Court entities."""

from __future__ import annotations

import random
from datetime import datetime, timedelta, timezone
from typing import Sequence, TypeVar

T = TypeVar("T")

_CREATOR_PREFIXES = (
    "Studio",
    "Pixel",
    "Craft",
    "Audio",
    "Code",
    "Design",
    "Synth",
    "Vector",
    "Ink",
    "Lumen",
)

_CREATOR_SUFFIXES = (
    "Works",
    "Lab",
    "Forge",
    "Press",
    "Collective",
    "Guild",
    "Academy",
    "Vault",
    "Foundry",
    "Hub",
)

_BUYER_FIRST_NAMES = (
    "Aarav",
    "Diya",
    "Kabir",
    "Meera",
    "Rohan",
    "Ananya",
    "Vikram",
    "Neha",
    "Siddharth",
    "Priya",
)

_BUYER_LAST_NAMES = (
    "Sharma",
    "Patel",
    "Nair",
    "Iyer",
    "Verma",
    "Kulkarni",
    "Menon",
    "Rao",
    "Gupta",
    "Das",
)

_CATEGORIES = (
    "design_templates",
    "developer_tools",
    "audio_packs",
    "video_courses",
    "ebooks_guides",
    "3d_assets",
)

_PRODUCT_NOUNS = (
    "Starter Kit",
    "Pro Bundle",
    "UI System",
    "Workflow Pack",
    "Reference Guide",
    "Asset Library",
)


class DeterministicGenerator:
    """Isolated seeded PRNG wrapper that never touches Python's global random state."""

    def __init__(self, seed: int) -> None:
        self._seed = seed
        self._rng = random.Random(seed)

    @property
    def seed(self) -> int:
        return self._seed

    def randint(self, low: int, high: int) -> int:
        return self._rng.randint(low, high)

    def choice(self, items: Sequence[T]) -> T:
        if not items:
            raise ValueError("Cannot choose from an empty sequence.")
        idx = self._rng.randrange(len(items))
        return items[idx]

    def sample_minor_units(self, min_amount: int, max_amount: int) -> int:
        """Return an integer monetary amount in minor units within [min_amount, max_amount]."""
        return self._rng.randint(min_amount, max_amount)

    def sample_utc_datetime(self, start: datetime, end: datetime) -> datetime:
        """Return a deterministic timezone-aware UTC datetime inside [start, end]."""
        start_utc = start.astimezone(timezone.utc)
        end_utc = end.astimezone(timezone.utc)
        span_seconds = int((end_utc - start_utc).total_seconds())
        if span_seconds <= 0:
            return start_utc
        offset = self._rng.randint(0, span_seconds)
        return start_utc + timedelta(seconds=offset)

    def creator_display_name(self, index: int) -> str:
        prefix = self.choice(_CREATOR_PREFIXES)
        suffix = self.choice(_CREATOR_SUFFIXES)
        return f"{prefix} {suffix} {index:03d}"

    def buyer_display_name(self, index: int) -> str:
        first = self.choice(_BUYER_FIRST_NAMES)
        last = self.choice(_BUYER_LAST_NAMES)
        return f"{first} {last} {index:03d}"

    def category(self) -> str:
        return self.choice(_CATEGORIES)

    def product_name(self, category: str, index: int) -> str:
        noun = self.choice(_PRODUCT_NOUNS)
        label = category.replace("_", " ").title()
        return f"{label} {noun} #{index:03d}"

    def synthetic_ip(self) -> str:
        """Generate a synthetic RFC 5737 test-net IPv4 address (198.51.100.x / 203.0.113.x)."""
        prefix = "198.51.100" if self._rng.randint(0, 1) == 0 else "203.0.113"
        host = self._rng.randint(1, 254)
        return f"{prefix}.{host}"

    def device_id(self) -> str:
        token = self._rng.getrandbits(48)
        return f"sim-dev-{token:012x}"
