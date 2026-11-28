"""FX narratives watcher — a free, read-the-chart → confirm → alert pipeline.

Separate from the crypto trading bot; it shares the same Telegram clients and
event loop (one login, no session conflict). Flow:

 1. A new post lands in the signal channel's "Narratives" topic with a chart.
 2. We read the instrument + bias from the caption (📈/📉 EU/GU/DXY/XAU) and send
    the chart image to Gemini (free tier) to read the drawn price zones off the
    axis — FVG / OB / highs / lows.
 3. We DM you the proposed zones with Confirm / Discard buttons; you can also
    just type corrections ("GU 1.2850 1.2870 OB").
 4. Confirmed zones are watched against live price (Yahoo Finance, free, no key).
    When price comes within FX_NEAR_PIPS of a zone, we alert — in the channel or
    by DM (FX_ALERT_TARGET).

Nothing here trades. It is an alerting layer only.
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import secrets
import time

import requests

import config
import news

# instrument shorthand (as used in the captions) -> canonical symbol
_SHORT = {"EU": "EURUSD", "EURUSD": "EURUSD", "GU": "GBPUSD", "GBPUSD": "GBPUSD",
          "DXY": "DXY", "XAU": "XAUUSD", "XAUUSD": "XAUUSD", "GOLD": "XAUUSD",
          "AU": "AUDUSD", "AUD": "AUDUSD", "AUDUSD": "AUDUSD",
          "UJ": "USDJPY", "USDJPY": "USDJPY", "GJ": "GBPJPY", "GBPJPY": "GBPJPY",
          "EJ": "EURJPY", "EURJPY": "EURJPY", "UC": "USDCAD", "USDCAD": "USDCAD",
          "NU": "NZDUSD", "NZDUSD": "NZDUSD", "NZD": "NZDUSD",
          "NAS": "NAS100", "NAS100": "NAS100", "US100": "NAS100",
          "SPX": "SPX500", "SP500": "SPX500", "US500": "SPX500"}
# Instruments the bot actually trades/watches (override with FX_INSTRUMENTS).
_INSTRUMENTS = [i.strip() for i in getattr(config, "FX_INSTRUMENTS",
               "EURUSD,GBPUSD,DXY,XAUUSD,AUDUSD").split(",") if i.strip()]


# Zones we actually TRADE are the entries (FVG/OB/demand/supply) — the boxes.
# Single-line reference levels (W/WL/highs/lows/liquidity) are targets, not
# entries, so they're watched for alerts but never traded.
_ENTRY_KEYS = ("FVG", "OB", "ORDER BLOCK", "DEMAND", "SUPPLY", "IMBALANCE", "BLOCK")


def is_entry_zone(label: str, low=None, high=None) -> bool:
    u = (label or "").upper()
    if any(k in u for k in _ENTRY_KEYS):
        return True
    # unlabelled but a real box (not a single line) counts as a tradeable zone
    if low is not None and high is not None and abs(float(high) - float(low)) > 1e-9 \
            and not any(x in u for x in ("W", "WL", "WH", "HIGH", "LOW", "BSL",
                                         "SSL", "PWH", "PWL", "PDH", "PDL", "EQ")):
        return True
    return False


# one pip, per instrument (for the "within N pips" test)
_PIP = {"EURUSD": 0.0001, "GBPUSD": 0.0001, "AUDUSD": 0.0001, "NZDUSD": 0.0001,
        "USDCAD": 0.0001, "USDJPY": 0.01, "GBPJPY": 0.01, "EURJPY": 0.01,
        "XAUUSD": 0.1, "DXY": 0.01, "NAS100": 1.0, "SPX500": 1.0}
# Yahoo Finance symbols (tried in order; first that returns a price wins)
_YSYM = {"EURUSD": ["EURUSD=X"], "GBPUSD": ["GBPUSD=X"], "AUDUSD": ["AUDUSD=X"],
         "NZDUSD": ["NZDUSD=X"], "USDCAD": ["USDCAD=X"], "USDJPY": ["USDJPY=X"],
         "GBPJPY": ["GBPJPY=X"], "EURJPY": ["EURJPY=X"],
         "XAUUSD": ["XAUUSD=X", "GC=F"], "DXY": ["DX-Y.NYB", "DX=F"],
         "NAS100": ["^NDX", "NQ=F"], "SPX500": ["^GSPC", "ES=F"]}

_pending: dict[str, dict] = {}          # proposal id -> {instrument, bias, zones}
_awaiting_edit: dict[int, str] = {}     # owner id -> proposal id being edited


# ── storage ───────────────────────────────────────────────────────────
def _load() -> list[dict]:
    try:
        with open(config.FX_ZONES_FILE) as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return []


def _save(zones: list[dict]) -> None:
    tmp = config.FX_ZONES_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(zones, f, indent=2)
    os.replace(tmp, config.FX_ZONES_FILE)


def _add_zones(instrument: str, bias: str, zones: list[dict]) -> int:
    """Replaces old zones for this instrument with the new narrative's targets."""
    cur = _load()
    # Drop previous zones for this instrument so only the latest narrative is watched
    cur = [z for z in cur if z.get("instrument") != instrument]
    n = 0
    p = price(instrument)
    for z in zones:
        lo, hi = sorted((float(z["low"]), float(z["high"])))
        # Only add zones that are actually ahead of price
        if not _is_valid_target(instrument, p, z, bias):
            continue
        cur.append({
            "id": secrets.token_hex(3),
            "instrument": instrument,
            "bias": bias,
            "label": str(z.get("label") or "AOI"),
            "low": lo,
            "high": hi,
            "near_notified": False,
            "created": time.time(),
        })
        n += 1
    _save(cur)
    return n


