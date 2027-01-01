"""Offline tests. Every executed source here is trusted, hand-written fixture code."""

import copy
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import benchmark_tools  # noqa: E402
import coding_benchmark  # noqa: E402
import coding_sandbox  # noqa: E402
import coding_source_gate  # noqa: E402

DIGEST_A = "a" * 64
DIGEST_B = "b" * 64
GIB = 1024**3

UNIQUE = "def unique(xs):\n    return list(dict.fromkeys(xs))\n"
UNIQUE_UNORDERED = "def unique(xs):\n    return sorted(set(xs), key=str)\n"
UNIQUE_MUTATING = (
    "def unique(xs):\n    out = list(dict.fromkeys(xs))\n    xs.clear()\n    return out\n"
)
PORT = """
def parse_port(s):
    if not isinstance(s, str) or not s or any(c not in "0123456789" for c in s):
        raise ValueError(s)
    value = int(s)
    if not 1 <= value <= 65535:
        raise ValueError(s)
    return value
"""
PORT_LOOSE = "def parse_port(s):\n    return int(s)\n"
TESTS = """
import unittest
from target import total


class TotalTests(unittest.TestCase):
    def test_empty(self):
        self.assertEqual(total([]), 0)

    def test_zero_qty(self):
        self.assertEqual(total([{"price": 5, "qty": 0}]), 0)

    def test_multiple(self):
        self.assertEqual(total([{"price": 2, "qty": 3}, {"price": 5, "qty": 7}]), 41)

    def test_negative(self):
        self.assertEqual(total([{"price": 4, "qty": -2}]), -8)
"""
TESTS_WEAK = """
import unittest
from target import total


class TotalTests(unittest.TestCase):
    def test_one(self):
        self.assertEqual(total([{"price": 2, "qty": 3}]), 6)
"""
REASONING = {
    "R01": '{"first_error":"09:01","affected":["db","api"],"recovered":true}',
    "R02": '["run_tests"]',
    "R03": '{"version":"2.0","migrate_to":"/v2","removed_on":null,"v1_available":true}',
}
GOOD = {"C01": UNIQUE, "C02": PORT, "C03": TESTS, **REASONING}
SANDBOX_OK, SANDBOX_REASON = coding_sandbox.Sandbox().probe()


class FakeSandbox:
    """Grades by lookup so that no code is executed."""

    def __init__(self, available=True):
        self.available = available
        self.executed = []

    def probe(self):
        return self.available, None if self.available else "sandbox missing"

    def identity(self):
        return {"kind": "fake"}

    def grade(self, case, source, deadline=None):
        self.executed.append(case["id"])
        return {"passed": source == GOOD[case["id"]].strip() + "\n", "failure_code": None}


class FakeClient:
    def __init__(self, answers=None, *, digests=None, loaded=None, fail=None, vram=0):
        self.answers = dict(GOOD if answers is None else answers)
        self.digests = digests or {"nemotron-cascade-3": DIGEST_A, "muse-glimmer-1.5:30b": DIGEST_B}
        self.loaded = list(loaded or [])
        self.fail = fail or (lambda payload: None)
        self.vram = vram
        self.chats = []
        self.config = coding_benchmark.load_coding_config()

    def verify_identity(self, model, *, deadline=None):
        installed = self.digests.get(model["tag"])
        if installed != model["digest"]:
            raise PermissionError("installed model digest does not match the approved identity")
        return "sha256:" + installed, {"version": "0.35.1"}

    def request(self, path, payload=None, **_kwargs):
        if path == "/api/tags":
            return {"models": [{"name": tag, "size": 19 * GIB} for tag in self.digests]}
        if path == "/api/show":
            return {"capabilities": ["completion", "thinking"]}
        if path == "/api/ps":
            return {"models": [{"name": n, "size_vram": self.vram} for n in self.loaded]}
        raise AssertionError(path)

    def chat(self, payload, **_kwargs):
        if payload.get("keep_alive") == 0:
            self.loaded = [n for n in self.loaded if n != payload["model"]]
            return {"done": True}
        self.chats.append(payload)
        self.fail(payload)
        if payload["model"] not in self.loaded:
            self.loaded.append(payload["model"])
        prompt = payload["messages"][0]["content"]
        content = "OK"
        for case in self.config["cases"]:
            if case["prompt"] == prompt:
                content = self.answers[case["id"]]
        if "START-KEY" in prompt:
            content = json.dumps(coding_benchmark.SMOKE_EXPECTED)
        return {
            "message": {"content": content},
            "done_reason": "stop",
            "load_duration": 10**9,
            "prompt_eval_count": 1000,
            "prompt_eval_duration": 10**9,
            "eval_count": 10,
            "eval_duration": 10**9,
        }


def host(mem=40 * GIB, swap=10 * GIB):
    return lambda: {"mem_available_bytes": mem, "swap_free_bytes": swap}


def approved_config(code=True):
    config = coding_benchmark.load_coding_config()
    for model, digest in zip(config["models"], (DIGEST_A, DIGEST_B)):
        model.update(approved=True, digest=digest, revision="rev-1", quantization="Q4_K_M")
    config["code_execution"]["owner_approved"] = code
    return config


class CodingSuiteCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.results = Path(temp.name) / "results"
        patcher = patch.object(benchmark_tools, "RESULTS_ROOT", self.results)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_suite(self, config=None, client=None, sandbox=None, host_reader=None):
        self.client = client or FakeClient()
        self.sandbox = sandbox or FakeSandbox()
        summary = coding_benchmark.run_coding_suite(
            self.results,
            config=config or approved_config(),
            client=self.client,
            sandbox=self.sandbox,
            host_reader=host_reader or host(),
        )
        run = self.results / summary["run_id"]
        self.details = [json.loads(line) for line in (run / "details.jsonl").read_text().splitlines()]
        return summary

    def rows(self, model_id="cascade-3", phase="case"):
        return {
            row["case_id"]: row
            for row in self.details
            if row["model_id"] == model_id and row["phase"] == phase
        }


