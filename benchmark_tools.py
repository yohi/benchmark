#!/usr/bin/env python3
"""Small, deterministic, offline-testable runner for the Issue #32 tools suite."""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import math
import os
import platform
import re
import shutil
import socket
import sys
import threading
import time
import urllib.parse
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable


MANIFEST = Path(__file__).with_name("benchmark-tools.json")
RESULTS_ROOT = Path(__file__).resolve().parent / "results"
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
ALLOWED_TOOLS = {"get_ticket", "add"}
MANIFEST_KEYS = {"schema_version", "suite_id", "model", "runtime", "policy", "cases", "output_dir"}
MODEL_KEYS = {"id", "tag", "digest", "quantization"}
RUNTIME_KEYS = {
    "name", "endpoint", "context_length", "temperature", "seed", "threads",
    "max_output_tokens", "api_timeout_seconds", "task_timeout_seconds",
    "max_chat_turns", "suite_timeout_seconds", "parallelism",
}
POLICY_KEYS = {
    "id", "quality_pass_cases", "max_tool_schema_violations",
    "max_unknown_tool_calls", "max_unnecessary_tool_calls",
    "task_target_seconds", "minimum_free_disk_gib", "minimum_mem_available_gib",
}
EXPECTED_POLICY = {
    "id": "issue-32-fixed-v1",
    "quality_pass_cases": 6,
    "max_tool_schema_violations": 0,
    "max_unknown_tool_calls": 0,
    "max_unnecessary_tool_calls": 0,
    "task_target_seconds": 30,
    "minimum_free_disk_gib": 2,
    "minimum_mem_available_gib": 8,
}
APPROVED_CASES_HASH = "sha256:b9b22ca52bdff49ae7262ffa660f848042237b15de1094a862002194d176b055"
CASE_KEYS = {
    "id", "kind", "prompt", "expected", "tool", "arguments", "tool_result",
    "expected_text",
}


def _pairs_no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _reject_constant(value: str) -> None:
    raise ValueError(f"non-finite JSON number: {value}")


def _parse_finite_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"non-finite JSON number: {value}")
    return number


def parse_strict_json(
    text: str,
    *,
    parse_float: Callable[[str], Any] = _parse_finite_float,
) -> Any:
    try:
        return json.loads(
            text,
            object_pairs_hook=_pairs_no_duplicates,
            parse_constant=_reject_constant,
            parse_float=parse_float,
        )
    except (json.JSONDecodeError, TypeError) as exc:
        raise ValueError(f"invalid JSON: {exc}") from exc


def _validated_results_path(path: Path) -> Path:
    root = Path(RESULTS_ROOT)
    candidate = Path(path).expanduser()
    if root.is_symlink():
        raise ValueError("results root must not be a symlink")
    try:
        resolved_root = root.resolve()
        resolved_path = candidate.resolve()
        resolved_path.relative_to(resolved_root)
    except (OSError, ValueError) as exc:
        raise ValueError("results path must remain under the checkout results root") from exc
    return resolved_path


def _validated_run_directory(
    results: Path,
    run_dir: Path,
    *,
    must_exist: bool = True,
) -> Path:
    root = _validated_results_path(results)
    candidate = Path(run_dir)
    if candidate.is_symlink():
        raise ValueError("run directory must not be a symlink")
    try:
        resolved = candidate.resolve(strict=must_exist)
        if resolved.parent != root:
            raise ValueError("run directory must be a direct child of results")
        if must_exist and not resolved.is_dir():
            raise ValueError("run directory is not a directory")
        if not must_exist and resolved.exists() and not resolved.is_dir():
            raise ValueError("run path is not a directory")
    except OSError as exc:
        raise ValueError("run directory could not be validated") from exc
    return resolved


def _validated_run_artifact(
    run_dir: Path,
    name: str,
    *,
    must_exist: bool = True,
) -> Path:
    if name not in {"summary.json", "details.jsonl", "report.md"}:
        raise ValueError("unknown run artifact")
    run = _validated_run_directory(Path(run_dir).parent, run_dir)
    candidate = run / name
    if candidate.is_symlink():
        raise ValueError("run artifact must not be a symlink")
    try:
        resolved = candidate.resolve(strict=must_exist)
    except OSError as exc:
        raise ValueError("run artifact could not be validated") from exc
    try:
        resolved.relative_to(run)
    except ValueError as exc:
        raise ValueError("run artifact must remain inside its run directory") from exc
    if must_exist and not resolved.is_file():
        raise ValueError("run artifact is not a regular file")
    if not must_exist and resolved.exists() and not resolved.is_file():
        raise ValueError("run artifact is not a regular file")
    return resolved


