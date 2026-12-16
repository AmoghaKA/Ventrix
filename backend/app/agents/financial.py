"""Evidence-grounded financial assessment and deterministic metric reporting."""

from __future__ import annotations

import json
import re
from datetime import date
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.agents.evidence_agent import DimensionSpec, EvidenceAgent
from app.core.config import settings
from app.agents.output import (
    AgentFinding,
    AgentOutput,
    EvidenceReference,
    EvidenceStatus,
    ExecutionStatus,
    RiskLevel,
)
from app.financial import (
    CalculationKey,
    FinancialCalculationResult,
    FinancialMetricKey,
    FinancialPeriodType,
    FinancialExtractionResult,
    calculate_financial_metrics,
    extract_financials,
)
from app.llm.gateway import LLMResponse, llm_gateway


_DIMENSIONS = (
    "Funding history",
    "Revenue",
    "Profitability",
    "Cash flow",
    "Liquidity",
    "Debt and liabilities",
    "Financial strengths",
    "Financial risks",
)
_MAX_PROMPT_EVIDENCE = 20
_MAX_PROMPT_METRICS = 60
_MAX_PROMPT_CALCULATIONS = 40
_MAX_SOURCE_EXCERPT = 900
# Leave room for the fixed instruction prefix so the complete gateway prompt
# remains below the 18,000 character budget.
_MAX_PROMPT_CHARS = 15_000
_NUMBER_TOKEN = re.compile(r"(?<![A-Za-z])(?:[$€£₹]\s*)?[+-]?\d[\d,]*(?:\.\d+)?\s*%?(?![A-Za-z])")
_NUMBER_WORD = re.compile(r"\b(?:zero|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety|hundred|thousand|million|billion|trillion|half|quarter|dozen)\b", re.I)
_NEGATION = re.compile(r"\b(?:no|not|without|never|none|neither|lack(?:s|ing)?|unable|cannot|can't|didn't|doesn't|isn't|aren't|wasn't|weren't)\b", re.I)
_DIMENSION_METRICS = {
    "Funding history": {
        FinancialMetricKey.FUNDING_RAISED, FinancialMetricKey.FUNDING_ROUND,
        FinancialMetricKey.FUNDING_DATE, FinancialMetricKey.FUNDING_STAGE,
        FinancialMetricKey.NAMED_INVESTORS,
    },
    "Revenue": {FinancialMetricKey.REVENUE},
    "Profitability": {
        FinancialMetricKey.REVENUE, FinancialMetricKey.COST_OF_REVENUE,
        FinancialMetricKey.GROSS_PROFIT, FinancialMetricKey.OPERATING_EXPENSES,
        FinancialMetricKey.OPERATING_INCOME, FinancialMetricKey.EBITDA,
        FinancialMetricKey.NET_INCOME, FinancialMetricKey.NET_LOSS,
    },
    "Cash flow": {
        FinancialMetricKey.REVENUE, FinancialMetricKey.OPERATING_CASH_FLOW,
        FinancialMetricKey.INVESTING_CASH_FLOW, FinancialMetricKey.FINANCING_CASH_FLOW,
        FinancialMetricKey.CAPITAL_EXPENDITURE, FinancialMetricKey.FREE_CASH_FLOW,
    },
    "Liquidity": {
        FinancialMetricKey.CASH_AND_EQUIVALENTS, FinancialMetricKey.CURRENT_ASSETS,
        FinancialMetricKey.CURRENT_LIABILITIES, FinancialMetricKey.TOTAL_ASSETS,
    },
    "Debt and liabilities": {
        FinancialMetricKey.SHORT_TERM_DEBT, FinancialMetricKey.LONG_TERM_DEBT,
        FinancialMetricKey.TOTAL_DEBT, FinancialMetricKey.TOTAL_LIABILITIES,
        FinancialMetricKey.SHAREHOLDERS_EQUITY, FinancialMetricKey.TOTAL_ASSETS,
    },
}
_ALL_METRICS = set(FinancialMetricKey)
_DIMENSION_METRICS["Financial strengths"] = _ALL_METRICS
_DIMENSION_METRICS["Financial risks"] = _ALL_METRICS
_DIMENSION_CALCULATIONS = {
    "Funding history": set(),
    "Revenue": {CalculationKey.ANNUAL_REVENUE_GROWTH},
    "Profitability": {
        CalculationKey.GROSS_PROFIT_MARGIN, CalculationKey.OPERATING_PROFIT_MARGIN,
        CalculationKey.NET_PROFIT_MARGIN, CalculationKey.EBITDA_MARGIN,
    },
    "Cash flow": {
        CalculationKey.OPERATING_CASH_FLOW_MARGIN, CalculationKey.FREE_CASH_FLOW_MARGIN,
        CalculationKey.FREE_CASH_FLOW,
    },
    "Liquidity": {
        CalculationKey.CURRENT_RATIO, CalculationKey.CASH_RATIO,
        CalculationKey.NET_WORKING_CAPITAL,
    },
    "Debt and liabilities": {
        CalculationKey.DEBT_TO_EQUITY_RATIO, CalculationKey.LIABILITIES_TO_ASSETS_RATIO,
    },
}
_ALL_CALCULATIONS = set(CalculationKey)
_DIMENSION_CALCULATIONS["Financial strengths"] = _ALL_CALCULATIONS
_DIMENSION_CALCULATIONS["Financial risks"] = _ALL_CALCULATIONS
_DIMENSION_SUPPORT_TERMS = {
    "Funding history": {"fund", "funding", "raise", "raised", "round", "investor", "seed", "series", "grant", "capital"},
    "Revenue": {"revenue", "sales", "turnover", "arr", "mrr", "booking"},
    "Profitability": {"profit", "profitable", "margin", "ebitda", "income", "loss", "earning", "expense"},
    "Cash flow": {"cash", "flow", "burn", "runway", "capex", "operating", "investing", "financing"},
    "Liquidity": {"liquidity", "cash", "current", "asset", "liability", "working", "ratio"},
    "Debt and liabilities": {"debt", "liability", "loan", "borrow", "obligation", "convertible", "equity", "asset"},
    "Financial strengths": {"revenue", "profit", "cash", "flow", "debt", "liability", "funding", "margin", "asset", "income"},
    "Financial risks": {"revenue", "profit", "cash", "flow", "debt", "liability", "funding", "margin", "risk", "loss", "default", "insolvent"},
}
_CLAIM_TERMS = {
    "revenue", "sales", "turnover", "arr", "mrr", "booking", "profit", "profitable",
    "margin", "ebitda", "income", "loss", "earning", "expense", "cash", "flow", "burn",
    "runway", "capex", "liquidity", "current", "asset", "liability", "debt", "loan",
    "borrow", "obligation", "convertible", "equity", "fund", "funding", "raise", "raised",
    "round", "investor", "seed", "series", "grant", "capital", "growth", "grow", "decline",
    "increase", "decrease", "positive", "negative", "forecast", "actual", "target", "risk",
    "default", "insolvent", "bankruptcy", "working", "ratio", "strong", "weak", "deficit",
    "improve", "improved", "improving", "stable", "deteriorate", "deteriorated", "deteriorating",
    "shortfall", "overdue", "covenant", "concentration", "exposure", "volatility",
    "severe", "significant", "substantial", "rapid", "sharp",
    "double", "doubled", "triple", "tripled", "surge", "surged", "soar", "soared",
    "accelerate", "accelerated", "stagnant", "flat", "worsen", "worsened",
}
_RISK_MARKERS = {"debt", "liability", "loan", "borrow", "loss", "decline", "negative", "burn", "default", "overdue", "insolvent", "bankruptcy", "deficit", "shortfall", "covenant", "risk", "exposure", "weak", "liquidity"}
_HIGH_RISK_MARKERS = {"loss", "decline", "negative", "burn", "default", "overdue", "insolvent", "bankruptcy", "deficit", "shortfall", "covenant", "insufficient"}
_CRITICAL_RISK_MARKERS = {"default", "insolvent", "bankruptcy", "fraud", "going concern"}
_STRENGTH_MARKERS = {"profitable", "profit", "positive", "growth", "grow", "strong", "stable", "margin", "efficient"}
_CLAIM_STOPWORDS = {"a", "an", "and", "are", "as", "at", "be", "by", "for", "from", "has", "have", "in", "is", "it", "of", "on", "or", "the", "to", "was", "were", "with", "may", "could", "should", "appears", "indicates", "suggests", "reported", "reports", "report", "source", "evidence", "available", "information", "assessment", "review", "request", "primary", "statement", "statements", "company", "startup", "financial", "item", "items", "supported", "supporting", "support", "supports", "this", "that", "cited", "discuss", "discusses", "states", "describes", "including", "include", "includes", "remains", "remain", "material", "performance", "checked", "records", "limited", "conclusion", "conclusions", "position", "findings", "finding", "history", "calculation", "calculations", "calculated", "uses", "used", "based", "derived", "underlying", "reported", "available", "summary", "overall", "financials", "reviewed", "provides", "provided", "show", "shows", "indicate", "indicating"}


class EvidenceSupport(BaseModel):
    """An exact source excerpt attached to a specific stored evidence record."""

    model_config = ConfigDict(extra="forbid")

    evidence_id: int = Field(gt=0)
    excerpt: str = Field(min_length=12, max_length=1200)


class FinancialDimensionAssessment(BaseModel):
    """LLM interpretation that can point only to supplied source IDs and keys."""

    model_config = ConfigDict(extra="forbid")

    dimension: str
    summary: str = Field(min_length=1, max_length=1200)
    explanation: str = Field(min_length=1, max_length=3000)
    risk_level: RiskLevel
    evidence_ids: List[int] = Field(default_factory=list)
    supporting_evidence: List["EvidenceSupport"] = Field(default_factory=list)
    metric_keys: List[FinancialMetricKey] = Field(default_factory=list)
    calculation_keys: List[CalculationKey] = Field(default_factory=list)
    investor_impact: str = Field(min_length=1, max_length=1200)

    @model_validator(mode="after")
    def validate_dimension(self):
        if self.dimension not in _DIMENSIONS:
            raise ValueError("unknown financial dimension")
        if len(set(self.evidence_ids)) != len(self.evidence_ids):
            raise ValueError("duplicate evidence ID")
        if len(set(self.metric_keys)) != len(self.metric_keys):
            raise ValueError("duplicate metric key")
        if len(set(self.calculation_keys)) != len(self.calculation_keys):
            raise ValueError("duplicate calculation key")
        return self


class FinancialAssessmentConcern(BaseModel):
    model_config = ConfigDict(extra="forbid")

    summary: str = Field(min_length=1, max_length=1200)
    dimension: str
    evidence_ids: List[int] = Field(min_length=1)
    supporting_evidence: List["EvidenceSupport"] = Field(min_length=1)
    metric_keys: List[FinancialMetricKey] = Field(default_factory=list)
    calculation_keys: List[CalculationKey] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_dimension(self):
        if self.dimension not in _DIMENSIONS:
            raise ValueError("unknown concern dimension")
        return self


class FinancialMissingInformation(BaseModel):
    """Missing items represented only by deterministic Phase 3/4 keys."""

    model_config = ConfigDict(extra="forbid")

    metric_keys: List[FinancialMetricKey] = Field(default_factory=list)
    unavailable_calculation_keys: List[CalculationKey] = Field(default_factory=list)
    ambiguous_calculation_keys: List[CalculationKey] = Field(default_factory=list)


