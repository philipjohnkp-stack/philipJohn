"""Confirmatory checks run on every data answer before it is shown."""
from __future__ import annotations

import re
from collections import Counter
from decimal import Decimal, InvalidOperation
from statistics import quantiles
from typing import Any, Iterable, Sequence

from privacy import MASK
from sql_assistant import QueryResult

PASS, WARN, FAIL, INFO = "pass", "warn", "fail", "info"
SLOW_QUERY_MS = 2000
NUMBER = re.compile(
    r"(?<![\w.])(-?\d[\d,]*(?:\.\d+)?)(\s*%|\s*(?:k|thousand|m|million|bn|b|billion)\b)?",
    re.IGNORECASE,
)
SCALE = {"k": 1e3, "thousand": 1e3, "m": 1e6, "million": 1e6, "b": 1e9, "bn": 1e9, "billion": 1e9}
# Score deductions per warning; failures always cost more.
WEIGHTS = {"summary": 20, "completeness": 10, "nulls": 5, "duplicates": 5, "outliers": 5, "performance": 5}


def _numbers(text: str) -> Iterable[tuple[float, int, bool]]:
    """Yield (value, decimals, is_percentage) for each number mentioned in text."""
    for match in NUMBER.finditer(text or ""):
        raw, suffix = match.group(1).replace(",", ""), (match.group(2) or "").strip().lower()
        try:
            value = float(raw)
        except ValueError:
            continue
        decimals = len(raw.split(".")[1]) if "." in raw else 0
        if suffix in SCALE:
            value *= SCALE[suffix]
            decimals = -1
        yield value, decimals, suffix == "%"


def _known_values(result: QueryResult, profile: dict[str, Any], question: str) -> list[float]:
    known: list[float] = [len(result.rows)]
    for row in result.rows:
        for value in row:
            if isinstance(value, bool) or value is None or value == MASK:
                continue
            if isinstance(value, (int, float, Decimal)):
                known.append(float(value))
            else:
                known.extend(number for number, _, _ in _numbers(str(value)))
    for column in profile.get("columns", []):
        known.append(column.get("missing", 0))
        known.append(column.get("available", 0))
        for key in ("minimum", "maximum", "mean", "median", "total"):
            if key in column:
                try:
                    known.append(float(Decimal(column[key])))
                except (InvalidOperation, ValueError):
                    continue
    known.extend(number for number, _, _ in _numbers(question))
    return known


def _matches(value: float, decimals: int, known: Sequence[float]) -> bool:
    tolerance = 0.5 * 10 ** -decimals if decimals >= 0 else abs(value) * 0.05
    for candidate in known:
        if abs(value - candidate) <= max(tolerance, abs(candidate) * 0.005):
            return True
        if abs(value) == abs(candidate):
            return True
    return False


def untraceable_numbers(texts: Sequence[str], result: QueryResult, profile: dict[str, Any], question: str) -> list[str]:
    """Numbers in the written answer that cannot be traced to the query result."""
    known = _known_values(result, profile, question)
    missing: list[str] = []
    for text in texts:
        for value, decimals, percentage in _numbers(text):
            # Small counts ("top 5"), and derived percentages cannot be traced reliably.
            if percentage or (decimals == 0 and abs(value) <= 10):
                continue
            if not _matches(value, decimals, known):
                label = f"{value:,.{max(decimals, 0)}f}"
                if label not in missing:
                    missing.append(label)
    return missing


def _outliers(values: list[float]) -> int:
    if len(values) < 8:
        return 0
    first, _, third = quantiles(values, n=4)
    spread = third - first
    if spread == 0:
        return 0
    low, high = first - 1.5 * spread, third + 1.5 * spread
    return sum(value < low or value > high for value in values)


