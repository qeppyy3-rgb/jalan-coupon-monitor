"""Read-only sync from jalan-price-watcher's Postgres.

Pulls each active hotel's latest lowest price (1 room, 1 night, 2 adults) so
coupons can be judged against what a stay really costs, and adds hotels the
price watcher discovered since the last import.
"""
from __future__ import annotations

import logging

from app.database import Database
from app.domain import Hotel

logger = logging.getLogger(__name__)

QUERY = """
SELECT h.hotel_id, h.name, h.hotel_url, h.prefecture, h.area, p.min_price, p.checked_at
FROM hotels h
LEFT JOIN LATERAL (
    SELECT min_price, checked_at FROM hotel_price_history
    WHERE hotel_id = h.hotel_id ORDER BY checked_at DESC LIMIT 1
) p ON true
WHERE h.active
"""


def fetch_price_rows(database_url: str) -> list[tuple]:
    import psycopg

    url = database_url.replace("postgresql+psycopg://", "postgresql://", 1)
    with psycopg.connect(url, connect_timeout=10) as conn:
        conn.read_only = True
        with conn.cursor() as cursor:
            cursor.execute(QUERY)
            return cursor.fetchall()


def apply_price_rows(db: Database, rows: list[tuple]) -> dict[str, int]:
    known = db.hotel_ids()
    added = 0
    prices = []
    for hotel_id, name, url, prefecture, area, min_price, checked_at in rows:
        hotel_id = str(hotel_id)
        if hotel_id not in known:
            db.upsert_hotel(Hotel(hotel_id, name, url, prefecture, area), "price-monitor")
            added += 1
        if min_price is not None and min_price > 0:
            stamp = checked_at.isoformat(timespec="seconds") if hasattr(checked_at, "isoformat") else str(checked_at)
            prices.append((hotel_id, int(min_price), stamp))
    priced = db.replace_hotel_prices(prices)
    return {"hotels_added": added, "hotels_priced": priced}


def sync_prices(db: Database, database_url: str) -> dict[str, int]:
    result = apply_price_rows(db, fetch_price_rows(database_url))
    logger.info("料金監視から同期: 新規宿%d件, 最安値%d件", result["hotels_added"], result["hotels_priced"])
    return result
