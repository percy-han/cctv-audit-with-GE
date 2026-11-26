"""Unit tests for judge transient-error classification and retry (no network)."""

import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import score_run as sr  # noqa: E402


class _Resp:
    def __init__(self, text):
        self.text = text


class IsTransientJudgeErrorTest(unittest.TestCase):
    def test_json_decode_error_is_transient(self):
        with self.assertRaises(json.JSONDecodeError) as cm:
            json.loads('{"score": 1, "explan')
        self.assertTrue(sr._is_transient_judge_error(cm.exception))

    def test_empty_judge_output_is_transient(self):
        with self.assertRaises(json.JSONDecodeError) as cm:
            json.loads("")
        self.assertTrue(sr._is_transient_judge_error(cm.exception))

    def test_rate_limit_still_transient(self):
        self.assertTrue(sr._is_transient_judge_error(RuntimeError("429 RESOURCE_EXHAUSTED")))

    def test_permanent_error_not_transient(self):
        self.assertFalse(sr._is_transient_judge_error(KeyError("score")))
        self.assertFalse(sr._is_transient_judge_error(RuntimeError("400 INVALID_ARGUMENT")))


class GenaiJudgeFallbackRetryTest(unittest.TestCase):
    def _run(self, side_effect, max_attempts=3):
        from google import genai

        client = mock.MagicMock()
        client.models.generate_content.side_effect = side_effect
        cases = [{"case_id": "c1", "reference": "ref", "response": "resp"}]
        with mock.patch.object(genai, "Client", return_value=client), \
                mock.patch("time.sleep") as sleep:
            out, raw = sr._genai_judge_fallback(
                cases, "proj", "gemini-x", max_attempts=max_attempts, base_delay_sec=0.01)
        return out, raw, client, sleep

    def test_truncated_json_retried_then_succeeds(self):
        out, raw, client, sleep = self._run([
            _Resp('{"score": 1, "explanation": "trunc'),
            _Resp('{"score": 1, "explanation": "hit"}'),
        ])
        self.assertEqual(out, [(1.0, "hit")])
        self.assertIsNone(raw)
        self.assertEqual(client.models.generate_content.call_count, 2)
        sleep.assert_called_once_with(0.01)

    def test_persistent_bad_json_gives_judge_error(self):
        out, _, client, _ = self._run([_Resp("")] * 3, max_attempts=3)
        self.assertEqual(client.models.generate_content.call_count, 3)
        self.assertEqual(len(out), 1)
        self.assertIsNone(out[0][0])
        self.assertTrue(out[0][1].startswith("JUDGE_ERROR: JSONDecodeError"))


if __name__ == "__main__":
    unittest.main()
