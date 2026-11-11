from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from unittest import IsolatedAsyncioTestCase, TestCase

from app.config import Settings
from app.database import Database
from app.domain import MINIMUM_AMOUNT, MINIMUM_NONE, MINIMUM_UNKNOWN, Hotel, Observation
from app.parsers import parse_coupon_detail, parse_hotel_coupon_page, parse_minimum, parse_new_arrivals_page
from app.price_sync import apply_price_rows
from app.service import MonitorService, qualifies
from app.scraper import CouponScraper, HotelCoupons

DETAIL_URL = (
    "https://www.jalan.net/uw/uwp7800/uww7830.do?"
    "discountCouponId=COU123456&yadNo=392623"
)
HOTEL = Hotel("392623", "テスト宿", "https://www.jalan.net/yad392623/")
HOTEL_PAGE = f"""
<html><body><ul class="cassetteList-list"><li class="item">
<h3 class="item-title"><a href="{DETAIL_URL}">高還元クーポン</a></h3>
<p class="item-designPrice">5,000</p><p>円分</p>
<dl class="item-detail"><dt>配布期間</dt><dd>11月1日〜11月30日</dd></dl>
<dl class="item-detail"><dt>予約期間</dt><dd>11月1日〜11月30日</dd></dl>
<dl class="item-detail"><dt>宿泊対象期間</dt><dd><a href="/calendar?stayStartDay=20261101&amp;stayEndDay=20261201">カレンダーを見る</a></dd></dl>
<dl class="item-detail"><dt>予約金額</dt><dd>6,000円（税込）以上</dd></dl>
<a class="c-button" href="{DETAIL_URL}">クーポンGET</a>
</li></ul></body></html>
"""
DETAIL_PAGE = """
<html><body><p class="js-couponTitle">高還元クーポン</p>
<p class="js-discountNum">5,000円分</p>
<table class="couponAreaMainInfo__table">
<tr><th>配布期間</th><td>11月1日〜11月30日</td></tr>
<tr><th>予約期間</th><td>11月1日〜11月30日</td></tr>
<tr><th>宿泊対象期間</th><td>11月1日〜12月1日</td></tr>
<tr><th>利用条件</th><td>【予約金額】6,000円(税込)以上</td></tr>
<tr><th>クーポンID</th><td>COU123456</td></tr>
</table></body></html>
"""
NEW_PAGE = """
<html><body><ul class="cassetteList-list"><li class="item">
<h2 class="item-title">新着高還元</h2>
<dl class="item-detail"><dt>対象宿</dt><dd>新着宿</dd></dl>
<dl class="item-detail"><dt>エリア</dt><dd>伊豆</dd></dl>
<dl class="item-detail"><dt>予約金額</dt><dd>4,000円以上</dd></dl>
<dl class="item-detail"><dt>クーポン額</dt><dd>3,000円分</dd></dl>
<a onclick="doPromotionDtl('COU777777', '777777')">詳細</a>
</li></ul></body></html>
"""


def settings(path: Path) -> Settings:
    return Settings(
        db_path=path, minimum_discount_yen=2000, minimum_discount_rate=0.5,
        hotels_per_batch=10, request_delay_seconds=0, request_jitter_seconds=0,
        http_timeout_seconds=5, max_attempts=2, retry_base_seconds=1,
        batch_pause_seconds=1, cycle_pause_seconds=1, new_arrivals_enabled=True,
        new_arrivals_interval_seconds=60, enforce_robots=False, user_agent="test",
        topic="", server_url="https://ntfy.sh", token="",
    )


