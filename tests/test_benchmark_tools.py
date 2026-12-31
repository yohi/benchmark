import json
import os
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

from benchmark_tools import (
    OllamaClient,
    _ollama_case,
    _run_suite,
    compare_runs,
    evaluate_json_case,
    evaluate_tool_case,
    load_manifest,
    main,
    parse_strict_json,
    record_blocked_run,
    render_report,
    resource_stop_reason,
    save_run,
    summarize,
)


class StrictJsonTests(unittest.TestCase):
    def test_rejects_duplicate_keys_and_non_finite_numbers(self):
        for text in ('{"x":1,"x":2}', '{"x":NaN}', '{"x":Infinity}', '{"x":1e999}'):
            with self.subTest(text=text), self.assertRaises(ValueError):
                parse_strict_json(text)

    def test_requires_exact_keys_values_and_types(self):
        case = {"expected": {"status": 503, "retry": 2}}
        self.assertTrue(evaluate_json_case(case, '{"status":503,"retry":2}')["passed"])
        for text in (
            '{"status":503,"retry":2,"extra":true}',
            '{"status":"503","retry":2}',
            'answer: {"status":503,"retry":2}',
            '{"status":503}',
        ):
            with self.subTest(text=text):
                self.assertFalse(evaluate_json_case(case, text)["passed"])


class ToolEvaluationTests(unittest.TestCase):
    def test_tool_result_must_be_reflected_in_final_answer(self):
        case = {
            "tool": "add",
            "arguments": {"a": 9, "b": 7},
            "tool_result": {"result": 16},
            "expected": {"result": 16},
        }
        valid = [{"name": "add", "arguments": {"a": 9, "b": 7}}]
        self.assertTrue(evaluate_tool_case(case, valid, '{"result":16}')["passed"])
        self.assertFalse(evaluate_tool_case(case, valid, '{"result":15}')["passed"])

    def test_rejects_unknown_tool_bad_arguments_extra_keys_and_wrong_count(self):
        case = {
            "tool": "get_ticket",
            "arguments": {"id": "T-41"},
            "tool_result": {"id": "T-41", "state": "open"},
            "expected": {"id": "T-41", "state": "open"},
        }
        malformed_calls = (
            [{"name": "shell", "arguments": {"cmd": "whoami"}}],
            [{"name": "get_ticket", "arguments": {"id": 41}}],
            [{"name": "get_ticket", "arguments": {"id": "T-41", "x": 1}}],
            [],
            [
                {"name": "get_ticket", "arguments": {"id": "T-41"}},
                {"name": "get_ticket", "arguments": {"id": "T-41"}},
            ],
        )
        for calls in malformed_calls:
            with self.subTest(calls=calls):
                result = evaluate_tool_case(case, calls, '{"id":"T-41","state":"open"}')
                self.assertFalse(result["passed"])

    def test_no_tool_case_rejects_unnecessary_call(self):
        case = {"tool": None, "expected_text": "ありがとう"}
        self.assertTrue(evaluate_tool_case(case, [], " ありがとう ")["passed"])
        self.assertFalse(
            evaluate_tool_case(
                case, [{"name": "add", "arguments": {"a": 1, "b": 1}}], "ありがとう"
            )["passed"]
        )


