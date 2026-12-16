import re
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Dict, Iterable, List, Optional, Tuple

from pydantic import BaseModel, Field

from app.financial.models import (
    EvidenceInput,
    ExtractionStatus,
    FinancialMetric,
    FinancialMetricKey,
    FinancialPeriodType,
    NormalizedFinancialValue,
    StatementType,
    UnresolvedFinancialFact,
)
from app.financial.normalizer import normalize_financial_value


@dataclass(frozen=True)
class _MetricSpec:
    key: FinancialMetricKey
    aliases: Tuple[str, ...]
    statement: StatementType


_SPECS = (
    _MetricSpec(FinancialMetricKey.CASH_AND_EQUIVALENTS, ("cash and cash equivalents", "cash equivalents", "cash balance"), StatementType.BALANCE_SHEET),
    _MetricSpec(FinancialMetricKey.SHORT_TERM_INVESTMENTS, ("short-term investments", "short term investments", "current investments"), StatementType.BALANCE_SHEET),
    _MetricSpec(FinancialMetricKey.SHAREHOLDERS_EQUITY, ("total stockholders' equity", "total shareholders' equity"), StatementType.BALANCE_SHEET),
    _MetricSpec(FinancialMetricKey.CURRENT_LIABILITIES, ("total current liabilities",), StatementType.BALANCE_SHEET),
    _MetricSpec(FinancialMetricKey.CURRENT_ASSETS, ("total current assets",), StatementType.BALANCE_SHEET),
    _MetricSpec(FinancialMetricKey.OPERATING_CASH_FLOW, ("net cash from operations",), StatementType.CASH_FLOW_STATEMENT),
    _MetricSpec(FinancialMetricKey.SHAREHOLDERS_EQUITY, ("shareholders' equity", "shareholders’ equity", "stockholders' equity", "total equity"), StatementType.BALANCE_SHEET),
    _MetricSpec(FinancialMetricKey.CURRENT_LIABILITIES, ("current liabilities",), StatementType.BALANCE_SHEET),
    _MetricSpec(FinancialMetricKey.TOTAL_LIABILITIES, ("total liabilities", "liabilities"), StatementType.BALANCE_SHEET),
    _MetricSpec(FinancialMetricKey.CURRENT_ASSETS, ("current assets",), StatementType.BALANCE_SHEET),
    _MetricSpec(FinancialMetricKey.TOTAL_ASSETS, ("total assets", "assets"), StatementType.BALANCE_SHEET),
    _MetricSpec(FinancialMetricKey.SHORT_TERM_DEBT, ("short-term debt", "short term debt", "current debt", "current portion of long-term debt"), StatementType.BALANCE_SHEET),
    _MetricSpec(FinancialMetricKey.LONG_TERM_DEBT, ("long-term debt", "long term debt", "non-current debt"), StatementType.BALANCE_SHEET),
    _MetricSpec(FinancialMetricKey.TOTAL_DEBT, ("total debt", "total borrowings"), StatementType.BALANCE_SHEET),
    _MetricSpec(FinancialMetricKey.OPERATING_CASH_FLOW, ("cash flow from operating activities", "operating cash flow", "net cash from operating activities"), StatementType.CASH_FLOW_STATEMENT),
    _MetricSpec(FinancialMetricKey.INVESTING_CASH_FLOW, ("cash flow from investing activities", "investing cash flow", "net cash from investing activities"), StatementType.CASH_FLOW_STATEMENT),
    _MetricSpec(FinancialMetricKey.FINANCING_CASH_FLOW, ("cash flow from financing activities", "financing cash flow", "net cash from financing activities"), StatementType.CASH_FLOW_STATEMENT),
    _MetricSpec(FinancialMetricKey.CAPITAL_EXPENDITURE, ("capital expenditures", "capital expenditure", "additions to property and equipment", "purchases of property and equipment", "capex"), StatementType.CASH_FLOW_STATEMENT),
    _MetricSpec(FinancialMetricKey.FREE_CASH_FLOW, ("free cash flow",), StatementType.CASH_FLOW_STATEMENT),
    _MetricSpec(FinancialMetricKey.COST_OF_REVENUE, ("total cost of revenue", "cost of revenue", "cost of sales", "cost of goods sold", "cogs"), StatementType.INCOME_STATEMENT),
    _MetricSpec(FinancialMetricKey.GROSS_PROFIT, ("gross profit", "gross margin"), StatementType.INCOME_STATEMENT),
    _MetricSpec(FinancialMetricKey.OPERATING_EXPENSES, ("operating expenses", "operating costs", "opex"), StatementType.INCOME_STATEMENT),
    _MetricSpec(FinancialMetricKey.RESEARCH_AND_DEVELOPMENT_EXPENSES, ("research and development", "research and development expenses", "research and development expense"), StatementType.INCOME_STATEMENT),
    _MetricSpec(FinancialMetricKey.SALES_AND_MARKETING_EXPENSES, ("sales and marketing", "sales and marketing expenses", "sales and marketing expense"), StatementType.INCOME_STATEMENT),
    _MetricSpec(FinancialMetricKey.GENERAL_AND_ADMINISTRATIVE_EXPENSES, ("general and administrative", "general and administrative expenses", "general and administrative expense"), StatementType.INCOME_STATEMENT),
    _MetricSpec(FinancialMetricKey.OPERATING_INCOME, ("operating income", "income from operations", "operating profit"), StatementType.INCOME_STATEMENT),
    _MetricSpec(FinancialMetricKey.NET_INCOME, ("net income", "net profit", "profit after tax"), StatementType.INCOME_STATEMENT),
    _MetricSpec(FinancialMetricKey.NET_LOSS, ("net loss", "loss for the period", "loss for the year"), StatementType.INCOME_STATEMENT),
    _MetricSpec(FinancialMetricKey.EBITDA, ("ebitda",), StatementType.INCOME_STATEMENT),
    _MetricSpec(FinancialMetricKey.REVENUE, ("recognized revenue", "recognised revenue", "total revenue", "revenue", "net sales", "sales revenue", "turnover"), StatementType.INCOME_STATEMENT),
)

