import json
import unittest
from unittest.mock import patch

import analyst
import config
import fx_narratives


class _Response:
    def __init__(self, status_code, payload=None):
        self.status_code = status_code
        self._payload = payload or {}

    def json(self):
        return self._payload


class GeminiResilienceTests(unittest.TestCase):
    def test_404_skips_to_next_model_without_sleep_and_filters_thought_parts(self):
        payload = {
            "candidates": [{
                "content": {
                    "parts": [
                        {"text": "internal reasoning", "thought": True},
                        {"text": '{"ok": true}'},
                        {"inline_data": {"data": "ignored"}},
                    ]
                }
            }]
        }
        with patch.object(fx_narratives, "_gemini_keys", return_value=["key"]), \
                patch.object(fx_narratives.requests, "post",
                              side_effect=[_Response(404), _Response(200, payload)]) as post, \
                patch.object(fx_narratives.time, "sleep") as sleep:
            response = fx_narratives._gemini_call(
                {"contents": []}, models="deprecated-model,working-model")

        self.assertEqual(post.call_count, 2)
        self.assertIn("/deprecated-model:", post.call_args_list[0].args[0])
        self.assertIn("/working-model:", post.call_args_list[1].args[0])
        sleep.assert_not_called()
        parts = response["candidates"][0]["content"]["parts"]
        self.assertEqual(parts, [{"text": '{"ok": true}'}])

    def test_gemini_38_gets_at_least_4096_output_tokens_without_mutating_body(self):
        body = {"generationConfig": {"temperature": 0, "maxOutputTokens": 512}}
        with patch.object(fx_narratives, "_gemini_keys", return_value=["key"]), \
                patch.object(fx_narratives.requests, "post",
                             return_value=_Response(200)) as post:
            fx_narratives._gemini_call(body, models=["gemini-3.8-flash"])

        self.assertGreaterEqual(
            post.call_args.kwargs["json"]["generationConfig"]["maxOutputTokens"], 4096)
        self.assertEqual(body["generationConfig"]["maxOutputTokens"], 512)

    def test_analyst_passes_configured_model_fallbacks(self):
        with patch.object(analyst, "_gemini_call", return_value=None) as gemini_call:
            result = analyst.judge_setup(b"", "image/jpeg", "EURUSD", "", 1.1)

        self.assertIsNone(result)
        self.assertEqual(gemini_call.call_args.kwargs["models"], config.GEMINI_MODELS)


class AnalystValidationTests(unittest.TestCase):
    def test_judge_ignores_thought_text_and_accepts_valid_long_geometry(self):
        response = {"candidates": [{"content": {"parts": [
            {"text": "not JSON", "thought": True},
            {"text": '{"take": true, "direction": "long", "entry": 100, '
                     '"stop": 99, "target": 102.8, "confidence": 8}'},
        ]}}]}
        with patch.object(analyst, "_gemini_call", return_value=response):
            verdict = analyst.judge_setup(b"", "image/jpeg", "EURUSD", "", 100)

        self.assertTrue(verdict["take"])
        self.assertEqual(verdict["direction"], "long")

    def test_judge_accepts_exact_minimum_reward_to_risk(self):
        response = {"candidates": [{"content": {"parts": [
            {"text": '{"take": true, "direction": "long", "entry": 100, '
                     '"stop": 99, "target": 101.8}'},
        ]}}]}
        with patch.object(analyst, "_gemini_call", return_value=response):
            verdict = analyst.judge_setup(b"", "image/jpeg", "EURUSD", "", 100)

        self.assertTrue(verdict["take"])

    def test_judge_rejects_bad_geometry_or_reward_to_risk_below_1_8(self):
        invalid_verdicts = [
            {"take": True, "direction": "long", "entry": 100,
             "stop": 99, "target": 101.79},
            {"take": True, "direction": "short", "entry": 100,
             "stop": 99, "target": 98},
        ]
        for verdict_data in invalid_verdicts:
            response = {"candidates": [{"content": {"parts": [
                {"text": json.dumps(verdict_data)},
            ]}}]}
            with self.subTest(verdict=verdict_data), \
                    patch.object(analyst, "_gemini_call", return_value=response):
                self.assertIsNone(
                    analyst.judge_setup(b"", "image/jpeg", "EURUSD", "", 100))


if __name__ == "__main__":
    unittest.main()
