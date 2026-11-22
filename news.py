"""Economic-calendar / news awareness — free, no key.

The Forex Factory calendar is the primary source. When it is unavailable, recent
macro-release headlines from FXStreet and InvestingLive provide a fallback.
"""
from __future__ import annotations

import email.utils
import html
import logging
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

import requests

_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
_RSS_URLS = (
    "https://xml.fxstreet.com/news/forex-news/index.xml",
    "https://investinglive.com/rss/",
)
_TIMEOUT = (3.05, 5)
_RETRIES = 2
_CACHE_TTL = 300
_BREAKING_TTL = 30 * 60
_HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; SignalBot/1.0)"}
_logger = logging.getLogger(__name__)
_cache = {"ts": 0.0, "data": []}

# currencies that move each instrument
_CCY = {"EURUSD": ["EUR", "USD"], "GBPUSD": ["GBP", "USD"], "AUDUSD": ["AUD", "USD"],
        "NZDUSD": ["NZD", "USD"], "USDCAD": ["USD", "CAD"], "USDJPY": ["USD", "JPY"],
        "GBPJPY": ["GBP", "JPY"], "EURJPY": ["EUR", "JPY"], "XAUUSD": ["USD"],
        "DXY": ["USD"], "NAS100": ["USD"], "SPX500": ["USD"]}

_CPI_CURRENCIES = (
    (re.compile(r"\b(?:U\.?S\.?|United States|American)\b", re.I), "USD"),
    (re.compile(r"\b(?:U\.?K\.?|United Kingdom|British)\b", re.I), "GBP"),
    (re.compile(r"\b(?:Euro ?zone|Euro ?area|European)\b", re.I), "EUR"),
    (re.compile(r"\b(?:Japan|Japanese)\b", re.I), "JPY"),
    (re.compile(r"\b(?:Canada|Canadian)\b", re.I), "CAD"),
    (re.compile(r"\b(?:Australia|Australian)\b", re.I), "AUD"),
    (re.compile(r"\b(?:New Zealand)\b", re.I), "NZD"),
)


def _retry_delay(value: str | None, attempt: int) -> float:
    try:
        delay = float(value)
    except (TypeError, ValueError):
        try:
            retry_at = email.utils.parsedate_to_datetime(value)
            delay = (retry_at - datetime.now(timezone.utc)).total_seconds()
        except (TypeError, ValueError, OverflowError):
            delay = 0.5 * (2 ** attempt)
    return min(max(delay, 0.0), 5.0)


def _ts(value: str):
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (AttributeError, TypeError, ValueError):
        return None


def _primary_calendar() -> list[dict] | None:
    """Fetch the primary calendar, retrying transient failures before fallback."""
    for attempt in range(_RETRIES + 1):
        try:
            response = requests.get(_URL, headers=_HEADERS, timeout=_TIMEOUT)
            if response.status_code == 429 or 500 <= response.status_code < 600:
                if attempt < _RETRIES:
                    retry_after = response.headers.get("Retry-After")
                    time.sleep(_retry_delay(retry_after, attempt))
                    continue
                _logger.warning("Forex Factory calendar failed after retries: HTTP %s",
                                response.status_code)
                return None

            response.raise_for_status()
            data = response.json()
            if isinstance(data, list):
                return data
            _logger.warning("Forex Factory calendar returned an unexpected JSON shape")
            return None
        except requests.RequestException as exc:
            if attempt < _RETRIES:
                time.sleep(min(0.5 * (2 ** attempt), 2.0))
                continue
            _logger.warning("Forex Factory calendar request failed after retries: %s", exc)
        except ValueError as exc:
            if attempt < _RETRIES:
                time.sleep(min(0.5 * (2 ** attempt), 2.0))
                continue
            _logger.warning("Forex Factory calendar returned invalid JSON: %s", exc)
    return None


def _element_text(element: ET.Element, name: str) -> str:
    for child in element.iter():
        if child.tag.rsplit("}", 1)[-1].lower() == name:
            return "".join(child.itertext()).strip()
    return ""


def _published_ts(element: ET.Element):
    for field in ("pubdate", "published", "updated", "date"):
        value = _element_text(element, field)
        if not value:
            continue
        parsed = _ts(value)
        if parsed is not None:
            return parsed
        try:
            return email.utils.parsedate_to_datetime(value).timestamp()
        except (TypeError, ValueError, OverflowError):
            continue
    return None