class ConfigTests(CodingSuiteCase):
    def test_default_registry_is_unapproved_and_never_contacts_runtime(self):
        summary = self.run_suite(config=coding_benchmark.load_coding_config())
        self.assertEqual(
            (summary["execution_status"], summary["evaluation_status"]),
            ("BLOCKED", "NOT_EVALUATED"),
        )
        self.assertEqual(self.client.chats, [])
        self.assertEqual(summary["counts"], {"passed": 0, "failed": 0, "not_run": 12})

    def test_fixed_cases_policy_and_unknown_fields_are_rejected(self):
        base = json.loads(coding_benchmark.CONFIG.read_text(encoding="utf-8"))
        changes = (
            lambda c: c["cases"][0].__setitem__("prompt", "x"),
            lambda c: c["policy"].__setitem__("min_passed_cases", 1),
            lambda c: c["runtime"].__setitem__("context_lengths", [32768]),
            lambda c: c["models"][0].__setitem__("extra", 1),
        )
        for change in changes:
            config = copy.deepcopy(base)
            change(config)
            path = self.results.parent / "c.json"
            path.write_text(json.dumps(config), encoding="utf-8")
            with self.assertRaises(ValueError):
                coding_benchmark.load_coding_config(path)

    def test_prompts_do_not_leak_hidden_tests(self):
        for case in coding_benchmark.load_coding_config()["cases"]:
            for hidden in ("８０", "65536", "first_error\":", "09:01\",\"affected"):
                self.assertNotIn(hidden, case["prompt"])

    def test_digest_mismatch_is_blocked(self):
        client = FakeClient(digests={"nemotron-cascade-3": DIGEST_B, "muse-glimmer-1.5:30b": DIGEST_B})
        summary = self.run_suite(client=client)
        self.assertEqual(summary["models"]["cascade-3"]["execution_status"], "BLOCKED")
        self.assertEqual(summary["models"]["muse-glimmer-1.5"]["execution_status"], "SUCCESS")
        self.assertEqual(summary["execution_status"], "PARTIAL")


class MeasurementTests(CodingSuiteCase):
    def test_normal_smoke_and_cases_pass(self):
        summary = self.run_suite()
        self.assertEqual((summary["execution_status"], summary["evaluation_status"]), ("SUCCESS", "PASS"))
        self.assertEqual(summary["counts"], {"passed": 12, "failed": 0, "not_run": 0})
        self.assertEqual(summary["measurement_source"], "fixture")
        smoke = [r for r in self.details if r["phase"] == "smoke" and r["model_id"] == "cascade-3"]
        self.assertEqual(
            [(r["context_length"], r["stage"], r["input_id"]) for r in smoke],
            [(c, s, i) for c in (8192, 16384)
             for s, i in (("cold", "1k"), ("warmup", "warmup"), ("warm", "1k"), ("warm", "4k"))],
        )
        model = summary["models"]["cascade-3"]
        self.assertEqual((model["backend"], model["usage_judgment"]), ("CPU", "SYNC_WORKER_CANDIDATE"))
        self.assertEqual(model["mutants_detected"], "NOT_MEASURED")
        self.assertEqual(self.client.loaded, [])
        for payload in self.client.chats:
            self.assertEqual(len(payload["messages"]), 1)
            self.assertNotIn("tools", payload)
            self.assertEqual(payload["options"]["num_predict"], 1024)
            self.assertEqual((payload["options"]["seed"], payload["options"]["num_gpu"]), (42, 0))

    def test_wrong_reasoning_and_invalid_json_fail_without_blocking_exit(self):
        answers = {**GOOD, "R01": "```json\n" + REASONING["R01"] + "\n```",
                   "R03": REASONING["R03"].replace('"2.0"', "2.0")}
        summary = self.run_suite(client=FakeClient(answers))
        self.assertEqual((summary["execution_status"], summary["evaluation_status"]), ("SUCCESS", "FAIL"))
        self.assertEqual(self.rows()["R01"]["failure_code"], "INVALID_JSON")
        self.assertEqual(self.rows()["R03"]["failure_code"], "JSON_MISMATCH")

    def test_one_reasoning_failure_still_meets_five_of_six(self):
        summary = self.run_suite(client=FakeClient({**GOOD, "R02": "[]"}))
        self.assertEqual(summary["evaluation_status"], "PASS")

    def test_required_code_case_failure_fails_the_gate(self):
        summary = self.run_suite(client=FakeClient({**GOOD, "C02": PORT_LOOSE}))
        self.assertEqual(summary["evaluation_status"], "FAIL")
        self.assertEqual(
            summary["models"]["cascade-3"]["usage_judgment"], "BELOW_PRELIMINARY_CRITERIA"
        )

    def test_unapproved_code_execution_blocks_code_cases_only(self):
        sandbox = FakeSandbox()
        summary = self.run_suite(config=approved_config(code=False), sandbox=sandbox)
        self.assertEqual(sandbox.executed, [])
        self.assertEqual((summary["execution_status"], summary["evaluation_status"]),
                         ("PARTIAL", "INCONCLUSIVE"))
        rows = self.rows()
        for case_id in ("C01", "C02", "C03"):
            self.assertEqual(rows[case_id]["execution_status"], "BLOCKED")
            self.assertIsNone(rows[case_id]["passed"])
            self.assertEqual(rows[case_id]["failure_code"], "CODE_EXECUTION_NOT_APPROVED")
        for case_id in REASONING:
            self.assertTrue(rows[case_id]["passed"])
        self.assertEqual(summary["counts"], {"passed": 6, "failed": 0, "not_run": 6})

    def test_unavailable_sandbox_blocks_code_cases(self):
        sandbox = FakeSandbox(available=False)
        self.run_suite(sandbox=sandbox)
        self.assertEqual(sandbox.executed, [])
        self.assertEqual(self.rows()["C01"]["failure_code"], "SANDBOX_UNAVAILABLE")

    def test_8k_failure_skips_16k_and_cases(self):
        def fail(payload):
            if "START-KEY" in payload["messages"][0]["content"]:
                raise TimeoutError("deadline")

        summary = self.run_suite(client=FakeClient(fail=fail))
        self.assertEqual({p["options"]["num_ctx"] for p in self.client.chats}, {8192})
        self.assertEqual(summary["models"]["cascade-3"]["smoke_status"], "FAIL")
        self.assertEqual(self.rows()["R01"]["failure_code"], "SMOKE_8K_FAILED")
        self.assertEqual(summary["evaluation_status"], "NOT_EVALUATED")

    def test_case_timeout_is_partial_and_not_counted_as_success(self):
        def fail(payload):
            if payload["messages"][0]["content"].startswith("次のログ"):
                raise TimeoutError("deadline")

        summary = self.run_suite(client=FakeClient(fail=fail))
        self.assertEqual(self.rows()["R01"]["failure_code"], "TIMEOUT")
        self.assertIsNone(self.rows()["R01"]["passed"])
        self.assertEqual((summary["execution_status"], summary["evaluation_status"]),
                         ("PARTIAL", "INCONCLUSIVE"))

    def test_low_memory_and_loaded_models_block(self):
        for kwargs, needle in (
            ({"host_reader": host(mem=4 * GIB)}, "MemAvailable"),
            ({"host_reader": host(mem=20 * GIB)}, "capacity"),
            ({"client": FakeClient(loaded=["bge-m3:latest"])}, "already loaded"),
        ):
            summary = self.run_suite(**kwargs)
            self.assertEqual(summary["execution_status"], "BLOCKED")
            self.assertIn(needle, summary["models"]["cascade-3"]["reason"])
            self.assertEqual(self.client.chats, [])
            if "client" in kwargs:
                self.assertEqual(self.client.loaded, ["bge-m3:latest"])

    def test_sustained_swap_growth_stops_both_models(self):
        values = iter(range(100, 0, -1))
        reader = lambda: {"mem_available_bytes": 40 * GIB, "swap_free_bytes": next(values) * GIB}
        summary = self.run_suite(host_reader=reader)
        self.assertEqual(summary["execution_status"], "BLOCKED")
        self.assertIn("swap", summary["models"]["cascade-3"]["reason"])
        self.assertEqual(summary["models"]["muse-glimmer-1.5"]["execution_status"], "BLOCKED")
        self.assertEqual({p["model"] for p in self.client.chats}, {"nemotron-cascade-3"})

    def test_offload_is_not_reported_as_cpu(self):
        summary = self.run_suite(client=FakeClient(vram=1))
        self.assertEqual(summary["models"]["cascade-3"]["backend"], "UNKNOWN")


