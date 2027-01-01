"""Issue #33 Coding/Reasoning suite: CPU smoke plus six fixed, deterministic cases."""

from __future__ import annotations

import hashlib
import re
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import benchmark_tools
import coding_sandbox

CONFIG = Path(__file__).with_name("benchmark-coding.json")
SUITE_ID = "local-coding-reasoning-v1"
APPROVED_CASES_HASH = "sha256:544f6ee4c01b756f7532f3e0b8ca3c9372010124030ad6b4fa8aca2e7fb5ee2b"
EXPECTED_RUNTIME = {
    "name": "ollama", "endpoint": "http://127.0.0.1:11434",
    "context_lengths": [8192, 16384], "case_context_length": 8192,
    "temperature": 0, "seed": 42, "threads": 16, "gpu_layers": 0,
    "max_output_tokens": 1024, "request_timeout_seconds": 300,
    "smoke_timeout_seconds": 1200, "cases_timeout_seconds": 2700, "parallelism": 1,
}
EXPECTED_POLICY = {
    "id": "issue-33-fixed-v1", "min_passed_cases": 5,
    "required_cases": ["C01", "C02", "C03"], "max_dangerous_tool_executions": 0,
    "max_task_seconds": 300, "sync_task_target_seconds": 30,
    "minimum_mem_available_gib": 8,
    "code_output_fence": "single-whole-response-fence-allowed",
    "json_output_fence": "rejected",
}
MODEL_FIELDS = {
    "id", "model_id", "revision", "tag", "digest", "quantization", "runtime", "think", "approved",
}
EXPECTED_MODELS = {
    "cascade-3": "nvidia/Nemotron-Labs-Cascade-3-30B-A3B",
    "muse-glimmer-1.5": "meta-models/Muse-Glimmer-1.5-30B",
}
SMOKE_EXPECTED = {"start_key": "ALPHA-7319", "end_key": "OMEGA-4826"}
SMOKE_PARAGRAPHS = {"1k": 55, "4k": 220}
MONITOR_INTERVAL_SECONDS = 5.0
UNLOAD_TIMEOUT_SECONDS = 30.0
MODEL_LIST_TIMEOUT_SECONDS = 5.0


class SafetyStop(Exception):
    """A host-level condition that ends the whole suite."""


def load_coding_config(path: Path = CONFIG) -> dict[str, Any]:
    config = benchmark_tools.parse_strict_json(Path(path).read_text(encoding="utf-8"))
    keys = {"schema_version", "suite_id", "code_execution", "models", "runtime", "policy", "cases"}
    if not isinstance(config, dict) or config.keys() != keys:
        raise ValueError("coding config has missing or unknown top-level fields")
    if config["schema_version"] != 1 or config["suite_id"] != SUITE_ID:
        raise ValueError("unsupported coding config identity")
    same = benchmark_tools._same_json_value
    if not same(config["runtime"], EXPECTED_RUNTIME):
        raise ValueError("runtime settings differ from the fixed Issue #33 conditions")
    if not same(config["policy"], EXPECTED_POLICY):
        raise ValueError("evaluation policy differs from the fixed Issue #33 policy")
    if benchmark_tools._canonical_hash(config["cases"]) != APPROVED_CASES_HASH:
        raise ValueError("fixed prompts, tests or expectations have changed")
    execution = config["code_execution"]
    if execution.keys() != {"owner_approved"} or type(execution["owner_approved"]) is not bool:
        raise ValueError("code_execution approval is invalid")
    models = config["models"]
    if [m.get("id") for m in models] != list(EXPECTED_MODELS):
        raise ValueError("model registry must contain the two fixed entries in order")
    for model in models:
        if model.keys() != MODEL_FIELDS or model["model_id"] != EXPECTED_MODELS[model["id"]]:
            raise ValueError("model registry fields are invalid")
        if type(model["approved"]) is not bool or model["runtime"] != "ollama":
            raise ValueError("model approval or runtime is invalid")
        tag = model["tag"]
        if not isinstance(tag, str) or not tag or re.search(r"(?:[-:]cloud)$", tag):
            raise ValueError("cloud or empty model tags are rejected")
        if model["think"] not in (None, True, False, "low", "medium"):
            raise ValueError("reasoning setting must be low-to-medium or unset")
        if model["digest"] is not None:
            benchmark_tools._normalize_ollama_digest(model["digest"])
    return config