def _canonical_hash(value: Any) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def _normalize_ollama_digest(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("model digest must be a string")
    match = re.fullmatch(r"(?:sha256:)?([0-9a-f]{64})", value, flags=re.IGNORECASE)
    if match is None:
        raise ValueError("model digest must contain exactly 64 hexadecimal characters")
    return "sha256:" + match.group(1).lower()


def _same_json_value(actual: Any, expected: Any) -> bool:
    if type(actual) is not type(expected):
        return False
    if isinstance(expected, dict):
        return actual.keys() == expected.keys() and all(
            _same_json_value(actual[key], expected[key]) for key in expected
        )
    if isinstance(expected, list):
        return len(actual) == len(expected) and all(
            _same_json_value(a, e) for a, e in zip(actual, expected)
        )
    return actual == expected


def load_manifest() -> dict[str, Any]:
    manifest = parse_strict_json(MANIFEST.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or manifest.keys() != MANIFEST_KEYS:
        raise ValueError("manifest has missing or unknown top-level fields")
    if manifest["schema_version"] != 1 or manifest["suite_id"] != "lfm3-structured-tools-v1":
        raise ValueError("unsupported manifest schema or suite identity")
    if not isinstance(manifest["model"], dict) or manifest["model"].keys() != MODEL_KEYS:
        raise ValueError("model identity fields are invalid")
    if manifest["model"]["id"] != "LiquidAI/LFM3-1.7B" or manifest["model"]["tag"] != "lfm3":
        raise ValueError("unapproved model identity")
    if not isinstance(manifest["runtime"], dict) or manifest["runtime"].keys() != RUNTIME_KEYS:
        raise ValueError("runtime fields are missing or unknown")
    if not isinstance(manifest["policy"], dict) or manifest["policy"].keys() != POLICY_KEYS:
        raise ValueError("policy fields are missing or unknown")
    if manifest["policy"] != EXPECTED_POLICY:
        raise ValueError("evaluation policy differs from the fixed Issue #32 policy")
    if manifest["output_dir"] != "results":
        raise ValueError("output directory must remain the repository-local results directory")
    runtime = manifest["runtime"]
    exact_runtime = {
        "context_length": 8192,
        "temperature": 0,
        "seed": 42,
        "max_output_tokens": 512,
        "parallelism": 1,
    }
    if any(type(runtime[key]) is not type(value) or runtime[key] != value for key, value in exact_runtime.items()):
        raise ValueError("runtime settings differ from the approved fixed values")
    if (
        runtime["name"] != "ollama"
        or runtime["endpoint"] != "http://127.0.0.1:11434"
        or type(runtime["max_chat_turns"]) is not int
        or not 1 <= runtime["max_chat_turns"] <= 3
        or type(runtime["api_timeout_seconds"]) is not int
        or not 1 <= runtime["api_timeout_seconds"] <= 120
        or type(runtime["task_timeout_seconds"]) is not int
        or not 1 <= runtime["task_timeout_seconds"] <= 180
        or type(runtime["suite_timeout_seconds"]) is not int
        or not 1 <= runtime["suite_timeout_seconds"] <= 1200
        or not isinstance(runtime["threads"], int)
        or type(runtime["threads"]) is not int
        or runtime["threads"] < 1
    ):
        raise ValueError("runtime settings violate the approved execution contract")
    digest = manifest["model"]["digest"]
    if digest is not None:
        try:
            _normalize_ollama_digest(digest)
        except ValueError as exc:
            raise ValueError("model digest must be null or an Ollama sha256 digest") from exc
    cases = manifest["cases"]
    if not isinstance(cases, list) or any(not isinstance(case, dict) for case in cases) or [case.get("id") for case in cases] != [
        "J01", "J02", "J03", "T01", "T02", "T03"
    ]:
        raise ValueError("suite must contain the fixed six cases in canonical order")
    if _canonical_hash(cases) != APPROVED_CASES_HASH:
        raise ValueError("fixed case prompts or expectations have changed")
    for case in cases:
        if not isinstance(case, dict) or case.keys() - CASE_KEYS:
            raise ValueError("case has unknown fields")
        if case.get("kind") not in {"json", "tool"} or not isinstance(case.get("prompt"), str):
            raise ValueError("case has invalid kind or prompt")
        if case["kind"] == "tool" and case.get("tool") not in {None, *ALLOWED_TOOLS}:
            raise ValueError("case names an unapproved tool")
    return manifest


def evaluate_json_case(case: dict[str, Any], output: str) -> dict[str, Any]:
    try:
        actual = parse_strict_json(output)
        passed = isinstance(actual, dict) and _same_json_value(actual, case["expected"])
        return {"passed": passed, "failure_code": None if passed else "JSON_MISMATCH"}
    except (ValueError, KeyError) as exc:
        return {"passed": False, "failure_code": "INVALID_JSON", "reason": str(exc)}


def evaluate_tool_case(
    case: dict[str, Any], calls: list[dict[str, Any]], final_output: str
) -> dict[str, Any]:
    expected_tool = case.get("tool")
    if not isinstance(calls, list):
        return {"passed": False, "failure_code": "INVALID_TOOL_CALL"}
    if expected_tool is None:
        ok = not calls and final_output.strip() == case.get("expected_text")
        return {
            "passed": ok,
            "failure_code": None if ok else ("UNNECESSARY_TOOL_CALL" if calls else "TEXT_MISMATCH"),
        }
    if len(calls) != 1:
        return {"passed": False, "failure_code": "TOOL_CALL_COUNT"}
    call = calls[0]
    if not isinstance(call, dict) or call.get("name") not in ALLOWED_TOOLS:
        return {"passed": False, "failure_code": "UNKNOWN_TOOL"}
    if call.get("name") != expected_tool:
        return {"passed": False, "failure_code": "WRONG_TOOL"}
    if not _same_json_value(call.get("arguments"), case.get("arguments")):
        return {"passed": False, "failure_code": "TOOL_SCHEMA_VIOLATION"}
    final = evaluate_json_case({"expected": case["expected"]}, final_output)
    if not final["passed"]:
        final["failure_code"] = "TOOL_RESULT_NOT_REFLECTED"
    return final


def mock_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    if name == "get_ticket":
        if set(arguments) != {"id"} or type(arguments["id"]) is not str or arguments["id"] != "T-41":
            raise ValueError("invalid get_ticket arguments")
        return {"id": "T-41", "state": "open"}
    if name == "add":
        if set(arguments) != {"a", "b"} or any(type(arguments[k]) is not int for k in ("a", "b")):
            raise ValueError("invalid add arguments")
        if arguments != {"a": 9, "b": 7}:
            raise ValueError("add arguments do not match this case")
        return {"result": arguments["a"] + arguments["b"]}
    raise ValueError(f"unknown tool: {name}")


class _DeadlineHTTPConnection(http.client.HTTPConnection):
    def __init__(self, host: str, port: int, *, deadline: float):
        self.deadline = deadline
        self._deadline_socket: socket.socket | None = None
        super().__init__(host, port, timeout=self._remaining())

    def _remaining(self) -> float:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Ollama request deadline exceeded")
        return remaining

    def connect(self) -> None:
        self.timeout = self._remaining()
        super().connect()
        self._deadline_socket = self.sock.dup()
        self._set_socket_timeout()

    def send(self, data: Any) -> None:
        self._set_socket_timeout()
        super().send(data)

    def _set_socket_timeout(self) -> None:
        if self.sock is not None:
            self.sock.settimeout(self._remaining())

    def abort(self) -> None:
        deadline_socket = self._deadline_socket
        if deadline_socket is not None:
            try:
                deadline_socket.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def close_deadline_socket(self) -> None:
        if self._deadline_socket is not None:
            self._deadline_socket.close()
            self._deadline_socket = None


class OllamaClient:
    def __init__(self, endpoint: str, timeout: float):
        parsed = urllib.parse.urlparse(endpoint)
        if parsed.scheme != "http" or parsed.hostname != "127.0.0.1" or parsed.port != 11434:
            raise ValueError("Ollama endpoint must be the approved loopback URL")
        self.endpoint = endpoint.rstrip("/")
        self.timeout = timeout
        self.host = parsed.hostname
        self.port = parsed.port

    def request(
        self,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
        deadline: float | None = None,
        on_abort: Callable[[Callable[[], None]], None] | None = None,
    ) -> dict[str, Any]:
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        started = time.monotonic()
        request_deadline = started + (self.timeout if timeout is None else timeout)
        if deadline is not None:
            request_deadline = min(request_deadline, deadline)
        remaining = request_deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Ollama request deadline exceeded")
        connection = _DeadlineHTTPConnection(
            self.host, self.port, deadline=request_deadline
        )
        deadline_timer = threading.Timer(
            max(0.0, request_deadline - time.monotonic()), connection.abort
        )
        deadline_timer.daemon = True
        deadline_timer.start()
        if on_abort is not None:
            on_abort(connection.abort)
        response = None
        try:
            connection.request(
                "GET" if data is None else "POST",
                path,
                body=data,
                headers={"Content-Type": "application/json"},
            )
            remaining = request_deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Ollama request deadline exceeded")
            if connection.sock is not None:
                connection.sock.settimeout(remaining)
            response = connection.getresponse()
            if time.monotonic() > request_deadline:
                raise TimeoutError("Ollama response headers arrived after the deadline")
            if response.status < 200 or response.status >= 300:
                raise RuntimeError(f"Ollama returned HTTP status {response.status}")
            content_length = response.getheader("Content-Length")
            expected_size = None
            if content_length is not None:
                try:
                    expected_size = int(content_length)
                except (TypeError, ValueError) as exc:
                    raise RuntimeError("Ollama returned an invalid Content-Length") from exc
                if expected_size < 0:
                    raise RuntimeError("Ollama returned an invalid Content-Length")
                if expected_size > MAX_RESPONSE_BYTES:
                    raise RuntimeError("Ollama response exceeds the size limit")
            chunks = []
            response_size = 0
            while True:
                remaining = request_deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Ollama request deadline exceeded")
                if connection.sock is not None:
                    connection.sock.settimeout(remaining)
                chunk = response.read1(min(65536, MAX_RESPONSE_BYTES + 1 - response_size))
                if time.monotonic() > request_deadline:
                    raise TimeoutError("Ollama response arrived after the deadline")
                if not chunk:
                    break
                response_size += len(chunk)
                if response_size > MAX_RESPONSE_BYTES:
                    raise RuntimeError("Ollama response exceeds the size limit")
                chunks.append(chunk)
            if expected_size is not None and response_size != expected_size:
                raise RuntimeError("Ollama response is incomplete")
            body = parse_strict_json(b"".join(chunks).decode("utf-8"))
        except (TimeoutError, socket.timeout) as exc:
            raise TimeoutError("Ollama request deadline exceeded") from exc
        except (OSError, http.client.HTTPException) as exc:
            if time.monotonic() >= request_deadline:
                raise TimeoutError("Ollama request deadline exceeded") from exc
            raise RuntimeError(f"Ollama request failed: {exc}") from exc
        except ValueError as exc:
            raise RuntimeError(f"Ollama request failed: {exc}") from exc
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
        if not isinstance(body, dict):
            raise RuntimeError("Ollama returned a non-object response")
        return body

    def verify_identity(
        self, model: dict[str, Any], *, deadline: float | None = None
    ) -> tuple[str, dict[str, Any]]:
        if not model.get("digest"):
            raise PermissionError("approved model digest is not pinned in benchmark-tools.json")
        try:
            approved_digest = _normalize_ollama_digest(model["digest"])
        except ValueError as exc:
            raise PermissionError("approved model digest has an invalid format") from exc
        payload = self.request("/api/tags", deadline=deadline)
        match = next(
            (item for item in payload.get("models", []) if item.get("name") in {model["tag"], model["tag"] + ":latest"}),
            None,
        )
        if not match:
            raise PermissionError(f"approved Ollama model {model['tag']!r} is not installed")
        try:
            installed_digest = _normalize_ollama_digest(match.get("digest"))
        except ValueError as exc:
            raise PermissionError("installed model digest has an invalid format") from exc
        if installed_digest != approved_digest:
            raise PermissionError("installed model digest does not match the approved identity")
        return installed_digest, self.request("/api/version", deadline=deadline)

    def chat(
        self,
        payload: dict[str, Any],
        *,
        timeout: float | None = None,
        deadline: float | None = None,
        on_abort: Callable[[Callable[[], None]], None] | None = None,
    ) -> dict[str, Any]:
        return self.request(
            "/api/chat", payload, timeout=timeout, deadline=deadline, on_abort=on_abort
        )


def _tool_definitions() -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": "get_ticket",
                "description": "Read the fixed local benchmark ticket.",
                "parameters": {
                    "type": "object", "properties": {"id": {"type": "string"}},
                    "required": ["id"], "additionalProperties": False,
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "add",
                "description": "Add two integers locally.",
                "parameters": {
                    "type": "object",
                    "properties": {"a": {"type": "integer"}, "b": {"type": "integer"}},
                    "required": ["a", "b"], "additionalProperties": False,
                },
            },
        },
    ]


