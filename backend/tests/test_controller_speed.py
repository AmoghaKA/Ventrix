"""Regression tests for fast controller assessment fallback."""

import unittest
from types import SimpleNamespace

from app.agents.controller import ControllerAgent
from app.schemas.controller import ControllerAssessment


class FailingGateway:
    def __init__(self):
        self.calls = 0

    async def generate(self, **kwargs):
        self.calls += 1
        raise RuntimeError("all providers unavailable")


class FakeController:
    def __init__(self, gateway):
        self.llm = gateway

    def _fallback_assessment(
        self,
        analysis,
        specialist_outputs,
        specialist_errors,
        verification,
    ):
        return ControllerAssessment(summary="evidence-backed fallback")


class ControllerSpeedTests(unittest.IsolatedAsyncioTestCase):
    async def test_assessment_uses_one_gateway_call_then_fallback(self):
        gateway = FailingGateway()
        analysis = SimpleNamespace(
            startup_name="DemoCo",
            website="https://demo.example",
            industry="Software",
            country="US",
        )
        startup = SimpleNamespace(name="DemoCo")

        result = await ControllerAgent._assess(
            FakeController(gateway),
            analysis,
            startup,
            {},
            {},
            None,
        )

        self.assertEqual(gateway.calls, 1)
        self.assertEqual(result.summary, "evidence-backed fallback")


if __name__ == "__main__":
    unittest.main()
