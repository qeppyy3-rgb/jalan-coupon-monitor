from __future__ import annotations

import re
from urllib.parse import parse_qs, urljoin, urlparse

from lxml import html

from app.domain import (
    MINIMUM_AMOUNT,
    MINIMUM_NONE,
    MINIMUM_UNKNOWN,
    Coupon,
    Hotel,
    Observation,
)

BASE_URL = "https://www.jalan.net"
NEW_ARRIVALS_URL = f"{BASE_URL}/jalancponsum/zenkoku/"
COUPON_ID_RE = re.compile(r"COU\d+")
YEN_RE = re.compile(r"([0-9][0-9,]*)\s*円")
PROMOTION_RE = re.compile(
    r"doPromotionDtl\(\s*['\"](COU\d+)['\"]\s*,\s*['\"](\d+)['\"]"
)
CAMPAIGN_LINK_RE = re.compile(r"(?:discountCouponCampaignId=|/discountCoupon/)(CAM\d+)\b")
GET_COUPON_RE = re.compile(r"doGetCoupon\(\s*['\"](COU\d+)['\"]")


class ParseError(ValueError):
    pass


def decode_page(content: str | bytes) -> str:
    if isinstance(content, str):
        return content
    # Windows-31J covers the extensions used on pages declaring Shift_JIS.
    for encoding in ("utf-8", "cp932"):
        try:
            return content.decode(encoding)
        except UnicodeDecodeError:
            continue
    return content.decode("cp932", errors="replace")


def parse_hotel_coupon_page(
    content: str | bytes, hotel: Hotel, campaigns: list[Coupon] | None = None,
) -> list[Observation]:
    root = html.fromstring(decode_page(content))
    cards = root.xpath(
        "//ul[contains(concat(' ', normalize-space(@class), ' '), "
        "' cassetteList-list ')]/li[contains(concat(' ', normalize-space(@class), ' '), ' item ')]"
    )
    if not cards:
        page_text = _element_text(root)
        if (
            "現在発行中のクーポン一覧（0件）" in page_text
            or "現在発行中のクーポンはありません" in page_text
            or "現在発行中のクーポンはございません" in page_text
        ):
            return []
        raise ParseError(f"宿別クーポン一覧を解析できません: {hotel.hotel_id}")

    observations: list[Observation] = []
    for card in cards:
        parsed = _parse_card(
            card, hotel=hotel, source_url=hotel.url.rstrip("/") + "/coupon/",
            allow_campaign=campaigns is not None,
        )
        if parsed is not None:
            if campaigns is not None and parsed.coupon.coupon_id.startswith("CAM"):
                campaigns.append(parsed.coupon)
            else:
                observations.append(parsed)
    if not observations and not campaigns:
        raise ParseError(f"COU ID付きクーポンを解析できません: {hotel.hotel_id}")
    return _dedupe(observations)


def parse_new_arrivals_page(content: str | bytes, source_url: str = NEW_ARRIVALS_URL) -> list[Observation]:
    root = html.fromstring(decode_page(content))
    cards = root.xpath(
        "//ul[contains(concat(' ', normalize-space(@class), ' '), "
        "' cassetteList-list ')]/li[contains(concat(' ', normalize-space(@class), ' '), ' item ')]"
    )
    if not cards:
        raise ParseError("新着クーポン一覧を解析できません")

    observations = []
    for card in cards:
        parsed = _parse_card(card, hotel=None, source_url=source_url)
        if parsed is not None:
            observations.append(parsed)
    if not observations:
        raise ParseError("新着一覧にCOU ID付きクーポンがありません")
    return _dedupe(observations)