# ── caption parsing ───────────────────────────────────────────────────
def _instrument_of(caption: str):
    """(symbol, bias) from a caption header like '📉 GU' — or (None, None)."""
    if not caption:
        return None, None
    bias = "bearish" if "📉" in caption else ("bullish" if "📈" in caption else "?")
    head = caption.strip().split("\n", 1)[0].upper()
    for tok in re.findall(r"[A-Z]{2,6}", head):
        if tok in _SHORT:
            return _SHORT[tok], bias
    return None, bias


# ── Gemini vision ─────────────────────────────────────────────────────
def _gemini_models() -> list[str]:
    raw = getattr(config, "GEMINI_MODELS", "") or config.GEMINI_MODEL
    return [m.strip() for m in raw.split(",") if m.strip()] or [config.GEMINI_MODEL]


def _gemini_keys() -> list[str]:
    """GEMINI_API_KEY may be several keys (comma-separated) to multiply quota."""
    return [k.strip() for k in (config.GEMINI_API_KEY or "").split(",") if k.strip()]


def _gemini_call(body: dict, models: list[str] | str | None = None):
    """Try each (key, model) until one returns 200. Returns parsed JSON or None.

    `models` pins the model list (e.g. a single fixed model for consistent trade
    decisions); default rotates GEMINI_MODELS for quota-resilient chart reading.
    Keys are always rotated for quota.
    """
    if isinstance(models, str):
        use_models = [model.strip() for model in models.split(",") if model.strip()]
    else:
        use_models = models if models else _gemini_models()
    for key in _gemini_keys():
        for model in use_models:
            url = (f"https://generativelanguage.googleapis.com/v1beta/models/"
                   f"{model}:generateContent?key={key}")
            request_body = body
            if model.lower().startswith("gemini-3.8"):
                request_body = dict(body)
                generation_config = dict(body.get("generationConfig") or {})
                generation_config["maxOutputTokens"] = max(
                    4096, int(generation_config.get("maxOutputTokens", 0) or 0))
                request_body["generationConfig"] = generation_config
            try:
                r = requests.post(url, json=request_body, timeout=40)
                if r.status_code == 404:
                    continue
                if r.status_code != 200:
                    continue
                response = r.json()
                for candidate in response.get("candidates", []):
                    content = candidate.get("content", {})
                    parts = content.get("parts", [])
                    content["parts"] = [
                        part for part in parts
                        if not part.get("thought") and isinstance(part.get("text"), str)
                    ]
                return response
            except Exception:  # noqa: BLE001 — network/parse -> next combo
                continue
    return None


def read_levels(image_bytes: bytes, mime: str, instrument: str) -> list[dict]:
    """Ask Gemini to read the drawn price zones off the chart. [] on failure.

    Rotates through every (key, model): one that's out of free quota (429) or
    unavailable (404) is skipped and the next is tried.
    """
    if not _gemini_keys():
        return []
    prompt = (
        f"This is a TradingView chart of {instrument}. A trader has drawn a FEW specific "
        "areas of interest: Fair Value Gaps (FVG, shaded rectangles), Order Blocks (OB, "
        "shaded rectangles), and a few key horizontal lines they labelled — e.g. W "
        "(weekly), WL (weekly low), WH (weekly high), BSL/SSL (liquidity), or prior "
        "highs/lows. Report ONLY the zones the trader actually drew or labelled. "
        "Do NOT invent generic support/resistance. Do NOT report the price-axis grid "
        "lines or candles. There are usually 2–6 such zones. Use the trader's own label "
        "('FVG','OB','W','WL',...). For a shaded box give its lower and upper edge; for a "
        "single line set low=high. Read values from the right-hand price axis. "
        "Return ONLY JSON: {\"zones\":[{\"label\":\"OB\",\"low\":1.1240,\"high\":1.1250}]}. "
        "If you cannot read any, return {\"zones\":[]}."
    )
    body = {
        "contents": [{"parts": [
            {"text": prompt},
            {"inline_data": {"mime_type": mime, "data": base64.b64encode(image_bytes).decode()}},
        ]}],
        "generationConfig": {"temperature": 0, "response_mime_type": "application/json"},
    }
    zones = []
    j = _gemini_call(body)
    if j:
        try:
            zones = json.loads(j["candidates"][0]["content"]["parts"][0]["text"]).get("zones", [])
        except Exception:  # noqa: BLE001
            zones = []
    out = []
    for z in zones:
        try:
            out.append({"label": z.get("label", "AOI"),
                        "low": float(z["low"]), "high": float(z["high"])})
        except (KeyError, TypeError, ValueError):
            continue
    return out