class ParserTests(TestCase):
    def test_hotel_with_no_active_coupons_is_a_successful_empty_result(self):
        empty = "<html><body>申し訳ございません。現在発行中のクーポンはございません。</body></html>"
        self.assertEqual(parse_hotel_coupon_page(empty, HOTEL), [])

    def test_hotel_page_and_detail(self):
        observation, = parse_hotel_coupon_page(HOTEL_PAGE, HOTEL)
        coupon = observation.coupon
        self.assertEqual(coupon.coupon_id, "COU123456")
        self.assertEqual(coupon.amount_yen, 5000)
        self.assertEqual(coupon.minimum_amount_yen, 6000)
        self.assertEqual(coupon.minimum_kind, MINIMUM_AMOUNT)
        self.assertAlmostEqual(coupon.discount_rate, 5 / 6)
        self.assertEqual(coupon.stay_period, "20261101〜20261201")
        detail = parse_coupon_detail(DETAIL_PAGE, DETAIL_URL)
        self.assertTrue(detail.detail_verified)
        self.assertEqual(detail.coupon_id, coupon.coupon_id)
        self.assertEqual(detail.amount_yen, coupon.amount_yen)
        self.assertEqual(detail.minimum_amount_yen, coupon.minimum_amount_yen)

    def test_minimum_none_and_unknown_are_distinct_and_not_eligible(self):
        self.assertEqual(parse_minimum("最低予約金額の制限なし"), (MINIMUM_NONE, None))
        self.assertEqual(parse_minimum("詳細ページで確認"), (MINIMUM_UNKNOWN, None))
        base = parse_coupon_detail(DETAIL_PAGE, DETAIL_URL)
        config = settings(Path("unused"))
        self.assertTrue(qualifies(base, config))
        self.assertFalse(qualifies(replace(base, minimum_kind=MINIMUM_NONE, minimum_amount_yen=None), config))
        self.assertFalse(qualifies(replace(base, minimum_kind=MINIMUM_UNKNOWN, minimum_amount_yen=None), config))

    def test_new_arrivals_adds_hotel_master_seed(self):
        observation, = parse_new_arrivals_page(NEW_PAGE)
        self.assertEqual(observation.coupon.coupon_id, "COU777777")
        self.assertEqual(observation.hotel.hotel_id, "777777")
        self.assertEqual(observation.hotel.name, "新着宿")


class DatabaseTests(TestCase):
    def test_cycle_resume_retry_and_coupon_deduplication(self):
        db = Database(":memory:")
        self.addCleanup(db.close)
        db.upsert_hotel(HOTEL, "test")
        cycle = db.ensure_cycle()
        target = db.claim_next(cycle)
        self.assertIsNotNone(target)
        self.assertEqual(db.recover_interrupted(), 1)
        resumed = db.claim_next(cycle)
        self.assertEqual(resumed.hotel.hotel_id, HOTEL.hotel_id)
        observation, = parse_hotel_coupon_page(HOTEL_PAGE, HOTEL)
        db.mark_hotel_success(resumed, [observation])
        self.assertEqual(db.progress(cycle)["cycle_counts"]["succeeded"], 1)
        self.assertEqual(db.progress(cycle)["cycle"]["status"], "completed")
        other = Hotel("111111", "別の宿", "https://www.jalan.net/yad111111/")
        db.upsert_hotel(other, "test")
        db.upsert_discovery(Observation(observation.coupon, other))
        progress = db.progress()
        self.assertEqual(progress["coupons"], 1)
        self.assertEqual(progress["coupon_hotel_links"], 2)

    def test_failure_persists_and_exhaustion_completes_cycle(self):
        db = Database(":memory:")
        self.addCleanup(db.close)
        db.upsert_hotel(HOTEL, "test")
        cycle = db.ensure_cycle()
        first = db.claim_next(cycle)
        result = db.mark_hotel_failure(first, "temporary", max_attempts=2, retry_base_seconds=1)
        self.assertEqual(result, "retry_wait")
        db.db.execute("UPDATE cycle_hotels SET next_attempt_at = NULL WHERE cycle_id = ?", (cycle,))
        db.db.commit()
        second = db.claim_next(cycle)
        result = db.mark_hotel_failure(second, "still broken", max_attempts=2, retry_base_seconds=1)
        self.assertEqual(result, "failed")
        progress = db.progress(cycle)
        self.assertEqual(progress["cycle_counts"]["failed"], 1)
        self.assertEqual(progress["cycle"]["status"], "completed")


class FakeScraper:
    def __init__(self, observations):
        self.observations = observations
        self.detail_calls = 0

    async def hotel_coupons(self, hotel):
        return HotelCoupons(self.observations, [])

    async def new_arrivals(self):
        return self.observations

    async def detail(self, coupon):
        self.detail_calls += 1
        return parse_coupon_detail(DETAIL_PAGE, DETAIL_URL)


