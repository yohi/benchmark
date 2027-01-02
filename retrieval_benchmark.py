"""Offline-first deterministic Retrieval Suite for Issue #31."""

from __future__ import annotations

import hashlib
import importlib.metadata
import json
import math
import os
import platform
import re
import statistics
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import benchmark_tools
import corpus_manifest


class ResourceGuardStop(PermissionError):
    """A suite-wide safety condition that must stop all remaining inference."""


CONFIG = Path(__file__).with_name("benchmark-retrieval.json")
FINE_TUNING = Path(__file__).resolve().parent / "fine-tuning"
if str(FINE_TUNING) not in sys.path:
    sys.path.insert(0, str(FINE_TUNING))
CASE_SHA256 = "3a6539ef0f05628a7fcb7fdfbfe393dc98139bf81ed406767b71c82732563566"
CAPTURE_SHA256 = "01240724be82d827ac41cf87b9e5f03a7065cbdb5894c93b6e4818748f17e679"
NEXUS_SOURCE_REVISION = "cb8d613eecee3986e9c07c02221ad994de2614e4"
EXPECTED_MODELS = {
    "horizon-multilingual-reranker-small",
    "bge-v2-m3-onnx-fp32",
    "bge-v2-m3-onnx-int8",
    "student-v2",
    "embeddinggemma-2-270m-q8_0-text",
    "bge-m3",
}
EXPECTED_MODEL_FIELDS = {
    "horizon-multilingual-reranker-small": (
        "Horizon-Labs/multilingual-reranker-small", "onnxruntime", "CPUExecutionProvider", "UNKNOWN",
        None, None, None, None,
    ),
    "bge-v2-m3-onnx-fp32": (
        "BAAI/bge-reranker-v2-m3", "onnxruntime", "CPUExecutionProvider", "FP32",
        None, None, None, None,
    ),
    "bge-v2-m3-onnx-int8": (
        "BAAI/bge-reranker-v2-m3", "onnxruntime", "CPUExecutionProvider", "INT8",
        None, None, None, None,
    ),
    "student-v2": (
        "yohi/nexus-student-v2", "transformers", "CPU", "UNKNOWN",
        None, None, None, None,
    ),
    "embeddinggemma-2-270m-q8_0-text": (
        "embeddinggemma-2:270m-q8_0-text", "ollama", "CPU", "Q8_0",
        "task: code retrieval | query: ", "title: {path} | text: ", True, 768,
    ),
    "bge-m3": (
        "bge-m3", "ollama", "CPU", "UNKNOWN", "", "", True, None,
    ),
}
EMBEDDING_GUARD_MIN_MEM_AVAILABLE_BYTES = 8 * 1024**3
EMBEDDING_GUARD_MAX_SWAP_GROWTH_BYTES = 256 * 1024**2
EMBEDDING_GUARD_MAX_CUMULATIVE_SWAP_OUT_BYTES = 256 * 1024**2
EMBEDDING_GUARD_SAMPLE_INTERVAL_SECONDS = 1.0


EXPECTED_POLICY = {
    "id": "issue-31-retrieval-v3",
    "reranking": {
        "case_count": 30, "candidate_limit": 20, "warmup_count": 1,
        "batch_size": 1, "max_length": 256, "case_timeout_seconds": 120,
        "suite_timeout_seconds": 1800, "max_threads": 16, "max_p95_ms": 500,
    },
    "embedding": {
        "case_count": 30, "request_timeout_seconds": 120,
        "model_timeout_seconds": 10800, "total_deadline_seconds": 21600,
        "batch_size": 8, "minimum_hit_at_20": "maintain-bge-m3",
        "resource_guard": {
            "scope": "embedding",
            "minimum_mem_available_bytes": EMBEDDING_GUARD_MIN_MEM_AVAILABLE_BYTES,
            "maximum_swap_growth_bytes": EMBEDDING_GUARD_MAX_SWAP_GROWTH_BYTES,
            "maximum_cumulative_swap_out_bytes": EMBEDDING_GUARD_MAX_CUMULATIVE_SWAP_OUT_BYTES,
            "swap_counter_scope": "host",
            "baseline_reset_during_run": False,
            "monitoring_failure_policy": "fail_closed",
            "sample_interval_seconds": EMBEDDING_GUARD_SAMPLE_INTERVAL_SECONDS,
        },
    },
}
CORPUS_ROOT_ENV = "BENCHMARK_CORPUS_ROOT"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _json_hash(value: Any) -> str:
    body = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def corpus_manifest_hash(manifest: dict[str, Any]) -> str:
    body = {key: value for key, value in manifest.items() if key != "manifest_sha256"}
    return _json_hash(body)


def validate_corpus_manifest(
    manifest: Any,
    *,
    source_revision: str,
    source_loader: Any,
) -> dict[str, Any]:
    expected = {
        "schema_version", "source_revision", "owner_approved_complete",
        "chunker", "chunk_count", "chunks", "manifest_sha256",
    }
    if not isinstance(manifest, dict) or manifest.keys() != expected:
        raise ValueError("corpus manifest fields are invalid")
    if (
        manifest["schema_version"] != 1
        or manifest["source_revision"] != source_revision
        or manifest["owner_approved_complete"] is not True
        or not isinstance(manifest["chunker"], dict)
        or set(manifest["chunker"]) != {"id", "config"}
        or not isinstance(manifest["chunker"]["id"], str)
        or not manifest["chunker"]["id"].strip()
        or not isinstance(manifest["chunker"]["config"], dict)
        or not manifest["chunker"]["config"]
    ):
        raise ValueError("corpus manifest is not approved for the fixed source and chunker")
    chunks = manifest["chunks"]
    if (
        not isinstance(chunks, list)
        or not chunks
        or type(manifest["chunk_count"]) is not int
        or manifest["chunk_count"] != len(chunks)
    ):
        raise ValueError("corpus chunk count is incomplete or invalid")
    if manifest["manifest_sha256"] != corpus_manifest_hash(manifest):
        raise ValueError("corpus manifest hash mismatch")
    seen_ids: set[str] = set()
    seen_spans: set[tuple[str, int, int]] = set()
    verified = []
    for chunk in chunks:
        if not isinstance(chunk, dict) or chunk.keys() != {
            "id", "path", "start_line", "end_line", "content_sha256"
        }:
            raise ValueError("corpus chunk fields are invalid")
        chunk_id, path = chunk["id"], chunk["path"]
        start, end = chunk["start_line"], chunk["end_line"]
        if (
            not isinstance(chunk_id, str) or not chunk_id
            or not isinstance(path, str) or not path
            or Path(path).is_absolute() or ".." in Path(path).parts
            or type(start) is not int or type(end) is not int or start < 1 or end < start
            or not isinstance(chunk["content_sha256"], str)
            or not re.fullmatch(r"[0-9a-f]{64}", chunk["content_sha256"])
        ):
            raise ValueError("corpus chunk identity or line range is invalid")
        span = (path, start, end)
        if chunk_id in seen_ids or span in seen_spans:
            raise ValueError("duplicate corpus chunk identity or source span")
        seen_ids.add(chunk_id)
        seen_spans.add(span)
        source = source_loader(path)
        lines = source.splitlines()
        if end > len(lines):
            raise ValueError("corpus chunk line range exceeds fixed source")
        content = "\n".join(lines[start - 1:end])
        if sha256_text(content) != chunk["content_sha256"]:
            raise ValueError("corpus chunk content hash mismatch")
        verified.append({**chunk, "content": content})
    return {
        **manifest,
        "chunks": verified,
        "manifest_sha256": manifest["manifest_sha256"],
    }


def _finite_vector(vector: Any, *, expected_dimensions: int | None = None) -> tuple[list[float], float]:
    if not isinstance(vector, (list, tuple)) or not vector:
        raise ValueError("embedding vector must be non-empty")
    result = []
    for value in vector:
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise ValueError("embedding vector contains a non-finite or non-numeric value")
        result.append(float(value))
    if expected_dimensions is not None and len(result) != expected_dimensions:
        raise ValueError("embedding vector dimensions do not match")
    norm = math.sqrt(math.fsum(value * value for value in result))
    if norm == 0:
        raise ValueError("embedding vector has zero norm")
    return result, norm


def exact_cosine_rank(
    query: Any,
    documents: list[dict[str, Any]],
) -> list[tuple[dict[str, Any], float]]:
    query_values, query_norm = _finite_vector(query)
    ranked = []
    for index, document in enumerate(documents):
        if not isinstance(document, dict) or "vector" not in document:
            raise ValueError("document vector is missing")
        values, norm = _finite_vector(document["vector"], expected_dimensions=len(query_values))
        similarity = math.fsum(a * b for a, b in zip(query_values, values, strict=True)) / (query_norm * norm)
        similarity = min(1.0, max(-1.0, similarity))
        ranked.append((index, document, similarity))
    ranked.sort(key=lambda item: (-item[2], item[0]))
    return [(document, score) for _, document, score in ranked]


def validate_vectors(
    vectors: Any,
    expected_count: int,
    *,
    expected_dimensions: int | None = None,
    normalize: bool = False,
) -> list[list[float]]:
    if not isinstance(vectors, (list, tuple)) or len(vectors) != expected_count:
        raise ValueError("embedding output count does not match input count")
    checked = []
    dimensions = expected_dimensions
    for vector in vectors:
        values, norm = _finite_vector(vector, expected_dimensions=dimensions)
        dimensions = len(values)
        if normalize:
            values = [value / norm for value in values]
        checked.append(values)
    return checked


def _percentile(values: list[float], percentile: float) -> float:
    ordered = sorted(values)
    if not ordered:
        raise ValueError("cannot calculate a percentile without measurements")
    if math.isclose(percentile, 0.5, rel_tol=0.0, abs_tol=1e-12) and len(ordered) % 2 == 0:
        return statistics.median(ordered)
    return ordered[math.ceil(percentile * len(ordered)) - 1]


def _reranker_not_run(
    model_id: str,
    cases: list[dict[str, Any]],
    reason: str,
    *,
    execution_status: str = "BLOCKED",
    failure_code: str = "SUITE_TIMEOUT",
) -> dict[str, Any]:
    return {
        **_blocked(reason),
        "execution_status": execution_status,
        "model_id": model_id,
        "measurement_source": "not_measured",
        "completed_cases": 0,
        "failed_cases": 0,
        "not_run_cases": len(cases),
        "metrics": {},
        "quality_gate": "INCONCLUSIVE",
        "speed_gate": "INCONCLUSIVE",
        "details": [
            {
                "case_id": case["id"],
                "execution_status": "NOT_RUN",
                "rank": None,
                "elapsed_ms": None,
                "failure_code": failure_code,
            }
            for case in cases
        ],
        "ranks": [None] * len(cases),
    }