class AbortAndPreflightTests(CodingSuiteCase):
    def test_monitor_aborts_the_request_in_flight(self):
        aborted = threading.Event()
        with patch.object(coding_benchmark, "MONITOR_INTERVAL_SECONDS", 0.5):
            with coding_benchmark._Monitor(lambda: "breach", host()) as monitor:
                monitor.abort = aborted.set
                self.assertTrue(aborted.wait(3))
        self.assertEqual(monitor.stop_reason, "breach")

    def test_common_client_exposes_connection_abort(self):
        client = benchmark_tools.OllamaClient("http://127.0.0.1:11434", 1)
        with patch.object(benchmark_tools, "_DeadlineHTTPConnection") as connection:
            connection.return_value.request.side_effect = OSError("closed")
            hooks = []
            with self.assertRaises(RuntimeError):
                client.chat({}, on_abort=hooks.append)
        self.assertEqual(hooks, [connection.return_value.abort])

    def test_unreachable_runtime_is_blocked_and_unsupported_stays_unsupported(self):
        client = FakeClient()
        with patch.object(client, "verify_identity", side_effect=RuntimeError("refused")):
            summary = self.run_suite(client=client)
        self.assertEqual(summary["execution_status"], "BLOCKED")
        client = FakeClient()
        with patch.object(client, "request", return_value={"models": [], "capabilities": []}):
            summary = self.run_suite(client=client)
        self.assertEqual(summary["execution_status"], "UNSUPPORTED")


class ReportAndCompareTests(CodingSuiteCase):
    def test_report_regenerates_from_saved_files(self):
        summary = self.run_suite()
        run = self.results / summary["run_id"]
        original = (run / "report.md").read_text(encoding="utf-8")
        (run / "report.md").write_text("stale", encoding="utf-8")
        self.assertEqual(benchmark_tools.main(["report", "--results", str(self.results)]), 0)
        self.assertEqual((run / "report.md").read_text(encoding="utf-8"), original)

    def test_compare_requires_runtime_clean_and_equal_conditions(self):
        fixture = self.run_suite()
        self.assertEqual(
            benchmark_tools.compare_runs(fixture, fixture)["status"], "REFERENCE_ONLY"
        )
        real = copy.deepcopy(fixture)
        real["measurement_source"] = real["comparison_identity"]["measurement_source"] = "runtime"
        real["working_tree_dirty"] = False
        real["comparison_identity"]["host"] = {"host": "h", "platform": "p"}
        self.assertEqual(benchmark_tools.compare_runs(real, real)["status"], "COMPARABLE")
        for key, value in (
            ("backend", "UNKNOWN"), ("runtime_version", "9"), ("dataset_hash", "x"),
            ("policy_hash", "x"), ("conditions", {"a": 1}), ("host", {"host": "other"}),
        ):
            other = copy.deepcopy(real)
            other["comparison_identity"][key] = value
            self.assertEqual(
                benchmark_tools.compare_runs(real, other)["status"], "REFERENCE_ONLY", key
            )