def gemini_probe(image_bytes: bytes, mime: str, instrument: str) -> str:
    """Diagnostic: try each key×model on a real chart; report which one works."""
    keys = _gemini_keys()
    if not keys:
        return "GEMINI_API_KEY not set"
    body = {
        "contents": [{"parts": [
            {"text": f"Read the drawn price levels on this {instrument} chart. "
                     "Return JSON {\"zones\":[{\"label\":\"OB\",\"low\":1.1,\"high\":1.1}]}."},
            {"inline_data": {"mime_type": mime, "data": base64.b64encode(image_bytes).decode()}},
        ]}],
        "generationConfig": {"temperature": 0, "response_mime_type": "application/json"},
    }
    tried = []
    for ki, key in enumerate(keys, 1):
        for model in _gemini_models():
            url = (f"https://generativelanguage.googleapis.com/v1beta/models/"
                   f"{model}:generateContent?key={key}")
            try:
                r = requests.post(url, json=body, timeout=40)
            except Exception as e:  # noqa: BLE001
                tried.append(f"key{ki}/{model}: request failed ({e})")
                continue
            if r.status_code == 200:
                try:
                    txt = r.json()["candidates"][0]["content"]["parts"][0]["text"][:220]
                    head = f"✅ using *key{ki}/{model}* → {txt}"
                    return head + (f"\n\nskipped: {len(tried)}" if tried else "")
                except Exception:  # noqa: BLE001
                    tried.append(f"key{ki}/{model}: 200 but no text")
                    continue
            msg = ""
            try:
                msg = (r.json().get("error") or {}).get("message", "")[:60]
            except Exception:  # noqa: BLE001
                pass
            tried.append(f"key{ki}/{model}: HTTP {r.status_code} {msg}")
    return f"❌ No key/model worked ({len(keys)} key(s)):\n" + "\n".join(tried[-8:])


# ── live price (Yahoo Finance, free, no key) ──────────────────────────
def price(instrument: str):
    for sym in _YSYM.get(instrument, []):
        try:
            r = requests.get(
                f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}",
                params={"interval": "1m", "range": "1d"},
                headers={"User-Agent": "Mozilla/5.0"}, timeout=15)
            meta = r.json()["chart"]["result"][0]["meta"]
            p = meta.get("regularMarketPrice")
            if p:
                return float(p)
        except Exception:  # noqa: BLE001 — try the next symbol / give up
            continue
    return None


def _fmt(instrument: str, v: float) -> str:
    dec = 5 if instrument in ("EURUSD", "GBPUSD") else (2 if instrument in ("DXY", "XAUUSD") else 4)
    return f"{v:.{dec}f}"


def _zone_text(instrument: str, z: dict) -> str:
    if abs(z["low"] - z["high"]) < 1e-9:
        return f"{z['label']} {_fmt(instrument, z['low'])}"
    return f"{z['label']} {_fmt(instrument, z['low'])}–{_fmt(instrument, z['high'])}"


def _range_text(instrument: str, z: dict) -> str:
    if abs(z["low"] - z["high"]) < 1e-9:
        return _fmt(instrument, z["low"])
    return f"{_fmt(instrument, z['low'])} – {_fmt(instrument, z['high'])}"


def _pips_away(instrument: str, p: float, z: dict) -> float:
    if z["low"] <= p <= z["high"]:
        return 0.0
    return min(abs(p - z["low"]), abs(p - z["high"])) / _PIP.get(instrument, 0.0001)


def _is_valid_target(instrument: str, p: float | None, z: dict, bias: str) -> bool:
    """Returns False if price has already crossed through this level in the bias direction."""
    if not p:
        return True
    lo, hi = sorted((float(z["low"]), float(z["high"])))
    # If price is currently inside the zone, it's immediately reached/cleared
    if lo <= p <= hi:
        return False
    # If bullish and price is already above the zone high, the target is already hit
    if bias == "bullish" and p > hi:
        return False
    # If bearish and price is already below the zone low, the target is already hit
    if bias == "bearish" and p < lo:
        return False
    return True


def _limit_zones(instrument: str, p, zones: list[dict]) -> list[dict]:
    """Keep only the FX_MAX_ZONES zones nearest current price (dedup first)."""
    seen, uniq = set(), []
    for z in zones:
        try:
            lo, hi = sorted((float(z["low"]), float(z["high"])))
        except (KeyError, TypeError, ValueError):
            continue
        key = (round(lo, 5), round(hi, 5))
        if key in seen:
            continue
        seen.add(key)
        uniq.append(z)
    if not p or len(uniq) <= config.FX_MAX_ZONES:
        return uniq

    def _d(z):
        lo, hi = sorted((float(z["low"]), float(z["high"])))
        return 0.0 if lo <= p <= hi else min(abs(p - lo), abs(p - hi))
    return sorted(uniq, key=_d)[:config.FX_MAX_ZONES]


def _bias_emoji(bias: str) -> str:
    return {"bullish": "📈", "bearish": "📉"}.get(bias, "🧭")

def _near_msg(z: dict, p: float, news_warning: str = "") -> str:
    ins = z["instrument"]
    away = _pips_away(ins, p, z)
    lines = [f"⚠️ *{ins} — approaching area of interest*",
             f"📍 {z['label']}:  `{_range_text(ins, z)}`",
             f"💵 Price:  `{_fmt(ins, p)}`  ({away:.0f} pips away)"]
    if z.get("bias") and z["bias"] != "?":
        lines.append(f"{_bias_emoji(z['bias'])} Bias:  {z['bias']}")
    if news_warning:
        lines.append(news_warning)
    return "\n".join(lines)


def _reached_msg(z: dict, p: float, zones: list[dict] | None = None) -> str:
    ins = z["instrument"]
    lines = [f"🎯 *{ins} — area of interest cleared*",
             f"📍 {z['label']}: `{_range_text(ins, z)}`",
             f"💵 Tapped at: `{_fmt(ins, p)}`",
             "✅ _Target reached — trade cleared automatically._"]
    bias = z.get("bias")
    if bias in ("bullish", "bearish"):
        ahead = []
        for target in zones or []:
            if (target.get("id") == z.get("id")
                    or target.get("instrument") != ins
                    or target.get("bias") != bias):
                continue
            target_price = float(target["low"] if bias == "bullish"
                                 else target["high"])
            if (bias == "bullish" and target_price > p) or (
                    bias == "bearish" and target_price < p):
                ahead.append((abs(target_price - p), target, target_price))
        if ahead:
            distance, target, target_price = min(ahead, key=lambda item: item[0])
            pips = distance / _PIP.get(ins, 0.0001)
            lines.append(
                f"🎯 Next target: {target['label']} at "
                f"{_fmt(ins, target_price)} ({pips:.0f} pips away) — "
                "move SL to break-even.")
    return "\n".join(lines)


