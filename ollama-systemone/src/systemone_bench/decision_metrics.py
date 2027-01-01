from __future__ import annotations

import math
import statistics
from decimal import Decimal
from typing import Any


_NUMERIC_TYPES = (int, float, Decimal)


def percentile(values: list[float], p: float) -> float:
    if not values:
        return math.nan
    xs = sorted(values)
    k = (len(xs) - 1) * p
    lo, hi = math.floor(k), math.ceil(k)
    if lo == hi:
        return xs[lo]
    return xs[lo] * (hi - k) + xs[hi] * (k - lo)


def answer_value(answer: dict[str, Any], qtype: str) -> Any:
    if qtype == "choice":
        return answer.get("choice")
    if qtype == "noul":
        value = answer.get("noul")
        if isinstance(value, bool):
            return value
        if isinstance(value, _NUMERIC_TYPES) and not isinstance(value, bool):
            return value >= 0.5
        return value
    if qtype == "score":
        return answer.get("score")
    return None


def answer_confidence(answer: dict[str, Any], qtype: str) -> float | None:
    confidence = answer.get("confidence")
    if isinstance(confidence, _NUMERIC_TYPES) and not isinstance(confidence, bool):
        return float(confidence)
    if (
        qtype == "noul"
        and isinstance(answer.get("noul"), _NUMERIC_TYPES)
        and not isinstance(answer.get("noul"), bool)
    ):
        probability = float(answer["noul"])
        return max(probability, 1.0 - probability)
    return None


def correct(prediction: Any, expected: Any, qtype: str) -> bool | None:
    if expected is None:
        return None
    if (
        qtype == "score"
        and isinstance(expected, _NUMERIC_TYPES)
        and not isinstance(expected, bool)
        and isinstance(prediction, _NUMERIC_TYPES)
        and not isinstance(prediction, bool)
    ):
        return round(float(prediction)) == round(float(expected))
    return prediction == expected


def parse_thresholds(spec: str) -> list[float]:
    result: list[float] = []
    for raw in spec.split(","):
        value = raw.strip()
        if not value:
            continue
        threshold = float(value)
        if not math.isfinite(threshold) or not 0.0 <= threshold <= 1.0:
            raise ValueError("thresholds must be finite and between 0 and 1")
        result.append(threshold)
    if not result:
        raise ValueError("at least one threshold is required")
    if len(set(result)) != len(result):
        raise ValueError("thresholds must not contain duplicates")
    return result


def validate_confidence(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, _NUMERIC_TYPES):
        raise ValueError("confidence must be a finite number between 0 and 1")
    if isinstance(value, Decimal):
        finite = value.is_finite()
    elif isinstance(value, float):
        finite = math.isfinite(value)
    else:
        finite = True
    if not finite or not 0.0 <= value <= 1.0:
        raise ValueError("confidence must be a finite number between 0 and 1")
    return float(value)


NATIVE_CONFIDENCE = "NATIVE_CONFIDENCE"
DERIVED_DECISION_PROBABILITY = "DERIVED_DECISION_PROBABILITY"
NOUL_BOUNDARY = 0.5
EVALUATION_CONTRACT_VERSION = "decision-typed-v2"
PROVENANCE_BY_TYPE = {
    "choice": NATIVE_CONFIDENCE,
    "score": NATIVE_CONFIDENCE,
    "noul": DERIVED_DECISION_PROBABILITY,
}


def validate_noul_probability(value: Any) -> Any:
    """Official noul output: the probability that the answer is true.

    Returns the numeric value unchanged so that the boundary decision stays exact
    (Decimal from the HTTP JSON parser is not rounded through float).
    """
    if value is None or isinstance(value, bool) or not isinstance(value, _NUMERIC_TYPES):
        raise ValueError("noul probability must be a finite number between 0 and 1")
    if isinstance(value, Decimal):
        finite = value.is_finite()
    elif isinstance(value, float):
        finite = math.isfinite(value)
    else:
        finite = True
    if not finite or not 0 <= value <= 1:
        raise ValueError("noul probability must be a finite number between 0 and 1")
    return value