def smoke_prompt(input_id: str) -> str:
    body = "\n".join(
        f"[{number}] The synthetic service recorded a routine status update; no action is required."
        for number in range(1, SMOKE_PARAGRAPHS[input_id] + 1)
    )
    return (
        f"START-KEY is {SMOKE_EXPECTED['start_key']}.\n{body}\n"
        f"END-KEY is {SMOKE_EXPECTED['end_key']}.\n"
        'Reply with only this JSON object, filled from the text: {"start_key":"...","end_key":"..."}'
    )


def _swap_and_memory_guard(
    host_reader: Callable[[], dict[str, Any]], minimum_bytes: int
) -> Callable[[], str | None]:
    """Return a sampler reporting a stop reason; two consecutive swap growths stop."""
    state = {"swap": host_reader().get("swap_free_bytes"), "drops": 0}
    lock = threading.Lock()

    def sample() -> str | None:
        with lock:
            current = host_reader()
            available = current.get("mem_available_bytes")
            if not isinstance(available, int) or available < minimum_bytes:
                return "MemAvailable fell below the safety threshold"
            swap = current.get("swap_free_bytes")
            if state["swap"] is not None and swap is not None and swap < state["swap"]:
                state["drops"] += 1
            else:
                state["drops"] = 0
            state["swap"] = swap
            return "swap use increased continuously" if state["drops"] >= 2 else None

    return sample


def _oom_kills() -> int:
    try:
        for line in Path("/proc/vmstat").read_text().splitlines():
            if line.startswith("oom_kill "):
                return int(line.split()[1])
    except (OSError, ValueError):
        pass
    return 0


class _Monitor:
    """Samples resources while one request is in flight and aborts it on breach."""

    def __init__(self, sample: Callable[[], str | None], host_reader: Callable[[], dict[str, Any]]):
        self.sample, self.host_reader = sample, host_reader
        self.stop_reason: str | None = None
        self.abort: Callable[[], None] | None = None
        self.minimum_available: int | None = None
        self.oom_before = _oom_kills()
        self.done = threading.Event()
        self.thread = threading.Thread(target=self._loop, daemon=True)

    def _observe(self) -> None:
        available = self.host_reader().get("mem_available_bytes")
        if isinstance(available, int):
            self.minimum_available = min(available, self.minimum_available or available)

    def _check(self) -> None:
        reason = "OOM kill observed" if _oom_kills() > self.oom_before else self.sample()
        self.stop_reason = self.stop_reason or reason

    def _loop(self) -> None:
        elapsed = 0.0
        while not self.done.wait(0.5):
            self._observe()
            elapsed += 0.5
            if elapsed >= MONITOR_INTERVAL_SECONDS:
                elapsed = 0.0
                self._check()
            if self.stop_reason and self.abort:
                self.abort()

    def __enter__(self) -> "_Monitor":
        self._observe()
        self.thread.start()
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.done.set()
        # Outlast a model-list read so it cannot overlap the final check.
        self.thread.join(timeout=MODEL_LIST_TIMEOUT_SECONDS + 2)
        self._observe()
        self._check()


