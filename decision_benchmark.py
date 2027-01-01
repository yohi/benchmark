"""Offline-first deterministic runner for local System One decision models."""

from __future__ import annotations

import hashlib
import http.client
import json
import math
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

import benchmark_tools

SYSTEMONE_SRC = Path(__file__).resolve().parent / "ollama-systemone" / "src"
if str(SYSTEMONE_SRC) not in sys.path:
    sys.path.insert(0, str(SYSTEMONE_SRC))

from systemone_bench.decision_metrics import (  # noqa: E402
    DERIVED_DECISION_PROBABILITY,
    EVALUATION_CONTRACT_VERSION,
    NATIVE_CONFIDENCE,
    answer_value,
    correct,
    noul_decision,
    parse_thresholds,
    summarize_provider,
    summarize_typed,
    validate_confidence,
    validate_noul_probability,
)

DEFAULT_CONFIG = Path(__file__).with_name("benchmark-decision.json")
EXPECTED_MODELS = {
    "liquidai-d1-2b": {
        "model_id": "LiquidAI/d1-2B",
        "repository": "LiquidAI/d1-2B-GGUF",
        "quantization": "Q8_0",
        "model_file": "d1-2B-Q8_0.gguf",
        "mmproj_file": None,
        "mmproj_required": False,
        "minimum_runtime_build": 13377,
    },
    "cloudflare-clef-2": {
        "model_id": "Cloudflare/clef-2",
        "repository": "ggml-org/Clef-2-GGUF",
        "quantization": "Q4_K_M",
        "model_file": "Clef-2-Q4_K_M.gguf",
        "mmproj_file": "mmproj-Clef-2-Q8_0.gguf",
        "mmproj_required": True,
        "minimum_runtime_build": 13363,
    },
}
THRESHOLDS = [0.5, 0.6, 0.7, 0.8, 0.9]
MAX_HEALTH_POLL_ATTEMPTS = 4500
DATASET_IDENTITIES = {
    "smoke": (
        "ollama-systemone/datasets/smoke.jsonl",
        "8e0c87cbfe6b913291e19c3dc6c1fdb9b9ce22555de17f9719179277b4f99744",
        3,
        6,
    ),
    "golden": (
        "ollama-systemone/datasets/engineering-routing-golden.jsonl",
        "aba15b6e4cc60a5c9d8cf7672fb58baa420b097cb62a51817ee0b8ffa65cb8e5",
        50,
        50,
    ),
}
MODEL_FIELDS = {
    "id",
    "model_id",
    "repository",
    "revision",
    "quantization",
    "model_file",
    "model_path",
    "sha256",
    "mmproj_file",
    "mmproj_path",
    "mmproj_sha256",
    "mmproj_required",
    "minimum_runtime_build",
    "approved",
}
RUNTIME_FIELDS = {
    "name",
    "server_binary",
    "server_binary_sha256",
    "host",
    "port",
    "threads",
    "context_length",
    "batch_size",
    "ubatch_size",
    "temperature",
    "seed",
    "parallelism",
    "request_timeout_seconds",
    "model_load_deadline_seconds",
    "smoke_deadline_seconds",
    "golden_deadline_seconds",
    "max_response_bytes",
    "minimum_mem_available_bytes",
}


def _strict_json(text: str) -> Any:
    return benchmark_tools.parse_strict_json(text, parse_float=Decimal)


def _resolve_under_roots(
    path: Path,
    roots: tuple[Path, ...],
    *,
    expected_name: str,
) -> Path:
    candidate = Path(path).expanduser()
    if (
        not candidate.is_absolute()
        or candidate.name != expected_name
        or ".." in candidate.parts
        or not roots
    ):
        raise PermissionError("configured file path is outside its allowed contract")
    try:
        resolved = candidate.resolve(strict=True)
        if not resolved.is_file():
            raise PermissionError("configured file is not a regular file")
        for allowed_root in roots:
            try:
                root = Path(allowed_root).expanduser().resolve(strict=True)
            except OSError:
                continue
            if not root.is_dir():
                continue
            try:
                resolved.relative_to(root)
            except ValueError:
                continue
            return resolved
    except OSError as exc:
        raise PermissionError("configured file path could not be validated") from exc
    raise PermissionError("configured file path is outside its allowed roots")


def _roots_from_environment(
    variable: str,
    defaults: tuple[Path, ...],
) -> tuple[Path, ...]:
    configured = os.environ.get(variable)
    if configured is None:
        return defaults
    roots = tuple(Path(item).expanduser() for item in configured.split(os.pathsep) if item)
    if not roots:
        raise PermissionError(f"{variable} must contain at least one allowed root")
    return roots


def _model_roots() -> tuple[Path, ...]:
    return _roots_from_environment(
        "SYSTEMONE_MODEL_ROOT",
        (Path.home() / ".local" / "share" / "benchmark" / "models",),
    )


def _runtime_roots() -> tuple[Path, ...]:
    return _roots_from_environment(
        "SYSTEMONE_RUNTIME_ROOTS",
        (Path.home() / ".local" / "bin", Path("/usr/local/bin")),
    )


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _require_keys(value: dict[str, Any], required: set[str], name: str) -> None:
    missing = required - set(value)
    extra = set(value) - required
    if missing or extra:
        raise ValueError(
            f"{name} fields mismatch: missing={sorted(missing)}, extra={sorted(extra)}"
        )