class FakeNotifier:
    def __init__(self, sent=True):
        self.sent = sent
        self.rows = []

    async def send(self, row):
        self.rows.append(row)
        return self.sent


class ServiceTests(IsolatedAsyncioTestCase):
    async def test_campaign_mapping_and_ambiguous_card_are_saved_separately(self):
        campaign = "/uw/uwp7800/uww7801.do?discountCouponCampaignId=CAM123"
        card = HOTEL_PAGE.split('<li class="item">')[1].split("</li>")[0]
        listing = HOTEL_PAGE.replace(
            "</ul>",
            '<li class="item">' + card.replace(DETAIL_URL, campaign) + "</li>"
            '<li class="item">' + card.replace(DETAIL_URL, campaign + "4") + "</li></ul>",
        )
        block = """
        <div class="couponGettingPattern">
          <span class="couponBoxBanner__discountNumber">5,000</span>
          <table><tr><td>利用条件</td><td>【予約金額】6,000円(税込)以上【大人人数】2名以上</td></tr></table>
          <a href="javascript:doGetCoupon('COU987')">クーポンGET</a>
        </div>
        """

        class Client:
            async def get(self, url):
                if url.endswith("/CAM123/"):
                    return block
                if url.endswith("/CAM1234/"):
                    return block + block.replace("COU987", "COU988")
                return listing

        result = await CouponScraper(Client()).hotel_coupons(HOTEL)
        self.assertEqual({x.coupon.coupon_id for x in result.observations}, {"COU123456", "COU987"})
        resolved = next(x for x in result.observations if x.coupon.coupon_id == "COU987")
        self.assertTrue(resolved.coupon.detail_verified)
        self.assertEqual(resolved.hotel, HOTEL)
        self.assertEqual([item.coupon_id for item, _ in result.unresolved], ["CAM1234"])

        db = Database(":memory:")
        self.addCleanup(db.close)
        db.upsert_hotel(HOTEL, "test")
        target = db.claim_next(db.ensure_cycle())
        db.mark_hotel_success(target, result.observations, result.unresolved)
        self.assertEqual(db.progress()["unresolved_campaigns"], 1)
        self.assertEqual(db.progress()["coupon_hotel_links"], 2)

    async def test_candidate_is_detail_verified_and_notified_once(self):
        observation, = parse_hotel_coupon_page(HOTEL_PAGE, HOTEL)
        db = Database(":memory:")
        self.addCleanup(db.close)
        db.upsert_hotel(HOTEL, "test")
        scraper, notifier = FakeScraper([observation]), FakeNotifier()
        service = MonitorService(db, scraper, notifier, settings(Path("unused")))
        await service.scan_hotel_batch(1)
        self.assertEqual(scraper.detail_calls, 1)
        self.assertEqual(len(notifier.rows), 1)
        self.assertEqual(db.progress()["notifications_sent"], 1)
        db.upsert_discovery(observation)
        await service._verify_candidate(observation)
        await service.deliver_pending()
        self.assertEqual(scraper.detail_calls, 1)
        self.assertEqual(len(notifier.rows), 1)

    async def test_no_topic_keeps_notification_pending(self):
        observation, = parse_hotel_coupon_page(HOTEL_PAGE, HOTEL)
        db = Database(":memory:")
        self.addCleanup(db.close)
        db.upsert_hotel(HOTEL, "test")
        notifier = FakeNotifier(sent=False)
        service = MonitorService(
            db, FakeScraper([observation]), notifier, settings(Path("unused"))
        )
        await service.scan_hotel_batch(1)
        await service.deliver_pending()
        row = db.db.execute("SELECT status FROM notifications").fetchone()
        self.assertEqual(row["status"], "pending")
        self.assertEqual(len(notifier.rows), 1)

    async def test_mismatched_amounts_are_not_notified_even_if_both_qualify(self):
        observation, = parse_hotel_coupon_page(HOTEL_PAGE, HOTEL)
        db = Database(":memory:")
        self.addCleanup(db.close)
        db.upsert_hotel(HOTEL, "test")
        notifier = FakeNotifier()

        for change in ({"amount_yen": 4000}, {"minimum_amount_yen": 8000}):
            with self.subTest(change=change):
                changed = replace(observation, coupon=replace(observation.coupon, **change))
                service = MonitorService(
                    db, FakeScraper([changed]), notifier, settings(Path("unused"))
                )
                await service.scan_hotel_batch(1)

        self.assertEqual(notifier.rows, [])
        self.assertIsNone(db.db.execute("SELECT status FROM notifications").fetchone())

    async def test_pending_notification_waits_until_changed_amount_is_reverified(self):
        observation, = parse_hotel_coupon_page(HOTEL_PAGE, HOTEL)
        db = Database(":memory:")
        self.addCleanup(db.close)
        config = replace(settings(Path("unused")), topic="test")
        scraper, notifier = FakeScraper([observation]), FakeNotifier()
        service = MonitorService(db, scraper, notifier, config)
        db.upsert_discovery(observation)
        await service._verify_candidate(observation)

        changed = replace(observation, coupon=replace(observation.coupon, amount_yen=4000))
        db.upsert_discovery(changed)
        await service.deliver_pending()
        self.assertEqual(notifier.rows, [])

        await service.scan_new_arrivals()
        self.assertEqual(len(notifier.rows), 1)
        self.assertEqual(notifier.rows[0]["amount_yen"], 5000)