def parse_coupon_detail(content: str | bytes, source_url: str) -> Coupon:
    root = html.fromstring(decode_page(content))
    fields = _table_fields(root, "//table[contains(@class, 'couponAreaMainInfo__table')]")
    coupon_id = fields.get("クーポンID")
    if not coupon_id or not COUPON_ID_RE.fullmatch(coupon_id):
        raise ParseError("詳細ページのクーポンIDを確認できません")

    title = _text(root, "//*[contains(@class, 'js-couponTitle')]") or _text(root, "//title")
    amount = _yen(_text(root, "//*[contains(@class, 'js-discountNum')]"))
    if amount is None:
        amount = _number(
            _text(root, "//*[contains(@class, 'couponArea-main-banner-price-discount-num')]")
        )
    if amount is None:
        raise ParseError(f"詳細ページの割引額を確認できません: {coupon_id}")

    minimum_kind, minimum = parse_minimum(fields.get("利用条件", ""))
    stay_period = _meaningful_period(fields.get("宿泊対象期間")) or _stay_period_from_links(root)
    return Coupon(
        coupon_id=coupon_id,
        title=title or coupon_id,
        amount_yen=amount,
        minimum_amount_yen=minimum,
        minimum_kind=minimum_kind,
        distribution_period=fields.get("配布期間"),
        reservation_period=fields.get("予約期間"),
        stay_period=stay_period,
        detail_url=source_url,
        source_url=source_url,
        detail_verified=True,
    )


def parse_minimum(text: str) -> tuple[str, int | None]:
    normalized = re.sub(r"\s+", "", text)
    amount = _yen(normalized)
    if amount is not None and "以上" in normalized:
        return MINIMUM_AMOUNT, amount
    explicit_none = (
        "制限なし",
        "条件なし",
        "予約金額指定なし",
        "予約金額の指定なし",
        "最低予約金額なし",
    )
    if any(label in normalized for label in explicit_none):
        return MINIMUM_NONE, None
    return MINIMUM_UNKNOWN, None


def _parse_card(
    card, *, hotel: Hotel | None, source_url: str, allow_campaign: bool = False,
) -> Observation | None:
    fields: dict[str, str] = {}
    for term in card.xpath(".//dl[contains(@class, 'item-detail')]/dt"):
        value = term.getnext()
        if value is not None and value.tag == "dd":
            fields[_element_text(term)] = _element_text(value)

    handler = " ".join(
        card.xpath(".//a/@href | .//a/@onclick")
    )
    coupon_id, hotel_id, detail_url = _coupon_identity(handler)
    if not coupon_id and allow_campaign and (campaign := CAMPAIGN_LINK_RE.search(handler)):
        coupon_id = campaign[1]
        detail_url = f"{BASE_URL}/discountCoupon/{coupon_id}/"
    if not coupon_id or not detail_url:
        return None

    title = _text(card, ".//*[self::h2 or self::h3][contains(@class, 'item-title')]")
    amount = _yen(fields.get("クーポン額", ""))
    if amount is None:
        amount = _number(_text(card, ".//*[contains(@class, 'item-designPrice')]"))
    if amount is None:
        return None

    minimum_kind, minimum = parse_minimum(fields.get("予約金額", ""))
    card_hotel = hotel
    if card_hotel is None and hotel_id:
        name = fields.get("対象宿") or f"宿 {hotel_id}"
        card_hotel = Hotel(
            hotel_id=hotel_id,
            name=name,
            url=f"{BASE_URL}/yad{hotel_id}/",
            area=fields.get("エリア") or None,
        )

    stay_period = _meaningful_period(fields.get("宿泊対象期間")) or _stay_period_from_links(card)
    coupon = Coupon(
        coupon_id=coupon_id,
        title=title or coupon_id,
        amount_yen=amount,
        minimum_amount_yen=minimum,
        minimum_kind=minimum_kind,
        distribution_period=fields.get("配布期間"),
        reservation_period=fields.get("予約期間"),
        stay_period=stay_period,
        detail_url=detail_url,
        source_url=source_url,
    )
    return Observation(coupon=coupon, hotel=card_hotel)