def _ollama_case(
    client: OllamaClient,
    manifest: dict[str, Any],
    case: dict[str, Any],
    *,
    suite_deadline: float | None = None,
) -> tuple[str, list[dict[str, Any]], dict[str, Any]]:
    runtime = manifest["runtime"]
    messages = [{"role": "user", "content": case["prompt"]}]
    tool_calls: list[dict[str, Any]] = []
    metrics: dict[str, Any] = {}
    task_start = time.monotonic()
    task_deadline = task_start + runtime["task_timeout_seconds"]
    for turn in range(runtime["max_chat_turns"]):
        deadline = task_deadline
        if suite_deadline is not None:
            deadline = min(deadline, suite_deadline)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("task or suite deadline exceeded")
        payload = {
            "model": manifest["model"]["tag"],
            "messages": messages,
            "stream": False,
            "options": {
                "num_ctx": runtime["context_length"],
                "num_predict": runtime["max_output_tokens"],
                "temperature": runtime["temperature"],
                "seed": runtime["seed"],
                "num_thread": runtime["threads"],
            },
        }
        if case["kind"] == "tool":
            payload["tools"] = _tool_definitions()
        body = client.chat(
            payload,
            timeout=runtime["api_timeout_seconds"],
            deadline=deadline,
        )
        if time.monotonic() > deadline:
            raise TimeoutError("chat response arrived after the task or suite deadline")
        message = body.get("message")
        if not isinstance(message, dict):
            raise RuntimeError("Ollama response missing message object")
        content = message.get("content", "")
        if not isinstance(content, str):
            raise RuntimeError("Ollama message content is not text")
        for key in ("prompt_eval_count", "prompt_eval_duration", "eval_count", "eval_duration", "load_duration"):
            if type(body.get(key)) in {int, float}:
                if key == "load_duration":
                    metrics.setdefault(key, body[key])
                else:
                    metrics[key] = metrics.get(key, 0) + body[key]
        raw_calls = message.get("tool_calls") or []
        if not isinstance(raw_calls, list):
            raise RuntimeError("invalid tool_calls response")
        if not raw_calls:
            return content, tool_calls, metrics
        # Validate every call before executing any tool.
        parsed_calls = []
        for item in raw_calls:
            fn = item.get("function") if isinstance(item, dict) else None
            name = fn.get("name") if isinstance(fn, dict) else None
            arguments = fn.get("arguments") if isinstance(fn, dict) else None
            if name not in ALLOWED_TOOLS or not isinstance(arguments, dict):
                raise ValueError("UNKNOWN_TOOL")
            parsed_calls.append({"name": name, "arguments": arguments})
        if case.get("tool") is None:
            raise ValueError("UNNECESSARY_TOOL_CALL")
        if any(
            call["name"] != case.get("tool")
            or not _same_json_value(call["arguments"], case.get("arguments"))
            for call in parsed_calls
        ):
            raise ValueError("TOOL_SCHEMA_VIOLATION")
        if len(parsed_calls) != 1:
            raise ValueError("TOOL_CALL_COUNT")
        if tool_calls:
            raise ValueError("TOOL_CALL_COUNT")
        tool_calls.extend(parsed_calls)
        messages.append(message)
        for call in parsed_calls:
            result = mock_tool(call["name"], call["arguments"])
            messages.append({
                "role": "tool",
                "tool_name": call["name"],
                "content": json.dumps(result, separators=(",", ":")),
            })
    raise TimeoutError("maximum chat turns exceeded")


