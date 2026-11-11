from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime

import httpx

from app.config import Settings
from app.database import Database, now_iso
from app.domain import MINIMUM_AMOUNT, Coupon, Observation
from app.http_client import AccessPolicyError, FetchError
from app.notifier import NtfyNotifier
from app.price_sync import apply_price_rows, fetch_price_rows
from app.scraper import CouponScraper

logger = logging.getLogger(__name__)


def qualifies(coupon: Coupon, settings: Settings) -> bool:
    return (
        coupon.minimum_kind == MINIMUM_AMOUNT
        and coupon.minimum_amount_yen is not None
        and coupon.discount_rate is not None
        and coupon.amount_yen >= settings.minimum_discount_yen
        and coupon.discount_rate >= settings.minimum_discount_rate
    )


def excluded_title(coupon: Coupon, settings: Settings) -> bool:
    title = coupon.title.lower()
    return any(word.lower() in title for word in settings.exclude_title_words)


def price_reference(coupon: Coupon, hotel_price: int | None) -> int | None:
    """What the coupon is really measured against: a stay costs at least the
    hotel's lowest price, and at least the coupon's own minimum spend."""
    if hotel_price is None:
        return None
    return max(hotel_price, coupon.minimum_amount_yen or 0)


class MonitorService:
    def __init__(
        self,
        db: Database,
        scraper: CouponScraper,
        notifier: NtfyNotifier,
        settings: Settings,
    ):
        self.db = db
        self.scraper = scraper
        self.notifier = notifier
        self.settings = settings

    async def scan_hotel_batch(self, limit: int | None = None) -> dict[str, object]:
        cycle_id = self.db.ensure_cycle()
        limit = limit or self.settings.hotels_per_batch
        processed = 0
        for _ in range(limit):
            target = self.db.claim_next(cycle_id)
            if target is None:
                break
            try:
                result = await self.scraper.hotel_coupons(target.hotel)
                observations = result.observations
                for observation in observations:
                    await self._verify_candidate(observation)
                self.db.mark_hotel_success(target, observations, result.unresolved)
                if result.unresolved:
                    logger.warning("個別ID未解決: %s (%d件)", target.hotel.hotel_id, len(result.unresolved))
                logger.info(
                    "宿別確認成功: %s %s (%dクーポン)",
                    target.hotel.hotel_id,
                    target.hotel.name,
                    len(observations),
                )
            except AccessPolicyError as exc:
                self.db.mark_hotel_failure(
                    target,
                    f"アクセス方針または拒否応答により停止: {exc}",
                    max_attempts=self.settings.max_attempts,
                    retry_base_seconds=self.settings.retry_base_seconds,
                    retry_after_seconds=exc.retry_after_seconds,
                )
                raise
            except Exception as exc:
                retry_after = exc.retry_after_seconds if isinstance(exc, FetchError) else None
                status = self.db.mark_hotel_failure(
                    target,
                    f"{type(exc).__name__}: {exc}",
                    max_attempts=self.settings.max_attempts,
                    retry_base_seconds=self.settings.retry_base_seconds,
                    retry_after_seconds=retry_after,
                )
                logger.warning(
                    "宿別確認失敗 (%s, attempt %d): %s: %s",
                    status,
                    target.attempt,
                    target.hotel.hotel_id,
                    exc,
                )
            processed += 1
        await self.deliver_pending()
        progress = self.db.progress(cycle_id)
        progress["processed_now"] = processed
        return progress

    async def scan_new_arrivals(self) -> int:
        observations = await self.scraper.new_arrivals()
        for observation in observations:
            self.db.upsert_discovery(observation)
        for observation in observations:
            await self._verify_candidate(observation)
        self.db.set_scan_state("new_arrivals_last_success", now_iso())
        await self.deliver_pending()
        logger.info("新着一覧を正常確認: COU ID付き%d件", len(observations))
        return len(observations)

    async def _verify_candidate(self, observation: Observation) -> None:
        coupon = observation.coupon
        if not qualifies(coupon, self.settings) or excluded_title(coupon, self.settings):
            return
        reference_price, reference_hotel = None, None
        if self.settings.price_database_url:
            hotel = observation.hotel
            reference_price = price_reference(coupon, self.db.hotel_price(hotel.hotel_id) if hotel else None)
            if reference_price is None or coupon.amount_yen / reference_price < self.settings.min_price_rate:
                return
            reference_hotel = hotel.name
        if not self.db.needs_notification(coupon.coupon_id):
            return
        detail = coupon if coupon.detail_verified else await self.scraper.detail(coupon)
        if detail.coupon_id != coupon.coupon_id:
            raise ValueError(f"一覧と詳細のCOU IDが一致しません: {coupon.coupon_id}")
        if (
            not detail.detail_verified
            or detail.amount_yen != coupon.amount_yen
            or detail.minimum_kind != coupon.minimum_kind
            or detail.minimum_amount_yen != coupon.minimum_amount_yen
        ):
            logger.warning("一覧と詳細の金額条件を照合できないため通知を保留: %s", coupon.coupon_id)
            return
        self.db.upsert_verified_coupon(detail)
        self.db.queue_notification(detail.coupon_id, reference_price, reference_hotel)

    async def deliver_pending(self) -> None:
        for row in self.db.pending_notifications():
            if not self.settings.topic and int(row["notification_attempts"]) > 0:
                continue
            try:
                sent = await self.notifier.send(row)
            except (httpx.HTTPError, RuntimeError) as exc:
                self.db.mark_notification_failed(
                    row["coupon_id"], f"{type(exc).__name__}: {exc}", self.settings.retry_base_seconds
                )
                logger.warning("通知失敗。次回再試行: %s", row["coupon_id"])
                continue
            if sent:
                self.db.mark_notification_sent(row["coupon_id"])
            else:
                self.db.mark_notification_logged(row["coupon_id"])

    async def sync_prices(self) -> dict[str, int]:
        rows = await asyncio.to_thread(fetch_price_rows, self.settings.price_database_url)
        result = apply_price_rows(self.db, rows)
        self.db.set_scan_state("price_sync_last_success", now_iso())
        logger.info("料金監視から同期: 新規宿%d件, 最安値%d件", result["hotels_added"], result["hotels_priced"])
        return result

    def price_sync_due(self) -> bool:
        if not self.settings.price_database_url:
            return False
        last = self.db.get_scan_state("price_sync_last_success")
        if not last:
            return True
        elapsed = datetime.now(UTC) - datetime.fromisoformat(last)
        return elapsed.total_seconds() >= self.settings.price_sync_interval_seconds

    def new_arrivals_due(self) -> bool:
        last = self.db.get_scan_state("new_arrivals_last_success")
        if not last:
            return True
        elapsed = datetime.now(UTC) - datetime.fromisoformat(last)
        return elapsed.total_seconds() >= self.settings.new_arrivals_interval_seconds

    async def watch(self) -> None:
        interrupted = self.db.recover_interrupted()
        if interrupted:
            logger.warning("停止中だった%d宿を再試行待ちに戻しました", interrupted)
        while True:
            try:
                if self.price_sync_due():
                    try:
                        await self.sync_prices()
                    except Exception:
                        logger.exception("料金監視からの同期に失敗。前回の最安値で続行します")
                if self.settings.new_arrivals_enabled and self.new_arrivals_due():
                    try:
                        await self.scan_new_arrivals()
                    except AccessPolicyError:
                        raise
                    except Exception:
                        logger.exception("新着一覧の確認失敗。次回に再試行します")
                progress = await self.scan_hotel_batch()
                cycle = progress.get("cycle") or {}
                if cycle.get("status") == "completed":
                    logger.info("全国一巡完了: %s", progress)
                    await asyncio.sleep(self.settings.cycle_pause_seconds)
                else:
                    logger.info("全国一巡進捗: %s", progress)
                    await asyncio.sleep(self.settings.batch_pause_seconds)
            except AccessPolicyError as exc:
                pause = max(exc.retry_after_seconds or self.settings.cycle_pause_seconds, 3600)
                logger.error("アクセスを停止し%d秒待機します: %s", pause, exc)
                await asyncio.sleep(pause)