def _not_run_cases(cases: list[dict[str, Any]], start: int, failure_code: str) -> list[dict[str, Any]]:
    return [
        {
            "case_id": case["id"],
            "execution_status": "NOT_RUN",
            "rank": None,
            "elapsed_ms": None,
            "failure_code": failure_code,
        }
        for case in cases[start:]
    ]


def _embedding_resource_block(
    model: dict[str, Any],
    cases: list[dict[str, Any]],
    reason: str,
    details: list[dict[str, Any]],
    ranks: list[int | None],
    recovered: list[str],
) -> dict[str, Any]:
    completed = sum(row["execution_status"] == "SUCCESS" for row in details)
    details.extend(
        {
            "case_id": case["id"],
            "execution_status": "NOT_RUN",
            "rank": None,
            "failure_code": "RESOURCE_STOP",
        }
        for case in cases[len(details):]
    )
    ranks.extend([None] * (len(cases) - len(ranks)))
    return {
        "model_id": model["id"],
        "execution_status": "BLOCKED",
        "evaluation_status": "NOT_EVALUATED",
        "completed_cases": completed,
        "failed_cases": 0,
        "not_run_cases": len(cases) - completed,
        "metrics": {},
        "details": details,
        "recovered_case_ids": recovered,
        "measurement_source": "runtime" if completed else "not_measured",
        "ranks": ranks,
        "resource_stop_reason": reason,
    }


def run_reranker_model(
    model_id: str,
    cases: list[dict[str, Any]],
    workload: list[dict[str, Any]],
    infer: Any,
    *,
    case_timeout_seconds: float,
    suite_timeout_seconds: float,
    suite_deadline: float | None = None,
    measurement_source: str = "runtime",
    clock: Any = time.monotonic,
    resource_check: Any = None,
) -> dict[str, Any]:
    if len(cases) != 30 or len(workload) != len(cases):
        raise ValueError("reranker requires the fixed 30-case workload")
    if case_timeout_seconds <= 0 or suite_timeout_seconds <= 0:
        raise ValueError("reranker deadlines must be positive")
    suite_deadline = min(
        suite_deadline if suite_deadline is not None else float("inf"),
        clock() + suite_timeout_seconds,
    )
    first = next((entry for entry in workload if entry["candidates"]), None)
    if first:
        warmup_started = clock()
        if warmup_started >= suite_deadline:
            return _reranker_not_run(
                model_id, cases, "reranker suite deadline expired before warmup"
            )
        warmup_deadline = min(suite_deadline, warmup_started + case_timeout_seconds)
        try:
            if resource_check:
                resource_check()
            warm_scores = infer(
                first["query"],
                first["candidates"][:1],
                warmup_deadline,
            )
            if clock() > warmup_deadline:
                raise TimeoutError("reranker warmup deadline exceeded")
            values = warm_scores[0] if isinstance(warm_scores, tuple) else warm_scores
            if not isinstance(values, (list, tuple)) or len(values) != 1:
                raise ValueError("reranker warmup score count mismatch")
            if not math.isfinite(values[0]):
                raise ValueError("reranker warmup score is non-finite")
            if resource_check:
                resource_check()
        except Exception as exc:
            if isinstance(exc, ResourceGuardStop):
                blocked = _reranker_not_run(
                    model_id,
                    cases,
                    str(exc),
                    failure_code="RESOURCE_STOP",
                )
                blocked["resource_stop_reason"] = str(exc)
                return blocked
            timed_out = isinstance(exc, TimeoutError) or clock() >= suite_deadline
            return _reranker_not_run(
                model_id,
                cases,
                f"reranker warmup failed: {type(exc).__name__}",
                execution_status="BLOCKED" if timed_out else "ERROR",
                failure_code="SUITE_TIMEOUT" if timed_out else "WARMUP_ERROR",
            )
    details = []
    ranks: list[int | None] = []
    latencies = []
    truncation_count = 0
    failed = 0
    resource_stop_reason = None
    suite_timeout = False
    for index, entry in enumerate(workload):
        case = entry["case"]
        candidates = entry["candidates"]
        started = clock()
        if started >= suite_deadline:
            details.extend(_not_run_cases(cases, index, "SUITE_TIMEOUT"))
            ranks.extend([None] * (len(workload) - index))
            suite_timeout = True
            break
        try:
            if resource_check:
                resource_check()
            if candidates:
                request_deadline = min(suite_deadline, started + case_timeout_seconds)
                result = infer(entry["query"], candidates, request_deadline)
                scores = result[0] if isinstance(result, tuple) else result
                truncated = result[1] if isinstance(result, tuple) and len(result) > 1 else 0
                if not isinstance(truncated, int) or truncated < 0:
                    raise ValueError("invalid truncation count")
                if not isinstance(scores, (list, tuple)) or len(scores) != len(candidates):
                    raise ValueError("reranker score count mismatch")
                if any(
                    isinstance(score, bool)
                    or not isinstance(score, (int, float))
                    or not math.isfinite(score)
                    for score in scores
                ):
                    raise ValueError("reranker returned a non-finite score")
                ranked = rank_candidates(candidates, [float(score) for score in scores])
                rank = first_rank(ranked, case)
                truncation_count += truncated
            else:
                rank = None
            elapsed = (clock() - started) * 1000
            if elapsed > case_timeout_seconds * 1000 or clock() > suite_deadline:
                raise TimeoutError("reranker case deadline exceeded")
            ranks.append(rank)
            latencies.append(elapsed)
            details.append({
                "case_id": case["id"], "execution_status": "SUCCESS",
                "rank": rank, "elapsed_ms": round(elapsed, 3), "failure_code": None,
            })
        except ResourceGuardStop as exc:
            resource_stop_reason = str(exc)
            ranks.append(None)
            details.append({
                "case_id": case["id"], "execution_status": "NOT_RUN",
                "rank": None, "elapsed_ms": None, "failure_code": "RESOURCE_STOP",
            })
            ranks.extend([None] * (len(workload) - index - 1))
            details.extend(_not_run_cases(cases, index + 1, "RESOURCE_STOP"))
            break
        except Exception as exc:
            failed += 1
            ranks.append(None)
            details.append({
                "case_id": case["id"], "execution_status": "ERROR",
                "rank": None, "elapsed_ms": round((clock() - started) * 1000, 3),
                "failure_code": "TIMEOUT" if isinstance(exc, TimeoutError) else type(exc).__name__,
            })
        if resource_check and details[-1]["execution_status"] == "SUCCESS":
            try:
                resource_check()
            except ResourceGuardStop as exc:
                resource_stop_reason = str(exc)
                remaining = len(workload) - index - 1
                ranks.extend([None] * remaining)
                details.extend(_not_run_cases(cases, index + 1, "RESOURCE_STOP"))
                break
    completed = sum(row["execution_status"] == "SUCCESS" for row in details)
    metrics = {}
    if completed == len(cases):
        metrics = evaluate_ranks(ranks)
        metrics.update({
            "p50_ms": round(_percentile(latencies, 0.5), 3),
            "p95_ms": round(_percentile(latencies, 0.95), 3),
            "truncation_rate": truncation_count / max(1, sum(len(row["candidates"]) for row in workload)),
        })
    return {
        "model_id": model_id,
        "execution_status": (
            "BLOCKED"
            if resource_stop_reason or suite_timeout
            else "SUCCESS" if completed == len(cases) else "PARTIAL"
        ),
        "evaluation_status": (
            "NOT_EVALUATED"
            if resource_stop_reason or suite_timeout
            else "INCONCLUSIVE"
        ),
        "completed_cases": completed,
        "failed_cases": failed,
        "not_run_cases": len(cases) - completed - failed,
        "metrics": metrics,
        "quality_gate": "INCONCLUSIVE",
        "speed_gate": "INCONCLUSIVE",
        "measurement_source": measurement_source,
        "details": details,
        "ranks": ranks,
        **(
            {"resource_stop_reason": resource_stop_reason}
            if resource_stop_reason
            else {}
        ),
        **({"reason": "reranker suite deadline expired"} if suite_timeout else {}),
    }


def _embedding_progress(model_id: str, done: int, total: int) -> None:
    print(f"[embedding] {model_id}: {done}/{total} chunks", file=sys.stderr, flush=True)


def verify_model_identity(
    client: Any,
    model: dict[str, Any],
    *,
    request_timeout_seconds: float,
    absolute_deadline: float,
    clock: Any = time.monotonic,
) -> tuple[str, dict[str, Any]]:
    """Identity check bounded by the caller's remaining absolute deadline.

    No Ollama request is issued once the deadline has been reached, and no request can
    outlive it; the per-request budget is only a further upper bound.
    """
    now = clock()
    if now >= absolute_deadline:
        raise TimeoutError("embedding suite deadline reached before model identity check")
    return client.verify_identity(
        {"tag": model["tag"], "digest": model["digest"]},
        deadline=min(absolute_deadline, now + request_timeout_seconds),
    )