def parse_campaign_coupons(content: str | bytes, url: str) -> list[Coupon]:
    root = html.fromstring(decode_page(content))
    results = []
    for block in root.xpath(
        "//*[contains(concat(' ', normalize-space(@class), ' '), ' couponGettingPattern ')]"
    ):
        ids = set(GET_COUPON_RE.findall(" ".join(block.xpath(".//a/@href | .//a/@onclick"))))
        if len(ids) != 1:
            continue
        amount = _number(_text(block, ".//*[contains(@class, 'couponBoxBanner__discountNumber')]"))
        fields = _table_fields(block, ".//table", data_labels=True)
        for term in block.xpath(".//dt"):
            value = term.getnext()
            if value is not None and value.tag == "dd":
                fields.setdefault(_element_text(term), _element_text(value))
        condition = re.search(r"【予約金額】\s*([^【]+)", fields.get("利用条件", ""))
        kind, minimum = parse_minimum(condition[1] if condition else fields.get("予約金額", ""))
        if amount is None:
            continue
        coupon_id = ids.pop()
        results.append(Coupon(
            coupon_id=coupon_id, title=coupon_id, amount_yen=amount,
            minimum_amount_yen=minimum, minimum_kind=kind,
            distribution_period=fields.get("配布期間"), reservation_period=fields.get("予約期間"),
            stay_period=fields.get("宿泊対象期間"), detail_url=url, source_url=url,
            detail_verified=True,
        ))
    return results


def _coupon_identity(handler: str) -> tuple[str | None, str | None, str | None]:
    promotion = PROMOTION_RE.search(handler)
    if promotion:
        coupon_id, hotel_id = promotion.groups()
        return (
            coupon_id,
            hotel_id,
            f"{BASE_URL}/uw/uwp7800/uww7830.do?discountCouponId={coupon_id}&yadNo={hotel_id}",
        )
    for raw_url in re.findall(r"(?:https?:)?//[^\s'\"]+|/[^\s'\"]+", handler):
        url = urljoin(BASE_URL, raw_url.replace("&amp;", "&"))
        query = parse_qs(urlparse(url).query)
        coupon_id = (query.get("discountCouponId") or [None])[0]
        hotel_id = (query.get("yadNo") or [None])[0]
        if coupon_id and COUPON_ID_RE.fullmatch(coupon_id):
            return coupon_id, hotel_id, url
    return None, None, None


def _stay_period_from_links(element) -> str | None:
    for href in element.xpath(".//a[contains(@href, 'stayStartDay')]/@href"):
        query = parse_qs(urlparse(href.replace("&amp;", "&")).query)
        start = (query.get("stayStartDay") or [None])[0]
        end = (query.get("stayEndDay") or [None])[0]
        if start and end:
            return f"{start}〜{end}"
    return None


def _meaningful_period(value: str | None) -> str | None:
    if not value or value in {"カレンダーを見る", "カレンダーをみる"}:
        return None
    return value


def _table_fields(root, xpath: str, *, data_labels: bool = False) -> dict[str, str]:
    result: dict[str, str] = {}
    for row in root.xpath(xpath + "//tr"):
        heads = row.xpath("./th")
        values = row.xpath("./td")
        if data_labels and not heads:
            heads, values = values[:1], values[1:]
        if heads and values:
            result[re.sub(r"\s+", "", _element_text(heads[0]))] = _element_text(values[0])
    return result


def _yen(text: str) -> int | None:
    match = YEN_RE.search(text.replace("\xa0", " "))
    return int(match.group(1).replace(",", "")) if match else None


def _number(text: str) -> int | None:
    match = re.search(r"([0-9][0-9,]*)", text.replace("\xa0", " "))
    return int(match.group(1).replace(",", "")) if match else None


def _text(element, xpath: str) -> str:
    nodes = element.xpath(xpath)
    return _element_text(nodes[0]) if nodes else ""


def _element_text(element) -> str:
    return " ".join(" ".join(element.itertext()).split())


def _dedupe(observations: list[Observation]) -> list[Observation]:
    return list({(item.coupon.coupon_id, item.hotel.hotel_id if item.hotel else ""): item for item in observations}.values())
