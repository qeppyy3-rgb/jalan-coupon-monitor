from __future__ import annotations

import logging
import sqlite3

import httpx

from app.config import Settings

logger = logging.getLogger(__name__)


def render_notification(row: sqlite3.Row) -> tuple[str, str]:
    rate = float(row["discount_rate"])
    hotel_names = row["hotel_names"] or "対象宿は詳細ページで確認"
    if int(row["hotel_count"] or 0) > 3:
        names = hotel_names.split(" / ")
        hotel_names = " / ".join(names[:3]) + f" ほか{len(names) - 3}宿"
    reference = row["reference_price"] if "reference_price" in row.keys() else None
    if reference:
        real_rate = int(row["amount_yen"]) / int(reference)
        title = f"【高還元候補】{row['amount_yen']:,}円引き（実質{real_rate:.0%}）"
        price_line = (
            f"実質還元率 {real_rate:.1%}（基準 {int(reference):,}円 = "
            f"{row['reference_hotel'] or '宿'}の最安値・1室1泊大人2名、最低利用額の方が高ければそちら）"
        )
    else:
        title = f"【高還元候補】{row['amount_yen']:,}円引き（{rate:.0%}）"
        price_line = None
    body = "\n".join(
        line for line in (
            hotel_names,
            row["title"],
            price_line,
            f"割引額 {row['amount_yen']:,}円 / 最低利用額 {row['minimum_amount_yen']:,}円 / 還元率 {rate:.1%}",
            f"予約期間 {row['reservation_period'] or '詳細ページで確認'}",
            f"宿泊対象 {row['stay_period'] or '詳細ページで確認'}",
            f"COU ID {row['coupon_id']}",
            row["detail_url"],
        ) if line
    )
    return title, body


class NtfyNotifier:
    def __init__(self, settings: Settings, transport: httpx.AsyncBaseTransport | None = None):
        self.settings = settings
        self.transport = transport

    async def send(self, row: sqlite3.Row) -> bool:
        title, body = render_notification(row)
        logger.warning("%s\n%s", title, body)
        if not self.settings.topic:
            return False
        headers = {"Authorization": f"Bearer {self.settings.token}"} if self.settings.token else {}
        payload = {
            "topic": self.settings.topic,
            "title": title,
            "message": body,
            "priority": 4,
            "tags": ["hotel", "money_with_wings"],
            "click": row["detail_url"],
        }
        async with httpx.AsyncClient(timeout=20, transport=self.transport) as client:
            response = await client.post(f"{self.settings.server_url}/", json=payload, headers=headers)
            response.raise_for_status()
        return True