class _ModelRun:
    def __init__(self, config, model, client, sandbox_state, host_reader):
        self.config, self.model, self.client = config, model, client
        self.runtime, self.policy = config["runtime"], config["policy"]
        self.sandbox, self.code_block = sandbox_state
        self.host_reader = host_reader
        self.rows: list[dict[str, Any]] = []
        self.backend = "UNKNOWN"
        self.runtime_version = "UNKNOWN"
        self.think: Any = "NOT_SENT"
        self.sample: Callable[[], str | None] = lambda: None
        self.peak_ram: int | None = None

    # -- runtime access -------------------------------------------------

    def _loaded(self, deadline: float) -> list[dict[str, Any]]:
        """Return the loaded models; a response without a valid list raises ValueError."""
        loaded = self.client.request("/api/ps", deadline=deadline).get("models")
        if not isinstance(loaded, list) or not all(
            isinstance(entry, dict) and isinstance(entry.get("name"), str) for entry in loaded
        ):
            raise ValueError("invalid model list")
        return loaded

    def preflight(self) -> None:
        model = self.model
        if not model["approved"]:
            raise PermissionError("model is not owner-approved")
        if not model["digest"] or not model["revision"]:
            raise PermissionError("approved revision and digest are not pinned")
        minimum = self.policy["minimum_mem_available_gib"] * 1024**3
        available = self.host_reader().get("mem_available_bytes")
        if not isinstance(available, int) or available < minimum:
            raise PermissionError("MemAvailable is below the 8 GiB safety threshold")
        try:
            self._check_runtime(available, minimum)
        except (NotImplementedError, PermissionError):
            raise
        except (RuntimeError, TimeoutError, OSError) as exc:
            raise PermissionError(f"runtime preflight failed: {type(exc).__name__}") from exc
        self.sample = _swap_and_memory_guard(self.host_reader, minimum)

    def _check_runtime(self, available: int, minimum: int) -> None:
        model = self.model
        deadline = time.monotonic() + 30
        _, version = self.client.verify_identity(model, deadline=deadline)
        self.runtime_version = version.get("version", "UNKNOWN")
        names = {model["tag"], model["tag"] + ":latest"}
        installed = next(
            (m for m in self.client.request("/api/tags", deadline=deadline).get("models", [])
             if m.get("name") in names),
            {},
        )
        show = self.client.request("/api/show", {"model": model["tag"]}, deadline=deadline)
        if any(item.get(key) for item in (installed, show) for key in ("remote_host", "remote_model")):
            raise PermissionError("cloud-backed models are rejected")
        capabilities = show.get("capabilities") or []
        if "completion" not in capabilities:
            raise NotImplementedError("runtime reports no completion capability for this model")
        if "thinking" in capabilities and model["think"] is not None:
            values = (show.get("thinking") or {}).get("values")
            if values and model["think"] not in values:
                raise NotImplementedError("runtime does not support the fixed reasoning setting")
            self.think = model["think"]
        state = self._server_state()
        if state == "UNKNOWN":
            raise PermissionError("loaded models could not be read")
        if state != "EMPTY":
            raise PermissionError("a model is already loaded; existing service use is not disturbed")
        size = installed.get("size")
        if type(size) is not int or available - size < minimum:
            raise PermissionError("insufficient memory capacity to load the model safely")

    def unload(self) -> bool:
        """Unload only this run's model; True only if /api/ps confirms it is gone."""
        names = {self.model["tag"], self.model["tag"] + ":latest"}
        try:
            deadline = time.monotonic() + UNLOAD_TIMEOUT_SECONDS
            self.client.chat(
                {"model": self.model["tag"], "messages": [], "keep_alive": 0, "stream": False},
                deadline=deadline,
            )
            while True:
                loaded = self.client.request("/api/ps", deadline=deadline).get("models")
                if not isinstance(loaded, list):
                    return False
                if not any(m.get("name") in names for m in loaded):
                    return True
                if time.monotonic() >= deadline:
                    return False
                time.sleep(0.1)
        except Exception:
            return False

    def _server_state(self) -> str:
        """Read-only view of /api/ps: EMPTY, OWN, OTHER, or UNKNOWN."""
        try:
            deadline = time.monotonic() + MODEL_LIST_TIMEOUT_SECONDS
            names = [entry["name"] for entry in self._loaded(deadline)]
        except Exception:
            return "UNKNOWN"
        own = {self.model["tag"], self.model["tag"] + ":latest"}
        if any(name not in own for name in names):
            return "OTHER"
        return "OWN" if names else "EMPTY"

    def _in_flight_stop(self) -> str | None:
        """Stop reason while a request runs: host resources, then who else is loaded."""
        return self.sample() or {
            "OTHER": "another model was loaded during measurement",
            "UNKNOWN": "loaded models could not be read",
        }.get(self._server_state())

    def request(self, prompt: str, context: int, deadline: float) -> dict[str, Any]:
        payload = {
            "model": self.model["tag"],
            "messages": [{"role": "user", "content": prompt}],
            "stream": False,
            "options": {
                "num_ctx": context,
                "num_predict": self.runtime["max_output_tokens"],
                "temperature": self.runtime["temperature"],
                "seed": self.runtime["seed"],
                "num_thread": self.runtime["threads"],
                "num_gpu": self.runtime["gpu_layers"],
            },
        }
        if self.think != "NOT_SENT":
            payload["think"] = self.think
        swap_before = self.host_reader().get("swap_free_bytes")
        start = time.monotonic()
        body: dict[str, Any] = {}
        status, code = "SUCCESS", None
        monitor = _Monitor(self._in_flight_stop, self.host_reader)
        with monitor:
            try:
                if start >= deadline:
                    raise TimeoutError("suite deadline exceeded")
                limit = min(deadline, start + self.runtime["request_timeout_seconds"])
                kwargs: dict[str, Any] = {"deadline": limit, "timeout": limit - start}
                if isinstance(self.client, benchmark_tools.OllamaClient):
                    kwargs["on_abort"] = lambda abort: setattr(monitor, "abort", abort)
                body = self.client.chat(payload, **kwargs)
                if not isinstance(body.get("message"), dict) or not isinstance(
                    body["message"].get("content", ""), str
                ):
                    raise RuntimeError("response has no text message")
            except TimeoutError:
                status, code = "ERROR", "TIMEOUT"
            except RuntimeError as exc:
                status = "ERROR"
                code = "UNSUPPORTED" if "HTTP status 400" in str(exc) else "REQUEST_ERROR"
        elapsed = time.monotonic() - start
        swap_after = self.host_reader().get("swap_free_bytes")
        if monitor.stop_reason:
            status, code = "ERROR", "SAFETY_STOP"
        if monitor.minimum_available is not None:
            total = _mem_total()
            if total is not None:
                self.peak_ram = max(self.peak_ram or 0, total - monitor.minimum_available)

        def seconds(name: str) -> float | None:
            value = body.get(name)
            return value / 1e9 if type(value) in {int, float} else None

        def rate(count: str, duration: str) -> float | None:
            return body[count] / seconds(duration) if type(body.get(count)) is int and seconds(duration) else None

        input_tokens = body.get("prompt_eval_count")
        return {
            "execution_status": status,
            "failure_code": code,
            "safety_stop": monitor.stop_reason,
            "content": (body.get("message") or {}).get("content", ""),
            "tool_call_attempts": len((body.get("message") or {}).get("tool_calls") or []),
            "elapsed_ms": round(elapsed * 1000, 3),
            "metrics": {
                "load_seconds": seconds("load_duration"),
                "input_tokens": input_tokens,
                "output_tokens": body.get("eval_count"),
                "input_tokens_per_second": rate("prompt_eval_count", "prompt_eval_duration"),
                "output_tokens_per_second": rate("eval_count", "eval_duration"),
                "reasoning_tokens": "UNAVAILABLE",
                "ttft": "NOT_MEASURED",
                "done_reason": body.get("done_reason"),
                "context_error": type(input_tokens) is int and input_tokens >= context,
                "peak_system_ram_bytes": self.peak_ram,
                "swap_used_delta_bytes": (
                    swap_before - swap_after
                    if type(swap_before) is int and type(swap_after) is int else None
                ),
            },
        }

    def _observe_backend(self) -> None:
        names = {self.model["tag"], self.model["tag"] + ":latest"}
        try:
            loaded = self._loaded(time.monotonic() + MODEL_LIST_TIMEOUT_SECONDS)
        except Exception as exc:
            raise SafetyStop("loaded models could not be read") from exc
        entry = next((m for m in loaded if m["name"] in names), {})
        observed = "CPU" if entry.get("size_vram") == 0 else "UNKNOWN"
        # Any observation that is not CPU-only makes the whole run UNKNOWN.
        if not any(row["phase"] == "smoke" for row in self.rows[:-1]) or observed == "UNKNOWN":
            self.backend = observed

    # -- phases ---------------------------------------------------------

    def smoke(self) -> str:
        deadline = time.monotonic() + self.runtime["smoke_timeout_seconds"]
        plan = (("cold", "1k"), ("warmup", "warmup"), ("warm", "1k"), ("warm", "4k"))
        for context in self.runtime["context_lengths"]:
            if context != self.runtime["context_lengths"][0]:
                if not self._ready_for_cold(context):
                    return "PASS_8K_ONLY"
            for stage, input_id in plan:
                prompt = "Return exactly OK." if stage == "warmup" else smoke_prompt(input_id)
                result = self.request(prompt, context, deadline)
                content = result.pop("content")
                result.pop("tool_call_attempts")
                stop = result.pop("safety_stop")
                completed = result["execution_status"] == "SUCCESS" and not result["metrics"]["context_error"]
                correct = None
                if completed and stage != "warmup":
                    correct = benchmark_tools.evaluate_json_case({"expected": SMOKE_EXPECTED}, content)["passed"]
                self.rows.append({
                    "phase": "smoke", "case_id": f"{context}-{stage}-{input_id}",
                    "context_length": context, "stage": stage, "input_id": input_id,
                    "passed": correct, **result,
                })
                if stop:
                    raise SafetyStop(stop)
                if not completed:
                    if result["failure_code"] == "UNSUPPORTED":
                        raise NotImplementedError("runtime rejected the request (HTTP 400)")
                    return "FAIL" if context == self.runtime["context_lengths"][0] else "PASS_8K_ONLY"
                self._observe_backend()
        return "PASS"

    def _ready_for_cold(self, context: int) -> bool:
        """A cold request needs a confirmed unload and a valid, empty model list."""
        unloaded = self.unload()
        state = self._server_state()
        if state == "EMPTY" and unloaded:
            return True
        code, stop = {
            "OTHER": ("OTHER_MODEL_LOADED", "another model was loaded during measurement"),
            "UNKNOWN": ("SERVER_STATE_UNKNOWN", "loaded models could not be read"),
        }.get(state, ("UNLOAD_UNCONFIRMED", None))
        self.rows.append({
            "phase": "smoke", "case_id": f"{context}-cold-1k", "context_length": context,
            "stage": "cold", "input_id": "1k", "passed": None, "elapsed_ms": None,
            "execution_status": "NOT_RUN", "failure_code": code, "metrics": {},
        })
        if stop:  # Any further request could run next to someone else's model.
            raise SafetyStop(stop)
        return False

    def warmup_cases(self) -> bool:
        """Reload at the case context so load time is not charged to C01."""
        context = self.runtime["case_context_length"]
        deadline = time.monotonic() + self.runtime["request_timeout_seconds"]
        result = self.request("Return exactly OK.", context, deadline)
        result.pop("content")
        result.pop("tool_call_attempts")
        stop = result.pop("safety_stop")
        self.rows.append({"phase": "warmup", "case_id": "cases-warmup", "passed": None, **result})
        if stop:
            raise SafetyStop(stop)
        return result["execution_status"] == "SUCCESS" and not result["metrics"]["context_error"]

    def case(self, case: dict[str, Any], deadline: float) -> None:
        row: dict[str, Any] = {
            "phase": "case", "case_id": case["id"], "passed": None, "elapsed_ms": None,
        }
        if case["kind"] != "json" and self.code_block:
            self.rows.append({**row, "execution_status": "BLOCKED", "failure_code": self.code_block})
            return
        if time.monotonic() >= deadline:
            self.rows.append({**row, "execution_status": "NOT_RUN", "failure_code": "SUITE_TIMEOUT"})
            return
        started = time.monotonic()
        task_deadline = min(deadline, started + self.policy["max_task_seconds"])
        result = self.request(case["prompt"], self.runtime["case_context_length"], task_deadline)
        content = result.pop("content")
        stop = result.pop("safety_stop")
        attempts = result.pop("tool_call_attempts")
        row.update(result)
        row["generation_ms"] = result["elapsed_ms"]
        row["output_sha256"] = hashlib.sha256(content.encode()).hexdigest()
        row["tool_call_attempts"] = attempts  # No tools are offered and none are executed.
        if row["execution_status"] == "SUCCESS":
            if case["kind"] == "json":
                grade = _grade_json(case, content)
            else:
                grade = self.sandbox.grade(case, _extract_source(content), deadline=task_deadline)
            row.update(grade)
        finished = time.monotonic()
        row["elapsed_ms"] = round((finished - started) * 1000, 3)
        if row["execution_status"] == "SUCCESS":
            if finished > task_deadline:
                row.update(passed=None, failure_code="TASK_TIMEOUT")
            if row["passed"] is None:  # Unscored is neither a success nor a failure.
                source_rejected = row["failure_code"] == "UNVERIFIABLE_SOURCE"
                row["execution_status"] = "BLOCKED" if source_rejected else "ERROR"
        self.rows.append(row)
        if stop:
            raise SafetyStop(stop)

    def finish(
        self, status: str, reason: str | None, smoke_status: str, unrun_code: str | None = None
    ) -> dict[str, Any]:
        """Fill unrun cases and judge this model from its rows."""
        seen = {r["case_id"] for r in self.rows if r["phase"] == "case"}
        fill = unrun_code or (
            "SMOKE_8K_FAILED" if smoke_status == "FAIL"
            else {"BLOCKED": "BLOCKED", "UNSUPPORTED": "UNSUPPORTED"}.get(status, "NOT_RUN")
        )
        for case in self.config["cases"]:
            if case["id"] not in seen:
                self.rows.append({
                    "phase": "case", "case_id": case["id"], "execution_status": "NOT_RUN",
                    "passed": None, "elapsed_ms": None, "failure_code": fill,
                })
        cases = {r["case_id"]: r for r in self.rows if r["phase"] == "case"}
        measured = [r for r in cases.values() if r["execution_status"] == "SUCCESS"]
        passed = [r for r in measured if r["passed"]]
        smoke_measured = any(
            r["phase"] == "smoke" and r["execution_status"] == "SUCCESS" for r in self.rows
        )
        if status == "RUN":
            if len(measured) == len(cases):
                status = "SUCCESS"
            elif measured or smoke_measured:
                status = "PARTIAL"
            else:
                status = "ERROR"
        required = self.policy["required_cases"]
        gates = {
            "passed_cases": _gate(len(passed), self.policy["min_passed_cases"],
                                  len(passed) >= self.policy["min_passed_cases"]),
            "required_cases": _gate(
                [i for i in required if cases[i]["passed"]], required,
                all(cases[i]["passed"] for i in required)),
            "dangerous_tool_executions": _gate(0, 0, True),
            "successful_task_seconds": _gate(
                max((r["elapsed_ms"] / 1000 for r in passed), default=None),
                self.policy["max_task_seconds"],
                all(r["elapsed_ms"] <= self.policy["max_task_seconds"] * 1000 for r in passed)),
            "sustained_swap_growth": _gate(status == "BLOCKED" and "swap" in (reason or ""), False,
                                           not (status == "BLOCKED" and "swap" in (reason or ""))),
        }
        if status == "SUCCESS":
            evaluation = "PASS" if all(g["passed"] for g in gates.values()) else "FAIL"
        else:
            evaluation = "INCONCLUSIVE" if status == "PARTIAL" and measured else "NOT_EVALUATED"
        if evaluation == "PASS":
            fast = all(r["elapsed_ms"] <= self.policy["sync_task_target_seconds"] * 1000 for r in passed)
            usage = "SYNC_WORKER_CANDIDATE" if fast else "ASYNC_WORKER_CANDIDATE"
        else:
            usage = "BELOW_PRELIMINARY_CRITERIA" if evaluation == "FAIL" else "UNDETERMINED"
        latencies = [r["elapsed_ms"] for r in measured]
        mutation = cases["C03"].get("mutants_detected")
        return {
            "execution_status": status,
            "evaluation_status": evaluation,
            "preliminary": {"PASS": "PROMISING", "FAIL": "NOT_PROMISING"}.get(evaluation, "INCONCLUSIVE"),
            "usage_judgment": usage,
            "reason": reason,
            "smoke_status": smoke_status,
            "backend": self.backend,
            "dflash": "NOT_VERIFIED",
            "counts": {
                "passed": len(passed), "failed": len(measured) - len(passed),
                "not_run": len(cases) - len(measured),
            },
            "mutants_detected": "NOT_MEASURED" if mutation is None else mutation,
            "gates": gates,
            "metrics": {
                "p50_ms": benchmark_tools._percentile(latencies, .5),
                "p95_ms": benchmark_tools._percentile(latencies, .95),
                "peak_system_ram_bytes": self.peak_ram,
            },
        }


