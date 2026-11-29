"""Tests for openrouter_meter response parsing."""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from helm_monitor import openrouter_meter


class TestMeter(unittest.TestCase):

    def test_basic_parse(self):
        """Parse a standard OR response with usage."""
        resp = {
            "id": "gen-abc123",
            "model": "google/gemini-2.5-flash",
            "choices": [{"message": {"role": "assistant", "content": "Hello"}}],
            "usage": {
                "prompt_tokens": 1200,
                "completion_tokens": 340,
                "total_tokens": 1540,
            },
        }
        rec = openrouter_meter.parse(resp, agent_name="vp-email", model_name="google/gemini-2.5-flash")
        self.assertEqual(rec.prompt_tokens, 1200)
        self.assertEqual(rec.completion_tokens, 340)
        self.assertEqual(rec.total_tokens, 1540)
        self.assertEqual(rec.generation_id, "gen-abc123")
        self.assertEqual(rec.agent_name, "vp-email")
        self.assertTrue(rec.success)

    def test_web_search_enabled_not_invoked(self):
        """9.3: Request includes web_search tool but model didn't use it."""
        payload = {"tools": [{"type": "openrouter:web_search"}]}
        resp = {
            "model": "test",
            "usage": {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150},
        }
        rec = openrouter_meter.parse(resp, request_payload=payload)
        self.assertTrue(rec.web_search_enabled)
        self.assertFalse(rec.web_search_invoked)
        self.assertEqual(rec.web_search_requests, 0)

    def test_web_search_invoked(self):
        """9.4: Request includes web_search and model used it twice."""
        payload = {"tools": [{"type": "openrouter:web_search"}]}
        resp = {
            "model": "test",
            "usage": {
                "prompt_tokens": 100,
                "completion_tokens": 50,
                "total_tokens": 150,
                "server_tool_use": {"web_search_requests": 2},
            },
        }
        rec = openrouter_meter.parse(resp, request_payload=payload)
        self.assertTrue(rec.web_search_enabled)
        self.assertTrue(rec.web_search_invoked)
        self.assertEqual(rec.web_search_requests, 2)

    def test_missing_usage(self):
        """9.5: Response without usage object — no crash, tokens=0."""
        resp = {"model": "test"}
        rec = openrouter_meter.parse(resp, agent_name="test")
        self.assertEqual(rec.prompt_tokens, 0)
        self.assertEqual(rec.completion_tokens, 0)
        self.assertEqual(rec.total_tokens, 0)
        self.assertTrue(rec.success)

    def test_missing_cost(self):
        """9.6: Response has tokens but no cost → estimated."""
        resp = {
            "model": "test",
            "usage": {"prompt_tokens": 500, "completion_tokens": 100, "total_tokens": 600},
        }
        rec = openrouter_meter.parse(resp)
        self.assertAlmostEqual(rec.cost_usd, 0.0)
        self.assertEqual(rec.cost_source, "estimated")

    def test_prompt_preview(self):
        """Prompt preview captures first 200 chars of last user message."""
        payload = {
            "messages": [
                {"role": "system", "content": "You are helpful"},
                {"role": "user", "content": "A" * 300},
            ]
        }
        resp = {"model": "test", "usage": {}}
        rec = openrouter_meter.parse(resp, request_payload=payload)
        self.assertEqual(len(rec.prompt_preview), 200)

    def test_generation_id_from_header(self):
        """Generation ID from X-Request-Id header when not in body."""
        resp = {"model": "test", "usage": {}}
        headers = {"X-Request-Id": "gen-from-header"}
        rec = openrouter_meter.parse(resp, response_headers=headers)
        self.assertEqual(rec.generation_id, "gen-from-header")

    def test_garbage_response(self):
        """Totally broken response — still returns a record, no crash."""
        rec = openrouter_meter.parse(None, agent_name="test", success=False, error_text="garbage")
        self.assertFalse(rec.success)
        self.assertEqual(rec.error_text, "garbage")
        self.assertEqual(rec.prompt_tokens, 0)


if __name__ == "__main__":
    unittest.main()
