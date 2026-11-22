import unittest
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from unittest.mock import patch

import fx_narratives
import news


class _Response:
    def __init__(self, status_code=200, *, data=None, content=b"", headers=None):
        self.status_code = status_code
        self._data = data
        self.content = content
        self.headers = headers or {}

    def raise_for_status(self):
        if self.status_code >= 400:
            import requests
            raise requests.HTTPError(f"HTTP {self.status_code}")

    def json(self):
        return self._data


class NewsTests(unittest.TestCase):
    def setUp(self):
        news._cache.update(ts=0.0, data=[])

    def test_primary_retries_transient_http_errors(self):
        responses = [
            _Response(503),
            _Response(429, headers={"Retry-After": "0"}),
            _Response(data=[{"impact": "High"}]),
        ]
        with patch.object(news.requests, "get", side_effect=responses) as get, \
                patch.object(news.time, "sleep"):
            result = news._primary_calendar()

        self.assertEqual(result, [{"impact": "High"}])
        self.assertEqual(get.call_count, 3)
        self.assertEqual(get.call_args.kwargs["timeout"], news._TIMEOUT)

    def test_primary_retries_timeouts(self):
        import requests
        with patch.object(news.requests, "get",
                          side_effect=requests.Timeout("calendar timed out")) as get, \
                patch.object(news.time, "sleep"):
            result = news._primary_calendar()

        self.assertIsNone(result)
        self.assertEqual(get.call_count, 3)

    def test_failed_calendar_uses_both_rss_feeds_for_recent_releases(self):
        published = format_datetime(datetime.now(timezone.utc))
        fxstreet = (
            "<rss><channel><item><title>US CPI comes in above forecast</title>"
            f"<pubDate>{published}</pubDate></item></channel></rss>"
        ).encode()
        investinglive = (
            "<rss><channel><item><title>Bank of Japan announces policy decision</title>"
            f"<pubDate>{published}</pubDate></item></channel></rss>"
        ).encode()

        def get(url, **kwargs):
            if url == news._URL:
                return _Response(503)
            if url == news._RSS_URLS[0]:
                return _Response(content=fxstreet)
            if url == news._RSS_URLS[1]:
                return _Response(content=investinglive)
            self.fail(f"Unexpected URL: {url}")

        with patch.object(news.requests, "get", side_effect=get), \
                patch.object(news.time, "sleep"):
            events = news._fetch()

        self.assertEqual({event["country"] for event in events}, {"USD", "JPY"})
        self.assertTrue(all(event["source"] == "rss" for event in events))

    def test_rss_fallback_parses_namespaced_item_and_entry_elements(self):
        published = format_datetime(datetime.now(timezone.utc))
        namespaced_item = (
            '<rss xmlns:f="urn:fx"><channel><f:item><f:title>US CPI release</f:title>'
            f"<f:pubDate>{published}</f:pubDate></f:item></channel></rss>"
        ).encode()
        namespaced_entry = (
            '<feed xmlns="urn:atom"><entry><title>Bank of England rate decision</title>'
            f"<updated>{published}</updated></entry></feed>"
        ).encode()

        with patch.object(news.requests, "get", side_effect=[
                _Response(content=namespaced_item),
                _Response(content=namespaced_entry),
        ]):
            events = news._rss_fallback()

        self.assertEqual({event["country"] for event in events}, {"USD", "GBP"})

    def test_context_line_warns_for_matching_event_within_30_minutes(self):
        event_time = datetime.now(timezone.utc) + timedelta(minutes=20)
        news._cache.update(ts=datetime.now().timestamp(), data=[{
            "date": event_time.isoformat(),
            "country": "USD",
            "impact": "High",
            "title": "Nonfarm Payrolls",
        }])

        warning = news.context_line("EURUSD", minutes=30)

        self.assertIn("VOLATILITY WARNING", warning)
        self.assertIn("USD", warning)
        self.assertIn("Nonfarm Payrolls", warning)

    def test_supported_release_names_map_to_their_currencies(self):
        headlines = {
            "US CPI beats expectations": "USD",
            "Nonfarm payrolls surprise": "USD",
            "FOMC rate decision": "USD",
            "ECB announces policy decision": "EUR",
            "BoE holds rates": "GBP",
            "BoJ policy announcement": "JPY",
        }
        for headline, currency in headlines.items():
            with self.subTest(headline=headline):
                self.assertEqual(news._macro_currency(headline), currency)

    def test_approaching_narrative_includes_volatility_warning(self):
        zone = {
            "instrument": "EURUSD",
            "label": "Demand",
            "low": 1.1,
            "high": 1.101,
        }
        warning = "⚠️ VOLATILITY WARNING — USD event in 10m"
        with patch.object(fx_narratives, "_pips_away", return_value=8), \
                patch.object(fx_narratives, "_range_text", return_value="1.1000–1.1010"), \
                patch.object(fx_narratives, "_fmt", return_value="1.0990"):
            message = fx_narratives._near_msg(zone, 1.0990, warning)

        self.assertIn(warning, message)


if __name__ == "__main__":
    unittest.main()