def _macro_currency(text: str):
    """Return the currency for a supported macro-release headline, if any."""
    if re.search(r"\b(?:NFP|non[- ]farm payrolls?|nonfarm payrolls?|jobs report)\b",
                 text, re.I):
        return "USD"
    if re.search(r"\b(?:FOMC|Federal Reserve|Fed rate decision)\b", text, re.I):
        return "USD"
    if re.search(r"\b(?:ECB|European Central Bank)\b", text, re.I):
        return "EUR"
    if re.search(r"\b(?:BoE|Bank of England)\b", text, re.I):
        return "GBP"
    if re.search(r"\b(?:BoJ|Bank of Japan)\b", text, re.I):
        return "JPY"
    if re.search(r"\b(?:CPI|consumer price index)\b", text, re.I):
        for country_pattern, currency in _CPI_CURRENCIES:
            if country_pattern.search(text):
                return currency
    return None


def _rss_fallback() -> list[dict] | None:
    """Collect recent supported macro releases; None means both feeds failed."""
    now = time.time()
    events = []
    successful_feeds = 0
    for url in _RSS_URLS:
        try:
            response = requests.get(url, headers=_HEADERS, timeout=_TIMEOUT)
            response.raise_for_status()
            root = ET.fromstring(response.content)
        except (requests.RequestException, ET.ParseError) as exc:
            _logger.warning("Macro RSS feed unavailable (%s): %s", url, exc)
            continue

        successful_feeds += 1
        for item in root.iter():
            tag = item.tag
            if not isinstance(tag, str):
                continue
            local_name = tag.split("}", 1)[-1] if tag.startswith("{") else tag
            if local_name.lower() not in ("item", "entry"):
                continue
            title = _element_text(item, "title")
            description = _element_text(item, "description") or _element_text(item, "summary")
            searchable = html.unescape(f"{title} {description}")
            currency = _macro_currency(searchable)
            published = _published_ts(item)
            if (not currency or published is None
                    or published < now - _BREAKING_TTL
                    or published > now + 30 * 60):
                continue
            clean_title = re.sub(r"<[^>]+>", " ", html.unescape(title)).strip()
            events.append({
                "date": datetime.fromtimestamp(published).astimezone().isoformat(),
                "country": currency,
                "impact": "High",
                "title": f"Breaking release: {clean_title or 'Macro release'}",
                "source": "rss",
            })

    if not successful_feeds:
        return None
    deduplicated = {}
    for event in events:
        key = (event["country"], event["title"].casefold())
        deduplicated[key] = event
    return list(deduplicated.values())


def _fetch() -> list[dict]:
    now = time.time()
    if now - _cache["ts"] < _CACHE_TTL:
        return _cache["data"]

    calendar = _primary_calendar()
    if calendar is not None:
        _cache.update(ts=now, data=calendar)
        return calendar

    rss_events = _rss_fallback()
    if rss_events is not None:
        stale_calendar = [e for e in _cache["data"] if e.get("source") != "rss"]
        data = stale_calendar + rss_events
        _cache.update(ts=now, data=data)
        return data

    return _cache["data"]


def upcoming_high(within_hours: float = 24, currencies=None) -> list[tuple]:
    """[(ts, currency, title)] high-impact events in the window, soonest first."""
    now = time.time()
    out = []
    for event in _fetch():
        if (event.get("impact") or "").lower() != "high":
            continue
        ts = _ts(event.get("date", ""))
        if ts is None:
            continue
        if event.get("source") == "rss":
            if ts < now - _BREAKING_TTL or ts > now + within_hours * 3600:
                continue
        elif ts < now or ts > now + within_hours * 3600:
            continue
        cur = event.get("country") or event.get("currency") or "?"
        cur = str(cur).upper()
        if currencies and cur not in currencies:
            continue
        out.append((ts, cur, event.get("title", "")))
    return sorted(out)


def news_soon(instrument: str, minutes: float = 60):
    """Next high-impact event for this instrument's currencies within `minutes`."""
    cur = set(_CCY.get(instrument, ["USD"]))
    events = upcoming_high(within_hours=minutes / 60.0, currencies=cur)
    return events[0] if events else None


def context_line(instrument: str, minutes: float = 180) -> str:
    """Return a news warning for an instrument, or '' if nothing is soon."""
    event = news_soon(instrument, minutes)
    if not event:
        return ""
    ts, currency, title = event
    if title.startswith("Breaking release:"):
        return f"⚠️ *VOLATILITY WARNING* — high-impact {currency} {title.lower()}"
    mins = int((ts - time.time()) / 60)
    if mins <= 30:
        return (f"⚠️ *VOLATILITY WARNING* — high-impact {currency} event in "
                f"{max(mins, 0)}m: {title}")
    return f"⚠️ high-impact {currency} news in {mins}m: {title}"


def news_message() -> str:
    events = upcoming_high(within_hours=48)
    if not events:
        return "📅 No high-impact news in the next 48h (or calendar unavailable)."
    lines = ["📅 *High-impact news — next 48h*"]
    for ts, currency, title in events[:18]:
        when = datetime.fromtimestamp(ts).strftime("%a %H:%M")
        lines.append(f"  🔴 {when}  {currency}  —  {title}")
    return "\n".join(lines)
