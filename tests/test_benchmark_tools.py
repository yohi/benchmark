import copy
import json
import os
import socket
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from pathlib import Path

import benchmark_tools
from benchmark_tools import (
    _DeadlineHTTPConnection,
    OllamaClient,
    _ollama_case,
    _preflight,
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
    def test_non_regular_run_artifact_preserves_validation_message(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "results"
            run_dir = root / "run-1"
            run_dir.mkdir(parents=True)
            (run_dir / "summary.json").mkdir()

            with (
                patch.object(benchmark_tools, "RESULTS_ROOT", root),
                self.assertRaisesRegex(ValueError, "run artifact is not a regular file"),
            ):
                benchmark_tools._validated_run_artifact(run_dir, "summary.json")

    def test_latest_run_symlink_is_rejected_before_loading_external_artifacts(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "results"
            outside = Path(directory) / "outside-run"
            root.mkdir()
            outside.mkdir()
            (outside / "summary.json").write_text("{}", encoding="utf-8")
            (outside / "details.jsonl").write_text("", encoding="utf-8")
            (root / "latest").symlink_to(outside, target_is_directory=True)
            with patch.object(benchmark_tools, "RESULTS_ROOT", root):
                self.assertEqual(main(["compare", "--results", str(root)]), 2)

    def test_report_symlink_is_rejected_before_writing_outside_target(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "results"
            run_dir = root / "run-1"
            outside = Path(directory) / "outside-report.md"
            run_dir.mkdir(parents=True)
            (run_dir / "summary.json").write_text(
                json.dumps(
                    {
                        "run_id": "run-1",
                        "suite_id": "lfm3-structured-tools-v1",
                        "execution_status": "SUCCESS",
                        "evaluation_status": "PASS",
                        "counts": {"passed": 6, "failed": 0, "not_run": 0},
                        "metrics": {
                            "p50_ms": 1,
                            "p95_ms": 1,
                            "input_tokens_per_second": None,
                            "output_tokens_per_second": None,
                            "prompt_processing_seconds": None,
                            "model_load_seconds": None,
                            "cpu": "UNKNOWN",
                        },
                        "identity": {},
                    }
                ),
                encoding="utf-8",
            )
            (run_dir / "details.jsonl").write_text("", encoding="utf-8")
            outside.write_text("preserve this report\n", encoding="utf-8")
            (run_dir / "report.md").symlink_to(outside)
            with patch.object(benchmark_tools, "RESULTS_ROOT", root):
                self.assertEqual(main(["report", "--results", str(root)]), 2)
            self.assertEqual(outside.read_text(encoding="utf-8"), "preserve this report\n")

    def test_summary_and_details_symlinks_are_rejected_before_loading(self):
        for linked_name in ("summary.json", "details.jsonl"):
            with self.subTest(linked_name=linked_name), tempfile.TemporaryDirectory() as directory:
                root = Path(directory) / "results"
                run_dir = root / "run-1"
                run_dir.mkdir(parents=True)
                outside = Path(directory) / f"outside-{linked_name}"
                outside.write_text("{}\n", encoding="utf-8")
                for name in ("summary.json", "details.jsonl"):
                    artifact = run_dir / name
                    if name == linked_name:
                        artifact.symlink_to(outside)
                    elif name == "summary.json":
                        artifact.write_text("{}", encoding="utf-8")
                    else:
                        artifact.write_text("", encoding="utf-8")
                with patch.object(benchmark_tools, "RESULTS_ROOT", root):
                    self.assertEqual(main(["compare", "--results", str(root)]), 2)

    def test_baseline_run_symlink_is_rejected_before_loading_external_artifacts(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "results"
            latest = root / "latest"
            outside = Path(directory) / "outside-baseline"
            latest.mkdir(parents=True)
            outside.mkdir()
            (latest / "summary.json").write_text("{}", encoding="utf-8")
            (latest / "details.jsonl").write_text("", encoding="utf-8")
            (outside / "summary.json").write_text("{}", encoding="utf-8")
            (outside / "details.jsonl").write_text("", encoding="utf-8")
            (root / "baseline").symlink_to(outside, target_is_directory=True)
            with patch.object(benchmark_tools, "RESULTS_ROOT", root):
                self.assertEqual(
                    main(["compare", "--results", str(root), "--baseline", "baseline"]),
                    2,
                )

    def test_missing_baseline_directory_reaches_no_baseline_response(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "results"
            summary = {
                "run_id": "latest",
                "suite_id": "lfm3-structured-tools-v1",
                "execution_status": "SUCCESS",
                "evaluation_status": "PASS",
                "counts": {"passed": 6, "failed": 0, "not_run": 0},
                "metrics": {
                    "p50_ms": 10,
                    "p95_ms": 20,
                    "input_tokens_per_second": None,
                    "output_tokens_per_second": None,
                    "prompt_processing_seconds": None,
                    "model_load_seconds": None,
                    "cpu": "fixture",
                },
                "identity": {},
            }
            benchmark_tools.save_run(root, "latest", summary, [])
            with (
                patch.object(benchmark_tools, "RESULTS_ROOT", root),
                patch("builtins.print") as printed,
            ):
                code = main(
                    ["compare", "--results", str(root), "--baseline", "missing-baseline"]
                )
            self.assertEqual(code, 0)
            self.assertEqual(
                json.loads(printed.call_args.args[0])["status"],
                "NO_BASELINE",
            )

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

    def test_manifest_accepts_unprefixed_approved_digest(self):
        manifest = json.loads(Path("benchmark-tools.json").read_text(encoding="utf-8"))
        manifest["model"]["digest"] = "a" * 64
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as directory:
            path = Path(directory) / "manifest.json"
            path.write_text(json.dumps(manifest), encoding="utf-8")
            with patch("benchmark_tools.MANIFEST", path):
                self.assertEqual(load_manifest()["model"]["digest"], "a" * 64)

    def test_preflight_checks_nearest_existing_ancestor_for_disk_space(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as directory:
            output_root = Path(directory) / "not-created" / "results"
            checked_paths = []

            def disk_usage(path):
                checked_paths.append(Path(path))
                return SimpleNamespace(free=3 * 1024**3)

            class FixtureClient:
                def verify_identity(self, model, *, deadline=None):
                    return "sha256:" + "a" * 64, {"version": "test"}

            with (
                patch("benchmark_tools._read_host", return_value={
                    "mem_available_bytes": 8 * 1024**3,
                    "swap_free_bytes": 1024**3,
                }),
                patch("benchmark_tools.shutil.disk_usage", side_effect=disk_usage),
            ):
                _preflight(load_manifest(), output_root, FixtureClient())

            self.assertEqual(checked_paths, [Path(directory)])

    def test_digest_mismatch_is_rejected_after_tags_without_version_call(self):
        client = OllamaClient("http://127.0.0.1:11434", 1)
        calls = []

        def request(path, payload=None, *, timeout=None, deadline=None):
            calls.append(path)
            return (
                {"models": [{"name": "lfm3:latest", "digest": "b" * 64}]}
                if path == "/api/tags"
                else {"version": "test"}
            )

        client.request = request
        with self.assertRaises(PermissionError):
            client.verify_identity(
                {"tag": "lfm3", "digest": "a" * 64}
            )
        self.assertEqual(calls, ["/api/tags"])

    def test_digest_normalizes_official_tags_response_before_comparison(self):
        digest = "a" * 64
        calls = []
        client = OllamaClient("http://127.0.0.1:11434", 1)

        def request(path, payload=None, *, timeout=None, deadline=None):
            calls.append(path)
            return (
                {"models": [{"name": "lfm3:latest", "digest": digest}]}
                if path == "/api/tags"
                else {"version": "0.40.26"}
            )

        client.request = request
        result, version = client.verify_identity(
            {"tag": "lfm3", "digest": f"sha256:{digest.upper()}"}
        )
        self.assertEqual(result, f"sha256:{digest}")
        self.assertEqual(version["version"], "0.40.26")
        self.assertEqual(calls, ["/api/tags", "/api/version"])

    def test_malformed_pinned_digest_is_rejected_before_tags_request(self):
        client = OllamaClient("http://127.0.0.1:11434", 1)
        calls = []
        client.request = lambda path, **kwargs: calls.append(path) or {}

        for digest in ("sha256:short", "g" * 64, f"sha512:{'a' * 64}", 42):
            with self.subTest(digest=digest), self.assertRaises(PermissionError):
                client.verify_identity({"tag": "lfm3", "digest": digest})
        self.assertEqual(calls, [])

    def test_malformed_tags_digest_is_rejected_before_version_request(self):
        calls = []
        client = OllamaClient("http://127.0.0.1:11434", 1)

        def request(path, **kwargs):
            calls.append(path)
            return {"models": [{"name": "lfm3:latest", "digest": "short"}]}

        client.request = request
        with self.assertRaises(PermissionError):
            client.verify_identity({"tag": "lfm3", "digest": f"sha256:{'a' * 64}"})
        self.assertEqual(calls, ["/api/tags"])

    def test_request_honors_absolute_deadline_and_response_size_limit(self):
        timeouts = []

        class Socket:
            timeout = None

            def settimeout(self, timeout):
                self.timeout = timeout
                timeouts.append(timeout)

        class Response:
            status = 200

            def __init__(self, chunks):
                self.chunks = iter(chunks)

            def read1(self, size):
                return next(self.chunks)

            def getheader(self, name, default=None):
                return "11" if name == "Content-Length" else default

            def close(self):
                pass

        class Connection:
            def __init__(self, host, port, deadline):
                self.sock = Socket()
                timeouts.append(deadline - 10.0)
                self.response = Response([b'{"ok":true}', b""])

            def request(self, method, path, body=None, headers=None):
                pass

            def getresponse(self):
                return self.response

            def close(self):
                pass

            def abort(self):
                pass

            def close_deadline_socket(self):
                pass

        client = OllamaClient("http://127.0.0.1:11434", 5)
        with (
            patch("benchmark_tools._DeadlineHTTPConnection", Connection),
            patch(
                "benchmark_tools.time.monotonic",
                side_effect=[10.0, 10.1, 10.2, 10.3, 10.35, 10.4, 10.45, 10.46, 10.47],
            ),
        ):
            result = client.request("/api/version", deadline=10.5)
        self.assertEqual(result, {"ok": True})
        self.assertTrue(timeouts)
        self.assertTrue(all(0 < timeout <= 0.5 for timeout in timeouts))

        with (
            patch("benchmark_tools._DeadlineHTTPConnection", Connection),
            patch(
                "benchmark_tools.time.monotonic",
                side_effect=[10.0, 10.1, 10.2, 10.6],
            ),
            self.assertRaisesRegex(TimeoutError, "deadline"),
        ):
            client.request("/api/version", deadline=10.5)

        class OversizedConnection(Connection):
            def __init__(self, host, port, deadline):
                self.sock = Socket()
                self.response = Response([b'{"too":"large"}'])

        with (
            patch("benchmark_tools._DeadlineHTTPConnection", OversizedConnection),
            patch("benchmark_tools.MAX_RESPONSE_BYTES", 8),
            self.assertRaisesRegex(RuntimeError, "response exceeds"),
        ):
            client.request("/api/version")

    def test_case_rejects_a_late_response_before_grading(self):
        manifest = load_manifest()
        case = manifest["cases"][0]

        class LateClient:
            deadline = None

            def chat(self, payload, timeout=None, *, deadline=None):
                self.deadline = deadline
                return {"message": {"content": '{"team":"billing","urgent":false}'}}

        client = LateClient()
        with patch("benchmark_tools.time.monotonic", side_effect=[0.0, 0.0, 181.0]):
            with self.assertRaisesRegex(TimeoutError, "deadline"):
                _ollama_case(client, manifest, case)
        self.assertEqual(client.deadline, 180.0)

    def test_request_deadline_bounds_each_blocking_http_phase(self):
        for blocked_phase in ("connect", "send", "headers", "body"):
            with self.subTest(blocked_phase=blocked_phase):
                connections = []

                class Socket:
                    def __init__(self):
                        self.timeout = None

                    def settimeout(self, timeout):
                        self.timeout = timeout

                    def shutdown(self, how):
                        pass

                    def close(self):
                        pass

                class Response:
                    status = 200
                    length = None

                    def getheader(self, name, default=None):
                        return default

                    def close(self):
                        pass

                    def read1(self, size):
                        if blocked_phase == "body":
                            raise socket.timeout("body delayed")
                        if getattr(self, "read", False):
                            return b""
                        self.read = True
                        return b'{"ok":true}'

                class Connection:
                    def __init__(self, host, port, deadline):
                        self.sock = Socket()
                        self.sock.settimeout(deadline - 10.0)
                        self.response = Response()
                        self.closed = False
                        connections.append(self)

                    def connect(self):
                        if blocked_phase == "connect":
                            raise socket.timeout("connect delayed")

                    def request(self, method, path, body=None, headers=None):
                        self.connect()
                        if blocked_phase == "send":
                            raise socket.timeout("send delayed")

                    def getresponse(self):
                        if blocked_phase == "headers":
                            raise socket.timeout("headers delayed")
                        return self.response

                    def close(self):
                        self.closed = True

                    def abort(self):
                        pass

                    def close_deadline_socket(self):
                        pass

                with (
                    patch("benchmark_tools._DeadlineHTTPConnection", Connection),
                    patch("benchmark_tools.time.monotonic", return_value=10.0),
                    self.assertRaises(TimeoutError),
                ):
                    OllamaClient("http://127.0.0.1:11434", 5).request(
                        "/api/version", deadline=10.5
                    )
                self.assertEqual(len(connections), 1)
                self.assertTrue(connections[0].closed)

    def test_request_rejects_incomplete_content_length_before_json(self):
        class Socket:
            def settimeout(self, timeout):
                pass

        class Response:
            status = 200
            length = 9

            def __init__(self):
                self.chunks = iter([b'{"ok":true}', b""])

            def getheader(self, name, default=None):
                return "20" if name == "Content-Length" else default

            def close(self):
                pass

            def read1(self, size):
                return next(self.chunks)

        class Connection:
            def __init__(self, host, port, deadline):
                self.sock = Socket()
                self.response = Response()

            def request(self, method, path, body=None, headers=None):
                pass

            def getresponse(self):
                return self.response

            def close(self):
                pass

            def abort(self):
                pass

            def close_deadline_socket(self):
                pass

        with (
            patch("benchmark_tools._DeadlineHTTPConnection", Connection),
            self.assertRaisesRegex(RuntimeError, "incomplete"),
        ):
            OllamaClient("http://127.0.0.1:11434", 5).request("/api/version")

    def test_connection_close_body_wait_is_cancelled_at_absolute_deadline(self):
        def run_response(*, delayed):
            client_socket, server_socket = socket.socketpair()
            deadline = time.monotonic() + (0.25 if delayed else 1.0)
            server_errors = []
            deadline_sockets = []

            class SocketPairConnection(_DeadlineHTTPConnection):
                def __init__(self, host, port, *, deadline):
                    super().__init__(host, port, deadline=deadline)
                    self.sock = client_socket
                    self._deadline_socket = client_socket.dup()
                    deadline_sockets.append(self._deadline_socket)

            def serve():
                try:
                    server_socket.recv(4096)
                    if delayed:
                        time.sleep(0.1)
                    server_socket.sendall(
                        b"HTTP/1.1 200 OK\r\n"
                        b"Connection: close\r\n"
                        b"Content-Length: 11\r\n\r\n"
                    )
                    if delayed:
                        time.sleep(0.4)
                    server_socket.sendall(b'{"ok":true}')
                except OSError as exc:
                    server_errors.append(exc)
                finally:
                    server_socket.close()

            server_thread = threading.Thread(target=serve, daemon=True)
            server_thread.start()
            client = OllamaClient("http://127.0.0.1:11434", timeout=1)
            try:
                with patch("benchmark_tools._DeadlineHTTPConnection", SocketPairConnection):
                    if delayed:
                        started = time.monotonic()
                        with self.assertRaises(TimeoutError):
                            client.request("/api/version", deadline=deadline)
                        result = time.monotonic() - started
                    else:
                        result = client.request("/api/version", deadline=deadline)
            finally:
                server_thread.join(timeout=1)
                client_socket.close()
            self.assertTrue(deadline_sockets)
            self.assertTrue(all(sock.fileno() == -1 for sock in deadline_sockets))
            return result

        self.assertEqual(run_response(delayed=False), {"ok": True})
        self.assertLess(run_response(delayed=True), 0.32)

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

    def test_save_run_rejects_path_traversal_run_ids(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "results"
            outside = Path(directory) / "outside"

            with self.assertRaisesRegex(ValueError, "run ID"):
                save_run(root, "../outside", {"run_id": "../outside"}, [], report="fixture")

            self.assertFalse(outside.exists())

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

    def test_compare_requires_complete_runtime_identity_for_retrieval_runs(self):
        identity = {
            "suite_id": "nexus-retrieval-v1",
            "measurement_source": "runtime",
            "dataset_hash": "dataset-sha256",
            "policy_hash": "policy-sha256",
            "runtime": "retrieval-local",
            "runtime_version": "3.15.0",
            "backend": "retrieval-local",
            "host": {"host": "host-a", "platform": "linux", "cpu": "cpu-a"},
            "conditions": {"batch_size": 1, "max_length": 256},
            "model_identity": {
                "reranking/bge": {
                    "model_id": "BAAI/bge-reranker-v2-m3",
                    "revision": "rev-a",
                    "sha256": "a" * 64,
                    "tokenizer_sha256": "b" * 64,
                    "runtime": "onnxruntime",
                    "runtime_version": "1.20.0",
                    "backend": "CPUExecutionProvider",
                    "quantization": "FP32",
                    "threads": 8,
                    "max_length": 256,
                },
                "embedding/bge": {
                    "model_id": "bge-m3",
                    "tag": "bge-m3",
                    "digest": "sha256:" + "c" * 64,
                    "runtime": "ollama",
                    "runtime_version": "0.5.7",
                    "backend": "CPU",
                    "quantization": "Q8_0",
                    "query_prefix_sha256": "d" * 64,
                    "document_prefix_sha256": "e" * 64,
                    "normalize_embeddings": True,
                    "expected_dimensions": "not-configured",
                },
            },
        }

        def run(run_id):
            return {
                "run_id": run_id,
                "suite_id": "nexus-retrieval-v1",
                "execution_status": "SUCCESS",
                "evaluation_status": "PASS",
                "measurement_source": "runtime",
                "counts": {"passed": 0, "failed": 0, "not_run": 0},
                "sub_suites": {
                    name: {
                        "execution_status": "SUCCESS",
                        "models": {
                            model_id: {
                                "execution_status": "SUCCESS",
                                "completed_cases": 30,
                                "failed_cases": 0,
                                "not_run_cases": 0,
                            }
                        },
                    }
                    for name, model_id in (
                        ("reranking", "bge"),
                        ("embedding", "bge"),
                    )
                },
                "comparison_identity": copy.deepcopy(identity),
                "metrics": {"p50_ms": 10, "p95_ms": 20},
            }

        self.assertEqual(compare_runs(run("latest"), run("baseline"))["status"], "COMPARABLE")

        fixture = run("fixture")
        fixture["measurement_source"] = "fixture"
        fixture["comparison_identity"]["measurement_source"] = "fixture"
        mixed = run("mixed")
        mixed["measurement_source"] = "mixed"
        mixed["comparison_identity"]["measurement_source"] = "mixed"
        incomplete = run("incomplete")
        incomplete["comparison_identity"]["model_identity"]["embedding/bge"]["digest"] = None
        partial = run("partial")
        partial["sub_suites"]["embedding"]["execution_status"] = "PARTIAL"
        different_data = run("different-data")
        different_data["comparison_identity"]["dataset_hash"] = "other-dataset"
        different_policy = run("different-policy")
        different_policy["comparison_identity"]["policy_hash"] = "other-policy"
        different_model = run("different-model")
        different_model["comparison_identity"]["model_identity"]["embedding/bge"]["digest"] = (
            "sha256:" + "f" * 64
        )
        malformed_model = run("malformed-model")
        malformed_model["comparison_identity"]["model_identity"]["embedding/bge"]["runtime"] = []
        malformed_identity = run("malformed-identity")
        malformed_identity["comparison_identity"] = None
        different_conditions = run("different-conditions")
        different_conditions["comparison_identity"]["conditions"] = {"batch_size": 2}
        for latest in (
            fixture,
            mixed,
            incomplete,
            partial,
            different_data,
            different_policy,
            different_model,
            malformed_model,
            malformed_identity,
            different_conditions,
        ):
            with self.subTest(run_id=latest["run_id"]):
                comparison = compare_runs(latest, run("baseline"))
                self.assertEqual(comparison["status"], "REFERENCE_ONLY")
                self.assertFalse(comparison["performance_regression_judged"])

    def test_comparison_identity_excludes_transient_memory_values(self):
        details = [
            {"case_id": f"C{i}", "execution_status": "SUCCESS", "passed": True, "elapsed_ms": 10}
            for i in range(6)
        ]
        summary = summarize(
            details,
            run_id="stable-host",
            started_at="start",
            finished_at="end",
            identity={
                "dataset_hash": "dataset",
                "policy_hash": "policy",
                "runtime": "ollama",
                "runtime_version": "0.5.7",
                "backend": "CPU",
                "conditions": {"threads": 16},
                "model": {"id": "lfm3", "tag": "lfm3", "digest": "sha256:" + "a" * 64},
                "host": {
                    "host": "host-a",
                    "platform": "linux",
                    "cpu": "cpu-a",
                    "mem_available_bytes": 100,
                    "swap_free_bytes": 200,
                },
                "backend": "CPU",
            },
        )
        self.assertEqual(
            summary["comparison_identity"]["host"],
            {"host": "host-a", "platform": "linux", "cpu": "cpu-a"},
        )
        another_summary = summarize(
            details,
            run_id="stable-host-2",
            started_at="start",
            finished_at="end",
            identity={
                "dataset_hash": "dataset",
                "policy_hash": "policy",
                "runtime": "ollama",
                "runtime_version": "0.5.7",
                "backend": "CPU",
                "conditions": {"threads": 16},
                "model": {"id": "lfm3", "tag": "lfm3", "digest": "sha256:" + "a" * 64},
                "host": {
                    "host": "host-a",
                    "platform": "linux",
                    "cpu": "cpu-a",
                    "mem_available_bytes": 300,
                    "swap_free_bytes": 400,
                },
            },
        )
        self.assertEqual(compare_runs(summary, another_summary)["status"], "COMPARABLE")

    def test_compare_refuses_unknown_backend_or_incomplete_runs(self):
        identity = {
            "dataset_hash": "d",
            "policy_hash": "p",
            "runtime": "ollama",
            "runtime_version": "0.5.7",
            "backend": "CPU",
            "host": {"host": "host-a", "platform": "linux", "cpu": "cpu-a"},
            "conditions": {"threads": 16},
            "model_identity": {
                "id": "lfm3",
                "tag": "lfm3",
                "digest": "sha256:" + "a" * 64,
            },
        }

        def run(run_id, *, backend="CPU", execution_status="SUCCESS"):
            current_identity = {**identity, "backend": backend}
            return {
                "run_id": run_id,
                "execution_status": execution_status,
                "evaluation_status": "PASS",
                "counts": {"passed": 6, "failed": 0, "not_run": 0},
                "comparison_identity": current_identity,
                "metrics": {"p50_ms": 10, "p95_ms": 20},
            }

        self.assertEqual(compare_runs(run("same"), run("baseline"))["status"], "COMPARABLE")
        for latest in (run("unknown", backend="UNKNOWN"), run("partial", execution_status="PARTIAL")):
            with self.subTest(latest=latest["run_id"]):
                result = compare_runs(
                    latest,
                    run("baseline", backend=latest["comparison_identity"]["backend"]),
                )
                self.assertEqual(result["status"], "REFERENCE_ONLY")
                self.assertFalse(result["performance_regression_judged"])

    def test_compare_refuses_unknown_non_decision_runtime_version(self):
        identity = {
            "dataset_hash": "d",
            "policy_hash": "p",
            "runtime": "ollama",
            "backend": "CPU",
            "host": {"host": "host-a", "platform": "linux", "cpu": "cpu-a"},
            "conditions": {"threads": 16},
            "model_identity": {
                "id": "lfm3",
                "tag": "lfm3",
                "digest": "sha256:" + "a" * 64,
            },
        }

        def run(run_id, runtime_version):
            return {
                "run_id": run_id,
                "suite_id": "lfm3-structured-tools-v1",
                "execution_status": "SUCCESS",
                "evaluation_status": "PASS",
                "counts": {"passed": 6, "failed": 0, "not_run": 0},
                "comparison_identity": {
                    **identity,
                    "runtime_version": runtime_version,
                },
                "metrics": {"p50_ms": 10, "p95_ms": 20},
            }

        for runtime_version in (None, "UNKNOWN"):
            with self.subTest(runtime_version=runtime_version):
                result = compare_runs(
                    run("latest", runtime_version),
                    run("baseline", runtime_version),
                )
                self.assertEqual(result["status"], "REFERENCE_ONLY")
                self.assertFalse(result["performance_regression_judged"])

    def test_compare_uses_ollama_version_fallback_for_non_decision_runs(self):
        identity = {
            "dataset_hash": "d",
            "policy_hash": "p",
            "runtime": "ollama",
            "backend": "CPU",
            "host": {"host": "host-a", "platform": "linux", "cpu": "cpu-a"},
            "conditions": {"threads": 16},
            "model_identity": {
                "id": "lfm3",
                "tag": "lfm3",
                "digest": "sha256:" + "a" * 64,
            },
        }

        def run(run_id):
            return {
                "run_id": run_id,
                "suite_id": "lfm3-structured-tools-v1",
                "execution_status": "SUCCESS",
                "evaluation_status": "PASS",
                "counts": {"passed": 6, "failed": 0, "not_run": 0},
                "identity": {"ollama_version": "0.5.7"},
                "comparison_identity": {**identity, "runtime_version": None},
                "metrics": {"p50_ms": 10, "p95_ms": 20},
            }

        self.assertEqual(
            compare_runs(run("latest"), run("baseline"))["status"],
            "COMPARABLE",
        )

    def test_comparable_runs_allow_offline_performance_comparison(self):
        identity = {
            "dataset_hash": "d",
            "policy_hash": "p",
            "runtime": "ollama",
            "runtime_version": "0.5.7",
            "backend": "CPU",
            "host": {"host": "host-a", "platform": "linux", "cpu": "cpu-a"},
            "conditions": {"threads": 16},
            "model_identity": {"id": "lfm3", "tag": "lfm3", "digest": "sha256:" + "a" * 64},
        }
        result = compare_runs(
            {
                "run_id": "new",
                "execution_status": "SUCCESS",
                "comparison_identity": identity,
                "evaluation_status": "PASS",
                "counts": {"passed": 6, "failed": 0, "not_run": 0},
                "metrics": {"p50_ms": 10, "p95_ms": 20},
            },
            {
                "run_id": "old",
                "execution_status": "SUCCESS",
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

            def chat(self, payload, timeout=None, *, deadline=None):
                self.calls.append(copy.deepcopy(payload))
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
            host = {
                "ollama_version": "test",
                "mem_available_bytes": 8 * 1024**3,
                "swap_free_bytes": 1024**3,
            }
            with (
                patch("benchmark_tools._preflight", return_value={"host": host}),
                patch("benchmark_tools._read_host", return_value=host),
            ):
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
            tool_reply_messages = [
                message
                for payload in client.calls
                for message in payload["messages"]
                if message.get("role") == "tool"
            ]
            self.assertEqual(len(tool_reply_messages), 2)
            self.assertTrue(all(message.get("tool_name") in {"get_ticket", "add"} for message in tool_reply_messages))
            self.assertTrue(all("name" not in message for message in tool_reply_messages))

    def test_task_timeout_is_recorded_without_retry(self):
        manifest = load_manifest()

        class TimeoutClient:
            def __init__(self):
                self.calls = 0

            def chat(self, payload, timeout=None, *, deadline=None):
                self.calls += 1
                if self.calls == 2:
                    raise TimeoutError("fixture timeout")
                return {"message": {"content": "ありがとう"}}

        client = TimeoutClient()
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as directory:
            host = {
                "ollama_version": "test",
                "mem_available_bytes": 8 * 1024**3,
                "swap_free_bytes": 1024**3,
            }
            with (
                patch("benchmark_tools._preflight", return_value={"host": host}),
                patch("benchmark_tools._read_host", return_value=host),
            ):
                code = _run_suite(manifest, client, Path(directory))
            self.assertEqual(code, 2)
            self.assertEqual(client.calls, 7)  # warmup + one attempt per case
            run_dir = next(Path(directory).iterdir())
            summary = json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["execution_status"], "PARTIAL")
            self.assertEqual(summary["evaluation_status"], "INCONCLUSIVE")

    def test_warmup_timeout_saves_reason_and_six_not_run_cases(self):
        manifest = load_manifest()

        for exception, expected_code in (
            (TimeoutError("warmup fixture deadline"), "WARMUP_TIMEOUT"),
            (RuntimeError("warmup fixture error"), "WARMUP_ERROR"),
        ):
            class WarmupFailureClient:
                def __init__(self):
                    self.calls = 0
                    self.timeout = None
                    self.deadline = None

                def chat(self, payload, timeout=None, *, deadline=None):
                    self.calls += 1
                    self.timeout = timeout
                    self.deadline = deadline
                    raise exception

            client = WarmupFailureClient()
            with self.subTest(expected_code=expected_code), tempfile.TemporaryDirectory(
                dir=os.environ.get("TMPDIR")
            ) as directory:
                with patch(
                    "benchmark_tools._preflight",
                    return_value={"host": {"ollama_version": "test"}},
                ):
                    code = _run_suite(manifest, client, Path(directory))
                run_dirs = list(Path(directory).iterdir())
                self.assertEqual(code, 2)
                self.assertEqual(client.calls, 1)
                self.assertEqual(client.timeout, manifest["runtime"]["api_timeout_seconds"])
                self.assertIsNotNone(client.deadline)
                self.assertEqual(len(run_dirs), 1)
                summary = json.loads((run_dirs[0] / "summary.json").read_text(encoding="utf-8"))
                details = [
                    json.loads(line)
                    for line in (run_dirs[0] / "details.jsonl").read_text(encoding="utf-8").splitlines()
                ]
                self.assertEqual(summary["execution_status"], "ERROR")
                self.assertEqual(summary["evaluation_status"], "NOT_EVALUATED")
                self.assertEqual(summary["warmup_failure"]["code"], expected_code)
                self.assertEqual(summary["counts"]["not_run"], 6)
                self.assertEqual(len(details), 6)
                self.assertTrue(all(row["execution_status"] == "NOT_RUN" for row in details))
                self.assertTrue(all(row["failure_code"] == expected_code for row in details))
                self.assertIn(expected_code, (run_dirs[0] / "report.md").read_text(encoding="utf-8"))

    def test_second_tool_call_is_rejected_before_a_second_mock_execution(self):
        manifest = load_manifest()
        case = next(item for item in manifest["cases"] if item["id"] == "T01")

        class RepeatClient:
            def __init__(self):
                self.calls = 0
                self.tool_results_added = 0

            def chat(self, payload, timeout=None, *, deadline=None):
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

    def test_unexpected_tool_call_is_classified_as_unnecessary(self):
        manifest = load_manifest()
        case = next(item for item in manifest["cases"] if item["id"] == "T03")

        class UnexpectedToolClient:
            def chat(self, payload, timeout=None, *, deadline=None):
                return {
                    "message": {
                        "content": "",
                        "tool_calls": [{
                            "function": {
                                "name": "add",
                                "arguments": {"a": 1, "b": 2},
                            }
                        }],
                    }
                }

        with self.assertRaisesRegex(ValueError, "UNNECESSARY_TOOL_CALL"):
            _ollama_case(UnexpectedToolClient(), manifest, case)

    def test_deadline_abort_uses_one_socket_reference_during_cleanup_race(self):
        class ShutdownSocket:
            def __init__(self):
                self.shutdown_calls = []

            def shutdown(self, how):
                self.shutdown_calls.append(how)

        class RacingConnection(_DeadlineHTTPConnection):
            def __init__(self):
                self.stored_socket = ShutdownSocket()

            @property
            def _deadline_socket(self):
                current = self.stored_socket
                self.stored_socket = None
                return current

        connection = RacingConnection()
        deadline_socket = connection.stored_socket

        connection.abort()

        self.assertEqual(deadline_socket.shutdown_calls, [socket.SHUT_RDWR])


if __name__ == "__main__":
    unittest.main()