def load_decision_config(path: Path = DEFAULT_CONFIG) -> dict[str, Any]:
    config = _strict_json(path.read_text(encoding="utf-8"))
    if not isinstance(config, dict):
        raise ValueError("decision config must be an object")
    _require_keys(
        config,
        {"schema_version", "suite_id", "datasets", "runtime", "policy", "models"},
        "decision config",
    )
    if config["schema_version"] != 1 or config["suite_id"] != "systemone-decision-v1":
        raise ValueError("unsupported decision config identity")
    _require_keys(config["runtime"], RUNTIME_FIELDS, "runtime")
    _require_keys(
        config["policy"],
        {
            "id",
            "smoke_required_correct",
            "smoke_warm_p50_max_ms",
            "golden_thresholds",
            "golden_min_coverage",
            "golden_required_accepted_errors",
            "golden_max_duration_seconds",
        },
        "policy",
    )
    if config["runtime"]["host"] != "127.0.0.1":
        raise ValueError("decision runtime must bind to 127.0.0.1")
    server_sha256 = config["runtime"]["server_binary_sha256"]
    if server_sha256 is not None and (
        not isinstance(server_sha256, str)
        or re.fullmatch(r"[0-9a-fA-F]{64}", server_sha256) is None
    ):
        raise ValueError("Runtime binary SHA-256 must be 64 hexadecimal characters or null")
    if (
        config["runtime"]["parallelism"] != 1
        or config["runtime"]["threads"] < 1
        or config["runtime"]["port"] != 0
        or config["runtime"]["temperature"] != "NOT_APPLICABLE"
        or config["runtime"]["seed"] != "NOT_APPLICABLE"
    ):
        raise ValueError("decision runtime must use one worker and an ephemeral port")
    fixed_runtime = {
        "request_timeout_seconds": 120,
        "model_load_deadline_seconds": 900,
        "smoke_deadline_seconds": 900,
        "golden_deadline_seconds": 1800,
        "minimum_mem_available_bytes": 8 * 1024**3,
    }
    if any(config["runtime"][key] != value for key, value in fixed_runtime.items()):
        raise ValueError("decision deadlines and memory floor are fixed by policy")
    exact_thresholds = [Decimal(str(value)) for value in THRESHOLDS]
    if config["policy"]["golden_thresholds"] != exact_thresholds:
        raise ValueError("decision threshold grid is fixed")
    config["policy"]["golden_thresholds"] = THRESHOLDS
    coverage = config["policy"]["golden_min_coverage"]
    if (
        config["policy"]["smoke_required_correct"] != 6
        or config["policy"]["smoke_warm_p50_max_ms"] != 3000
        or not isinstance(coverage, Decimal)
        or coverage != Decimal("0.85")
        or config["policy"]["golden_required_accepted_errors"] != 0
        or config["policy"]["golden_max_duration_seconds"] != 1800
    ):
        raise ValueError("decision evaluation policy is fixed")
    config["policy"]["golden_min_coverage"] = float(coverage)
    models = config["models"]
    if not isinstance(models, list) or len(models) != 2:
        raise ValueError("decision config must contain exactly the two registered models")
    model_ids = [model.get("id") for model in models if isinstance(model, dict)]
    if (
        len(model_ids) != 2
        or any(not isinstance(model_id, str) for model_id in model_ids)
        or len(set(model_ids)) != 2
        or set(model_ids) != set(EXPECTED_MODELS)
    ):
        raise ValueError("decision config must contain exactly the two registered models")
    for model in models:
        _require_keys(model, MODEL_FIELDS, f"model {model.get('id', 'UNKNOWN')}")
        if any(model[key] != value for key, value in EXPECTED_MODELS[model["id"]].items()):
            raise ValueError(f"model identity fields changed for {model['id']}")
        for field in ("revision", "sha256", "model_path"):
            if model[field] is not None and not isinstance(model[field], str):
                raise ValueError(f"{model['id']} {field} must be a string or null")
        if not isinstance(model["approved"], bool):
            raise ValueError(f"{model['id']} approved must be boolean")
        if model["approved"] and (
            not model["revision"] or not model["sha256"] or not model["model_path"]
        ):
            raise ValueError(f"{model['id']} approval requires revision, SHA-256, and path")
        if model["mmproj_required"] and model["approved"] and not all(
            model[field] for field in ("mmproj_path", "mmproj_sha256")
        ):
            raise ValueError(f"{model['id']} approval requires its mmproj identity")
    if set(config["datasets"]) != set(DATASET_IDENTITIES):
        raise ValueError("decision config must contain only the fixed datasets")
    for phase, (expected_path, expected_hash, expected_count, expected_decisions) in DATASET_IDENTITIES.items():
        dataset = config["datasets"][phase]
        _require_keys(dataset, {"path", "sha256", "requests", "decisions"}, f"{phase} dataset")
        if (
            dataset["path"] != expected_path
            or dataset["sha256"] != expected_hash
            or dataset["requests"] != expected_count
            or dataset["decisions"] != expected_decisions
            or not re.fullmatch(r"[0-9a-f]{64}", dataset["sha256"])
        ):
            raise ValueError(f"{phase} dataset contract is invalid")
    return config


def _evaluate_noul(answer: dict[str, Any], expected: Any) -> dict[str, Any]:
    # Official noul output has no confidence: only the probability p that the answer is true.
    probability = validate_noul_probability(answer.get("noul"))
    if not isinstance(expected, bool):
        raise ValueError("noul expectation must be boolean")
    prediction, selected = noul_decision(probability)
    return {
        "prediction": prediction,
        "expected": expected,
        "correct": correct(prediction, expected, "noul"),
        "confidence": None,
        "confidence_provenance": DERIVED_DECISION_PROBABILITY,
        "decision_probability": float(selected),
        # JSON-compatible float for storage only; the decision above used the exact value.
        "noul_probability": float(probability),
    }


def evaluate_answer(
    question: dict[str, Any], answer: Any, expected: Any
) -> dict[str, Any]:
    if not isinstance(answer, dict):
        raise ValueError("answer must be an object")
    qtype = question.get("type")
    if qtype == "noul":
        return _evaluate_noul(answer, expected)
    prediction = answer_value(answer, qtype)
    if qtype == "choice":
        if not isinstance(prediction, str) or prediction not in question.get("criteria", {}):
            raise ValueError("choice answer does not match the question schema")
        if not isinstance(expected, str):
            raise ValueError("choice expectation must be a string")
    elif qtype == "noul":
        if not isinstance(prediction, bool) or not isinstance(expected, bool):
            raise ValueError("noul answer and expectation must be boolean")
    elif qtype == "score":
        if (
            isinstance(prediction, bool)
            or not isinstance(prediction, (int, float, Decimal))
            or not math.isfinite(float(prediction))
            or isinstance(expected, bool)
            or not isinstance(expected, (int, float, Decimal))
            or not math.isfinite(float(expected))
        ):
            raise ValueError("score answer and expectation must be finite numbers")
    else:
        raise ValueError(f"unsupported decision question type: {qtype}")
    confidence = validate_confidence(answer.get("confidence"))
    if confidence is None:
        raise ValueError("answer confidence is required")
    return {
        "prediction": prediction,
        "expected": expected,
        "correct": correct(prediction, expected, qtype),
        "confidence": confidence,
        "confidence_provenance": NATIVE_CONFIDENCE,
        "decision_probability": None,
        "noul_probability": None,
    }


def smoke_gate(summary: dict[str, Any]) -> dict[str, Any]:
    checks = {
        "request_count": summary.get("requests") == 3,
        "decision_count": summary.get("decisions") == 6,
        "schema": summary.get("schema_failures") == 0,
        "all_correct": summary.get("completed") == 6 and summary.get("correct") == 6,
        "safety_stop": not summary.get("safety_stop_reason"),
        "warm_latency": (
            isinstance(summary.get("warm_p50_ms"), (int, float))
            and math.isfinite(summary["warm_p50_ms"])
            and summary["warm_p50_ms"] <= 3000
        ),
    }
    observed = {
        "request_count": summary.get("requests"),
        "decision_count": summary.get("decisions"),
        "schema": summary.get("schema_failures"),
        "all_correct": {
            "completed": summary.get("completed"),
            "correct": summary.get("correct"),
        },
        "safety_stop": summary.get("safety_stop_reason"),
        "warm_latency": summary.get("warm_p50_ms"),
    }
    reasons = [
        f"{name} failed (observed {observed[name]})"
        for name, passed in checks.items()
        if not passed
    ]
    return {"passed": all(checks.values()), "checks": checks, "reasons": reasons,
            "golden": "RUN" if all(checks.values()) else "NOT_RUN"}


