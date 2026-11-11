from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path


def _bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    if value.lower() in {"1", "true", "yes", "on"}:
        return True
    if value.lower() in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{name} は true/false で指定してください")


@dataclass(frozen=True, slots=True)
class Settings:
    db_path: Path
    minimum_discount_yen: int
    minimum_discount_rate: float
    hotels_per_batch: int
    request_delay_seconds: float
    request_jitter_seconds: float
    http_timeout_seconds: float
    max_attempts: int
    retry_base_seconds: int
    batch_pause_seconds: int
    cycle_pause_seconds: int
    new_arrivals_enabled: bool
    new_arrivals_interval_seconds: int
    enforce_robots: bool
    user_agent: str
    topic: str
    server_url: str
    token: str = field(repr=False)
    # Optional read-only link to jalan-price-watcher's Postgres. When set, a
    # coupon must also be worth min_price_rate of the hotel's real lowest price.
    price_database_url: str = field(default="", repr=False)
    min_price_rate: float = 0.30
    price_sync_interval_seconds: int = 3600
    exclude_title_words: tuple[str, ...] = ("ダミー", "テスト", "test", "dummy")

    @classmethod
    def from_env(cls) -> Settings:
        settings = cls(
            db_path=Path(os.getenv("COUPON_DB_PATH", "data/coupons.sqlite3")),
            minimum_discount_yen=int(os.getenv("COUPON_MIN_DISCOUNT_YEN", "2000")),
            minimum_discount_rate=float(os.getenv("COUPON_MIN_DISCOUNT_RATE", "0.50")),
            hotels_per_batch=int(os.getenv("COUPON_HOTELS_PER_BATCH", "20")),
            request_delay_seconds=float(os.getenv("COUPON_REQUEST_DELAY_SECONDS", "3")),
            request_jitter_seconds=float(os.getenv("COUPON_REQUEST_JITTER_SECONDS", "2")),
            http_timeout_seconds=float(os.getenv("COUPON_HTTP_TIMEOUT_SECONDS", "30")),
            max_attempts=int(os.getenv("COUPON_MAX_ATTEMPTS", "3")),
            retry_base_seconds=int(os.getenv("COUPON_RETRY_BASE_SECONDS", "300")),
            batch_pause_seconds=int(os.getenv("COUPON_BATCH_PAUSE_SECONDS", "60")),
            cycle_pause_seconds=int(os.getenv("COUPON_CYCLE_PAUSE_SECONDS", "21600")),
            new_arrivals_enabled=_bool("COUPON_NEW_ARRIVALS_ENABLED", True),
            new_arrivals_interval_seconds=int(
                os.getenv("COUPON_NEW_ARRIVALS_INTERVAL_SECONDS", "1800")
            ),
            enforce_robots=_bool("COUPON_ENFORCE_ROBOTS", True),
            user_agent=os.getenv(
                "COUPON_USER_AGENT", "JalanCouponMonitor/1.0 (personal; low-rate)"
            ).strip(),
            topic=os.getenv("COUPON_NTFY_TOPIC", "").strip(),
            server_url=os.getenv("NTFY_SERVER_URL", "https://ntfy.sh").rstrip("/"),
            token=os.getenv("COUPON_NTFY_TOKEN", ""),
            price_database_url=os.getenv("PRICE_DATABASE_URL", "").strip(),
            min_price_rate=float(os.getenv("COUPON_MIN_PRICE_RATE", "0.30")),
            price_sync_interval_seconds=int(os.getenv("COUPON_PRICE_SYNC_INTERVAL_SECONDS", "3600")),
            exclude_title_words=tuple(
                word.strip() for word in os.getenv(
                    "COUPON_EXCLUDE_TITLE_WORDS", "ダミー,テスト,test,dummy"
                ).split(",") if word.strip()
            ),
        )
        if settings.minimum_discount_yen < 0:
            raise ValueError("COUPON_MIN_DISCOUNT_YEN は0以上で指定してください")
        if not 0 <= settings.minimum_discount_rate <= 1:
            raise ValueError("COUPON_MIN_DISCOUNT_RATE は0〜1で指定してください")
        positive = (
            settings.hotels_per_batch,
            settings.http_timeout_seconds,
            settings.max_attempts,
            settings.retry_base_seconds,
            settings.batch_pause_seconds,
            settings.cycle_pause_seconds,
            settings.new_arrivals_interval_seconds,
            settings.price_sync_interval_seconds,
        )
        if any(value <= 0 for value in positive):
            raise ValueError("件数・時間・再試行回数は1以上で指定してください")
        if not 0 <= settings.min_price_rate <= 1:
            raise ValueError("COUPON_MIN_PRICE_RATE は0〜1で指定してください")
        if min(settings.request_delay_seconds, settings.request_jitter_seconds) < 0:
            raise ValueError("アクセス間隔は0以上で指定してください")
        if not settings.user_agent:
            raise ValueError("COUPON_USER_AGENT は空にできません")
        if settings.topic and not re.fullmatch(r"[-_A-Za-z0-9]{1,64}", settings.topic):
            raise ValueError("COUPON_NTFY_TOPIC の形式が不正です")
        return settings