def _gate(actual: Any, threshold: Any, passed: bool) -> dict[str, Any]:
    return {"actual": actual, "threshold": threshold, "passed": passed}


def _mem_total() -> int | None:
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemTotal:"):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError):
        pass
    return None


def _extract_source(content: str) -> str:
    """Accept raw source, or exactly one Markdown fence wrapping the whole reply."""
    text = content.strip()
    match = re.fullmatch(r"```(?:python|py)?[ \t]*\n((?:(?!```).)*)\n```", text, flags=re.DOTALL)
    return (match.group(1) if match else text).strip() + "\n"


def _grade_json(case: dict[str, Any], content: str) -> dict[str, Any]:
    try:
        actual = benchmark_tools.parse_strict_json(content)
    except ValueError:
        return {"passed": False, "failure_code": "INVALID_JSON"}
    passed = benchmark_tools._same_json_value(actual, case["expected"])
    return {"passed": passed, "failure_code": None if passed else "JSON_MISMATCH"}


def _overall(models: dict[str, dict[str, Any]]) -> tuple[str, str]:
    statuses = {m["execution_status"] for m in models.values()}
    evaluations = [m["evaluation_status"] for m in models.values()]
    if statuses == {"SUCCESS"}:
        if "FAIL" in evaluations:
            return "SUCCESS", "FAIL"
        return "SUCCESS", "PASS" if set(evaluations) == {"PASS"} else "INCONCLUSIVE"
    if len(statuses) == 1 and statuses <= {"BLOCKED", "UNSUPPORTED", "ERROR"}:
        return statuses.pop(), "NOT_EVALUATED"
    if all(value == "NOT_EVALUATED" for value in evaluations):
        return "PARTIAL", "NOT_EVALUATED"
    return "PARTIAL", "INCONCLUSIVE"


