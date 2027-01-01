import hashlib
import io
import json
import math
import os
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ollama-systemone" / "src"))

import decision_benchmark
import benchmark_tools
from decision_benchmark import (
    _save_decision_run,
    _start_server,
    _usage_judgment,
    _verify_model,
    evaluate_answer,
    load_decision_config,
    request_json,
    run_decision_suite,
    smoke_gate,
)
from benchmark_tools import compare_runs, main as benchmark_main
from systemone_bench.decision_metrics import (
    EVALUATION_CONTRACT_VERSION,
    answer_confidence,
    answer_value,
    correct,
    parse_thresholds,
    summarize_provider,
    summarize_typed,
    validate_confidence,
)


class SharedDecisionMetricsTests(unittest.TestCase):
    def test_provider_scoring_functions_are_available_without_runtime_dependencies(self):
        self.assertEqual(answer_value({"choice": "review"}, "choice"), "review")
        self.assertTrue(correct("review", "review", "choice"))
        self.assertEqual(answer_confidence({"confidence": 0.8}, "choice"), 0.8)
        self.assertEqual(parse_thresholds("0.50,0.90"), [0.5, 0.9])

    def test_provider_summary_counts_requests_not_decisions_for_latency(self):
        rows = [
            {
                "model": "fixture",
                "case_id": "multi",
                "pass": 1,
                "latency_ms": 80.0,
                "expected": "review",
                "prediction": "review",
                "correct": True,
                "confidence": 0.9,
            },
            {
                "model": "fixture",
                "case_id": "multi",
                "pass": 1,
                "latency_ms": 80.0,
                "expected": "planning",
                "prediction": "implementation",
                "correct": False,
                "confidence": 0.8,
            },
        ]
        result = summarize_provider(rows, "fixture", [0.5, 0.9])
        self.assertEqual(result["requests"], 1)
        self.assertEqual(result["decisions"], 2)
        self.assertEqual(result["thresholds"]["0.5"]["coverage"], 1.0)
        self.assertEqual(result["thresholds"]["0.5"]["accepted_errors"], 1)
        self.assertEqual(result["thresholds"]["0.9"]["coverage"], 0.5)


