from __future__ import annotations

import asyncio
import random
import time
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from urllib import robotparser
from urllib.parse import urlparse

import httpx

from app.config import Settings
from app.parsers import BASE_URL


class FetchError(RuntimeError):
    def __init__(self, message: str, *, retry_after_seconds: int | None = None):
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds


class AccessPolicyError(FetchError):
    pass


class RespectfulClient:
    def __init__(self, settings: Settings, transport: httpx.AsyncBaseTransport | None = None):
        self.settings = settings
        self.client = httpx.AsyncClient(
            timeout=settings.http_timeout_seconds,
            follow_redirects=False,
            headers={
                "User-Agent": settings.user_agent,
                "Accept-Language": "ja-JP,ja;q=0.9",
                "Accept": "text/html,application/xhtml+xml",
            },
            transport=transport,
        )
        self._last_request_at = 0.0
        self._robots: robotparser.RobotFileParser | None = None

    async def __aenter__(self) -> RespectfulClient:
        if self.settings.enforce_robots:
            await self._load_robots()
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.client.aclose()

    async def get(self, url: str) -> bytes:
        parsed = urlparse(url)
        if parsed.scheme != "https" or parsed.netloc != "www.jalan.net":
            raise AccessPolicyError(f"許可されていない取得先です: {url}")
        if self._robots and not self._robots.can_fetch(self.settings.user_agent, url):
            raise AccessPolicyError(f"robots.txt で許可されていないパスです: {parsed.path}")
        await self._throttle()
        try:
            response = await self.client.get(url)
        except httpx.RequestError as exc:
            raise FetchError(f"通信失敗: {type(exc).__name__}: {url}") from exc
        if response.status_code in {401, 403}:
            raise AccessPolicyError(f"アクセス拒否 HTTP {response.status_code}: {url}")
        if response.status_code == 429:
            retry_after = _retry_after(response.headers.get("Retry-After")) or 3600
            raise AccessPolicyError(
                f"過剰アクセス防止応答 HTTP 429: {url}", retry_after_seconds=retry_after
            )
        if response.status_code >= 500:
            raise FetchError(
                f"一時的なサーバーエラー HTTP {response.status_code}: {url}",
                retry_after_seconds=_retry_after(response.headers.get("Retry-After")),
            )
        if response.status_code >= 400:
            raise FetchError(f"HTTP {response.status_code}: {url}")
        if not response.headers.get("content-type", "").lower().startswith("text/html"):
            raise FetchError(f"HTML以外の応答です: {url}")
        return response.content

    async def _load_robots(self) -> None:
        robots_url = f"{BASE_URL}/robots.txt"
        try:
            response = await self.client.get(robots_url)
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise AccessPolicyError("robots.txtを確認できないため取得を停止します") from exc
        parser = robotparser.RobotFileParser(robots_url)
        parser.parse(response.text.splitlines())
        self._robots = parser
        self._last_request_at = time.monotonic()

    async def _throttle(self) -> None:
        delay = self.settings.request_delay_seconds + random.uniform(
            0, self.settings.request_jitter_seconds
        )
        remaining = self._last_request_at + delay - time.monotonic()
        if remaining > 0:
            await asyncio.sleep(remaining)
        self._last_request_at = time.monotonic()


def _retry_after(value: str | None) -> int | None:
    if not value:
        return None
    if value.isdigit():
        return max(1, int(value))
    try:
        seconds = int((parsedate_to_datetime(value) - datetime.now(UTC)).total_seconds())
    except (TypeError, ValueError, OverflowError):
        return None
    return max(1, seconds)
