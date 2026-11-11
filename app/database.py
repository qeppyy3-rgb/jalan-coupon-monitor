from __future__ import annotations

import csv
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

from app.domain import Coupon, CrawlTarget, Hotel, Observation


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;
CREATE TABLE IF NOT EXISTS hotels (
    hotel_id TEXT PRIMARY KEY, name TEXT NOT NULL, url TEXT NOT NULL,
    prefecture TEXT, area TEXT, source TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1, first_seen TEXT NOT NULL, last_seen TEXT NOT NULL,
    last_attempt_at TEXT, last_success_at TEXT, last_error TEXT
);
CREATE TABLE IF NOT EXISTS crawl_cycles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    status TEXT NOT NULL CHECK (status IN ('running', 'completed')),
    started_at TEXT NOT NULL, completed_at TEXT,
    total_hotels INTEGER NOT NULL, succeeded INTEGER NOT NULL DEFAULT 0,
    failed INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS cycle_hotels (
    cycle_id INTEGER NOT NULL REFERENCES crawl_cycles(id) ON DELETE CASCADE,
    hotel_id TEXT NOT NULL REFERENCES hotels(hotel_id) ON DELETE CASCADE,
    status TEXT NOT NULL CHECK (status IN ('pending', 'running', 'retry_wait', 'succeeded', 'failed')),
    attempts INTEGER NOT NULL DEFAULT 0, next_attempt_at TEXT, last_attempt_at TEXT,
    completed_at TEXT, last_error TEXT, PRIMARY KEY (cycle_id, hotel_id)
);
CREATE INDEX IF NOT EXISTS ix_cycle_queue ON cycle_hotels(cycle_id, status, next_attempt_at, hotel_id);
CREATE TABLE IF NOT EXISTS coupons (
    coupon_id TEXT PRIMARY KEY, title TEXT NOT NULL, amount_yen INTEGER NOT NULL,
    minimum_amount_yen INTEGER,
    minimum_kind TEXT NOT NULL CHECK (minimum_kind IN ('amount', 'none', 'unknown')),
    discount_rate REAL, distribution_period TEXT, reservation_period TEXT, stay_period TEXT,
    detail_url TEXT NOT NULL, source_url TEXT NOT NULL,
    detail_verified INTEGER NOT NULL DEFAULT 0, first_seen TEXT NOT NULL, last_seen TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS coupon_hotels (
    coupon_id TEXT NOT NULL REFERENCES coupons(coupon_id) ON DELETE CASCADE,
    hotel_id TEXT NOT NULL REFERENCES hotels(hotel_id) ON DELETE CASCADE,
    source TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1,
    first_seen TEXT NOT NULL, last_seen TEXT NOT NULL,
    PRIMARY KEY (coupon_id, hotel_id)
);
CREATE INDEX IF NOT EXISTS ix_coupon_hotels_hotel ON coupon_hotels(hotel_id, active);
CREATE TABLE IF NOT EXISTS notifications (
    coupon_id TEXT PRIMARY KEY REFERENCES coupons(coupon_id) ON DELETE CASCADE,
    status TEXT NOT NULL CHECK (status IN ('pending', 'sent', 'failed')),
    attempts INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, last_attempt_at TEXT,
    notified_at TEXT, next_attempt_at TEXT, last_error TEXT
);
CREATE TABLE IF NOT EXISTS hotel_prices (
    hotel_id TEXT PRIMARY KEY, min_price INTEGER NOT NULL,
    checked_at TEXT NOT NULL, synced_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS scan_state (name TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS unresolved_campaigns (
    hotel_id TEXT NOT NULL REFERENCES hotels(hotel_id),
    campaign_id TEXT NOT NULL, title TEXT NOT NULL, amount_yen INTEGER NOT NULL,
    detail_url TEXT NOT NULL, reason TEXT NOT NULL, checked_at TEXT NOT NULL,
    PRIMARY KEY (hotel_id, campaign_id, title, amount_yen)
);
"""


class Database:
    def __init__(self, path: Path | str, *, read_only: bool = False):
        self.path = str(path)
        if read_only:
            uri = Path(path).resolve().as_uri() + "?mode=ro"
            self.db = sqlite3.connect(uri, uri=True, timeout=30)
        else:
            if self.path != ":memory:":
                Path(self.path).parent.mkdir(parents=True, exist_ok=True)
            self.db = sqlite3.connect(self.path, timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA busy_timeout=30000")
        if not read_only:
            self.db.executescript(SCHEMA)
            self._migrate()

    def _migrate(self) -> None:
        columns = {row["name"] for row in self.db.execute("PRAGMA table_info(notifications)")}
        for name, kind in (("reference_price", "INTEGER"), ("reference_hotel", "TEXT")):
            if name not in columns:
                self.db.execute(f"ALTER TABLE notifications ADD COLUMN {name} {kind}")
        self.db.commit()

    def close(self) -> None:
        self.db.close()

    @contextmanager
    def transaction(self, *, immediate: bool = False) -> Iterator[sqlite3.Connection]:
        self.db.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
        try:
            yield self.db
        except Exception:
            self.db.rollback()
            raise
        else:
            self.db.commit()

    def recover_interrupted(self) -> int:
        with self.transaction(immediate=True) as db:
            result = db.execute(
                """UPDATE cycle_hotels SET status = 'retry_wait', next_attempt_at = ?,
                   last_error = COALESCE(last_error, 'interrupted before completion')
                   WHERE status = 'running'""",
                (now_iso(),),
            )
        return result.rowcount

    def upsert_hotel(self, hotel: Hotel, source: str) -> None:
        now = now_iso()
        with self.transaction() as db:
            db.execute(
                """INSERT INTO hotels
                   (hotel_id, name, url, prefecture, area, source, first_seen, last_seen)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT (hotel_id) DO UPDATE SET
                   name = CASE WHEN excluded.name LIKE '宿 %' THEN hotels.name ELSE excluded.name END,
                   url = excluded.url, prefecture = COALESCE(excluded.prefecture, hotels.prefecture),
                   area = COALESCE(excluded.area, hotels.area), active = 1, last_seen = excluded.last_seen""",
                (hotel.hotel_id, hotel.name, hotel.url, hotel.prefecture, hotel.area, source, now, now),
            )
            cycle = db.execute(
                "SELECT id FROM crawl_cycles WHERE status = 'running' ORDER BY id DESC LIMIT 1"
            ).fetchone()
            if cycle:
                inserted = db.execute(
                    "INSERT OR IGNORE INTO cycle_hotels (cycle_id, hotel_id, status) VALUES (?, ?, 'pending')",
                    (cycle["id"], hotel.hotel_id),
                ).rowcount
                if inserted:
                    db.execute(
                        "UPDATE crawl_cycles SET total_hotels = total_hotels + 1 WHERE id = ?",
                        (cycle["id"],),
                    )

    def import_hotels(self, rows: Iterable[dict[str, str]], source: str = "price-monitor") -> int:
        imported = 0
        for row in rows:
            hotel_id = (row.get("hotel_id") or row.get("yadNo") or row.get("yad_no") or "").strip()
            if not hotel_id.isdigit():
                continue
            self.upsert_hotel(
                Hotel(
                    hotel_id=hotel_id,
                    name=(row.get("name") or row.get("hotel_name") or f"宿 {hotel_id}").strip(),
                    url=(row.get("hotel_url") or row.get("url") or f"https://www.jalan.net/yad{hotel_id}/").strip(),
                    prefecture=(row.get("prefecture") or "").strip() or None,
                    area=(row.get("area") or "").strip() or None,
                ),
                source,
            )
            imported += 1
        return imported

    def ensure_cycle(self) -> int:
        row = self.db.execute(
            "SELECT id FROM crawl_cycles WHERE status = 'running' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if row:
            return int(row["id"])
        hotels = self.db.execute("SELECT hotel_id FROM hotels WHERE active = 1 ORDER BY hotel_id").fetchall()
        if not hotels:
            raise ValueError("宿マスターが空です。先に import-hotels を実行してください")
        with self.transaction(immediate=True) as db:
            cursor = db.execute(
                "INSERT INTO crawl_cycles (status, started_at, total_hotels) VALUES ('running', ?, ?)",
                (now_iso(), len(hotels)),
            )
            cycle_id = int(cursor.lastrowid)
            db.executemany(
                "INSERT INTO cycle_hotels (cycle_id, hotel_id, status) VALUES (?, ?, 'pending')",
                ((cycle_id, item["hotel_id"]) for item in hotels),
            )
        return cycle_id

    def claim_next(self, cycle_id: int) -> CrawlTarget | None:
        now = now_iso()
        with self.transaction(immediate=True) as db:
            row = db.execute(
                """SELECT ch.hotel_id, ch.attempts, h.name, h.url, h.prefecture, h.area
                   FROM cycle_hotels ch JOIN hotels h USING (hotel_id)
                   WHERE ch.cycle_id = ? AND ch.status IN ('pending', 'retry_wait')
                   AND (ch.next_attempt_at IS NULL OR ch.next_attempt_at <= ?)
                   ORDER BY CASE ch.status WHEN 'retry_wait' THEN 0 ELSE 1 END,
                   COALESCE(ch.next_attempt_at, ''), ch.hotel_id LIMIT 1""",
                (cycle_id, now),
            ).fetchone()
            if row is None:
                return None
            attempt = int(row["attempts"]) + 1
            db.execute(
                """UPDATE cycle_hotels SET status = 'running', attempts = ?,
                   last_attempt_at = ?, last_error = NULL WHERE cycle_id = ? AND hotel_id = ?""",
                (attempt, now, cycle_id, row["hotel_id"]),
            )
            db.execute("UPDATE hotels SET last_attempt_at = ? WHERE hotel_id = ?", (now, row["hotel_id"]))
        return CrawlTarget(
            cycle_id=cycle_id,
            hotel=Hotel(row["hotel_id"], row["name"], row["url"], row["prefecture"], row["area"]),
            attempt=attempt,
        )

    def mark_hotel_success(
        self, target: CrawlTarget, observations: list[Observation],
        unresolved: Iterable[tuple[Coupon, str]] = (),
    ) -> None:
        now = now_iso()
        with self.transaction(immediate=True) as db:
            db.execute("UPDATE coupon_hotels SET active = 0 WHERE hotel_id = ?", (target.hotel.hotel_id,))
            db.execute("DELETE FROM unresolved_campaigns WHERE hotel_id = ?", (target.hotel.hotel_id,))
            db.executemany(
                "INSERT OR REPLACE INTO unresolved_campaigns VALUES (?, ?, ?, ?, ?, ?, ?)",
                ((target.hotel.hotel_id, item.coupon_id, item.title, item.amount_yen,
                  item.detail_url, reason[:1000], now) for item, reason in unresolved),
            )
            for observation in observations:
                self._upsert_observation(db, observation, source="hotel", seen_at=now)
            db.execute(
                """UPDATE cycle_hotels SET status = 'succeeded', completed_at = ?,
                   next_attempt_at = NULL, last_error = NULL WHERE cycle_id = ? AND hotel_id = ?""",
                (now, target.cycle_id, target.hotel.hotel_id),
            )
            db.execute(
                "UPDATE hotels SET last_success_at = ?, last_error = NULL WHERE hotel_id = ?",
                (now, target.hotel.hotel_id),
            )
            self._refresh_cycle(db, target.cycle_id)

    def mark_hotel_failure(
        self, target: CrawlTarget, error: str, *, max_attempts: int,
        retry_base_seconds: int, retry_after_seconds: int | None = None,
    ) -> str:
        now = datetime.now(UTC)
        exhausted = target.attempt >= max_attempts
        status = "failed" if exhausted else "retry_wait"
        delay = retry_after_seconds or retry_base_seconds * (2 ** max(target.attempt - 1, 0))
        next_attempt = None if exhausted else (now + timedelta(seconds=delay)).isoformat(timespec="seconds")
        with self.transaction(immediate=True) as db:
            db.execute(
                """UPDATE cycle_hotels SET status = ?, next_attempt_at = ?, completed_at = ?,
                   last_error = ? WHERE cycle_id = ? AND hotel_id = ?""",
                (status, next_attempt, now.isoformat(timespec="seconds") if exhausted else None,
                 error[:1000], target.cycle_id, target.hotel.hotel_id),
            )
            db.execute("UPDATE hotels SET last_error = ? WHERE hotel_id = ?", (error[:1000], target.hotel.hotel_id))
            self._refresh_cycle(db, target.cycle_id)
        return status

    def upsert_discovery(self, observation: Observation) -> None:
        if observation.hotel:
            self.upsert_hotel(observation.hotel, "new-arrivals")
        with self.transaction() as db:
            self._upsert_observation(db, observation, source="new-arrivals", seen_at=now_iso())

    def upsert_verified_coupon(self, coupon: Coupon) -> None:
        with self.transaction() as db:
            self._upsert_coupon(db, coupon, now_iso())

    def _upsert_observation(self, db: sqlite3.Connection, observation: Observation, *, source: str, seen_at: str) -> None:
        self._upsert_coupon(db, observation.coupon, seen_at)
        if observation.hotel:
            db.execute(
                """INSERT INTO coupon_hotels (coupon_id, hotel_id, source, first_seen, last_seen)
                   VALUES (?, ?, ?, ?, ?) ON CONFLICT (coupon_id, hotel_id) DO UPDATE SET
                   source = excluded.source, active = 1, last_seen = excluded.last_seen""",
                (observation.coupon.coupon_id, observation.hotel.hotel_id, source, seen_at, seen_at),
            )

    def _upsert_coupon(self, db: sqlite3.Connection, coupon: Coupon, seen_at: str) -> None:
        db.execute(
            """INSERT INTO coupons (
               coupon_id, title, amount_yen, minimum_amount_yen, minimum_kind, discount_rate,
               distribution_period, reservation_period, stay_period, detail_url, source_url,
               detail_verified, first_seen, last_seen) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT (coupon_id) DO UPDATE SET title = excluded.title,
               amount_yen = excluded.amount_yen, minimum_amount_yen = excluded.minimum_amount_yen,
               minimum_kind = excluded.minimum_kind, discount_rate = excluded.discount_rate,
               distribution_period = COALESCE(excluded.distribution_period, coupons.distribution_period),
               reservation_period = COALESCE(excluded.reservation_period, coupons.reservation_period),
               stay_period = COALESCE(excluded.stay_period, coupons.stay_period),
               detail_url = excluded.detail_url, source_url = excluded.source_url,
               detail_verified = CASE
                 WHEN coupons.amount_yen != excluded.amount_yen
                   OR coupons.minimum_kind != excluded.minimum_kind
                   OR COALESCE(coupons.minimum_amount_yen, -1) != COALESCE(excluded.minimum_amount_yen, -1)
                 THEN excluded.detail_verified ELSE MAX(coupons.detail_verified, excluded.detail_verified) END,
               last_seen = excluded.last_seen""",
            (coupon.coupon_id, coupon.title, coupon.amount_yen, coupon.minimum_amount_yen,
             coupon.minimum_kind, coupon.discount_rate, coupon.distribution_period,
             coupon.reservation_period, coupon.stay_period, coupon.detail_url, coupon.source_url,
             int(coupon.detail_verified), seen_at, seen_at),
        )

    def needs_notification(self, coupon_id: str) -> bool:
        row = self.db.execute("SELECT status FROM notifications WHERE coupon_id = ?", (coupon_id,)).fetchone()
        return row is None or row["status"] != "sent"

    def queue_notification(
        self, coupon_id: str, reference_price: int | None = None, reference_hotel: str | None = None,
    ) -> None:
        with self.transaction() as db:
            db.execute(
                """INSERT INTO notifications (coupon_id, status, created_at, reference_price, reference_hotel)
                   VALUES (?, 'pending', ?, ?, ?)
                   ON CONFLICT (coupon_id) DO UPDATE SET
                   reference_price = excluded.reference_price, reference_hotel = excluded.reference_hotel
                   WHERE notifications.status != 'sent'""",
                (coupon_id, now_iso(), reference_price, reference_hotel),
            )

    def hotel_price(self, hotel_id: str) -> int | None:
        row = self.db.execute("SELECT min_price FROM hotel_prices WHERE hotel_id = ?", (hotel_id,)).fetchone()
        return int(row["min_price"]) if row else None

    def hotel_ids(self) -> set[str]:
        return {row["hotel_id"] for row in self.db.execute("SELECT hotel_id FROM hotels")}

    def replace_hotel_prices(self, prices: Iterable[tuple[str, int, str]]) -> int:
        now = now_iso()
        rows = [(hotel_id, price, checked_at, now) for hotel_id, price, checked_at in prices]
        with self.transaction(immediate=True) as db:
            db.execute("DELETE FROM hotel_prices")
            db.executemany("INSERT INTO hotel_prices VALUES (?, ?, ?, ?)", rows)
        return len(rows)

    def pending_notifications(self) -> list[sqlite3.Row]:
        return self.db.execute(
            """SELECT c.*, n.status AS notification_status, n.attempts AS notification_attempts,
               n.reference_price, n.reference_hotel,
               GROUP_CONCAT(h.name, ' / ') AS hotel_names, COUNT(h.hotel_id) AS hotel_count
               FROM notifications n JOIN coupons c USING (coupon_id)
               LEFT JOIN coupon_hotels ch ON ch.coupon_id = c.coupon_id AND ch.active = 1
               LEFT JOIN hotels h ON h.hotel_id = ch.hotel_id
               WHERE n.status IN ('pending', 'failed')
               AND c.detail_verified = 1
               AND (n.next_attempt_at IS NULL OR n.next_attempt_at <= ?)
               GROUP BY c.coupon_id ORDER BY n.created_at""",
            (now_iso(),),
        ).fetchall()

    def mark_notification_sent(self, coupon_id: str) -> None:
        now = now_iso()
        with self.transaction() as db:
            db.execute(
                """UPDATE notifications SET status = 'sent', attempts = attempts + 1,
                   last_attempt_at = ?, notified_at = ?, next_attempt_at = NULL, last_error = NULL
                   WHERE coupon_id = ?""",
                (now, now, coupon_id),
            )

    def mark_notification_logged(self, coupon_id: str) -> None:
        with self.transaction() as db:
            db.execute(
                """UPDATE notifications SET attempts = attempts + 1, last_attempt_at = ?
                   WHERE coupon_id = ? AND status = 'pending'""",
                (now_iso(), coupon_id),
            )

    def mark_notification_failed(self, coupon_id: str, error: str, retry_seconds: int) -> None:
        now = datetime.now(UTC)
        with self.transaction() as db:
            db.execute(
                """UPDATE notifications SET status = 'failed', attempts = attempts + 1,
                   last_attempt_at = ?, next_attempt_at = ?, last_error = ? WHERE coupon_id = ?""",
                (now.isoformat(timespec="seconds"),
                 (now + timedelta(seconds=retry_seconds)).isoformat(timespec="seconds"),
                 error[:1000], coupon_id),
            )

    def set_scan_state(self, name: str, value: str) -> None:
        with self.transaction() as db:
            db.execute(
                "INSERT INTO scan_state (name, value) VALUES (?, ?) ON CONFLICT (name) DO UPDATE SET value = excluded.value",
                (name, value),
            )

    def get_scan_state(self, name: str) -> str | None:
        row = self.db.execute("SELECT value FROM scan_state WHERE name = ?", (name,)).fetchone()
        return row["value"] if row else None

    def campaign_listings(self) -> list[dict[str, object]]:
        rows = self.db.execute(
            """SELECT u.campaign_id, u.hotel_id, h.name AS hotel_name, u.title, u.amount_yen,
                      u.detail_url, u.reason, u.checked_at
                 FROM unresolved_campaigns u JOIN hotels h USING (hotel_id)
                ORDER BY u.checked_at DESC, u.campaign_id, u.hotel_id, u.title, u.amount_yen"""
        )
        return [dict(row) for row in rows]

    def progress(self, cycle_id: int | None = None) -> dict[str, object]:
        if cycle_id is None:
            row = self.db.execute("SELECT id FROM crawl_cycles ORDER BY id DESC LIMIT 1").fetchone()
            cycle_id = int(row["id"]) if row else None
        counts = {key: 0 for key in ("pending", "running", "retry_wait", "succeeded", "failed")}
        cycle = None
        if cycle_id is not None:
            cycle = self.db.execute("SELECT * FROM crawl_cycles WHERE id = ?", (cycle_id,)).fetchone()
            for row in self.db.execute(
                "SELECT status, COUNT(*) count FROM cycle_hotels WHERE cycle_id = ? GROUP BY status", (cycle_id,)
            ):
                counts[row["status"]] = row["count"]
        totals = self.db.execute(
            """SELECT (SELECT COUNT(*) FROM hotels WHERE active = 1) hotels,
               (SELECT COUNT(*) FROM coupons) coupons,
               (SELECT COUNT(*) FROM coupon_hotels) coupon_links,
               (SELECT COUNT(*) FROM unresolved_campaigns) unresolved_campaigns,
               (SELECT COUNT(*) FROM notifications WHERE status = 'sent') notified"""
        ).fetchone()
        return {"cycle": dict(cycle) if cycle else None, "cycle_counts": counts,
                "hotels": totals["hotels"], "coupons": totals["coupons"],
                "unresolved_campaigns": totals["unresolved_campaigns"],
                "coupon_hotel_links": totals["coupon_links"], "notifications_sent": totals["notified"]}

    @staticmethod
    def _refresh_cycle(db: sqlite3.Connection, cycle_id: int) -> None:
        counts = {row["status"]: row["count"] for row in db.execute(
            "SELECT status, COUNT(*) count FROM cycle_hotels WHERE cycle_id = ? GROUP BY status", (cycle_id,)
        )}
        succeeded, failed = counts.get("succeeded", 0), counts.get("failed", 0)
        unfinished = sum(counts.get(name, 0) for name in ("pending", "running", "retry_wait"))
        db.execute("UPDATE crawl_cycles SET succeeded = ?, failed = ? WHERE id = ?", (succeeded, failed, cycle_id))
        if unfinished == 0:
            db.execute(
                "UPDATE crawl_cycles SET status = 'completed', completed_at = ? WHERE id = ?",
                (now_iso(), cycle_id),
            )


def csv_rows(stream) -> Iterable[dict[str, str]]:
    return csv.DictReader(stream)
