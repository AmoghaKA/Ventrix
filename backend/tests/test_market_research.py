"""Tests for public market evidence collection and sparse-evidence runs.

All source data below is fictional and marked "[DEMO]".
"""

import unittest
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.agents import MarketingAgent, RiskLevel
from app.data.market_research import (
    MarketSnippet,
    parse_search_results,
    search_market_snippets,
    store_market_snippets,
)
from app.data.retrieval import RetrievedSource
from app.db.models import Analysis, Evidence, Startup
from app.db.session import Base

DEMO_HTML = """
<html><body>
<a href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fdemo.example%2Fmarket&amp;rut=abc"
   class='result-link'>[DEMO] Market brief</a>
<td class='result-snippet'>The [DEMO] industry is forecast to grow.</td>
</body></html>
"""


class MarketResearchTests(unittest.TestCase):
    def test_parse_search_results_reads_link_title_and_snippet(self):
        results = parse_search_results(DEMO_HTML)

        self.assertEqual(len(results), 1)
        href, title, snippet = results[0]
        self.assertIn("uddg=https%3A%2F%2Fdemo.example%2Fmarket", href)
        self.assertEqual(title, "[DEMO] Market brief")
        self.assertEqual(snippet, "The [DEMO] industry is forecast to grow.")

    def test_search_market_snippets_decodes_result_url(self):
        source = RetrievedSource(
            url="https://lite.duckduckgo.com/lite/?q=demo",
            final_url="https://lite.duckduckgo.com/lite/?q=demo",
            status_code=200,
            content_type="text/html",
            content=DEMO_HTML,
        )

        with patch(
            "app.data.market_research.PublicDataRetriever.fetch_url",
            return_value=(source, None),
        ):
            snippets = search_market_snippets(
                startup_name="DemoCo",
                industry="Workflow software",
                website="https://demo.example",
            )

        self.assertEqual(len(snippets), 1)
        self.assertEqual(snippets[0].url, "https://demo.example/market")
        self.assertEqual(snippets[0].title, "[DEMO] Market brief")

    def test_search_market_snippets_skips_irrelevant_results(self):
        html = (
            "<a href='https://demo.example/pictures' class='result-link'>"
            "Cat pictures</a>"
            "<td class='result-snippet'>A gallery of delightful cats.</td>"
        )
        source = RetrievedSource(
            url="https://lite.duckduckgo.com/lite/?q=demo",
            final_url="https://lite.duckduckgo.com/lite/?q=demo",
            status_code=200,
            content_type="text/html",
            content=html,
        )

        with patch(
            "app.data.market_research.PublicDataRetriever.fetch_url",
            return_value=(source, None),
        ):
            snippets = search_market_snippets(startup_name="DemoCo")

        self.assertEqual(snippets, [])


class SparseEvidenceMarketingTests(unittest.IsolatedAsyncioTestCase):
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
            website="https://demo.example",
            industry="Workflow software",
            country="United States",
            status="completed",
        )
        self.db.add(self.analysis)
        self.db.commit()
        self.db.refresh(self.analysis)

        self.startup = Startup(
            name="DemoCo",
            website="https://demo.example",
            industry="Workflow software",
        )
        self.db.add(self.startup)
        self.db.commit()
        self.db.refresh(self.startup)

    def tearDown(self):
        self.db.close()
        Base.metadata.drop_all(self.engine)
        self.engine.dispose()

    def add_sparse_evidence(self):
        """Mimic a real analysis with only a homepage and a settings page."""

        for title, url, text, category in (
            (
                "Online shopping site",
                "https://demo.example/",
                "[DEMO] Online Shopping in United States. "
                "Buy mobiles, books and shoes. Free shipping available.",
                "company",
            ),
            (
                "Change language settings",
                "https://demo.example/settings/language",
                "[DEMO] Choose your preferred language.",
                "marketing",
            ),
        ):
            self.db.add(
                Evidence(
                    startup_id=self.startup.id,
                    analysis_id=self.analysis.id,
                    source_url=url,
                    source_title=title,
                    source_category=category,
                    extracted_information=text,
                    raw_text=text,
                    verification_status="verified",
                    related_agent="company_research_agent",
                    findings=[],
                    source_metadata={"demonstration_data": True},
                    content_hash=f"demo-{url}",
                )
            )
        self.db.commit()

    def store_demo_snippets(self):
        snippets = [
            MarketSnippet(
                url="https://demo.example/reports/industry",
                title="[DEMO] Industry outlook",
                snippet=(
                    "The workflow software market is forecast to grow at a "
                    "12% CAGR and online shopping demand is rising."
                ),
            ),
            MarketSnippet(
                url="https://demo.example/reports/customers",
                title="[DEMO] Customer brief",
                snippet=(
                    "DemoCo customers are mid-market finance teams in the "
                    "United States."
                ),
            ),
            MarketSnippet(
                url="https://demo.example/reports/competitors",
                title="[DEMO] Competitive landscape",
                snippet=(
                    "Competitors include FlowTech and MarketPro. DemoCo is a "
                    "market leader with a proprietary differentiation and a "
                    "clear competitive advantage."
                ),
            ),
            MarketSnippet(
                url="https://demo.example/reports/growth",
                title="[DEMO] Growth brief",
                snippet=(
                    "Growth opportunities include expansion into new markets "
                    "and strategic partnerships."
                ),
            ),
        ]
        return snippets

    async def test_market_snippets_turn_sparse_evidence_into_assessed_dimensions(self):
        self.add_sparse_evidence()

        before = await MarketingAgent(self.db).execute(
            self.startup.id,
            {"analysis_id": self.analysis.id},
        )
        unknown_before = {
            item.dimension
            for item in before.findings
            if item.risk_level == RiskLevel.UNKNOWN
        }
        self.assertTrue(unknown_before)

        snippets = self.store_demo_snippets()
        stored = store_market_snippets(
            self.db, self.analysis, self.startup, snippets
        )
        self.assertEqual(stored, 4)
        self.assertEqual(
            store_market_snippets(
                self.db, self.analysis, self.startup, snippets
            ),
            0,
        )

        after = await MarketingAgent(self.db).execute(
            self.startup.id,
            {"analysis_id": self.analysis.id},
        )

        findings = {
            item.dimension: item
            for item in after.findings
            if item.dimension != "Missing market information"
        }
        self.assertEqual(len(findings), 8)
        for dimension, finding in findings.items():
            self.assertNotEqual(
                finding.risk_level,
                RiskLevel.UNKNOWN,
                f"{dimension} is still UNKNOWN after market evidence was added",
            )
            self.assertNotEqual(
                finding.evidence_status.value,
                "unavailable",
                f"{dimension} still has no supporting evidence",
            )

        research_urls = {item.url for item in snippets}
        marketing_evidence = (
            self.db.query(Evidence)
            .filter(
                Evidence.analysis_id == self.analysis.id,
                Evidence.source_url.in_(research_urls),
            )
            .all()
        )
        self.assertEqual(len(marketing_evidence), 4)
        self.assertTrue(
            all(item.verification_status == "unverified" for item in marketing_evidence)
        )