def run_embedding_model(
    model: dict[str, Any],
    cases: list[dict[str, Any]],
    corpus: dict[str, Any],
    embed_texts: Any,
    *,
    capture_candidates: list[list[dict[str, Any]]] | None = None,
    request_timeout_seconds: float,
    model_timeout_seconds: float,
    measurement_source: str = "runtime",
    clock: Any = time.monotonic,
    resource_check: Any = None,
    batch_size: int = 1,
    progress: Any = None,
    deadline: float | None = None,
) -> dict[str, Any]:
    """Run one model. ``deadline`` is an absolute ``clock()`` value shared by the caller;
    when omitted it is derived once from ``model_timeout_seconds`` at entry."""
    if len(cases) != 30:
        raise ValueError("embedding requires the fixed 30-case workload")
    chunks = corpus.get("chunks")
    if not isinstance(chunks, list) or not chunks:
        raise ValueError("complete corpus has no chunks")
    if request_timeout_seconds <= 0 or model_timeout_seconds <= 0:
        raise ValueError("embedding deadlines must be positive")
    if type(batch_size) is not int or batch_size < 1:
        raise ValueError("embedding batch size must be a positive integer")
    if deadline is None:
        deadline = clock() + model_timeout_seconds
    docs = []
    doc_vectors = []
    index_started = clock()
    expected_dimensions = model.get("expected_dimensions")
    normalize = model.get("normalize_embeddings") is True
    prefix = model.get("document_prefix") or ""
    try:
        for start in range(0, len(chunks), batch_size):
            if resource_check:
                resource_check()
            batch = chunks[start:start + batch_size]
            texts = []
            for chunk in batch:
                try:
                    formatted = prefix.format(path=chunk["path"])
                except (KeyError, ValueError) as exc:
                    raise ValueError("invalid embedding document prefix") from exc
                texts.append(formatted + chunk["content"])
            if clock() >= deadline:
                raise TimeoutError("embedding model deadline exceeded while creating exact index")
            request_deadline = min(deadline, clock() + request_timeout_seconds)
            vectors = embed_texts(texts, request_deadline)
            if clock() > deadline:
                # A response that arrives after the absolute deadline is never adopted.
                raise TimeoutError("embedding model deadline exceeded while creating exact index")
            checked = validate_vectors(
                vectors,
                len(texts),
                expected_dimensions=expected_dimensions,
                normalize=normalize,
            )
            expected_dimensions = len(checked[0])
            for chunk, vector in zip(batch, checked, strict=True):
                doc_vectors.append(vector)
                docs.append({
                    "id": chunk["id"],
                    "file": chunk["path"],
                    "content": chunk["content"],
                    "vector": vector,
                })
            if progress and (len(docs) % 1000 < batch_size or len(docs) == len(chunks)):
                progress(model["id"], len(docs), len(chunks))
            if resource_check:
                resource_check()
    except ResourceGuardStop as exc:
        return _embedding_resource_block(model, cases, str(exc), [], [], [])
    index_ms = (clock() - index_started) * 1000
    ranks: list[int | None] = []
    hit_at_50 = 0
    hit_at_100 = 0
    latencies = []
    details = []
    recovered = []
    for index, case in enumerate(cases):
        if clock() >= deadline:
            details.extend(_not_run_cases(cases, index, "MODEL_TIMEOUT"))
            ranks.extend([None] * (len(cases) - index))
            break
        started = clock()
        try:
            if resource_check:
                resource_check()
            prefix = model.get("query_prefix") or ""
            query = prefix + case["query"]
            request_deadline = min(deadline, clock() + request_timeout_seconds)
            vectors = embed_texts([query], request_deadline)
            query_vector = validate_vectors(
                vectors,
                1,
                expected_dimensions=expected_dimensions,
                normalize=normalize,
            )[0]
            ranked = exact_cosine_rank(query_vector, docs)
            top100 = [document for document, _ in ranked[:100]]
            rank = first_rank(top100, case)
            elapsed = (clock() - started) * 1000
            if elapsed > request_timeout_seconds * 1000 or clock() > deadline:
                raise TimeoutError(f"embedding query deadline exceeded: {case['id']}")
        except ResourceGuardStop as exc:
            return _embedding_resource_block(model, cases, str(exc), details, ranks, recovered)
        except TimeoutError as exc:
            ranks.append(None)
            details.append({
                "case_id": case["id"],
                "execution_status": "ERROR",
                "rank": None,
                "elapsed_ms": round((clock() - started) * 1000, 3),
                "failure_code": "TIMEOUT",
                "reason": str(exc),
            })
            remaining = len(cases) - index - 1
            ranks.extend([None] * remaining)
            details.extend(_not_run_cases(cases, index + 1, "MODEL_TIMEOUT"))
            break
        except Exception as exc:
            ranks.append(None)
            details.append({
                "case_id": case["id"],
                "execution_status": "ERROR",
                "rank": None,
                "elapsed_ms": round((clock() - started) * 1000, 3),
                "failure_code": type(exc).__name__,
                "reason": f"embedding query failed: {type(exc).__name__}",
            })
            remaining = len(cases) - index - 1
            ranks.extend([None] * remaining)
            details.extend(_not_run_cases(cases, index + 1, "PREVIOUS_CASE_FAILED"))
            break
        ranks.append(rank)
        hit_at_50 += rank is not None and rank <= 50
        hit_at_100 += rank is not None and rank <= 100
        latencies.append(elapsed)
        if capture_candidates is not None and index < len(capture_candidates):
            if first_rank(capture_candidates[index], case) is None and rank is not None:
                recovered.append(case["id"])
        details.append({
            "case_id": case["id"], "execution_status": "SUCCESS",
            "rank": rank, "elapsed_ms": round(elapsed, 3), "failure_code": None,
        })
        if resource_check:
            try:
                resource_check()
            except ResourceGuardStop as exc:
                return _embedding_resource_block(model, cases, str(exc), details, ranks, recovered)
    if len(ranks) != len(cases) or any(row["execution_status"] != "SUCCESS" for row in details):
        completed = sum(row["execution_status"] == "SUCCESS" for row in details)
        failed = sum(row["execution_status"] == "ERROR" for row in details)
        return {
            "model_id": model["id"], "execution_status": "PARTIAL",
            "evaluation_status": "INCONCLUSIVE", "completed_cases": completed,
            "failed_cases": failed, "not_run_cases": len(cases) - completed - failed,
            "metrics": {}, "details": details, "recovered_case_ids": recovered,
            "measurement_source": measurement_source, "ranks": ranks,
        }
    metrics = evaluate_ranks(ranks)
    metrics.update({
        "hit_at_20": sum(rank is not None and rank <= 20 for rank in ranks) / len(ranks),
        "hit_at_50": hit_at_50 / len(ranks),
        "hit_at_100": hit_at_100 / len(ranks),
        "p50_ms": round(_percentile(latencies, 0.5), 3),
        "p95_ms": round(_percentile(latencies, 0.95), 3),
        "index_creation_ms": round(index_ms, 3),
        "index_ram_bytes_estimate": sum(
            sys.getsizeof(vector) + sum(sys.getsizeof(value) for value in vector)
            for vector in doc_vectors
        ),
        "index_disk_bytes": 0,
        "top_k_definition": "exact cosine ranking prefix",
    })
    return {
        "model_id": model["id"], "execution_status": "SUCCESS",
        "evaluation_status": "INCONCLUSIVE", "completed_cases": len(cases),
        "failed_cases": 0, "not_run_cases": 0, "metrics": metrics,
        "details": details, "recovered_case_ids": recovered,
        "measurement_source": measurement_source, "ranks": ranks,
        "corpus_hash": corpus["manifest_sha256"],
    }


def evaluate_reranker_gates(
    metrics: dict[str, Any],
    baseline: dict[str, Any] | None,
    *,
    max_p95_ms: float = 500,
) -> dict[str, str]:
    metric_keys = ("mrr", "ndcg_at_5", "hit_at_5")
    quality = "INCONCLUSIVE"
    if baseline is not None and all(
        isinstance(metrics.get(key), (int, float))
        and math.isfinite(metrics[key])
        and isinstance(baseline.get(key), (int, float))
        and math.isfinite(baseline[key])
        for key in metric_keys
    ):
        quality = "PASS" if all(metrics[key] >= baseline[key] for key in metric_keys) else "FAIL"
    p95 = metrics.get("p95_ms")
    speed = (
        "INCONCLUSIVE"
        if not isinstance(p95, (int, float)) or not math.isfinite(p95)
        else "PASS" if p95 <= max_p95_ms else "FAIL"
    )
    return {"quality_gate": quality, "speed_gate": speed}


def evaluate_embedding_gate(
    current: dict[str, Any],
    bge_baseline: dict[str, Any] | None,
) -> str:
    current_metrics = current.get("metrics", current)
    baseline_metrics = (
        bge_baseline.get("metrics", bge_baseline)
        if isinstance(bge_baseline, dict)
        else None
    )
    corpus_hash = current.get("corpus_hash")
    baseline_corpus_hash = (
        bge_baseline.get("corpus_hash")
        if isinstance(bge_baseline, dict)
        else None
    )
    if (
        not isinstance(current_metrics, dict)
        or not isinstance(baseline_metrics, dict)
        or not isinstance(corpus_hash, str)
        or not corpus_hash
        or corpus_hash != baseline_corpus_hash
        or not isinstance(current_metrics.get("hit_at_20"), (int, float))
        or isinstance(current_metrics["hit_at_20"], bool)
        or not math.isfinite(current_metrics["hit_at_20"])
        or not isinstance(baseline_metrics.get("hit_at_20"), (int, float))
        or isinstance(baseline_metrics["hit_at_20"], bool)
        or not math.isfinite(baseline_metrics["hit_at_20"])
    ):
        return "INCONCLUSIVE"
    return (
        "PASS"
        if current_metrics["hit_at_20"] >= baseline_metrics["hit_at_20"]
        else "FAIL"
    )


