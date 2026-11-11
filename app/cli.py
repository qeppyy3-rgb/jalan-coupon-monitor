from __future__ import annotations

import argparse
import asyncio
import fcntl
import json
import logging
import sqlite3
import sys
from contextlib import closing, contextmanager
from pathlib import Path

import httpx

from app.config import Settings
from app.database import Database, csv_rows
from app.http_client import RespectfulClient
from app.notifier import NtfyNotifier
from app.scraper import CouponScraper
from app.service import MonitorService


@contextmanager
def exclusive_run(db_path: Path):
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with db_path.with_suffix(".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("クーポン監視は既に起動中です") from exc
        yield


async def run_network_command(args, settings: Settings, db: Database) -> int:
    async with RespectfulClient(settings) as client:
        service = MonitorService(
            db=db,
            scraper=CouponScraper(client),
            notifier=NtfyNotifier(settings),
            settings=settings,
        )
        if args.command == "watch":
            await service.watch()
        elif args.command == "scan" and args.scope == "hotels":
            result = await service.scan_hotel_batch(args.limit)
            print(json.dumps(result, ensure_ascii=False, indent=2))
        elif args.command == "scan" and args.scope == "new":
            count = await service.scan_new_arrivals()
            print(f"新着一覧からCOU ID付き{count}件を保存しました")
    return 0


async def test_ntfy(settings: Settings) -> int:
    if not settings.topic:
        raise ValueError("COUPON_NTFY_TOPIC を設定してください")
    headers = {"Authorization": f"Bearer {settings.token}"} if settings.token else {}
    payload = {
        "topic": settings.topic,
        "title": "じゃらん全国クーポン監視",
        "message": "高還元型クーポン監視のテスト通知です。",
        "priority": 3,
    }
    async with httpx.AsyncClient(timeout=20) as client:
        response = await client.post(f"{settings.server_url}/", json=payload, headers=headers)
        response.raise_for_status()
    print("ntfyがテスト通知を受理しました")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="独立したじゃらん全国クーポン監視")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init-db")
    commands.add_parser("watch")
    scan = commands.add_parser("scan")
    scan.add_argument("scope", choices=("hotels", "new"))
    scan.add_argument("--limit", type=int)
    imported = commands.add_parser("import-hotels")
    imported.add_argument("file", nargs="?", default="-")
    commands.add_parser("status")
    commands.add_parser("campaigns", help="CAMを代替キーにした掲載を表示")
    commands.add_parser("test-ntfy")
    commands.add_parser("sync-prices", help="料金監視DBから宿と最安値を読み取り同期")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        settings = Settings.from_env()
        if args.command == "test-ntfy":
            return asyncio.run(test_ntfy(settings))
        if args.command == "campaigns":
            with closing(Database(settings.db_path, read_only=True)) as db:
                print(json.dumps(db.campaign_listings(), ensure_ascii=False, indent=2))
            return 0
        with exclusive_run(settings.db_path):
            db = Database(settings.db_path)
            try:
                if args.command == "init-db":
                    print(f"DBを初期化しました: {settings.db_path}")
                    return 0
                if args.command == "import-hotels":
                    if args.file == "-":
                        count = db.import_hotels(csv_rows(sys.stdin))
                    else:
                        with Path(args.file).open(encoding="utf-8-sig", newline="") as stream:
                            count = db.import_hotels(csv_rows(stream))
                    print(f"宿マスターへ{count}件を取り込みました")
                    return 0
                if args.command == "sync-prices":
                    if not settings.price_database_url:
                        raise ValueError("PRICE_DATABASE_URL を設定してください")
                    from app.price_sync import sync_prices
                    print(json.dumps(sync_prices(db, settings.price_database_url), ensure_ascii=False))
                    return 0
                if args.command == "status":
                    print(json.dumps(db.progress(), ensure_ascii=False, indent=2))
                    return 0
                return asyncio.run(run_network_command(args, settings, db))
            finally:
                db.close()
    except KeyboardInterrupt:
        return 130
    except (ValueError, RuntimeError, sqlite3.Error, httpx.HTTPError) as exc:
        logging.error("%s", exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