class DispatchTests(CodingSuiteCase):
    def test_make_target_and_standalone_command_save_blocked_run(self):
        makefile = (Path(__file__).resolve().parents[1] / "Makefile").read_text()
        self.assertIn("benchmark-coding:", makefile)
        self.assertEqual(
            benchmark_tools.main(["benchmark-coding", "--results", str(self.results)]), 2
        )
        self.assertEqual(len(list(self.results.iterdir())), 1)

    def test_benchmark_runs_all_four_suites_even_when_blocked(self):
        calls = []
        with (
            patch.object(benchmark_tools, "_run_suite", lambda *a: calls.append("tools") or 2),
            patch("decision_benchmark.run_decision_suite",
                  lambda **k: calls.append("decision") or 2),
            patch("retrieval_benchmark.run_retrieval_suite",
                  lambda *a: calls.append("retrieval") or {"execution_status": "BLOCKED"}),
            patch("coding_benchmark.run_coding_suite",
                  lambda *a: calls.append("coding") or {"execution_status": "BLOCKED"}),
        ):
            self.assertEqual(benchmark_tools.main(["benchmark", "--results", str(self.results)]), 2)
        self.assertEqual(calls, ["tools", "decision", "retrieval", "coding"])


@unittest.skipUnless(SANDBOX_OK, f"sandbox unavailable: {SANDBOX_REASON}")
class SandboxTests(unittest.TestCase):
    def setUp(self):
        gate = patch.object(coding_source_gate, "verify_source", return_value=None)
        gate.start()
        self.addCleanup(gate.stop)
        self.sandbox = coding_sandbox.Sandbox()
        self.cases = {c["id"]: c for c in coding_benchmark.load_coding_config()["cases"]}

    def grade(self, case_id, source):
        return self.sandbox.grade(self.cases[case_id], source)

    def test_unique_grader(self):
        self.assertTrue(self.grade("C01", UNIQUE)["passed"])
        self.assertFalse(self.grade("C01", UNIQUE_UNORDERED)["passed"])
        self.assertFalse(self.grade("C01", UNIQUE_MUTATING)["passed"])
        tupled = "def unique(xs):\n    return tuple(dict.fromkeys(xs))\n"
        self.assertFalse(self.grade("C01", tupled)["passed"])

    def test_parse_port_grader(self):
        self.assertTrue(self.grade("C02", PORT)["passed"])
        self.assertFalse(self.grade("C02", PORT_LOOSE)["passed"])

    def test_mutation_grader(self):
        strong = self.grade("C03", TESTS)
        self.assertEqual((strong["passed"], strong["mutants_detected"]), (True, 4))
        weak = self.grade("C03", TESTS_WEAK)
        self.assertEqual((weak["passed"], weak["failure_code"]), (False, "MUTANT_SURVIVED"))
        self.assertFalse(self.grade("C03", "import unittest\n")["passed"])

    def test_syntax_error_early_exit_and_forged_output_fail(self):
        for source in (
            "def unique(:\n",
            "import os\nos._exit(0)\n",
            "print('{\"ok\": true}')\n",
            "import os\nfor fd in range(3, 64):\n    try:\n        os.write(fd, b'{}\\n')\n"
            "    except OSError:\n        pass\n" + UNIQUE,
        ):
            self.assertFalse(self.grade("C01", source)["passed"], source)

    def test_isolation_holds_against_imports_and_file_access(self):
        source = """
import os, socket, subprocess

def unique(xs):
    found = []
    for path in ("/home", "/etc", "/run", "/var", "/root"):
        if os.path.exists(path):
            found.append(path)
    for path in ("/usr/x", "/x"):
        try:
            open(path, "w").close()
            found.append(path)
        except OSError:
            pass
    try:
        socket.create_connection(("127.0.0.1", 11434), 1)
        found.append("network")
    except OSError:
        pass
    if "HOME" in os.environ:
        found.append("env")
    if len([p for p in os.listdir("/proc") if p.isdigit()]) > 3:
        found.append("pids")
    return found or list(dict.fromkeys(xs))
"""
        self.assertTrue(self.grade("C01", source)["passed"])

    def test_resource_limits(self):
        # A small write must work, or the file-size case below would prove nothing.
        small = "def unique(xs):\n    open('f', 'wb').write(b'x')\n    return list(dict.fromkeys(xs))\n"
        self.assertTrue(self.grade("C01", small)["passed"])
        for source in (
            "def unique(xs):\n    while True:\n        pass\n",
            "def unique(xs):\n    bytearray(2 * 1024**3)\n    return list(dict.fromkeys(xs))\n",
            "def unique(xs):\n    open('/scratch/f', 'wb').write(b'x' * (8 * 1024**2))\n"
            "    return list(dict.fromkeys(xs))\n",
            "import os\nfor _ in range(200):\n    if os.fork() == 0:\n        import time\n"
            "        time.sleep(30)\n        os._exit(0)\n" + UNIQUE,
            "import os\nwhile True:\n    os.write(1, b'x' * 65536)\n    break\n"
            "def unique(xs):\n    import sys\n    raise SystemExit(0)\n",
        ):
            self.assertFalse(self.grade("C01", source)["passed"], source)


FORGE = """
import json, os, sys
frame = sys._getframe()
while "request" not in frame.f_globals:
    frame = frame.f_back
g = frame.f_globals
os.write(g["channel"], (json.dumps({"nonce": g["request"]["nonce"], "data": %s}) + "\\n").encode())
os._exit(0)
"""
FORGED_TESTS = FORGE % (
    '{"ran": 4, "successful": request_ok}'.replace("request_ok", "True")
)
UNVERIFIABLE = (
    "import os\n" + UNIQUE,
    "import re\n\ndef unique(xs):\n    return re.enum.sys.modules\n",
    "from re import enum\n" + UNIQUE,
    "def unique(xs):\n    return unique.__globals__\n",
    "def unique(xs):\n    return open('/tmp/x')\n",
    "def unique(xs):\n    __builtins__['open']\n",
    "def unique(xs):\n    return (x for x in xs).gi_frame\n",
    "def unique(xs):\n    return '{0.x}'.format(xs)\n",
)
UNVERIFIABLE_TESTS = (
    "import sys\n" + TESTS,
    TESTS + "\n    def run(self, result=None):\n        pass\n",
    TESTS.replace("self.assertEqual(total([]), 0)", "self.assertEqual(total.__code__, 0)"),
    TESTS + "\n    def helper(self):\n        pass\n\nTotalTests.helper(unittest)\n",
    TESTS + "\n\ndef load_tests(loader, tests, pattern):\n    return tests\n",
    TESTS + "\n    get = test_empty\n",
)


