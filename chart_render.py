"""Render annotated dark-theme charts for paper-trade entry alerts."""
from __future__ import annotations

from io import BytesIO
import math

import matplotlib

matplotlib.use("Agg")

import matplotlib.pyplot as plt
from matplotlib.patches import Rectangle
from PIL import Image
import requests

import fx_narratives

_USER_AGENT = {"User-Agent": "Mozilla/5.0"}


def _recent_candles(instrument: str) -> list[tuple[float, float, float, float, float]]:
    for symbol in fx_narratives._YSYM.get(instrument, []):
        try:
            response = requests.get(
                f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}",
                params={"interval": "15m", "range": "5d"},
                headers=_USER_AGENT,
                timeout=15,
            )
            response.raise_for_status()
            result = response.json()["chart"]["result"][0]
            timestamps = result.get("timestamp") or []
            quotes = result["indicators"]["quote"][0]
            candles = []
            for index, timestamp in enumerate(timestamps):
                values = [quotes[key][index] for key in ("open", "high", "low", "close")]
                if any(value is None for value in values):
                    continue
                opened, high, low, closed = (float(value) for value in values)
                if not all(math.isfinite(value) for value in (opened, high, low, closed)):
                    continue
                candles.append((float(timestamp), opened, high, low, closed))
            if candles:
                return candles[-80:]
        except (KeyError, IndexError, TypeError, ValueError, requests.RequestException):
            continue
    raise RuntimeError(f"No recent Yahoo Finance candles available for {instrument}")


def render_trade_chart(instrument: str, setup: dict, entry: float, stop: float,
                       target: float) -> bytes:
    """Fetch recent candles and return a 1280x720 annotated chart PNG."""
    candles = _recent_candles(instrument)
    if not candles:
        raise RuntimeError(f"No candles available for {instrument}")

    lows = [candle[3] for candle in candles]
    highs = [candle[2] for candle in candles]
    zone_low = float(setup["low"])
    zone_high = float(setup["high"])
    levels = [float(entry), float(stop), float(target), zone_low, zone_high]
    price_low = min(min(lows), *levels)
    price_high = max(max(highs), *levels)
    padding = max((price_high - price_low) * 0.08, abs(price_high) * 0.0001)

    background = "#080c12"
    panel = "#0e1520"
    up_color = "#39d98a"
    down_color = "#ff5d70"
    entry_color = "#36d9ff"
    stop_color = "#ff5263"
    target_color = "#51e39b"
    target_label_color = "#f0c75e"
    aoi_color = "#a778ff"

    fig, axis = plt.subplots(figsize=(12.8, 7.2), dpi=100)
    fig.patch.set_facecolor(background)
    axis.set_facecolor(panel)
    axis.grid(True, color="#253142", linewidth=0.55, alpha=0.72)
    axis.tick_params(colors="#9daec2", labelsize=8)
    for spine in axis.spines.values():
        spine.set_color("#263347")

    candle_width = 0.62
    for index, (_timestamp, opened, high, low, closed) in enumerate(candles):
        color = up_color if closed >= opened else down_color
        axis.vlines(index, low, high, color=color, linewidth=1.05, zorder=3)
        body_low = min(opened, closed)
        body_height = max(abs(closed - opened), (price_high - price_low) * 0.0007)
        axis.add_patch(Rectangle(
            (index - candle_width / 2, body_low), candle_width, body_height,
            facecolor=color, edgecolor=color, linewidth=0.55, zorder=4))

    axis.axhspan(zone_low, zone_high, color=aoi_color, alpha=0.16, zorder=1)
    axis.axhline(entry, color=entry_color, linewidth=1.35, linestyle="-", zorder=5)
    axis.axhline(stop, color=stop_color, linewidth=1.25, linestyle="--", zorder=5)
    axis.axhline(target, color=target_color, linewidth=1.4, linestyle="--", zorder=5)
    axis.text(0.01, zone_high, f" AOI · {setup.get('label', 'AOI')}",
              transform=axis.get_yaxis_transform(), color="#c6a9ff",
              fontsize=8, va="bottom")

    for value, label, color in (
            (entry, "ENTRY", entry_color),
            (stop, "STOP", stop_color),
            (target, "TARGET", target_label_color)):
        axis.text(1.01, value, f"{label}  {value:g}",
                  transform=axis.get_yaxis_transform(), color=color,
                  fontsize=8, va="center", clip_on=False)

    axis.set_xlim(-1, len(candles))
    axis.set_ylim(price_low - padding, price_high + padding)
    axis.set_xlabel("Recent 15-minute candles", color="#9daec2", labelpad=9)
    axis.set_ylabel(instrument, color="#9daec2")
    axis.set_title(f"{instrument}  ·  PAPER TRADE SETUP",
                   color="#e8eef7", fontsize=13, fontweight="bold", loc="left", pad=12)
    axis.text(0.995, 1.015, "SIGNAL-BOT  /  OBSIDIAN",
              transform=axis.transAxes, ha="right", va="bottom",
              color="#75869d", fontsize=7, family="monospace")
    fig.subplots_adjust(left=0.075, right=0.85, top=0.9, bottom=0.12)

    rendered = BytesIO()
    try:
        fig.savefig(rendered, format="png", dpi=100, facecolor=background)
    finally:
        plt.close(fig)

    rendered.seek(0)
    with Image.open(rendered) as image:
        if image.size != (1280, 720):
            image = image.resize((1280, 720), Image.Resampling.LANCZOS)
        output = BytesIO()
        image.convert("RGB").save(output, format="PNG", optimize=True)
    return output.getvalue()