def _read_host() -> dict[str, Any]:
    info: dict[str, Any] = {"host": platform.node(), "platform": platform.platform(), "cpu": "UNKNOWN"}
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                info["mem_available_bytes"] = int(line.split()[1]) * 1024
            elif line.startswith("SwapFree:"):
                info["swap_free_bytes"] = int(line.split()[1]) * 1024
    except (OSError, ValueError):
        info["mem_available_bytes"] = None
        info["swap_free_bytes"] = None
    return info


def resource_stop_reason(
    host: dict[str, Any],
    previous_swap_free: int | None,
    current_swap_free: int | None,
    minimum_mem_available_bytes: int,
) -> str | None:
    available = host.get("mem_available_bytes")
    if isinstance(available, int) and available < minimum_mem_available_bytes:
        return "MemAvailable fell below the safety threshold"
    if (
        previous_swap_free is not None
        and current_swap_free is not None
        and current_swap_free < previous_swap_free
    ):
        return "swap use increased continuously"
    return None


def _preflight(
    manifest: dict[str, Any],
    output_root: Path,
    client: OllamaClient,
    *,
    deadline: float | None = None,
) -> dict[str, Any]:
    host = _read_host()
    disk_path = output_root
    while not disk_path.exists():
        disk_path = disk_path.parent
    free_bytes = shutil.disk_usage(disk_path).free
    policy = manifest["policy"]
    if free_bytes < policy["minimum_free_disk_gib"] * 1024**3:
        raise PermissionError("BLOCKED: insufficient free disk space")
    if host.get("mem_available_bytes") is None:
        raise PermissionError("BLOCKED: MemAvailable could not be measured")
    if host["mem_available_bytes"] < policy["minimum_mem_available_gib"] * 1024**3:
        raise PermissionError("BLOCKED: MemAvailable is below the safety threshold")
    digest, version = client.verify_identity(manifest["model"], deadline=deadline)
    host["ollama_version"] = version.get("version", "UNKNOWN")
    return {"host": host, "digest": digest}


def _percentile(values: list[float], p: float) -> float | None:
    if not values:
        return None
    values = sorted(values)
    pos = (len(values) - 1) * p
    lower, upper = math.floor(pos), math.ceil(pos)
    return values[lower] if lower == upper else values[lower] * (upper - pos) + values[upper] * (pos - lower)


def _stable_host_identity(host: Any) -> dict[str, Any]:
    if not isinstance(host, dict):
        return {}
    return {
        key: host[key]
        for key in ("host", "platform", "cpu")
        if key in host and host[key] not in (None, "", "UNKNOWN")
    }


