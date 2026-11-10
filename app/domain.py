from __future__ import annotations

from dataclasses import dataclass


MINIMUM_AMOUNT = "amount"
MINIMUM_NONE = "none"
MINIMUM_UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class Hotel:
    hotel_id: str
    name: str
    url: str
    prefecture: str | None = None
    area: str | None = None


@dataclass(frozen=True, slots=True)
class Coupon:
    coupon_id: str
    title: str
    amount_yen: int
    minimum_amount_yen: int | None
    minimum_kind: str
    distribution_period: str | None
    reservation_period: str | None
    stay_period: str | None
    detail_url: str
    source_url: str
    detail_verified: bool = False

    @property
    def discount_rate(self) -> float | None:
        if self.minimum_kind != MINIMUM_AMOUNT or not self.minimum_amount_yen:
            return None
        return self.amount_yen / self.minimum_amount_yen


@dataclass(frozen=True, slots=True)
class Observation:
    coupon: Coupon
    hotel: Hotel | None


@dataclass(frozen=True, slots=True)
class CrawlTarget:
    cycle_id: int
    hotel: Hotel
    attempt: int