def load_registry(path: Path = CONFIG) -> dict[str, Any]:
    config = benchmark_tools.parse_strict_json(Path(path).read_text(encoding="utf-8"))
    if not isinstance(config, dict):
        raise ValueError("retrieval config must be an object")
    required = {
        "schema_version", "suite_id", "cases_path", "cases_sha256",
        "capture_path", "capture_sha256", "corpus", "policy", "models",
    }
    if config.keys() != required or config["schema_version"] != 1 or config["suite_id"] != "nexus-retrieval-v1":
        raise ValueError("unsupported retrieval registry contract")
    if config["cases_sha256"] != CASE_SHA256 or config["capture_sha256"] != CAPTURE_SHA256:
        raise ValueError("fixed retrieval input identities changed")
    if not isinstance(config["models"], list) or {
        item.get("id") for item in config["models"] if isinstance(item, dict)
    } != EXPECTED_MODELS or len(config["models"]) != len(EXPECTED_MODELS):
        raise ValueError("retrieval registry must contain exactly the fixed model set")
    for model in config["models"]:
        if model.keys() != {
            "id", "model_id", "revision", "sha256", "tokenizer_sha256",
            "tag", "digest", "runtime", "backend", "quantization", "local_path",
            "tokenizer_path", "model_file", "query_prefix", "document_prefix",
            "normalize_embeddings", "expected_dimensions", "approved",
        }:
            raise ValueError("retrieval model identity fields changed")
        if (
            model["model_id"], model["runtime"], model["backend"], model["quantization"],
            model["query_prefix"], model["document_prefix"],
            model["normalize_embeddings"], model["expected_dimensions"],
        ) != EXPECTED_MODEL_FIELDS[model["id"]]:
            raise ValueError("retrieval model identity contract changed")
        if type(model["approved"]) is not bool:
            raise ValueError("retrieval model approval state must be boolean")
        if model["approved"]:
            if model["runtime"] == "ollama":
                if (
                    model["tag"] != model["model_id"]
                    or not isinstance(model["digest"], str)
                    or not re.fullmatch(r"sha256:[0-9a-f]{64}", model["digest"])
                ):
                    raise ValueError("approved Ollama model requires its exact tag and manifest digest")
                if any(model[field] is not None for field in (
                    "revision", "sha256", "tokenizer_sha256", "local_path", "tokenizer_path", "model_file"
                )):
                    raise ValueError("Ollama identity cannot include local model paths")
            else:
                required_identity = (
                    "revision", "sha256", "tokenizer_sha256", "local_path", "tokenizer_path"
                )
                if any(
                    not isinstance(model[field], str) or not model[field].strip()
                    for field in required_identity
                ):
                    raise ValueError("approved local model requires revision, hashes, and paths")
                for field in ("sha256", "tokenizer_sha256"):
                    if not re.fullmatch(r"[0-9a-f]{64}", model[field]):
                        raise ValueError(f"approved retrieval {field} must be a SHA-256 digest")
                for field in ("local_path", "tokenizer_path"):
                    if Path(model[field]).is_absolute() or ".." in Path(model[field]).parts:
                        raise ValueError("approved local model paths must be relative and traversal-free")
                if model["runtime"] == "onnxruntime" and (
                    not isinstance(model["model_file"], str)
                    or Path(model["model_file"]).is_absolute()
                    or ".." in Path(model["model_file"]).parts
                ):
                    raise ValueError("approved ONNX model must pin a safe model file")
            if model["runtime"] != "ollama" and (
                model["tag"] is not None or model["digest"] is not None
            ):
                raise ValueError("runtime identity fields conflict")
        elif any(
            model[field] is not None
            for field in (
                "revision", "sha256", "tokenizer_sha256", "tag", "digest",
                "local_path", "tokenizer_path", "model_file",
            )
        ):
            raise ValueError("unapproved retrieval model must not pin or register local identity")
    corpus = config["corpus"]
    corpus_keys = {
        "manifest_path", "manifest_sha256", "chunks_path", "chunks_sha256",
        "owner_approved_complete",
    }
    if not isinstance(corpus, dict) or corpus.keys() != corpus_keys \
            or type(corpus["owner_approved_complete"]) is not bool:
        raise ValueError("corpus manifest registry fields are invalid")
    pinned = [corpus["manifest_path"], corpus["manifest_sha256"],
              corpus["chunks_path"], corpus["chunks_sha256"]]
    if corpus["owner_approved_complete"]:
        if (
            not isinstance(corpus["manifest_path"], str)
            or not isinstance(corpus["chunks_path"], str)
            or Path(corpus["chunks_path"]).is_absolute()
            or ".." in Path(corpus["chunks_path"]).parts
            or not isinstance(corpus["manifest_sha256"], str)
            or not re.fullmatch(r"[0-9a-f]{64}", corpus["manifest_sha256"])
            or not isinstance(corpus["chunks_sha256"], str)
            or not re.fullmatch(r"[0-9a-f]{64}", corpus["chunks_sha256"])
        ):
            raise ValueError("approved complete corpus requires a pinned local manifest and capture")
    elif any(value is not None for value in pinned):
        raise ValueError("unapproved corpus cannot pin a manifest")
    policy = config["policy"]
    if not isinstance(policy, dict) or set(policy) != {"id", "reranking", "embedding"}:
        raise ValueError("invalid retrieval policy")
    if policy["id"] != "issue-31-retrieval-v3":
        raise ValueError("unapproved retrieval policy")
    if policy != EXPECTED_POLICY:
        raise ValueError("retrieval policy differs from the fixed Issue #31 policy")
    return config


def rank_candidates(candidates: list[dict[str, Any]], scores: list[float]) -> list[dict[str, Any]]:
    from real_search.benchmark import stable_order

    return stable_order(candidates, scores)


def evaluate_ranks(ranks: list[int | None]) -> dict[str, Any]:
    from real_search.benchmark import aggregate

    values = aggregate(ranks)
    return {
        **values,
        "hit_at_5": values["recall_at_5"],
        "hit_at_20": values["anchor_hit_at_20"],
    }


def first_rank(candidates: list[dict[str, Any]], case: dict[str, Any]) -> int | None:
    from real_search.benchmark import first_rank as existing_first_rank

    return existing_first_rank(candidates, case)


def validate_onnx_logits(output: Any, candidate_count: int) -> list[float]:
    if not isinstance(output, (list, tuple)) or len(output) != candidate_count:
        raise ValueError("ONNX output count does not match candidate count")
    logits: list[float] = []
    for row in output:
        if not isinstance(row, (list, tuple)) or len(row) != 1:
            raise ValueError("ONNX reranker must return exactly one logit per candidate")
        value = row[0]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise ValueError("ONNX reranker returned a non-finite or non-numeric logit")
        logits.append(float(value))
    return logits


def _blocked(reason: str) -> dict[str, Any]:
    return {
        "execution_status": "BLOCKED",
        "evaluation_status": "NOT_EVALUATED",
        "reason": reason,
        "completed_cases": 0,
        "failed_cases": 0,
        "not_run_cases": 30,
        "metrics": {},
        "quality_gate": "NOT_EVALUATED",
        "speed_gate": "NOT_EVALUATED",
    }


def _fixed_assets_status(config: dict[str, Any]) -> str | None:
    root = _asset_root()
    cases = root / config["cases_path"]
    capture = root / config["capture_path"]
    if not cases.is_file() or _sha256(cases) != CASE_SHA256:
        return "fixed cases missing or identity mismatch"
    if not capture.is_file() or _sha256(capture) != CAPTURE_SHA256:
        return "fixed capture missing or identity mismatch"
    return None


def _tree_digest(root: Path) -> str:
    root = Path(root).resolve(strict=True)
    if not root.is_dir():
        raise ValueError("model identity path is not a directory")
    entries = []
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise ValueError("model identity tree contains a symlink")
        if path.is_file():
            entries.append({
                "path": path.relative_to(root).as_posix(),
                "sha256": _sha256(path),
            })
    if not entries:
        raise ValueError("model identity tree is empty")
    return _json_hash(entries)


def _resolve_model_dir(relative: str, env_name: str) -> Path:
    root_value = os.environ.get(env_name)
    if not root_value:
        raise PermissionError(f"{env_name} is not configured")
    root = Path(root_value).expanduser().resolve(strict=True)
    candidate = root / relative
    if candidate.is_symlink():
        raise PermissionError("model path must not be a symlink")
    resolved = candidate.resolve(strict=True)
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise PermissionError("model path escaped the approved asset root") from exc
    if not resolved.is_dir():
        raise ValueError("approved model path is not a directory")
    return resolved


def build_onnx_reranker(model: dict[str, Any], *, threads: int, max_length: int) -> Any:
    import numpy as np
    import onnxruntime as ort
    from transformers import AutoTokenizer

    model_root = _resolve_model_dir(model["local_path"], "BENCHMARK_RETRIEVAL_MODEL_ROOT")
    tokenizer_root = _resolve_model_dir(model["tokenizer_path"], "BENCHMARK_RETRIEVAL_MODEL_ROOT")
    if _tree_digest(model_root) != model["sha256"]:
        raise PermissionError("ONNX model identity hash mismatch")
    if _tree_digest(tokenizer_root) != model["tokenizer_sha256"]:
        raise PermissionError("tokenizer identity hash mismatch")
    model_file = model_root / model["model_file"]
    if model_file.is_symlink() or not model_file.is_file():
        raise PermissionError("approved ONNX model file is missing or unsafe")
    session_options = ort.SessionOptions()
    session_options.intra_op_num_threads = threads
    session_options.inter_op_num_threads = 1
    session_options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
    session = ort.InferenceSession(
        str(model_file),
        sess_options=session_options,
        providers=["CPUExecutionProvider"],
    )
    if session.get_providers() != ["CPUExecutionProvider"]:
        raise PermissionError("ONNX Runtime did not select CPUExecutionProvider exclusively")
    inputs = {item.name: item for item in session.get_inputs()}
    if not {"input_ids", "attention_mask"}.issubset(inputs):
        raise ValueError("ONNX graph is missing required tokenizer inputs")
    if set(inputs) - {"input_ids", "attention_mask", "token_type_ids"}:
        raise ValueError("ONNX graph has unsupported input names")
    outputs = session.get_outputs()
    if len(outputs) != 1:
        raise ValueError("ONNX graph must expose exactly one score output")
    output = outputs[0]
    if output.shape and isinstance(output.shape[-1], int) and output.shape[-1] != 1:
        raise ValueError("ONNX graph output is not one logit per query-candidate pair")
    tokenizer = AutoTokenizer.from_pretrained(
        str(tokenizer_root),
        local_files_only=True,
        trust_remote_code=False,
    )

    def infer(query: str, candidates: list[dict[str, Any]], deadline: float) -> tuple[list[float], int]:
        texts = [item["content"] for item in candidates]
        scores = []
        truncated = 0
        for text in texts:
            if time.monotonic() >= deadline:
                raise TimeoutError("reranker query deadline exceeded")
            original = tokenizer(
                [query],
                [text],
                padding=False,
                truncation=False,
            )
            truncated += len(original["input_ids"][0]) > max_length
            encoded = tokenizer(
                [query],
                [text],
                padding=True,
                truncation=True,
                max_length=max_length,
                return_tensors="np",
            )
            feeds = {}
            for name, item in inputs.items():
                if name not in encoded:
                    raise ValueError(f"tokenizer did not provide required ONNX input: {name}")
                if item.type == "tensor(int64)":
                    feeds[name] = np.asarray(encoded[name], dtype=np.int64)
                elif item.type == "tensor(int32)":
                    feeds[name] = np.asarray(encoded[name], dtype=np.int32)
                else:
                    raise ValueError(f"unsupported ONNX input dtype for {name}: {item.type}")
            if time.monotonic() >= deadline:
                raise TimeoutError("reranker query deadline exceeded")
            logits = session.run([output.name], feeds)
            if time.monotonic() > deadline:
                raise TimeoutError("reranker query deadline exceeded")
            raw = logits[0].tolist()
            scores.extend(validate_onnx_logits(raw, 1))
        return scores, truncated

    return infer