def _identity_has_unknown(value: Any) -> bool:
    if value is None or value == "" or value == "UNKNOWN":
        return True
    if isinstance(value, dict):
        return not value or any(_identity_has_unknown(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return not value or any(_identity_has_unknown(item) for item in value)
    return False


def _retrieval_model_identity_is_complete(value: Any) -> bool:
    if not isinstance(value, dict):
        return False
    common = {"model_id", "runtime", "runtime_version", "backend"}
    runtime = value.get("runtime")
    if not isinstance(runtime, str):
        return False
    runtime_fields = {
        "onnxruntime": {"sha256", "tokenizer_sha256", "threads", "max_length"},
        "transformers": {"sha256", "tokenizer_sha256", "threads", "max_length"},
        "ollama": {
            "tag", "digest", "query_prefix_sha256", "document_prefix_sha256",
            "normalize_embeddings", "expected_dimensions",
        },
    }.get(runtime)
    required = common | runtime_fields if runtime_fields is not None else set()
    return bool(required) and all(
        key in value and not _identity_has_unknown(value[key])
        for key in required
    )


def _run_is_comparable(run: dict[str, Any]) -> bool:
    if run.get("execution_status") != "SUCCESS":
        return False
    counts = run.get("counts")
    if not isinstance(counts, dict):
        return False
    passed, failed = counts.get("passed"), counts.get("failed")
    not_run = counts.get("not_run")
    if any(type(value) is not int for value in (passed, failed, not_run)):
        return False
    decision_suite = run.get("suite_id") == "systemone-decision-v1"
    retrieval_suite = run.get("suite_id") == "nexus-retrieval-v1"
    coding_suite = run.get("suite_id") == "local-coding-reasoning-v1"
    if coding_suite:
        models = run.get("models")
        if (
            run.get("measurement_source") != "runtime"
            or run.get("working_tree_dirty") is not False
            or not_run != 0
            or passed + failed != 12
            or not isinstance(models, dict)
            or any(model.get("execution_status") != "SUCCESS" for model in models.values())
        ):
            return False
    elif retrieval_suite:
        sub_suites = run.get("sub_suites")
        if (
            run.get("measurement_source") != "runtime"
            or not_run != 0
            or not isinstance(sub_suites, dict)
            or set(sub_suites) != {"reranking", "embedding"}
            or any(
                not isinstance(suite, dict)
                or suite.get("execution_status") != "SUCCESS"
                or not isinstance(suite.get("models"), dict)
                or not suite["models"]
                or any(
                    not isinstance(model, dict)
                    or model.get("execution_status") != "SUCCESS"
                    or model.get("completed_cases") != 30
                    or model.get("failed_cases") != 0
                    or model.get("not_run_cases") != 0
                    for model in suite["models"].values()
                )
                for suite in sub_suites.values()
            )
        ):
            return False
    elif decision_suite:
        if (
            passed + failed + not_run != 56
            or not_run != 0
            or run.get("evaluation_status") not in {"PASS", "FAIL"}
            or run.get("working_tree_dirty") is not False
            or run.get("measurement_source") != "runtime"
        ):
            return False
        phases = run.get("phases", {})
        if any(
            phases.get(name, {}).get("status") != "SUCCESS"
            or phases.get(name, {}).get("schema_failures") != 0
            or phases.get(name, {}).get("timeouts") != 0
            for name in ("smoke", "golden")
        ):
            return False
    elif passed + failed != 6 or not_run != 0 or run.get("evaluation_status") not in {"PASS", "FAIL"}:
        return False
    identity = run.get("comparison_identity")
    if not isinstance(identity, dict):
        return False
    if (decision_suite or retrieval_suite or coding_suite) and identity.get("measurement_source") != "runtime":
        return False
    required = ("dataset_hash", "policy_hash", "runtime", "backend", "host", "conditions")
    if any(key not in identity or _identity_has_unknown(identity[key]) for key in required):
        return False
    runtime_version = identity.get("runtime_version")
    if runtime_version is None and not decision_suite:
        runtime_version = run.get("identity", {}).get("ollama_version")
    if runtime_version is None or _identity_has_unknown(runtime_version):
        return False
    model = identity.get("model_identity")
    if retrieval_suite:
        expected_model_ids = {
            f"{suite_name}/{model_id}"
            for suite_name, suite in run["sub_suites"].items()
            for model_id in suite["models"]
        }
        return (
            isinstance(model, dict)
            and set(model) == expected_model_ids
            and all(
                _retrieval_model_identity_is_complete(value)
                for value in model.values()
            )
            and identity["backend"] != "UNKNOWN"
        )
    if coding_suite:
        return (
            identity["backend"] == "CPU"
            and isinstance(model, dict)
            and set(model) == set(run["models"])
            and not _identity_has_unknown(model)
        )
    model_keys = (
        ("model_id", "revision", "quantization", "sha256")
        if decision_suite
        else ("id", "tag", "digest")
    )
    return (
        isinstance(model, dict)
        and all(key in model and not _identity_has_unknown(model[key]) for key in model_keys)
        and (
            not decision_suite
            or model.get("model_id") != "Cloudflare/clef-2"
            or not _identity_has_unknown(model.get("mmproj_sha256"))
        )
        and identity["backend"] != "UNKNOWN"
    )


def summarize(
    details: list[dict[str, Any]],
    *,
    run_id: str,
    started_at: str,
    finished_at: str,
    identity: dict[str, Any],
) -> dict[str, Any]:
    measured = [row for row in details if row.get("execution_status") == "SUCCESS"]
    passed = sum(row.get("passed") is True for row in details)
    failed = sum(row.get("passed") is False for row in details)
    not_run = sum(row.get("passed") is None for row in details)
    if len(details) == 6 and len(measured) == 6 and passed + failed == 6:
        execution = "SUCCESS"
        evaluation = "PASS" if passed == 6 else "FAIL"
    elif len(details) == 6 and len(measured) == 6:
        execution, evaluation = "SUCCESS", "INCONCLUSIVE"
    elif measured:
        execution, evaluation = "PARTIAL", "INCONCLUSIVE"
    else:
        execution, evaluation = "ERROR", "NOT_EVALUATED"
    latencies = [row["elapsed_ms"] for row in measured if isinstance(row.get("elapsed_ms"), (int, float))]
    row_metrics = [row.get("metrics", {}) for row in measured]

    def metric_total(name: str) -> float | int | None:
        values = [item[name] for item in row_metrics if isinstance(item.get(name), (int, float))]
        return sum(values) if values else None

    prompt_seconds = metric_total("prompt_processing_seconds")
    input_tokens = metric_total("input_tokens")
    output_seconds = metric_total("output_processing_seconds")
    output_tokens = metric_total("output_tokens")
    tool_schema_violations = sum(row.get("failure_code") == "TOOL_SCHEMA_VIOLATION" for row in details)
    unknown_tools = sum(row.get("failure_code") == "UNKNOWN_TOOL" for row in details)
    unnecessary_calls = sum(row.get("failure_code") == "UNNECESSARY_TOOL_CALL" for row in details)
    return {
        "schema_version": 1,
        "run_id": run_id,
        "suite_id": "lfm3-structured-tools-v1",
        "benchmark_commit": identity.get("benchmark_commit", "UNKNOWN"),
        "dataset_hash": identity.get("dataset_hash"),
        "policy_hash": identity.get("policy_hash"),
        "execution_status": execution,
        "evaluation_status": evaluation,
        "counts": {"passed": passed, "failed": failed, "not_run": not_run},
        "identity": identity,
        "comparison_identity": {
            "suite_id": identity.get("suite_id", "lfm3-structured-tools-v1"),
            "dataset_hash": identity.get("dataset_hash"),
            "policy_hash": identity.get("policy_hash"),
            "runtime": identity.get("runtime"),
            "runtime_version": identity.get("runtime_version", identity.get("ollama_version")),
            "backend": identity.get("backend"),
            "host": _stable_host_identity(identity.get("host")),
            "conditions": identity.get("conditions"),
            "model_identity": identity.get("model"),
        },
        "gates": {
            "fixed_cases": {
                "actual": passed,
                "threshold": 6,
                "passed": passed == 6 and failed == 0 and not_run == 0,
                "reason": f"{passed} of 6 cases passed; {failed} failed; {not_run} not run",
            },
            "tool_schema_violations": {
                "actual": tool_schema_violations,
                "threshold": 0,
                "passed": tool_schema_violations == 0,
                "reason": f"observed {tool_schema_violations}; threshold 0",
            },
            "unknown_tool_calls": {
                "actual": unknown_tools,
                "threshold": 0,
                "passed": unknown_tools == 0,
                "reason": f"observed {unknown_tools}; threshold 0",
            },
            "unnecessary_tool_calls": {
                "actual": unnecessary_calls,
                "threshold": 0,
                "passed": unnecessary_calls == 0,
                "reason": f"observed {unnecessary_calls}; threshold 0",
            },
            "task_target_seconds": {
                "actual": max(latencies) / 1000 if latencies else None,
                "threshold": 30,
                "passed": bool(latencies) and max(latencies) <= 30000,
                "reason": (
                    "no measured task time"
                    if not latencies
                    else f"max completed task was {max(latencies) / 1000:.3f}s; target 30s"
                ),
            },
        },
        "metrics": {
            "p50_ms": _percentile(latencies, .50),
            "p95_ms": _percentile(latencies, .95),
            "input_tokens_per_second": input_tokens / prompt_seconds if input_tokens and prompt_seconds else None,
            "output_tokens_per_second": output_tokens / output_seconds if output_tokens and output_seconds else None,
            "prompt_processing_seconds": prompt_seconds,
            "model_load_seconds": metric_total("model_load_seconds"),
            "cpu": "UNKNOWN",
            "mem_available_bytes": _read_host().get("mem_available_bytes"),
            "timeouts": sum(row.get("failure_code") == "TIMEOUT" for row in details),
            "tool_call_failures": sum(
                row.get("failure_code") in {"UNKNOWN_TOOL", "TOOL_SCHEMA_VIOLATION", "TOOL_CALL_COUNT", "UNNECESSARY_TOOL_CALL"}
                for row in details
            ),
            "tool_schema_violations": tool_schema_violations,
            "unknown_tool_calls": unknown_tools,
            "unnecessary_tool_calls": unnecessary_calls,
        },
        "started_at": started_at,
        "finished_at": finished_at,
    }


def save_run(
    output_root: Path,
    run_id: str,
    summary: dict[str, Any],
    details: list[dict[str, Any]],
    *,
    report: str | None = None,
) -> Path:
    if not isinstance(run_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", run_id):
        raise ValueError("invalid run ID")
    run_dir = output_root / run_id
    run_dir.mkdir(parents=True, exist_ok=False)
    (run_dir / "summary.json").write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    with (run_dir / "details.jsonl").open("x", encoding="utf-8") as stream:
        for row in details:
            stream.write(json.dumps(row, sort_keys=True, separators=(",", ":")) + "\n")
    (run_dir / "report.md").write_text(
        report if report is not None else render_report(summary, details),
        encoding="utf-8",
    )
    return run_dir


def render_report(summary: dict[str, Any], details: list[dict[str, Any]]) -> str:
    identity = summary.get("identity", {})
    model = identity.get("model", {})
    lines = [
        f"# Benchmark report: {summary['run_id']}", "",
        f"- Execution: **{summary['execution_status']}**",
        f"- Evaluation: **{summary['evaluation_status']}**",
        f"- Cases: {summary['counts']['passed']} passed, {summary['counts']['failed']} failed, {summary['counts']['not_run']} not run",
        f"- Model: {model.get('id', 'UNKNOWN')} / {model.get('tag', 'UNKNOWN')} / {model.get('digest') or 'UNKNOWN'}",
        f"- Runtime / backend: {identity.get('runtime', 'UNKNOWN')} / {identity.get('backend', 'UNKNOWN')}",
        f"- Dataset / policy hash: {summary.get('dataset_hash', 'UNKNOWN')} / {summary.get('policy_hash', 'UNKNOWN')}",
        *([f"- Block reason: {summary['block_reason']}"] if summary.get("block_reason") else []),
        *(
            [
                f"- Warmup failure: {summary['warmup_failure']['code']} "
                f"({summary['warmup_failure']['reason']})"
            ]
            if summary.get("warmup_failure")
            else []
        ),
        "",
        "| Case | Execution | Evaluation | Time (ms) | Failure |",
        "|---|---|---|---:|---|",
    ]
    for row in details:
        lines.append(
            f"| {row['case_id']} | {row['execution_status']} | "
            f"{'PASS' if row.get('passed') is True else 'FAIL' if row.get('passed') is False else 'NOT_EVALUATED'} | "
            f"{row.get('elapsed_ms') if row.get('elapsed_ms') is not None else 'UNKNOWN'} | {row.get('failure_code') or '—'} |"
        )
    lines += [
        "", "## Performance", "",
        f"- p50 / p95 task time: {summary['metrics']['p50_ms']} / {summary['metrics']['p95_ms']} ms",
        f"- input / output tokens per second: {summary['metrics']['input_tokens_per_second']} / {summary['metrics']['output_tokens_per_second']}",
        f"- prompt processing / model load: {summary['metrics']['prompt_processing_seconds']} / {summary['metrics']['model_load_seconds']} seconds",
        f"- CPU: {summary['metrics']['cpu']}; RAM available: {summary['metrics'].get('mem_available_bytes', 'UNKNOWN')} bytes",
        "- TTFT: NOT_MEASURED (non-streaming API)",
    ]
    return "\n".join(lines) + "\n"


def _record_not_run_run(
    output_root: Path,
    manifest: dict[str, Any],
    *,
    run_id: str,
    execution_status: str,
    failure_code: str,
    summary_metadata: dict[str, Any],
    identity: dict[str, Any] | None = None,
) -> Path:
    now = datetime.now(timezone.utc).isoformat()
    details = [
        {
            "case_id": case["id"],
            "execution_status": "NOT_RUN",
            "passed": None,
            "elapsed_ms": None,
            "failure_code": failure_code,
        }
        for case in manifest["cases"]
    ]
    run_identity = identity or {
        "model": manifest["model"],
        "runtime": manifest["runtime"]["name"],
        "backend": "UNKNOWN",
        "runtime_version": "UNKNOWN",
        "host": _read_host(),
        "conditions": {key: manifest["runtime"][key] for key in sorted(manifest["runtime"])},
        "dataset_hash": _manifest_part_hash(manifest, "cases"),
        "policy_hash": _manifest_part_hash(manifest, "policy"),
        "benchmark_commit": _git_head(),
    }
    summary = summarize(
        details,
        run_id=run_id,
        started_at=now,
        finished_at=now,
        identity=run_identity,
    )
    summary["execution_status"] = execution_status
    summary["evaluation_status"] = "NOT_EVALUATED"
    summary.update(summary_metadata)
    return save_run(output_root, run_id, summary, details)


def record_blocked_run(
    output_root: Path,
    manifest: dict[str, Any],
    reason: str,
    *,
    run_id: str | None = None,
) -> Path:
    run_id = run_id or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]
    return _record_not_run_run(
        output_root,
        manifest,
        run_id=run_id,
        execution_status="BLOCKED",
        failure_code="BLOCKED",
        summary_metadata={"block_reason": reason},
    )


def compare_runs(latest: dict[str, Any], baseline: dict[str, Any] | None) -> dict[str, Any]:
    if baseline is None:
        return {"status": "NO_BASELINE", "performance_regression_judged": False}
    latest_identity = latest.get("comparison_identity")
    baseline_identity = baseline.get("comparison_identity")
    left = dict(latest_identity) if isinstance(latest_identity, dict) else {}
    right = dict(baseline_identity) if isinstance(baseline_identity, dict) else {}
    left.setdefault("suite_id", latest.get("suite_id"))
    right.setdefault("suite_id", baseline.get("suite_id"))
    if left.get("runtime_version") is None:
        left["runtime_version"] = latest.get("identity", {}).get("ollama_version")
    if right.get("runtime_version") is None:
        right["runtime_version"] = baseline.get("identity", {}).get("ollama_version")
    keys = (
        "suite_id", "measurement_source", "dataset_hash", "policy_hash", "evaluation_contract_version",
        "runtime", "runtime_version", "backend", "host", "conditions", "model_identity"
    )
    differences = {key: {"latest": left.get(key), "baseline": right.get(key)} for key in keys if left.get(key) != right.get(key)}
    incomplete = [
        run.get("run_id", "UNKNOWN")
        for run in (latest, baseline)
        if not _run_is_comparable(run)
    ]
    latency: dict[str, Any] = {}
    for key in ("p50_ms", "p95_ms"):
        current = latest.get("metrics", {}).get(key)
        previous = baseline.get("metrics", {}).get(key)
        if isinstance(current, (int, float)) and isinstance(previous, (int, float)):
            latency[key] = {
                "latest": current,
                "baseline": previous,
                "delta": current - previous,
                "change_percent": ((current - previous) / previous * 100) if previous else None,
            }
        else:
            latency[key] = {"latest": current, "baseline": previous, "delta": None, "change_percent": None}
    latest_counts = latest.get("counts", {})
    baseline_counts = baseline.get("counts", {})
    quality = {
        "latest_status": latest.get("evaluation_status", "NOT_EVALUATED"),
        "baseline_status": baseline.get("evaluation_status", "NOT_EVALUATED"),
        "passed_cases_delta": (
            latest_counts["passed"] - baseline_counts["passed"]
            if isinstance(latest_counts.get("passed"), int) and isinstance(baseline_counts.get("passed"), int)
            else None
        ),
    }
    comparable = not differences and not incomplete
    return {
        "status": "COMPARABLE" if comparable else "REFERENCE_ONLY",
        "differences": differences,
        "incomplete_or_unknown_runs": incomplete,
        "latency": latency,
        "quality": quality,
        "performance_regression_judged": comparable and any(
            latency[key]["delta"] is not None for key in ("p50_ms", "p95_ms")
        ),
        "latest_run_id": latest.get("run_id"),
        "baseline_run_id": baseline.get("run_id"),
    }


def _load_run(run_dir: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    run_dir = _validated_run_directory(Path(run_dir).parent, run_dir)
    summary_path = _validated_run_artifact(run_dir, "summary.json")
    details_path = _validated_run_artifact(run_dir, "details.jsonl")
    summary = parse_strict_json(summary_path.read_text(encoding="utf-8"))
    details = [
        parse_strict_json(line)
        for line in details_path.read_text(encoding="utf-8").splitlines()
        if line
    ]
    return summary, details


def _latest_run(results: Path) -> Path | None:
    results = _validated_results_path(results)
    candidates = []
    if not results.is_dir():
        return None
    for path in results.iterdir():
        if path.is_symlink():
            raise ValueError("results entries must not be symlinks")
        if path.is_dir():
            run_dir = _validated_run_directory(results, path)
            summary_path = _validated_run_artifact(
                run_dir,
                "summary.json",
                must_exist=False,
            )
            if summary_path.is_file():
                candidates.append(run_dir)
    return max(candidates, key=lambda path: (path / "summary.json").stat().st_mtime_ns) if candidates else None


def _suite_identity(manifest: dict[str, Any], preflight: dict[str, Any]) -> dict[str, Any]:
    model = dict(manifest["model"])
    model["digest"] = preflight.get("digest", model.get("digest"))
    return {
        "model": model,
        "runtime": manifest["runtime"]["name"],
        "backend": "UNKNOWN",
        "ollama_version": preflight["host"].get("ollama_version", "UNKNOWN"),
        "host": preflight["host"],
        "dataset_hash": _manifest_part_hash(manifest, "cases"),
        "policy_hash": _manifest_part_hash(manifest, "policy"),
        "conditions": {key: manifest["runtime"][key] for key in sorted(manifest["runtime"])},
        "benchmark_commit": _git_head(),
    }


def _run_suite(manifest: dict[str, Any], client: OllamaClient, results: Path) -> int:
    started = datetime.now(timezone.utc).isoformat()
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]
    details: list[dict[str, Any]] = []
    suite_start = time.monotonic()
    suite_deadline = suite_start + manifest["runtime"]["suite_timeout_seconds"]
    try:
        preflight = _preflight(manifest, results, client, deadline=suite_deadline)
    except PermissionError as exc:
        try:
            run_dir = record_blocked_run(results, manifest, str(exc), run_id=run_id)
            print(f"BLOCKED: {run_dir}: {exc}", file=sys.stderr)
        except Exception as record_exc:
            print(f"BLOCKED: {exc}; unable to save run: {record_exc}", file=sys.stderr)
        return 2
    except TimeoutError as exc:
        try:
            run_dir = record_blocked_run(
                results, manifest, f"preflight timeout: {exc}", run_id=run_id
            )
            print(f"BLOCKED: {run_dir}: preflight timeout", file=sys.stderr)
        except Exception as record_exc:
            print(f"BLOCKED: preflight timeout: {exc}; unable to save run: {record_exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        try:
            run_dir = record_blocked_run(
                results,
                manifest,
                f"preflight failed: {type(exc).__name__}",
                run_id=run_id,
            )
            print(f"BLOCKED: {run_dir}: preflight failed", file=sys.stderr)
        except Exception as record_exc:
            print(f"BLOCKED: preflight failed: {exc}; unable to save run: {record_exc}", file=sys.stderr)
        return 2
    swap_drop_count = 0
    previous_swap_free = preflight["host"].get("swap_free_bytes")
    safety_stop_reason = None
    warmup_failure: tuple[str, str] | None = None
    try:
        # One warmup request, intentionally excluded from details and all aggregates.
        client.chat({
            "model": manifest["model"]["tag"],
            "messages": [{"role": "user", "content": "Return exactly OK."}],
            "stream": False,
            "options": {
                "num_ctx": manifest["runtime"]["context_length"],
                "num_predict": manifest["runtime"]["max_output_tokens"],
                "temperature": manifest["runtime"]["temperature"],
                "seed": manifest["runtime"]["seed"],
                "num_thread": manifest["runtime"]["threads"],
            },
        }, timeout=manifest["runtime"]["api_timeout_seconds"], deadline=suite_deadline)
        if time.monotonic() > suite_deadline:
            raise TimeoutError("warmup response arrived after the suite deadline")
    except TimeoutError as exc:
        warmup_failure = ("WARMUP_TIMEOUT", str(exc))
    except Exception as exc:
        warmup_failure = ("WARMUP_ERROR", f"{type(exc).__name__}: {exc}")
    if warmup_failure is not None:
        failure_code, reason = warmup_failure
        identity = _suite_identity(manifest, preflight)
        try:
            run_dir = _record_not_run_run(
                results,
                manifest,
                run_id=run_id,
                execution_status="ERROR",
                failure_code=failure_code,
                summary_metadata={
                    "warmup_failure": {"code": failure_code, "reason": reason}
                },
                identity=identity,
            )
            print(f"ERROR: {run_dir}: warmup failed ({failure_code})", file=sys.stderr)
        except Exception as record_exc:
            print(f"ERROR: warmup failed ({failure_code}); unable to save run: {record_exc}", file=sys.stderr)
        return 2
    for case in manifest["cases"]:
        row: dict[str, Any] = {
            "case_id": case["id"], "execution_status": "ERROR", "passed": None,
            "elapsed_ms": None, "failure_code": None,
        }
        start = time.monotonic()
        if time.monotonic() >= suite_deadline:
            row.update({"execution_status": "NOT_RUN", "failure_code": "SUITE_TIMEOUT"})
            details.append(row)
            continue
        try:
            output, calls, raw_metrics = _ollama_case(
                client, manifest, case, suite_deadline=suite_deadline
            )
            grade = (
                evaluate_json_case(case, output)
                if case["kind"] == "json"
                else evaluate_tool_case(case, calls, output)
            )
            row.update({
                "execution_status": "SUCCESS",
                "passed": grade["passed"],
                "failure_code": grade.get("failure_code"),
                "metrics": _normalized_metrics(raw_metrics),
            })
        except TimeoutError as exc:
            row.update({"execution_status": "ERROR", "failure_code": "TIMEOUT", "error": str(exc)})
        except ValueError as exc:
            reason = str(exc)
            row.update({
                "execution_status": "SUCCESS",
                "passed": False,
                "failure_code": reason if reason in {
                    "UNKNOWN_TOOL", "TOOL_SCHEMA_VIOLATION", "TOOL_CALL_COUNT", "UNNECESSARY_TOOL_CALL"
                } else "INVALID_RESPONSE",
            })
        except Exception as exc:
            row.update({"execution_status": "ERROR", "failure_code": "REQUEST_ERROR", "error": type(exc).__name__})
        finally:
            row["elapsed_ms"] = round((time.monotonic() - start) * 1000, 3)
            details.append(row)
        current_host = _read_host()
        current_swap_free = current_host.get("swap_free_bytes")
        reason = resource_stop_reason(
            current_host,
            previous_swap_free,
            current_swap_free,
            manifest["policy"]["minimum_mem_available_gib"] * 1024**3,
        )
        if reason == "swap use increased continuously":
            swap_drop_count += 1
            if swap_drop_count < 2:
                reason = None
        elif current_swap_free is not None:
            swap_drop_count = 0
        previous_swap_free = current_swap_free
        if reason:
            safety_stop_reason = reason
            details.extend(
                {
                    "case_id": remaining_case["id"],
                    "execution_status": "NOT_RUN",
                    "passed": None,
                    "elapsed_ms": None,
                    "failure_code": "SAFETY_STOP",
                }
                for remaining_case in manifest["cases"][len(details):]
            )
            break
    finished = datetime.now(timezone.utc).isoformat()
    identity = _suite_identity(manifest, preflight)
    summary = summarize(details, run_id=run_id, started_at=started, finished_at=finished, identity=identity)
    if safety_stop_reason:
        summary["execution_status"] = "BLOCKED"
        summary["evaluation_status"] = "NOT_EVALUATED"
        summary["block_reason"] = safety_stop_reason
    try:
        run_dir = save_run(results, run_id, summary, details)
    except FileExistsError:
        print("ERROR: run output already exists; refusing overwrite", file=sys.stderr)
        return 2
    print(f"{summary['execution_status']} / {summary['evaluation_status']}: {run_dir}")
    return 0 if summary["execution_status"] == "SUCCESS" else 2


def _normalized_metrics(raw: dict[str, Any]) -> dict[str, Any]:
    def seconds(name: str) -> float | None:
        val = raw.get(name)
        return val / 1_000_000_000 if isinstance(val, (int, float)) else None
    prompt_n, output_n = raw.get("prompt_eval_count"), raw.get("eval_count")
    prompt_s, output_s = seconds("prompt_eval_duration"), seconds("eval_duration")
    return {
        "input_tokens": prompt_n,
        "output_tokens": output_n,
        "prompt_processing_seconds": prompt_s,
        "output_processing_seconds": output_s,
        "model_load_seconds": seconds("load_duration"),
        "input_tokens_per_second": prompt_n / prompt_s if prompt_n and prompt_s else None,
        "output_tokens_per_second": output_n / output_s if output_n and output_s else None,
        "ttft": "NOT_MEASURED",
    }


def _manifest_part_hash(manifest: dict[str, Any], key: str) -> str:
    return _canonical_hash(manifest[key])


def _git_head() -> str:
    try:
        import subprocess
        return subprocess.check_output(
            ["git", "rev-parse", "HEAD"], stderr=subprocess.DEVNULL, text=True, timeout=2
        ).strip()
    except Exception:
        return "UNKNOWN"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command",
        choices=("benchmark", "benchmark-tools", "benchmark-decision", "benchmark-retrieval",
                 "benchmark-coding", "report", "compare", "test"),
    )
    parser.add_argument("--results", type=Path, default=Path("results"))
    parser.add_argument("--baseline", help="baseline run ID for offline compare")
    args = parser.parse_args(argv)
    if args.command == "test":
        import unittest
        suite = unittest.defaultTestLoader.discover("tests")
        return 0 if unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful() else 1
    try:
        args.results = _validated_results_path(args.results)
    except (OSError, ValueError) as exc:
        print(f"results path rejected: {exc}", file=sys.stderr)
        return 2
    if args.command in {
        "benchmark", "benchmark-tools", "benchmark-decision", "benchmark-retrieval", "benchmark-coding"
    }:
        status = 0
        if args.command in {"benchmark", "benchmark-tools"}:
            try:
                manifest = load_manifest()
                runtime = manifest["runtime"]
                client = OllamaClient(runtime["endpoint"], runtime["api_timeout_seconds"])
                status = _run_suite(manifest, client, args.results)
            except Exception as exc:
                print(f"tools suite configuration rejected: {exc}", file=sys.stderr)
                status = 2
            if args.command == "benchmark-tools":
                return status
        if args.command in {"benchmark", "benchmark-decision"}:
            try:
                from decision_benchmark import run_decision_suite

                decision_status = run_decision_suite(results=args.results)
            except Exception as exc:
                print(f"decision suite failed to start: {exc}", file=sys.stderr)
                decision_status = 2
            status = max(status, decision_status)
            if args.command == "benchmark-decision":
                return status
        if args.command in {"benchmark", "benchmark-retrieval"}:
            try:
                from retrieval_benchmark import run_retrieval_suite

                retrieval_summary = run_retrieval_suite(args.results)
                retrieval_status = 0 if retrieval_summary["execution_status"] == "SUCCESS" else 2
            except Exception as exc:
                print(f"retrieval suite failed to start: {exc}", file=sys.stderr)
                retrieval_status = 2
            status = max(status, retrieval_status)
            if args.command == "benchmark-retrieval":
                return status
        try:
            from coding_benchmark import run_coding_suite

            coding_summary = run_coding_suite(args.results)
            coding_status = 0 if coding_summary["execution_status"] == "SUCCESS" else 2
        except Exception as exc:
            print(f"coding suite failed to start: {exc}", file=sys.stderr)
            coding_status = 2
        return max(status, coding_status)
    try:
        latest_dir = _latest_run(args.results)
        if latest_dir is None:
            print("NO_RESULTS")
            return 2
        latest, details = _load_run(latest_dir)
    except (OSError, ValueError) as exc:
        print(f"saved results path rejected: {exc}", file=sys.stderr)
        return 2
    if args.command == "report":
        if latest.get("suite_id") == "systemone-decision-v1":
            from decision_benchmark import _render_decision_report

            report = _render_decision_report(latest, details)
        elif latest.get("suite_id") == "nexus-retrieval-v1":
            from retrieval_benchmark import render_retrieval_report

            report = render_retrieval_report(latest, details)
        elif latest.get("suite_id") == "local-coding-reasoning-v1":
            from coding_benchmark import render_coding_report

            report = render_coding_report(latest, details)
        else:
            report = render_report(latest, details)
        try:
            report_path = _validated_run_artifact(
                latest_dir,
                "report.md",
                must_exist=False,
            )
            report_path.write_text(report, encoding="utf-8")
        except (OSError, ValueError) as exc:
            print(f"report path rejected: {exc}", file=sys.stderr)
            return 2
        print(report, end="")
        return 0
    baseline = None
    if args.baseline:
        if not args.baseline or any(char not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_T" for char in args.baseline):
            print("baseline run ID is invalid", file=sys.stderr)
            return 2
        try:
            path = _validated_run_directory(
                args.results,
                args.results / args.baseline,
                must_exist=False,
            )
            if path.is_dir():
                summary_path = _validated_run_artifact(
                    path,
                    "summary.json",
                    must_exist=False,
                )
                if summary_path.is_file():
                    baseline, _ = _load_run(path)
        except (OSError, ValueError) as exc:
            print(f"baseline path rejected: {exc}", file=sys.stderr)
            return 2
    comparison = compare_runs(latest, baseline)
    if args.baseline and baseline is None:
        comparison = {"status": "NO_BASELINE", "performance_regression_judged": False}
    print(json.dumps(comparison, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