class FinancialAssessmentResponse(BaseModel):
    """Structured, reference-only assessment; it has no fields for new figures."""

    model_config = ConfigDict(extra="forbid")

    overall_summary: str = Field(min_length=1, max_length=2500)
    overall_risk: RiskLevel
    investor_impact: str = Field(min_length=1, max_length=1500)
    key_financial_concerns: List[FinancialAssessmentConcern] = Field(default_factory=list, max_length=20)
    overall_supporting_evidence: List[EvidenceSupport] = Field(default_factory=list)
    missing_information: FinancialMissingInformation = Field(default_factory=FinancialMissingInformation)
    recommended_investor_next_steps: List[str] = Field(default_factory=list, max_length=20)
    dimensions: List[FinancialDimensionAssessment] = Field(min_length=8, max_length=8)

    @model_validator(mode="after")
    def require_all_dimensions_once(self):
        names = [item.dimension for item in self.dimensions]
        if set(names) != set(_DIMENSIONS) or len(set(names)) != len(_DIMENSIONS):
            raise ValueError("response must contain each financial dimension exactly once")
        return self


class FinancialAgent(EvidenceAgent):
    """Financial assessment using extracted evidence and calculated metrics."""

    AGENT_NAME = "Financial Agent"
    MISSING_LABEL = "Missing financial information"
    RELEVANT_CATEGORIES = ("financial", "company")
    CAVEAT = (
        "Public statements are not audited financial statements. Findings are "
        "limited to the cited evidence; no missing financial figure is estimated."
    )
    # Conservative screening cutoffs. These are investor-review heuristics,
    # not universal definitions of financial health or distress. Callers may
    # override individual values through ``deterministic_thresholds``.
    DETERMINISTIC_THRESHOLDS = {
        "strong_gross_margin_pct": Decimal("40"),
        "strong_operating_margin_pct": Decimal("15"),
        "strong_net_margin_pct": Decimal("10"),
        "weak_current_ratio": Decimal("1"),
        "low_cash_ratio": Decimal("0.2"),
        "high_debt_to_equity": Decimal("1"),
        "severe_debt_to_equity": Decimal("2"),
        "high_liabilities_to_assets_pct": Decimal("75"),
        "severe_liabilities_to_assets_pct": Decimal("90"),
        "severe_revenue_decline_pct": Decimal("-20"),
    }
    DIMENSION_SPECS: Tuple[DimensionSpec, ...] = tuple(
        DimensionSpec(name=name, keywords=(), preferred_categories=("financial",))
        for name in _DIMENSIONS
    )

    def __init__(
        self,
        db=None,
        gateway=None,
        deterministic_thresholds=None,
        *,
        enable_llm: Optional[bool] = None,
    ) -> None:
        super().__init__(db)
        self.gateway = gateway or llm_gateway
        self.deterministic_thresholds = dict(self.DETERMINISTIC_THRESHOLDS)
        for name, value in (deterministic_thresholds or {}).items():
            if name not in self.deterministic_thresholds:
                raise ValueError(f"Unknown deterministic financial threshold: {name}")
            self.deterministic_thresholds[name] = Decimal(str(value))
        if enable_llm is None:
            # Explicit test/caller gateways still exercise the LLM path; the
            # production default is deterministic and fast.
            enable_llm = gateway is not None or settings.FINANCIAL_LLM_ENABLED
        self.enable_llm = bool(enable_llm)

    async def run(self, startup_id: int, context: Optional[Dict[str, Any]] = None) -> AgentOutput:
        try:
            analysis_id = self._analysis_id(context)
            evidence = self._load_evidence(startup_id, analysis_id, context)
            # The database path is analysis-scoped. Apply the same check to
            # caller-supplied context so another analysis cannot be cited.
            evidence = [
                item for item in evidence
                if self._safe_int(self._evidence_value(item, "analysis_id")) == analysis_id
                and (
                    self._evidence_value(item, "startup_id") in (None, "")
                    or self._safe_int(self._evidence_value(item, "startup_id")) == startup_id
                )
            ]
            extraction, calculations, pipeline_error = self._extract_and_calculate(evidence)
            requested_fiscal_year = self._requested_year(context, extraction.metrics)
            selected_metrics = self._period_metrics(extraction.metrics, requested_fiscal_year)
            _, selected_unavailable, selected_ambiguous = self._period_calculations(
                calculations, requested_fiscal_year
            )
            llm_failure = None
            assessment = None
            if self.enable_llm:
                prompt, allowed_ids, metric_provenance, calculation_provenance = self._build_prompt(
                    evidence,
                    extraction,
                    calculations,
                    fiscal_year=requested_fiscal_year,
                )
                try:
                    response: LLMResponse = await self.gateway.generate(
                        prompt=prompt,
                        agent_name=self.name,
                        response_schema=FinancialAssessmentResponse,
                        max_tokens=1200,
                    )
                    if response.provider == "Mock LLM":
                        raise ValueError("Mock provider output is not an assessment")
                    assessment = response.parsed
                    if assessment is None:
                        raise ValueError("LLM returned no validated financial assessment")
                    self._validate_references(
                        assessment,
                        allowed_ids,
                        metric_provenance,
                        calculation_provenance,
                        evidence,
                        set(FinancialMetricKey) - {item.metric_key for item in selected_metrics},
                        {item.calculation_key for item in selected_unavailable},
                        {item.calculation_key for item in selected_ambiguous},
                    )
                except Exception as exc:  # Provider or response errors must not stop analysis.
                    self.logger.warning(
                        "Financial assessment unavailable (error_type=%s)",
                        type(exc).__name__,
                    )
                    llm_failure = "LLM interpretation was unavailable or did not pass validation."
                    assessment = None
            else:
                llm_failure = (
                    "LLM interpretation was unavailable (skipped for fast, "
                    "deterministic reporting)."
                )

            return self._assemble_output(
                analysis_id,
                evidence,
                extraction,
                calculations,
                assessment,
                llm_failure,
                pipeline_error,
                requested_fiscal_year,
            )
        except Exception as exc:
            self.logger.error("Agent %s failed: %s", self.name, exc)
            return self._error_output(context, exc)

    @staticmethod
    def _safe_int(value: Any) -> Optional[int]:
        try:
            return int(value) if value is not None else None
        except (TypeError, ValueError):
            return None

    def _extract_and_calculate(
        self, evidence: List[Any]
    ) -> Tuple[FinancialExtractionResult, FinancialCalculationResult, Optional[str]]:
        try:
            extraction = extract_financials(evidence)
        except Exception as exc:  # A single malformed source must not abort the workflow.
            self.logger.warning("Financial extraction failed: %s", exc)
            extraction = FinancialExtractionResult()
            return extraction, FinancialCalculationResult(), "Financial extraction could not process the retrieved evidence."
        try:
            calculations = calculate_financial_metrics(extraction.metrics)
        except Exception as exc:
            self.logger.warning("Financial calculations failed: %s", exc)
            calculations = FinancialCalculationResult()
            return extraction, calculations, "Financial calculations could not be completed."
        return extraction, calculations, None

    def _build_prompt(
        self,
        evidence: List[Any],
        extraction: FinancialExtractionResult,
        calculations: FinancialCalculationResult,
        *,
        fiscal_year: Optional[int] = None,
    ) -> Tuple[
        str,
        set[int],
        Dict[FinancialMetricKey, List[Any]],
        Dict[CalculationKey, List[Any]],
    ]:
        fiscal_year = fiscal_year or self._requested_year(None, extraction.metrics)
        selected_metrics = self._period_metrics(extraction.metrics, fiscal_year)
        selected_calculated, selected_unavailable, selected_ambiguous = self._period_calculations(
            calculations, fiscal_year
        )
        relevant_calculations = selected_calculated + selected_unavailable + selected_ambiguous

        metric_rows = []
        metric_identity = set()
        for metric in selected_metrics:
            identity = (
                metric.metric_key,
                self._metric_period_identity(metric),
                metric.normalized_value,
                metric.text_value,
                metric.source_evidence_id,
            )
            if identity in metric_identity:
                continue
            metric_identity.add(identity)
            metric_rows.append({
                "source_evidence_id": metric.source_evidence_id,
                "metric_key": metric.metric_key.value,
                "original_metric_label": metric.original_metric_label,
                "reported_value": metric.original_numeric_value,
                "text_value": metric.text_value,
                "normalized_value": str(metric.normalized_value) if metric.normalized_value is not None else None,
                "currency_code": metric.currency_code,
                "unit_scale": metric.original_unit_scale,
                "normalized_unit": metric.normalized_unit,
                "period": metric.reporting_period_label,
                "period_type": metric.period_type.value if metric.period_type else None,
                "period_start_date": metric.period_start_date.isoformat() if metric.period_start_date else None,
                "period_end_date": metric.period_end_date.isoformat() if metric.period_end_date else None,
                "fiscal_year": metric.fiscal_year,
                "statement_type": metric.statement_type.value,
                "actuality": metric.actuality,
                "evidence_status": metric.evidence_verification_status,
                "excerpt": metric.supporting_excerpt[:200],
            })
            if len(metric_rows) >= _MAX_PROMPT_METRICS:
                break

        source_by_id: Dict[int, Dict[str, Any]] = {}
        evidence_by_id = {
            self._safe_int(self._evidence_value(item, "id")): item
            for item in evidence
            if self._safe_int(self._evidence_value(item, "id"))
        }

        def add_source_excerpt(evidence_id: int, excerpt: str) -> None:
            source = evidence_by_id.get(evidence_id)
            if source is None or not excerpt:
                return
            row = source_by_id.setdefault(evidence_id, {
                "evidence_id": evidence_id,
                "source_title": str(self._evidence_value(source, "source_title") or "")[:120],
                "source_url": str(self._evidence_value(source, "source_url") or "")[:500],
                "excerpts": [],
            })
            normalized = self._normalize_quote(excerpt)
            if normalized and all(self._normalize_quote(item) != normalized for item in row["excerpts"]):
                row["excerpts"].append(excerpt[:240])

        for metric in selected_metrics:
            add_source_excerpt(metric.source_evidence_id, metric.supporting_excerpt)
        for calculation in relevant_calculations:
            for item in calculation.input_metrics:
                add_source_excerpt(item.source_evidence_id, item.supporting_excerpt)

        # Preserve a small amount of relevant narrative evidence for disclosures
        # such as funding, contingencies, and business context not represented by a metric.
        narrative_terms = (
            "funding", "funded", "financing", "investor", "capital", "debt", "liquidity",
            "going concern", "covenant", "cash flow", "revenue", "profit", "loss",
        )
        for evidence_id, source in evidence_by_id.items():
            if evidence_id in source_by_id or len(source_by_id) >= _MAX_PROMPT_EVIDENCE:
                continue
            text = self._evidence_text(source)
            if not any(term in text.casefold() for term in narrative_terms):
                continue
            snippet = self._best_snippet(text, narrative_terms)
            add_source_excerpt(evidence_id, snippet)
        source_rows = list(source_by_id.values())[:_MAX_PROMPT_EVIDENCE]
        metric_source_ids = {row["source_evidence_id"] for row in metric_rows}
        # Exact metric excerpts are already embedded beside each value. Avoid
        # repeating the same statement rows in the source list.
        for source_row in source_rows:
            if source_row["evidence_id"] in metric_source_ids:
                source_row["excerpts"] = []
        allowed_ids = {row["evidence_id"] for row in source_rows}
        metric_rows = [row for row in metric_rows if row["source_evidence_id"] in allowed_ids]

        calculations_all = calculations.calculated + calculations.unavailable + calculations.ambiguous
        calculation_rows = []
        for item in relevant_calculations:
            if not item.source_evidence_ids or not set(item.source_evidence_ids).issubset(allowed_ids):
                continue
            calculation_rows.append({
                "calculation_key": item.calculation_key.value,
                "name": item.calculation_name,
                "value": str(item.value) if item.value is not None else None,
                "unit": item.unit.value,
                "formula": item.formula,
                "status": item.status.value,
                "explanation": item.explanation[:160] if item.status.value != "calculated" and item.explanation else None,
                "period": item.reporting_period_label,
                "period_type": item.period_type.value if item.period_type else None,
                "period_start": item.period_start_date.isoformat() if item.period_start_date else None,
                "period_end": item.period_end_date.isoformat() if item.period_end_date else None,
                "fiscal_year": item.fiscal_year,
                "currency_code": item.currency_code,
                "evidence_ids": item.source_evidence_ids,
                "inputs": [
                    {
                        "metric_key": value.metric_key.value,
                        "evidence_id": value.source_evidence_id,
                    }
                    for value in item.input_metrics
                ],
            })
            if len(calculation_rows) >= _MAX_PROMPT_CALCULATIONS:
                break

        available_keys = {metric.metric_key for metric in selected_metrics}
        missing_for_period = [key.value for key in FinancialMetricKey if key not in available_keys]
        unresolved = [
            {
                "metric_key": fact.metric_key.value if fact.metric_key else None,
                "reason": fact.reason[:180],
                "evidence_id": fact.source_evidence_id,
                "excerpt": fact.supporting_excerpt[:200],
            }
            for fact in extraction.unresolved[:20]
            if fact.source_evidence_id in allowed_ids
        ]
        payload = {
            "requested_fiscal_year": fiscal_year,
            "period_scope": "latest annual actuals plus up to two prior annual revenue values and the matching balance-sheet date",
            "sources": source_rows,
            "extracted_metrics": metric_rows,
            "calculations": calculation_rows,
            "missing_metrics_for_selected_period": missing_for_period,
            "unresolved_facts": unresolved,
        }
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)
        if len(encoded) > _MAX_PROMPT_CHARS:
            # Keep selected-period figures and formulas; trim only redundant
            # narrative excerpts and then older revenue history if required.
            for source in source_rows:
                source["excerpts"] = source["excerpts"][:1]
            encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)
            for row in metric_rows:
                row["excerpt"] = row["excerpt"][:140]
            for row in calculation_rows:
                row["formula"] = row["formula"][:100]
            encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)
            while len(encoded) > _MAX_PROMPT_CHARS and payload["unresolved_facts"]:
                payload["unresolved_facts"].pop()
                encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)
            while len(encoded) > _MAX_PROMPT_CHARS and len(source_rows) > len(metric_source_ids):
                source_rows.pop()
                encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)
            while len(encoded) > _MAX_PROMPT_CHARS and len(metric_rows) > 2:
                historical_index = next((
                    index for index, row in enumerate(metric_rows)
                    if row["metric_key"] == FinancialMetricKey.REVENUE.value
                    and row["fiscal_year"] != fiscal_year
                ), None)
                if historical_index is None:
                    break
                metric_rows.pop(historical_index)
                encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)
        if len(encoded) > _MAX_PROMPT_CHARS:
            # Keep every selected-period metric, calculation, and citation, but
            # reduce each quote to the shortest useful context around the value.
            for row in metric_rows:
                row["excerpt"] = row["excerpt"][:80]
            for source in source_rows:
                source["excerpts"] = [excerpt[:120] for excerpt in source["excerpts"]]
            encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)
        allowed_ids = {row["evidence_id"] for row in source_rows}

        metric_provenance: Dict[FinancialMetricKey, List[Any]] = {}
        for row in metric_rows:
            key = FinancialMetricKey(row["metric_key"])
            matching = [
                metric for metric in selected_metrics
                if metric.metric_key == key
                and metric.source_evidence_id == row["source_evidence_id"]
                and metric.supporting_excerpt[:200].startswith(row["excerpt"])
            ]
            metric_provenance.setdefault(key, []).extend(matching)
        calculation_provenance: Dict[CalculationKey, List[Any]] = {}
        for row in calculation_rows:
            key = CalculationKey(row["calculation_key"])
            matching = [
                calculation for calculation in calculations_all
                if calculation.calculation_key == key
                and calculation.status.value == row["status"]
                and calculation.source_evidence_ids == row["evidence_ids"]
                and calculation.reporting_period_label == row["period"]
                and calculation.period_type == (FinancialPeriodType(row["period_type"]) if row["period_type"] else None)
            ]
            calculation_provenance.setdefault(key, []).extend(matching)

        prompt = (
            "Interpret the selected-period financial data across the eight required dimensions. "
            "This is Layer 2 context only: do not replace or revise reported values, calculated values, "
            "periods, currency, or source provenance. Use only the supplied excerpts and keys. "
            "Do not invent amounts, dates, investors, ratios, or facts. Missing information alone is not a risk. "
            "Return concise narrative interpretation, with exact copied excerpts and supplied evidence IDs. "
            "A finding without relevant source support must remain UNKNOWN with no citation. "
            "Separate historical reported facts from calculated ratios and forecasts. "
            "Use only supplied evidence IDs and metric/calculation keys. Do not invent numeric figures, "
            "dates, URLs, source titles, or IDs in prose. Support every finding and concern with exact copied "
            "source excerpts and matching IDs; overall claims must reuse finding excerpts. Citations must support "
            "the relevant dimension and provenance. Unsupported dimensions remain UNKNOWN without references. "
            "Return every dimension once, only missing keys for the selected period, and practical investor next steps. "
            "The JSON object must use exactly these top-level keys: overall_summary, overall_risk, "
            "investor_impact, key_financial_concerns, overall_supporting_evidence, missing_information, "
            "recommended_investor_next_steps, dimensions. Each dimension must use keys: dimension, summary, "
            "explanation, risk_level, evidence_ids, supporting_evidence, metric_keys, calculation_keys, "
            "investor_impact. Supporting evidence entries use evidence_id and excerpt. Do not use name, "
            "findings, missing_metrics, or references as keys.\n\n"
            f"Grounding data: {encoded}"
        )
        return prompt, allowed_ids, metric_provenance, calculation_provenance

    def _validate_references(
        self,
        assessment: FinancialAssessmentResponse,
        evidence_ids: set[int],
        metric_provenance: Dict[FinancialMetricKey, List[Any]],
        calculation_provenance: Dict[CalculationKey, List[Any]],
        evidence_records: List[Any],
        missing_metric_keys: set[FinancialMetricKey],
        unavailable_calculation_keys: set[CalculationKey],
        ambiguous_calculation_keys: set[CalculationKey],
    ) -> None:
        evidence_by_id = {
            self._safe_int(self._evidence_value(record, "id")): record
            for record in evidence_records
            if self._safe_int(self._evidence_value(record, "id"))
        }
        for item in assessment.dimensions:
            self._validate_finding_support(
                item.dimension,
                [item.summary, item.explanation, item.investor_impact],
                evidence_ids=item.evidence_ids,
                supports=item.supporting_evidence,
                metric_keys=item.metric_keys,
                calculation_keys=item.calculation_keys,
                risk_level=item.risk_level,
                allowed_evidence_ids=evidence_ids,
                evidence_by_id=evidence_by_id,
                metric_provenance=metric_provenance,
                calculation_provenance=calculation_provenance,
            )
            if (item.metric_keys or item.calculation_keys) and not item.evidence_ids:
                raise ValueError("metric and calculation claims require source evidence IDs")
            if not item.evidence_ids and item.risk_level != RiskLevel.UNKNOWN:
                raise ValueError("a financial risk requires cited evidence")
        for concern in assessment.key_financial_concerns:
            self._validate_finding_support(
                concern.dimension,
                [concern.summary],
                evidence_ids=concern.evidence_ids,
                supports=concern.supporting_evidence,
                metric_keys=concern.metric_keys,
                calculation_keys=concern.calculation_keys,
                risk_level=None,
                allowed_evidence_ids=evidence_ids,
                evidence_by_id=evidence_by_id,
                metric_provenance=metric_provenance,
                calculation_provenance=calculation_provenance,
            )
        if not set(assessment.missing_information.metric_keys).issubset(missing_metric_keys):
            raise ValueError("assessment marked an available metric as missing")
        if not set(assessment.missing_information.unavailable_calculation_keys).issubset(unavailable_calculation_keys):
            raise ValueError("assessment marked an available calculation as unavailable")
        if not set(assessment.missing_information.ambiguous_calculation_keys).issubset(ambiguous_calculation_keys):
            raise ValueError("assessment marked a non-ambiguous calculation as ambiguous")
        dimension_supports = {
            (support.evidence_id, self._normalize_quote(support.excerpt))
            for item in assessment.dimensions
            for support in item.supporting_evidence
        }
        dimension_supports.update(
            (support.evidence_id, self._normalize_quote(support.excerpt))
            for item in assessment.key_financial_concerns
            for support in item.supporting_evidence
        )
        cited = {eid for item in assessment.dimensions for eid in item.evidence_ids}
        cited.update(eid for item in assessment.key_financial_concerns for eid in item.evidence_ids)
        for support in assessment.overall_supporting_evidence:
            if support.evidence_id not in cited:
                raise ValueError("overall claim cited evidence outside its findings")
            if (support.evidence_id, self._normalize_quote(support.excerpt)) not in dimension_supports:
                raise ValueError("overall claim excerpt is not attached to a cited finding")
            self._validate_exact_excerpt(support, evidence_by_id)
        overall_corpus = " ".join(support.excerpt for support in assessment.overall_supporting_evidence)
        overall_claim_terms = self._claim_tokens(
            assessment.overall_summary + " " + assessment.investor_impact
        ).intersection(_CLAIM_TERMS)
        if overall_claim_terms and not assessment.overall_supporting_evidence:
            raise ValueError("overall claims require excerpts from their supporting findings")
        overall_sources = [support.excerpt for support in assessment.overall_supporting_evidence]
        self._validate_claim_text(
            assessment.overall_summary, overall_corpus, supporting_sources=overall_sources
        )
        self._validate_claim_text(
            assessment.investor_impact, overall_corpus, supporting_sources=overall_sources
        )
        for step in assessment.recommended_investor_next_steps:
            if self._contains_numeric_claim(step):
                raise ValueError("investor next step contains a numeric figure")
            domain_claims = self._claim_tokens(step).intersection(_CLAIM_TERMS)
            if not domain_claims.issubset(self._claim_tokens(overall_corpus)):
                raise ValueError("investor next step contains unsupported financial claims")
        risk_order = {
            RiskLevel.UNKNOWN: 0,
            RiskLevel.LOW: 1,
            RiskLevel.MEDIUM: 2,
            RiskLevel.HIGH: 3,
            RiskLevel.CRITICAL: 4,
        }
        dimension_risks = [
            item.risk_level for item in assessment.dimensions
            if item.evidence_ids
        ]
        expected_overall_risk = max(dimension_risks, key=risk_order.get) if dimension_risks else RiskLevel.UNKNOWN
        if assessment.overall_risk != expected_overall_risk:
            raise ValueError("overall risk is inconsistent with the supported dimension findings")

    def _validate_finding_support(
        self,
        dimension: str,
        claims: List[str],
        evidence_ids: List[int],
        supports: List[EvidenceSupport],
        metric_keys: List[FinancialMetricKey],
        calculation_keys: List[CalculationKey],
        risk_level: Optional[RiskLevel],
        allowed_evidence_ids: set[int],
        evidence_by_id: Dict[int, Any],
        metric_provenance: Dict[FinancialMetricKey, List[Any]],
        calculation_provenance: Dict[CalculationKey, List[Any]],
    ) -> None:
        if not set(evidence_ids).issubset(allowed_evidence_ids):
            raise ValueError("claim cited evidence outside the current analysis or prompt")
        if set(support.evidence_id for support in supports) != set(evidence_ids):
            raise ValueError("each cited evidence ID requires an exact supporting excerpt")
        if not evidence_ids:
            if metric_keys or calculation_keys:
                raise ValueError("financial keys require cited source evidence")
            return

        if not set(metric_keys).issubset(_DIMENSION_METRICS[dimension]):
            raise ValueError("metric key does not belong to the cited financial dimension")
        if not set(calculation_keys).issubset(_DIMENSION_CALCULATIONS[dimension]):
            raise ValueError("calculation key does not belong to the cited financial dimension")

        linked_metric_records = []
        for key in metric_keys:
            candidates = [
                metric for metric in metric_provenance.get(key, [])
                if metric.source_evidence_id in evidence_ids
            ]
            if not candidates:
                raise ValueError("cited evidence does not match metric provenance")
            supported_candidates = [
                metric for metric in candidates
                if any(
                    support.evidence_id == metric.source_evidence_id
                    and self._excerpt_matches_metric(support.excerpt, metric.supporting_excerpt)
                    for support in supports
                )
            ]
            if not supported_candidates:
                raise ValueError("metric citation lacks its own supporting excerpt")
            # A key can have several period rows from one source. Only attach
            # rows whose specific excerpt was cited, so a FY2026 citation does
            # not have to quote every historical revenue row as well.
            linked_metric_records.extend(supported_candidates)

        linked_calculations = []
        for key in calculation_keys:
            candidates = calculation_provenance.get(key, [])
            candidates = [
                calculation for calculation in candidates
                if set(item.source_evidence_id for item in calculation.input_metrics).intersection(evidence_ids)
            ]
            if not candidates:
                raise ValueError("cited evidence does not match calculation input provenance")
            for calculation in candidates:
                linked_calculations.append(calculation)
                matching_inputs = [
                    metric for metric in calculation.input_metrics
                    if metric.source_evidence_id in evidence_ids
                ]
                if not any(
                    support.evidence_id == metric.source_evidence_id
                    and self._excerpt_matches_metric(support.excerpt, metric.supporting_excerpt)
                    for support in supports
                    for metric in matching_inputs
                ):
                    raise ValueError("calculation citation lacks an input metric excerpt")
                linked_metric_records.extend(matching_inputs)

        metric_text = " ".join(
            f"{metric.original_metric_label} {metric.metric_key.value} {metric.supporting_excerpt}"
            for metric in linked_metric_records
        )
        calculation_text = " ".join(
            f"{calculation.calculation_name} {calculation.calculation_key.value}"
            for calculation in linked_calculations
        )
        for support in supports:
            self._validate_exact_excerpt(support, evidence_by_id)
            is_key_backed = any(
                support.evidence_id == metric.source_evidence_id
                and self._excerpt_matches_metric(support.excerpt, metric.supporting_excerpt)
                for metric in linked_metric_records
            )
            if not is_key_backed and not self._excerpt_relevant_to_dimension(support.excerpt, dimension):
                raise ValueError("excerpt does not support the cited financial dimension")
        claim_corpus = " ".join(
            [support.excerpt for support in supports] + [metric_text, calculation_text]
        )
        claim_sources = [support.excerpt for support in supports]
        claim_sources.extend(metric.supporting_excerpt for metric in linked_metric_records)
        claim_sources.extend(
            f"{calculation.calculation_name} {calculation.calculation_key.value}"
            for calculation in linked_calculations
        )
        for claim in claims:
            self._validate_claim_text(claim, claim_corpus, supporting_sources=claim_sources)
        if risk_level is not None:
            if risk_level == RiskLevel.LOW and not self._has_unnegated_marker(claim_corpus, _STRENGTH_MARKERS):
                raise ValueError("low risk is not supported by a financial strength indicator")
            if risk_level in {RiskLevel.MEDIUM, RiskLevel.HIGH, RiskLevel.CRITICAL}:
                if not self._has_unnegated_marker(claim_corpus, _RISK_MARKERS):
                    raise ValueError("risk level is not supported by a financial risk indicator")
            if risk_level in {RiskLevel.HIGH, RiskLevel.CRITICAL}:
                if not self._has_unnegated_marker(claim_corpus, _HIGH_RISK_MARKERS):
                    raise ValueError("high risk requires a directly supported adverse indicator")
            if risk_level == RiskLevel.CRITICAL and not self._has_unnegated_marker(claim_corpus, _CRITICAL_RISK_MARKERS):
                raise ValueError("critical risk requires a critical financial indicator")

    def _validate_exact_excerpt(
        self,
        support: EvidenceSupport,
        evidence_by_id: Dict[int, Any],
    ) -> None:
        source = evidence_by_id.get(support.evidence_id)
        if source is None:
            raise ValueError("supporting excerpt references unknown evidence")
        source_text = "\n".join(
            str(self._evidence_value(source, field) or "")
            for field in ("raw_text", "extracted_information")
        )
        if self._normalize_quote(support.excerpt) not in self._normalize_quote(source_text):
            raise ValueError("supporting excerpt is not present in stored evidence text")

    @staticmethod
    def _normalize_quote(value: str) -> str:
        return re.sub(r"\s+", " ", value).strip().casefold()

    def _excerpt_matches_metric(self, excerpt: str, metric_excerpt: str) -> bool:
        quote = self._normalize_quote(excerpt)
        metric_quote = self._normalize_quote(metric_excerpt)
        return bool(quote and metric_quote and (quote in metric_quote or metric_quote in quote))

    @staticmethod
    def _claim_tokens(text: str) -> set[str]:
        tokens = set(re.findall(r"[a-z]+", text.casefold())) - _CLAIM_STOPWORDS
        equivalents = {
            "liabilities": "liability", "expenses": "expense", "profits": "profit",
            "margins": "margin", "investors": "investor", "raised": "raise",
            "funded": "fund", "funding": "fund", "declined": "decline",
            "declining": "decline", "decreasing": "decrease", "decreased": "decrease",
            "increased": "increase", "increasing": "increase", "grew": "grow",
            "growing": "grow", "stronger": "strong", "weaker": "weak",
            "profitability": "profit", "profitable": "profit", "improved": "improve",
            "improving": "improve", "deteriorated": "deteriorate", "deteriorating": "deteriorate",
            "risks": "risk", "strengths": "strength",
        }
        return {equivalents.get(token, token) for token in tokens}

    def _validate_claim_text(
        self,
        claim: str,
        supporting_text: str,
        supporting_sources: Optional[List[str]] = None,
    ) -> None:
        if not claim:
            return
        if self._contains_numeric_claim(claim):
            raise ValueError("claim contains an unsupported numeric figure")
        claim_terms = self._claim_tokens(claim)
        supporting_terms = self._claim_tokens(supporting_text)
        if not claim_terms.issubset(supporting_terms):
            raise ValueError("claim contains financial terms absent from its supporting evidence")
        claim_sequence = self._claim_token_sequence(claim)
        sources = supporting_sources or [supporting_text]
        sources = list({self._normalize_quote(source): source for source in sources if source}.values())
        sequences = [self._claim_token_sequence(source) for source in sources]
        if claim_sequence and not (
            any(self._is_ordered_subsequence(claim_sequence, source) for source in sequences)
            or self._is_ordered_subsequence(claim_sequence, self._claim_token_sequence(" ".join(sources)))
        ):
            raise ValueError("claim reorders facts in its supporting evidence")
        if claim_terms and bool(_NEGATION.search(claim)) != bool(_NEGATION.search(supporting_text)):
            raise ValueError("claim polarity conflicts with its supporting evidence")

    @classmethod
    def _claim_token_sequence(cls, text: str) -> List[str]:
        equivalents = {
            "liabilities": "liability", "expenses": "expense", "profits": "profit",
            "margins": "margin", "investors": "investor", "raised": "raise",
            "funded": "fund", "funding": "fund", "declined": "decline",
            "declining": "decline", "decreasing": "decrease", "decreased": "decrease",
            "increased": "increase", "increasing": "increase", "grew": "grow",
            "growing": "grow", "stronger": "strong", "weaker": "weak",
            "profitability": "profit", "profitable": "profit", "improved": "improve",
            "improving": "improve", "deteriorated": "deteriorate", "deteriorating": "deteriorate",
            "risks": "risk", "strengths": "strength",
        }
        return [
            equivalents.get(token, token)
            for token in re.findall(r"[a-z]+", text.casefold())
            if token not in _CLAIM_STOPWORDS
        ]

    @staticmethod
    def _is_ordered_subsequence(claim: List[str], source: List[str]) -> bool:
        source_index = 0
        for token in claim:
            try:
                source_index = source.index(token, source_index) + 1
            except ValueError:
                return False
        return True

    @staticmethod
    def _contains_numeric_claim(text: str) -> bool:
        return bool(_NUMBER_TOKEN.search(text) or _NUMBER_WORD.search(text))

    @staticmethod
    def _has_unnegated_marker(text: str, markers: set[str]) -> bool:
        lowered = text.casefold()
        variants = {
            "decline": ("decline", "declined", "declining"),
            "loss": ("loss", "losses"),
            "default": ("default", "defaults", "defaulted", "defaulting"),
            "overdue": ("overdue", "past due"),
            "insolvent": ("insolvent", "insolvency"),
            "negative": ("negative", "negatively"),
            "deficit": ("deficit", "deficits"),
            "shortfall": ("shortfall", "shortfalls"),
            "weak": ("weak", "weaker", "weakest", "weakness"),
            "positive": ("positive", "positively"),
            "profit": ("profit", "profits", "profitable", "profitability"),
            "strong": ("strong", "stronger", "strength", "strengths"),
            "grow": ("grow", "grows", "grew", "growing", "growth"),
            "stable": ("stable", "stability"),
        }
        for marker in markers:
            options = variants.get(marker, (marker,))
            pattern = r"\b(?:" + "|".join(
                r"\s+".join(re.escape(part) for part in option.split())
                for option in options
            ) + r")\b"
            for match in re.finditer(pattern, lowered):
                preceding_text = lowered[max(0, match.start() - 60):match.start()]
                if not _NEGATION.search(preceding_text):
                    return True
        return False

    def _excerpt_relevant_to_dimension(self, excerpt: str, dimension: str) -> bool:
        excerpt_terms = self._claim_tokens(excerpt)
        dimension_terms = _DIMENSION_SUPPORT_TERMS[dimension]
        canonical_terms = {"liabilities": "liability", "funding": "fund", "raised": "raise"}
        dimension_terms = {canonical_terms.get(term, term) for term in dimension_terms}
        return bool(excerpt_terms.intersection(dimension_terms))

    @staticmethod
    def _period_year(value: Any) -> Optional[int]:
        if value is None:
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            match = re.search(r"(?:FY|fiscal year\s*)(20\d{2})", str(value), re.I)
            return int(match.group(1)) if match else None

    def _requested_year(self, context: Optional[Dict[str, Any]], metrics: List[Any]) -> Optional[int]:
        context = context or {}
        for key in ("fiscal_year", "reporting_year", "reporting_period", "period"):
            year = self._period_year(context.get(key))
            if year:
                return year
        annual_years = [
            metric.fiscal_year for metric in metrics
            if metric.period_type == FinancialPeriodType.ANNUAL and metric.fiscal_year
        ]
        return max(annual_years) if annual_years else None

    @staticmethod
    def _metric_period_identity(metric: Any) -> Tuple[Any, ...]:
        if metric.period_start_date or metric.period_end_date:
            return (
                metric.period_type,
                metric.period_start_date,
                metric.period_end_date,
                metric.currency_code,
            )
        return (
            metric.period_type,
            metric.fiscal_year,
            metric.fiscal_quarter,
            metric.reporting_period_label,
            metric.currency_code,
        )

    def _period_metrics(
        self,
        metrics: List[Any],
        fiscal_year: Optional[int],
        *,
        include_revenue_history: bool = True,
    ) -> List[Any]:
        """Keep the requested annual period, its balance date, and revenue history."""
        if fiscal_year is None:
            return metrics
        selected = []
        annual_revenue_years = set()
        for metric in metrics:
            if metric.metric_key in _DIMENSION_METRICS["Funding history"]:
                selected.append(metric)
                continue
            if metric.period_type == FinancialPeriodType.ANNUAL:
                if metric.metric_key == FinancialMetricKey.REVENUE and include_revenue_history:
                    if metric.fiscal_year is not None and fiscal_year - 2 <= metric.fiscal_year <= fiscal_year:
                        selected.append(metric)
                        annual_revenue_years.add(metric.fiscal_year)
                elif metric.fiscal_year == fiscal_year:
                    selected.append(metric)
            elif (
                metric.period_type == FinancialPeriodType.POINT_IN_TIME
                and metric.fiscal_year == fiscal_year
            ):
                selected.append(metric)
            elif metric.period_type == FinancialPeriodType.QUARTERLY and metric.fiscal_year == fiscal_year:
                selected.append(metric)
            elif metric.period_type is None and metric.fiscal_year == fiscal_year:
                selected.append(metric)
        return selected

    @staticmethod
    def _period_calculation_type(key: CalculationKey) -> FinancialPeriodType:
        if key in {
            CalculationKey.CURRENT_RATIO,
            CalculationKey.CASH_RATIO,
            CalculationKey.NET_WORKING_CAPITAL,
            CalculationKey.DEBT_TO_EQUITY_RATIO,
            CalculationKey.LIABILITIES_TO_ASSETS_RATIO,
        }:
            return FinancialPeriodType.POINT_IN_TIME
        return FinancialPeriodType.ANNUAL

    def _period_calculations(
        self,
        calculations: FinancialCalculationResult,
        fiscal_year: Optional[int],
    ) -> Tuple[List[Any], List[Any], List[Any]]:
        """Filter results by dimension-appropriate period and remove stale duplicates."""
        calculated = calculations.calculated
        unavailable = calculations.unavailable
        ambiguous = calculations.ambiguous
        if fiscal_year is not None:
            def in_period(item: Any) -> bool:
                expected_type = self._period_calculation_type(item.calculation_key)
                return (
                    item.period_type == expected_type
                    and item.fiscal_year == fiscal_year
                )

            calculated = [item for item in calculated if in_period(item)]
            unavailable = [item for item in unavailable if in_period(item)]
            ambiguous = [item for item in ambiguous if in_period(item)]

        successful_periods = {
            (
                item.calculation_key,
                item.period_type,
                item.period_start_date,
                item.period_end_date,
                item.fiscal_year,
                item.fiscal_quarter,
            )
            for item in calculated
        }

        def not_already_calculated(item: Any) -> bool:
            identity = (
                item.calculation_key,
                item.period_type,
                item.period_start_date,
                item.period_end_date,
                item.fiscal_year,
                item.fiscal_quarter,
            )
            return identity not in successful_periods

        unavailable = [item for item in unavailable if not_already_calculated(item)]
        ambiguous = [item for item in ambiguous if not_already_calculated(item)]
        return calculated, unavailable, ambiguous

    def _latest_metric(
        self,
        metrics: List[Any],
        key: FinancialMetricKey,
        *,
        period_type: Optional[FinancialPeriodType] = None,
        fiscal_year: Optional[int] = None,
    ) -> Optional[Any]:
        candidates = [
            metric for metric in metrics
            if metric.metric_key == key
            and metric.extraction_status.value == "extracted"
            and (metric.normalized_value is not None or metric.text_value or metric.date_value)
            and metric.actuality != "forecast_or_target"
            and (period_type is None or metric.period_type == period_type)
            and (fiscal_year is None or metric.fiscal_year == fiscal_year)
        ]
        if not candidates:
            return None

        def rank(metric: Any) -> Tuple[int, int, int]:
            period_end = metric.period_end_date.toordinal() if metric.period_end_date else 0
            year = metric.fiscal_year or 0
            structured = 1 if metric.extraction_method == "structured_table" else 0
            return period_end, year, structured

        latest_rank = max(rank(metric) for metric in candidates)
        latest = [metric for metric in candidates if rank(metric) == latest_rank]
        values = {(metric.normalized_value, metric.text_value, metric.currency_code) for metric in latest}
        if len(values) > 1:
            # Contradictory same-period values are not resolved by arbitrary order.
            return None
        return latest[0]

    def _latest_calculation(
        self,
        calculations: List[Any],
        key: CalculationKey,
        *,
        fiscal_year: Optional[int],
    ) -> Optional[Any]:
        candidates = [
            item for item in calculations
            if item.calculation_key == key
            and item.value is not None
            and item.status.value == "calculated"
            and (fiscal_year is None or item.fiscal_year == fiscal_year)
        ]
        if not candidates:
            return None
        latest = max(
            candidates,
            key=lambda item: (
                item.period_end_date.toordinal() if item.period_end_date else 0,
                item.fiscal_year or 0,
            ),
        )
        same_period = [item for item in candidates if (
            item.period_type, item.period_start_date, item.period_end_date,
            item.fiscal_year, item.fiscal_quarter,
        ) == (
            latest.period_type, latest.period_start_date, latest.period_end_date,
            latest.fiscal_year, latest.fiscal_quarter,
        )]
        if len({(item.value, item.currency_code) for item in same_period}) > 1:
            return None
        return latest

    @staticmethod
    def _format_metric(metric: Any) -> str:
        if metric.normalized_value is None:
            return metric.text_value or metric.original_numeric_value or "value not available"
        original = metric.original_numeric_value or str(metric.normalized_value)
        currency = metric.currency_code or metric.currency_symbol
        if currency and currency.casefold() not in original.casefold():
            original = f"{currency} {original}"
        scale = metric.original_unit_scale
        amount = (
            f"{original} {scale}".strip()
            if scale and scale.casefold() not in original.casefold()
            else original
        )
        period = metric.reporting_period_label or (
            metric.period_end_date.isoformat() if metric.period_end_date else "period unavailable"
        )
        return f"{amount} ({period})"

    @staticmethod
    def _format_calculation(calculation: Any) -> str:
        value = calculation.value
        if value is None:
            return "unavailable"
        if calculation.unit.value == "percentage":
            return f"{value}%"
        if calculation.unit.value == "ratio":
            return f"{value}x"
        amount = value / Decimal("1000000000")
        currency = calculation.currency_code or calculation.currency_symbol or "currency"
        return f"{currency} {amount:.3f} billion"

    def _deterministic_findings(
        self,
        evidence: List[Any],
        extraction: FinancialExtractionResult,
        calculations: FinancialCalculationResult,
        fiscal_year: Optional[int],
    ) -> Tuple[Dict[str, AgentFinding], Dict[int, EvidenceReference], Dict[str, Dict[str, Any]]]:
        by_id = {
            self._safe_int(self._evidence_value(item, "id")): item
            for item in evidence
            if self._safe_int(self._evidence_value(item, "id"))
        }
        period_metrics = self._period_metrics(extraction.metrics, fiscal_year)
        period_calculated, period_unavailable, period_ambiguous = self._period_calculations(
            calculations, fiscal_year
        )
        references: Dict[int, EvidenceReference] = {}
        findings: Dict[str, AgentFinding] = {}
        structured: Dict[str, Dict[str, Any]] = {}
        thresholds = self.deterministic_thresholds

        def add_metric(metric: Any) -> None:
            source = by_id.get(metric.source_evidence_id)
            if source is not None:
                references.setdefault(
                    metric.source_evidence_id,
                    self._reference(source, metric.supporting_excerpt[:180]),
                )

        def add_calculation(calculation: Any) -> None:
            for item in calculation.input_metrics:
                source = by_id.get(item.source_evidence_id)
                if source is not None:
                    references.setdefault(
                        item.source_evidence_id,
                        self._reference(source, item.supporting_excerpt[:180]),
                    )

        def metric(key: FinancialMetricKey, *, annual: bool = False, point: bool = False):
            selected_type = (
                FinancialPeriodType.ANNUAL if annual
                else FinancialPeriodType.POINT_IN_TIME if point
                else None
            )
            return self._latest_metric(
                period_metrics,
                key,
                period_type=selected_type,
                fiscal_year=fiscal_year,
            )

        def calc(key: CalculationKey):
            return self._latest_calculation(period_calculated, key, fiscal_year=fiscal_year)

        def fact(metric_item: Any, label: Optional[str] = None) -> Optional[str]:
            if metric_item is None:
                return None
            add_metric(metric_item)
            title = label or metric_item.metric_key.value.replace("_", " ").title()
            return f"{title}: {self._format_metric(metric_item)} [evidence {metric_item.source_evidence_id}]."

        def calc_fact(calc_item: Any, label: Optional[str] = None) -> Optional[str]:
            if calc_item is None:
                return None
            add_calculation(calc_item)
            period = calc_item.reporting_period_label or calc_item.period_end_date or calc_item.fiscal_year
            return (
                f"{label or calc_item.calculation_name}: {self._format_calculation(calc_item)} "
                f"({period}; formula: {calc_item.formula})."
            )

        def make(
            dimension: str,
            summary: str,
            explanation: str,
            *,
            metrics: List[Any] = None,
            calculations_used: List[Any] = None,
            risk: RiskLevel = RiskLevel.UNKNOWN,
            impact: str = "Review the cited financial information in its reporting-period context.",
            category: str = "deterministic_financial_analysis",
        ) -> None:
            metric_items = [item for item in (metrics or []) if item is not None]
            calculation_items = [item for item in (calculations_used or []) if item is not None]
            for item in metric_items:
                add_metric(item)
            for item in calculation_items:
                add_calculation(item)
            ids = list(dict.fromkeys(
                [item.source_evidence_id for item in metric_items]
                + [source_id for item in calculation_items for source_id in item.source_evidence_ids]
            ))
            ids = [evidence_id for evidence_id in ids if evidence_id in by_id]
            statuses = [
                self._normalise_status(item.evidence_verification_status)
                for item in metric_items
            ]
            statuses.extend(
                self._normalise_status(source.evidence_verification_status)
                for calculation in calculation_items
                for source in calculation.input_metrics
            )
            findings[dimension] = AgentFinding(
                category=category,
                dimension=dimension,
                summary=summary,
                explanation=explanation,
                risk_level=risk if ids else RiskLevel.UNKNOWN,
                evidence_status=self._combine_status(statuses) if ids else EvidenceStatus.UNAVAILABLE,
                evidence_references=ids,
                investor_impact=impact,
            )
            structured[dimension] = {
                "finding_type": category,
                "metric_references": [
                    {
                        "metric_key": item.metric_key.value,
                        "original_value": item.original_numeric_value,
                        "normalized_value": str(item.normalized_value) if item.normalized_value is not None else None,
                        "currency_code": item.currency_code,
                        "unit_scale": item.original_unit_scale,
                        "reporting_period": item.reporting_period_label,
                        "evidence_id": item.source_evidence_id,
                        "source_url": item.source_url,
                        "supporting_excerpt": item.supporting_excerpt[:180],
                    }
                    for item in metric_items
                ],
                "calculation_references": [
                    {
                        "calculation_key": item.calculation_key.value,
                        "value": str(item.value),
                        "formula": item.formula,
                        "reporting_period": item.reporting_period_label,
                        "evidence_ids": item.source_evidence_ids,
                        "source_urls": item.source_urls,
                    }
                    for item in calculation_items
                ],
            }

        # Funding information is a positive fact only when the extractor found it.
        funding_metrics = [
            item for item in period_metrics
            if item.metric_key in _DIMENSION_METRICS["Funding history"]
            and item.extraction_status.value == "extracted"
        ]
        funding_lines = [fact(item) for item in funding_metrics]
        funding_lines = [line for line in funding_lines if line]
        if funding_lines:
            make(
                "Funding history",
                "Funding disclosures were identified in the available evidence.",
                "Extracted funding facts:\n- " + "\n- ".join(funding_lines),
                metrics=funding_metrics,
                impact="Review the cited funding terms, dates, stages, and investors.",
            )
        else:
            make(
                "Funding history",
                "Funding history could not be established from the available evidence.",
                "No funding amount, round, date, stage, or investor was established by the extracted evidence. "
                "This does not mean that the company has never raised funding.",
                impact="Request the company capitalization table and primary financing documents if funding history is material.",
            )

        annual_revenue = [
            item for item in period_metrics
            if item.metric_key == FinancialMetricKey.REVENUE
            and item.period_type == FinancialPeriodType.ANNUAL
            and item.actuality != "forecast_or_target"
        ]
        revenues_by_year: Dict[int, Any] = {}
        for item in annual_revenue:
            if item.fiscal_year is not None:
                current = revenues_by_year.get(item.fiscal_year)
                if current is None or (
                    item.extraction_method == "structured_table"
                    and current.extraction_method != "structured_table"
                ):
                    revenues_by_year[item.fiscal_year] = item
        revenue_history = [revenues_by_year[year] for year in sorted(revenues_by_year)]
        revenue = self._latest_metric(
            period_metrics,
            FinancialMetricKey.REVENUE,
            period_type=FinancialPeriodType.ANNUAL,
            fiscal_year=fiscal_year,
        )
        revenue_growth = calc(CalculationKey.ANNUAL_REVENUE_GROWTH)
        revenue_lines = [fact(item, "Reported revenue") for item in revenue_history[-3:]]
        revenue_lines = [line for line in revenue_lines if line]
        growth_text = ""
        revenue_risk = RiskLevel.UNKNOWN
        if revenue_growth is not None:
            add_calculation(revenue_growth)
            revenue_risk = RiskLevel.LOW if revenue_growth.value >= 0 else RiskLevel.MEDIUM
            direction = "increased" if revenue_growth.value > 0 else "declined" if revenue_growth.value < 0 else "was unchanged"
            growth_text = (
                f"Annual revenue {direction} by {revenue_growth.value}% between the compared consecutive periods "
                f"({revenue_growth.input_metrics[-1].reporting_period_label if revenue_growth.input_metrics else 'periods'}); "
                "the engine accepted compatible annual actuals."
            )
        elif revenue is not None:
            growth_text = "Revenue is reported for the selected period, but comparable consecutive annual actuals were not available to establish a trend."
        if revenue_lines or growth_text:
            make(
                "Revenue",
                " ".join(line for line in [revenue_lines[-1] if revenue_lines else "", growth_text] if line),
                "Historical reported revenue:\n- " + "\n- ".join(revenue_lines + ([growth_text] if growth_text else [])),
                metrics=revenue_history[-3:] + ([revenue] if revenue is not None and revenue not in revenue_history else []),
                calculations_used=[revenue_growth],
                risk=revenue_risk,
                impact="Compare revenue trends with the company’s stated business model and reporting-period consistency.",
            )
        else:
            make("Revenue", "Revenue information is unavailable for the selected period.", "No compatible annual revenue value or growth calculation was available.")

        profitability_keys = (
            FinancialMetricKey.GROSS_PROFIT,
            FinancialMetricKey.OPERATING_INCOME,
            FinancialMetricKey.NET_INCOME,
            FinancialMetricKey.NET_LOSS,
            FinancialMetricKey.EBITDA,
        )
        profitability_metrics = [
            self._latest_metric(period_metrics, key, period_type=FinancialPeriodType.ANNUAL, fiscal_year=fiscal_year)
            for key in profitability_keys
        ]
        profitability_calcs = [
            calc(key) for key in (
                CalculationKey.GROSS_PROFIT_MARGIN,
                CalculationKey.OPERATING_PROFIT_MARGIN,
                CalculationKey.NET_PROFIT_MARGIN,
                CalculationKey.EBITDA_MARGIN,
            )
        ]
        profitability_lines = [fact(item) for item in profitability_metrics]
        profitability_lines += [calc_fact(item) for item in profitability_calcs]
        profitability_lines = [line for line in profitability_lines if line]
        ebitda_present = any(item and item.metric_key == FinancialMetricKey.EBITDA for item in profitability_metrics)
        if not ebitda_present:
            profitability_lines.append("EBITDA and EBITDA margin are unavailable; no estimate was made.")
        op_margin = next((item for item in profitability_calcs if item and item.calculation_key == CalculationKey.OPERATING_PROFIT_MARGIN), None)
        net_income = next((item for item in profitability_metrics if item and item.metric_key == FinancialMetricKey.NET_INCOME), None)
        net_loss = next((item for item in profitability_metrics if item and item.metric_key == FinancialMetricKey.NET_LOSS), None)
        profitability_risk = RiskLevel.UNKNOWN
        if net_loss or (net_income and net_income.normalized_value is not None and net_income.normalized_value < 0):
            profitability_risk = RiskLevel.MEDIUM
        elif op_margin and op_margin.value >= thresholds["strong_operating_margin_pct"]:
            profitability_risk = RiskLevel.LOW
        make(
            "Profitability",
            " ".join(profitability_lines[:4]) if profitability_lines else "Profitability could not be assessed from period-compatible reported figures.",
            "Reported income-statement facts and calculated margins:\n- " + "\n- ".join(profitability_lines) if profitability_lines else "No compatible income-statement figures were available for the selected year.",
            metrics=[item for item in profitability_metrics if item],
            calculations_used=[item for item in profitability_calcs if item],
            risk=profitability_risk,
            impact="Assess operating performance separately from bottom-line profitability and any non-cash items.",
        )

        cash_keys = (
            FinancialMetricKey.OPERATING_CASH_FLOW,
            FinancialMetricKey.INVESTING_CASH_FLOW,
            FinancialMetricKey.FINANCING_CASH_FLOW,
            FinancialMetricKey.CAPITAL_EXPENDITURE,
            FinancialMetricKey.FREE_CASH_FLOW,
        )
        cash_metrics = [
            self._latest_metric(period_metrics, key, period_type=FinancialPeriodType.ANNUAL, fiscal_year=fiscal_year)
            for key in cash_keys
        ]
        cash_calcs = [
            calc(key) for key in (
                CalculationKey.FREE_CASH_FLOW,
                CalculationKey.OPERATING_CASH_FLOW_MARGIN,
                CalculationKey.FREE_CASH_FLOW_MARGIN,
            )
        ]
        cash_lines = [fact(item) for item in cash_metrics]
        cash_lines += [calc_fact(item) for item in cash_calcs]
        cash_lines = [line for line in cash_lines if line]
        ocf = next((item for item in cash_metrics if item and item.metric_key == FinancialMetricKey.OPERATING_CASH_FLOW), None)
        net_income_annual = next((item for item in profitability_metrics if item and item.metric_key == FinancialMetricKey.NET_INCOME), None)
        if (
            ocf and net_income_annual and ocf.normalized_value is not None
            and net_income_annual.normalized_value not in (None, Decimal("0"))
            and ocf.currency_code == net_income_annual.currency_code
            and self._metric_period_identity(ocf) == self._metric_period_identity(net_income_annual)
        ):
            conversion = (ocf.normalized_value / net_income_annual.normalized_value).quantize(Decimal("0.0001"))
            cash_lines.append(f"Operating cash flow / net income cash-conversion ratio: {conversion}x (same currency and annual period).")
        fcf_calc = next((item for item in cash_calcs if item and item.calculation_key == CalculationKey.FREE_CASH_FLOW), None)
        cash_risk = RiskLevel.MEDIUM if (ocf and ocf.normalized_value is not None and ocf.normalized_value < 0) or (fcf_calc and fcf_calc.value is not None and fcf_calc.value < 0) else (RiskLevel.LOW if ocf and fcf_calc else RiskLevel.UNKNOWN)
        make(
            "Cash flow",
            " ".join(cash_lines[:4]) if cash_lines else "Cash-flow performance could not be assessed for the selected annual period.",
            "Reported cash-flow figures are distinguished from calculated free cash flow and margins:\n- " + "\n- ".join(cash_lines) if cash_lines else "No compatible annual cash-flow figures were available.",
            metrics=[item for item in cash_metrics + [net_income_annual] if item],
            calculations_used=[item for item in cash_calcs if item],
            risk=cash_risk,
            impact="Review operating cash generation, investment spending, and financing flows across comparable periods.",
        )

        balance_keys = (
            FinancialMetricKey.CASH_AND_EQUIVALENTS,
            FinancialMetricKey.SHORT_TERM_INVESTMENTS,
            FinancialMetricKey.CURRENT_ASSETS,
            FinancialMetricKey.CURRENT_LIABILITIES,
        )
        liquidity_metrics = [
            self._latest_metric(period_metrics, key, period_type=FinancialPeriodType.POINT_IN_TIME, fiscal_year=fiscal_year)
            for key in balance_keys
        ]
        liquidity_calcs = [
            calc(key) for key in (
                CalculationKey.CURRENT_RATIO,
                CalculationKey.CASH_RATIO,
                CalculationKey.NET_WORKING_CAPITAL,
            )
        ]
        liquidity_lines = [fact(item) for item in liquidity_metrics]
        liquidity_lines += [calc_fact(item) for item in liquidity_calcs]
        liquidity_lines = [line for line in liquidity_lines if line]
        current_ratio = next((item for item in liquidity_calcs if item and item.calculation_key == CalculationKey.CURRENT_RATIO), None)
        working_capital = next((item for item in liquidity_calcs if item and item.calculation_key == CalculationKey.NET_WORKING_CAPITAL), None)
        cash_ratio = next((item for item in liquidity_calcs if item and item.calculation_key == CalculationKey.CASH_RATIO), None)
        liquidity_risk = RiskLevel.UNKNOWN
        if current_ratio and current_ratio.value < thresholds["weak_current_ratio"]:
            liquidity_risk = RiskLevel.MEDIUM
        elif working_capital and working_capital.value < 0:
            liquidity_risk = RiskLevel.MEDIUM
        if cash_ratio and cash_ratio.value < thresholds["low_cash_ratio"]:
            liquidity_lines.append(
                f"Cash ratio is below the {thresholds['low_cash_ratio']}x general screening indicator; "
                "this ratio excludes short-term investments and is not a solvency conclusion."
            )
        elif current_ratio and working_capital:
            liquidity_risk = RiskLevel.LOW
        make(
            "Liquidity",
            " ".join(liquidity_lines[:4]) if liquidity_lines else "Liquidity could not be assessed at the selected balance-sheet date.",
            "Balance-sheet amounts are point-in-time values; ratios do not establish solvency on their own:\n- " + "\n- ".join(liquidity_lines) if liquidity_lines else "No compatible point-in-time liquidity data were available.",
            metrics=[item for item in liquidity_metrics if item],
            calculations_used=[item for item in liquidity_calcs if item],
            risk=liquidity_risk,
            impact="Review cash, investments, current obligations, and near-term cash requirements together.",
        )

        debt_keys = (
            FinancialMetricKey.SHORT_TERM_DEBT,
            FinancialMetricKey.LONG_TERM_DEBT,
            FinancialMetricKey.TOTAL_DEBT,
            FinancialMetricKey.SHAREHOLDERS_EQUITY,
            FinancialMetricKey.TOTAL_LIABILITIES,
            FinancialMetricKey.TOTAL_ASSETS,
        )
        debt_metrics = [
            self._latest_metric(period_metrics, key, period_type=FinancialPeriodType.POINT_IN_TIME, fiscal_year=fiscal_year)
            for key in debt_keys
        ]
        debt_calcs = [
            calc(key) for key in (
                CalculationKey.DEBT_TO_EQUITY_RATIO,
                CalculationKey.LIABILITIES_TO_ASSETS_RATIO,
            )
        ]
        debt_lines = [fact(item) for item in debt_metrics]
        short_debt = next((item for item in debt_metrics if item and item.metric_key == FinancialMetricKey.SHORT_TERM_DEBT), None)
        long_debt = next((item for item in debt_metrics if item and item.metric_key == FinancialMetricKey.LONG_TERM_DEBT), None)
        total_debt = next((item for item in debt_metrics if item and item.metric_key == FinancialMetricKey.TOTAL_DEBT), None)
        if total_debt is None and short_debt and long_debt and (
            self._metric_period_identity(short_debt) == self._metric_period_identity(long_debt)
            and short_debt.currency_code == long_debt.currency_code
            and short_debt.normalized_value is not None and long_debt.normalized_value is not None
        ):
            debt_lines.append(
                f"Total interest-bearing debt, calculated as short-term plus long-term debt: "
                f"{(short_debt.normalized_value + long_debt.normalized_value) / Decimal('1000000000'):.3f} "
                f"billion {short_debt.currency_code or 'currency'} (components share the same balance-sheet date)."
            )
        debt_lines += [calc_fact(item) for item in debt_calcs]
        debt_lines = [line for line in debt_lines if line]
        debt_ratio = next((item for item in debt_calcs if item and item.calculation_key == CalculationKey.DEBT_TO_EQUITY_RATIO), None)
        liabilities_ratio = next((item for item in debt_calcs if item and item.calculation_key == CalculationKey.LIABILITIES_TO_ASSETS_RATIO), None)
        debt_risk = RiskLevel.UNKNOWN
        if debt_ratio and debt_ratio.value > thresholds["severe_debt_to_equity"]:
            debt_risk = RiskLevel.HIGH
        elif liabilities_ratio and liabilities_ratio.value > thresholds["severe_liabilities_to_assets_pct"]:
            debt_risk = RiskLevel.HIGH
        elif debt_ratio and debt_ratio.value > thresholds["high_debt_to_equity"]:
            debt_risk = RiskLevel.MEDIUM
        elif liabilities_ratio and liabilities_ratio.value > thresholds["high_liabilities_to_assets_pct"]:
            debt_risk = RiskLevel.MEDIUM
        elif debt_ratio or liabilities_ratio:
            debt_risk = RiskLevel.LOW
        make(
            "Debt and liabilities",
            " ".join(debt_lines[:4]) if debt_lines else "Debt and liabilities could not be compared at the selected balance-sheet date.",
            "Interest-bearing debt is kept separate from total liabilities:\n- " + "\n- ".join(debt_lines) if debt_lines else "No compatible point-in-time debt or liability figures were available.",
            metrics=[item for item in debt_metrics if item],
            calculations_used=[item for item in debt_calcs if item],
            risk=debt_risk,
            impact="Review contractual maturities and covenants; total liabilities are not treated as interest-bearing debt.",
        )

        strength_lines = []
        strength_metrics: List[Any] = []
        strength_calcs: List[Any] = []
        for key, threshold_name, label in (
            (CalculationKey.GROSS_PROFIT_MARGIN, "strong_gross_margin_pct", "Gross margin"),
            (CalculationKey.OPERATING_PROFIT_MARGIN, "strong_operating_margin_pct", "Operating margin"),
            (CalculationKey.NET_PROFIT_MARGIN, "strong_net_margin_pct", "Net margin"),
        ):
            item = calc(key)
            if item:
                strength_calcs.append(item)
                if item.value >= thresholds[threshold_name]:
                    strength_lines.append(
                        f"{label} of {item.value}% meets the {thresholds[threshold_name]}% general screening indicator "
                        f"for this margin; this is not an industry-adjusted rating."
                    )
        if revenue_growth and revenue_growth.value > 0:
            strength_calcs.append(revenue_growth)
            strength_lines.append(f"Annual revenue grew by {revenue_growth.value}% in the comparable periods.")
        if fcf_calc and fcf_calc.value is not None and fcf_calc.value > 0:
            strength_calcs.append(fcf_calc)
            strength_lines.append(f"Free cash flow was positive at {self._format_calculation(fcf_calc)}.")
        if current_ratio and current_ratio.value >= thresholds["weak_current_ratio"]:
            strength_calcs.append(current_ratio)
            strength_lines.append(f"Current ratio was {current_ratio.value}x, at or above the general 1.0x screening indicator.")
        for item in (revenue, ocf, net_income_annual, short_debt, long_debt):
            if item:
                strength_metrics.append(item)
        if strength_lines:
            make(
                "Financial strengths",
                "Supported positive indicators were identified.",
                "Evidence-based strengths (screening indicators only):\n- " + "\n- ".join(strength_lines),
                metrics=strength_metrics,
                calculations_used=strength_calcs,
                risk=RiskLevel.LOW,
                impact="These indicators support further diligence; they do not guarantee future performance.",
            )
        else:
            make("Financial strengths", "No financial strength conclusion is supported by the available figures.", "No configured positive indicator was established for the selected period.")

        risk_flags: List[str] = []
        risk_metrics: List[Any] = []
        risk_calcs: List[Any] = []
        financial_risk = RiskLevel.UNKNOWN
        if revenue_growth and revenue_growth.value < 0:
            severe = revenue_growth.value <= thresholds["severe_revenue_decline_pct"]
            risk_flags.append(f"Comparable annual revenue declined by {abs(revenue_growth.value)}%.")
            risk_calcs.append(revenue_growth)
            financial_risk = RiskLevel.HIGH if severe else RiskLevel.MEDIUM
        if net_loss or (net_income_annual and net_income_annual.normalized_value is not None and net_income_annual.normalized_value < 0):
            risk_flags.append("A net loss was reported for the selected annual period.")
            risk_metrics.extend(item for item in (net_loss, net_income_annual) if item)
            financial_risk = max((financial_risk, RiskLevel.MEDIUM), key=lambda item: [RiskLevel.UNKNOWN, RiskLevel.LOW, RiskLevel.MEDIUM, RiskLevel.HIGH, RiskLevel.CRITICAL].index(item))
        if op_margin and op_margin.value < 0:
            risk_flags.append(f"Operating margin was negative at {op_margin.value}%.")
            risk_calcs.append(op_margin)
            financial_risk = RiskLevel.HIGH
        if ocf and ocf.normalized_value is not None and ocf.normalized_value < 0:
            risk_flags.append("Operating cash flow was negative for the selected annual period.")
            risk_metrics.append(ocf)
            financial_risk = max((financial_risk, RiskLevel.MEDIUM), key=lambda item: [RiskLevel.UNKNOWN, RiskLevel.LOW, RiskLevel.MEDIUM, RiskLevel.HIGH, RiskLevel.CRITICAL].index(item))
        if fcf_calc and fcf_calc.value is not None and fcf_calc.value < 0:
            risk_flags.append("Free cash flow was negative for the selected annual period.")
            risk_calcs.append(fcf_calc)
            financial_risk = max((financial_risk, RiskLevel.MEDIUM), key=lambda item: [RiskLevel.UNKNOWN, RiskLevel.LOW, RiskLevel.MEDIUM, RiskLevel.HIGH, RiskLevel.CRITICAL].index(item))
        if current_ratio and current_ratio.value < thresholds["weak_current_ratio"]:
            risk_flags.append(f"Current ratio was below the {thresholds['weak_current_ratio']}x general screening indicator; this alone does not establish insolvency.")
            risk_calcs.append(current_ratio)
            financial_risk = max((financial_risk, RiskLevel.MEDIUM), key=lambda item: [RiskLevel.UNKNOWN, RiskLevel.LOW, RiskLevel.MEDIUM, RiskLevel.HIGH, RiskLevel.CRITICAL].index(item))
        if working_capital and working_capital.value < 0:
            risk_flags.append("Net working capital was negative at the selected balance-sheet date.")
            risk_calcs.append(working_capital)
            financial_risk = max((financial_risk, RiskLevel.MEDIUM), key=lambda item: [RiskLevel.UNKNOWN, RiskLevel.LOW, RiskLevel.MEDIUM, RiskLevel.HIGH, RiskLevel.CRITICAL].index(item))
        if debt_ratio and debt_ratio.value > thresholds["high_debt_to_equity"]:
            risk_flags.append(f"Debt-to-equity exceeded the {thresholds['high_debt_to_equity']}x general screening indicator.")
            risk_calcs.append(debt_ratio)
            debt_risk = RiskLevel.HIGH if debt_ratio.value > thresholds["severe_debt_to_equity"] else RiskLevel.MEDIUM
            financial_risk = max(
                (financial_risk, debt_risk),
                key=lambda item: [RiskLevel.UNKNOWN, RiskLevel.LOW, RiskLevel.MEDIUM, RiskLevel.HIGH, RiskLevel.CRITICAL].index(item),
            )
        if liabilities_ratio and liabilities_ratio.value > thresholds["high_liabilities_to_assets_pct"]:
            risk_flags.append(f"Liabilities-to-assets exceeded the {thresholds['high_liabilities_to_assets_pct']}% general screening indicator.")
            risk_calcs.append(liabilities_ratio)
            liabilities_risk = RiskLevel.HIGH if liabilities_ratio.value > thresholds["severe_liabilities_to_assets_pct"] else RiskLevel.MEDIUM
            financial_risk = max(
                (financial_risk, liabilities_risk),
                key=lambda item: [RiskLevel.UNKNOWN, RiskLevel.LOW, RiskLevel.MEDIUM, RiskLevel.HIGH, RiskLevel.CRITICAL].index(item),
            )
        risk_metrics.extend(item for item in (revenue, ocf, net_income_annual) if item)
        if risk_flags:
            make(
                "Financial risks",
                "Potential concerns were identified by the configured financial screens.",
                "Evidence-supported screening observations (not a conclusion of insolvency or investment suitability):\n- " + "\n- ".join(risk_flags),
                metrics=risk_metrics,
                calculations_used=risk_calcs,
                risk=financial_risk,
                impact="Investigate the cited trends, debt terms, liquidity, and cash generation with management and primary records.",
            )
        elif any(item is not None for item in (revenue_growth, current_ratio, debt_ratio, liabilities_ratio, fcf_calc)):
            support_calcs = [item for item in (revenue_growth, current_ratio, debt_ratio, liabilities_ratio, fcf_calc) if item]
            make(
                "Financial risks",
                "No configured adverse financial screen was triggered by the available period-compatible figures.",
                "The reviewed indicators did not cross the documented screening cutoffs. This does not rule out risks in "
                "areas not present in the retrieved evidence and is not a solvency or investment-suitability conclusion.",
                metrics=[item for item in (revenue, ocf, net_income_annual) if item],
                calculations_used=support_calcs,
                risk=RiskLevel.LOW,
                impact="Review risks outside the available statements, including concentration, debt maturities, and contingencies.",
            )
        else:
            make(
                "Financial risks",
                "Financial risks could not be assessed from the available extracted figures.",
                "No adequate period-compatible financial indicators were available; no risk has been manufactured.",
            )

        for finding in findings.values():
            if not finding.evidence_references:
                finding.category = "unavailable_financial_information"
                structured[finding.dimension]["finding_type"] = "unavailable_financial_information"
        structured["_period"] = {
            "fiscal_year": fiscal_year,
            "thresholds": {key: str(value) for key, value in thresholds.items()},
            "screening_note": "Thresholds are general screening indicators, not industry-adjusted investment judgments.",
            "unavailable_calculations": [
                {"key": item.calculation_key.value, "period": item.reporting_period_label, "reason": item.explanation}
                for item in period_unavailable
            ],
            "ambiguous_calculations": [
                {"key": item.calculation_key.value, "period": item.reporting_period_label, "reason": item.explanation}
                for item in period_ambiguous
            ],
        }
        return findings, references, structured

    def _assemble_output(
        self,
        analysis_id: int,
        evidence: List[Any],
        extraction: FinancialExtractionResult,
        calculations: FinancialCalculationResult,
        assessment: Optional[FinancialAssessmentResponse],
        llm_failure: Optional[str],
        pipeline_error: Optional[str],
        fiscal_year: Optional[int] = None,
    ) -> AgentOutput:
        by_id = {
            self._safe_int(self._evidence_value(item, "id")): item
            for item in evidence
            if self._safe_int(self._evidence_value(item, "id"))
        }
        selected_metrics = self._period_metrics(extraction.metrics, fiscal_year)
        selected_calculated, selected_unavailable, selected_ambiguous = self._period_calculations(
            calculations, fiscal_year
        )
        deterministic, references, dimension_data = self._deterministic_findings(
            evidence, extraction, calculations, fiscal_year
        )
        all_found_keys = {item.metric_key for item in extraction.metrics if item.extraction_status.value == "extracted"}
        selected_keys = {item.metric_key for item in selected_metrics if item.extraction_status.value == "extracted"}
        missing_metric_keys = set(extraction.missing_metrics) | (all_found_keys - selected_keys)
        details = {
            "Limitations": self.CAVEAT,
            "Financial metrics and calculations": json.dumps(
                {
                    "requested_fiscal_year": fiscal_year,
                    "extraction": {
                        "metrics": [item.model_dump(mode="json") for item in selected_metrics],
                        "unresolved": [item.model_dump(mode="json") for item in extraction.unresolved],
                        "missing_metrics": [key.value for key in FinancialMetricKey if key in missing_metric_keys],
                        "historical_revenue": [
                            item.model_dump(mode="json") for item in extraction.metrics
                            if item.metric_key == FinancialMetricKey.REVENUE
                            and fiscal_year is not None and item.fiscal_year is not None
                            and item.fiscal_year < fiscal_year
                        ],
                    },
                    "calculations": {
                        "calculated": [item.model_dump(mode="json") for item in selected_calculated],
                        "unavailable": [item.model_dump(mode="json") for item in selected_unavailable],
                        "ambiguous": [item.model_dump(mode="json") for item in selected_ambiguous],
                    },
                },
                ensure_ascii=False,
                separators=(",", ":"),
                default=str,
            ),
            "Financial evidence by dimension": "",
        }
        missing: List[str] = []
        missing_metric_names = [key.value for key in FinancialMetricKey if key in missing_metric_keys]
        if not evidence:
            missing.append("No financial or company evidence was available for this analysis.")
        elif missing_metric_names and not selected_metrics:
            missing.append(
                "No extractable financial metrics were found in the retrieved public evidence"
                + (f" for {fiscal_year}." if fiscal_year else ".")
                + " The available sources did not contain explicit, attributable financial disclosures "
                "(such as revenue, profitability, cash flow, or balance-sheet figures)."
            )
        elif missing_metric_names:
            preview = ", ".join(missing_metric_names[:8])
            suffix = "" if len(missing_metric_names) <= 8 else f", +{len(missing_metric_names) - 8} more"
            missing.append(
                "Financial metrics not disclosed in retrieved evidence"
                + (f" for {fiscal_year}" if fiscal_year else "")
                + f": {preview}{suffix}."
            )
        for fact in extraction.unresolved:
            missing.append(
                f"Unresolved {fact.metric_key.value if fact.metric_key else 'financial fact'}: {fact.reason}"
            )
        for calculation in selected_unavailable + selected_ambiguous:
            missing.append(
                f"{calculation.calculation_name} ({calculation.reporting_period_label or calculation.fiscal_year or 'selected period'}): "
                f"{calculation.explanation or calculation.status.value}."
            )
        if pipeline_error:
            missing.append(pipeline_error)
        if llm_failure:
            missing.append(
                "LLM interpretation was unavailable or did not pass validation; deterministic financial findings are retained."
            )

        assessment_by_name = {item.dimension: item for item in assessment.dimensions} if assessment else {}
        findings: List[AgentFinding] = []
        risk_levels: Dict[str, RiskLevel] = {}
        risk_order = {
            RiskLevel.UNKNOWN: 0,
            RiskLevel.LOW: 1,
            RiskLevel.MEDIUM: 2,
            RiskLevel.HIGH: 3,
            RiskLevel.CRITICAL: 4,
        }
        for dimension in _DIMENSIONS:
            finding = deterministic[dimension]
            item = assessment_by_name.get(dimension)
            if item and item.evidence_ids:
                for evidence_id in item.evidence_ids:
                    source = by_id.get(evidence_id)
                    if source is not None:
                        references.setdefault(
                            evidence_id,
                            self._reference(source, self._best_snippet(self._evidence_text(source), ())),
                        )
                validated_context = " ".join(part for part in (item.summary, item.explanation) if part).strip()
                if validated_context:
                    finding.explanation = (
                        f"{finding.explanation}\n\nValidated LLM context (figures above remain deterministic): "
                        f"{validated_context}"
                    )
                    finding.category = "deterministic_plus_llm_context"
                    dimension_data[dimension]["llm_context"] = validated_context
                finding.evidence_references = list(dict.fromkeys(finding.evidence_references + item.evidence_ids))
                # Validated contextual assessment may raise, but never lower, the
                # deterministic risk level. It cannot alter reported/calculated values.
                finding.risk_level = max(
                    (finding.risk_level, item.risk_level),
                    key=lambda level: risk_order[level],
                )
                if finding.evidence_status == EvidenceStatus.UNAVAILABLE:
                    statuses = [
                        self._normalise_status(self._evidence_value(by_id[eid], "verification_status"))
                        for eid in item.evidence_ids if eid in by_id
                    ]
                    finding.evidence_status = self._combine_status(statuses)
            elif item and not item.evidence_ids:
                missing.append(f"{dimension}: LLM supplied no cited support; deterministic finding retained.")

            findings.append(finding)
            details[dimension] = finding.explanation
            risk_levels[dimension] = finding.risk_level

        period_metadata = dimension_data.pop("_period", {})
        details["Financial evidence by dimension"] = json.dumps(
            {
                "requested_fiscal_year": fiscal_year,
                "finding_type_definitions": {
                    "deterministic_financial_analysis": "Rule-based interpretation of extracted evidence and compatible calculations.",
                    "deterministic_plus_llm_context": "Deterministic findings enriched by validated LLM prose; figures and ratios remain unchanged.",
                    "unavailable_financial_information": "No supported financial conclusion was available.",
                },
                "thresholds": period_metadata.get("thresholds", {}),
                "screening_note": period_metadata.get(
                    "screening_note", "Thresholds are general screening indicators, not industry-adjusted investment judgments."
                ),
                "dimensions": dimension_data,
            },
            ensure_ascii=False,
            separators=(",", ":"),
            default=str,
        )
        # Preserve one set of missing/unavailable calculation information, scoped
        # to this report period. Successful calculations cannot also appear missing.
        for calc in selected_calculated:
            missing = [
                value for value in missing
                if not value.startswith(f"{calc.calculation_name} (")
            ]
        missing = list(dict.fromkeys(missing))
        if assessment:
            details["Key financial concerns"] = json.dumps(
                [item.model_dump(mode="json") for item in assessment.key_financial_concerns],
                ensure_ascii=False,
                separators=(",", ":"),
            )
            details["Recommended investor next steps"] = json.dumps(
                assessment.recommended_investor_next_steps,
                ensure_ascii=False,
                separators=(",", ":"),
            )
            llm_overall = assessment.overall_summary if references else None
        else:
            llm_overall = None

        cited_findings = [item for item in findings if item.evidence_references]
        overall_risk = max(
            (item.risk_level for item in cited_findings),
            key=lambda level: risk_order[level],
        ) if cited_findings else RiskLevel.UNKNOWN
        available_summaries = [item.summary for item in cited_findings]
        if available_summaries:
            overall_summary = (
                f"Deterministic financial assessment for {fiscal_year or 'the selected period'}: "
                + " ".join(available_summaries[:4])
            )
        else:
            overall_summary = "A supported financial conclusion is unavailable from the supplied evidence."
        details["Overall financial assessment"] = overall_summary
        if llm_overall:
            details["Validated LLM overall context"] = llm_overall
        cited_statuses = [references[evidence_id].verification_status for evidence_id in references]
        overall_status = self._combine_status(cited_statuses)
        if overall_status != EvidenceStatus.VERIFIED:
            missing.append("Independent verification of cited public sources has not been completed.")
        if not cited_findings:
            overall_risk = RiskLevel.UNKNOWN
        return AgentOutput(
            agent_name=self.name,
            analysis_id=analysis_id,
            findings=findings,
            detailed_explanations=details,
            evidence_references=list(references.values()),
            risk_level=overall_risk,
            risk_levels=risk_levels,
            evidence_status=overall_status,
            investor_impact=(assessment.investor_impact if assessment and references else overall_summary),
            missing_information=list(dict.fromkeys(missing)),
            execution_status=(ExecutionStatus.PARTIAL if missing or llm_failure or pipeline_error else ExecutionStatus.SUCCESS),
            error_details=None,
        )

    @staticmethod
    def _combine_status(statuses: List[EvidenceStatus]) -> EvidenceStatus:
        if not statuses:
            return EvidenceStatus.UNAVAILABLE
        if EvidenceStatus.UNVERIFIED in statuses:
            return EvidenceStatus.UNVERIFIED
        if EvidenceStatus.PARTIALLY_VERIFIED in statuses:
            return EvidenceStatus.PARTIALLY_VERIFIED
        return EvidenceStatus.VERIFIED