_ALIAS_LOOKUP = sorted(
    ((alias, spec) for spec in _SPECS for alias in spec.aliases),
    key=lambda item: len(item[0]),
    reverse=True,
)
_ALIAS_PATTERN = re.compile(
    r"(?<![\w])(?P<label>"
    + "|".join(re.escape(alias) for alias, _ in _ALIAS_LOOKUP)
    + r")(?![\w])",
    re.IGNORECASE,
)
_VALUE_PATTERN = re.compile(
    r"(?P<value>\(?\s*[+\-−]?\s*(?:(?-i:[A-Z]{3})|[$€£₹¥])?\s*"
    r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?\s*(?:thousands?|millions?|billions?|"
    r"lakhs?|lacs?|crores?|thousand|million|billion|lakh|lac|crore|cr|mn|bn|[kmb])?"
    r"\s*(?:%|percent|percentage)?\s*(?-i:[A-Z]{3})?\s*\)?)",
    re.IGNORECASE,
)
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+|[\n;]+")
_PAGE_TAG = re.compile(r"\[Page\s+(\d+)\]", re.IGNORECASE)
_UNSUPPORTED_SCALE = re.compile(r"^(?:trillions?|quadrillions?|arab|kharab)\b", re.I)


class FinancialExtractionResult(BaseModel):
    metrics: List[FinancialMetric] = Field(default_factory=list)
    unresolved: List[UnresolvedFinancialFact] = Field(default_factory=list)
    missing_metrics: List[FinancialMetricKey] = Field(default_factory=list)


@dataclass
class _EvidenceContext:
    evidence: EvidenceInput
    text: str
    page_references: List[int] = field(default_factory=list)
    document_context: Dict[str, Any] = field(default_factory=dict)
    financial_tables: List[Dict[str, Any]] = field(default_factory=list)


def extract_financials(evidence_records: Iterable[Any]) -> FinancialExtractionResult:
    """Extract explicitly labelled facts from evidence records, without side effects."""
    result = FinancialExtractionResult()
    for record in evidence_records:
        evidence = EvidenceInput.model_validate(record)
        # Raw source text is preferred so summary text cannot be mistaken for a
        # separate claim. Fall back to the stored extraction summary if needed.
        text = evidence.raw_text.strip() or evidence.extracted_information.strip()
        if not text:
            continue
        source_metadata = evidence.source_metadata if isinstance(evidence.source_metadata, dict) else {}
        financial_tables = source_metadata.get("financial_tables", [])
        context = _EvidenceContext(
            evidence=evidence,
            text=text,
            page_references=_page_references(evidence.source_metadata),
            document_context=source_metadata.get("financial_context", {}),
            financial_tables=financial_tables if isinstance(financial_tables, list) else [],
        )
        table_keys = _extract_table_metrics(context, result)
        _extract_statement_metrics(context, result, exclude_keys=table_keys)
        _extract_funding(context, result)
    structured_keys = {
        metric.metric_key for metric in result.metrics
        if metric.extraction_method == "structured_table"
    }
    if structured_keys:
        # Detailed statement rows take precedence over narrative summaries for
        # the same metric; retain all structured sources and their provenance.
        result.metrics = [
            metric for metric in result.metrics
            if metric.metric_key not in structured_keys
            or metric.extraction_method == "structured_table"
        ]
    explicit_currencies: Dict[tuple, set[str]] = {}
    for metric in result.metrics:
        if metric.currency_code and metric.normalized_value is not None:
            fact = _metric_fact_identity(metric)
            explicit_currencies.setdefault(fact, set()).add(metric.currency_code.upper())
    if explicit_currencies:
        # If independent primary sources report the identical metric, period,
        # and amount, retain the copy carrying an explicit source currency.
        # This does not infer a currency for a lone unqualified dollar value.
        result.metrics = [
            metric for metric in result.metrics
            if metric.currency_code is not None
            or not explicit_currencies.get(_metric_fact_identity(metric))
        ]
    found_keys = {metric.metric_key for metric in result.metrics}
    found_keys.update(fact.metric_key for fact in result.unresolved if fact.metric_key is not None)
    result.missing_metrics = [key for key in FinancialMetricKey if key not in found_keys]
    return result


def _extract_table_metrics(
    context: _EvidenceContext,
    result: FinancialExtractionResult,
) -> set[FinancialMetricKey]:
    """Extract labelled statement rows while retaining their column context."""
    table_context = ""
    rows: List[tuple[str, List[str]]] = []
    in_table = False
    found: set[FinancialMetricKey] = set()

    def process_table() -> None:
        nonlocal rows, table_context
        if not rows:
            return
        statement_text = table_context.casefold()
        statement = _statement_type(statement_text)
        if statement is None:
            rows = []
            return
        period_type = (
            FinancialPeriodType.POINT_IN_TIME
            if statement == StatementType.BALANCE_SHEET
            else FinancialPeriodType.ANNUAL
        )
        table_header_context = table_context + " " + " ".join(
            line for line, _ in rows[:6]
        )
        currency_code, unit_scale = _table_units(context.document_context, table_header_context)
        year_columns: Dict[int, int] = {}
        header_row_index = None
        for row_index, (line, cells) in enumerate(rows[:8]):
            years = [
                re.search(r"\b(19\d{2}|20\d{2})\b", cell)
                for cell in cells
            ]
            present = [(index, int(match.group(1))) for index, match in enumerate(years) if match]
            if len(present) >= 2:
                year_columns = dict(present)
                header_row_index = row_index
                break
        if not year_columns:
            context_years = [int(item) for item in re.findall(r"\b(?:FY\s*)?(19\d{2}|20\d{2})\b", table_context, re.I)]
            context_years = list(dict.fromkeys(context_years))
            if len(context_years) == 1:
                year_columns = {-1: context_years[0]}

        for row_index, (line, cells) in enumerate(rows):
            if not cells:
                continue
            label = _clean_table_label(cells[0])
            spec = _table_spec(label)
            if spec is None or spec.statement != statement:
                continue
            values: List[tuple[Any, str]] = []
            if header_row_index is not None and row_index <= header_row_index:
                continue
            for cell_index, cell in enumerate(cells[1:], start=1):
                candidate = cell.strip()
                if candidate in {"", "(", ")"}:
                    continue
                if candidate == "$" and cell_index + 1 < len(cells) - 1:
                    continue
                if cell_index > 1 and cells[cell_index - 1].strip() == "(":
                    candidate = f"({candidate})"
                elif cell_index > 1 and cells[cell_index - 1].strip() == "$":
                    candidate = f"$ {candidate}"
                elif (candidate.startswith("(") and cell_index + 1 < len(cells)
                      and cells[cell_index + 1].strip() == ")"):
                    candidate = f"{candidate})"
                parsed = normalize_financial_value(
                    candidate,
                    default_currency_code=currency_code,
                    default_unit_scale=unit_scale,
                )
                if parsed is not None and parsed.normalized_unit == "currency":
                    values.append((parsed, candidate))
            if not values:
                continue
            ordered_years = [year for _, year in sorted(year_columns.items())]
            if not ordered_years and len(values) == 1:
                ordered_years = [-1]
            if len(ordered_years) != len(values):
                result.unresolved.append(_unresolved(
                    context,
                    spec.key,
                    "multiple statement values are present but their reporting-period columns are not identifiable",
                    _clean_excerpt(line),
                    _pages_for_excerpt(context, line),
                ))
                continue
            for year, (parsed, original) in zip(ordered_years, values):
                period: Dict[str, Any] = {"period_type": period_type}
                if year > 0:
                    period["fiscal_year"] = year
                    period["reporting_period_label"] = (
                        f"As of June 30, {year}"
                        if period_type == FinancialPeriodType.POINT_IN_TIME
                        else f"FY{year}"
                    )
                    if re.search(r"June\s+30|Jun\.?\s+30", table_header_context, re.I):
                        period["period_end_date"] = date(year, 6, 30)
                        if period_type == FinancialPeriodType.ANNUAL:
                            period["period_start_date"] = date(year - 1, 7, 1)
                # Lead with the exact structured row so the cited excerpt always
                # contains the label and value being asserted. The trailing
                # context adds the statement heading and units without allowing
                # unrelated text after a long table to displace the row.
                excerpt = _clean_excerpt(f"{line} | {table_context[:350]}")
                metric = _metric(
                    context,
                    spec,
                    label,
                    parsed,
                    excerpt,
                    _pages_for_excerpt(context, line),
                    period,
                    "actual",
                    extraction_method="structured_table",
                )
                result.metrics.append(metric)
                found.add(spec.key)
        rows = []

    table_text = context.text
    if context.financial_tables:
        blocks = []
        for table in context.financial_tables:
            if not isinstance(table, dict) or not isinstance(table.get("rows"), list):
                continue
            table_context_value = str(table.get("context", ""))[:1200]
            lines = [f"[TABLE CONTEXT] {table_context_value}"]
            for row in table["rows"]:
                if isinstance(row, list):
                    cells = [str(cell).replace("|", " ")[:256] for cell in row[:24]]
                    lines.append("| " + " | ".join(cells) + " |")
            lines.append("[END TABLE]")
            blocks.append("\n".join(lines))
        if blocks:
            table_text = "\n".join(blocks)

    for line in table_text.splitlines():
        stripped = line.strip()
        if stripped.startswith("[TABLE CONTEXT]"):
            if in_table:
                process_table()
            in_table = True
            table_context = stripped[len("[TABLE CONTEXT]"):].strip()
            rows = []
        elif in_table and stripped == "[END TABLE]":
            process_table()
            in_table = False
        elif in_table and stripped.startswith("|") and stripped.endswith("|"):
            cells = [cell.strip() for cell in stripped.strip("|").split("|")]
            rows.append((stripped, cells))
        elif in_table and stripped and not stripped.startswith("[Page "):
            table_context += " " + stripped[:300]
    if in_table:
        process_table()
    return found


def _statement_type(context: str) -> Optional[StatementType]:
    heading = re.compile(
        r"comprehensive\s+income\s+statements?|balance\s+sheets?|"
        r"(?:statements?\s+of\s+)?cash\s+flows?|"
        r"statements?\s+of\s+(?:income|operations)|income\s+statements?",
        re.I,
    )
    matches = list(heading.finditer(context))
    if not matches:
        return None
    latest = matches[-1].group(0).casefold()
    # Comprehensive income statements are separate primary statements; their
    # repeated net-income rows must not compete with the income statement.
    if latest.startswith("comprehensive"):
        return None
    if "balance" in latest:
        return StatementType.BALANCE_SHEET
    if "cash" in latest:
        return StatementType.CASH_FLOW_STATEMENT
    return StatementType.INCOME_STATEMENT


def _table_units(
    document_context: Dict[str, Any],
    table_context: str,
) -> tuple[Optional[str], Optional[str]]:
    currency = document_context.get("currency_code") if isinstance(document_context, dict) else None
    code = re.search(r"\b(USD|EUR|GBP|INR|CAD|AUD|JPY|CNY|CHF)\b|U\.S\. dollars?|US dollars?", table_context, re.I)
    if code:
        token = code.group(0).upper()
        currency = "USD" if token in {"U.S. DOLLARS", "US DOLLARS"} else token
    scale = document_context.get("unit_scale") if isinstance(document_context, dict) else None
    scale_match = re.search(r"\b(?:in\s+)?(thousands?|millions?|billions?)\b", table_context, re.I)
    if scale_match and re.search(r"\b(?:in|amounts?|dollars?)\b", table_context[max(0, scale_match.start()-50):scale_match.end()+30], re.I):
        scale = scale_match.group(1).lower().rstrip("s")
    return currency, scale


def _clean_table_label(value: str) -> str:
    value = re.sub(r"\[[^]]+\]", "", value)
    value = re.sub(r"\s+\d+$", "", value)
    value = re.sub(r"[’‘`´�]", "'", value)
    return value.strip().rstrip(":").casefold().replace("’", "'")


def _metric_fact_identity(metric: FinancialMetric) -> tuple:
    if metric.period_start_date or metric.period_end_date:
        period = (metric.period_start_date, metric.period_end_date, metric.period_type)
    elif metric.fiscal_year is not None:
        period = (metric.fiscal_year, metric.fiscal_quarter, metric.period_type)
    else:
        period = (re.sub(r"\s+", " ", metric.reporting_period_label or "").casefold(), metric.period_type)
    return metric.metric_key, period, metric.normalized_value, metric.normalized_unit


def _table_spec(label: str) -> Optional[_MetricSpec]:
    exact = _spec_for(label)
    if exact:
        return exact
    # Statement row labels sometimes carry a short note after the recognized
    # metric. Reject broader suffixes that could change the meaning.
    for alias, spec in _ALIAS_LOOKUP:
        if label.startswith(alias.casefold() + " ") and re.fullmatch(r"\s*\([^)]{1,20}\)\s*", label[len(alias):]):
            return spec
    return None


def _extract_statement_metrics(
    context: _EvidenceContext,
    result: FinancialExtractionResult,
    *,
    exclude_keys: Optional[set[FinancialMetricKey]] = None,
) -> None:
    for sentence in _sentences(context.text):
        if "|" in sentence or "[TABLE CONTEXT]" in sentence:
            continue
        matches = list(_ALIAS_PATTERN.finditer(sentence))
        for index, label_match in enumerate(matches):
            spec = _spec_for(label_match.group("label"))
            if spec is None:
                continue
            if exclude_keys and spec.key in exclude_keys:
                continue
            end = matches[index + 1].start() if index + 1 < len(matches) else len(sentence)
            segment = sentence[label_match.end():end]
            values = [
                match for match in _VALUE_PATTERN.finditer(segment)
                if not _is_period_or_percentage(segment, match)
            ]
            excerpt = _clean_excerpt(sentence)
            pages = _pages_for_excerpt(context, excerpt)
            if not values:
                continue
            if any(_has_unsupported_scale(segment, value) for value in values):
                result.unresolved.append(_unresolved(context, spec.key, "the amount uses a scale that is not supported", excerpt, pages, ExtractionStatus.UNRESOLVED))
                continue
            if len(values) != 1:
                result.unresolved.append(_unresolved(context, spec.key, "multiple amounts are associated with this metric", excerpt, pages))
                continue
            parsed = normalize_financial_value(
                values[0].group("value"),
                default_currency_code=context.document_context.get("currency_code"),
                default_unit_scale=context.document_context.get("unit_scale"),
            )
            if parsed is None:
                result.unresolved.append(_unresolved(context, spec.key, "the amount format is unsupported or ambiguous", excerpt, pages, ExtractionStatus.UNRESOLVED))
                continue
            result.metrics.append(_metric(
                context, spec, label_match.group("label"), parsed, excerpt, pages,
                _period(sentence), _actuality(sentence),
            ))


def _extract_funding(context: _EvidenceContext, result: FinancialExtractionResult) -> None:
    for sentence in _sentences(context.text):
        if not re.search(r"\b(raised|raising|funding|fundraise|fundraising|financing round|investment round)\b", sentence, re.I):
            continue
        excerpt = _clean_excerpt(sentence)
        pages = _pages_for_excerpt(context, excerpt)
        amount_match = re.search(
            r"\b(?:raised|secured|received|funding(?:\s+of)?|investment(?:\s+of)?)\s*(?:a\s+|an\s+)?(?:total(?:ling|ing)?\s*)?"
            r"(?P<amount>\(?\s*[+\-−]?\s*(?:(?-i:[A-Z]{3})|[$€£₹¥])?\s*"
            r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?\s*(?:thousands?|millions?|billions?|lakhs?|lacs?|crores?|"
            r"thousand|million|billion|lakh|lac|crore|cr|mn|bn|[kmb])?\s*(?-i:[A-Z]{3})?\s*\)?)",
            sentence,
            re.I,
        )
        if amount_match:
            parsed = normalize_financial_value(amount_match.group("amount"))
            if parsed and not _UNSUPPORTED_SCALE.match(sentence[amount_match.end():].lstrip()):
                spec = _MetricSpec(FinancialMetricKey.FUNDING_RAISED, ("funding raised",), StatementType.FUNDING)
                result.metrics.append(_metric(
                    context, spec, "funding raised", parsed, excerpt, pages,
                    _period(sentence), _actuality(sentence),
                ))
            else:
                result.unresolved.append(_unresolved(
                    context,
                    FinancialMetricKey.FUNDING_RAISED,
                    "the funding amount uses an unsupported currency or scale",
                    excerpt,
                    pages,
                    ExtractionStatus.UNRESOLVED,
                ))

        round_match = re.search(r"\b(pre[- ]?seed|seed|series\s+[A-Z]|series\s+[0-9]+|angel|bridge|venture debt|grant)\s+(?:funding\s+)?round\b", sentence, re.I)
        if round_match:
            _append_text_metric(context, result, FinancialMetricKey.FUNDING_ROUND, "funding round", round_match.group(0), excerpt, pages, _period(sentence))
            _append_text_metric(context, result, FinancialMetricKey.FUNDING_STAGE, "funding stage", round_match.group(1), excerpt, pages, _period(sentence))
        elif re.search(r"\b(pre[- ]?seed|seed|series\s+[A-Z]|series\s+[0-9]+|angel|bridge)\b", sentence, re.I):
            stage = re.search(r"\b(pre[- ]?seed|seed|series\s+[A-Z]|series\s+[0-9]+|angel|bridge)\b", sentence, re.I)
            if stage:
                _append_text_metric(context, result, FinancialMetricKey.FUNDING_STAGE, "funding stage", stage.group(1), excerpt, pages, _period(sentence))

        date_match = re.search(
            r"\b(?:on\s+)?(?P<date>\d{4}-\d{2}-\d{2}|(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\s+\d{1,2},?\s+\d{4})\b",
            sentence,
            re.I,
        )
        if date_match:
            parsed_date = _parse_date(date_match.group("date"))
            if parsed_date:
                result.metrics.append(_funding_date_metric(context, excerpt, pages, parsed_date=parsed_date))
        else:
            partial_date = re.search(
                r"\b(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|"
                r"Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|"
                r"Dec(?:ember)?)\s+\d{4}\b",
                sentence,
                re.I,
            )
            if partial_date:
                result.metrics.append(_funding_date_metric(
                    context, excerpt, pages, date_text=partial_date.group(0)
                ))
        investors = re.search(r"\b(?:led by|investors? (?:include|included|were)|backed by|from)\s+(?P<names>[A-Z][\w&.,'’ -]{1,100})", sentence)
        if investors:
            names = re.split(r"\s+(?:and|alongside)\s+|,\s*", investors.group("names"), maxsplit=3)[0:4]
            names = [name.strip(" .") for name in names if name.strip(" .")]
            if names:
                _append_text_metric(context, result, FinancialMetricKey.NAMED_INVESTORS, "named investors", ", ".join(names), excerpt, pages, _period(sentence))


def _metric(context: _EvidenceContext, spec: _MetricSpec, label: str,
            parsed: NormalizedFinancialValue, excerpt: str, pages: List[int],
            period: Dict[str, Any], actuality: Optional[str],
            extraction_method: str = "deterministic_label_match") -> FinancialMetric:
    return FinancialMetric(
        metric_key=spec.key,
        original_metric_label=label,
        normalized_value=parsed.normalized_value,
        original_numeric_value=parsed.original_numeric_value,
        currency_code=parsed.currency_code,
        currency_symbol=parsed.currency_symbol,
        original_unit_scale=parsed.original_unit_scale,
        normalized_unit=parsed.normalized_unit,
        statement_type=spec.statement,
        source_evidence_id=context.evidence.id,
        source_url=context.evidence.source_url,
        source_title=context.evidence.source_title,
        source_category=context.evidence.source_category,
        source_publication_date=context.evidence.publication_date,
        source_retrieval_date=context.evidence.retrieval_date,
        supporting_excerpt=excerpt,
        pdf_page_references=pages,
        evidence_verification_status=context.evidence.verification_status,
        extraction_method=extraction_method,
        actuality=actuality,
        **period,
    )


def _append_text_metric(context: _EvidenceContext, result: FinancialExtractionResult,
                        key: FinancialMetricKey, label: str, value: str,
                        excerpt: str, pages: List[int], period: Dict[str, Any]) -> None:
    result.metrics.append(FinancialMetric(
        metric_key=key,
        original_metric_label=label,
        text_value=value,
        statement_type=StatementType.FUNDING,
        source_evidence_id=context.evidence.id,
        source_url=context.evidence.source_url,
        source_title=context.evidence.source_title,
        source_category=context.evidence.source_category,
        source_publication_date=context.evidence.publication_date,
        source_retrieval_date=context.evidence.retrieval_date,
        supporting_excerpt=excerpt,
        pdf_page_references=pages,
        evidence_verification_status=context.evidence.verification_status,
        actuality=_actuality(excerpt),
        **period,
    ))


def _funding_date_metric(
    context: _EvidenceContext,
    excerpt: str,
    pages: List[int],
    *,
    parsed_date: Optional[date] = None,
    date_text: Optional[str] = None,
) -> FinancialMetric:
    return FinancialMetric(
        metric_key=FinancialMetricKey.FUNDING_DATE,
        original_metric_label="funding date",
        date_value=parsed_date,
        text_value=date_text,
        reporting_period_label=parsed_date.isoformat() if parsed_date else date_text,
        statement_type=StatementType.FUNDING,
        source_evidence_id=context.evidence.id,
        source_url=context.evidence.source_url,
        source_title=context.evidence.source_title,
        source_category=context.evidence.source_category,
        source_publication_date=context.evidence.publication_date,
        source_retrieval_date=context.evidence.retrieval_date,
        supporting_excerpt=excerpt,
        pdf_page_references=pages,
        evidence_verification_status=context.evidence.verification_status,
        actuality=_actuality(excerpt),
    )


def _spec_for(label: str) -> Optional[_MetricSpec]:
    lowered = label.lower()
    return next((spec for alias, spec in _ALIAS_LOOKUP if alias.lower() == lowered), None)


def _sentences(text: str) -> List[str]:
    return [_clean_excerpt(item) for item in _SENTENCE_SPLIT.split(text) if _clean_excerpt(item)]


def _clean_excerpt(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()[:1200]


def _period(sentence: str) -> Dict[str, Any]:
    result: Dict[str, Any] = {}
    year: Optional[int] = None
    quarter_match = re.search(r"\bQ([1-4])\s*(?:FY\s*)?((?:19|20)\d{2})\b|\bFY\s*((?:19|20)\d{2})\s*Q([1-4])\b", sentence, re.I)
    if quarter_match:
        result["period_type"] = FinancialPeriodType.QUARTERLY
        if quarter_match.group(2):
            result["fiscal_quarter"] = int(quarter_match.group(1))
            year = int(quarter_match.group(2))
        else:
            year = int(quarter_match.group(3))
            result["fiscal_quarter"] = int(quarter_match.group(4))
    fy = re.search(r"\b(?:FY|fiscal\s+year)\s*((?:19|20)\d{2})(?:\s*[-/]\s*((?:19|20)?\d{2}))?\b", sentence, re.I)
    if fy:
        year = int(fy.group(1))
        result["reporting_period_label"] = fy.group(0)
        result["period_type"] = FinancialPeriodType.ANNUAL
    elif year is None:
        calendar = re.search(
            r"\b(?:CY\s*|calendar year\s+|in\s+|for\s+|during\s+)"
            r"((?:19|20)\d{2})\b|\b((?:19|20)\d{2})\s+(?:actual\s+|forecast\s+)?(?:revenue|income|sales)\b",
            sentence,
            re.I,
        )
        if calendar:
            year = int(calendar.group(1) or calendar.group(2))
            result["reporting_period_label"] = str(year)
    elif "fiscal_quarter" in result:
        result["reporting_period_label"] = f"Q{result['fiscal_quarter']} FY{year}"
    if year:
        result["fiscal_year"] = year
    date_pattern = (
        r"(?:\d{4}-\d{2}-\d{2}|(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|"
        r"May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|"
        r"Nov(?:ember)?|Dec(?:ember)?)\s+\d{1,2},?\s+\d{4})"
    )
    date_range = re.search(
        rf"\b(?:from|between)\s+(?P<start>{date_pattern})\s+(?:to|and)\s+(?P<end>{date_pattern})\b",
        sentence,
        re.I,
    )
    if date_range:
        start_date = _parse_date(date_range.group("start"))
        end_date = _parse_date(date_range.group("end"))
        if start_date and end_date:
            result["period_start_date"] = start_date
            result["period_end_date"] = end_date
    ended = re.search(
        r"\b(?:year|quarter|period)\s+ended\s+(?P<date>\d{4}-\d{2}-\d{2}|"
        r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|"
        r"Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|"
        r"Dec(?:ember)?)\s+\d{1,2},?\s+\d{4})",
        sentence,
        re.I,
    )
    if ended:
        end_date = _parse_date(ended.group("date"))
        if end_date:
            result["period_end_date"] = end_date
            result.setdefault("period_type", FinancialPeriodType.ANNUAL)
            if year is None:
                result["fiscal_year"] = end_date.year
    as_of = re.search(
        r"\b(?:as of|at)\s+(?P<date>\d{4}-\d{2}-\d{2}|"
        r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|"
        r"Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|"
        r"Dec(?:ember)?)\s+\d{1,2},?\s+\d{4})",
        sentence,
        re.I,
    )
    if as_of:
        point_date = _parse_date(as_of.group("date"))
        if point_date:
            result["period_type"] = FinancialPeriodType.POINT_IN_TIME
            result["period_end_date"] = point_date
            result["fiscal_year"] = point_date.year
    return result


def _actuality(sentence: str) -> Optional[str]:
    if re.search(r"\b(forecast|projected|projection|target|expected|budgeted|plan(?:ned)?)\b", sentence, re.I):
        return "forecast_or_target"
    if re.search(r"\b(actual|reported|recorded|for the year ended|year ended|historical)\b", sentence, re.I):
        return "actual"
    return None


def _parse_date(value: str) -> Optional[date]:
    for pattern in ("%Y-%m-%d", "%B %d, %Y", "%B %d %Y", "%b %d, %Y", "%b %d %Y"):
        try:
            return datetime.strptime(value, pattern).date()
        except ValueError:
            continue
    return None


def _page_references(metadata: Dict[str, Any]) -> List[int]:
    value = metadata.get("page_references", []) if isinstance(metadata, dict) else []
    if not isinstance(value, (list, tuple)):
        return []
    return sorted({page for page in value if isinstance(page, int) and page > 0})


def _pages_for_excerpt(context: _EvidenceContext, excerpt: str) -> List[int]:
    excerpt_tag = _PAGE_TAG.search(excerpt)
    if excerpt_tag:
        return [int(excerpt_tag.group(1))]
    position = context.text.find(excerpt)
    if position >= 0:
        preceding = list(_PAGE_TAG.finditer(context.text, 0, position + 1))
        if preceding:
            return [int(preceding[-1].group(1))]
    return context.page_references


def _is_period_or_percentage(segment: str, match: re.Match) -> bool:
    value = match.group("value").strip()
    # Percent changes are not monetary statement values. Bare years and
    # quarter numbers describe periods rather than amounts.
    if re.search(r"(?:%|percent|percentage)\s*\)?$", value, re.I):
        return True
    date_spans = re.finditer(
        r"\b\d{4}-\d{2}-\d{2}\b|\b(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|"
        r"Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\s+"
        r"\d{1,2},?\s+\d{4}\b",
        segment,
        re.I,
    )
    if any(span.start() <= match.start() and match.end() <= span.end() for span in date_spans):
        return True
    bare = re.fullmatch(r"\(?\s*(\d{1,4})\s*\)?", value)
    if not bare:
        return False
    number = int(bare.group(1))
    if 1900 <= number <= 2099:
        return True
    before = segment[max(0, match.start() - 5):match.start()]
    after = segment[match.end():match.end() + 8]
    return bool(re.search(r"Q\s*$", before, re.I) or re.match(r"\s*FY\b", after, re.I))


def _has_unsupported_scale(segment: str, match: re.Match) -> bool:
    return _UNSUPPORTED_SCALE.match(segment[match.end():].lstrip()) is not None


def _unresolved(context: _EvidenceContext, key: FinancialMetricKey, reason: str,
                excerpt: str, pages: List[int],
                status: ExtractionStatus = ExtractionStatus.AMBIGUOUS) -> UnresolvedFinancialFact:
    return UnresolvedFinancialFact(
        metric_key=key,
        reason=reason,
        supporting_excerpt=excerpt,
        source_evidence_id=context.evidence.id,
        source_url=context.evidence.source_url,
        source_title=context.evidence.source_title,
        evidence_verification_status=context.evidence.verification_status,
        pdf_page_references=pages,
        extraction_status=status,
    )