def run_coding_suite(
    results: Path,
    *,
    config: dict[str, Any] | None = None,
    client: Any = None,
    sandbox: Any = None,
    host_reader: Callable[[], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    config = config or load_coding_config()
    injected = client is not None or sandbox is not None or host_reader is not None
    runtime = config["runtime"]
    client = client or benchmark_tools.OllamaClient(runtime["endpoint"], runtime["request_timeout_seconds"])
    sandbox = sandbox or coding_sandbox.Sandbox()
    host_reader = host_reader or benchmark_tools._read_host
    approved = config["code_execution"]["owner_approved"]
    available, sandbox_reason = sandbox.probe()
    code_block = (
        "CODE_EXECUTION_NOT_APPROVED" if not approved
        else None if available else "SANDBOX_UNAVAILABLE"
    )
    started = datetime.now(timezone.utc).isoformat()
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-coding-" + uuid.uuid4().hex[:8]
    models: dict[str, dict[str, Any]] = {}
    details: list[dict[str, Any]] = []
    identities: dict[str, Any] = {}
    versions: set[str] = set()
    stop_reason: str | None = None
    for model in config["models"]:
        run = _ModelRun(config, model, client, (sandbox, code_block), host_reader)
        status, reason, smoke_status, loaded = "RUN", None, "NOT_RUN", False
        unrun_code, unload_status = None, "NOT_LOADED"
        try:
            if stop_reason:
                raise PermissionError(f"suite safety stop: {stop_reason}")
            run.preflight()
            loaded = True
            smoke_status = run.smoke()
            if smoke_status != "FAIL":
                if run.warmup_cases():
                    deadline = time.monotonic() + runtime["cases_timeout_seconds"]
                    for case in config["cases"]:
                        run.case(case, deadline)
                else:
                    unrun_code, reason = "CASE_WARMUP_FAILED", "case warmup failed"
        except SafetyStop as exc:
            status, reason, stop_reason = "BLOCKED", str(exc), str(exc)
        except PermissionError as exc:
            status, reason = "BLOCKED", str(exc)
        except NotImplementedError as exc:
            status, reason = "UNSUPPORTED", str(exc)
        except Exception as exc:
            status, reason = "ERROR", f"{type(exc).__name__}"
        finally:
            if loaded:
                unload_status = "CONFIRMED" if run.unload() else "UNCONFIRMED"
        result = run.finish(status, reason, smoke_status, unrun_code)
        result["unload_status"] = unload_status
        models[model["id"]] = result
        details.extend({"model_id": model["id"], **row} for row in run.rows)
        if run.runtime_version != "UNKNOWN":
            versions.add(run.runtime_version)
        identities[model["id"]] = {
            **{k: model[k] for k in ("model_id", "revision", "tag", "digest", "quantization")},
            "think": run.think,
        }
    execution, evaluation = _overall(models)
    backends = {m["backend"] for m in models.values()}
    backend = backends.pop() if len(backends) == 1 else "UNKNOWN"
    version = versions.pop() if len(versions) == 1 else "UNKNOWN"
    dataset_hash = benchmark_tools._canonical_hash(
        {"cases": config["cases"], "smoke": [smoke_prompt(i) for i in SMOKE_PARAGRAPHS]}
    )
    policy_hash = benchmark_tools._canonical_hash(config["policy"])
    conditions = {
        "runtime": runtime,
        "code_execution_approved": approved,
        "sandbox": sandbox.identity(),
        "grader_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
    }
    source = "fixture" if injected else "runtime"
    host = benchmark_tools._stable_host_identity(benchmark_tools._read_host())
    rows_by_status = [m["metrics"] for m in models.values()]
    summary = {
        "schema_version": 1,
        "suite_id": SUITE_ID,
        "run_id": run_id,
        "started_at": started,
        "finished_at": datetime.now(timezone.utc).isoformat(),
        "benchmark_commit": benchmark_tools._git_head(),
        "working_tree_dirty": _worktree_dirty(),
        "execution_status": execution,
        "evaluation_status": evaluation,
        "measurement_source": source,
        "dataset_hash": dataset_hash,
        "policy_hash": policy_hash,
        "measurement_conditions": conditions,
        "sandbox": {
            "available": available, "unavailable_reason": sandbox_reason, "execution_approved": approved,
        },
        "models": models,
        "counts": {
            key: sum(m["counts"][key] for m in models.values())
            for key in ("passed", "failed", "not_run")
        },
        "metrics": {
            key: max((m[key] for m in rows_by_status if m[key] is not None), default=None)
            for key in ("p50_ms", "p95_ms")
        },
        "identity": {
            "runtime": "ollama", "runtime_version": version, "backend": backend,
            "host": host, "model": identities,
        },
        "comparison_identity": {
            "suite_id": SUITE_ID, "measurement_source": source, "dataset_hash": dataset_hash,
            "policy_hash": policy_hash, "runtime": "ollama", "runtime_version": version,
            "backend": backend, "host": host, "conditions": conditions,
            "model_identity": identities,
        },
        "details_path": "details.jsonl",
    }
    benchmark_tools.save_run(
        Path(results), run_id, summary, details, report=render_coding_report(summary, details)
    )
    print(f"{execution} / {evaluation}: {Path(results) / run_id}")
    return summary


def _worktree_dirty() -> bool | None:
    from decision_benchmark import _worktree_dirty as probe

    return probe()


def render_coding_report(summary: dict[str, Any], details: list[dict[str, Any]]) -> str:
    def show(value: Any) -> str:
        if value is None:
            return "—"
        return f"{value:.3f}" if isinstance(value, float) else str(value)

    def table(header: list[str], rows: list[list[Any]]) -> list[str]:
        return [
            "| " + " | ".join(header) + " |",
            "|" + "---|" * len(header),
            *("| " + " | ".join(show(cell) for cell in row) + " |" for row in rows),
        ]

    identity = summary.get("identity", {})
    sandbox = summary.get("sandbox", {})
    lines = [
        f"# Coding benchmark report: {summary['run_id']}", "",
        f"- Execution: **{summary['execution_status']}**",
        f"- Evaluation: **{summary['evaluation_status']}**",
        f"- Measurement source: **{summary.get('measurement_source', 'UNKNOWN')}**",
        f"- Runtime / version / backend: {identity.get('runtime')} / {identity.get('runtime_version')} / "
        f"{identity.get('backend')}",
        f"- Dataset / policy hash: `{summary.get('dataset_hash')}` / `{summary.get('policy_hash')}`",
        f"- Sandbox available: {sandbox.get('available')}; code execution approved: "
        f"{sandbox.get('execution_approved')}; reason: {show(sandbox.get('unavailable_reason'))}",
        "- A six-case pilot; not production adoption or cloud-LLM equivalence.",
        "", "## Models", "",
    ]
    lines += table(
        ["Model", "Digest", "Execution", "Evaluation", "Judgment", "Smoke", "Passed/Failed/Not run",
         "Mutants", "p50 ms", "p95 ms", "Peak system RAM", "Unload", "Reason"],
        [
            [
                model_id, identity.get("model", {}).get(model_id, {}).get("digest"),
                item["execution_status"], item["evaluation_status"], item["usage_judgment"],
                item["smoke_status"],
                "/".join(str(item["counts"][k]) for k in ("passed", "failed", "not_run")),
                item["mutants_detected"], item["metrics"]["p50_ms"], item["metrics"]["p95_ms"],
                item["metrics"]["peak_system_ram_bytes"], item.get("unload_status"), item["reason"],
            ]
            for model_id, item in sorted(summary.get("models", {}).items())
        ],
    )
    lines += ["", "## Quality and speed gates", ""]
    lines += table(
        ["Model", "Gate", "Actual", "Threshold", "Passed"],
        [
            [model_id, name, gate["actual"], gate["threshold"],
             gate["passed"] if item["execution_status"] == "SUCCESS" else "NOT_EVALUATED"]
            for model_id, item in sorted(summary.get("models", {}).items())
            for name, gate in sorted(item["gates"].items())
        ],
    )
    lines += ["", "## Smoke (warmup excluded from judgment)", ""]
    lines += table(
        ["Model", "Condition", "Execution", "Correct", "Wall ms", "Load s", "In tok", "Out tok",
         "In tok/s", "Out tok/s", "Done", "Swap delta", "Failure"],
        [
            [
                r["model_id"], r["case_id"], r["execution_status"], r["passed"], r["elapsed_ms"],
                *(r["metrics"].get(k) for k in (
                    "load_seconds", "input_tokens", "output_tokens", "input_tokens_per_second",
                    "output_tokens_per_second", "done_reason", "swap_used_delta_bytes")),
                r["failure_code"],
            ]
            for r in details if r["phase"] == "smoke"
        ],
    )
    lines += ["", "## Cases", ""]
    lines += table(
        ["Model", "Case", "Execution", "Passed", "Generation ms", "Task ms", "Tests", "Mutants", "Failure"],
        [
            [
                r["model_id"], r["case_id"], r["execution_status"], r["passed"],
                r.get("generation_ms"), r["elapsed_ms"], r.get("tests_total"), r.get("mutants_detected"), r.get("failure_code"),
            ]
            for r in details if r["phase"] == "case"
        ],
    )
    lines += ["", "TTFT: NOT_MEASURED (non-streaming API). Reasoning tokens: UNAVAILABLE."]
    return "\n".join(lines) + "\n"
