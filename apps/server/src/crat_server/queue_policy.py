"""Deterministic Q1 ordering. Only compatible, actively requesting benches participate."""

import os
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

type Category = Literal["DIAGNOSTIC", "TEST", "STUDENT"]


def priority_limit() -> int:
    value = int(os.getenv("CRAT_MAX_PRIORITY_STREAK", "1"))
    if not 1 <= value <= 100:
        raise ValueError("CRAT_MAX_PRIORITY_STREAK must be between 1 and 100")
    return value


def choose_category(ready: set[Category], streak: int, limit: int) -> Category | None:
    """Recovery is mandatory and never enters this competition."""
    if "STUDENT" in ready and streak >= limit:
        return "STUDENT"
    for category in ("DIAGNOSTIC", "TEST", "STUDENT"):
        if category in ready:
            return category
    return None


@dataclass(frozen=True)
class Offer:
    bench: UUID
    resources: int
    tags: frozenset[str]
    order: int


def best_offer(
    compatible: list[Offer], required: frozenset[str], previous: UUID | None
) -> Offer | None:
    """Prefer a different retry target, then minimum surplus and earliest waiting request."""
    return min(
        (offer for offer in compatible if required <= offer.tags),
        key=lambda offer: (
            offer.bench == previous,
            offer.resources + len(offer.tags - required),
            offer.order,
            offer.bench,
        ),
        default=None,
    )