class RunAndCompareTests(unittest.TestCase):
    def test_cli_rejects_arbitrary_manifest_path(self):
        with self.assertRaises(SystemExit) as raised:
            main(["benchmark-tools", "--manifest", "/etc/passwd"])
        self.assertEqual(raised.exception.code, 2)

    def test_summary_does_not_turn_unmeasured_cases_into_passes(self):
        summary = summarize(
            [
                {"case_id": "J01", "execution_status": "SUCCESS", "passed": True, "elapsed_ms": 10},
                {"case_id": "J02", "execution_status": "NOT_RUN", "passed": None, "elapsed_ms": None},
            ],
            run_id="r1",
            started_at="2027-01-01T00:00:00Z",
            finished_at="2027-01-01T00:00:01Z",
            identity={"model": "lfm3", "digest": "sha256:abc"},
        )
        self.assertEqual(summary["counts"], {"passed": 1, "failed": 0, "not_run": 1})
        self.assertEqual(summary["evaluation_status"], "INCONCLUSIVE")
        self.assertEqual(summary["execution_status"], "PARTIAL")

    def test_manifest_rejects_unknown_fields(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as directory:
            manifest = Path(directory) / "manifest.json"
            manifest.write_text('{"suite_id":"tools","unexpected":true}', encoding="utf-8")
            with patch("benchmark_tools.MANIFEST", manifest), self.assertRaises(ValueError):
                load_manifest()

    def test_loopback_client_rejects_external_endpoint(self):
        for endpoint in (
            "http://localhost:11434",
            "http://192.0.2.1:11434",
            "https://127.0.0.1:11434",
            "http://127.0.0.1:11435",
        ):
            with self.subTest(endpoint=endpoint), self.assertRaises(ValueError):
                OllamaClient(endpoint, 1)

    def test_current_manifest_is_fixed_and_has_six_cases(self):
        manifest = load_manifest()
        self.assertEqual([case["id"] for case in manifest["cases"]], [
            "J01", "J02", "J03", "T01", "T02", "T03"
        ])
        self.assertIsNone(manifest["model"]["digest"])
        self.assertEqual(
            [case.get("expected", case.get("expected_text")) for case in manifest["cases"]],
            [
                {"team": "billing", "urgent": False},
                {"service": "api", "status": 503, "retry": 2},
                {"date": "2026-12-30", "id": "T-41", "assignee": None},
                {"id": "T-41", "state": "open"},
                {"result": 16},
                "ありがとう",
            ],
        )

    def test_manifest_rejects_policy_threshold_changes(self):
        manifest = json.loads(Path("benchmark-tools.json").read_text(encoding="utf-8"))
        manifest["policy"]["quality_pass_cases"] = 5
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as directory:
            path = Path(directory) / "manifest.json"
            path.write_text(json.dumps(manifest), encoding="utf-8")
            with patch("benchmark_tools.MANIFEST", path), self.assertRaises(ValueError):
                load_manifest()

    def test_manifest_rejects_changed_fixed_expected_value(self):
        manifest = json.loads(Path("benchmark-tools.json").read_text(encoding="utf-8"))
        manifest["cases"][0]["expected"]["team"] = "technical"
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as directory:
            path = Path(directory) / "manifest.json"
            path.write_text(json.dumps(manifest), encoding="utf-8")
            with patch("benchmark_tools.MANIFEST", path), self.assertRaises(ValueError):
                load_manifest()

    def test_digest_mismatch_is_rejected_without_model_call(self):
        client = OllamaClient("http://127.0.0.1:11434", 1)
        client.request = lambda path, payload=None, timeout=None: (
            {"models": [{"name": "lfm3:latest", "digest": "sha256:wrong"}]}
            if path == "/api/tags" else {"version": "test"}
        )
        with self.assertRaises(PermissionError):
            client.verify_identity(
                {"tag": "lfm3", "digest": "sha256:approved"}
            )

    def test_blocked_run_is_saved_as_not_run_and_report_can_be_rebuilt(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as directory:
            manifest = load_manifest()
            path = record_blocked_run(Path(directory), manifest, "model is not installed", run_id="blocked")
            summary = json.loads((path / "summary.json").read_text(encoding="utf-8"))
            details = [
                json.loads(line)
                for line in (path / "details.jsonl").read_text(encoding="utf-8").splitlines()
            ]
            self.assertEqual(summary["execution_status"], "BLOCKED")
            self.assertEqual(summary["evaluation_status"], "NOT_EVALUATED")
            self.assertEqual(summary["counts"]["not_run"], 6)
            self.assertEqual(summary["identity"]["conditions"]["context_length"], 8192)
            self.assertIsNotNone(summary["identity"]["host"]["host"])
            report = render_report(summary, details)
            self.assertIn("NOT_EVALUATED", report)
            self.assertIn("model is not installed", report)

    def test_summary_does_not_call_unscored_case_a_failure(self):
        details = [
            {"case_id": f"C{i}", "execution_status": "SUCCESS", "passed": True, "elapsed_ms": 1}
            for i in range(5)
        ]
        details.append({"case_id": "C6", "execution_status": "SUCCESS", "passed": None, "elapsed_ms": 1})
        summary = summarize(
            details, run_id="r3", started_at="start", finished_at="end", identity={}
        )
        self.assertEqual(summary["execution_status"], "SUCCESS")
        self.assertEqual(summary["evaluation_status"], "INCONCLUSIVE")

    def test_summary_aggregates_available_token_rates_without_filling_unknowns(self):
        summary = summarize(
            [
                {
                    "case_id": "J01", "execution_status": "SUCCESS", "passed": True, "elapsed_ms": 100,
                    "metrics": {
                        "input_tokens": 10, "output_tokens": 4,
                        "prompt_processing_seconds": 2.0, "output_processing_seconds": 2.0,
                        "model_load_seconds": 1.0,
                    },
                },
                *[
                    {"case_id": f"C{i}", "execution_status": "SUCCESS", "passed": True, "elapsed_ms": 100}
                    for i in range(2, 7)
                ],
            ],
            run_id="metrics",
            started_at="start",
            finished_at="end",
            identity={"benchmark_commit": "abc", "dataset_hash": "d", "policy_hash": "p"},
        )
        self.assertEqual(summary["metrics"]["input_tokens_per_second"], 5.0)
        self.assertEqual(summary["metrics"]["output_tokens_per_second"], 2.0)
        self.assertEqual(summary["metrics"]["prompt_processing_seconds"], 2.0)
        self.assertEqual(summary["metrics"]["model_load_seconds"], 1.0)
        self.assertEqual(summary["benchmark_commit"], "abc")

    def test_resource_guard_stops_on_low_memory_or_continuous_swap_growth(self):
        minimum = 8 * 1024**3
        self.assertEqual(
            resource_stop_reason({"mem_available_bytes": minimum - 1}, None, 100, minimum),
            "MemAvailable fell below the safety threshold",
        )
        self.assertEqual(
            resource_stop_reason({"mem_available_bytes": minimum}, 100, 99, minimum),
            "swap use increased continuously",
        )
        self.assertEqual(
            resource_stop_reason({"mem_available_bytes": minimum}, 99, 98, minimum),
            "swap use increased continuously",
        )

    def test_summary_requires_all_six_measured_for_evaluation(self):
        details = [
            {"case_id": f"J{i}", "execution_status": "SUCCESS", "passed": True, "elapsed_ms": 1}
            for i in range(1, 6)
        ]
        details.append({"case_id": "T03", "execution_status": "ERROR", "passed": None, "elapsed_ms": None})
        summary = summarize(
            details, run_id="r2", started_at="start", finished_at="end", identity={}
        )
        self.assertEqual(summary["execution_status"], "PARTIAL")
        self.assertEqual(summary["evaluation_status"], "INCONCLUSIVE")

    def test_complete_measurement_with_bad_model_output_is_successful_execution_and_fail(self):
        details = [
            {
                "case_id": f"C{i}",
                "execution_status": "SUCCESS",
                "passed": i != 3,
                "elapsed_ms": 20,
            }
            for i in range(1, 7)
        ]
        summary = summarize(
            details, run_id="bad-model", started_at="start", finished_at="end", identity={}
        )
        self.assertEqual(summary["execution_status"], "SUCCESS")
        self.assertEqual(summary["evaluation_status"], "FAIL")
        self.assertEqual(summary["counts"], {"passed": 5, "failed": 1, "not_run": 0})

    def test_save_run_refuses_overwrite_and_compare_reports_missing_baseline(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            summary = {
                "run_id": "r1",
                "execution_status": "SUCCESS",
                "evaluation_status": "PASS",
                "counts": {"passed": 0, "failed": 0, "not_run": 0},
                "metrics": {
                    "p50_ms": None, "p95_ms": None, "cpu": "UNKNOWN", "ram_bytes": None,
                    "input_tokens_per_second": None, "output_tokens_per_second": None,
                    "prompt_processing_seconds": None, "model_load_seconds": None,
                },
            }
            save_run(root, "r1", summary, [])
            with self.assertRaises(FileExistsError):
                save_run(root, "r1", summary, [])
            self.assertEqual(compare_runs(summary, None)["status"], "NO_BASELINE")

    def test_compare_marks_different_conditions_as_reference_only(self):
        latest = {
            "run_id": "new",
            "evaluation_status": "PASS",
            "metrics": {"p50_ms": 10},
            "comparison_identity": {"dataset_hash": "a", "backend": "CPU"},
        }
        baseline = {
            "run_id": "old",
            "evaluation_status": "FAIL",
            "metrics": {"p50_ms": 20},
            "comparison_identity": {"dataset_hash": "b", "backend": "GPU"},
        }
        result = compare_runs(latest, baseline)
        self.assertEqual(result["status"], "REFERENCE_ONLY")
        self.assertFalse(result["performance_regression_judged"])

    def test_comparable_runs_allow_offline_performance_comparison(self):
        identity = {"dataset_hash": "d", "policy_hash": "p", "runtime": "ollama"}
        result = compare_runs(
            {
                "run_id": "new",
                "comparison_identity": identity,
                "evaluation_status": "PASS",
                "counts": {"passed": 6, "failed": 0, "not_run": 0},
                "metrics": {"p50_ms": 10, "p95_ms": 20},
            },
            {
                "run_id": "old",
                "comparison_identity": dict(identity),
                "evaluation_status": "FAIL",
                "counts": {"passed": 4, "failed": 2, "not_run": 0},
                "metrics": {"p50_ms": 20, "p95_ms": 30},
            },
        )
        self.assertEqual(result["status"], "COMPARABLE")
        self.assertTrue(result["performance_regression_judged"])
        self.assertEqual(result["latency"]["p50_ms"]["delta"], -10)
        self.assertEqual(result["quality"]["passed_cases_delta"], 2)

    def test_mock_suite_runs_all_cases_once_and_excludes_warmup(self):
        manifest = load_manifest()

        class FixtureClient:
            def __init__(self):
                self.case_calls = 0
                self.calls = []

            def chat(self, payload, timeout=None):
                self.calls.append(payload)
                if len(self.calls) == 1:
                    return {"message": {"content": "OK"}}
                self.case_calls += 1
                messages = payload["messages"]
                user = next(item["content"] for item in messages if item["role"] == "user")
                case = next(case for case in manifest["cases"] if case["prompt"] == user)
                if case["id"] in {"T01", "T02"} and not any(
                    message.get("role") == "tool" for message in messages
                ):
                    return {
                        "message": {
                            "content": "",
                            "tool_calls": [{
                                "function": {"name": case["tool"], "arguments": case["arguments"]}
                            }],
                        }
                    }
                if case["id"] == "T03":
                    return {"message": {"content": "ありがとう"}}
                return {"message": {"content": json.dumps(case["expected"], ensure_ascii=False)}}

        client = FixtureClient()
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as directory:
            with patch("benchmark_tools._preflight", return_value={"host": {"ollama_version": "test"}}):
                code = _run_suite(manifest, client, Path(directory))
            run_dirs = list(Path(directory).iterdir())
            self.assertEqual(code, 0)
            self.assertEqual(len(run_dirs), 1)
            summary = json.loads((run_dirs[0] / "summary.json").read_text(encoding="utf-8"))
            details = (run_dirs[0] / "details.jsonl").read_text(encoding="utf-8").splitlines()
            self.assertEqual(summary["execution_status"], "SUCCESS")
            self.assertEqual(summary["evaluation_status"], "PASS")
            self.assertEqual(summary["counts"]["passed"], 6)
            self.assertEqual(len(details), 6)
            self.assertEqual(client.case_calls, 8)  # six cases plus second turns for T01/T02
            self.assertEqual(len(client.calls), 9)  # one warmup excluded from details

    def test_task_timeout_is_recorded_without_retry(self):
        manifest = load_manifest()

        class TimeoutClient:
            def __init__(self):
                self.calls = 0

            def chat(self, payload, timeout=None):
                self.calls += 1
                if self.calls == 2:
                    raise TimeoutError("fixture timeout")
                return {"message": {"content": "ありがとう"}}

        client = TimeoutClient()
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as directory:
            with patch("benchmark_tools._preflight", return_value={"host": {"ollama_version": "test"}}):
                code = _run_suite(manifest, client, Path(directory))
            self.assertEqual(code, 2)
            self.assertEqual(client.calls, 7)  # warmup + one attempt per case
            run_dir = next(Path(directory).iterdir())
            summary = json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["execution_status"], "PARTIAL")
            self.assertEqual(summary["evaluation_status"], "INCONCLUSIVE")

    def test_second_tool_call_is_rejected_before_a_second_mock_execution(self):
        manifest = load_manifest()
        case = next(item for item in manifest["cases"] if item["id"] == "T01")

        class RepeatClient:
            def __init__(self):
                self.calls = 0
                self.tool_results_added = 0

            def chat(self, payload, timeout=None):
                self.calls += 1
                if self.calls == 1:
                    return {
                        "message": {
                            "content": "",
                            "tool_calls": [{
                                "function": {"name": "get_ticket", "arguments": {"id": "T-41"}}
                            }],
                        }
                    }
                if any(message.get("role") == "tool" for message in payload["messages"]):
                    self.tool_results_added += 1
                return {
                    "message": {
                        "content": "",
                        "tool_calls": [{
                            "function": {"name": "get_ticket", "arguments": {"id": "T-41"}}
                        }],
                    }
                }

        client = RepeatClient()
        with self.assertRaisesRegex(ValueError, "TOOL_CALL_COUNT"):
            _ollama_case(client, manifest, case)
        self.assertEqual(client.calls, 2)
        self.assertEqual(client.tool_results_added, 1)


if __name__ == "__main__":
    unittest.main()