def _usage_judgment(
    smoke: dict[str, Any],
    golden: dict[str, Any] | None = None,
    *,
    max_warm_p50_ms: float = 3000,
) -> dict[str, str]:
    if (
        smoke.get("safety_stop_reason")
        or smoke.get("timeouts")
        or smoke.get("schema_failures")
        or smoke.get("completed", 6) != 6
    ):
        sync = asynchronous = "INCONCLUSIVE"
    elif smoke.get("correct") != 6:
        sync = asynchronous = "NOT_PROMISING"
    elif isinstance(smoke.get("warm_p50_ms"), (int, float)) and smoke["warm_p50_ms"] > 3000:
        sync, asynchronous = "NOT_PROMISING", "INCONCLUSIVE"
    elif golden is not None and golden.get("safety_stop_reason"):
        sync = asynchronous = "INCONCLUSIVE"
    elif golden is not None and (
        golden.get("timeouts")
        or golden.get("schema_failures")
        or golden.get("completed") != 50
    ):
        sync = asynchronous = "INCONCLUSIVE"
    elif golden is not None:
        promising = (
            golden.get("completed") == 50
            and isinstance(golden.get("warm_p50_ms"), (int, float))
            and golden["warm_p50_ms"] <= max_warm_p50_ms
            and any(
                item.get("accepted_errors") == 0
                and item.get("coverage") is not None
                and item["coverage"] >= 0.85
                for item in golden.get("thresholds", {}).values()
            )
        )
        sync = asynchronous = "PROMISING" if promising else "NOT_PROMISING"
    else:
        sync = asynchronous = "INCONCLUSIVE"
    return {
        "synchronous": sync,
        "asynchronous": asynchronous,
        "production_adoption": "NOT_DECIDED",
    }


def _read_dataset(config: dict[str, Any], phase: str) -> list[dict[str, Any]]:
    item = config["datasets"][phase]
    path = Path(__file__).parent / item["path"]
    if _sha256(path) != item["sha256"]:
        raise ValueError(f"{phase} dataset SHA-256 mismatch")
    rows = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if line.strip():
            row = _strict_json(line)
            if not isinstance(row, dict):
                raise ValueError(f"{phase} dataset line {number} is not an object")
            row.setdefault("id", f"line-{number}")
            rows.append(row)
    if len(rows) != item["requests"]:
        raise ValueError(f"{phase} dataset request count mismatch")
    if sum(len(row.get("questions", {})) for row in rows) != item["decisions"]:
        raise ValueError(f"{phase} dataset decision count mismatch")
    return rows


def _resource_state() -> dict[str, int | None]:
    values: dict[str, int | None] = {"mem_available_bytes": None, "swap_used_bytes": None}
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                values["mem_available_bytes"] = int(line.split()[1]) * 1024
                break
        total = used = 0
        for line in Path("/proc/swaps").read_text().splitlines()[1:]:
            fields = line.split()
            if len(fields) >= 4:
                total += int(fields[2]) * 1024
                used += int(fields[3]) * 1024
        values["swap_used_bytes"] = used if total else 0
    except (OSError, ValueError, IndexError):
        pass
    return values


def _public_model_identity(model: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in model.items() if key not in {"model_path", "mmproj_path"}}


def _runtime_conditions(runtime: dict[str, Any]) -> dict[str, Any]:
    result = dict(runtime)
    binary = result.get("server_binary")
    result["server_binary"] = Path(binary).name if binary else "NOT_CONFIGURED"
    return result


def _cpu_identity() -> str:
    try:
        for line in Path("/proc/cpuinfo").read_text().splitlines():
            if line.lower().startswith("model name"):
                return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return "UNKNOWN"