class DecisionContractTests(unittest.TestCase):
    def test_resolve_under_roots_accepts_expected_file_inside_allowed_root(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory) / "models"
            root.mkdir()
            model = root / "d1-2B-Q8_0.gguf"
            model.write_bytes(b"model")
            resolver = getattr(decision_benchmark, "_resolve_under_roots", None)
            self.assertTrue(callable(resolver), "canonical file resolver must exist")
            self.assertEqual(
                resolver(model, (root,), expected_name="d1-2B-Q8_0.gguf"),
                model.resolve(),
            )

    def test_resolve_under_roots_skips_missing_allowed_root(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory) / "models"
            root.mkdir()
            model = root / "d1-2B-Q8_0.gguf"
            model.write_bytes(b"model")
            missing_root = Path(temporary_directory) / "not-installed"
            resolver = getattr(decision_benchmark, "_resolve_under_roots", None)
            self.assertTrue(callable(resolver), "canonical file resolver must exist")
            self.assertEqual(
                resolver(
                    model,
                    (missing_root, root),
                    expected_name="d1-2B-Q8_0.gguf",
                ),
                model.resolve(),
            )

    def test_resolve_under_roots_rejects_path_traversal_outside_root(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory) / "models"
            root.mkdir()
            outside = Path(temporary_directory) / "d1-2B-Q8_0.gguf"
            outside.write_bytes(b"outside")
            path = root / ".." / outside.name
            resolver = getattr(decision_benchmark, "_resolve_under_roots", None)
            self.assertTrue(callable(resolver), "canonical file resolver must exist")
            with self.assertRaises(PermissionError):
                resolver(path, (root,), expected_name=outside.name)

    def test_resolve_under_roots_rejects_symlink_escape(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory) / "models"
            root.mkdir()
            outside = Path(temporary_directory) / "d1-2B-Q8_0.gguf"
            outside.write_bytes(b"outside")
            link = root / outside.name
            link.symlink_to(outside)
            resolver = getattr(decision_benchmark, "_resolve_under_roots", None)
            self.assertTrue(callable(resolver), "canonical file resolver must exist")
            with self.assertRaises(PermissionError):
                resolver(link, (root,), expected_name=outside.name)

    def test_resolve_under_roots_rejects_unexpected_basename(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory) / "models"
            root.mkdir()
            path = root / "other.gguf"
            path.write_bytes(b"model")
            resolver = getattr(decision_benchmark, "_resolve_under_roots", None)
            self.assertTrue(callable(resolver), "canonical file resolver must exist")
            with self.assertRaises(PermissionError):
                resolver(path, (root,), expected_name="d1-2B-Q8_0.gguf")

    def test_runtime_binary_requires_matching_sha256_before_version_probe(self):
        for digest in (None, "not-a-sha256", "0" * 64):
            with self.subTest(digest=digest), tempfile.TemporaryDirectory() as temporary_directory:
                config = self._approved_fixture_config(temporary_directory)
                config["runtime"]["server_binary_sha256"] = digest
                with (
                    patch("decision_benchmark.subprocess.run") as version_probe,
                    patch("decision_benchmark._resource_state", return_value={
                        "mem_available_bytes": 32 * 1024**3,
                        "swap_used_bytes": 0,
                    }),
                ):
                    version_probe.return_value.stdout = "llama.cpp b13377\n"
                    with self.assertRaisesRegex(PermissionError, "Runtime binary SHA-256"):
                        _verify_model(config["models"][0], config["runtime"])
                    version_probe.assert_not_called()

    def test_health_check_stops_at_fixed_poll_attempt_limit(self):
        limit = getattr(decision_benchmark, "MAX_HEALTH_POLL_ATTEMPTS", None)
        self.assertEqual(limit, 4500, "health polling must have a fixed maximum")
        attempts = 0

        class UnhealthyConnection:
            def request(self, method, path):
                raise OSError("fixture endpoint is not ready")

            def abort(self):
                pass

            def close(self):
                pass

            def close_deadline_socket(self):
                pass

        def new_connection(*args, **kwargs):
            nonlocal attempts
            attempts += 1
            return UnhealthyConnection()

        def monotonic():
            return 10001 if attempts >= 4 else 0

        process = type("RunningProcess", (), {"poll": lambda self: None})()
        with (
            patch.object(
                benchmark_tools,
                "_DeadlineHTTPConnection",
                side_effect=new_connection,
            ),
            patch.object(decision_benchmark, "_resource_state", return_value={
                "mem_available_bytes": 32 * 1024**3,
                "swap_used_bytes": 0,
            }),
            patch.object(decision_benchmark.time, "monotonic", side_effect=monotonic),
            patch.object(decision_benchmark.time, "sleep"),
            patch.object(decision_benchmark, "MAX_HEALTH_POLL_ATTEMPTS", 3, create=True),
        ):
            with self.assertRaisesRegex(TimeoutError, "health check timed out"):
                decision_benchmark._wait_health(
                    "http://127.0.0.1:12345/v1/systemone",
                    process,
                    deadline=10000,
                )
        self.assertEqual(attempts, 3)

    def test_health_response_deadline_and_body_completion(self):
        class RunningProcess:
            def poll(self):
                return None

        cases = (
            ("complete", 0, 0, None, None),
            ("slow_headers", 0.05, 0, None, TimeoutError),
            ("slow_body", 0, 0.05, None, TimeoutError),
            ("incomplete_body", 0, 0, 20, ValueError),
        )
        for name, header_delay, body_delay, content_length, expected_error in cases:
            with self.subTest(name=name):
                server, thread, url = self._health_request(
                    header_delay=header_delay,
                    body_delay=body_delay,
                    content_length=content_length,
                )
                try:
                    with patch(
                        "decision_benchmark._resource_state",
                        return_value={
                            "mem_available_bytes": 32 * 1024**3,
                            "swap_used_bytes": 0,
                        },
                    ):
                        if expected_error is None:
                            decision_benchmark._wait_health(
                                url,
                                RunningProcess(),
                                deadline=time.monotonic() + 1,
                            )
                        else:
                            with self.assertRaises(expected_error):
                                decision_benchmark._wait_health(
                                    url,
                                    RunningProcess(),
                                    deadline=time.monotonic() + 0.02,
                                )
                finally:
                    server.shutdown()
                    server.server_close()
                    thread.join(timeout=1)

    def test_health_poll_timeout_retries_while_load_deadline_remains(self):
        polls = 0
        body = b"healthy"

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                nonlocal polls
                polls += 1
                if polls == 1:
                    time.sleep(0.15)
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                try:
                    self.wfile.write(body)
                except OSError:
                    pass

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        process = type("RunningProcess", (), {"poll": lambda self: None})()
        try:
            with patch(
                "decision_benchmark._resource_state",
                return_value={
                    "mem_available_bytes": 32 * 1024**3,
                    "swap_used_bytes": 0,
                },
            ):
                decision_benchmark._wait_health(
                    f"http://127.0.0.1:{server.server_port}/v1/systemone",
                    process,
                    deadline=time.monotonic() + 1,
                )
            self.assertEqual(polls, 2)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=1)

    def test_cli_rejects_results_paths_outside_root_and_symlink_escapes(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory) / "repo" / "results"
            outside = Path(temporary_directory) / "outside"
            output = io.StringIO()
            with (
                patch.object(benchmark_tools, "RESULTS_ROOT", root, create=True),
                redirect_stdout(output),
                redirect_stderr(output),
            ):
                code = benchmark_main(
                    ["benchmark-decision", "--results", str(outside)]
                )
            self.assertEqual(code, 2)
            self.assertFalse(outside.exists(), "CLI must reject an external results path before creating it")

            root.mkdir(parents=True)
            outside.mkdir()
            escape = root / "escape"
            escape.symlink_to(outside, target_is_directory=True)
            with (
                patch.object(benchmark_tools, "RESULTS_ROOT", root, create=True),
                redirect_stdout(output),
                redirect_stderr(output),
            ):
                code = benchmark_main(
                    ["benchmark-decision", "--results", str(escape / "runs")]
                )
            self.assertEqual(code, 2)
            self.assertFalse((outside / "runs").exists(), "CLI must reject a symlink escape before writing")

    def test_policy_coverage_rejects_decimal_value_rounded_to_085(self):
        config_path = Path(__file__).resolve().parents[1] / "benchmark-decision.json"
        config = load_decision_config(config_path)
        self.assertEqual(config["policy"]["golden_min_coverage"], 0.85)
        with tempfile.TemporaryDirectory() as temporary_directory:
            altered = Path(temporary_directory) / "config.json"
            text = config_path.read_text(encoding="utf-8").replace(
                '"golden_min_coverage": 0.85',
                '"golden_min_coverage": 0.8500000000000000000000000001',
            )
            altered.write_text(text, encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "policy"):
                load_decision_config(altered)

    def test_confidence_rejects_non_finite_and_out_of_range_values(self):
        for confidence in (float("nan"), float("inf"), -0.01, 1.01, True):
            with self.subTest(confidence=confidence), self.assertRaises(ValueError):
                validate_confidence(confidence)

    def test_answer_requires_expected_type_and_finite_confidence(self):
        question = {"type": "choice", "criteria": {"review": "Review"}}
        self.assertEqual(
            evaluate_answer(question, {"choice": "review", "confidence": 0.9}, "review")[
                "correct"
            ],
            True,
        )
        for answer in (
            {"choice": "review", "confidence": float("nan")},
            {"choice": "review", "confidence": 1.1},
            {"choice": True, "confidence": 0.9},
        ):
            with self.subTest(answer=answer), self.assertRaises(ValueError):
                evaluate_answer(question, answer, "review")

    def test_decimal_confidence_from_http_json_is_graded(self):
        body = b'{"answers":{"team":{"choice":"review","confidence":0.875}}}'
        server, thread, url = self._request(response_body=body)
        try:
            response = request_json(
                url,
                {},
                deadline=time.monotonic() + 1,
                timeout_seconds=1,
                max_response_bytes=1024,
            )
            answer = response["answers"]["team"]
            self.assertIs(type(answer["confidence"]), Decimal)
            self.assertEqual(
                evaluate_answer(
                    {"type": "choice", "criteria": {"review": "Review"}},
                    answer,
                    "review",
                )["confidence"],
                0.875,
            )
            score = evaluate_answer(
                {"type": "score"},
                {"score": Decimal("3.25"), "confidence": Decimal("0.875")},
                Decimal("3.25"),
            )
            self.assertTrue(score["correct"])
            self.assertEqual(score["confidence"], 0.875)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=1)

    def test_smoke_gate_requires_all_six_correct_and_latency_at_most_three_seconds(self):
        good = {
            "requests": 3,
            "decisions": 6,
            "completed": 6,
            "correct": 6,
            "schema_failures": 0,
            "warm_p50_ms": 3000,
        }
        self.assertTrue(smoke_gate(good)["passed"])
        self.assertEqual(smoke_gate(good)["golden"], "RUN")

        slow = dict(good, warm_p50_ms=3000.1)
        self.assertFalse(smoke_gate(slow)["passed"])
        self.assertEqual(smoke_gate(slow)["golden"], "NOT_RUN")
        wrong = dict(good, correct=5)
        self.assertFalse(smoke_gate(wrong)["passed"])

    def test_smoke_gate_reasons_report_the_failed_check_value(self):
        summary = {
            "requests": 2,
            "decisions": 6,
            "completed": 6,
            "correct": 6,
            "schema_failures": 0,
            "warm_p50_ms": 123,
        }

        result = smoke_gate(summary)

        self.assertIn("request_count failed (observed 2)", result["reasons"])

    def test_smoke_gate_blocks_golden_when_safety_stop_is_set(self):
        result = smoke_gate({
            "requests": 3,
            "decisions": 6,
            "schema_failures": 0,
            "completed": 6,
            "correct": 6,
            "warm_p50_ms": 100,
            "safety_stop_reason": "swap use increased continuously",
        })
        self.assertFalse(result["passed"])
        self.assertFalse(result["checks"]["safety_stop"])
        self.assertEqual(result["golden"], "NOT_RUN")

    def test_warmup_fixture_requires_two_nonempty_choice_criteria(self):
        config = load_decision_config(
            Path(__file__).resolve().parents[1] / "benchmark-decision.json"
        )
        valid_payload = {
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
        response = self._expected_response(config, valid_payload)
        self.assertTrue(
            evaluate_answer(
                valid_payload["questions"]["warmup"],
                response["answers"]["warmup"],
                "warmup",
            )["correct"]
        )
        invalid_payload = {
            **valid_payload,
            "questions": {"warmup": {"type": "choice", "instructions": "Warmup only."}},
        }
        with self.assertRaises(AssertionError):
            self._expected_response(config, invalid_payload)

    def test_final_swap_increase_can_trigger_safety_stop(self):
        question = {
            "type": "choice",
            "criteria": {"review": "Review the item."},
        }
        dataset = [{
            "id": "fixture",
            "state": {"task": "fixture"},
            "questions": {"item": question},
            "expected": {"item": "review"},
        }]
        healthy = {"mem_available_bytes": 32 * 1024**3, "swap_used_bytes": 10}
        resources = iter([
            healthy,
            {**healthy, "swap_used_bytes": 11},
            {**healthy, "swap_used_bytes": 12},
        ])
        with patch("decision_benchmark._resource_state", side_effect=lambda: next(resources)):
            _, summary = decision_benchmark._phase_rows(
                "fixture-model",
                "smoke",
                dataset,
                "http://127.0.0.1:1/v1/systemone",
                load_decision_config()["runtime"],
                time.monotonic() + 10,
                lambda *args, **kwargs: {
                    "answers": {"item": {"choice": "review", "confidence": 0.9}}
                },
            )
        self.assertEqual(summary["safety_stop_reason"], "swap use increased continuously")

    def test_final_low_memory_reason_is_not_overwritten_by_swap_growth(self):
        question = {
            "type": "choice",
            "criteria": {"review": "Review the item."},
        }
        dataset = [{
            "id": "fixture",
            "state": {"task": "fixture"},
            "questions": {"item": question},
            "expected": {"item": "review"},
        }]
        resources = iter([
            {"mem_available_bytes": 32 * 1024**3, "swap_used_bytes": 10},
            {"mem_available_bytes": 32 * 1024**3, "swap_used_bytes": 11},
            {"mem_available_bytes": 1, "swap_used_bytes": 12},
        ])
        with patch("decision_benchmark._resource_state", side_effect=lambda: next(resources)):
            _, summary = decision_benchmark._phase_rows(
                "fixture-model",
                "smoke",
                dataset,
                "http://127.0.0.1:1/v1/systemone",
                load_decision_config()["runtime"],
                time.monotonic() + 10,
                lambda *args, **kwargs: {
                    "answers": {"item": {"choice": "review", "confidence": 0.9}}
                },
            )
        self.assertEqual(
            summary["safety_stop_reason"],
            "MemAvailable is unknown or below 8 GiB",
        )

    def test_registry_defaults_to_exact_two_unapproved_models(self):
        config = load_decision_config(
            Path(__file__).resolve().parents[1] / "benchmark-decision.json"
        )
        self.assertEqual(
            {model["id"] for model in config["models"]},
            {"liquidai-d1-2b", "cloudflare-clef-2"},
        )
        self.assertTrue(all(not model["approved"] for model in config["models"]))
        self.assertTrue(all(model["sha256"] is None for model in config["models"]))

    def test_registry_rejects_duplicate_model_registration(self):
        config_path = Path(__file__).resolve().parents[1] / "benchmark-decision.json"
        config = json.loads(config_path.read_text(encoding="utf-8"))
        config["models"].append(dict(config["models"][0]))
        with tempfile.TemporaryDirectory() as temporary_directory:
            altered = Path(temporary_directory) / "config.json"
            altered.write_text(json.dumps(config), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "exactly the two registered models"):
                load_decision_config(altered)

    def test_confidence_rejects_decimal_values_just_outside_range(self):
        for confidence in (
            Decimal("1.0000000000000000000000000001"),
            Decimal("-0.0000000000000000000000000001"),
        ):
            with self.subTest(confidence=confidence), self.assertRaises(ValueError):
                validate_confidence(confidence)

    def _approved_fixture_config(self, temporary_directory):
        config = load_decision_config(
            Path(__file__).resolve().parents[1] / "benchmark-decision.json"
        )
        root_override = patch.dict(
            os.environ,
            {
                "SYSTEMONE_MODEL_ROOT": temporary_directory,
                "SYSTEMONE_RUNTIME_ROOTS": temporary_directory,
            },
        )
        root_override.start()
        self.addCleanup(root_override.stop)
        results_root_override = patch.object(
            benchmark_tools,
            "RESULTS_ROOT",
            Path(temporary_directory),
        )
        results_root_override.start()
        self.addCleanup(results_root_override.stop)
        resource_override = patch(
            "decision_benchmark._resource_state",
            return_value={
                "mem_available_bytes": 32 * 1024**3,
                "swap_used_bytes": 0,
            },
        )
        resource_override.start()
        self.addCleanup(resource_override.stop)
        model = config["models"][0]
        model_path = Path(temporary_directory) / model["model_file"]
        model_path.write_bytes(b"fixture-model-identity")
        model["model_path"] = str(model_path)
        model["sha256"] = hashlib.sha256(model_path.read_bytes()).hexdigest()
        model["revision"] = "fixture-revision"
        model["approved"] = True
        binary = Path(temporary_directory) / "llama-server"
        binary.write_text(
            "#!/bin/sh\n"
            "printf 'version: 0.0.0 (build 13377, commit fixture)\\n' >&2\n",
            encoding="utf-8",
        )
        binary.chmod(0o700)
        config["runtime"]["server_binary"] = str(binary)
        config["runtime"]["server_binary_sha256"] = hashlib.sha256(binary.read_bytes()).hexdigest()
        config["models"] = [model]
        return config

    def test_approved_fixture_uses_fixed_healthy_resources(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            with patch("decision_benchmark._resource_state", return_value={
                "mem_available_bytes": 1,
                "swap_used_bytes": 999,
            }):
                config = self._approved_fixture_config(temporary_directory)
                verified = _verify_model(config["models"][0], config["runtime"])
            self.assertEqual(
                verified["resources"],
                {"mem_available_bytes": 32 * 1024**3, "swap_used_bytes": 0},
            )

    def test_runtime_version_build_is_detected_from_stderr(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            config = self._approved_fixture_config(temporary_directory)
            with patch(
                "decision_benchmark.subprocess.run",
                return_value=SimpleNamespace(
                    stdout="",
                    stderr=(
                        "version: 0.0.0 (build 13377, commit fixture)\n"
                        "built with fixture compiler for fixture target\n"
                    ),
                ),
            ):
                verified = _verify_model(config["models"][0], config["runtime"])
            self.assertEqual(verified["build"], 13377)

    def test_server_launch_uses_resolved_verified_model_paths(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            config = load_decision_config(
                Path(__file__).resolve().parents[1] / "benchmark-decision.json"
            )
            root = Path(temporary_directory)
            actual = root / "actual"
            alias = root / "alias"
            actual.mkdir()
            alias.symlink_to(actual, target_is_directory=True)
            model = config["models"][1]
            model_path = actual / model["model_file"]
            mmproj_path = actual / model["mmproj_file"]
            model_path.write_bytes(b"fixture-model-identity")
            mmproj_path.write_bytes(b"fixture-mmproj-identity")
            model.update({
                "model_path": str(alias / model["model_file"]),
                "sha256": hashlib.sha256(model_path.read_bytes()).hexdigest(),
                "mmproj_path": str(alias / model["mmproj_file"]),
                "mmproj_sha256": hashlib.sha256(mmproj_path.read_bytes()).hexdigest(),
                "revision": "fixture-revision",
                "approved": True,
            })
            config["models"] = [model]
            binary = root / "llama-server"
            binary.write_text("#!/bin/sh\nprintf 'llama.cpp b13377\\n'\n", encoding="utf-8")
            binary.chmod(0o700)
            config["runtime"]["server_binary"] = str(binary)
            config["runtime"]["server_binary_sha256"] = hashlib.sha256(binary.read_bytes()).hexdigest()
            with (
                patch.dict(
                    os.environ,
                    {
                        "SYSTEMONE_MODEL_ROOT": str(root),
                        "SYSTEMONE_RUNTIME_ROOTS": str(root),
                    },
                ),
                patch("decision_benchmark._resource_state", return_value={
                    "mem_available_bytes": 32 * 1024**3,
                    "swap_used_bytes": 0,
                }),
                patch("decision_benchmark.subprocess.run") as version_probe,
                patch("decision_benchmark.subprocess.Popen") as popen,
                patch("decision_benchmark._reserve_port", return_value=8123),
            ):
                version_probe.return_value.stdout = ""
                version_probe.return_value.stderr = (
                    "version: 0.0.0 (build 13377, commit fixture)\n"
                )
                verified = _verify_model(model, config["runtime"])
                _start_server(model, config, verified)
            command = popen.call_args.args[0]
            self.assertEqual(command[command.index("-m") + 1], str(model_path.resolve()))
            self.assertEqual(
                command[command.index("--mmproj") + 1],
                str(mmproj_path.resolve()),
            )

    @staticmethod
    def _expected_response(config, payload):
        questions = payload["questions"]
        if "warmup" in questions:
            question = questions["warmup"]
            criteria = question.get("criteria") if isinstance(question, dict) else None
            if (
                not isinstance(question, dict)
                or question.get("type") != "choice"
                or not isinstance(criteria, dict)
                or len(criteria) != 2
                or any(not isinstance(label, str) or not label.strip() for label in criteria)
                or any(not isinstance(text, str) or not text.strip() for text in criteria.values())
                or "warmup" not in criteria
            ):
                raise AssertionError("warmup fixture requires two nonempty choice criteria")
            answer = {"choice": "warmup", "confidence": 0.9}
            evaluate_answer(question, answer, "warmup")
            return {"answers": {"warmup": answer}}
        state_key = json.dumps(payload["state"], sort_keys=True)
        for phase in ("smoke", "golden"):
            path = Path(__file__).resolve().parents[1] / config["datasets"][phase]["path"]
            for line in path.read_text(encoding="utf-8").splitlines():
                row = json.loads(line)
                if json.dumps(row["state"], sort_keys=True) == state_key:
                    answers = {}
                    for name, question in questions.items():
                        value = row["expected"][name]
                        if question["type"] == "noul":
                            # Official noul output: probability that the answer is true, no confidence.
                            answers[name] = {"noul": 0.99 if value else 0.01}
                            continue
                        answers[name] = {
                            "choice" if question["type"] == "choice" else question["type"]: value,
                            "confidence": 0.99,
                        }
                    return {"answers": answers}
        raise AssertionError("fixture request not found in a fixed dataset")

    def test_mock_smoke_gate_runs_golden_and_saves_deterministic_metrics(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            config = self._approved_fixture_config(temporary_directory)
            calls = 0

            def transport(url, payload, **kwargs):
                nonlocal calls
                calls += 1
                return self._expected_response(config, payload)

            results = Path(temporary_directory) / "results"
            code = run_decision_suite(config, results, transport=transport)
            self.assertEqual(code, 0)
            run_dir = next(results.iterdir())
            summary = json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["execution_status"], "SUCCESS")
            self.assertEqual(summary["evaluation_status"], "PASS")
            self.assertEqual(summary["quality_judgment"], "PROMISING")
            self.assertEqual(summary["phases"]["smoke"]["completed"], 6)
            self.assertEqual(summary["phases"]["golden"]["completed"], 50)
            self.assertEqual(summary["golden_thresholds"]["0.5"]["accepted_errors"], 0)
            self.assertEqual(summary["golden_thresholds"]["0.5"]["coverage"], 1.0)
            self.assertEqual(calls, 55)  # two excluded warmups plus 53 measured requests
            self.assertEqual(summary.get("measurement_source"), "fixture")
            self.assertEqual(compare_runs(summary, summary)["status"], "REFERENCE_ONLY")
            legacy = dict(summary)
            legacy.pop("measurement_source")
            self.assertEqual(compare_runs(legacy, legacy)["status"], "REFERENCE_ONLY")
            self.assertTrue((run_dir / "report.md").is_file())
            self.assertEqual(len((run_dir / "details.jsonl").read_text().splitlines()), 56)

    def test_api_accepts_independent_temporary_results_directory(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            config = load_decision_config(
                Path(__file__).resolve().parents[1] / "benchmark-decision.json"
            )
            results = Path(temporary_directory) / "independent-results"
            code = run_decision_suite(config, results, transport=lambda *args, **kwargs: {})
            self.assertEqual(code, 2)
            self.assertTrue(results.is_dir())
            self.assertEqual(len(list(results.iterdir())), 2)

    def test_cli_keeps_results_path_under_checkout_results_root(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            results = Path(temporary_directory) / "outside-results"
            self.assertEqual(decision_benchmark.main(["--results", str(results)]), 2)
            self.assertFalse(results.exists())

    def test_wrong_smoke_answer_is_saved_and_golden_is_not_run(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            config = self._approved_fixture_config(temporary_directory)

            def transport(url, payload, **kwargs):
                response = self._expected_response(config, payload)
                if payload["state"].get("ticket", "").startswith("I was charged"):
                    response["answers"]["team"]["choice"] = "technical"
                return response

            results = Path(temporary_directory) / "results"
            with patch("decision_benchmark.benchmark_tools._read_host", return_value={"host": "fixture"}):
                code = run_decision_suite(config, results, transport=transport)
            self.assertEqual(code, 0)
            summary = json.loads(next(results.iterdir()).joinpath("summary.json").read_text())
            self.assertEqual(summary["execution_status"], "SUCCESS")
            self.assertEqual(summary["evaluation_status"], "FAIL")
            self.assertEqual(summary["phases"]["smoke"]["correct"], 5)
            self.assertEqual(summary["phases"]["golden"]["status"], "NOT_RUN")
            self.assertEqual(summary["counts"]["not_run"], 50)

    def test_smoke_schema_failure_is_recorded_and_blocks_golden(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            config = self._approved_fixture_config(temporary_directory)

            def transport(url, payload, **kwargs):
                response = self._expected_response(config, payload)
                if payload["state"].get("ticket", "").startswith("I was charged"):
                    response["answers"].pop("refund")
                return response

            results = Path(temporary_directory) / "results"
            with patch("decision_benchmark.benchmark_tools._read_host", return_value={"host": "fixture"}):
                code = run_decision_suite(config, results, transport=transport)
            self.assertEqual(code, 2)
            summary = json.loads(next(results.iterdir()).joinpath("summary.json").read_text())
            self.assertEqual(summary["execution_status"], "PARTIAL")
            self.assertEqual(summary["evaluation_status"], "INCONCLUSIVE")
            self.assertEqual(summary["quality_judgment"], "INCONCLUSIVE")
            self.assertEqual(summary["phases"]["smoke"]["schema_failures"], 1)
            self.assertEqual(summary["phases"]["golden"]["status"], "NOT_RUN")
            self.assertTrue(
                all(
                    row["failure_code"] == "SMOKE_GATE_FAILED"
                    for row in map(json.loads, (next(results.iterdir()) / "details.jsonl").read_text().splitlines())
                    if row["phase"] == "golden"
                )
            )

    def test_complete_but_wrong_golden_result_is_saved_as_model_failure(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            config = self._approved_fixture_config(temporary_directory)

            def transport(url, payload, **kwargs):
                response = self._expected_response(config, payload)
                if payload["state"].get("task", "").startswith("Implement"):
                    for answer in response["answers"].values():
                        if "choice" in answer:
                            answer["choice"] = "documentation"
                return response

            results = Path(temporary_directory) / "results"
            with patch("decision_benchmark.benchmark_tools._read_host", return_value={"host": "fixture"}):
                code = run_decision_suite(config, results, transport=transport)
            self.assertEqual(code, 0)
            summary = json.loads(next(results.iterdir()).joinpath("summary.json").read_text())
            self.assertEqual(summary["execution_status"], "SUCCESS")
            self.assertEqual(summary["evaluation_status"], "FAIL")
            self.assertEqual(summary["quality_judgment"], "NOT_PROMISING")
            self.assertEqual(summary["phases"]["golden"]["completed"], 50)
            self.assertTrue(
                all(item["accepted_errors"] > 0 for item in summary["golden_thresholds"].values())
            )

    def test_slow_smoke_is_not_promising_synchronously_or_claimed_for_async_quality(self):
        judgment = _usage_judgment({
            "correct": 6,
            "schema_failures": 0,
            "timeouts": 0,
            "warm_p50_ms": 3000.1,
        })
        self.assertEqual(judgment["synchronous"], "NOT_PROMISING")
        self.assertEqual(judgment["asynchronous"], "INCONCLUSIVE")
        self.assertEqual(judgment["production_adoption"], "NOT_DECIDED")

    def test_slow_golden_is_not_promising_in_usage_or_overall_judgment(self):
        judgment = _usage_judgment(
            {
                "correct": 6,
                "completed": 6,
                "schema_failures": 0,
                "timeouts": 0,
                "warm_p50_ms": 100,
            },
            {
                "completed": 50,
                "schema_failures": 0,
                "timeouts": 0,
                "warm_p50_ms": 3000.1,
                "thresholds": {
                    "0.5": {
                        "accepted": 50,
                        "accepted_errors": 0,
                        "coverage": 1.0,
                        "accuracy": 1.0,
                    },
                },
            },
        )
        self.assertEqual(judgment["synchronous"], "NOT_PROMISING")
        self.assertEqual(judgment["asynchronous"], "NOT_PROMISING")

    def test_slow_golden_summary_and_usage_judgments_agree(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            config = self._approved_fixture_config(temporary_directory)
            results = Path(temporary_directory) / "results"

            def phase_rows(model_id, phase, dataset, *args, **kwargs):
                count = 6 if phase == "smoke" else 50
                rows = [
                    {
                        "model": model_id,
                        "case_id": f"{phase}-{index}",
                        "phase": phase,
                        "pass": 1,
                        "correct": True,
                        "expected": "review",
                        "prediction": "review",
                        "confidence": 0.99,
                        "latency_ms": 100,
                        "execution_status": "SUCCESS",
                    }
                    for index in range(count)
                ]
                summary = {
                    "requests": 3 if phase == "smoke" else 50,
                    "decisions": count,
                    "schema_failures": 0,
                    "timeouts": 0,
                    "completed": count,
                    "correct": count,
                    "warm_p50_ms": 100 if phase == "smoke" else 3000.1,
                    "safety_stop_reason": None,
                    "thresholds": (
                        {
                            "0.5": {
                                "accepted": 50,
                                "accepted_errors": 0,
                                "coverage": 1.0,
                                "accuracy": 1.0,
                            },
                        }
                        if phase == "golden"
                        else {}
                    ),
                }
                return rows, summary

            with (
                patch("decision_benchmark.benchmark_tools._read_host", return_value={"host": "fixture"}),
                patch("decision_benchmark._resource_state", return_value={
                    "mem_available_bytes": 32 * 1024**3,
                    "swap_used_bytes": 0,
                }),
                patch("decision_benchmark._phase_rows", side_effect=phase_rows),
            ):
                self.assertEqual(
                    run_decision_suite(
                        config,
                        results,
                        transport=lambda *args, **kwargs: {"answers": {"warmup": {}}},
                    ),
                    0,
                )
            summary = json.loads(next(results.iterdir()).joinpath("summary.json").read_text())
            self.assertEqual(summary["evaluation_status"], "FAIL")
            self.assertEqual(summary["usage_judgment"]["synchronous"], "NOT_PROMISING")
            self.assertEqual(summary["usage_judgment"]["asynchronous"], "NOT_PROMISING")

    def test_late_mock_response_is_timeout_and_is_never_scored_or_retried(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            config = self._approved_fixture_config(temporary_directory)
            config["runtime"]["request_timeout_seconds"] = 0.01
            calls = 0

            def transport(url, payload, **kwargs):
                nonlocal calls
                calls += 1
                if "warmup" not in payload["questions"] and calls == 2:
                    time.sleep(0.02)
                return self._expected_response(config, payload)

            results = Path(temporary_directory) / "results"
            with patch("decision_benchmark.benchmark_tools._read_host", return_value={"host": "fixture"}):
                code = run_decision_suite(config, results, transport=transport)
            self.assertEqual(code, 2)
            self.assertEqual(calls, 4)  # one warmup plus exactly three requests; no retry
            summary = json.loads(next(results.iterdir()).joinpath("summary.json").read_text())
            self.assertEqual(summary["execution_status"], "PARTIAL")
            self.assertEqual(summary["evaluation_status"], "INCONCLUSIVE")
            self.assertEqual(summary["phases"]["smoke"]["timeouts"], 1)
            self.assertEqual(summary["phases"]["smoke"]["completed"], 4)
            self.assertEqual(summary["phases"]["golden"]["status"], "NOT_RUN")

    def test_one_blocked_model_does_not_prevent_other_model_evaluation(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            config = self._approved_fixture_config(temporary_directory)
            blocked = load_decision_config(
                Path(__file__).resolve().parents[1] / "benchmark-decision.json"
            )["models"][1]
            config["models"].append(blocked)
            results = Path(temporary_directory) / "results"
            with patch("decision_benchmark.benchmark_tools._read_host", return_value={"host": "fixture"}):
                code = run_decision_suite(
                    config,
                    results,
                    transport=lambda url, payload, **kwargs: self._expected_response(config, payload),
                )
            self.assertEqual(code, 2)
            summaries = [
                json.loads(path.joinpath("summary.json").read_text())
                for path in results.iterdir()
            ]
            statuses = {item["execution_status"] for item in summaries}
            self.assertEqual(statuses, {"SUCCESS", "BLOCKED"})

    def test_decision_run_directory_is_never_overwritten(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            summary = {
                "run_id": "fixed-run",
                "identity": {
                    "model": {"model_id": "fixture"},
                    "runtime": "fixture",
                    "runtime_version": "fixture-v1",
                    "backend": "CPU",
                },
                "execution_status": "BLOCKED",
                "evaluation_status": "NOT_EVALUATED",
                "quality_judgment": "INCONCLUSIVE",
                "phases": {
                    "smoke": {"status": "NOT_RUN", "requests": 3, "expected": 6, "correct": 0, "failed": 0, "not_run": 6, "warm_p50_ms": None},
                    "golden": {"status": "NOT_RUN", "requests": 50, "expected": 50, "correct": 0, "failed": 0, "not_run": 50, "warm_p50_ms": None},
                },
            }
            results = Path(temporary_directory)
            _save_decision_run(results, summary, [])
            with self.assertRaises(FileExistsError):
                _save_decision_run(results, summary, [])

    def test_unapproved_models_are_blocked_and_saved_without_inference(self):
        config = load_decision_config(
            Path(__file__).resolve().parents[1] / "benchmark-decision.json"
        )
        with tempfile.TemporaryDirectory() as temporary_directory:
            results = Path(temporary_directory) / "results"
            def forbidden_transport(*args, **kwargs):
                raise AssertionError("unapproved model must not infer")
            with (
                patch("decision_benchmark.benchmark_tools._read_host", return_value={"host": "fixture"}),
                patch.object(benchmark_tools, "RESULTS_ROOT", Path(temporary_directory)),
            ):
                code = run_decision_suite(config, results, transport=forbidden_transport)
            self.assertEqual(code, 2)
            summaries = [
                json.loads(path.joinpath("summary.json").read_text())
                for path in results.iterdir()
            ]
            self.assertEqual(len(summaries), 2)
            self.assertTrue(all(item["execution_status"] == "BLOCKED" for item in summaries))
            self.assertTrue(all(item["evaluation_status"] == "NOT_EVALUATED" for item in summaries))

    def test_runtime_identity_mismatch_is_rejected_before_version_probe(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            config = self._approved_fixture_config(temporary_directory)
            model = config["models"][0]
            model["sha256"] = "0" * 64
            with self.assertRaisesRegex(PermissionError, "SHA-256 mismatch"):
                _verify_model(model, config["runtime"])

    def test_unsupported_llama_build_is_recorded_without_starting_inference(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            config = self._approved_fixture_config(temporary_directory)
            binary = Path(config["runtime"]["server_binary"])
            binary.write_text("#!/bin/sh\nprintf 'llama.cpp b13300\\n'\n", encoding="utf-8")
            binary.chmod(0o700)
            config["runtime"]["server_binary_sha256"] = hashlib.sha256(
                binary.read_bytes()
            ).hexdigest()
            results = Path(temporary_directory) / "results"

            def forbidden_transport(*args, **kwargs):
                raise AssertionError("unsupported runtime must not infer")

            with patch("decision_benchmark.benchmark_tools._read_host", return_value={"host": "fixture"}):
                code = run_decision_suite(config, results, transport=forbidden_transport)
            self.assertEqual(code, 2)
            summary = json.loads(next(results.iterdir()).joinpath("summary.json").read_text())
            self.assertEqual(summary["execution_status"], "UNSUPPORTED")
            self.assertEqual(summary["evaluation_status"], "NOT_EVALUATED")

    def test_low_memory_preflight_blocks_before_warmup(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            config = self._approved_fixture_config(temporary_directory)
            results = Path(temporary_directory) / "results"
            with (
                patch("decision_benchmark.benchmark_tools._read_host", return_value={"host": "fixture"}),
                patch("decision_benchmark._resource_state", return_value={
                    "mem_available_bytes": 7 * 1024**3,
                    "swap_used_bytes": 0,
                }),
            ):
                code = run_decision_suite(
                    config,
                    results,
                    transport=lambda *args, **kwargs: self.fail("low memory must block"),
                )
            self.assertEqual(code, 2)
            summary = json.loads(next(results.iterdir()).joinpath("summary.json").read_text())
            self.assertEqual(summary["execution_status"], "BLOCKED")
            self.assertIn("MemAvailable", summary["block_reason"])
            self.assertEqual(summary["phases"]["smoke"]["not_run"], 6)

    def test_continuous_swap_growth_stops_the_model_and_records_unrun_cases(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            config = self._approved_fixture_config(temporary_directory)
            results = Path(temporary_directory) / "results"
            states = iter([
                {"mem_available_bytes": 32 * 1024**3, "swap_used_bytes": 0},
                {"mem_available_bytes": 32 * 1024**3, "swap_used_bytes": 0},
                {"mem_available_bytes": 32 * 1024**3, "swap_used_bytes": 1},
                {"mem_available_bytes": 32 * 1024**3, "swap_used_bytes": 2},
                {"mem_available_bytes": 32 * 1024**3, "swap_used_bytes": 2},
            ])
            with (
                patch("decision_benchmark.benchmark_tools._read_host", return_value={"host": "fixture"}),
                patch("decision_benchmark._resource_state", side_effect=lambda: next(states)),
            ):
                code = run_decision_suite(
                    config,
                    results,
                    transport=lambda url, payload, **kwargs: self._expected_response(config, payload),
                )
            self.assertEqual(code, 2)
            summary = json.loads(next(results.iterdir()).joinpath("summary.json").read_text())
            self.assertEqual(summary["execution_status"], "BLOCKED")
            self.assertEqual(summary["phases"]["smoke"]["safety_stop_reason"], "swap use increased continuously")
            self.assertEqual(summary["phases"]["golden"]["status"], "NOT_RUN")

    def _request(
        self,
        response_status=200,
        response_body=b'{"answers":{}}',
        delay=0,
        *,
        header_delay=0,
        content_length=None,
    ):
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length", "0")))
                if header_delay:
                    time.sleep(header_delay)
                self.send_response(response_status)
                self.send_header(
                    "Content-Length",
                    str(len(response_body) if content_length is None else content_length),
                )
                if 300 <= response_status < 400:
                    self.send_header("Location", "http://example.com/")
                self.end_headers()
                if delay:
                    time.sleep(delay)
                try:
                    self.wfile.write(response_body)
                except BrokenPipeError:
                    pass

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return server, thread, f"http://127.0.0.1:{server.server_port}/v1/systemone"

    def _health_request(
        self,
        *,
        header_delay=0,
        body_delay=0,
        content_length=None,
    ):
        body = b"healthy"

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if header_delay:
                    time.sleep(header_delay)
                self.send_response(200)
                self.send_header(
                    "Content-Length",
                    str(len(body) if content_length is None else content_length),
                )
                self.end_headers()
                if body_delay:
                    time.sleep(body_delay)
                try:
                    self.wfile.write(body)
                except OSError:
                    pass

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return server, thread, f"http://127.0.0.1:{server.server_port}/v1/systemone"

    def test_request_refuses_redirect_and_oversized_body(self):
        for status, body, limit, error in (
            (302, b"redirect", 100, PermissionError),
            (200, b"x" * 9, 8, ValueError),
        ):
            server, thread, url = self._request(status, body)
            try:
                with self.subTest(status=status), self.assertRaises(error):
                    request_json(
                        url,
                        {},
                        deadline=time.monotonic() + 1,
                        timeout_seconds=1,
                        max_response_bytes=limit,
                    )
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=1)

    def test_request_uses_absolute_deadline_even_with_proxy_environment_set(self):
        server, thread, url = self._request(delay=0.1)
        try:
            with patch.dict(os.environ, {"HTTP_PROXY": "http://192.0.2.1:3128"}):
                with self.assertRaises(TimeoutError):
                    request_json(
                        url,
                        {},
                        deadline=time.monotonic() + 0.02,
                        timeout_seconds=1,
                        max_response_bytes=100,
                    )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=1)

    def test_request_deadline_bounds_slow_headers_and_body(self):
        for delay_kind in ("headers", "body"):
            server, thread, url = self._request(
                header_delay=0.05 if delay_kind == "headers" else 0,
                delay=0.05 if delay_kind == "body" else 0,
            )
            try:
                with self.subTest(delay_kind=delay_kind), self.assertRaises(TimeoutError):
                    request_json(
                        url,
                        {},
                        deadline=time.monotonic() + 0.01,
                        timeout_seconds=1,
                        max_response_bytes=100,
                    )
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=1)

    def test_request_rejects_incomplete_content_length_body(self):
        body = b'{"answers":{}}'
        server, thread, url = self._request(
            response_body=body,
            content_length=len(body) + 5,
        )
        try:
            with self.assertRaises((RuntimeError, ValueError, OSError)):
                request_json(
                    url,
                    {},
                    deadline=time.monotonic() + 1,
                    timeout_seconds=1,
                    max_response_bytes=100,
                )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=1)

    def test_request_rejects_non_loopback_before_connecting(self):
        with self.assertRaises(PermissionError):
            request_json(
                "http://example.com:80/v1/systemone",
                {},
                deadline=time.monotonic() + 1,
                timeout_seconds=1,
                max_response_bytes=100,
            )

    def test_phase_rows_counts_all_decisions_after_safety_stop(self):
        question = {"type": "choice", "criteria": {"review": "Review"}}
        dataset = [
            {
                "id": f"case-{index}",
                "state": {},
                "questions": {"first": question, "second": question},
                "expected": {"first": "review", "second": "review"},
            }
            for index in range(2)
        ]
        runtime = {
            "minimum_mem_available_bytes": 8 * 1024**3,
            "request_timeout_seconds": 1,
            "max_response_bytes": 1024,
        }

        with patch.object(
            decision_benchmark,
            "_resource_state",
            return_value={"mem_available_bytes": 1, "swap_used_bytes": 0},
        ):
            details, metrics = decision_benchmark._phase_rows(
                "fixture",
                "smoke",
                dataset,
                "http://127.0.0.1:11434/v1/systemone",
                runtime,
                time.monotonic() + 10,
                transport=None,
            )

        self.assertEqual(metrics["expected"], 4)
        self.assertEqual(metrics["not_run"], 4)
        self.assertEqual(len(details), 4)
        self.assertEqual(metrics["safety_stop_reason"], "MemAvailable is unknown or below 8 GiB")

    def test_phase_rows_records_wrapped_request_errors(self):
        question = {"type": "choice", "criteria": {"review": "Review"}}
        dataset = [
            {
                "id": "case-1",
                "state": {},
                "questions": {"first": question},
                "expected": {"first": "review"},
            }
        ]
        runtime = {
            "minimum_mem_available_bytes": 8 * 1024**3,
            "request_timeout_seconds": 1,
            "max_response_bytes": 1024,
        }
        healthy_resources = {"mem_available_bytes": 32 * 1024**3, "swap_used_bytes": 0}

        with (
            patch.object(decision_benchmark, "_resource_state", return_value=healthy_resources),
            patch.object(
                decision_benchmark,
                "request_json",
                side_effect=RuntimeError("local runtime request failed: OSError"),
            ),
        ):
            details, metrics = decision_benchmark._phase_rows(
                "fixture",
                "smoke",
                dataset,
                "http://127.0.0.1:11434/v1/systemone",
                runtime,
                time.monotonic() + 10,
                transport=None,
            )

        self.assertEqual(details[0]["failure_code"], "REQUEST_ERROR")
        self.assertEqual(metrics["timeouts"], 1)

    def test_compare_never_treats_different_suites_as_same_metric(self):
        latest = {
            "run_id": "decision",
            "suite_id": "systemone-decision-v1",
            "evaluation_status": "PASS",
            "metrics": {"p50_ms": 100},
            "comparison_identity": {"suite_id": "systemone-decision-v1"},
        }
        baseline = {
            "run_id": "tools",
            "suite_id": "lfm3-structured-tools-v1",
            "evaluation_status": "PASS",
            "metrics": {"p50_ms": 1},
            "comparison_identity": {"suite_id": "lfm3-structured-tools-v1"},
        }
        result = compare_runs(latest, baseline)
        self.assertEqual(result["status"], "REFERENCE_ONLY")
        self.assertFalse(result["performance_regression_judged"])
        self.assertIn("suite_id", result["differences"])

    def test_common_cli_registers_decision_suite_without_changing_tools_path(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            results = Path(temporary_directory) / "results"
            output = io.StringIO()
            with (
                patch.object(benchmark_tools, "RESULTS_ROOT", Path(temporary_directory)),
                redirect_stdout(output),
            ):
                code = benchmark_main(
                    ["benchmark-decision", "--results", str(results)]
                )
            self.assertEqual(code, 2)
            summaries = [
                json.loads(path.joinpath("summary.json").read_text())
                for path in results.iterdir()
            ]
            self.assertEqual(len(summaries), 2)
            self.assertTrue(all(item["suite_id"] == "systemone-decision-v1" for item in summaries))

    def test_common_benchmark_continues_decision_after_tools_block(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            with (
                patch.object(benchmark_tools, "RESULTS_ROOT", Path(temporary_directory)),
                patch("benchmark_tools._run_suite", return_value=2) as tools_run,
                patch("decision_benchmark.run_decision_suite", return_value=0) as decision_run,
            ):
                code = benchmark_main(["benchmark", "--results", temporary_directory])
            self.assertEqual(code, 2)
            tools_run.assert_called_once()
            decision_run.assert_called_once()

    def test_report_rebuilds_decision_report_from_saved_data(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            config = self._approved_fixture_config(temporary_directory)
            results = Path(temporary_directory) / "results"
            with patch("decision_benchmark.benchmark_tools._read_host", return_value={"host": "fixture"}):
                run_decision_suite(
                    config,
                    results,
                    transport=lambda url, payload, **kwargs: self._expected_response(config, payload),
                )
            run_dir = next(results.iterdir())
            (run_dir / "report.md").write_text("stale")
            output = io.StringIO()
            with redirect_stdout(output):
                code = benchmark_main(["report", "--results", str(results)])
            self.assertEqual(code, 0)
            self.assertIn("Decision benchmark report", (run_dir / "report.md").read_text())


class DecisionTypedEvaluationTests(unittest.TestCase):
    NOUL = {"type": "noul"}

    def test_noul_boundaries_select_true_at_half_and_derive_selected_probability(self):
        cases = [
            (0.0, False, 1.0),
            (0.1, False, 0.9),
            (0.5, True, 0.5),
            (0.9, True, 0.9),
            (1.0, True, 1.0),
        ]
        for probability, prediction, selected in cases:
            with self.subTest(probability=probability):
                row = evaluate_answer(self.NOUL, {"noul": probability}, prediction)
                self.assertEqual(row["prediction"], prediction)
                self.assertTrue(row["correct"])
                self.assertEqual(row["noul_probability"], probability)
                self.assertAlmostEqual(row["decision_probability"], selected)
                self.assertEqual(row["confidence_provenance"], "DERIVED_DECISION_PROBABILITY")
                self.assertIsNone(row["confidence"])

    def test_noul_correctness_uses_the_selected_answer(self):
        self.assertFalse(evaluate_answer(self.NOUL, {"noul": 0.9}, False)["correct"])
        self.assertTrue(evaluate_answer(self.NOUL, {"noul": 0.2}, False)["correct"])

    def test_noul_does_not_require_or_use_a_confidence_field(self):
        row = evaluate_answer(self.NOUL, {"noul": 0.75}, True)
        self.assertIsNone(row["confidence"])
        self.assertEqual(row["decision_probability"], 0.75)

    def test_noul_rejects_missing_null_string_bool_and_non_finite_values(self):
        bad_values = [None, "0.9", True, False, float("nan"), float("inf"), float("-inf"),
                      -0.01, 1.01, Decimal("NaN"), Decimal("Infinity")]
        for value in bad_values:
            with self.subTest(value=value), self.assertRaises(ValueError):
                evaluate_answer(self.NOUL, {"noul": value}, True)
        with self.subTest(missing=True), self.assertRaises(ValueError):
            evaluate_answer(self.NOUL, {}, True)

    def test_noul_expectation_must_be_boolean(self):
        with self.assertRaises(ValueError):
            evaluate_answer(self.NOUL, {"noul": 0.9}, None)

    def test_choice_without_confidence_is_still_rejected(self):
        question = {"type": "choice", "criteria": {"review": "Review"}}
        with self.assertRaisesRegex(ValueError, "confidence is required"):
            evaluate_answer(question, {"choice": "review"}, "review")
        row = evaluate_answer(question, {"choice": "review", "confidence": 0.8}, "review")
        self.assertEqual(row["confidence_provenance"], "NATIVE_CONFIDENCE")
        self.assertIsNone(row["decision_probability"])

    def test_provenance_groups_are_not_merged(self):
        rows = [
            {"model": "m", "case_id": "c1", "pass": 1, "latency_ms": 1.0, "type": "choice",
             "correct": True, "confidence": 0.95, "expected": "a", "prediction": "a",
             "confidence_provenance": "NATIVE_CONFIDENCE", "decision_probability": None},
            {"model": "m", "case_id": "c1", "pass": 1, "latency_ms": 1.0, "type": "noul",
             "correct": False, "confidence": None, "expected": True, "prediction": True,
             "confidence_provenance": "DERIVED_DECISION_PROBABILITY", "decision_probability": 0.6},
        ]
        typed = summarize_typed(rows, [0.5, 0.9], {"choice": 1, "noul": 1})
        native = typed["thresholds_by_provenance"]["NATIVE_CONFIDENCE"]
        derived = typed["thresholds_by_provenance"]["DERIVED_DECISION_PROBABILITY"]
        self.assertEqual(native["decisions"], 1)
        self.assertEqual(native["thresholds"]["0.9"]["accepted"], 1)
        self.assertEqual(derived["decisions"], 1)
        self.assertEqual(derived["thresholds"]["0.5"]["accepted"], 1)
        self.assertEqual(derived["thresholds"]["0.5"]["accepted_errors"], 1)
        self.assertEqual(derived["thresholds"]["0.9"]["accepted"], 0)
        self.assertEqual(typed["by_question_type"]["noul"]["provenance"], "DERIVED_DECISION_PROBABILITY")
        self.assertEqual(typed["by_question_type"]["choice"]["accuracy"], 1.0)

    def test_native_choice_results_match_the_existing_aggregation(self):
        rows = [
            {"model": "m", "case_id": f"c{i}", "pass": 1, "latency_ms": 10.0 + i, "type": "choice",
             "correct": i % 2 == 0, "confidence": 0.5 + i / 20, "expected": "a",
             "prediction": "a", "confidence_provenance": "NATIVE_CONFIDENCE",
             "decision_probability": None}
            for i in range(10)
        ]
        existing = summarize_provider(rows, "m", [0.5, 0.7, 0.9], expected_decisions=10)
        typed = summarize_typed(rows, [0.5, 0.7, 0.9], {"choice": 10})
        self.assertEqual(
            typed["thresholds_by_provenance"]["NATIVE_CONFIDENCE"]["thresholds"],
            {key: {k: v for k, v in value.items() if k != "escalation_rate"}
             for key, value in existing["thresholds"].items()},
        )

    def test_contract_version_and_legacy_report_are_recorded_explicitly(self):
        self.assertEqual(EVALUATION_CONTRACT_VERSION, "decision-typed-v2")
        legacy = {
            "run_id": "legacy", "execution_status": "PARTIAL", "evaluation_status": "INCONCLUSIVE",
            "identity": {"model": {"model_id": "m"}, "runtime": "llama.cpp",
                         "runtime_version": "b1", "backend": "CPU"},
            "metrics": {}, "phases": {
                "smoke": {"status": "PARTIAL", "requests": 3, "expected": 6, "correct": 0,
                          "failed": 0, "not_run": 6, "warm_p50_ms": None, "reason": "x"},
                "golden": {"status": "NOT_RUN", "requests": 50, "expected": 50, "correct": 0,
                           "failed": 0, "not_run": 50, "warm_p50_ms": None, "reason": "x"},
            },
        }
        report = decision_benchmark._render_decision_report(legacy, [])
        self.assertIn("UNKNOWN (saved before decision-typed-v2)", report)
        self.assertIn("Typed breakdown: NOT_RECORDED", report)


class DecisionDenominatorAndBoundaryTests(unittest.TestCase):
    @staticmethod
    def _row(case, qtype, correct, confidence=None, provenance="NATIVE_CONFIDENCE", dp=None):
        return {"model": "m", "case_id": case, "pass": 1, "latency_ms": 1.0, "type": qtype,
                "correct": correct, "confidence": confidence, "expected": True, "prediction": True,
                "confidence_provenance": provenance, "decision_probability": dp}

    def test_coverage_uses_planned_decisions_and_unscored_never_count_as_errors(self):
        rows = [self._row("c1", "choice", True, 0.9), self._row("c2", "choice", True, 0.9),
                self._row("c3", "choice", False, 0.6)]
        typed = summarize_typed(rows, [0.5], {"choice": 5})
        item = typed["by_question_type"]["choice"]
        self.assertEqual((item["planned"], item["decisions"], item["unscored"]), (5, 3, 2))
        accepted = item["thresholds"]["0.5"]
        self.assertEqual((accepted["accepted"], accepted["accepted_errors"]), (3, 1))
        self.assertEqual(accepted["coverage"], 0.6)
        self.assertEqual(accepted["accuracy"], round(2 / 3, 6))

    def test_full_success_uses_the_planned_count_as_denominator(self):
        rows = [self._row(f"c{i}", "choice", True, 0.9) for i in range(3)]
        typed = summarize_typed(rows, [0.5], {"choice": 3})
        self.assertEqual(typed["by_question_type"]["choice"]["unscored"], 0)
        self.assertEqual(typed["by_question_type"]["choice"]["thresholds"]["0.5"]["coverage"], 1.0)

    def test_all_missing_keeps_the_planned_type_visible_with_zero_coverage(self):
        typed = summarize_typed([], [0.5], {"score": 4, "choice": 2})
        score = typed["by_question_type"]["score"]
        self.assertEqual((score["planned"], score["decisions"], score["unscored"]), (4, 0, 4))
        self.assertIsNone(score["accuracy"])
        self.assertEqual(score["thresholds"]["0.5"]["coverage"], 0.0)
        self.assertEqual(score["thresholds"]["0.5"]["accepted"], 0)
        self.assertIn("choice", typed["by_question_type"])

    def test_mixed_provenance_groups_keep_separate_denominators(self):
        rows = [
            self._row("c1", "choice", True, 0.95),
            self._row("n1", "noul", False, None, "DERIVED_DECISION_PROBABILITY", 0.6),
            self._row("n2", "noul", True, None, "DERIVED_DECISION_PROBABILITY", 0.9),
        ]
        typed = summarize_typed(rows, [0.5], {"choice": 2, "noul": 3})
        native = typed["thresholds_by_provenance"]["NATIVE_CONFIDENCE"]
        derived = typed["thresholds_by_provenance"]["DERIVED_DECISION_PROBABILITY"]
        self.assertEqual((native["planned"], native["decisions"], native["unscored"]), (2, 1, 1))
        self.assertEqual((derived["planned"], derived["decisions"], derived["unscored"]), (3, 2, 1))
        self.assertEqual(native["thresholds"]["0.5"]["coverage"], 0.5)
        self.assertEqual(derived["thresholds"]["0.5"]["coverage"], round(2 / 3, 6))
        self.assertEqual(derived["thresholds"]["0.5"]["accepted_errors"], 1)

    def test_scored_more_than_planned_is_rejected(self):
        rows = [self._row("c1", "choice", True, 0.9), self._row("c2", "choice", True, 0.9)]
        with self.assertRaisesRegex(ValueError, "cannot exceed planned"):
            summarize_typed(rows, [0.5], {"choice": 1})

    def test_noul_boundary_is_exact_on_the_real_json_decimal_path(self):
        question = {"type": "noul"}
        cases = [
            ("0.49999999999999999999", False),  # just below 0.5: must not round up to True
            ("0.5", True),
            ("0.50000000000000000001", True),   # just above 0.5
        ]
        for literal, prediction in cases:
            with self.subTest(literal=literal):
                body = decision_benchmark._strict_json('{"noul": %s}' % literal)
                self.assertIs(type(body["noul"]), Decimal)
                row = evaluate_answer(question, body, prediction)
                self.assertEqual(row["prediction"], prediction)
                self.assertTrue(row["correct"])
                self.assertIsInstance(row["noul_probability"], float)
                self.assertIsNone(row["confidence"])
                json.dumps(row)  # stored values stay JSON-compatible

    def test_noul_boundary_decision_rejects_invalid_and_keeps_float_storage(self):
        question = {"type": "noul"}
        for value in ("0.5", True, None, float("nan"), Decimal("NaN"), 1.0000001, -0.1):
            with self.subTest(value=value), self.assertRaises(ValueError):
                evaluate_answer(question, {"noul": value}, True)
        self.assertEqual(evaluate_answer(question, {"noul": Decimal("0.25")}, False)["noul_probability"], 0.25)

    def test_saved_typed_summary_regenerates_the_same_report(self):
        rows = [self._row("c1", "choice", True, 0.9), self._row("c2", "choice", False, 0.6)]
        typed = summarize_typed(rows, [0.5, 0.9], {"choice": 3})
        summary = {
            "run_id": "regen", "execution_status": "PARTIAL", "evaluation_status": "INCONCLUSIVE",
            "identity": {"model": {"model_id": "m"}, "runtime": "llama.cpp",
                         "runtime_version": "b1", "backend": "CPU"},
            "metrics": {}, "phases": {
                "smoke": {"status": "PARTIAL", "requests": 1, "expected": 3, "correct": 1,
                          "failed": 0, "not_run": 1, "warm_p50_ms": None, "reason": "x", **typed},
                "golden": {"status": "NOT_RUN", "requests": 0, "expected": 0, "correct": 0,
                           "failed": 0, "not_run": 0, "warm_p50_ms": None, "reason": "x"},
            },
        }
        first = decision_benchmark._render_decision_report(summary, rows)
        saved = json.loads(json.dumps(summary))  # round trip through the saved JSON form
        self.assertEqual(decision_benchmark._render_decision_report(saved, rows), first)
        self.assertIn("| choice | 3 | 2 | 1 |", first)

    def test_legacy_typed_summary_without_planned_still_renders(self):
        legacy_type = {"decisions": 2, "accuracy": 0.5, "provenance": ["NATIVE_CONFIDENCE"],
                       "thresholds": {}}
        summary = {
            "run_id": "legacy", "execution_status": "PARTIAL", "evaluation_status": "INCONCLUSIVE",
            "identity": {"model": {"model_id": "m"}, "runtime": "llama.cpp",
                         "runtime_version": "b1", "backend": "CPU"},
            "metrics": {}, "phases": {
                "smoke": {"status": "PARTIAL", "requests": 1, "expected": 3, "correct": 1,
                          "failed": 0, "not_run": 1, "warm_p50_ms": None, "reason": "x",
                          "by_question_type": {"choice": legacy_type}},
                "golden": {"status": "NOT_RUN", "requests": 0, "expected": 0, "correct": 0,
                           "failed": 0, "not_run": 0, "warm_p50_ms": None, "reason": "x"},
            },
        }
        report = decision_benchmark._render_decision_report(summary, [])
        self.assertIn("| choice | NOT_RECORDED | 2 | NOT_RECORDED | 0.5 |", report)

    def test_runner_counts_planned_decisions_from_the_fixed_dataset_after_schema_failure(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            config = DecisionContractTests._approved_fixture_config(self, temporary_directory)

            def transport(url, payload, **kwargs):
                response = DecisionContractTests._expected_response(config, payload)
                if payload["state"].get("ticket", "").startswith("I was charged"):
                    response["answers"].pop("refund")
                return response

            results = Path(temporary_directory) / "results"
            with patch("decision_benchmark.benchmark_tools._read_host", return_value={"host": "fixture"}):
                decision_benchmark.run_decision_suite(config, results, transport=transport)
            summary = json.loads(next(results.iterdir()).joinpath("summary.json").read_text())
            smoke = summary["phases"]["smoke"]["by_question_type"]
            self.assertEqual((smoke["noul"]["planned"], smoke["noul"]["decisions"], smoke["noul"]["unscored"]),
                             (3, 2, 1))
            self.assertEqual((smoke["choice"]["planned"], smoke["choice"]["decisions"]), (3, 2))

    def test_smoke_gate_failure_keeps_golden_not_run_and_saves_planned_breakdown(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            config = DecisionContractTests._approved_fixture_config(self, temporary_directory)
            calls = []

            def transport(url, payload, **kwargs):
                calls.append(payload)
                response = DecisionContractTests._expected_response(config, payload)
                if payload["state"].get("ticket", "").startswith("I was charged"):
                    response["answers"].pop("refund")  # Smoke gate fails, so Golden must not start
                return response

            results = Path(temporary_directory) / "results"
            with patch("decision_benchmark.benchmark_tools._read_host", return_value={"host": "fixture"}):
                decision_benchmark.run_decision_suite(config, results, transport=transport)
            saved = json.loads(next(results.iterdir()).joinpath("summary.json").read_text())

            golden = saved["phases"]["golden"]
            self.assertEqual(golden["status"], "NOT_RUN")
            self.assertEqual((golden["completed"], golden["correct"], golden["not_run"]), (0, 0, 50))
            self.assertEqual(golden["reason"], "Smoke gate did not pass; Golden was not run")

            # No Golden inference: every recorded request belongs to Smoke or its warmup.
            golden_text = (Path(decision_benchmark.__file__).parent
                           / "ollama-systemone/datasets/engineering-routing-golden.jsonl").read_text(encoding="utf-8")
            golden_tickets = {json.loads(line)["state"].get("ticket")
                              for line in golden_text.splitlines() if line.strip()}
            inference_tickets = {payload["state"].get("ticket") for payload in calls
                                 if "warmup" not in payload["questions"]}
            self.assertFalse(inference_tickets & golden_tickets)

            # Planned counts per type come from the fixed golden file, with nothing scored.
            expected_planned = {}
            for line in golden_text.splitlines():
                if line.strip():
                    for question in json.loads(line)["questions"].values():
                        expected_planned[question["type"]] = expected_planned.get(question["type"], 0) + 1
            by_type = golden["by_question_type"]
            self.assertEqual({k: v["planned"] for k, v in by_type.items()}, expected_planned)
            for item in by_type.values():
                self.assertEqual((item["decisions"], item["unscored"]), (0, item["planned"]))
                self.assertIsNone(item["accuracy"])
                self.assertEqual(item["thresholds"]["0.5"]["coverage"], 0.0)
            self.assertEqual(sum(v["planned"] for v in golden["thresholds_by_provenance"].values()), 50)

            # The saved JSON regenerates the same report, and the breakdown is visible.
            first = decision_benchmark._render_decision_report(saved, [])
            regenerated = decision_benchmark._render_decision_report(json.loads(json.dumps(saved)), [])
            self.assertEqual(regenerated, first)
            self.assertIn("| choice | 50 | 0 | 50 |", first)


if __name__ == "__main__":
    unittest.main()