class RealPriceRuleTest(IsolatedAsyncioTestCase):
    def priced_service(self, hotel_price: int | None, observation=None):
        observation = observation or parse_hotel_coupon_page(HOTEL_PAGE, HOTEL)[0]
        db = Database(":memory:")
        self.addCleanup(db.close)
        db.upsert_hotel(HOTEL, "test")
        if hotel_price is not None:
            db.replace_hotel_prices([(HOTEL.hotel_id, hotel_price, "2026-11-11T00:00:00+00:00")])
        config = replace(settings(Path("unused")), topic="test", price_database_url="postgresql://unused")
        notifier = FakeNotifier()
        return MonitorService(db, FakeScraper([observation]), notifier, config), notifier

    async def test_coupon_worth_enough_of_real_price_is_notified_with_reference(self):
        service, notifier = self.priced_service(10000)
        await service.scan_hotel_batch(1)
        self.assertEqual(len(notifier.rows), 1)
        self.assertEqual(notifier.rows[0]["reference_price"], 10000)
        self.assertEqual(notifier.rows[0]["reference_hotel"], HOTEL.name)

    async def test_coupon_small_against_real_price_is_not_notified(self):
        # 5,000 off a 30,000 stay is 17%, below the 30% default even though 5,000/6,000 passes.
        service, notifier = self.priced_service(30000)
        await service.scan_hotel_batch(1)
        self.assertEqual(notifier.rows, [])

    async def test_minimum_spend_is_used_when_higher_than_hotel_price(self):
        # Hotel price 4,000 but the coupon needs 6,000 spend: 5,000/6,000 = 83%.
        service, notifier = self.priced_service(4000)
        await service.scan_hotel_batch(1)
        self.assertEqual(notifier.rows[0]["reference_price"], 6000)

    async def test_unknown_hotel_price_holds_the_coupon(self):
        service, notifier = self.priced_service(None)
        await service.scan_hotel_batch(1)
        self.assertEqual(notifier.rows, [])

    async def test_dummy_titles_are_never_notified(self):
        observation = parse_hotel_coupon_page(HOTEL_PAGE, HOTEL)[0]
        dummy = replace(observation, coupon=replace(observation.coupon, title="ダミー"))
        service, notifier = self.priced_service(10000, dummy)
        await service.scan_hotel_batch(1)
        self.assertEqual(notifier.rows, [])

    def test_price_rows_add_new_hotels_and_replace_prices(self):
        db = Database(":memory:")
        self.addCleanup(db.close)
        db.upsert_hotel(HOTEL, "test")
        result = apply_price_rows(db, [
            (HOTEL.hotel_id, HOTEL.name, HOTEL.url, None, None, 12000, "2026-11-11T00:00:00+00:00"),
            ("399999", "新しい宿", "https://www.jalan.net/yad399999/", "東京都", None, None, None),
        ])
        self.assertEqual(result, {"hotels_added": 1, "hotels_priced": 1})
        self.assertEqual(db.hotel_price(HOTEL.hotel_id), 12000)
        self.assertIsNone(db.hotel_price("399999"))
        self.assertEqual(len(db.hotel_ids()), 2)
