import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from PIL import Image
from io import BytesIO

import chart_render
import config
import fx_narratives
import paper_trader


def _candidate(identifier, instrument, bias, reward_to_risk, confidence=None):
    setup = {"id": identifier, "instrument": instrument, "bias": bias}
    if confidence is not None:
        setup["confidence"] = confidence
    return {
        "setup": setup,
        "entry": 100.0,
        "sl": 99.0,
        "tp": 100.0 + reward_to_risk,
    }


class UsdExposureTests(unittest.TestCase):
    def test_pair_direction_maps_to_implied_usd_side(self):
        examples = (
            ("EURUSD", "bullish", "USD_SHORT"),
            ("GBPUSD", "bearish", "USD_LONG"),
            ("XAUUSD", "bullish", "USD_SHORT"),
            ("USDJPY", "bearish", "USD_SHORT"),
            ("USDCAD", "bullish", "USD_LONG"),
            ("USDCHF", "bearish", "USD_SHORT"),
        )
        for instrument, bias, expected in examples:
            with self.subTest(instrument=instrument, bias=bias):
                self.assertEqual(paper_trader._usd_side(instrument, bias), expected)
        self.assertIsNone(paper_trader._usd_side("EURJPY", "bullish"))

    def test_same_scan_keeps_highest_reward_to_risk_candidates(self):
        candidates = [
            _candidate("low", "EURUSD", "bullish", 1.8),
            _candidate("high", "GBPUSD", "bullish", 2.5),
            _candidate("middle", "AUDUSD", "bullish", 2.0),
        ]

        selected = paper_trader._select_entry_candidates(candidates, [], now=10_000)

        self.assertEqual({candidate["setup"]["id"] for candidate in selected},
                         {"high", "middle"})

    def test_confidence_breaks_reward_to_risk_ties(self):
        candidates = [
            _candidate("lower", "EURUSD", "bullish", 2.0, confidence=6),
            _candidate("higher", "GBPUSD", "bullish", 2.0, confidence=9),
            _candidate("middle", "AUDUSD", "bullish", 2.0, confidence=7),
        ]

        selected = paper_trader._select_entry_candidates(candidates, [], now=10_000)

        self.assertEqual({candidate["setup"]["id"] for candidate in selected},
                         {"higher", "middle"})

    def test_rolling_window_counts_recent_entries_and_exempts_non_usd_crosses(self):
        candidates = [
            _candidate("eujpy-1", "EURJPY", "bullish", 1.5),
            _candidate("eujpy-2", "EURJPY", "bearish", 1.5),
            _candidate("eurusd", "EURUSD", "bullish", 3.0),
            _candidate("gbpusd", "GBPUSD", "bullish", 2.0),
        ]
        rows = [
            {"instrument": "USDJPY", "bias": "bearish", "opened_at": 9_500},
            {"instrument": "AUDUSD", "bias": "bullish", "opened_at": 8_100},
        ]

        selected = paper_trader._select_entry_candidates(candidates, rows, now=10_000)
        selected_ids = {candidate["setup"]["id"] for candidate in selected}

        self.assertEqual(selected_ids, {"eujpy-1", "eujpy-2", "eurusd"})


class TradeChartTests(unittest.TestCase):
    def test_renderer_returns_1280_by_720_png(self):
        candles = [
            (index, 1.10 + index * 0.0001, 1.101 + index * 0.0001,
             1.099 + index * 0.0001, 1.1005 + index * 0.0001)
            for index in range(100)
        ]
        with patch.object(chart_render, "_recent_candles", return_value=candles):
            image_bytes = chart_render.render_trade_chart(
                "EURUSD", {"low": 1.105, "high": 1.106, "label": "Demand"},
                1.11, 1.104, 1.122)

        with Image.open(BytesIO(image_bytes)) as image:
            self.assertEqual(image.format, "PNG")
            self.assertEqual(image.size, (1280, 720))

    def test_entry_falls_back_to_text_when_chart_rendering_fails(self):
        setup = {
            "instrument": "EURUSD", "bias": "bullish", "label": "Demand",
            "low": 1.1, "high": 1.101,
        }
        with patch("chart_render.render_trade_chart", side_effect=RuntimeError("no candles")), \
                patch.object(paper_trader, "deliver") as deliver:
            asyncio.run(paper_trader._open(None, None, setup, 1.102, 1.099, 1.108))

        args, kwargs = deliver.call_args
        self.assertIn("PAPER entry", args[2])
        self.assertIsNone(kwargs["photo"])
        self.assertEqual(setup["state"], "in_trade")

    def test_entry_attaches_rendered_chart_to_paper_alert(self):
        setup = {
            "instrument": "EURUSD", "bias": "bullish", "label": "Demand",
            "low": 1.1, "high": 1.101,
        }
        with patch("chart_render.render_trade_chart", return_value=b"png-bytes"), \
                patch.object(paper_trader, "deliver", new_callable=AsyncMock) as deliver:
            asyncio.run(paper_trader._open(None, None, setup, 1.102, 1.099, 1.108))

        self.assertEqual(deliver.await_args.kwargs["photo"], b"png-bytes")
        self.assertEqual(deliver.await_args.kwargs["target"], config.PAPER_ALERT_TARGET)

    def test_photo_delivery_falls_back_to_telegram_text(self):
        bot_client = type("BotClient", (), {})()
        bot_client.send_file = AsyncMock(side_effect=RuntimeError("photo send failed"))
        bot_client.send_message = AsyncMock()
        notify = AsyncMock()

        asyncio.run(fx_narratives.deliver(
            bot_client, notify, "paper entry", target="owner", photo=b"png-bytes"))

        bot_client.send_file.assert_awaited_once_with(
            config.TG_OWNER_ID, b"png-bytes", caption="paper entry")
        notify.assert_awaited_once_with("paper entry")


if __name__ == "__main__":
    unittest.main()