_delivery_warned = set()


async def deliver(bot_client, notify, text: str, target: str | None = None,
                  photo: bytes | None = None) -> None:
    """Send a notification to every destination in `target` (or FX_ALERT_TARGET).

    The target string is a comma-separated list; each item is one of:
      "owner"       -> DM the owner via the bot
      "channel"     -> post into FX_CHANNEL_ID's FX_ALERT_TOPIC
      "@name" / id  -> that channel/group/user (bot must be able to reach it)
    e.g. FX_ALERT_TARGET=owner,8376538197,@mychannel
    Each destination is tried independently; failures warn once and don't stop
    the others. Pass `target` to override (paper trading uses its own).
    """
    targets = [t.strip() for t in ((target if target is not None else config.FX_ALERT_TARGET)
                                   or "owner").split(",") if t.strip()]
    if not targets:
        targets = ["owner"]
    delivered = False
    for tgt in targets:
        try:
            if tgt == "owner":
                if photo is not None:
                    await bot_client.send_file(config.TG_OWNER_ID, photo, caption=text)
                else:
                    await notify(text)
            elif tgt == "channel":
                from telethon.tl.types import PeerChannel
                destination = PeerChannel(config.FX_CHANNEL_ID)
                if photo is not None:
                    await bot_client.send_file(
                        destination, photo, caption=text, reply_to=config.FX_ALERT_TOPIC)
                else:
                    await bot_client.send_message(destination, text,
                                                  reply_to=config.FX_ALERT_TOPIC)
            else:
                dest = int(tgt) if tgt.lstrip("-").isdigit() else tgt
                if photo is not None:
                    await bot_client.send_file(dest, photo, caption=text)
                else:
                    await bot_client.send_message(dest, text)
            delivered = True
        except Exception:  # noqa: BLE001 — can't reach this one -> warn once, keep going
            if photo is not None:
                try:
                    if tgt == "owner":
                        await notify(text)
                    elif tgt == "channel":
                        await bot_client.send_message(
                            PeerChannel(config.FX_CHANNEL_ID), text,
                            reply_to=config.FX_ALERT_TOPIC)
                    else:
                        dest = int(tgt) if tgt.lstrip("-").isdigit() else tgt
                        await bot_client.send_message(dest, text)
                    delivered = True
                    continue
                except Exception:  # noqa: BLE001 — text fallback failed too
                    pass
            if tgt not in _delivery_warned:
                _delivery_warned.add(tgt)
                try:
                    await notify(f"⚠️ Couldn't deliver to `{tgt}` — if it's a person they must "
                                 "press Start on the bot; if it's a channel/group, add the bot "
                                 "there (admin to post). Still sending to the others.")
                except Exception:  # noqa: BLE001
                    pass
    if not delivered:
        try:
            await notify(text)
        except Exception:  # noqa: BLE001
            pass


async def _zones_message() -> str:
    zs = _load()
    if not zs:
        return ("🎯 *Watchlist — empty*\n\nZones lock in automatically when a narrative "
                "posts. Scan the channel now with /fxsync, or add one yourself:\n"
                "`GU 1.2850 1.2870 OB`")
    by_ins = {}
    for z in zs:
        by_ins.setdefault(z["instrument"], []).append(z)
    prices = {ins: await asyncio.to_thread(price, ins) for ins in by_ins}
    lines = [f"🎯 *Watchlist* — {len(zs)} zone(s)"]
    for ins in _INSTRUMENTS:
        if ins not in by_ins:
            continue
        p = prices.get(ins)
        bias = next((z.get("bias") for z in by_ins[ins] if z.get("bias") not in (None, "?")), "?")
        head = f"\n{_bias_emoji(bias)} *{ins}*"
        if p:
            head += f"  ·  now `{_fmt(ins, p)}`"
        lines.append(head)
        for z in sorted(by_ins[ins], key=lambda z: _pips_away(ins, p, z) if p else 0):
            away = f"  ·  {_pips_away(ins, p, z):.0f} pips" if p else ""
            lines.append(f"   • {z['label']}  `{_range_text(ins, z)}`{away}   `{z['id']}`")
    lines.append("\n_Remove:_ `/fxclear <id>` · `/fxclear EURUSD` · `/fxclear all`")
    return "\n".join(lines)


async def _health_message() -> str:
    lines = ["🩺 *System status*", "\n*Live prices* (Yahoo Finance)"]
    for ins in _INSTRUMENTS:
        p = await asyncio.to_thread(price, ins)
        lines.append(f"   {'✅' if p else '❌'} {ins}:  `{_fmt(ins, p)}`" if p
                     else f"   ❌ {ins}:  unavailable")
    gkey = "✅" if config.GEMINI_API_KEY else "❌ no key"
    mode = "fully automatic" if config.FX_AUTO_CONFIRM else "confirm-first"
    _names = {"owner": "you (DM)", "channel": "the signal channel"}
    dest = ", ".join(_names.get(t.strip(), t.strip())
                     for t in (config.FX_ALERT_TARGET or "owner").split(",") if t.strip())
    lines += ["\n*Chart reading*",
              f"   Gemini `{config.GEMINI_MODEL}` {gkey}  ·  {len(_gemini_keys())} key(s)",
              "\n*Alerts*",
              f"   → {dest}  ·  within {config.FX_NEAR_PIPS:g} pips",
              f"   mode: {mode}  ·  checks every {config.FX_POLL_SEC}s",
              f"   watching: {len(_load())} zone(s)"]
    return "\n".join(lines)


