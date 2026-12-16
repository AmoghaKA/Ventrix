"""Tests for LLM gateway API endpoints."""

import unittest

from fastapi.testclient import TestClient
from tests.llm_test_safety import disable_external_llm

disable_external_llm()

from app.main import app


class LLMApiTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    def test_providers_endpoint(self):
        res = self.client.get("/api/llm/providers")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertIn("providers", data)
        self.assertIn("priority_order", data)
        names = [p["name"] for p in data["providers"]]
        self.assertIn("Google Gemini", names)
        self.assertIn("NVIDIA Nemotron", names)
        self.assertIn("Mistral", names)
        # No secrets exposed
        for p in data["providers"]:
            self.assertNotIn("api_key", p)
            self.assertNotIn("secret", str(p).lower())

    def test_health_endpoint(self):
        res = self.client.get("/api/llm/health")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertIn("status", data)
        self.assertIn("required_providers", data)
        self.assertEqual(len(data["required_providers"]), 3)
        # Ensure order is Gemini, NVIDIA Nemotron, Mistral by priority
        ordered = [p["name"] for p in data["required_providers"]]
        self.assertEqual(ordered, ["Google Gemini", "NVIDIA Nemotron", "Mistral"])

    def test_fallback_history_endpoint(self):
        res = self.client.get("/api/llm/fallback-history")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertIn("count", data)
        self.assertIn("events", data)

    def test_usage_endpoint(self):
        res = self.client.get("/api/llm/usage")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertIn("total_requests", data)
        self.assertIn("providers", data)
        self.assertIn("analysis_usage", data)
        # analysis limit must be present
        self.assertIn("max_analyses", data["analysis_usage"])


if __name__ == "__main__":
    unittest.main()