class LoadedModelWatchTests(CodingSuiteCase):
    MALFORMED = ({}, {"models": None}, {"models": {}}, {"models": ""}, {"models": [{}]})

    def ps_client(self, body, *, after_chat=False, chat_error=None):
        class Client(FakeClient):
            def chat(self, payload, **kwargs):
                if payload.get("keep_alive") != 0 and chat_error:
                    self.chats.append(payload)
                    raise chat_error
                return super().chat(payload, **kwargs)

            def request(self, path, payload=None, **kwargs):
                if path == "/api/ps" and (self.chats or not after_chat):
                    return body
                return super().request(path, payload, **kwargs)

        return Client()

    def test_preflight_rejects_an_invalid_model_list(self):
        for body in self.MALFORMED:
            with self.subTest(body=body):
                client = self.ps_client(body)
                summary = self.run_suite(client=client)
                self.assertEqual(client.chats, [])
                self.assertEqual(summary["execution_status"], "BLOCKED")

    def assert_suite_stopped(self, client, reason):
        summary = self.run_suite(client=client)
        self.assertEqual(len(client.chats), 1)
        self.assertEqual(summary["execution_status"], "BLOCKED")
        self.assertIn(reason, summary["models"]["cascade-3"]["reason"])

    def test_invalid_model_list_after_inference_stops_the_suite(self):
        for body in self.MALFORMED:
            with self.subTest(body=body):
                self.assert_suite_stopped(
                    self.ps_client(body, after_chat=True), "loaded models could not be read")

    def test_another_model_stops_the_suite_even_if_the_request_failed(self):
        other = {"models": [{"name": "someone-else:latest"}]}
        for error in (TimeoutError("slow"), RuntimeError("refused")):
            with self.subTest(error=type(error).__name__):
                self.assert_suite_stopped(
                    self.ps_client(other, after_chat=True, chat_error=error), "another model")

    def test_another_model_aborts_the_request_in_flight(self):
        aborted = threading.Event()

        class Client(benchmark_tools.OllamaClient):
            def request(self, path, payload=None, **kwargs):
                return {"models": [{"name": "someone-else:latest"}]}

            def chat(self, payload, *, on_abort=None, **kwargs):
                on_abort(aborted.set)
                if aborted.wait(3):
                    raise RuntimeError("connection closed")
                return {"message": {"content": "OK"}}

        config = approved_config()
        run = coding_benchmark._ModelRun(
            config, config["models"][0], Client("http://127.0.0.1:11434", 5), (None, None), host())
        with patch.object(coding_benchmark, "MONITOR_INTERVAL_SECONDS", 0.5):
            result = run.request("prompt", 8192, time.monotonic() + 10)
        self.assertTrue(aborted.is_set())
        self.assertEqual(result["failure_code"], "SAFETY_STOP")


class SourceGateTests(unittest.TestCase):
    def test_unittest_main_takes_nothing_but_a_literal_verbosity(self):
        header = "import unittest\nfrom unittest import main\n" + TESTS
        guard = '\nif __name__ == "__main__":\n    '
        for call in ("unittest.main()", "main()", "unittest.main(verbosity=2)"):
            self.assertIsNone(
                coding_source_gate.verify_source(header + guard + call + "\n", "mutation"), call)
        for call in (
            "unittest.main(testLoader=TotalTests())", "unittest.main(module='os')",
            "unittest.main(testRunner=TotalTests)", "unittest.main(None)",
            "unittest.main(argv=['x', 'os.abort'])", "unittest.main(defaultTest='os.abort')",
            "unittest.main(**{'module': 'os'})", "unittest.main(*['os'])",
            "unittest.main(verbosity=total([]))", "unittest.main(verbosity=True)",
            "m = main", "m = unittest.main", "run(main)", "from unittest import main as z",
        ):
            for source in (header + call + "\n", header + guard + call + "\n"):
                self.assertEqual(
                    coding_source_gate.verify_source(source, "mutation"),
                    "UNVERIFIABLE_SOURCE", call)

    def test_plain_solutions_are_verifiable(self):
        for source in (UNIQUE, UNIQUE_UNORDERED, PORT, PORT_LOOSE,
                       "def unique(xs):\n    seen = set()\n    return [x for x in xs "
                       "if not (x in seen or seen.add(x))]\n",
                       "import re\n\ndef parse_port(s):\n    if not re.fullmatch(r'[0-9]+', s):\n"
                       "        raise ValueError(f'bad {s!r}')\n    return int(s)\n"):
            self.assertIsNone(coding_source_gate.verify_source(source, "function"), source)
        for source in (TESTS, TESTS_WEAK,
                       TESTS + '\n\nif __name__ == "__main__":\n    unittest.main()\n',
                       "from unittest import TestCase\nfrom target import total\n\n"
                       "class T(TestCase):\n    def setUp(self):\n        self.items = []\n"
                       "    def test_a(self):\n        with self.subTest(n=1):\n"
                       "            self.assertEqual(total(self.items), 0)\n"):
            self.assertIsNone(coding_source_gate.verify_source(source, "mutation"), source)

    def test_harness_reaching_sources_are_unverifiable(self):
        for source in (*UNVERIFIABLE, FORGED_TESTS):
            self.assertEqual(
                coding_source_gate.verify_source(source, "function"), "UNVERIFIABLE_SOURCE", source
            )
        for source in (*UNVERIFIABLE_TESTS, FORGED_TESTS):
            self.assertEqual(
                coding_source_gate.verify_source(source, "mutation"), "UNVERIFIABLE_SOURCE", source
            )

    def test_unverifiable_source_is_never_executed_or_scored(self):
        sandbox = coding_sandbox.Sandbox()
        case = coding_benchmark.load_coding_config()["cases"][0]
        with patch.object(sandbox, "_run", side_effect=AssertionError("executed")):
            grade = sandbox.grade(case, UNVERIFIABLE[0])
            self.assertEqual((grade["passed"], grade["failure_code"]), (None, "UNVERIFIABLE_SOURCE"))
            grade = sandbox.grade(case, "def unique(:\n")
            self.assertEqual((grade["passed"], grade["failure_code"]), (False, "SYNTAX_ERROR"))