def build_student_reranker(model: dict[str, Any], *, threads: int, max_length: int) -> Any:
    from real_search.benchmark import scorer

    path = _resolve_model_dir(model["local_path"], "BENCHMARK_RETRIEVAL_MODEL_ROOT")
    tokenizer_path = _resolve_model_dir(model["tokenizer_path"], "BENCHMARK_RETRIEVAL_MODEL_ROOT")
    if _tree_digest(path) != model["sha256"]:
        raise PermissionError("Student model identity hash mismatch")
    if _tree_digest(tokenizer_path) != model["tokenizer_sha256"]:
        raise PermissionError("Student tokenizer identity hash mismatch")
    infer_student = scorer(
        str(path),
        False,
        threads,
        1,
        max_length,
        tokenizer_path=str(tokenizer_path),
    )

    def infer(query: str, candidates: list[dict[str, Any]], deadline: float) -> list[float]:
        if time.monotonic() >= deadline:
            raise TimeoutError("Student reranker query deadline exceeded")
        scores = infer_student(query, candidates)
        if time.monotonic() > deadline:
            raise TimeoutError("Student reranker query deadline exceeded")
        if not isinstance(scores, (list, tuple)) or len(scores) != len(candidates):
            raise ValueError("Student reranker score count mismatch")
        if any(
            isinstance(score, bool)
            or not isinstance(score, (int, float))
            or not math.isfinite(score)
            for score in scores
        ):
            raise ValueError("Student reranker returned a non-finite score")
        return [float(score) for score in scores]

    return infer


def build_reranker_adapter(model: dict[str, Any], *, threads: int, max_length: int) -> Any:
    if model["runtime"] == "onnxruntime":
        return build_onnx_reranker(model, threads=threads, max_length=max_length)
    if model["id"] == "student-v2":
        return build_student_reranker(model, threads=threads, max_length=max_length)
    raise ValueError("unsupported reranker runtime")


def _reranker_runtime_versions(runtime: str) -> dict[str, str]:
    packages = {
        "onnxruntime": ("onnxruntime", "transformers"),
        "transformers": ("torch", "transformers"),
    }.get(runtime, ())
    versions = {}
    for package in packages:
        try:
            versions[package] = importlib.metadata.version(package)
        except importlib.metadata.PackageNotFoundError:
            versions[package] = "UNKNOWN"
    return versions


def ollama_embed_texts(
    client: benchmark_tools.OllamaClient,
    model: dict[str, Any],
    texts: list[str],
    deadline: float,
) -> list[list[float]]:
    response = client.request(
        "/api/embed",
        {
            "model": model["tag"],
            "input": texts,
            "truncate": False,
            "options": {"num_gpu": 0},
        },
        deadline=deadline,
    )
    vectors = response.get("embeddings")
    return validate_vectors(vectors, len(texts), expected_dimensions=model["expected_dimensions"])


REGISTRY_ENV = "BENCHMARK_RETRIEVAL_CONFIG"


def _registry_path() -> Path:
    """Public candidate by default; owner-approved local config is selected via env only."""
    override = os.environ.get(REGISTRY_ENV)
    if override:
        return Path(override).expanduser().resolve(strict=True)
    return CONFIG


def _corpus_root() -> Path:
    """Local-only root for corpus bodies and manifests (never inside Git)."""
    override = os.environ.get(CORPUS_ROOT_ENV)
    if override:
        return Path(override).expanduser().resolve(strict=True)
    return (Path.home() / ".local" / "share" / "benchmark" / "corpus").resolve(strict=True)


def _asset_root() -> Path:
    override = os.environ.get("BENCHMARK_RETRIEVAL_ASSET_ROOT")
    if override:
        return Path(override).expanduser().resolve(strict=True)
    checkout = Path(__file__).resolve().parent
    try:
        common_dir = subprocess.run(
            ["git", "rev-parse", "--git-common-dir"],
            cwd=checkout,
            check=True,
            capture_output=True,
            text=True,
            timeout=5,
        ).stdout.strip()
        common = Path(common_dir)
        if not common.is_absolute():
            common = checkout / common
        shared_checkout = common.resolve(strict=True).parent
        if (shared_checkout / "fine-tuning").is_dir():
            return shared_checkout
    except (OSError, subprocess.SubprocessError):
        pass
    return checkout