def noul_decision(probability: Any) -> tuple[bool, Any]:
    """Return the selected answer and its derived probability.

    The comparison is exact for Decimal and float alike (Python compares a Decimal
    with a float without rounding), so p just below 0.5 selects False. p == 0.5
    selects True, matching the existing noul rule (value >= 0.5).
    The selected-answer probability is p for True and 1 - p for False; it is a
    derivation, not a confidence returned by the model.
    """
    prediction = probability >= NOUL_BOUNDARY
    selected = probability if prediction else 1 - probability
    return prediction, selected


def _eligibility_value(row: dict[str, Any]) -> float | None:
    if row.get("confidence_provenance") == DERIVED_DECISION_PROBABILITY:
        return row.get("decision_probability")
    return validate_confidence(row.get("confidence"))


def _threshold_table(
    rows: list[dict[str, Any]], thresholds: list[float], planned: int
) -> dict[str, Any]:
    """Coverage = accepted / planned. Unscored planned decisions stay in the denominator."""
    table: dict[str, Any] = {}
    for threshold in thresholds:
        eligible = [
            row
            for row in rows
            if (value := _eligibility_value(row)) is not None and value >= threshold
        ]
        accepted_errors = sum(not bool(row["correct"]) for row in eligible)
        coverage = len(eligible) / planned if planned else None
        table[str(threshold)] = {
            "accepted": len(eligible),
            "accepted_errors": accepted_errors,
            "coverage": round(coverage, 6) if coverage is not None else None,
            "accuracy": (
                round((len(eligible) - accepted_errors) / len(eligible), 6)
                if eligible
                else None
            ),
            "n": len(eligible),
        }
    return table


def summarize_typed(
    details: list[dict[str, Any]],
    thresholds: list[float],
    planned_by_type: dict[str, int],
) -> dict[str, Any]:
    """Aggregate by question type and by provenance, never merging the two sources.

    planned_by_type comes from the fixed dataset. Each group reports planned,
    decisions (scored), and unscored (planned - scored) counts. Coverage uses the
    planned count as denominator; unscored decisions never count as errors.
    """
    labeled = [row for row in details if row.get("correct") is not None]
    types = sorted(set(planned_by_type) | {str(row.get("type")) for row in details})
    by_type: dict[str, Any] = {}
    for qtype in types:
        planned = int(planned_by_type.get(qtype, 0))
        group = [row for row in labeled if str(row.get("type")) == qtype]
        if len(group) > planned:
            raise ValueError("scored decisions cannot exceed planned decisions")
        by_type[qtype] = {
            "planned": planned,
            "decisions": len(group),
            "unscored": planned - len(group),
            "accuracy": (
                round(sum(bool(row["correct"]) for row in group) / len(group), 6)
                if group
                else None
            ),
            "provenance": PROVENANCE_BY_TYPE.get(qtype, "UNKNOWN"),
            "thresholds": _threshold_table(group, thresholds, planned),
        }
    by_provenance: dict[str, Any] = {}
    for provenance in (NATIVE_CONFIDENCE, DERIVED_DECISION_PROBABILITY):
        member_types = [t for t in types if PROVENANCE_BY_TYPE.get(t) == provenance]
        planned = sum(int(planned_by_type.get(t, 0)) for t in member_types)
        group = [row for row in labeled if row.get("confidence_provenance") == provenance]
        if len(group) > planned:
            raise ValueError("scored decisions cannot exceed planned decisions")
        by_provenance[provenance] = {
            "planned": planned,
            "decisions": len(group),
            "unscored": planned - len(group),
            "thresholds": _threshold_table(group, thresholds, planned),
        }
    return {"thresholds_by_provenance": by_provenance, "by_question_type": by_type}