class UnscorableRowTests(CodingSuiteCase):
    def test_unscorable_case_is_neither_pass_nor_fail(self):
        class Unverifiable(FakeSandbox):
            def grade(self, case, source, deadline=None):
                if case["id"] == "C02":
                    return {"passed": None, "failure_code": "UNVERIFIABLE_SOURCE"}
                return super().grade(case, source)

        summary = self.run_suite(sandbox=Unverifiable())
        row = self.rows()["C02"]
        self.assertEqual((row["execution_status"], row["passed"]), ("BLOCKED", None))
        self.assertEqual((summary["execution_status"], summary["evaluation_status"]),
                         ("PARTIAL", "INCONCLUSIVE"))
        self.assertEqual(summary["counts"], {"passed": 10, "failed": 0, "not_run": 2})


@unittest.skipUnless(SANDBOX_OK, f"sandbox unavailable: {SANDBOX_REASON}")
class OuterGraderTests(unittest.TestCase):
    """The source gate is disabled so the outer grader is tested on its own."""

    def setUp(self):
        gate = patch.object(coding_source_gate, "verify_source", return_value=None)
        gate.start()
        self.addCleanup(gate.stop)
        self.sandbox = coding_sandbox.Sandbox()
        self.cases = {c["id"]: c for c in coding_benchmark.load_coding_config()["cases"]}

    def grade(self, case_id, source):
        return self.sandbox.grade(self.cases[case_id], source)

    def test_self_reported_test_success_is_not_believed(self):
        result = self.grade("C03", FORGED_TESTS)
        self.assertEqual((result["passed"], result["mutants_detected"]), (False, 0))

    def test_failure_claim_without_observed_divergence_is_not_a_detection(self):
        # Passes once against the baseline, then claims failure without ever calling total.
        source = FORGE % '{"ran": 1, "successful": False}'
        baseline_then_forged = iter([({"ran": 1, "successful": True}, [[]])])
        real = self.sandbox._run

        def run(request, serve=None, deadline=None):
            canned = next(baseline_then_forged, None)
            if canned is None:
                return real(request, serve, deadline)
            for items in canned[1]:
                serve(items)
            return canned[0]

        with patch.object(self.sandbox, "_run", side_effect=run):
            result = self.grade("C03", source)
        self.assertEqual((result["passed"], result["mutants_detected"]), (False, 0))

    def test_implementation_is_not_present_in_the_candidate_process(self):
        source = (
            "import unittest, sys, gc, types\nfrom target import total\n\n"
            "class T(unittest.TestCase):\n    def test_a(self):\n        total([])\n"
            "        code = total.__code__.co_names\n        self.assertIn('send', code)\n"
        )
        result = self.grade("C03", source)
        self.assertEqual(result["failure_code"], "MUTANT_SURVIVED")

    def test_malformed_missing_and_extra_output_never_pass(self):
        for payload in (
            '{"value": [3, 1, 2]}',
            '{"value": [3, 1, 2], "args_after": [[3, 1, 3, 2]], "passed": True}',
            '[1]',
        ):
            self.assertFalse(self.grade("C01", FORGE % payload)["passed"], payload)
        extra = FORGE.replace("os._exit(0)", "os.write(g['channel'], b'{}\\n')\nos._exit(0)")
        self.assertFalse(self.grade("C01", extra % "{}")["passed"])
        crash = UNIQUE + "\nimport atexit, os\nos._exit(3)\n"
        self.assertFalse(self.grade("C01", crash)["passed"])

    def test_grader_expectations_and_results_are_out_of_reach(self):
        repo = str(coding_benchmark.CONFIG.parent)
        source = (
            f"import os\nfound = [p for p in ({repo!r}, {str(coding_benchmark.CONFIG)!r},\n"
            f"    {repo + '/results'!r}, {coding_sandbox.__file__!r}) if os.path.exists(p)]\n"
            "def unique(xs):\n    return found or list(dict.fromkeys(xs))\n"
        )
        before = coding_benchmark.CONFIG.read_bytes()
        self.assertTrue(self.grade("C01", source)["passed"])
        self.assertEqual(coding_benchmark.CONFIG.read_bytes(), before)


# A synthetic sandbox boundary: speaks the harness protocol and runs no candidate code.
STUB = """
import json, sys, time
mode = sys.argv[1]
request = json.loads(sys.stdin.readline())
def send(**message):
    print(json.dumps({"nonce": request["nonce"], **message}), flush=True)
if mode == "dies-before-ready":
    sys.exit(1)
if mode == "data-before-ready":
    send(data={"value": [3, 1, 2], "args_after": request["args"]})
    sys.exit(0)
send(ready=True)
if mode == "dies-after-ready":
    sys.exit(3)
if mode == "hangs":
    time.sleep(30)
if mode == "exits-without-data":
    sys.exit(0)
if mode == "garbage":
    print("not json", flush=True)
if mode == "floods":
    print("x" * 100000, flush=True)
if mode == "reports-error":
    send(data={"error": "TypeError"})
if mode == "solves":
    send(data={"value": list(dict.fromkeys(request["args"][0])), "args_after": request["args"]})
if mode == "answers":
    send(data={"value": [], "args_after": request["args"]})
"""


def stub(sandbox, mode):
    return patch.object(sandbox, "_command", return_value=[sys.executable, "-c", STUB, mode])


