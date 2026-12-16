"""API tests for agent orchestration using clearly labelled demo data."""

import unittest
from unittest.mock import patch

from tests.llm_test_safety import disable_external_llm
from app.data.market_research import MarketSnippet

disable_external_llm()

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db.models import Analysis, Evidence, Startup
from app.db.session import Base, get_db
from app.main import app
from app.workflows.service import create_workflow


class AgentApiTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)
        self.db = self.Session()

        self.analysis = Analysis(
            startup_name="DemoCo",
            website="https://demo.ventrix.example",
            industry="Workflow software",
            status="pending",
        )
        self.db.add(self.analysis)
        self.db.commit()
        self.db.refresh(self.analysis)

        def override_db():
            yield self.db

        app.dependency_overrides[get_db] = override_db
        self.client = TestClient(app)

        # Keep API tests deterministic: evidence collection is covered in
        # test_market_research.py, and these tests must not use the network.
        search_patch = patch("app.api.search_market_snippets", return_value=[])
        search_patch.start()
        self.addCleanup(search_patch.stop)

    def tearDown(self):
        app.dependency_overrides.clear()
        self.db.close()
        Base.metadata.drop_all(self.engine)
        self.engine.dispose()

    def add_evidence(self, title, category, text, status="unverified"):
        startup = (
            self.db.query(Startup)
            .filter(Startup.website == "https://demo.ventrix.example")
            .one_or_none()
        )
        if startup is None:
            startup = Startup(
                name="DemoCo",
                website="https://demo.ventrix.example",
                industry="Workflow software",
            )
            self.db.add(startup)
            self.db.flush()

        evidence = Evidence(
            startup_id=startup.id,
            analysis_id=self.analysis.id,
            source_url=(
                "https://demo.ventrix.example/"
                + title.lower().replace(" ", "-")
            ),
            source_title=f"[DEMO] {title}",
            source_category=category,
            extracted_information=f"DEMO DATA ONLY. {text}",
            raw_text=f"DEMO DATA ONLY. {text}",
            verification_status=status,
            related_agent="orchestration_test",
            findings=[],
            source_metadata={"demonstration_data": True},
            content_hash="demo-" + title.lower().replace(" ", "-"),
        )
        self.db.add(evidence)
        self.db.commit()
        self.db.refresh(evidence)
        return evidence

    def add_all_demo_evidence(self):
        self.add_evidence(
            "Seed announcement",
            "financial",
            (
                "DemoCo raised a $1.5 million seed round and reported annual "
                "recurring revenue of $2.4 million."
            ),
            status="verified",
        )
        self.add_evidence(
            "Market brief",
            "marketing",
            (
                "The workflow automation industry has a growing market size "
                "and demand is strongest among mid-sized finance teams."
            ),
            status="verified",
        )
        self.add_evidence(
            "Registry extract",
            "legal",
            (
                "DemoCo is registered in Delaware under company number "
                "1234567."
            ),
            status="verified",
        )

    def test_lists_available_agents(self):
        response = self.client.get("/api/v1/agents")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [item["key"] for item in response.json()],
            ["financial", "marketing", "legal"],
        )

    def test_runs_single_agent(self):
        evidence = self.add_evidence(
            "Seed announcement",
            "financial",
            (
                "DemoCo raised a $1.5 million seed round and reported annual "
                "recurring revenue of $2.4 million."
            ),
            status="verified",
        )

        response = self.client.post(
            f"/api/v1/analyses/{self.analysis.id}/agents/financial/run"
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["agent_name"], "Financial Agent")
        self.assertEqual(payload["analysis_id"], self.analysis.id)
        self.assertEqual(payload["execution_status"], "PARTIAL")
        self.assertIn(
            evidence.id,
            [reference["evidence_id"] for reference in payload["evidence_references"]],
        )

    def test_manual_marketing_run_updates_agent_analysis_results(self):
        evidence = self.add_evidence(
            "Market brief",
            "marketing",
            (
                "The workflow automation industry is forecast to grow at a 12% "
                "CAGR. Demand is strongest among mid-sized finance teams."
            ),
            status="verified",
        )
        workflow = create_workflow(self.db, self.analysis.id)

        run_response = self.client.post(
            f"/api/v1/analyses/{self.analysis.id}/agents/marketing/run"
        )
        self.assertEqual(run_response.status_code, 200)

        statuses = self.client.get(
            f"/api/v1/analyses/{self.analysis.id}/workflow/agents"
        ).json()
        marketing = next(
            item for item in statuses if item["agent_key"] == "marketing"
        )

        self.assertEqual(marketing["status"], "COMPLETED")
        self.assertIsNotNone(marketing["output"])
        self.assertEqual(marketing["output"]["agent_name"], "Marketing Agent")

        findings = {
            item["dimension"]: item
            for item in marketing["output"]["findings"]
        }
        self.assertEqual(
            findings["Market trends"]["evidence_status"], "VERIFIED"
        )
        self.assertIn(
            evidence.id,
            findings["Market trends"]["evidence_references"],
        )

        logs = self.client.get(
            f"/api/v1/analyses/{self.analysis.id}/workflow/logs"
        ).json()
        self.assertTrue(
            any(
                item["event"] == "agent_run_completed"
                and item["agent_key"] == "marketing"
                and item["workflow_id"] == workflow.id
                for item in logs
            )
        )

    def test_marketing_run_collects_market_evidence_before_analysis(self):
        snippets = [
            MarketSnippet(
                url="https://demo.example/reports/market",
                title="[DEMO] Market report",
                snippet=(
                    "The workflow software market is forecast to grow at a "
                    "12% CAGR. Competitors include FlowTech and MarketPro. "
                    "Growth opportunities include new markets."
                ),
            )
        ]

        with patch(
            "app.api.search_market_snippets", return_value=snippets
        ):
            response = self.client.post(
                f"/api/v1/analyses/{self.analysis.id}/agents/marketing/run"
            )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        findings = {
            item["dimension"]: item for item in payload["findings"]
        }
        self.assertNotEqual(findings["Competitor analysis"]["risk_level"], "UNKNOWN")
        self.assertNotEqual(findings["Market trends"]["risk_level"], "UNKNOWN")

        stored = (
            self.db.query(Evidence)
            .filter(
                Evidence.analysis_id == self.analysis.id,
                Evidence.source_url == snippets[0].url,
            )
            .one_or_none()
        )
        self.assertIsNotNone(stored)
        self.assertEqual(stored.source_category, "marketing")
        self.assertEqual(stored.verification_status, "unverified")

    def test_accepts_related_agent_alias(self):
        self.add_evidence(
            "Market brief",
            "marketing",
            (
                "The workflow automation industry has a growing market size "
                "and demand is strongest among mid-sized finance teams."
            ),
            status="verified",
        )

        response = self.client.post(
            f"/api/v1/analyses/{self.analysis.id}/agents/"
            "market_analysis_agent/run"
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["agent_name"], "Marketing Agent")

    def test_runs_all_agents_and_reuses_startup(self):
        self.add_all_demo_evidence()

        first = self.client.post(
            f"/api/v1/analyses/{self.analysis.id}/agents/run"
        )
        second = self.client.post(
            f"/api/v1/analyses/{self.analysis.id}/agents/run"
        )

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        payload = first.json()
        self.assertEqual(payload["analysis_id"], self.analysis.id)
        self.assertGreater(payload["startup_id"], 0)
        self.assertEqual(
            [output["agent_name"] for output in payload["outputs"]],
            ["Financial Agent", "Marketing Agent", "Legal Agent"],
        )
        self.assertEqual(self.db.query(Startup).count(), 1)
        self.assertEqual(
            {output["analysis_id"] for output in payload["outputs"]},
            {self.analysis.id},
        )

    def test_batch_can_select_agents(self):
        self.add_all_demo_evidence()

        response = self.client.post(
            f"/api/v1/analyses/{self.analysis.id}/agents/run",
            params=[("agents", "financial"), ("agents", "legal")],
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [output["agent_name"] for output in response.json()["outputs"]],
            ["Financial Agent", "Legal Agent"],
        )

    def test_unknown_agent_returns_404(self):
        response = self.client.post(
            f"/api/v1/analyses/{self.analysis.id}/agents/unknown/run"
        )

        self.assertEqual(response.status_code, 404)
        self.assertIn("Supported agents", response.json()["detail"])

    def test_missing_analysis_returns_404(self):
        response = self.client.post(
            "/api/v1/analyses/999999/agents/financial/run"
        )

        self.assertEqual(response.status_code, 404)
        self.assertIn("was not found", response.json()["detail"])