# ── registration ──────────────────────────────────────────────────────
def register(user_client, bot_client, notify):
    """Attach all handlers. `notify(text)` DMs the owner via the bot."""
    from telethon import Button, events
    from telethon.tl.types import PeerChannel

    owner = config.TG_OWNER_ID
    chan_chat_id = int(f"-100{config.FX_CHANNEL_ID}")

    def _topic_of(msg) -> int:
        r = getattr(msg, "reply_to", None)
        if r is not None:
            top = getattr(r, "reply_to_top_id", None)
            if top:
                return top
            if getattr(r, "forum_topic", False):
                return getattr(r, "reply_to_msg_id", None) or 1
        return 1

    async def _propose(instrument, bias, zones):
        pid = secrets.token_hex(4)
        _pending[pid] = {"instrument": instrument, "bias": bias, "zones": zones}
        lines = [f"🧭 *New {instrument} narrative* ({bias})",
                 "Gemini read these levels off the chart:"]
        for z in zones:
            lines.append(f"  • {_zone_text(instrument, z)}")
        lines.append("\nConfirm to watch them, or type corrections like "
                     f"`{_short_for(instrument)} 1.2345 1.2360 OB`.")
        buttons = [[Button.inline("✅ Confirm", f"fxok:{pid}".encode()),
                    Button.inline("❌ Discard", f"fxno:{pid}".encode())]]
        await bot_client.send_message(owner, "\n".join(lines), buttons=buttons)

    def _short_for(instrument):
        for k, v in _SHORT.items():
            if v == instrument and len(k) <= 3:
                return k
        return instrument

    async def _ingest(message, announce_fail=True) -> bool:
        """Read one narrative chart and lock in / propose its zones. True if handled."""
        if not message.photo:
            return False
        instrument, bias = _instrument_of(message.message or "")
        if instrument not in _INSTRUMENTS:
            return False
        try:
            blob = await message.download_media(file=bytes)
        except Exception:  # noqa: BLE001
            return False
        zones = await asyncio.to_thread(read_levels, blob, "image/jpeg", instrument)
        if not zones:
            if announce_fail:
                await bot_client.send_message(
                    owner, f"🧭 *{instrument}* narrative, but I couldn't read the levels. "
                    f"Type them in: `{_short_for(instrument)} 1.2345 1.2360 OB`")
            return False
        p = await asyncio.to_thread(price, instrument)
        zones = _limit_zones(instrument, p, zones)
        if config.FX_AUTO_CONFIRM:
            _add_zones(instrument, bias, zones)
            import paper_trader
            paper_trader.add_setups(instrument, bias, zones)
            lines = [f"{_bias_emoji(bias)} *{instrument} — narrative locked in*",
                     "Areas of interest now being watched:"]
            for z in zones:
                lines.append(f"📍 {z.get('label', 'AOI')}:  `{_range_text(instrument, z)}`")
            lines.append(f"\n🔔 I'll alert within {config.FX_NEAR_PIPS:g} pips, and again when "
                         f"price reaches it (then it clears itself).")
            try:
                nl = await asyncio.to_thread(news.context_line, instrument, 240)
                if nl:
                    lines.append(nl)
            except Exception:  # noqa: BLE001
                pass
            lines.append(f"_Wrong read? `/fxclear {instrument}` to drop these._")
            await deliver(bot_client, notify, "\n".join(lines))
        else:
            await _propose(instrument, bias, zones)
        return True

    # 1) new chart in the Narratives topic (live)
    @user_client.on(events.NewMessage)
    async def _on_post(event):
        if event.chat_id != chan_chat_id:
            return
        if _topic_of(event.message) != config.FX_NARRATIVES_TOPIC:
            return
        if event.message.id in _seen_msg_ids:
            return
        _seen_msg_ids.add(event.message.id)
        # Copy-trader: if they announce taking a trade, mirror it at live price.
        txt = event.message.message or ""
        try:
            import copytrade
            if config.COPY_ENABLED and copytrade.has_taken_signal(txt):
                inst, bias = _instrument_of(txt)
                if inst in _INSTRUMENTS and inst != "DXY" and bias in ("bullish", "bearish"):
                    await copytrade.open_from_signal(bot_client, notify, inst, bias)
        except Exception:  # noqa: BLE001
            pass
        await _ingest(event.message)

    # 1b) backfill: process the last charts already posted in the topic
    async def _backfill(n: int) -> int:
        from telethon.tl.types import PeerChannel
        done = 0
        async for msg in user_client.iter_messages(
                PeerChannel(config.FX_CHANNEL_ID),
                reply_to=config.FX_NARRATIVES_TOPIC, limit=n * 5):
            if await _ingest(msg, announce_fail=False):
                done += 1
            if done >= n:
                break
        return done

    # 1c) full scan: find the CURRENT narrative per instrument (latest chart
    #     wins) and lock in only the levels price hasn't reached yet.
    async def _sync() -> str:
        from telethon.tl.types import PeerChannel
        latest = {}  # instrument -> (message, bias); first seen = newest
        async for msg in user_client.iter_messages(
                PeerChannel(config.FX_CHANNEL_ID),
                reply_to=config.FX_NARRATIVES_TOPIC, limit=1000):
            if not msg.photo:
                continue
            inst, bias = _instrument_of(msg.message or "")
            if inst in _INSTRUMENTS and inst not in latest:
                latest[inst] = (msg, bias)
            if len(latest) == len(_INSTRUMENTS):
                break
        if not latest:
            return "Scanned the topic but found no charts I recognise."

        # drop existing zones for the instruments we're refreshing
        _save([z for z in _load() if z["instrument"] not in latest])

        out = ["🧭 *Channel scan — current pending targets*"]
        any_pending = False
        for inst in _INSTRUMENTS:
            if inst not in latest:
                continue
            msg, bias = latest[inst]
            try:
                blob = await msg.download_media(file=bytes)
                zones = await asyncio.to_thread(read_levels, blob, "image/jpeg", inst)
            except Exception:  # noqa: BLE001
                zones = []
            p = await asyncio.to_thread(price, inst)
            zones = _limit_zones(inst, p, zones)
            out.append(f"\n{_bias_emoji(bias)} *{inst}* — now `{_fmt(inst, p) if p else '?'}`")
            if not zones:
                out.append("  _latest chart unreadable_")
                await asyncio.sleep(1.5)       # ease the free-tier rate limit
                continue
            pend = []
            for z in zones:
                lo, hi = sorted((float(z["low"]), float(z["high"])))
                zz = {"label": z.get("label", "AOI"), "low": lo, "high": hi}
                if p and lo <= p <= hi:
                    out.append(f"  ✔️ {zz['label']} `{_range_text(inst, zz)}` — price already here")
                else:
                    pend.append(z)
                    away = f" · {_pips_away(inst, p, zz):.0f} pips" if p else ""
                    out.append(f"  🎯 {zz['label']} `{_range_text(inst, zz)}`{away}")
            if pend:
                any_pending = True
                _add_zones(inst, bias, pend)
                import paper_trader
                paper_trader.add_setups(inst, bias, pend)
            await asyncio.sleep(1.5)            # ease the free-tier rate limit
        out.append(f"\n🔔 Locked in as targets — alerts within {config.FX_NEAR_PIPS:g} pips."
                   if any_pending else "\n_Nothing pending — price is already at every level._")
        return "\n".join(out)

    @bot_client.on(events.NewMessage(from_users=owner, pattern=r"^/fxsync"))
    async def _on_sync(event):
        m = await event.reply("🔎 Scanning the entire Narratives topic…")
        try:
            txt = await _sync()
        except Exception as e:  # noqa: BLE001
            await m.edit(f"Scan failed: {e}")
            return
        await m.edit(txt)

    @bot_client.on(events.NewMessage(from_users=owner, pattern=r"^/fxdiag"))
    async def _on_diag(event):
        from telethon.tl.types import PeerChannel
        await event.reply("🔧 Testing Gemini on the latest chart…")
        async for msg in user_client.iter_messages(
                PeerChannel(config.FX_CHANNEL_ID),
                reply_to=config.FX_NARRATIVES_TOPIC, limit=40):
            if not msg.photo:
                continue
            inst, _ = _instrument_of(msg.message or "")
            if inst not in _INSTRUMENTS:
                continue
            blob = await msg.download_media(file=bytes)
            res = await asyncio.to_thread(gemini_probe, blob, "image/jpeg", inst)
            await event.reply(f"Chart: {inst} · image {len(blob or b'')} bytes\n"
                              f"Model: {config.GEMINI_MODEL}\n\n{res}")
            return
        await event.reply("No chart found to test.")

    @bot_client.on(events.NewMessage(from_users=owner, pattern=r"^/fxlast"))
    async def _on_last(event):
        parts = event.raw_text.split()
        n = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 3
        await event.reply(f"🔎 Reading the last {n} chart(s) from the Narratives topic…")
        try:
            done = await _backfill(n)
        except Exception as e:  # noqa: BLE001
            await event.reply(f"Couldn't read history: {e}")
            return
        await event.reply(f"✅ Locked in {done} recent chart(s). Use /zones to see them."
                          if done else "No readable charts found in the recent posts.")

    @bot_client.on(events.NewMessage(from_users=owner, pattern=r"^/fxassets"))
    async def _on_assets(event):
        from telethon.tl.types import PeerChannel
        from collections import Counter
        await event.reply("🔎 Counting which assets they post about…")
        ctr = Counter()
        async for msg in user_client.iter_messages(
                PeerChannel(config.FX_CHANNEL_ID),
                reply_to=config.FX_NARRATIVES_TOPIC, limit=1500):
            inst, _ = _instrument_of(msg.message or "")
            if inst:
                ctr[inst] += 1
        if not ctr:
            await event.reply("No instruments found in the Narratives topic.")
            return
        lines = ["📋 *Assets they post about* (Narratives)"]
        for inst, c in ctr.most_common():
            mark = "✅ watched" if inst in _INSTRUMENTS else "➕ NOT watched"
            lines.append(f"  {inst}: {c}  · {mark}")
        missing = [i for i in ctr if i not in _INSTRUMENTS and i != "DXY"]
        if missing:
            lines.append(f"\n⚠️ Not watched yet: {', '.join(missing)}")
            lines.append("_Add them on the server:_ "
                         "`echo 'FX_INSTRUMENTS=EURUSD,GBPUSD,DXY,XAUUSD,AUDUSD,"
                         + ",".join(missing) + "' >> .env` then restart.")
        else:
            lines.append("\n✅ The bot is watching every asset they trade.")
        await event.reply("\n".join(lines))

    @bot_client.on(events.NewMessage(from_users=owner, pattern=r"^/news"))
    async def _on_news(event):
        import news
        await event.reply(await asyncio.to_thread(news.news_message))

    @bot_client.on(events.NewMessage(from_users=owner, pattern=r"^/copystats"))
    async def _on_copystats(event):
        import copytrade
        await event.reply(copytrade.stats_message())

    @bot_client.on(events.NewMessage(from_users=owner, pattern=r"^/copytrades"))
    async def _on_copytrades(event):
        import copytrade
        await event.reply(copytrade.trades_message())

    @bot_client.on(events.NewMessage(from_users=owner, pattern=r"^/fxtheirs"))
    async def _on_theirs(event):
        import theirs
        m = await event.reply("📒 Reading the channel to extract their ACTUAL trades "
                              "(taken / skipped / outcomes)…")
        try:
            txt = await theirs.analyze(user_client, days=30)
        except Exception as e:  # noqa: BLE001
            await m.edit(f"Failed: {e}")
            return
        await m.edit(txt)


    # 2) confirm / discard buttons
    @bot_client.on(events.CallbackQuery(pattern=rb"^fx(ok|no):"))
    async def _on_btn(event):
        action, pid = event.data.decode().split(":")
        p = _pending.pop(pid, None)
        await event.answer()
        if not p:
            await event.edit("⌛ That proposal expired.")
            return
        if action == "fxno":
            await event.edit("❌ Discarded.")
            return
        n = _add_zones(p["instrument"], p["bias"], p["zones"])
        await event.edit(f"✅ Watching {n} {p['instrument']} zone(s). I'll alert within "
                         f"{config.FX_NEAR_PIPS:g} pips.")

    # 3) manual corrections / additions: "GU 1.2850 1.2870 OB"
    @bot_client.on(events.NewMessage(from_users=owner,
                                     pattern=r"(?i)^(EU|GU|DXY|XAU|GOLD|EURUSD|GBPUSD|XAUUSD)\s+[\d.]+"))
    async def _on_manual(event):
        added = 0
        for line in event.raw_text.splitlines():
            m = re.match(r"(?i)^\s*([A-Z]{2,6})\s+([\d.]+)(?:\s+([\d.]+))?\s*(.*)$", line.strip())
            if not m:
                continue
            sym = _SHORT.get(m.group(1).upper())
            if not sym:
                continue
            lo = float(m.group(2))
            hi = float(m.group(3)) if m.group(3) else lo
            label = (m.group(4) or "AOI").strip()[:20] or "AOI"
            added += _add_zones(sym, "?", [{"label": label, "low": lo, "high": hi}])
        if added:
            await event.reply(f"✅ Added {added} zone(s). Use /zones to see all.")

    # 4) commands
    @bot_client.on(events.NewMessage(from_users=owner, pattern=r"^/zones"))
    async def _on_zones(event):
        await event.reply(await _zones_message())

    @bot_client.on(events.NewMessage(from_users=owner, pattern=r"^/fxclear"))
    async def _on_clear(event):
        parts = event.raw_text.split()
        if len(parts) < 2:
            await event.reply("Usage: `/fxclear <id>` or `/fxclear EURUSD` or `/fxclear all`")
            return
        arg = parts[1].strip()
        zs = _load()
        if arg.lower() == "all":
            _save([])
            await event.reply("🧹 Cleared all zones.")
            return
        sym = _SHORT.get(arg.upper(), arg.upper())
        kept = [z for z in zs if z["id"] != arg and z["instrument"] != sym]
        _save(kept)
        await event.reply(f"🧹 Cleared {len(zs) - len(kept)} zone(s). {len(kept)} left.")

    @bot_client.on(events.NewMessage(from_users=owner, pattern=r"^/fxtest"))
    async def _on_test(event):
        m = await event.reply("🔧 Checking…")
        await m.edit(await _health_message())

    # ── paper-trading commands ──────────────────────────────────────────
    @bot_client.on(events.NewMessage(from_users=owner, pattern=r"^/pstats"))
    async def _on_pstats(event):
        import paper_trader
        await event.reply(paper_trader.stats_message())

    @bot_client.on(events.NewMessage(from_users=owner, pattern=r"^/ptrades"))
    async def _on_ptrades(event):
        import paper_trader
        await event.reply(paper_trader.trades_message())

    @bot_client.on(events.NewMessage(from_users=owner, pattern=r"^/pclear"))
    async def _on_pclear(event):
        import paper_trader
        paper_trader.clear()
        await event.reply("🧹 Paper-trading ledger reset.")

    @bot_client.on(events.NewMessage(from_users=owner, pattern=r"^/fxaibacktest"))
    async def _on_ai_backtest(event):
        import backtest
        parts = event.raw_text.split()
        days = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 14
        m = await event.reply("🤖 AI-trader backtest — judging every past setup like a "
                              "conservative trader. This takes a few minutes.")
        try:
            txt = await backtest.run_ai_backtest(user_client, days=days)
        except Exception as e:  # noqa: BLE001
            await m.edit(f"AI backtest failed: {e}")
            return
        await m.edit(txt)

    @bot_client.on(events.NewMessage(from_users=owner, pattern=r"^/fxbacktest"))
    async def _on_backtest(event):
        import backtest
        parts = event.raw_text.split()
        days = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 14
        m = await event.reply("📊 Backtesting the channel's history… this reads every "
                              "past chart, give it a minute or two.")
        try:
            txt = await backtest.run_backtest(user_client, days=days)
        except Exception as e:  # noqa: BLE001
            await m.edit(f"Backtest failed: {e}")
            return
        await m.edit(txt)

    # ── FX menu ────────────────────────────────────────────────────────
    def _menu_markup():
        return [[Button.inline("🔁 Scan channel", b"fxmenu:sync"),
                 Button.inline("🎯 Watchlist", b"fxmenu:zones")],
                [Button.inline("🩺 Status", b"fxmenu:health"),
                 Button.inline("🧹 Clear all", b"fxmenu:clearall")],
                [Button.inline("ℹ️ How it works", b"fxmenu:help")]]

    _menu_title = (
        "📡 *FX Signals*\n\n"
        "I watch the *Narratives* topic, read each chart automatically, and alert you "
        "when price nears an area of interest — then again when it reaches it "
        "(auto-cleared).\n\n"
        "_Markets:_ EURUSD · GBPUSD · DXY · XAUUSD")

    _help_text = (
        "ℹ️ *How it works*\n\n"
        "1️⃣  An analyst posts a chart → I read the zones with AI and lock them in.\n"
        "2️⃣  ⚠️ I alert when price comes within "
        f"{config.FX_NEAR_PIPS:g} pips.\n"
        "3️⃣  🎯 I alert again when price *reaches* it, then clear it automatically.\n\n"
        "*Everything is automatic — you don't have to do anything.*\n\n"
        "*Commands*\n"
        "• /fxsync — scan the whole channel for current targets\n"
        "• /zones — your live watchlist\n"
        "• /fxtest — system status\n"
        "• /fxclear `id | PAIR | all` — remove zones\n"
        "• /fxlast `N` — re-read the last N charts\n"
        "• Add your own:  `GU 1.2850 1.2870 OB`")

    @bot_client.on(events.NewMessage(from_users=owner, pattern=r"^/(menu|start|help)"))
    async def _on_menu(event):
        await event.reply(_menu_title, buttons=_menu_markup())

    # Anyone else who starts the bot (e.g. the person you want alerts sent to)
    # gets their numeric ID, which you set as FX_ALERT_TARGET to receive alerts.
    @bot_client.on(events.NewMessage(pattern=r"^/(start|id|myid)"))
    async def _on_whoami(event):
        if event.sender_id == owner:
            return  # the owner's /start opens the menu above
        await event.reply(
            f"👋 You're connected to the FX Signals bot.\n\n"
            f"Your Telegram ID is:  `{event.sender_id}`\n\n"
            "Send this ID to the bot owner so they can route the alerts to you.")

    @bot_client.on(events.CallbackQuery(pattern=rb"^fxmenu:"))
    async def _on_menu_click(event):
        what = event.data.decode().split(":", 1)[1]
        await event.answer()
        if what == "zones":
            await event.respond(await _zones_message())
        elif what == "help":
            await event.respond(_help_text)
        elif what == "health":
            m = await event.respond("🩺 Checking…")
            await m.edit(await _health_message())
        elif what == "clearall":
            _save([])
            await event.respond("🧹 Cleared all zones.")
        elif what == "last":
            m = await event.respond("🔎 Reading the last 3 charts…")
            try:
                done = await _backfill(3)
            except Exception as e:  # noqa: BLE001
                await m.edit(f"Couldn't read history: {e}")
                return
            await m.edit(f"✅ Locked in {done} recent chart(s). /zones to see them."
                         if done else "No readable charts in the recent posts.")
        elif what == "sync":
            m = await event.respond("🔎 Scanning the entire Narratives topic…")
            try:
                await m.edit(await _sync())
            except Exception as e:  # noqa: BLE001
                await m.edit(f"Scan failed: {e}")