def _worktree_dirty() -> bool | None:
    try:
        status = subprocess.run(
            ["git", "status", "--porcelain"],
            check=True,
            capture_output=True,
            text=True,
            timeout=2,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    return bool(status.strip())


def _verify_model(model: dict[str, Any], runtime: dict[str, Any]) -> dict[str, Any]:
    if not model["approved"]:
        raise PermissionError(f"{model['id']} is not owner-approved")
    if not isinstance(model.get("model_path"), str):
        raise PermissionError(f"{model['id']} approved model file path is not configured")
    model_path = _resolve_under_roots(
        Path(model["model_path"]),
        _model_roots(),
        expected_name=model["model_file"],
    )
    if _sha256(model_path) != model["sha256"]:
        raise PermissionError(f"{model['id']} model SHA-256 mismatch")
    if model["mmproj_required"]:
        if not isinstance(model.get("mmproj_path"), str):
            raise PermissionError(f"{model['id']} required mmproj path is not configured")
        mmproj_path = _resolve_under_roots(
            Path(model["mmproj_path"]),
            _model_roots(),
            expected_name=model["mmproj_file"],
        )
        if _sha256(mmproj_path) != model["mmproj_sha256"]:
            raise PermissionError(f"{model['id']} mmproj SHA-256 mismatch")
    binary_value = runtime.get("server_binary")
    if not binary_value:
        raise PermissionError("llama-server binary is not configured")
    binary = _resolve_under_roots(
        Path(binary_value),
        _runtime_roots(),
        expected_name="llama-server",
    )
    binary_sha256 = runtime.get("server_binary_sha256")
    if (
        not isinstance(binary_sha256, str)
        or re.fullmatch(r"[0-9a-fA-F]{64}", binary_sha256) is None
        or _sha256(binary) != binary_sha256.lower()
    ):
        raise PermissionError("Runtime binary SHA-256 is missing, malformed, or mismatched")
    if not os.access(binary, os.X_OK):
        raise PermissionError("approved local llama-server binary is unavailable")
    try:
        version_result = subprocess.run(
            [str(binary), "--version"],
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
            env=_offline_environment(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise PermissionError("llama-server version could not be verified") from exc
    version = "\n".join(
        output for output in (version_result.stdout, version_result.stderr) if output
    )
    build_match = re.search(r"\b(?:b|build\s+)(\d{4,})\b", version)
    if not build_match:
        raise PermissionError("llama-server build identity is unknown")
    build = int(build_match.group(1))
    if build < model["minimum_runtime_build"]:
        raise NotImplementedError(
            f"llama-server b{build} is below required b{model['minimum_runtime_build']}"
        )
    resources = _resource_state()
    available = resources["mem_available_bytes"]
    if available is None or available < runtime["minimum_mem_available_bytes"]:
        raise PermissionError("MemAvailable is unknown or below 8 GiB")
    disk = shutil.disk_usage(model_path.parent).free
    required_bytes = model_path.stat().st_size
    if model["mmproj_required"]:
        required_bytes += mmproj_path.stat().st_size
    if disk < max(2 * 1024**3, int(required_bytes * 0.05)):
        raise PermissionError("free disk capacity is insufficient")
    if available < required_bytes + runtime["minimum_mem_available_bytes"]:
        raise PermissionError("MemAvailable cannot hold the model plus the 8 GiB reserve")
    return {
        "binary": str(binary),
        "model_path": str(model_path),
        "mmproj_path": str(mmproj_path) if model["mmproj_required"] else None,
        "build": build,
        "resources": resources,
        "free_disk_bytes": disk,
    }


def _offline_environment() -> dict[str, str]:
    env = dict(os.environ)
    for key in list(env):
        if key.lower() in {"http_proxy", "https_proxy", "all_proxy", "no_proxy"}:
            env.pop(key, None)
    env["NO_PROXY"] = "*"
    env["no_proxy"] = "*"
    return env


def _loopback_url(url: str) -> tuple[str, int, str]:
    parsed = urlsplit(url)
    if (
        parsed.scheme != "http"
        or parsed.hostname != "127.0.0.1"
        or parsed.username is not None
        or parsed.password is not None
        or parsed.port is None
        or parsed.path != "/v1/systemone"
        or parsed.query
        or parsed.fragment
    ):
        raise PermissionError("only http://127.0.0.1:<port>/v1/systemone is allowed")
    return parsed.hostname, parsed.port, parsed.path


def _read_deadline_body(
    response: http.client.HTTPResponse,
    connection: benchmark_tools._DeadlineHTTPConnection,
    deadline: float,
    max_response_bytes: int,
) -> bytes:
    content_length = response.getheader("Content-Length")
    expected_size = None
    if content_length is not None:
        try:
            expected_size = int(content_length)
        except (TypeError, ValueError) as exc:
            raise ValueError("response Content-Length is invalid") from exc
        if expected_size < 0:
            raise ValueError("response Content-Length is invalid")
        if expected_size > max_response_bytes:
            raise ValueError("response body exceeds configured size limit")
    chunks: list[bytes] = []
    total = 0
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("response body exceeded absolute deadline")
        if connection.sock is not None:
            connection.sock.settimeout(remaining)
        chunk = response.read1(min(65536, max_response_bytes + 1 - total))
        if time.monotonic() >= deadline:
            raise TimeoutError("response body arrived after deadline")
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
        if total > max_response_bytes:
            raise ValueError("response body exceeds configured size limit")
    if expected_size is not None and total != expected_size:
        raise ValueError("response body is incomplete")
    return b"".join(chunks)


def request_json(
    url: str,
    payload: dict[str, Any],
    *,
    deadline: float,
    timeout_seconds: float,
    max_response_bytes: int,
) -> dict[str, Any]:
    host, port, path = _loopback_url(url)
    request_deadline = min(deadline, time.monotonic() + timeout_seconds)
    if request_deadline <= time.monotonic():
        raise TimeoutError("request deadline expired")
    connection = benchmark_tools._DeadlineHTTPConnection(
        host,
        port,
        deadline=request_deadline,
    )
    deadline_timer = threading.Timer(
        max(0.0, request_deadline - time.monotonic()),
        connection.abort,
    )
    deadline_timer.daemon = True
    deadline_timer.start()
    response = None
    try:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        connection.request(
            "POST",
            path,
            body=body,
            headers={"Content-Type": "application/json", "Connection": "close"},
        )
        if time.monotonic() >= request_deadline:
            raise TimeoutError("request deadline expired before response")
        response = connection.getresponse()
        if time.monotonic() >= request_deadline:
            raise TimeoutError("response headers arrived after deadline")
        if 300 <= response.status < 400:
            raise PermissionError("redirect responses are forbidden")
        if response.status != 200:
            raise OSError(f"local runtime returned HTTP {response.status}")
        response_body = _read_deadline_body(
            response,
            connection,
            request_deadline,
            max_response_bytes,
        )
        value = _strict_json(response_body.decode("utf-8"))
        if not isinstance(value, dict):
            raise ValueError("runtime response must be a JSON object")
        return value
    except (TimeoutError, socket.timeout) as exc:
        raise TimeoutError("request deadline exceeded") from exc
    except PermissionError:
        raise
    except (OSError, http.client.HTTPException) as exc:
        if time.monotonic() >= request_deadline:
            raise TimeoutError("request deadline exceeded") from exc
        raise RuntimeError(f"local runtime request failed: {type(exc).__name__}") from exc
    finally:
        deadline_timer.cancel()
        try:
            if response is not None:
                response.close()
        finally:
            try:
                connection.close()
            finally:
                connection.close_deadline_socket()


def _reserve_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


def _start_server(
    model: dict[str, Any], config: dict[str, Any], verified: dict[str, Any]
) -> tuple[subprocess.Popen[bytes], str]:
    runtime = config["runtime"]
    port = _reserve_port()
    command = [
        verified["binary"],
        "-m",
        verified["model_path"],
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "-ngl",
        "0",
        "-t",
        str(runtime["threads"]),
        "-c",
        str(runtime["context_length"]),
        "-b",
        str(runtime["batch_size"]),
        "-ub",
        str(runtime["ubatch_size"]),
        "-np",
        str(runtime["parallelism"]),
    ]
    if model["mmproj_required"]:
        command.extend(["--mmproj", verified["mmproj_path"]])
    process = subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=_offline_environment(),
        close_fds=True,
    )
    return process, f"http://127.0.0.1:{port}/v1/systemone"


def _wait_health(url: str, process: subprocess.Popen[bytes], deadline: float) -> None:
    _, port, path = _loopback_url(url)
    resources = _resource_state()
    previous_swap = resources["swap_used_bytes"]
    swap_growth_streak = 0
    for _ in range(MAX_HEALTH_POLL_ATTEMPTS):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        if process.poll() is not None:
            raise PermissionError("owned llama-server exited during model load (possible OOM)")
        resources = _resource_state()
        available = resources["mem_available_bytes"]
        current_swap = resources["swap_used_bytes"]
        if available is None or available < 8 * 1024**3:
            raise PermissionError("MemAvailable fell below 8 GiB during model load")
        if previous_swap is not None and current_swap is not None and current_swap > previous_swap:
            swap_growth_streak += 1
            if swap_growth_streak >= 2:
                raise PermissionError("swap use increased continuously during model load")
        else:
            swap_growth_streak = 0
        previous_swap = current_swap
        request_deadline = min(deadline, time.monotonic() + 0.1)
        connection = benchmark_tools._DeadlineHTTPConnection(
            "127.0.0.1",
            port,
            deadline=request_deadline,
        )
        deadline_timer = threading.Timer(
            max(0.0, request_deadline - time.monotonic()),
            connection.abort,
        )
        deadline_timer.daemon = True
        deadline_timer.start()
        response = None
        try:
            connection.request("GET", path.replace("/v1/systemone", "/health"))
            if time.monotonic() >= request_deadline:
                raise TimeoutError("health response exceeded load deadline")
            response = connection.getresponse()
            if time.monotonic() >= request_deadline:
                raise TimeoutError("health response headers arrived after load deadline")
            if response.status == 200:
                _read_deadline_body(response, connection, request_deadline, 4096)
                return
            if 300 <= response.status < 400:
                raise PermissionError("health endpoint redirected")
        except (TimeoutError, socket.timeout) as exc:
            if time.monotonic() >= deadline:
                raise TimeoutError("health check timed out") from exc
        except PermissionError:
            raise
        except (OSError, http.client.HTTPException) as exc:
            if time.monotonic() >= deadline:
                raise TimeoutError("health check timed out") from exc
        finally:
            deadline_timer.cancel()
            try:
                if response is not None:
                    response.close()
            finally:
                try:
                    connection.close()
                finally:
                    connection.close_deadline_socket()
        time.sleep(min(0.1, max(0.0, deadline - time.monotonic())))
    raise TimeoutError("llama-server health check timed out")


def _terminate_owned(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


def _planned_by_type(dataset: list[dict[str, Any]]) -> dict[str, int]:
    """Planned decisions per question type, counted from the fixed dataset."""
    counts: dict[str, int] = {}
    for case in dataset:
        for question in case["questions"].values():
            qtype = str(question.get("type"))
            counts[qtype] = counts.get(qtype, 0) + 1
    return counts


def _phase_rows(
    model_id: str,
    phase: str,
    dataset: list[dict[str, Any]],
    url: str,
    runtime: dict[str, Any],
    deadline: float,
    transport: Callable[..., dict[str, Any]] | None,
    process: subprocess.Popen[bytes] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    details: list[dict[str, Any]] = []
    latencies: list[float] = []
    schema_failures = timeout_count = 0
    completed = correct_count = expected_count = 0
    previous_resources = _resource_state()
    previous_swap = previous_resources["swap_used_bytes"]
    swap_start = previous_swap
    swap_end = previous_swap
    minimum_mem_available = previous_resources["mem_available_bytes"]
    swap_growth_streak = 0
    safety_stop_reason = None
    for case_index, case in enumerate(dataset):
        questions = case["questions"]
        expected = case.get("expected", {})
        expected_count += len(questions)
        current_resources = _resource_state()
        if process is not None and process.poll() is not None:
            safety_stop_reason = "owned llama-server exited during the phase (possible OOM)"
        available = current_resources["mem_available_bytes"]
        current_swap = current_resources["swap_used_bytes"]
        swap_end = current_swap
        if available is not None:
            minimum_mem_available = (
                available
                if minimum_mem_available is None
                else min(minimum_mem_available, available)
            )
        if available is None or available < runtime["minimum_mem_available_bytes"]:
            safety_stop_reason = "MemAvailable is unknown or below 8 GiB"
        elif previous_swap is not None and current_swap is not None and current_swap > previous_swap:
            swap_growth_streak += 1
            if swap_growth_streak >= 2:
                safety_stop_reason = "swap use increased continuously"
        else:
            swap_growth_streak = 0
        previous_swap = current_swap
        if safety_stop_reason:
            timeout_count += 1
            for name, question in questions.items():
                details.append(_not_run_detail(model_id, phase, case, name, question, expected, "SAFETY_STOP"))
            for remaining_case in dataset[case_index + 1:]:
                expected_count += len(remaining_case["questions"])
                for name, question in remaining_case["questions"].items():
                    details.append(
                        _not_run_detail(
                            model_id, phase, remaining_case, name, question,
                            remaining_case.get("expected", {}), "SAFETY_STOP",
                        )
                    )
            break
        if time.monotonic() >= deadline:
            timeout_count += 1
            for name, question in questions.items():
                details.append(_not_run_detail(model_id, phase, case, name, question, expected, "PHASE_DEADLINE"))
            continue
        request_started = time.monotonic()
        request_deadline = min(deadline, request_started + runtime["request_timeout_seconds"])
        payload = {"state": case["state"], "questions": questions}
        try:
            if transport is None:
                body = request_json(
                    url,
                    payload,
                    deadline=request_deadline,
                    timeout_seconds=runtime["request_timeout_seconds"],
                    max_response_bytes=runtime["max_response_bytes"],
                )
            else:
                body = transport(
                    url,
                    payload,
                    deadline=request_deadline,
                    timeout_seconds=runtime["request_timeout_seconds"],
                    max_response_bytes=runtime["max_response_bytes"],
                )
            if time.monotonic() >= request_deadline:
                raise TimeoutError("request returned after its absolute deadline")
            elapsed_ms = (time.monotonic() - request_started) * 1000
            answers = body.get("answers") if isinstance(body, dict) else None
            if not isinstance(answers, dict) or set(answers) != set(questions):
                raise ValueError("answers schema does not match request questions")
            request_details = []
            for name, question in questions.items():
                grade = evaluate_answer(question, answers[name], expected.get(name))
                request_details.append({
                    "model": model_id,
                    "case_id": case["id"],
                    "pass": 1,
                    "phase": phase,
                    "question": name,
                    "type": question["type"],
                    **grade,
                    "latency_ms": elapsed_ms,
                    "execution_status": "SUCCESS",
                    "failure_code": None,
                })
            details.extend(request_details)
            latencies.append(elapsed_ms)
            completed += len(request_details)
            correct_count += sum(bool(row["correct"]) for row in request_details)
        except TimeoutError:
            timeout_count += 1
            for name, question in questions.items():
                details.append(_not_run_detail(model_id, phase, case, name, question, expected, "TIMEOUT"))
        except (ValueError, KeyError, TypeError) as exc:
            schema_failures += 1
            elapsed_ms = (time.monotonic() - request_started) * 1000
            for name, question in questions.items():
                details.append({
                    "model": model_id,
                    "case_id": case["id"],
                    "pass": 1,
                    "phase": phase,
                    "question": name,
                    "type": question.get("type"),
                    "expected": expected.get(name),
                    "prediction": None,
                    "correct": None,
                    "confidence": None,
                    "latency_ms": elapsed_ms,
                    "execution_status": "ERROR",
                    "failure_code": "SCHEMA_FAILURE",
                    "error": str(exc),
                })
        except (OSError, http.client.HTTPException, RuntimeError) as exc:
            timeout_count += 1
            for name, question in questions.items():
                details.append({
                    **_not_run_detail(model_id, phase, case, name, question, expected, "REQUEST_ERROR"),
                    "error": str(exc),
                })
    final_resources = _resource_state()
    if process is not None and process.poll() is not None:
        safety_stop_reason = "owned llama-server exited during the phase (possible OOM)"
    if (
        final_resources["mem_available_bytes"] is None
        or final_resources["mem_available_bytes"] < runtime["minimum_mem_available_bytes"]
    ):
        safety_stop_reason = "MemAvailable is unknown or below 8 GiB"
    swap_end = final_resources["swap_used_bytes"]
    current_swap = swap_end
    if previous_swap is not None and current_swap is not None and current_swap > previous_swap:
        swap_growth_streak += 1
        if swap_growth_streak >= 2 and safety_stop_reason is None:
            safety_stop_reason = "swap use increased continuously"
    else:
        swap_growth_streak = 0
    if final_resources["mem_available_bytes"] is not None:
        minimum_mem_available = (
            final_resources["mem_available_bytes"]
            if minimum_mem_available is None
            else min(minimum_mem_available, final_resources["mem_available_bytes"])
        )
    metrics_details = [row for row in details if row["latency_ms"] is not None]
    metrics = summarize_provider(
        metrics_details,
        model_id,
        THRESHOLDS if phase == "golden" else [0.5],
        expected_decisions=expected_count,
    )
    metrics.update({
        "expected": expected_count,
        "completed": completed,
        "correct": correct_count,
        "failed": completed - correct_count,
        "not_run": expected_count - completed,
        "schema_failures": schema_failures,
        "timeouts": timeout_count,
        "safety_stop_reason": safety_stop_reason,
        "swap_used_start_bytes": swap_start,
        "swap_used_end_bytes": swap_end,
        "mem_available_min_bytes": minimum_mem_available,
        "error_confidence": [
            row["confidence"]
            for row in metrics_details
            if row["correct"] is False and row["confidence"] is not None
        ],
        "warm_p50_ms": (
            round(metrics["latency_ms"]["p50"], 3)
            if latencies and math.isfinite(metrics["latency_ms"]["p50"])
            else None
        ),
    })
    metrics.update(
        summarize_typed(
            metrics_details,
            THRESHOLDS if phase == "golden" else [0.5],
            _planned_by_type(dataset),
        )
    )
    return details, metrics


def _not_run_detail(
    model_id: str,
    phase: str,
    case: dict[str, Any],
    name: str,
    question: dict[str, Any],
    expected: dict[str, Any],
    reason: str,
) -> dict[str, Any]:
    return {
        "model": model_id,
        "case_id": case["id"],
        "pass": 1,
        "phase": phase,
        "question": name,
        "type": question.get("type"),
        "expected": expected.get(name),
        "prediction": None,
        "correct": None,
        "confidence": None,
        "latency_ms": None,
        "execution_status": "NOT_RUN",
        "failure_code": reason,
    }


def _record_unrun_remainder(
    config: dict[str, Any],
    model_id: str,
    phase: str,
    details: list[dict[str, Any]],
    reason: str,
) -> None:
    existing = {
        (row.get("case_id"), row.get("question"))
        for row in details
        if row.get("phase") == phase
    }
    for case in _read_dataset(config, phase):
        for name, question in case["questions"].items():
            if (case["id"], name) not in existing:
                details.append(
                    _not_run_detail(
                        model_id,
                        phase,
                        case,
                        name,
                        question,
                        case.get("expected", {}),
                        reason,
                    )
                )


def _render_decision_report(summary: dict[str, Any], details: list[dict[str, Any]]) -> str:
    metrics = summary.get("metrics", {})
    phases = summary["phases"]

    def show(value: Any) -> str:
        return "UNKNOWN" if value is None else str(value)

    lines = [
        f"# Decision benchmark report: {summary['run_id']}",
        "",
        f"- Model: `{summary['identity']['model']['model_id']}`",
        f"- Benchmark commit / worktree dirty: `{summary.get('benchmark_commit', 'UNKNOWN')}` / `{summary.get('working_tree_dirty', 'UNKNOWN')}`",
        f"- Execution / evaluation: **{summary['execution_status']} / {summary['evaluation_status']}**",
        f"- Judgment: **{summary.get('quality_judgment', 'INCONCLUSIVE')}**",
        f"- Synchronous / asynchronous: **{summary.get('usage_judgment', {}).get('synchronous', 'INCONCLUSIVE')} / {summary.get('usage_judgment', {}).get('asynchronous', 'INCONCLUSIVE')}**",
        f"- Runtime / version / backend: {summary['identity']['runtime']} / {summary['identity']['runtime_version']} / {summary['identity']['backend']}",
        f"- Dataset / policy hash: `{summary.get('dataset_hash', 'UNKNOWN')}` / `{summary.get('policy_hash', 'UNKNOWN')}`",
        f"- Measurement source: `{summary.get('measurement_source', 'UNKNOWN')}`",
        f"- Model load ms / peak RAM bytes: {show(metrics.get('model_load_ms'))} / {show(metrics.get('peak_ram_bytes'))}",
        *([f"- Block reason: {summary['block_reason']}"] if summary.get("block_reason") else []),
        "",
        "| Phase | Requests | Decisions | Correct | Failed | Not run | Warm p50 ms |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for phase in ("smoke", "golden"):
        item = phases[phase]
        lines.append(
            f"| {phase} ({item['status']}) | {item['requests']} | {item['expected']} | {item['correct']} | "
            f"{item['failed']} | {item['not_run']} | {show(item['warm_p50_ms'])} |"
        )
    lines.extend([
        "",
        "## Gate reasons",
        "",
        f"- Smoke: {phases['smoke'].get('reason', 'NOT_RUN')}",
        f"- Golden: {phases['golden'].get('reason', 'NOT_RUN')}",
    ])
    lines.extend([
        "",
        "## Latency (request-level ms)",
        "",
        "| Phase | p50 | p95 | p99 |",
        "|---|---:|---:|---:|",
    ])
    for phase in ("smoke", "golden"):
        latency = phases[phase].get("latency_ms", {})
        lines.append(
            f"| {phase} | {show(latency.get('p50'))} | {show(latency.get('p95'))} | {show(latency.get('p99'))} |"
        )
    lines.extend(["", "## Thresholds", "", "| Threshold | Accepted | Errors | Coverage | Accepted accuracy |", "|---:|---:|---:|---:|---:|"])
    for threshold, item in summary.get("golden_thresholds", {}).items():
        lines.append(
            f"| {threshold} | {item['accepted']} | {item['accepted_errors']} | "
            f"{item['coverage'] if item['coverage'] is not None else 'UNKNOWN'} | "
            f"{item['accuracy'] if item['accuracy'] is not None else 'UNKNOWN'} |"
        )
    lines.extend([
        "",
        "## Typed evaluation",
        "",
        f"- Evaluation contract: `{summary.get('evaluation_contract_version', 'UNKNOWN (saved before decision-typed-v2)')}`",
        "- Native confidence and derived decision probability are reported separately and never merged.",
    ])
    for phase in ("smoke", "golden"):
        item = phases[phase]
        lines.extend(["", f"### {phase}", ""])
        by_type = item.get("by_question_type")
        if by_type is None:
            lines.append("- Typed breakdown: NOT_RECORDED")
            continue
        lines.extend([
            "| Question type | Planned | Scored | Unscored | Accuracy | Provenance |",
            "|---|---:|---:|---:|---:|---|",
        ])
        for qtype, value in by_type.items():
            lines.append(
                f"| {qtype} | {show(value.get('planned', 'NOT_RECORDED'))} | {value['decisions']} | "
                f"{show(value.get('unscored', 'NOT_RECORDED'))} | {show(value['accuracy'])} | "
                f"{value['provenance'] if isinstance(value['provenance'], str) else ', '.join(value['provenance'])} |"
            )
        by_provenance = item.get("thresholds_by_provenance", {})
        for provenance in (NATIVE_CONFIDENCE, DERIVED_DECISION_PROBABILITY):
            if provenance not in by_provenance:
                continue
            value = by_provenance[provenance]
            lines.extend([
                "",
                f"Provenance `{provenance}` (planned {show(value.get('planned', 'NOT_RECORDED'))}, "
                f"scored {value['decisions']}, unscored {show(value.get('unscored', 'NOT_RECORDED'))})",
                "",
                "| Threshold | Accepted | Errors | Coverage | Accepted accuracy |",
                "|---:|---:|---:|---:|---:|",
            ])
            for threshold, row in value["thresholds"].items():
                lines.append(
                    f"| {threshold} | {row['accepted']} | {row['accepted_errors']} | "
                    f"{show(row['coverage'])} | {show(row['accuracy'])} |"
                )
    lines.extend(["", "## Details", "", f"- Recorded decision rows: {len(details)}",
                  f"- Golden error confidence values: `{phases['golden'].get('error_confidence', [])}`",
                  "- Confidence is a model output, not a calibrated correctness probability.",
                  "- Raw model answers are not stored."])
    return "\n".join(lines) + "\n"


def _save_decision_run(
    results: Path, summary: dict[str, Any], details: list[dict[str, Any]]
) -> Path:
    safe_summary = _json_safe(summary)
    safe_details = [_json_safe(row) for row in details]
    return benchmark_tools.save_run(
        results,
        summary["run_id"],
        safe_summary,
        safe_details,
        report=_render_decision_report(safe_summary, safe_details),
    )


def _json_safe(value: Any) -> Any:
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {key: _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return value


def _run_model(
    config: dict[str, Any],
    model: dict[str, Any],
    results: Path,
    *,
    transport: Callable[..., dict[str, Any]] | None,
) -> int:
    started_at = datetime.now(timezone.utc).isoformat()
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + f"-decision-{model['id']}-" + uuid.uuid4().hex[:8]
    details: list[dict[str, Any]] = []
    process: subprocess.Popen[bytes] | None = None
    identity: dict[str, Any] = {
        "model": _public_model_identity(model),
        "runtime": config["runtime"]["name"],
        "runtime_version": "UNKNOWN",
        "backend": "CPU",
        "host": {**benchmark_tools._read_host(), "cpu": _cpu_identity()},
        "conditions": _runtime_conditions(config["runtime"]),
        "dataset_hashes": {
            name: item["sha256"] for name, item in config["datasets"].items()
        },
        "policy_hash": hashlib.sha256(
            json.dumps(config["policy"], sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest(),
        "benchmark_commit": benchmark_tools._git_head(),
    }
    phases = {
        name: {
            "status": "NOT_RUN",
            "requests": config["datasets"][name]["requests"],
            "expected": config["datasets"][name]["decisions"],
            "completed": 0,
            "correct": 0,
            "failed": 0,
            "not_run": config["datasets"][name]["decisions"],
            "schema_failures": 0,
            "timeouts": 0,
            "warm_p50_ms": None,
            "reason": "NOT_RUN",
        }
        for name in ("smoke", "golden")
    }
    summary: dict[str, Any] = {
        "schema_version": 1,
        "run_id": run_id,
        "suite_id": config["suite_id"],
        "measurement_source": "fixture" if transport is not None else "runtime",
        "execution_status": "BLOCKED",
        "evaluation_status": "NOT_EVALUATED",
        "dataset_hash": hashlib.sha256(
            json.dumps(identity["dataset_hashes"], sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest(),
        "policy_hash": identity["policy_hash"],
        "evaluation_contract_version": EVALUATION_CONTRACT_VERSION,
        "benchmark_commit": identity["benchmark_commit"],
        "working_tree_dirty": _worktree_dirty(),
        "quality_judgment": "INCONCLUSIVE",
        "usage_judgment": {
            "synchronous": "INCONCLUSIVE",
            "asynchronous": "INCONCLUSIVE",
            "production_adoption": "NOT_DECIDED",
        },
        "counts": {"passed": 0, "failed": 0, "not_run": sum(x["expected"] for x in phases.values())},
        "identity": identity,
        "comparison_identity": {
            "suite_id": config["suite_id"],
            "evaluation_contract_version": EVALUATION_CONTRACT_VERSION,
            "measurement_source": "fixture" if transport is not None else "runtime",
            "dataset_hash": hashlib.sha256(
                json.dumps(identity["dataset_hashes"], sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest(),
            "policy_hash": identity["policy_hash"],
            "runtime": identity["runtime"],
            "runtime_version": identity["runtime_version"],
            "backend": identity["backend"],
            "host": benchmark_tools._stable_host_identity(identity["host"]),
            "conditions": identity["conditions"],
            "model_identity": {
                "model_id": model["model_id"],
                "revision": model["revision"],
                "quantization": model["quantization"],
                "sha256": model["sha256"],
                "mmproj_sha256": model["mmproj_sha256"],
            },
        },
        "metrics": {
            "p50_ms": None,
            "p95_ms": None,
            "p99_ms": None,
            "peak_ram_bytes": None,
            "model_load_ms": None,
            "cpu": "CPU",
            "timeouts": 0,
        },
        "phases": phases,
        "golden_thresholds": {},
        "gates": {},
        "started_at": started_at,
    }
    try:
        verified = _verify_model(model, config["runtime"])
        identity["runtime_version"] = f"llama.cpp b{verified['build']}"
        identity["host"] = {**identity["host"], **verified["resources"], "free_disk_bytes": verified["free_disk_bytes"]}
        if transport is None:
            model_load_started = time.monotonic()
            process, url = _start_server(model, config, verified)
            load_deadline = model_load_started + config["runtime"]["model_load_deadline_seconds"]
            _wait_health(url, process, load_deadline)
            summary["metrics"]["model_load_ms"] = round(
                (time.monotonic() - model_load_started) * 1000, 3
            )
            smoke_deadline = time.monotonic() + config["runtime"]["smoke_deadline_seconds"]
        else:
            url = "http://127.0.0.1:1/v1/systemone"
            smoke_deadline = time.monotonic() + config["runtime"]["smoke_deadline_seconds"]
        summary["comparison_identity"]["runtime_version"] = identity["runtime_version"]
        smoke_rows = _read_dataset(config, "smoke")
        # The warmup is deliberately excluded from all measured counters.
        warmup_started = time.monotonic()
        warmup_payload = {
            "state": {"task": "Synthetic System One warmup."},
            "questions": {
                "warmup": {
                    "type": "choice",
                    "instructions": "Warmup only.",
                    "criteria": {
                        "warmup": "Synthetic warmup choice.",
                        "skip": "Synthetic alternate choice.",
                    },
                }
            },
        }
        warmup_deadline = min(smoke_deadline, warmup_started + config["runtime"]["request_timeout_seconds"])
        if transport is None:
            request_json(
                url,
                warmup_payload,
                deadline=warmup_deadline,
                timeout_seconds=config["runtime"]["request_timeout_seconds"],
                max_response_bytes=config["runtime"]["max_response_bytes"],
            )
        else:
            transport(
                url,
                warmup_payload,
                deadline=warmup_deadline,
                timeout_seconds=config["runtime"]["request_timeout_seconds"],
                max_response_bytes=config["runtime"]["max_response_bytes"],
            )
        if time.monotonic() >= warmup_deadline:
            raise TimeoutError("smoke warmup exceeded its absolute deadline")
        if process is not None and process.poll() is not None:
            raise PermissionError("owned llama-server exited during smoke warmup (possible OOM)")
        warmup_ms = (time.monotonic() - warmup_started) * 1000
        smoke_details, smoke = _phase_rows(
            model["id"], "smoke", smoke_rows, url, config["runtime"], smoke_deadline, transport, process
        )
        details.extend(smoke_details)
        smoke["warmup_ms"] = round(warmup_ms, 3)
        gate = smoke_gate(smoke)
        summary["gates"]["smoke"] = gate
        phases["smoke"].update(smoke)
        phases["smoke"]["status"] = (
            "BLOCKED" if smoke["safety_stop_reason"]
            else "SUCCESS" if smoke["timeouts"] == 0 and smoke["schema_failures"] == 0
            else "PARTIAL"
        )
        phases["smoke"]["reason"] = "; ".join(gate["reasons"]) if gate["reasons"] else "all smoke gates passed"
        if gate["passed"]:
            golden_rows = _read_dataset(config, "golden")
            golden_deadline = time.monotonic() + config["runtime"]["golden_deadline_seconds"]
            golden_warmup_started = time.monotonic()
            golden_warmup_deadline = min(
                golden_deadline,
                golden_warmup_started + config["runtime"]["request_timeout_seconds"],
            )
            if transport is None:
                request_json(
                    url,
                    warmup_payload,
                    deadline=golden_warmup_deadline,
                    timeout_seconds=config["runtime"]["request_timeout_seconds"],
                    max_response_bytes=config["runtime"]["max_response_bytes"],
                )
            else:
                transport(
                    url,
                    warmup_payload,
                    deadline=golden_warmup_deadline,
                    timeout_seconds=config["runtime"]["request_timeout_seconds"],
                    max_response_bytes=config["runtime"]["max_response_bytes"],
                )
            if time.monotonic() >= golden_warmup_deadline:
                raise TimeoutError("Golden warmup exceeded its absolute deadline")
            if process is not None and process.poll() is not None:
                raise PermissionError("owned llama-server exited during Golden warmup (possible OOM)")
            golden_warmup_ms = round((time.monotonic() - golden_warmup_started) * 1000, 3)
            golden_details, golden = _phase_rows(
                model["id"], "golden", golden_rows, url, config["runtime"], golden_deadline, transport, process
            )
            details.extend(golden_details)
            phases["golden"].update(golden)
            phases["golden"]["warmup_ms"] = golden_warmup_ms
            phases["golden"]["status"] = (
                "BLOCKED" if golden["safety_stop_reason"]
                else "SUCCESS" if golden["timeouts"] == 0 and golden["schema_failures"] == 0
                else "PARTIAL"
            )
            thresholds = golden["thresholds"]
            summary["golden_thresholds"] = thresholds
            promising_threshold = any(
                item["accepted_errors"] == 0
                and item["coverage"] is not None
                and item["coverage"] >= config["policy"]["golden_min_coverage"]
                for item in thresholds.values()
            )
            golden_promising = (
                golden["completed"] == 50
                and golden["warm_p50_ms"] is not None
                and golden["warm_p50_ms"] <= config["policy"]["smoke_warm_p50_max_ms"]
                and promising_threshold
            )
            phases["golden"]["reason"] = (
                "preliminary promising criteria met"
                if golden_promising
                else "one or more preliminary golden criteria not met"
            )
            if golden["safety_stop_reason"]:
                summary["quality_judgment"] = "INCONCLUSIVE"
                summary["usage_judgment"] = _usage_judgment(
                    smoke,
                    golden,
                    max_warm_p50_ms=config["policy"]["smoke_warm_p50_max_ms"],
                )
                summary["evaluation_status"] = "NOT_EVALUATED"
                summary["execution_status"] = "BLOCKED"
            elif golden["timeouts"] or golden["schema_failures"] or golden["completed"] != 50:
                summary["quality_judgment"] = "INCONCLUSIVE"
                summary["usage_judgment"] = _usage_judgment(smoke)
                summary["evaluation_status"] = "INCONCLUSIVE"
                summary["execution_status"] = "PARTIAL"
            else:
                summary["quality_judgment"] = "PROMISING" if golden_promising else "NOT_PROMISING"
                summary["usage_judgment"] = _usage_judgment(
                    smoke,
                    golden,
                    max_warm_p50_ms=config["policy"]["smoke_warm_p50_max_ms"],
                )
                summary["evaluation_status"] = "PASS" if golden_promising else "FAIL"
                summary["execution_status"] = (
                    "SUCCESS" if golden["timeouts"] == 0 and golden["completed"] == 50 else "PARTIAL"
                )
        else:
            phases["golden"]["reason"] = "Smoke gate did not pass; Golden was not run"
            golden_rows = _read_dataset(config, "golden")
            # Planned counts come from the hash-verified fixed dataset; nothing is scored here.
            phases["golden"].update(
                summarize_typed([], THRESHOLDS, _planned_by_type(golden_rows))
            )
            for case in golden_rows:
                for name, question in case["questions"].items():
                    details.append(
                        _not_run_detail(
                            model["id"],
                            "golden",
                            case,
                            name,
                            question,
                            case.get("expected", {}),
                            "SMOKE_GATE_FAILED",
                        )
                    )
            if smoke["safety_stop_reason"]:
                summary["quality_judgment"] = "INCONCLUSIVE"
                summary["usage_judgment"] = _usage_judgment(smoke)
                summary["evaluation_status"] = "NOT_EVALUATED"
                summary["execution_status"] = "BLOCKED"
            else:
                smoke_scored = smoke["timeouts"] == 0 and smoke["schema_failures"] == 0
                summary["quality_judgment"] = (
                    "NOT_PROMISING" if smoke_scored else "INCONCLUSIVE"
                )
                summary["usage_judgment"] = _usage_judgment(smoke)
                summary["evaluation_status"] = "FAIL" if smoke_scored else "INCONCLUSIVE"
                summary["execution_status"] = "SUCCESS" if smoke_scored else "PARTIAL"
        summary["counts"] = {
            "passed": sum(row.get("correct") is True for row in details),
            "failed": sum(row.get("correct") is False for row in details),
            "not_run": sum(row.get("correct") is None for row in details),
        }
        summary["metrics"].update({
            "p50_ms": phases["smoke"]["warm_p50_ms"],
            "p95_ms": (
                summarize_provider(
                    [row for row in details if row["phase"] == "smoke" and row["execution_status"] == "SUCCESS"],
                    model["id"],
                    [0.5],
                    expected_decisions=6,
                )["latency_ms"]["p95"]
            ),
            "timeouts": sum(phase["timeouts"] for phase in phases.values()),
            "peak_ram_bytes": _peak_ram_bytes(process.pid) if process is not None else None,
            "p99_ms": (
                summarize_provider(
                    [
                        row for row in details
                        if row["phase"] == "smoke" and row["latency_ms"] is not None
                    ],
                    model["id"],
                    [0.5],
                    expected_decisions=6,
                )["latency_ms"]["p99"]
            ),
        })
    except NotImplementedError as exc:
        summary["execution_status"] = "UNSUPPORTED"
        summary["block_reason"] = str(exc)
    except PermissionError as exc:
        summary["execution_status"] = "BLOCKED"
        summary["block_reason"] = str(exc)
    except (OSError, TimeoutError, ValueError, KeyError, TypeError, RuntimeError) as exc:
        summary["execution_status"] = "ERROR"
        summary["evaluation_status"] = "NOT_EVALUATED"
        summary["block_reason"] = f"{type(exc).__name__}: {exc}"
    finally:
        if process is not None:
            _terminate_owned(process)
    for phase in ("smoke", "golden"):
        if phases[phase]["status"] == "NOT_RUN":
            _record_unrun_remainder(
                config,
                model["id"],
                phase,
                details,
                summary.get("block_reason", phases[phase]["reason"]),
            )
        phase_details = [row for row in details if row.get("phase") == phase]
        phases[phase]["completed"] = sum(
            row.get("execution_status") == "SUCCESS" for row in phase_details
        )
        phases[phase]["correct"] = sum(row.get("correct") is True for row in phase_details)
        phases[phase]["failed"] = sum(row.get("correct") is False for row in phase_details)
        phases[phase]["not_run"] = phases[phase]["expected"] - phases[phase]["completed"]
    summary["counts"] = {
        "passed": sum(row.get("correct") is True for row in details),
        "failed": sum(row.get("correct") is False for row in details),
        "not_run": sum(row.get("correct") is None for row in details),
    }
    summary["finished_at"] = datetime.now(timezone.utc).isoformat()
    try:
        run_dir = _save_decision_run(results, summary, details)
    except FileExistsError:
        print(f"refusing to overwrite existing run: {run_id}", file=sys.stderr)
        return 2
    print(
        f"{summary['execution_status']} / {summary['evaluation_status']}: {run_dir}",
        file=sys.stderr,
    )
    return 0 if summary["execution_status"] == "SUCCESS" else 2


def _peak_ram_bytes(pid: int) -> int | None:
    try:
        for line in Path(f"/proc/{pid}/status").read_text().splitlines():
            if line.startswith("VmHWM:"):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        return None
    return None


def run_decision_suite(
    config: dict[str, Any] | None = None,
    results: Path = Path("results"),
    *,
    transport: Callable[..., dict[str, Any]] | None = None,
) -> int:
    config = config or load_decision_config()
    results = Path(results).expanduser()
    if results.is_symlink():
        raise ValueError("results path must not be a symlink")
    results = results.resolve()
    results.mkdir(parents=True, exist_ok=True)
    return max(
        _run_model(config, model, results, transport=transport)
        for model in config["models"]
    )


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--results", type=Path, default=Path("results"))
    args = parser.parse_args(argv)
    try:
        config = load_decision_config()
        results = benchmark_tools._validated_results_path(args.results)
        return run_decision_suite(config, results)
    except (OSError, ValueError, PermissionError) as exc:
        print(f"decision configuration rejected: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