def load_fixed_workload(repo: Path, config: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    from real_search.benchmark import (
        load_cases,
        normalize_candidates,
        regenerated_import_reader,
        source_reader,
        verify_repo,
    )

    cases = load_cases()["cases"]
    if _sha256(FINE_TUNING / "real_search" / "cases.json") != CASE_SHA256:
        raise ValueError("fixed cases identity mismatch")
    root = Path(repo).expanduser().resolve(strict=True)
    verify_repo(root, NEXUS_SOURCE_REVISION)
    read_source = source_reader(root, NEXUS_SOURCE_REVISION)
    regenerate_imports = regenerated_import_reader(root)
    capture_path = _asset_root() / config["capture_path"]
    capture = benchmark_tools.parse_strict_json(capture_path.read_text(encoding="utf-8"))
    if (
        not isinstance(capture, dict)
        or capture.get("schema") != 1
        or capture.get("source_commit") != NEXUS_SOURCE_REVISION
        or capture.get("cases_sha256") != CASE_SHA256
        or not isinstance(capture.get("queries"), list)
        or [row.get("id") for row in capture["queries"] if isinstance(row, dict)]
        != [case["id"] for case in cases]
    ):
        raise ValueError("fixed capture identity or case order mismatch")
    workload: list[dict[str, Any]] = []
    for case, query in zip(cases, capture["queries"], strict=True):
        source_lines = read_source(case["path"]).splitlines()
        # The fixed cases own the query text: real captures do not repeat it.
        text = case.get("query")
        if (
            not isinstance(text, str)
            or not text.strip()
            or ("query" in query and query["query"] != text)
            or not isinstance(query.get("candidates"), list)
            or len(query["candidates"]) > 20
            or not 1 <= case["line"] <= len(source_lines)
            or case["anchor"] not in source_lines[case["line"] - 1]
        ):
            raise ValueError(f"invalid fixed case or candidate payload: {case['id']}")
        candidates = normalize_candidates(
            query["candidates"],
            root,
            read_source,
            regenerate_imports,
        )
        workload.append({"case": case, "query": text, "candidates": candidates})
    return cases, workload


def _resource_guard(minimum_mem_bytes: int = 8 * 1024**3) -> Any:
    previous = benchmark_tools._read_host()
    available = previous.get("mem_available_bytes")
    if not isinstance(available, int) or available < minimum_mem_bytes:
        raise ResourceGuardStop("resource preflight requires at least 8 GiB MemAvailable")
    previous_swap = previous.get("swap_free_bytes")
    consecutive_swap_drops = 0

    def check() -> None:
        nonlocal previous_swap, consecutive_swap_drops
        current = benchmark_tools._read_host()
        current_available = current.get("mem_available_bytes")
        if not isinstance(current_available, int) or current_available < minimum_mem_bytes:
            raise ResourceGuardStop("MemAvailable fell below the 8 GiB safety threshold")
        current_swap = current.get("swap_free_bytes")
        if previous_swap is not None and current_swap is not None and current_swap < previous_swap:
            consecutive_swap_drops += 1
            if consecutive_swap_drops >= 2:
                raise ResourceGuardStop("Swap use increased continuously")
        else:
            consecutive_swap_drops = 0
        previous_swap = current_swap

    return check


def _read_counter_file(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ResourceGuardStop(f"monitoring unavailable: {path.name}") from exc


def _read_embedding_host_counters(
    meminfo_path: Path = Path("/proc/meminfo"),
    vmstat_path: Path = Path("/proc/vmstat"),
    page_size: int | None = None,
) -> dict[str, int]:
    """Host-wide counters. Missing, malformed, or negative values fail closed."""
    fields: dict[str, int] = {}
    for line in _read_counter_file(meminfo_path).splitlines():
        name, _, rest = line.partition(":")
        if name in {"MemAvailable", "SwapTotal", "SwapFree"}:
            parts = rest.split()
            if len(parts) != 2 or parts[1] != "kB" or not parts[0].isdigit():
                raise ResourceGuardStop(f"monitoring value invalid: {name}")
            fields[name] = int(parts[0]) * 1024
    for name in ("MemAvailable", "SwapTotal", "SwapFree"):
        if name not in fields:
            raise ResourceGuardStop(f"monitoring value missing: {name}")
    if fields["SwapFree"] > fields["SwapTotal"]:
        raise ResourceGuardStop("monitoring value invalid: SwapFree exceeds SwapTotal")
    pswpout_pages = None
    for line in _read_counter_file(vmstat_path).splitlines():
        name, _, rest = line.partition(" ")
        if name == "pswpout":
            if not rest.strip().isdigit():
                raise ResourceGuardStop("monitoring value invalid: pswpout")
            pswpout_pages = int(rest.strip())
    if pswpout_pages is None:
        raise ResourceGuardStop("monitoring value missing: pswpout")
    size = page_size if page_size is not None else os.sysconf("SC_PAGE_SIZE")
    if not isinstance(size, int) or size <= 0:
        raise ResourceGuardStop("monitoring value invalid: page size")
    return {
        "mem_available_bytes": fields["MemAvailable"],
        "swap_used_bytes": fields["SwapTotal"] - fields["SwapFree"],
        "swap_out_bytes": pswpout_pages * size,
    }


class EmbeddingResourceGuard:
    """Embedding-only guard: baselines are fixed at start and never reset mid-run.

    Counters are host-wide, not this process's alone. A background sampler keeps
    watching during long blocking requests; ``sample()`` is also called at every
    batch and query boundary, and raises ResourceGuardStop once a condition holds.
    """

    def __init__(
        self,
        reader: Any = _read_embedding_host_counters,
        *,
        minimum_mem_available_bytes: int = EMBEDDING_GUARD_MIN_MEM_AVAILABLE_BYTES,
        maximum_swap_growth_bytes: int = EMBEDDING_GUARD_MAX_SWAP_GROWTH_BYTES,
        maximum_cumulative_swap_out_bytes: int = EMBEDDING_GUARD_MAX_CUMULATIVE_SWAP_OUT_BYTES,
        sample_interval_seconds: float = EMBEDDING_GUARD_SAMPLE_INTERVAL_SECONDS,
        start_sampler: bool = True,
    ) -> None:
        self._reader = reader
        self._minimum = minimum_mem_available_bytes
        self._max_growth = maximum_swap_growth_bytes
        self._max_swap_out = maximum_cumulative_swap_out_bytes
        self._lock = threading.Lock()
        # Serializes read -> compare -> update so that counters are judged in observation
        # order; the sampler thread and batch/query boundaries may call sample() concurrently.
        self._sample_lock = threading.Lock()
        self._stop_reason: str | None = None
        self._closed = threading.Event()
        baseline = self._read()
        if baseline["mem_available_bytes"] < self._minimum:
            raise ResourceGuardStop("resource preflight requires at least 8 GiB MemAvailable")
        self._initial_swap_used = baseline["swap_used_bytes"]
        self._initial_swap_out = baseline["swap_out_bytes"]
        self._last_swap_out = baseline["swap_out_bytes"]
        self._observed = {
            "samples": 1,
            "min_mem_available_bytes": baseline["mem_available_bytes"],
            "max_swap_growth_bytes": 0,
            "max_cumulative_swap_out_bytes": 0,
        }
        self._thread = None
        if start_sampler:
            self._thread = threading.Thread(
                target=self._run_sampler,
                args=(sample_interval_seconds,),
                daemon=True,
            )
            self._thread.start()

    def _read(self) -> dict[str, int]:
        try:
            values = self._reader()
        except ResourceGuardStop as exc:
            raise ResourceGuardStop(str(exc)) from exc
        except Exception as exc:  # fail closed on any unexpected monitor error
            raise ResourceGuardStop(f"monitoring failed: {type(exc).__name__}") from exc
        for key in ("mem_available_bytes", "swap_used_bytes", "swap_out_bytes"):
            value = values.get(key) if isinstance(values, dict) else None
            if type(value) is not int or value < 0:
                raise ResourceGuardStop(f"monitoring value invalid: {key}")
        return values

    def _fail(self, reason: str) -> None:
        with self._lock:
            if self._stop_reason is None:
                self._stop_reason = reason
        raise ResourceGuardStop(self._stop_reason)

    @property
    def stop_reason(self) -> str | None:
        return self._stop_reason

    def observation(self) -> dict[str, Any]:
        with self._lock:
            return {
                **self._observed,
                "stop_reason": self._stop_reason,
                "counter_scope": "host",
                "baseline_reset_during_run": False,
            }

    def sample(self) -> None:
        with self._sample_lock:
            with self._lock:
                reason = self._stop_reason
            if reason is not None:
                raise ResourceGuardStop(reason)
            try:
                current = self._read()
            except ResourceGuardStop as exc:
                self._fail(str(exc))
            self._judge(current)

    def _judge(self, current: dict[str, int]) -> None:
        """Compare one observation with the fixed baselines. Caller holds _sample_lock."""
        growth = current["swap_used_bytes"] - self._initial_swap_used
        cumulative_out = current["swap_out_bytes"] - self._initial_swap_out
        with self._lock:
            self._observed["samples"] += 1
            self._observed["min_mem_available_bytes"] = min(
                self._observed["min_mem_available_bytes"], current["mem_available_bytes"])
            self._observed["max_swap_growth_bytes"] = max(
                self._observed["max_swap_growth_bytes"], growth)
            self._observed["max_cumulative_swap_out_bytes"] = max(
                self._observed["max_cumulative_swap_out_bytes"], cumulative_out)
        if current["mem_available_bytes"] < self._minimum:
            self._fail("MemAvailable fell below the 8 GiB safety threshold")
        if current["swap_out_bytes"] < self._last_swap_out:
            self._fail("swap-out counter moved backwards")
        self._last_swap_out = current["swap_out_bytes"]
        if growth >= self._max_growth:
            self._fail("Swap use grew by 256 MiB or more since the measurement baseline")
        if cumulative_out >= self._max_swap_out:
            self._fail("cumulative Swap Out reached 256 MiB since the measurement baseline")

    def _run_sampler(self, interval: float) -> None:
        while not self._closed.wait(interval):
            try:
                self.sample()
            except ResourceGuardStop:
                return

    def close(self) -> None:
        self._closed.set()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=5)

    def __call__(self) -> None:
        self.sample()


def _model_failure(status: str, reason: str, model_id: str) -> dict[str, Any]:
    return {
        **_blocked(reason),
        "execution_status": status,
        "model_id": model_id,
        "measurement_source": "not_measured",
    }


def _blocked_model_suite(
    model_results: dict[str, dict[str, Any]],
    reason: str,
    **extra: Any,
) -> dict[str, Any]:
    return {
        **_blocked(reason),
        "not_run_cases": sum(
            result["not_run_cases"] for result in model_results.values()
        ),
        "models": model_results,
        **extra,
    }


def _finish_reranker_models(
    model_results: dict[str, dict[str, Any]],
    policy: dict[str, Any],
) -> dict[str, Any]:
    baseline = model_results.get("bge-v2-m3-onnx-fp32")
    baseline_metrics = baseline.get("metrics") if baseline and baseline["execution_status"] == "SUCCESS" else None
    for model_id, result in model_results.items():
        if result["execution_status"] != "SUCCESS":
            continue
        own_metrics = result["metrics"]
        gates = evaluate_reranker_gates(
            own_metrics,
            own_metrics if model_id == "bge-v2-m3-onnx-fp32" else baseline_metrics,
            max_p95_ms=policy["max_p95_ms"],
        )
        result.update(gates)
        if "FAIL" in gates.values():
            result["evaluation_status"] = "FAIL"
        elif all(value == "PASS" for value in gates.values()):
            result["evaluation_status"] = "PASS"
        else:
            result["evaluation_status"] = "INCONCLUSIVE"
    states = [result["execution_status"] for result in model_results.values()]
    evals = [result["evaluation_status"] for result in model_results.values()]
    execution = "SUCCESS" if all(state == "SUCCESS" for state in states) else (
        "BLOCKED" if all(state == "BLOCKED" for state in states) else "PARTIAL"
    )
    evaluation = "FAIL" if "FAIL" in evals else (
        "PASS" if evals and all(value == "PASS" for value in evals) else "INCONCLUSIVE"
    )
    return {
        "execution_status": execution,
        "evaluation_status": evaluation,
        "models": model_results,
        "completed_cases": sum(result["completed_cases"] for result in model_results.values()),
        "failed_cases": sum(result["failed_cases"] for result in model_results.values()),
        "not_run_cases": sum(result["not_run_cases"] for result in model_results.values()),
        "metrics": {},
    }


def run_reranking(config: dict[str, Any]) -> dict[str, Any]:
    conditions = config["policy"]["reranking"]
    suite_deadline = time.monotonic() + conditions["suite_timeout_seconds"]
    rerankers = [
        model for model in config["models"]
        if model["id"] in {
            "horizon-multilingual-reranker-small", "bge-v2-m3-onnx-fp32",
            "bge-v2-m3-onnx-int8", "student-v2",
        }
    ]
    missing = _fixed_assets_status(config)
    if missing:
        return _finish_reranker_models({
            model["id"]: _model_failure("BLOCKED", missing, model["id"])
            for model in rerankers
        }, conditions)
    if not os.environ.get("NEXUS_RETRIEVAL_REPO"):
        return _finish_reranker_models({
            model["id"]: _model_failure("BLOCKED", "owner-designated fixed Nexus checkout is not configured", model["id"])
            for model in rerankers
        }, config["policy"]["reranking"])
    try:
        cases, workload = load_fixed_workload(Path(os.environ["NEXUS_RETRIEVAL_REPO"]), config)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        reason = f"fixed Nexus/capture identity rejected: {type(exc).__name__}"
        return _finish_reranker_models({
            model["id"]: _model_failure("BLOCKED", reason, model["id"])
            for model in rerankers
        }, config["policy"]["reranking"])
    model_results = {}
    approved = [model for model in rerankers if model["approved"]]
    resource_check = None
    if approved:
        try:
            resource_check = _resource_guard()
        except ResourceGuardStop as exc:
            stopped = _finish_reranker_models({
                model["id"]: _reranker_not_run(
                    model["id"],
                    cases,
                    str(exc),
                    failure_code="RESOURCE_STOP",
                )
                for model in rerankers
            }, config["policy"]["reranking"])
            stopped["resource_stop_reason"] = str(exc)
            return stopped
        except PermissionError as exc:
            return _finish_reranker_models({
                model["id"]: _model_failure("BLOCKED", str(exc), model["id"])
                for model in rerankers
            }, config["policy"]["reranking"])
    resource_stop_reason = None
    for model in rerankers:
        # Drop the previous adapter closure before the next preflight/build.
        # It may retain an ONNX session, model, and tokenizer in memory.
        infer = None
        if resource_stop_reason:
            model_results[model["id"]] = _reranker_not_run(
                model["id"],
                cases,
                resource_stop_reason,
                failure_code="RESOURCE_STOP",
            )
            model_results[model["id"]]["resource_stop_reason"] = resource_stop_reason
            continue
        if not model["approved"]:
            model_results[model["id"]] = _model_failure(
                "BLOCKED", "model identity is unapproved or unpinned", model["id"]
            )
            continue
        if time.monotonic() >= suite_deadline:
            model_results[model["id"]] = _reranker_not_run(
                model["id"],
                cases,
                "reranker suite deadline expired before model start",
            )
            continue
        try:
            if resource_check:
                resource_check()
            infer = build_reranker_adapter(
                model,
                threads=min(conditions["max_threads"], os.cpu_count() or 1),
                max_length=conditions["max_length"],
            )
            if time.monotonic() >= suite_deadline:
                model_results[model["id"]] = _reranker_not_run(
                    model["id"],
                    cases,
                    "reranker suite deadline expired while preparing model",
                )
                continue
            result = run_reranker_model(
                model["id"],
                cases,
                workload,
                infer,
                case_timeout_seconds=conditions["case_timeout_seconds"],
                suite_timeout_seconds=conditions["suite_timeout_seconds"],
                suite_deadline=suite_deadline,
                resource_check=resource_check,
            )
            if result["execution_status"] == "SUCCESS":
                result["model_identity"] = {
                    "model_id": model["model_id"],
                    "revision": model["revision"] or "local-digest-pinned",
                    "sha256": model["sha256"],
                    "tokenizer_sha256": model["tokenizer_sha256"],
                    "runtime": model["runtime"],
                    "runtime_version": _reranker_runtime_versions(model["runtime"]),
                    "backend": model["backend"],
                    "quantization": (
                        model["quantization"]
                        if model["quantization"] != "UNKNOWN"
                        else "identified-by-model-sha256"
                    ),
                    "threads": min(conditions["max_threads"], os.cpu_count() or 1),
                    "max_length": conditions["max_length"],
                }
            model_results[model["id"]] = result
            if result.get("resource_stop_reason"):
                resource_stop_reason = result["resource_stop_reason"]
        except ResourceGuardStop as exc:
            resource_stop_reason = str(exc)
            model_results[model["id"]] = _reranker_not_run(
                model["id"],
                cases,
                resource_stop_reason,
                failure_code="RESOURCE_STOP",
            )
            model_results[model["id"]]["resource_stop_reason"] = resource_stop_reason
        except ModuleNotFoundError as exc:
            model_results[model["id"]] = _model_failure(
                "UNSUPPORTED", f"required local runtime dependency unavailable: {exc.name}", model["id"]
            )
        except (PermissionError, FileNotFoundError, ValueError) as exc:
            model_results[model["id"]] = _model_failure("BLOCKED", str(exc), model["id"])
        except Exception as exc:
            model_results[model["id"]] = _model_failure(
                "ERROR", f"reranker failed: {type(exc).__name__}", model["id"]
            )
    finished = _finish_reranker_models(model_results, conditions)
    if resource_stop_reason:
        finished["resource_stop_reason"] = resource_stop_reason
    return finished


def run_embedding(config: dict[str, Any]) -> dict[str, Any]:
    guards: list[EmbeddingResourceGuard] = []
    try:
        result = _run_embedding(config, guards)
        for guard in guards:
            guard.close()
        if guards:
            result["resource_observation"] = guards[0].observation()
        return result
    finally:
        for guard in guards:
            guard.close()


def _run_embedding(config: dict[str, Any], guards: list[EmbeddingResourceGuard]) -> dict[str, Any]:
    missing = _fixed_assets_status(config)
    embed_models = [
        model for model in config["models"]
        if model["id"] in {"embeddinggemma-2-270m-q8_0-text", "bge-m3"}
    ]
    if missing:
        return _blocked_model_suite({
            model["id"]: _model_failure("BLOCKED", missing, model["id"])
            for model in embed_models
        }, missing)
    corpus_config = config["corpus"]
    if not corpus_config["owner_approved_complete"]:
        reason = "complete owner-approved common corpus manifest is unavailable"
        return _blocked_model_suite({
            model["id"]: _model_failure("BLOCKED", reason, model["id"])
            for model in embed_models
        }, reason)
    repo_value = os.environ.get("NEXUS_RETRIEVAL_REPO")
    if not repo_value:
        reason = "owner-designated fixed Nexus checkout is not configured"
        return _blocked_model_suite({
            model["id"]: _model_failure("BLOCKED", reason, model["id"])
            for model in embed_models
        }, reason)
    corpus_root = _corpus_root()
    manifest_path = corpus_root / corpus_config["manifest_path"]
    chunks_path = corpus_root / corpus_config["chunks_path"]
    try:
        raw_manifest = benchmark_tools.parse_strict_json(manifest_path.read_text(encoding="utf-8"))
        from real_search.benchmark import load_cases, verify_repo

        nexus_root = Path(repo_value).expanduser().resolve(strict=True)
        verify_repo(nexus_root, NEXUS_SOURCE_REVISION)
        rows, chunks_sha256 = corpus_manifest.load_chunk_rows(
            chunks_path, nexus_root=str(nexus_root),
        )
        if chunks_sha256 != corpus_config["chunks_sha256"]:
            raise ValueError("registered corpus capture identity mismatch")
        corpus = corpus_manifest.validate_corpus_manifest_v2(
            raw_manifest,
            source_revision=NEXUS_SOURCE_REVISION,
            rows=rows,
            chunk_source_sha256=chunks_sha256,
            expected_manifest_sha256=corpus_config["manifest_sha256"],
        )
        cases = load_cases()["cases"]
        _, workload = load_fixed_workload(Path(repo_value), config)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        reason = f"corpus/source identity rejected: {type(exc).__name__}"
        return _blocked_model_suite({
            model["id"]: _model_failure("BLOCKED", reason, model["id"])
            for model in embed_models
        }, reason)
    conditions = config["policy"]["embedding"]
    suite_deadline = time.monotonic() + conditions["total_deadline_seconds"]
    model_results = {}
    approved = [model for model in embed_models if model["approved"]]
    if approved:
        try:
            resource_check = EmbeddingResourceGuard()
            guards.append(resource_check)
        except ResourceGuardStop as exc:
            stopped_models = {
                model["id"]: _embedding_resource_block(
                    model, cases, str(exc), [], [], []
                )
                for model in embed_models
            }
            return {
                "execution_status": "BLOCKED",
                "evaluation_status": "NOT_EVALUATED",
                "completed_cases": 0,
                "failed_cases": 0,
                "not_run_cases": sum(
                    item["not_run_cases"] for item in stopped_models.values()
                ),
                "reason": str(exc),
                "resource_stop_reason": str(exc),
                "models": stopped_models,
                "metrics": {},
                "corpus_sha256": corpus["manifest_sha256"],
            }
        except PermissionError as exc:
            return {**_blocked(str(exc)), "models": {
                model["id"]: _model_failure("BLOCKED", str(exc), model["id"])
                for model in embed_models
            }}
    else:
        resource_check = None
    resource_stop_reason = None
    for model in embed_models:
        if resource_stop_reason:
            model_results[model["id"]] = _embedding_resource_block(
                model, cases, resource_stop_reason, [], [], []
            )
            continue
        if not model["approved"]:
            model_results[model["id"]] = _model_failure(
                "BLOCKED", "model identity is unapproved or unpinned", model["id"]
            )
            continue
        try:
            if resource_check:
                resource_check()
            client = benchmark_tools.OllamaClient(
                "http://127.0.0.1:11434",
                conditions["request_timeout_seconds"],
            )
            digest, runtime = verify_model_identity(
                client,
                model,
                request_timeout_seconds=conditions["request_timeout_seconds"],
                absolute_deadline=suite_deadline,
            )
            embedding_start = time.monotonic()
            model_deadline = min(
                embedding_start + conditions["model_timeout_seconds"], suite_deadline,
            )

            def embed_texts(texts: list[str], deadline: float) -> list[list[float]]:
                if time.monotonic() > model_deadline:
                    raise TimeoutError("embedding model suite deadline exceeded")
                return ollama_embed_texts(client, model, texts, deadline)

            result = run_embedding_model(
                model,
                cases,
                corpus,
                embed_texts,
                capture_candidates=[entry["candidates"] for entry in workload],
                request_timeout_seconds=conditions["request_timeout_seconds"],
                model_timeout_seconds=max(model_deadline - embedding_start, 1e-3),
                resource_check=resource_check,
                batch_size=conditions["batch_size"],
                progress=_embedding_progress,
                deadline=model_deadline,
            )
            if result["execution_status"] == "SUCCESS":
                result["model_identity"] = {
                    "model_id": model["model_id"],
                    "tag": model["tag"],
                    "digest": digest,
                    "runtime_version": runtime.get("version", "UNKNOWN"),
                    "runtime": model["runtime"],
                    "backend": model["backend"],
                    "quantization": (
                        model["quantization"]
                        if model["quantization"] != "UNKNOWN"
                        else "identified-by-model-digest"
                    ),
                    "query_prefix_sha256": sha256_text(model["query_prefix"]),
                    "document_prefix_sha256": sha256_text(model["document_prefix"]),
                    "normalize_embeddings": model["normalize_embeddings"],
                    "expected_dimensions": (
                        model["expected_dimensions"]
                        if model["expected_dimensions"] is not None
                        else "not-configured"
                    ),
                }
            model_results[model["id"]] = result
            if result.get("resource_stop_reason"):
                resource_stop_reason = result["resource_stop_reason"]
        except ResourceGuardStop as exc:
            resource_stop_reason = str(exc)
            model_results[model["id"]] = _embedding_resource_block(
                model, cases, resource_stop_reason, [], [], []
            )
        except PermissionError as exc:
            model_results[model["id"]] = _model_failure("BLOCKED", str(exc), model["id"])
        except TimeoutError as exc:
            model_results[model["id"]] = _model_failure("PARTIAL", str(exc), model["id"])
        except Exception as exc:
            status = "UNSUPPORTED" if isinstance(exc, ModuleNotFoundError) else "ERROR"
            model_results[model["id"]] = _model_failure(
                status, f"embedding failed: {type(exc).__name__}", model["id"]
            )
    bge = model_results.get("bge-m3")
    bge_baseline = bge if bge and bge["execution_status"] == "SUCCESS" else None
    for model_id, result in model_results.items():
        if result["execution_status"] == "SUCCESS":
            gate = evaluate_embedding_gate(result, bge_baseline)
            result["quality_gate"] = gate
            result["speed_gate"] = "NOT_EVALUATED"
            result["evaluation_status"] = result["quality_gate"]
    states = [result["execution_status"] for result in model_results.values()]
    evals = [result["evaluation_status"] for result in model_results.values()]
    execution = "SUCCESS" if all(state == "SUCCESS" for state in states) else (
        "BLOCKED" if all(state == "BLOCKED" for state in states) else "PARTIAL"
    )
    evaluation = "FAIL" if "FAIL" in evals else (
        "PASS" if evals and all(value == "PASS" for value in evals) else "INCONCLUSIVE"
    )
    result = {
        "execution_status": execution,
        "evaluation_status": evaluation,
        "models": model_results,
        "completed_cases": sum(result["completed_cases"] for result in model_results.values()),
        "failed_cases": sum(result["failed_cases"] for result in model_results.values()),
        "not_run_cases": sum(result["not_run_cases"] for result in model_results.values()),
        "metrics": {},
        "corpus_sha256": corpus["manifest_sha256"],
    }
    if resource_stop_reason:
        result["resource_stop_reason"] = resource_stop_reason
    return result


def _overall_status(sub_suites: dict[str, dict[str, Any]]) -> tuple[str, str]:
    statuses = [item["execution_status"] for item in sub_suites.values()]
    if any(value == "ERROR" for value in statuses):
        return "ERROR", "NOT_EVALUATED"
    if all(value == "BLOCKED" for value in statuses):
        return "BLOCKED", "NOT_EVALUATED"
    if any(value in {"BLOCKED", "PARTIAL"} for value in statuses):
        return "PARTIAL", "INCONCLUSIVE"
    evaluations = [item["evaluation_status"] for item in sub_suites.values()]
    if "FAIL" in evaluations:
        return "SUCCESS", "FAIL"
    if all(value == "PASS" for value in evaluations):
        return "SUCCESS", "PASS"
    return "SUCCESS", "INCONCLUSIVE"


def render_retrieval_report(summary: dict[str, Any], details: list[dict[str, Any]]) -> str:
    lines = [
        f"# Retrieval benchmark report: {summary['run_id']}",
        "",
        f"- Execution: **{summary['execution_status']}**",
        f"- Evaluation: **{summary['evaluation_status']}**",
        f"- Measurement source: **{summary.get('measurement_source', 'UNKNOWN')}**",
        f"- Policy hash: `{summary.get('policy_hash', 'UNKNOWN')}`",
        "",
        "| Sub-suite | Execution | Evaluation | Completed | Failed | Not run | Reason |",
        "|---|---|---|---:|---:|---:|---|",
    ]
    for name in ("reranking", "embedding"):
        item = summary.get("sub_suites", {}).get(name, {})
        lines.append(
            f"| {name} | {item.get('execution_status', 'NOT_RUN')} | "
            f"{item.get('evaluation_status', 'NOT_EVALUATED')} | "
            f"{item.get('completed_cases', 'UNKNOWN')} | {item.get('failed_cases', 'UNKNOWN')} | "
            f"{item.get('not_run_cases', 'UNKNOWN')} | {item.get('reason', '—')} |"
        )
    lines += [
        "",
        "## Registered model status",
        "",
        "| Sub-suite | Model | Source | Execution | Evaluation | Quality gate | Speed gate | MRR | p95 (ms) | Reason |",
        "|---|---|---|---|---|---|---|---:|---:|---|",
    ]
    for name in ("reranking", "embedding"):
        for model_id, item in summary.get("sub_suites", {}).get(name, {}).get("models", {}).items():
            metrics = item.get("metrics", {})
            lines.append(
                f"| {name} | {model_id} | {item.get('measurement_source', 'UNKNOWN')} | "
                f"{item.get('execution_status', 'UNKNOWN')} | "
                f"{item.get('evaluation_status', 'NOT_EVALUATED')} | "
                f"{item.get('quality_gate', 'NOT_EVALUATED')} | "
                f"{item.get('speed_gate', 'NOT_EVALUATED')} | "
                f"{metrics.get('mrr', '—')} | {metrics.get('p95_ms', '—')} | "
                f"{item.get('reason', '—')} |"
            )
    if details:
        lines += [
            "",
            "## Case details",
            "",
            "| Sub-suite | Model | Case | Status | Rank | Error |",
            "|---|---|---|---|---:|---|",
        ]
        for row in details:
            lines.append(
                f"| {row.get('sub_suite', 'UNKNOWN')} | {row.get('model_id', '—')} | "
                f"{row.get('case_id', 'UNKNOWN')} | "
                f"{row.get('execution_status', 'UNKNOWN')} | {row.get('rank', 'UNKNOWN')} | "
                f"{row.get('failure_code') or '—'} |"
            )
    return "\n".join(lines) + "\n"


def _resource_stopped_sub_suite(
    name: str,
    config: dict[str, Any],
    reason: str,
) -> dict[str, Any]:
    ids = (
        {
            "horizon-multilingual-reranker-small", "bge-v2-m3-onnx-fp32",
            "bge-v2-m3-onnx-int8", "student-v2",
        }
        if name == "reranking"
        else {"embeddinggemma-2-270m-q8_0-text", "bge-m3"}
    )
    cases = [{"id": f"Q{index:02}"} for index in range(30)]
    models = {}
    for model in config["models"]:
        if model["id"] not in ids:
            continue
        if name == "reranking":
            result = _reranker_not_run(
                model["id"], cases, reason, failure_code="RESOURCE_STOP"
            )
        else:
            result = _embedding_resource_block(
                model, cases, reason, [], [], []
            )
        models[model["id"]] = result
    return {
        "execution_status": "BLOCKED",
        "evaluation_status": "NOT_EVALUATED",
        "completed_cases": 0,
        "failed_cases": 0,
        "not_run_cases": sum(item["not_run_cases"] for item in models.values()),
        "reason": reason,
        "resource_stop_reason": reason,
        "models": models,
        "metrics": {},
    }


def run_retrieval_suite(
    results: Path,
    *,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    registry = config or load_registry(_registry_path())
    started = datetime.now(timezone.utc).isoformat()
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-retrieval-" + uuid.uuid4().hex[:8]
    sub_suites: dict[str, dict[str, Any]] = {}
    resource_stop_reason = None
    for name, runner in (("reranking", run_reranking), ("embedding", run_embedding)):
        if resource_stop_reason:
            sub_suites[name] = _resource_stopped_sub_suite(
                name, registry, resource_stop_reason
            )
            continue
        try:
            result = runner(registry)
            sub_suites[name] = result
            resource_stop_reason = result.get("resource_stop_reason")
        except Exception as exc:
            sub_suites[name] = {
                **_blocked(f"runner error: {type(exc).__name__}"),
                "execution_status": "ERROR",
            }
    execution_status, evaluation_status = _overall_status(sub_suites)
    finished = datetime.now(timezone.utc).isoformat()
    try:
        benchmark_commit = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=Path(__file__).resolve().parent,
            check=True,
            capture_output=True,
            text=True,
            timeout=5,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        benchmark_commit = "UNKNOWN"
    embedding_corpus_hash = sub_suites.get("embedding", {}).get("corpus_sha256")
    fixed_inputs = {
        "cases_sha256": registry["cases_sha256"],
        "capture_sha256": registry["capture_sha256"],
        "corpus_sha256": embedding_corpus_hash,
        "nexus_source_revision": NEXUS_SOURCE_REVISION,
    }
    model_metrics = {
        f"{suite_name}.{model_id}": item["metrics"]
        for suite_name, suite in sub_suites.items()
        for model_id, item in suite.get("models", {}).items()
        if item.get("execution_status") == "SUCCESS" and item.get("metrics")
    }
    model_identity = {
        f"{suite_name}/{model_id}": item.get("model_identity")
        for suite_name, suite in sub_suites.items()
        for model_id, item in suite.get("models", {}).items()
        if item.get("execution_status") == "SUCCESS"
    }
    measurement_sources = {
        item.get("measurement_source", suite.get("measurement_source", "runtime"))
        for suite in sub_suites.values()
        for item in suite.get("models", {}).values()
        if item.get("execution_status") == "SUCCESS"
    }
    if not measurement_sources:
        measurement_sources = {"not_measured"}
    suite_measurement_source = (
        next(iter(measurement_sources)) if len(measurement_sources) == 1 else "mixed"
    )
    latency_rollup = {}
    for key in ("p50_ms", "p95_ms"):
        values = [
            metrics[key]
            for metrics in model_metrics.values()
            if isinstance(metrics.get(key), (int, float)) and math.isfinite(metrics[key])
        ]
        if values:
            latency_rollup[key] = max(values)
    summary = {
        "schema_version": 1,
        "suite_id": registry["suite_id"],
        "run_id": run_id,
        "started_at": started,
        "finished_at": finished,
        "execution_status": execution_status,
        "evaluation_status": evaluation_status,
        "sub_suites": sub_suites,
        "benchmark_commit": benchmark_commit,
        "measurement_conditions": registry["policy"],
        "fixed_inputs": fixed_inputs,
        "policy_hash": _json_hash(registry["policy"]),
        "dataset_hash": _json_hash(fixed_inputs),
        "identity": {
            "runtime": "retrieval-local",
            "backend": "UNKNOWN",
            "host": {
                "platform": platform.platform(),
                "cpu": platform.processor() or "UNKNOWN",
            },
            "model": {"id": "multiple", "tag": "retrieval-registry", "digest": None},
        },
        "comparison_identity": {
            "suite_id": registry["suite_id"],
            "measurement_source": suite_measurement_source,
            "dataset_hash": _json_hash(fixed_inputs),
            "policy_hash": _json_hash(registry["policy"]),
            "runtime": "retrieval-local",
            "runtime_version": sys.version.split()[0],
            "backend": "retrieval-local",
            "host": benchmark_tools._stable_host_identity(benchmark_tools._read_host()),
            "conditions": registry["policy"],
            "model_identity": model_identity,
        },
        "counts": {
            "passed": 0,
            "failed": 0,
            "not_run": sum(item["not_run_cases"] for item in sub_suites.values()),
        },
        "metrics": latency_rollup,
        "model_metrics": model_metrics,
        "measurement_source": suite_measurement_source,
    }
    details = [
        {
            "sub_suite": name,
            "execution_status": item["execution_status"],
            "evaluation_status": item["evaluation_status"],
            "case_id": "SUITE",
            "passed": None,
            "failure_code": item.get("reason"),
        }
        for name, item in sub_suites.items()
    ]
    for name, result in sub_suites.items():
        details.extend(
            {
                "sub_suite": name,
                "model_id": model_id,
                "execution_status": item["execution_status"],
                "evaluation_status": item["evaluation_status"],
                "case_id": "MODEL",
                "passed": None,
                "failure_code": item.get("reason"),
            }
            for model_id, item in result.get("models", {}).items()
        )
        for model_id, item in result.get("models", {}).items():
            details.extend(
                {
                    **row,
                    "sub_suite": name,
                    "model_id": model_id,
                    "passed": row.get("execution_status") == "SUCCESS",
                }
                for row in item.get("details", [])
            )
    report = render_retrieval_report(summary, details)
    benchmark_tools.save_run(
        Path(results),
        run_id,
        summary,
        details,
        report=report,
    )
    print(f"{execution_status} / {evaluation_status}: {Path(results) / run_id}")
    return summary


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--results", type=Path, default=Path("results"))
    args = parser.parse_args(argv)
    try:
        results = benchmark_tools._validated_results_path(args.results)
        summary = run_retrieval_suite(results)
    except (OSError, ValueError, FileExistsError) as exc:
        print(f"retrieval suite rejected: {exc}", file=sys.stderr)
        return 2
    return 0 if summary["execution_status"] == "SUCCESS" else 2


if __name__ == "__main__":
    raise SystemExit(main())