# ── watch loop ────────────────────────────────────────────────────────
async def run(bot_client, notify):
    """Poll live prices; alert when price nears a watched zone."""

    async def _alert(text):
        await deliver(bot_client, notify, text)

    while True:
        try:
            zones = _load()
            if zones:
                prices = {}
                for ins in {z["instrument"] for z in zones}:
                    prices[ins] = await asyncio.to_thread(price, ins)
                kept, changed = [], False
                for z in zones:
                    p = prices.get(z["instrument"])
                    if not p:
                        kept.append(z)
                        continue
                    pip = _PIP.get(z["instrument"], 0.0001)
                    near = config.FX_NEAR_PIPS * pip
                    # REACHED: price entered the zone -> alert + auto-clear (drop it)
                    if z["low"] <= p <= z["high"]:
                        await _alert(_reached_msg(z, p, zones))
                        changed = True
                        continue  # not appended to kept = removed
                    dist = min(abs(p - z["low"]), abs(p - z["high"]))
                    # NEARING: within N pips, announced once
                    if dist <= near and not z.get("near_notified"):
                        warning = await asyncio.to_thread(
                            news.context_line, z["instrument"], 30)
                        await _alert(_near_msg(z, p, warning))
                        z["near_notified"] = True
                        changed = True
                    elif dist > near * 2 and z.get("near_notified"):
                        z["near_notified"] = False       # moved away -> allow a fresh heads-up
                        changed = True
                    kept.append(z)
                if changed:
                    _save(kept)
        except Exception as e:  # noqa: BLE001 — never let the loop die
            try:
                await notify(f"fx watch error: {e}")
            except Exception:  # noqa: BLE001
                pass
        await asyncio.sleep(config.FX_POLL_SEC)