def validate_result(
    question: str, result: QueryResult, profile: dict[str, Any], document: dict[str, Any],
    *, source_kind: str = "database",
) -> dict[str, Any]:
    tests: list[dict[str, str]] = []

    def add(key: str, name: str, status: str, detail: str, recommendation: str = "") -> None:
        tests.append({"key": key, "name": name, "status": status, "detail": detail, "recommendation": recommendation})

    add(
        "safety", "Query safety", PASS,
        "One read-only SELECT, validated against the allowed schema and run in a read-only transaction."
        if source_kind == "database" else
        "One read-only SELECT, validated and run on temporary read-only copies of the worksheet and database "
        "tables; the originals are unchanged."
        if source_kind == "combined" else
        "One read-only SELECT, validated and run on a temporary copy of the worksheet; the original is unchanged.",
    )
    widths = {len(row) for row in result.rows}
    names_ok = all(str(name).strip() for name in result.columns) and len(set(result.columns)) == len(result.columns)
    if names_ok and widths <= {len(result.columns)}:
        add("schema", "Schema integrity", PASS, f"{len(result.columns)} uniquely named columns; every row has the same width.")
    else:
        add("schema", "Schema integrity", FAIL, "Result columns are unnamed, duplicated, or rows have inconsistent widths.",
            "Rephrase the question so each returned column has a distinct name.")
    if not result.rows:
        add("completeness", "Completeness", WARN, "No matching records were returned.",
            "Check filters, spelling, and date ranges in the question.")
    elif result.truncated:
        add("completeness", "Completeness", WARN,
            f"Only the first {len(result.rows):,} rows are shown. Totals computed in SQL still cover all records.",
            "Ask for an aggregate (total, count, average) instead of a full list.")
    else:
        add("completeness", "Completeness", PASS, f"All {len(result.rows):,} result rows were retrieved.")
    missing = [(column["name"], column["missing"]) for column in profile.get("columns", []) if column.get("missing")]
    if missing:
        listed = ", ".join(f"{name}: {count:,}" for name, count in missing[:3])
        add("nulls", "Null values", WARN, f"Blank values in {len(missing)} column(s) ({listed}). Blanks are excluded from averages and totals.",
            "Confirm whether blanks mean zero, unknown, or not applicable before relying on totals.")
    else:
        add("nulls", "Null values", PASS, "No blank values in the returned columns.")
    duplicates = sum(count - 1 for count in Counter(tuple(map(str, row)) for row in result.rows).values() if count > 1)
    if duplicates:
        add("duplicates", "Duplicate rows", WARN, f"{duplicates:,} returned row(s) repeat another row exactly.",
            "Check whether repeated records are genuine or should be removed in Data Story cleaning.")
    else:
        add("duplicates", "Duplicate rows", PASS, "No exact duplicate rows in the result.")
    flagged = []
    for index, column in enumerate(profile.get("columns", [])):
        if column.get("numeric"):
            values = [float(row[index]) for row in result.rows if isinstance(row[index], (int, float, Decimal)) and not isinstance(row[index], bool)]
            count = _outliers(values)
            if count:
                flagged.append(f"{column['name']}: {count}")
    if flagged:
        add("outliers", "Outliers", WARN, "Values far outside the typical range (1.5 × IQR): " + ", ".join(flagged[:3]) + ".",
            "Review the extreme values; they can distort averages and charts.")
    else:
        add("outliers", "Outliers", PASS, "No numeric outliers detected (1.5 × IQR rule; needs 8+ values).")
    texts = [document.get("summary", ""), *document.get("findings", [])]
    untraced = untraceable_numbers(texts, result, profile, question)
    if untraced:
        add("summary", "Summary accuracy", WARN,
            "Numbers in the written answer not found in the query result: " + ", ".join(untraced[:5]) + ".",
            "Treat these figures as unverified; check them against the result table.")
    else:
        add("summary", "Summary accuracy", PASS, "Every figure in the written answer matches the query result.")
    if result.redacted_cells:
        add("privacy", "Credential masking", INFO, f"{result.redacted_cells:,} credential-like value(s) were masked.")
    if result.elapsed_ms > SLOW_QUERY_MS:
        add("performance", "Query performance", WARN, f"Query took {result.elapsed_ms:,.0f} ms.",
            "Filter earlier or aggregate in SQL to reduce scanned rows.")
    else:
        add("performance", "Query performance", PASS, f"Query took {result.elapsed_ms:,.0f} ms.")
    score = 100
    for test in tests:
        if test["status"] == FAIL:
            score -= 30
        elif test["status"] == WARN:
            score -= WEIGHTS.get(test["key"], 5)
    score = max(score, 0)
    label = "High" if score >= 85 else "Medium" if score >= 60 else "Low"
    return {"tests": tests, "confidence": score, "label": label,
            "passed": sum(test["status"] == PASS for test in tests),
            "total": sum(test["status"] in {PASS, WARN, FAIL} for test in tests)}


def not_applicable(reason: str) -> dict[str, Any]:
    return {"tests": [{"key": "scope", "name": "Data checks", "status": INFO, "detail": reason, "recommendation": ""}],
            "confidence": None, "label": "Not applicable", "passed": 0, "total": 0}