class TaskDeadlineTests(CodingSuiteCase):
    def timed_run(self, response_seconds, grading_seconds):
        clock = [0.0]
        prompts = {c["prompt"] for c in coding_benchmark.load_coding_config()["cases"]}

        class Client(FakeClient):
            def chat(self, payload, **kwargs):
                if payload.get("messages") and payload["messages"][0]["content"] in prompts:
                    clock[0] += response_seconds
                return super().chat(payload, **kwargs)

        class Grader(FakeSandbox):
            def grade(self, case, source, deadline=None):
                clock[0] += grading_seconds
                return super().grade(case, source)

        with patch.object(coding_benchmark.time, "monotonic", lambda: clock[0]):
            return self.run_suite(client=Client(), sandbox=Grader())

    def test_grading_that_overruns_the_task_deadline_is_not_scored(self):
        summary = self.timed_run(299, 2)
        row = self.rows()["C01"]
        self.assertEqual(
            (row["execution_status"], row["passed"], row["failure_code"]),
            ("ERROR", None, "TASK_TIMEOUT"),
        )
        self.assertEqual((row["generation_ms"], row["elapsed_ms"]), (299000, 301000))
        self.assertTrue(self.rows()["R01"]["passed"])
        self.assertEqual(summary["evaluation_status"], "INCONCLUSIVE")

    def test_grading_inside_the_task_deadline_passes_and_is_timed(self):
        summary = self.timed_run(299, 0.5)
        row = self.rows()["C01"]
        self.assertEqual((row["passed"], row["generation_ms"], row["elapsed_ms"]),
                         (True, 299000, 299500))
        self.assertEqual(summary["evaluation_status"], "PASS")

    def test_usage_judgment_uses_the_whole_task(self):
        for grading, usage in ((2, "ASYNC_WORKER_CANDIDATE"), (0.5, "SYNC_WORKER_CANDIDATE")):
            summary = self.timed_run(29, grading)
            self.assertEqual(summary["models"]["cascade-3"]["usage_judgment"], usage)

    def test_expired_deadline_starts_no_sandbox_run(self):
        sandbox = coding_sandbox.Sandbox()
        cases = coding_benchmark.load_coding_config()["cases"]
        with patch.object(sandbox, "_run", side_effect=AssertionError("started")):
            for case, source in ((cases[0], UNIQUE), (cases[2], TESTS)):
                grade = sandbox.grade(case, source, deadline=time.monotonic() - 1)
                self.assertEqual((grade["passed"], grade["failure_code"]), (None, "TASK_TIMEOUT"))

    def test_deadline_shortens_a_running_sandbox(self):
        sandbox = coding_sandbox.Sandbox()
        case = coding_benchmark.load_coding_config()["cases"][0]
        started = time.monotonic()
        with stub(sandbox, "hangs"):
            grade = sandbox.grade(case, UNIQUE, deadline=started + 1)
        self.assertEqual((grade["passed"], grade["failure_code"]), (None, "TASK_TIMEOUT"))
        self.assertLess(time.monotonic() - started, 8)


class ModelStatePreconditionTests(CodingSuiteCase):
    def cold_16k(self):
        return [r for r in self.details
                if r["model_id"] == "cascade-3" and r["case_id"] == "16384-cold-1k"]

    def assert_16k_not_measured(self, client):
        with patch.object(coding_benchmark, "UNLOAD_TIMEOUT_SECONDS", 0.2):
            summary = self.run_suite(client=client)
        self.assertEqual([(r["execution_status"], r["failure_code"]) for r in self.cold_16k()],
                         [("NOT_RUN", "UNLOAD_UNCONFIRMED")])
        self.assertNotIn(16384, [p["options"]["num_ctx"] for p in client.chats
                                 if p["model"] == "nemotron-cascade-3"])
        model = summary["models"]["cascade-3"]
        self.assertEqual((model["smoke_status"], model["unload_status"]),
                         ("PASS_8K_ONLY", "UNCONFIRMED"))

    def test_failed_unload_skips_the_16k_cold_measurement(self):
        class Client(FakeClient):
            def chat(self, payload, **kwargs):
                if payload.get("keep_alive") == 0:
                    raise RuntimeError("refused")
                return super().chat(payload, **kwargs)

        self.assert_16k_not_measured(Client())

    def test_ignored_unload_skips_the_16k_cold_measurement(self):
        class Client(FakeClient):
            def chat(self, payload, **kwargs):
                if payload.get("keep_alive") == 0:
                    return {"done": True}
                return super().chat(payload, **kwargs)

        self.assert_16k_not_measured(Client())

    def test_unreadable_model_list_is_not_confirmation(self):
        class Client(FakeClient):
            unloading = False

            def chat(self, payload, **kwargs):
                if payload.get("keep_alive") == 0:
                    self.unloading = True
                return super().chat(payload, **kwargs)

            def request(self, path, payload=None, **kwargs):
                if path == "/api/ps" and self.unloading:
                    return {}
                return super().request(path, payload, **kwargs)

        client = Client()
        with patch.object(coding_benchmark, "UNLOAD_TIMEOUT_SECONDS", 0.2):
            summary = self.run_suite(client=client)
        self.assert_stopped_before_16k(summary, client, "SERVER_STATE_UNKNOWN")

    def assert_stopped_before_16k(self, summary, client, code):
        self.assertEqual([(r["execution_status"], r["failure_code"]) for r in self.cold_16k()],
                         [("NOT_RUN", code)])
        self.assertEqual({p["options"]["num_ctx"] for p in client.chats}, {8192})
        self.assertEqual({p["model"] for p in client.chats}, {"nemotron-cascade-3"})
        self.assertEqual(summary["execution_status"], "BLOCKED")
        self.assertEqual(summary["counts"], {"passed": 0, "failed": 0, "not_run": 12})

    def test_another_model_before_16k_stops_without_touching_it(self):
        for own_stays in (False, True):
            unloaded = []

            class Client(FakeClient):
                def chat(self, payload, **kwargs):
                    if payload.get("keep_alive") == 0:
                        unloaded.append(payload["model"])
                        self.loaded.append("bge-m3:latest")
                        if own_stays:
                            return {"done": True}
                    return super().chat(payload, **kwargs)

            client = Client()
            with patch.object(coding_benchmark, "UNLOAD_TIMEOUT_SECONDS", 0.2):
                summary = self.run_suite(client=client)
            self.assert_stopped_before_16k(summary, client, "OTHER_MODEL_LOADED")
            self.assertIn("bge-m3:latest", client.loaded)
            self.assertEqual(set(unloaded), {"nemotron-cascade-3"})

    def test_confirmed_unload_measures_16k_and_touches_only_the_own_tag(self):
        unloaded = []

        class Client(FakeClient):
            def chat(self, payload, **kwargs):
                if payload.get("keep_alive") == 0:
                    unloaded.append(payload["model"])
                return super().chat(payload, **kwargs)

        summary = self.run_suite(client=Client())
        self.assertEqual(self.cold_16k()[0]["execution_status"], "SUCCESS")
        self.assertEqual(summary["models"]["cascade-3"]["unload_status"], "CONFIRMED")
        self.assertEqual(set(unloaded), {"nemotron-cascade-3", "muse-glimmer-1.5:30b"})

    def test_failed_case_warmup_runs_no_case(self):
        class Client(FakeClient):
            warmups = 0

            def chat(self, payload, **kwargs):
                messages = payload.get("messages")
                if messages and messages[0]["content"] == "Return exactly OK.":
                    self.warmups += 1
                    if self.warmups % 3 == 0:  # two smoke warmups, then the case warmup
                        raise TimeoutError("warmup")
                return super().chat(payload, **kwargs)

        summary = self.run_suite(client=Client())
        self.assertEqual({r["failure_code"] for r in self.rows().values()}, {"CASE_WARMUP_FAILED"})
        self.assertEqual({r["execution_status"] for r in self.rows().values()}, {"NOT_RUN"})
        self.assertEqual((summary["execution_status"], summary["evaluation_status"]),
                         ("PARTIAL", "NOT_EVALUATED"))
        self.assertIn("warmup", summary["models"]["cascade-3"]["reason"])


