from __future__ import annotations

from dataclasses import dataclass, replace
from time import monotonic

from app.domain import Coupon, Hotel, Observation
from app.http_client import AccessPolicyError, FetchError, RespectfulClient
from app.parsers import (
    NEW_ARRIVALS_URL,
    parse_campaign_coupons,
    parse_coupon_detail,
    parse_hotel_coupon_page,
    parse_new_arrivals_page,
)


@dataclass
class HotelCoupons:
    observations: list[Observation]
    unresolved: list[tuple[Coupon, str]]


class CouponScraper:
    def __init__(self, client: RespectfulClient):
        self.client = client
        self._campaign_cache: dict[str, tuple[list[Coupon], str]] = {}
        self._campaign_cache_until = 0.0

    async def hotel_coupons(self, hotel: Hotel) -> HotelCoupons:
        url = f"https://www.jalan.net/yad{hotel.hotel_id}/coupon/"
        campaigns: list[Coupon] = []
        observations = parse_hotel_coupon_page(await self.client.get(url), hotel, campaigns)
        unresolved = []
        for listing in campaigns:
            coupons, error = await self._campaign(listing.detail_url)
            # The hotel listing proves the association with the campaign. Only
            # a unique match on the published amounts identifies the actual COU.
            matches = {
                coupon.coupon_id: coupon for coupon in coupons
                if coupon.amount_yen == listing.amount_yen
                and coupon.minimum_kind == listing.minimum_kind
                and coupon.minimum_amount_yen == listing.minimum_amount_yen
            }
            if len(matches) != 1:
                unresolved.append((listing, error or "金額条件に一致する個別IDを一意に確認できません"))
                continue
            detail = next(iter(matches.values()))
            observations.append(Observation(replace(
                detail, title=listing.title, source_url=listing.source_url,
            ), hotel))
        return HotelCoupons(observations, unresolved)

    async def _campaign(self, url: str) -> tuple[list[Coupon], str]:
        now = monotonic()
        if now >= self._campaign_cache_until:
            self._campaign_cache.clear()
            self._campaign_cache_until = now + 1800
        if url not in self._campaign_cache:
            try:
                result = (parse_campaign_coupons(await self.client.get(url), url), "")
            except AccessPolicyError:
                raise
            except (FetchError, ValueError) as exc:
                result = ([], str(exc))
            self._campaign_cache[url] = result
        return self._campaign_cache[url]

    async def new_arrivals(self) -> list[Observation]:
        return parse_new_arrivals_page(await self.client.get(NEW_ARRIVALS_URL))

    async def detail(self, coupon: Coupon) -> Coupon:
        return parse_coupon_detail(await self.client.get(coupon.detail_url), coupon.detail_url)