def summarize_provider(
    details: list[dict[str, Any]],
    provider_name: str,
    thresholds: list[float],
    *,
    expected_decisions: int | None = None,
) -> dict[str, Any]:
    rows = [row for row in details if row["model"] == provider_name]

    request_latency: dict[tuple[str, int], float] = {}
    request_usage: dict[tuple[str, int], dict[str, Any]] = {}
    for row in rows:
        request_key = (row["case_id"], row["pass"])
        request_latency[request_key] = row["latency_ms"]
        usage = row.get("usage")
        if isinstance(usage, dict):
            request_usage[request_key] = usage
    latencies = list(request_latency.values())

    usage_totals: dict[str, float | int] = {}
    for usage in request_usage.values():
        for key, value in usage.items():
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                continue
            usage_totals[key] = usage_totals.get(key, 0) + value

    labeled = [row for row in rows if row["correct"] is not None]
    confidences = [validate_confidence(row.get("confidence")) for row in labeled]
    confidences = [value for value in confidences if value is not None]
    denominator = expected_decisions if expected_decisions is not None else len(labeled)
    if denominator < len(labeled) or denominator < 0:
        raise ValueError("expected_decisions cannot be less than completed labeled decisions")

    mean_latency = statistics.mean(latencies) if latencies else None
    summary: dict[str, Any] = {
        "requests": len(latencies),
        "decisions": len(rows),
        "latency_ms": {
            key: round(value, 3)
            for key, value in {
                "mean": mean_latency if mean_latency is not None else math.nan,
                "p50": percentile(latencies, 0.50),
                "p90": percentile(latencies, 0.90),
                "p95": percentile(latencies, 0.95),
                "p99": percentile(latencies, 0.99),
            }.items()
        },
        "requests_per_second": (
            round(1000.0 / mean_latency, 3) if mean_latency else None
        ),
        "accuracy": (
            round(sum(bool(row["correct"]) for row in labeled) / len(labeled), 6)
            if labeled
            else None
        ),
        "mean_confidence": round(statistics.mean(confidences), 6) if confidences else None,
        "thresholds": {},
        "by_expected": {},
        "confusion_matrix": {},
        "usage": {"requests_with_usage": len(request_usage), "totals": usage_totals},
    }

    for threshold in thresholds:
        eligible = [
            row
            for row in labeled
            if validate_confidence(row.get("confidence")) is not None
            and float(row["confidence"]) >= threshold
        ]
        accepted_errors = sum(not bool(row["correct"]) for row in eligible)
        coverage = len(eligible) / denominator if denominator else None
        summary["thresholds"][str(threshold)] = {
            "accepted": len(eligible),
            "accepted_errors": accepted_errors,
            "coverage": round(coverage, 6) if coverage is not None else None,
            "accuracy": (
                round((len(eligible) - accepted_errors) / len(eligible), 6)
                if eligible
                else None
            ),
            "escalation_rate": round(1.0 - coverage, 6) if coverage is not None else None,
            "n": len(eligible),
        }

    expected_values = sorted(
        {str(row["expected"]) for row in labeled if row["expected"] is not None}
    )
    for expected in expected_values:
        subset = [row for row in labeled if str(row["expected"]) == expected]
        subset_confidences = [
            confidence
            for row in subset
            if (confidence := validate_confidence(row.get("confidence"))) is not None
        ]
        summary["by_expected"][expected] = {
            "decisions": len(subset),
            "accuracy": round(sum(bool(row["correct"]) for row in subset) / len(subset), 6),
            "mean_confidence": (
                round(statistics.mean(subset_confidences), 6) if subset_confidences else None
            ),
        }
        predicted: dict[str, int] = {}
        for row in subset:
            key = str(row["prediction"])
            predicted[key] = predicted.get(key, 0) + 1
        summary["confusion_matrix"][expected] = dict(sorted(predicted.items()))

    return summary