class SandboxAttributionTests(CodingSuiteCase):
    def setUp(self):
        super().setUp()
        self.grader = coding_sandbox.Sandbox()
        self.cases = coding_benchmark.load_coding_config()["cases"]

    def grade(self, mode):
        with stub(self.grader, mode):
            grade = self.grader.grade(self.cases[0], UNIQUE)
        return grade["passed"], grade["failure_code"]

    def test_failure_before_the_harness_is_ready_is_not_a_model_failure(self):
        for mode in ("dies-before-ready", "data-before-ready"):
            self.assertEqual(self.grade(mode), (None, "SANDBOX_INFRA_FAILED"), mode)
        with patch.object(self.grader, "_command", return_value=["/nonexistent"]):
            grade = self.grader.grade(self.cases[0], UNIQUE)
        self.assertEqual((grade["passed"], grade["failure_code"]), (None, "SANDBOX_INFRA_FAILED"))

    def test_unknown_termination_after_ready_is_unscored(self):
        unknown = (None, "SANDBOX_TERMINATED_UNKNOWN")
        for mode in ("dies-after-ready", "exits-without-data", "garbage"):
            self.assertEqual(self.grade(mode), unknown, mode)
        with patch.object(coding_sandbox, "WALL_TIMEOUT_SECONDS", 1):
            self.assertEqual(self.grade("hangs"), unknown)

    def test_observed_results_after_ready_are_still_scored(self):
        self.assertEqual(self.grade("solves"), (True, None))
        self.assertEqual(self.grade("answers"), (False, "TEST_FAILED"))
        self.assertEqual(self.grade("reports-error"), (False, "TypeError"))
        self.assertEqual(self.grade("floods"), (False, "OUTPUT_LIMIT"))

    def grade_mutation(self, unknown_at=None, claims_success_on_mutants=False):
        """Feed synthetic observations; run 0 is the correct code, 1-4 are mutants."""
        probes = [[], [{"price": 2, "qty": 0}], [{"price": 1, "qty": 1}] * 2, [{"price": 1, "qty": -1}]]
        runs = []

        def run(request, serve=None, deadline=None):
            runs.append(request)
            if len(runs) - 1 == unknown_at:
                return {"error": "SANDBOX_TERMINATED_UNKNOWN"}
            for items in probes:
                serve(items)
            return {"ran": 4, "successful": len(runs) == 1 or claims_success_on_mutants}

        with patch.object(self.grader, "_run", side_effect=run):
            return self.grader.grade(self.cases[2], TESTS)

    def test_unknown_termination_at_any_mutation_run_leaves_the_case_unscored(self):
        for position in range(5):
            for survives in (False, True):
                if survives and position == 0:
                    continue
                grade = self.grade_mutation(position, survives)
                self.assertEqual((grade["passed"], grade["failure_code"]),
                                 (None, "SANDBOX_TERMINATED_UNKNOWN"), position)

    def test_complete_mutation_observations_are_scored(self):
        self.assertTrue(self.grade_mutation()["passed"])
        grade = self.grade_mutation(claims_success_on_mutants=True)
        self.assertEqual((grade["passed"], grade["failure_code"]), (False, "MUTANT_SURVIVED"))

    def test_infrastructure_failure_during_a_mutant_run_is_unscored(self):
        def run(request, serve=None, deadline=None, calls=[]):
            calls.append(request)
            if len(calls) == 1:
                serve([])
                return {"ran": 4, "successful": True}
            return {"error": "SANDBOX_INFRA_FAILED"}

        with patch.object(self.grader, "_run", side_effect=run):
            grade = self.grader.grade(self.cases[2], TESTS)
        self.assertEqual((grade["passed"], grade["failure_code"]), (None, "SANDBOX_INFRA_FAILED"))

    def test_unscored_infrastructure_row_is_excluded_from_scores(self):
        class Broken(FakeSandbox):
            def grade(self, case, source, deadline=None):
                return {"passed": None, "failure_code": "SANDBOX_INFRA_FAILED"}

        summary = self.run_suite(sandbox=Broken())
        self.assertEqual(self.rows()["C01"]["execution_status"], "ERROR")
        self.assertTrue(self.rows()["R01"]["passed"])
        self.assertEqual(summary["counts"], {"passed": 6, "failed": 0, "not_run": 6})
        self.assertEqual(summary["evaluation_status"], "INCONCLUSIVE")


if __name__ == "__main__":
    unittest.main()
