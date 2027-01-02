import io
import json
import os
import subprocess
import sys
import tempfile
import types
import unittest
import weakref
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import retrieval_benchmark

# The committed default registry. benchmark-retrieval.json may carry local,
# owner-approved pins, so tests that need "nothing approved" read this instead.
UNAPPROVED_REGISTRY = Path(__file__).with_name("fixtures") / "benchmark-retrieval.unapproved.json"
REPO_ROOT = Path(__file__).resolve().parents[1]
REGISTRY_NAME = "benchmark-retrieval.json"


def run_git(root, *args):
    # Inherited GIT_* variables could point Git at another repository.
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env["GIT_CEILING_DIRECTORIES"] = str(Path(root).resolve().parent)
    return subprocess.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True, env=env, timeout=30
    ).stdout


IDENTITY_PIN_FIELDS = ("sha256", "tokenizer_sha256", "revision", "tag", "digest")


def assert_committed_registry_unapproved(root):
    """Reject owner approvals in the registry blobs at HEAD and in the index.

    Reads the raw JSON so the check stays meaningful across schema versions: a
    committed blob from an older schema must still not carry approvals.
    """
    for label, spec in (("HEAD", f"HEAD:{REGISTRY_NAME}"), ("index", f":{REGISTRY_NAME}")):
        blob = run_git(root, "cat-file", "blob", spec)
        raw = json.loads(blob.decode("utf-8"))
        if (raw.get("policy") or {}).get("id") == retrieval_benchmark.EXPECTED_POLICY["id"]:
            # Current-schema blobs also get the full registry contract check.
            with tempfile.TemporaryDirectory() as temporary:
                path = Path(temporary, REGISTRY_NAME)
                path.write_bytes(blob)
                retrieval_benchmark.load_registry(path)
        models = [
            model.get("id") for model in raw.get("models", [])
            if isinstance(model, dict) and model.get("approved") is not False
        ]
        corpus = (raw.get("corpus") or {}).get("owner_approved_complete") is not False
        if models or corpus:
            raise AssertionError(
                f"{label} {REGISTRY_NAME} carries owner approval: models={models}, corpus={corpus}"
            )
        # Identity pins are forbidden on unapproved models in every schema version.
        pinned = [
            model.get("id") for model in raw.get("models", [])
            if isinstance(model, dict) and model.get("approved") is not True
            and any(model.get(field) is not None for field in IDENTITY_PIN_FIELDS)
        ]
        if pinned:
            raise AssertionError(f"{label} {REGISTRY_NAME} pins unapproved models: {pinned}")


def make_manifest(source_revision, chunks):
    manifest = {
        "schema_version": 1,
        "source_revision": source_revision,
        "owner_approved_complete": True,
        "chunker": {"id": "nexus-native-v1", "config": {"max_chunk_chars": 1000}},
        "chunk_count": len(chunks),
        "chunks": chunks,
    }
    manifest["manifest_sha256"] = retrieval_benchmark.corpus_manifest_hash(manifest)
    return manifest


class RetrievalContractTests(unittest.TestCase):
    def test_registry_keeps_all_models_unapproved_without_pinned_identity(self):
        registry = retrieval_benchmark.load_registry(UNAPPROVED_REGISTRY)

        self.assertEqual(
            {model["id"] for model in registry["models"]},
            {
                "horizon-multilingual-reranker-small",
                "bge-v2-m3-onnx-fp32",
                "bge-v2-m3-onnx-int8",
                "student-v2",
                "embeddinggemma-2-270m-q8_0-text",
                "bge-m3",
            },
        )
        self.assertTrue(
            all(
                model["approved"] is False
                and model["sha256"] is None
                and model["revision"] is None
                for model in registry["models"]
            )
        )

    def test_registry_accepts_an_approved_ollama_embedding_identity(self):
        config = retrieval_benchmark.load_registry()
        model = next(item for item in config["models"] if item["id"] == "bge-m3")
        model["approved"] = True
        model["tag"] = model["model_id"]
        model["digest"] = "sha256:" + "c" * 64

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "registry.json"
            path.write_text(json.dumps(config), encoding="utf-8")
            loaded = retrieval_benchmark.load_registry(path)

        approved = next(item for item in loaded["models"] if item["id"] == "bge-m3")
        self.assertTrue(approved["approved"])
        self.assertEqual(approved["tag"], approved["model_id"])

    def test_unapproved_model_cannot_smuggle_an_identity_pin(self):
        config = json.loads(
            Path(retrieval_benchmark.CONFIG).read_text(encoding="utf-8")
        )
        config["models"][0]["sha256"] = "a" * 64

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "registry.json"
            path.write_text(json.dumps(config), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "unapproved retrieval model"):
                retrieval_benchmark.load_registry(path)

    def test_corpus_manifest_checks_approval_coverage_hashes_and_source_lines(self):
        source = {"src/a.py": "first\nanchor\nlast\n"}
        chunk = {
            "id": "chunk-1",
            "path": "src/a.py",
            "start_line": 2,
            "end_line": 2,
            "content_sha256": retrieval_benchmark.sha256_text("anchor"),
        }
        manifest = make_manifest(retrieval_benchmark.NEXUS_SOURCE_REVISION, [chunk])

        loaded = retrieval_benchmark.validate_corpus_manifest(
            manifest,
            source_revision=retrieval_benchmark.NEXUS_SOURCE_REVISION,
            source_loader=lambda path: source[path],
        )
        self.assertEqual(loaded["chunks"][0]["content"], "anchor")

        for mutation in ("not-approved", "hash-mismatch", "duplicate"):
            bad = json.loads(json.dumps(manifest))
            if mutation == "not-approved":
                bad["owner_approved_complete"] = False
                bad["manifest_sha256"] = retrieval_benchmark.corpus_manifest_hash(bad)
            elif mutation == "hash-mismatch":
                bad["chunks"][0]["content_sha256"] = "0" * 64
                bad["manifest_sha256"] = retrieval_benchmark.corpus_manifest_hash(bad)
            else:
                bad["chunks"].append(dict(bad["chunks"][0]))
                bad["manifest_sha256"] = retrieval_benchmark.corpus_manifest_hash(bad)
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                retrieval_benchmark.validate_corpus_manifest(
                    bad,
                    source_revision=retrieval_benchmark.NEXUS_SOURCE_REVISION,
                    source_loader=lambda path: source[path],
                )

    def test_exact_cosine_rank_is_stable_and_rejects_invalid_vectors(self):
        rows = [
            {"id": "b", "vector": [1.0, 0.0]},
            {"id": "a", "vector": [1.0, 0.0]},
            {"id": "c", "vector": [0.0, 1.0]},
        ]
        ranked = retrieval_benchmark.exact_cosine_rank([1.0, 0.0], rows)
        self.assertEqual([item["id"] for item, _ in ranked], ["b", "a", "c"])
        self.assertEqual([score for _, score in ranked], [1.0, 1.0, 0.0])
        for query, documents in (
            ([0.0, 0.0], rows),
            ([1.0, 0.0], [{"id": "bad", "vector": [1.0]}]),
            ([float("inf"), 0.0], rows),
            ([1.0, 0.0], [{"id": "bad", "vector": [float("nan"), 0.0]}]),
        ):
            with self.subTest(query=query, documents=documents), self.assertRaises(ValueError):
                retrieval_benchmark.exact_cosine_rank(query, documents)

    def test_quality_and_speed_gates_are_independent(self):
        baseline = {"mrr": 0.4, "ndcg_at_5": 0.3, "hit_at_5": 0.5}
        passed = retrieval_benchmark.evaluate_reranker_gates(
            {"mrr": 0.4, "ndcg_at_5": 0.31, "hit_at_5": 0.5, "p95_ms": 499},
            baseline,
        )
        self.assertEqual(passed, {"quality_gate": "PASS", "speed_gate": "PASS"})
        slow = retrieval_benchmark.evaluate_reranker_gates(
            {"mrr": 0.4, "ndcg_at_5": 0.3, "hit_at_5": 0.5, "p95_ms": 501},
            baseline,
        )
        self.assertEqual(slow, {"quality_gate": "PASS", "speed_gate": "FAIL"})
        missing_baseline = retrieval_benchmark.evaluate_reranker_gates(
            {"mrr": 0.5, "ndcg_at_5": 0.5, "hit_at_5": 1.0, "p95_ms": 100},
            None,
        )
        self.assertEqual(missing_baseline["quality_gate"], "INCONCLUSIVE")

    def test_percentile_treats_float_noise_around_p50_as_median(self):
        self.assertEqual(retrieval_benchmark._percentile([10.0, 20.0], 0.5), 15.0)
        self.assertEqual(
            retrieval_benchmark._percentile([10.0, 20.0], 0.5 + 1e-13),
            15.0,
        )

    def test_embedding_gate_requires_same_corpus_bge_baseline(self):
        current = {"hit_at_20": 0.5, "corpus_hash": "same"}
        self.assertEqual(
            retrieval_benchmark.evaluate_embedding_gate(
                current, {"hit_at_20": 0.5, "corpus_hash": "same"}
            ),
            "PASS",
        )
        self.assertEqual(
            retrieval_benchmark.evaluate_embedding_gate(
                current, {"hit_at_20": 0.6, "corpus_hash": "other"}
            ),
            "INCONCLUSIVE",
        )
        self.assertEqual(
            retrieval_benchmark.evaluate_embedding_gate(
                {"hit_at_20": 0.49, "corpus_hash": "same"},
                {"hit_at_20": 0.5, "corpus_hash": "same"},
            ),
            "FAIL",
        )
        for current_result, baseline_result in (
            ({"corpus_hash": "same"}, {"hit_at_20": 0.5, "corpus_hash": "same"}),
            ({"hit_at_20": 0.5, "corpus_hash": "same"}, None),
            ({"hit_at_20": 0.5, "corpus_hash": "same"}, {"corpus_hash": "same"}),
            ({"hit_at_20": 0.5}, {"hit_at_20": 0.5}),
            (
                {"metrics": None, "corpus_hash": "same"},
                {"metrics": {"hit_at_20": 0.5}, "corpus_hash": "same"},
            ),
            (
                {"hit_at_20": float("nan"), "corpus_hash": "same"},
                {"hit_at_20": 0.5, "corpus_hash": "same"},
            ),
        ):
            with self.subTest(current=current_result, baseline=baseline_result):
                self.assertEqual(
                    retrieval_benchmark.evaluate_embedding_gate(current_result, baseline_result),
                    "INCONCLUSIVE",
                )

    def test_reranker_fixture_completes_warmup_cases_and_reports_metrics(self):
        cases = [
            {"id": f"Q{i:02}", "path": f"src/{i}.py", "anchor": f"anchor-{i}", "query": f"query-{i}"}
            for i in range(30)
        ]
        workload = [
            {"case": case, "query": case["query"], "candidates": [
                {"file": case["path"], "content": case["anchor"]}
            ]}
            for case in cases
        ]
        calls = []

        def infer(query, candidates, deadline):
            calls.append(query)
            return [0.8] * len(candidates)

        result = retrieval_benchmark.run_reranker_model(
            "fixture-reranker",
            cases,
            workload,
            infer,
            case_timeout_seconds=120,
            suite_timeout_seconds=1800,
            measurement_source="fixture",
        )
        self.assertEqual(result["execution_status"], "SUCCESS")
        self.assertEqual(result["completed_cases"], 30)
        self.assertEqual(result["metrics"]["mrr"], 1.0)
        self.assertEqual(result["metrics"]["ndcg_at_5"], 1.0)
        self.assertEqual(result["metrics"]["hit_at_5"], 1.0)
        self.assertEqual(len(calls), 31)
        self.assertEqual(result["measurement_source"], "fixture")

    def test_reranker_warmup_over_case_deadline_blocks_all_cases(self):
        cases = [
            {"id": f"Q{i:02}", "path": f"src/{i}.py", "anchor": f"anchor-{i}"}
            for i in range(30)
        ]
        workload = [
            {
                "case": case,
                "query": f"query-{index}",
                "candidates": [{"file": case["path"], "content": case["anchor"]}],
            }
            for index, case in enumerate(cases)
        ]
        now = [0.0]
        calls = []

        def infer(query, candidates, deadline):
            calls.append(query)
            now[0] += 121
            return [0.8]

        result = retrieval_benchmark.run_reranker_model(
            "fixture-reranker",
            cases,
            workload,
            infer,
            case_timeout_seconds=120,
            suite_timeout_seconds=1800,
            clock=lambda: now[0],
        )

        self.assertEqual(result["execution_status"], "BLOCKED")
        self.assertEqual(result["completed_cases"], 0)
        self.assertEqual(result["not_run_cases"], 30)
        self.assertEqual(len(calls), 1)

    def test_reranker_case_over_120_seconds_is_not_successful(self):
        cases = [
            {"id": f"Q{i:02}", "path": f"src/{i}.py", "anchor": f"anchor-{i}"}
            for i in range(30)
        ]
        workload = [
            {
                "case": case,
                "query": f"query-{index}",
                "candidates": [{"file": case["path"], "content": case["anchor"]}],
            }
            for index, case in enumerate(cases)
        ]
        now = [0.0]
        calls = []

        def infer(query, candidates, deadline):
            calls.append(query)
            if len(calls) == 2:
                now[0] += 121
            return [0.8]

        result = retrieval_benchmark.run_reranker_model(
            "fixture-reranker",
            cases,
            workload,
            infer,
            case_timeout_seconds=120,
            suite_timeout_seconds=1800,
            clock=lambda: now[0],
        )

        self.assertEqual(result["details"][0]["execution_status"], "ERROR")
        self.assertEqual(result["details"][0]["failure_code"], "TIMEOUT")
        self.assertEqual(result["completed_cases"], 29)
        self.assertEqual(result["failed_cases"], 1)
        self.assertEqual(len(calls), 31)

    def test_reranking_models_share_one_suite_deadline(self):
        config = retrieval_benchmark.load_registry()
        config["models"] = [
            {
                "id": "bge-v2-m3-onnx-fp32",
                "approved": True,
                "runtime": "onnxruntime",
                "model_id": "BAAI/bge-reranker-v2-m3",
                "revision": "rev-a",
                "sha256": "a" * 64,
                "tokenizer_sha256": "b" * 64,
                "backend": "CPUExecutionProvider",
                "quantization": "FP32",
            },
            {
                "id": "student-v2",
                "approved": True,
                "runtime": "transformers",
                "model_id": "yohi/nexus-student-v2",
                "revision": "rev-b",
                "sha256": "c" * 64,
                "tokenizer_sha256": "d" * 64,
                "backend": "CPU",
                "quantization": "UNKNOWN",
            },
        ]
        now = [0.0]
        built = []
        ran = []
        cases = [{"id": f"Q{i:02}"} for i in range(30)]

        def run_model(model_id, *args, **kwargs):
            ran.append(model_id)
            now[0] = 1800.0
            return {
                "execution_status": "SUCCESS",
                "evaluation_status": "PASS",
                "completed_cases": 30,
                "failed_cases": 0,
                "not_run_cases": 0,
                "metrics": {"mrr": 1.0, "ndcg_at_5": 1.0, "hit_at_5": 1.0, "p95_ms": 1.0},
                "measurement_source": "runtime",
                "details": [],
            }

        with (
            patch.dict("os.environ", {"NEXUS_RETRIEVAL_REPO": "/synthetic/nexus"}),
            patch.object(retrieval_benchmark, "_fixed_assets_status", return_value=None),
            patch.object(
                retrieval_benchmark,
                "load_fixed_workload",
                return_value=(cases, [{"case": case, "query": "q", "candidates": []} for case in cases]),
            ),
            patch.object(retrieval_benchmark, "_resource_guard", return_value=lambda: None),
            patch.object(retrieval_benchmark.time, "monotonic", side_effect=lambda: now[0]),
            patch.object(
                retrieval_benchmark,
                "build_reranker_adapter",
                side_effect=lambda model, **kwargs: built.append(model["id"]) or (lambda *args: [1.0]),
            ),
            patch.object(retrieval_benchmark, "run_reranker_model", side_effect=run_model),
        ):
            result = retrieval_benchmark.run_reranking(config)

        self.assertEqual(built, ["bge-v2-m3-onnx-fp32"])
        self.assertEqual(ran, ["bge-v2-m3-onnx-fp32"])
        self.assertEqual(
            result["models"]["student-v2"]["execution_status"],
            "BLOCKED",
        )
        self.assertEqual(
            result["models"]["student-v2"]["not_run_cases"],
            30,
            result["models"]["student-v2"],
        )

    def test_resource_stop_preserves_partial_results_and_stops_all_later_work(self):
        config = retrieval_benchmark.load_registry()
        config["models"] = [
            {
                "id": "bge-v2-m3-onnx-fp32",
                "approved": True,
                "runtime": "onnxruntime",
                "model_id": "BAAI/bge-reranker-v2-m3",
                "revision": "rev-a",
                "sha256": "a" * 64,
                "tokenizer_sha256": "b" * 64,
                "backend": "CPUExecutionProvider",
                "quantization": "FP32",
            },
            {
                "id": "student-v2",
                "approved": True,
                "runtime": "transformers",
                "model_id": "yohi/nexus-student-v2",
                "revision": "rev-b",
                "sha256": "c" * 64,
                "tokenizer_sha256": "d" * 64,
                "backend": "CPU",
                "quantization": "UNKNOWN",
            },
            {
                "id": "bge-m3",
                "approved": True,
                "runtime": "ollama",
                "model_id": "bge-m3",
                "tag": "bge-m3",
                "digest": "sha256:" + "e" * 64,
                "backend": "CPU",
                "quantization": "UNKNOWN",
                "query_prefix": "",
                "document_prefix": "",
                "normalize_embeddings": True,
                "expected_dimensions": None,
            },
        ]
        cases = [
            {"id": f"Q{i:02}", "path": f"src/{i}.py", "anchor": f"anchor-{i}"}
            for i in range(30)
        ]
        workload = [
            {
                "case": case,
                "query": f"query-{index}",
                "candidates": [{"file": case["path"], "content": case["anchor"]}],
            }
            for index, case in enumerate(cases)
        ]
        builds = []
        safe_host = {
            "host": "synthetic",
            "platform": "linux",
            "cpu": "synthetic-cpu",
            "mem_available_bytes": 9 * 1024**3,
            "swap_free_bytes": 1024**3,
        }
        low_memory_host = {
            **safe_host,
            "mem_available_bytes": 7 * 1024**3,
        }

        original_run_reranking = retrieval_benchmark.run_reranking

        def run_reranking_for_suite(registry):
            return original_run_reranking(registry)

        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict("os.environ", {"NEXUS_RETRIEVAL_REPO": "/synthetic/nexus"}),
            patch.object(retrieval_benchmark, "_fixed_assets_status", return_value=None),
            patch.object(
                retrieval_benchmark,
                "load_fixed_workload",
                return_value=(cases, workload),
            ),
            patch.object(
                retrieval_benchmark.benchmark_tools,
                "_read_host",
                side_effect=[
                    safe_host, safe_host, safe_host, safe_host, safe_host,
                    low_memory_host, safe_host,
                ],
            ),
            patch.object(
                retrieval_benchmark,
                "build_reranker_adapter",
                side_effect=lambda model, **kwargs: (
                    builds.append(model["id"])
                    or (lambda query, candidates, deadline: [0.8] * len(candidates))
                ),
            ),
            patch.object(
                retrieval_benchmark,
                "run_reranking",
                side_effect=run_reranking_for_suite,
            ),
            patch.object(
                retrieval_benchmark,
                "run_embedding",
                return_value={
                    "execution_status": "BLOCKED",
                    "evaluation_status": "NOT_EVALUATED",
                    "completed_cases": 0,
                    "failed_cases": 0,
                    "not_run_cases": 30,
                    "models": {},
                },
            ) as embedding,
        ):
            summary = retrieval_benchmark.run_retrieval_suite(
                Path(directory) / "results",
                config=config,
            )

        reranking = summary["sub_suites"]["reranking"]
        stopped_model = reranking["models"]["bge-v2-m3-onnx-fp32"]
        later_model = reranking["models"]["student-v2"]
        self.assertEqual(stopped_model["completed_cases"], 1)
        self.assertEqual(stopped_model["not_run_cases"], 29)
        self.assertEqual(stopped_model["details"][0]["execution_status"], "SUCCESS")
        self.assertEqual(later_model["not_run_cases"], 30)
        self.assertEqual(builds, ["bge-v2-m3-onnx-fp32"])
        embedding.assert_not_called()
        self.assertEqual(summary["sub_suites"]["embedding"]["execution_status"], "BLOCKED")
        self.assertEqual(summary["sub_suites"]["embedding"]["not_run_cases"], 30)
        self.assertIn(
            "MemAvailable fell below",
            summary["sub_suites"]["embedding"]["reason"],
        )

    def test_resource_stopped_sub_suite_uses_fixed_case_count(self):
        stopped = retrieval_benchmark._resource_stopped_sub_suite(
            "reranking",
            {
                "policy": {"reranking": {"case_count": 1}},
                "models": [{"id": "student-v2"}],
            },
            "synthetic resource stop",
        )

        model = stopped["models"]["student-v2"]
        self.assertEqual(model["not_run_cases"], 30)
        self.assertEqual(len(model["details"]), 30)

    def test_embedding_model_resource_stop_keeps_completed_case_and_marks_rest_unrun(self):
        cases = [
            {"id": f"Q{i:02}", "path": f"src/{i}.py", "anchor": f"anchor-{i}", "query": f"q{i}"}
            for i in range(30)
        ]
        chunks = [
            {
                "id": f"chunk-{index}",
                "path": case["path"],
                "content": case["anchor"],
            }
            for index, case in enumerate(cases)
        ]
        checks = [0]

        def resource_check():
            checks[0] += 1
            if checks[0] == 62:
                raise retrieval_benchmark.ResourceGuardStop(
                    "Swap use increased continuously"
                )

        def embed_texts(texts, deadline):
            vectors = []
            for text in texts:
                index = (
                    int(text[1:])
                    if text.startswith("q")
                    else int(text.rsplit("-", 1)[1])
                )
                vector = [0.0] * 30
                vector[index] = 1.0
                vectors.append(vector)
            return vectors

        result = retrieval_benchmark.run_embedding_model(
            {
                "id": "bge-m3",
                "query_prefix": "",
                "document_prefix": "",
                "normalize_embeddings": True,
            },
            cases,
            {"chunks": chunks, "manifest_sha256": "f" * 64},
            embed_texts,
            request_timeout_seconds=120,
            model_timeout_seconds=3600,
            resource_check=resource_check,
        )

        self.assertEqual(result["execution_status"], "BLOCKED")
        self.assertEqual(result["completed_cases"], 1)
        self.assertEqual(result["not_run_cases"], 29)
        self.assertEqual(result["details"][0]["execution_status"], "SUCCESS")
        self.assertEqual(
            result["resource_stop_reason"],
            "Swap use increased continuously",
        )

    def test_embedding_query_timeout_preserves_completed_and_failure_details(self):
        cases = [
            {
                "id": f"Q{i:02}",
                "path": f"src/{i}.py",
                "anchor": f"anchor-{i}",
                "query": f"q{i}",
            }
            for i in range(30)
        ]
        chunks = [
            {
                "id": f"chunk-{index}",
                "path": case["path"],
                "content": case["anchor"],
            }
            for index, case in enumerate(cases)
        ]
        query_calls = [0]

        def embed_texts(texts, deadline):
            text = texts[0]
            if text.startswith("q"):
                query_calls[0] += 1
                if query_calls[0] == 2:
                    raise TimeoutError("synthetic embedding timeout")
                index = int(text[1:])
            else:
                index = int(text.rsplit("-", 1)[1])
            vector = [0.0] * 30
            vector[index] = 1.0
            return [vector]

        result = retrieval_benchmark.run_embedding_model(
            {
                "id": "bge-m3",
                "query_prefix": "",
                "document_prefix": "",
                "normalize_embeddings": True,
            },
            cases,
            {"chunks": chunks, "manifest_sha256": "f" * 64},
            embed_texts,
            request_timeout_seconds=120,
            model_timeout_seconds=3600,
        )

        self.assertEqual(result["execution_status"], "PARTIAL")
        self.assertEqual(result["completed_cases"], 1)
        self.assertEqual(result["failed_cases"], 1)
        self.assertEqual(result["not_run_cases"], 28)
        self.assertEqual(
            [row["execution_status"] for row in result["details"][:2]],
            ["SUCCESS", "ERROR"],
        )
        self.assertEqual(result["details"][1]["failure_code"], "TIMEOUT")
        self.assertEqual(
            [row["execution_status"] for row in result["details"][2:]],
            ["NOT_RUN"] * 28,
        )
        self.assertEqual(result["details"][0]["rank"], 1)

    def test_resource_guard_blocks_after_two_consecutive_swap_drops(self):
        host = {
            "mem_available_bytes": 9 * 1024**3,
            "swap_free_bytes": 1024**3,
        }
        host_after_first_drop = {**host, "swap_free_bytes": 900 * 1024**2}
        host_after_second_drop = {**host, "swap_free_bytes": 800 * 1024**2}
        with patch.object(
            retrieval_benchmark.benchmark_tools,
            "_read_host",
            side_effect=[host, host_after_first_drop, host_after_second_drop],
        ):
            guard = retrieval_benchmark._resource_guard()
            guard()
            with self.assertRaisesRegex(
                retrieval_benchmark.ResourceGuardStop,
                "Swap use increased continuously",
            ):
                guard()

    def test_student_adapter_checks_deadline_and_exposes_deadline_aware_inference(self):
        model = {
            "id": "student-v2",
            "local_path": "student",
            "tokenizer_path": "student-tokenizer",
            "sha256": "a" * 64,
            "tokenizer_sha256": "b" * 64,
        }
        with (
            patch.object(retrieval_benchmark, "_resolve_model_dir", side_effect=[Path("/models/student"), Path("/models/tokenizer")]),
            patch.object(retrieval_benchmark, "_tree_digest", side_effect=["a" * 64, "b" * 64]),
            patch("real_search.benchmark.scorer", return_value=lambda query, candidates: [0.75] * len(candidates)) as scorer,
        ):
            infer = retrieval_benchmark.build_student_reranker(model, threads=2, max_length=128)

        scorer.assert_called_once_with(
            "/models/student",
            False,
            2,
            1,
            128,
            tokenizer_path="/models/tokenizer",
        )
        scores = infer("query", [{"content": "candidate"}], float("inf"))
        self.assertEqual(scores, [0.75])
        with self.assertRaises(TimeoutError):
            infer("query", [{"content": "candidate"}], 0)

    def test_embedding_fixture_runs_exact_search_and_finds_recovered_cases(self):
        cases = [
            {"id": f"Q{i:02}", "path": f"src/{i}.py", "anchor": f"anchor-{i}", "query": f"q{i}"}
            for i in range(30)
        ]
        chunks = [
            {
                "id": f"chunk-{i}",
                "path": case["path"],
                "start_line": 1,
                "end_line": 1,
                "content_sha256": retrieval_benchmark.sha256_text(case["anchor"]),
                "content": case["anchor"],
            }
            for i, case in enumerate(cases)
        ]
        corpus = {"chunks": chunks, "manifest_sha256": "c" * 64}
        captures = [[] for _ in cases]

        def embed_texts(texts, deadline):
            vectors = []
            for text in texts:
                if text.startswith("q"):
                    index = int(text[1:])
                else:
                    index = int(text.split("src/", 1)[1].split(".py", 1)[0])
                vector = [0.0] * 30
                vector[index] = 1.0
                vectors.append(vector)
            return vectors

        result = retrieval_benchmark.run_embedding_model(
            {"id": "fixture-embedder", "query_prefix": "", "document_prefix": "doc:{path}|", "normalize_embeddings": True},
            cases,
            corpus,
            embed_texts,
            capture_candidates=captures,
            request_timeout_seconds=120,
            model_timeout_seconds=3600,
            measurement_source="fixture",
        )
        self.assertEqual(result["execution_status"], "SUCCESS")
        self.assertEqual(result["metrics"]["hit_at_20"], 1.0)
        self.assertEqual(result["metrics"]["mrr"], 1.0)
        self.assertEqual(result["metrics"]["top_k_definition"], "exact cosine ranking prefix")
        self.assertEqual(result["recovered_case_ids"], [case["id"] for case in cases])
        self.assertEqual(result["measurement_source"], "fixture")
        self.assertEqual(
            retrieval_benchmark.evaluate_embedding_gate(
                result,
                {
                    "metrics": {"hit_at_20": 1.0},
                    "corpus_hash": corpus["manifest_sha256"],
                },
            ),
            "PASS",
        )
        self.assertEqual(
            retrieval_benchmark.evaluate_embedding_gate(
                {"metrics": {"hit_at_20": 0.4}, "corpus_hash": corpus["manifest_sha256"]},
                {
                    "metrics": {"hit_at_20": 0.5},
                    "corpus_hash": corpus["manifest_sha256"],
                },
            ),
            "FAIL",
        )

    def test_embedding_vector_validation_rejects_count_dimension_nan_and_zero_norm(self):
        valid = retrieval_benchmark.validate_vectors([[3, 4]], 1, normalize=True)
        self.assertEqual(valid, [[0.6, 0.8]])
        for vectors, count, dimensions in (
            ([[1.0]], 2, None),
            ([[1.0, 2.0]], 1, 3),
            ([[float("inf")]], 1, None),
            ([[0.0, 0.0]], 1, None),
        ):
            with self.subTest(vectors=vectors), self.assertRaises(ValueError):
                retrieval_benchmark.validate_vectors(vectors, count, expected_dimensions=dimensions)

    def test_ollama_embeddings_request_cpu_only_backend(self):
        requests = []

        class FakeClient:
            def request(self, path, payload, *, deadline):
                requests.append((path, payload, deadline))
                return {"embeddings": [[1.0, 0.0]]}

        vectors = retrieval_benchmark.ollama_embed_texts(
            FakeClient(),
            {"tag": "bge-m3", "expected_dimensions": 2},
            ["query"],
            123.0,
        )

        self.assertEqual(vectors, [[1.0, 0.0]])
        self.assertEqual(requests[0][0], "/api/embed")
        self.assertEqual(requests[0][1]["options"], {"num_gpu": 0})
        self.assertEqual(requests[0][2], 123.0)

    def test_registry_rejects_model_or_policy_contract_changes(self):
        original = json.loads(Path(retrieval_benchmark.CONFIG).read_text(encoding="utf-8"))
        variants = []
        changed_model = json.loads(json.dumps(original))
        changed_model["models"][0]["runtime"] = "remote"
        variants.append(changed_model)
        changed_policy = json.loads(json.dumps(original))
        changed_policy["policy"]["reranking"]["max_length"] = 8192
        variants.append(changed_policy)

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "registry.json"
            for config in variants:
                path.write_text(json.dumps(config), encoding="utf-8")
                with self.subTest(config=config), self.assertRaises(ValueError):
                    retrieval_benchmark.load_registry(path)

    def test_fixed_capture_from_shared_owner_checkout_is_found_read_only(self):
        registry = retrieval_benchmark.load_registry()

        status = retrieval_benchmark._fixed_assets_status(registry)
        if status is not None:
            self.skipTest(f"fixed retrieval assets unavailable in this checkout: {status}")
        self.assertIsNone(status)

    def test_early_reranking_asset_block_counts_each_model_case(self):
        config = retrieval_benchmark.load_registry()
        with patch.object(
            retrieval_benchmark,
            "_fixed_assets_status",
            return_value="synthetic fixed asset missing",
        ):
            result = retrieval_benchmark.run_reranking(config)

        self.assertEqual(len(result["models"]), 4)
        self.assertEqual(result["not_run_cases"], 120)

    def test_early_embedding_corpus_block_counts_each_model_case(self):
        config = retrieval_benchmark.load_registry()
        with patch.object(
            retrieval_benchmark,
            "_fixed_assets_status",
            return_value=None,
        ):
            result = retrieval_benchmark.run_embedding(config)

        self.assertEqual(len(result["models"]), 2)
        self.assertEqual(result["not_run_cases"], 60)

    def test_stable_rank_and_existing_metrics_keep_ties_in_capture_order(self):
        candidates = [
            {"file": "z.py", "content": "other"},
            {"file": "answer.py", "content": "anchor"},
            {"file": "third.py", "content": "other"},
        ]
        ranked = retrieval_benchmark.rank_candidates(candidates, [0.2, 0.9, 0.9])

        self.assertEqual(ranked, [candidates[1], candidates[2], candidates[0]])
        self.assertEqual(
            retrieval_benchmark.evaluate_ranks([1, None, 5])["hit_at_5"],
            2 / 3,
        )

    def test_onnx_scores_require_one_finite_logit_for_each_candidate(self):
        scores = retrieval_benchmark.validate_onnx_logits([[40.0], [39.0]], 2)
        self.assertEqual(scores, [40.0, 39.0])
        for output, count in (([[0.1]], 2), ([[0.1, 0.2]], 1), ([[float("nan")]], 1)):
            with self.subTest(output=output), self.assertRaises(ValueError):
                retrieval_benchmark.validate_onnx_logits(output, count)

    def test_onnx_adapter_checks_deadline_after_preprocessing_before_batch_one_run(self):
        session_runs = []
        tokenized_pairs = []

        class FakeTokenizer:
            @staticmethod
            def from_pretrained(*args, **kwargs):
                return FakeTokenizer()

            def __call__(self, queries, texts, **kwargs):
                tokenized_pairs.extend(zip(queries, texts))
                rows = [[index + 1 for index in range(len(text))] for text in texts]
                if kwargs.get("truncation"):
                    rows = [row[:kwargs["max_length"]] for row in rows]
                return {
                    "input_ids": rows,
                    "attention_mask": [[1] * len(row) for row in rows],
                }

        class FakeInput:
            def __init__(self, name):
                self.name = name
                self.type = "tensor(int64)"

        class FakeOutput:
            name = "logits"
            shape = [None, 1]

        class FakeTensor:
            def __init__(self, value):
                self.value = value

            def tolist(self):
                return self.value

        class FakeSession:
            def get_providers(self):
                return ["CPUExecutionProvider"]

            def get_inputs(self):
                return [FakeInput("input_ids"), FakeInput("attention_mask")]

            def get_outputs(self):
                return [FakeOutput()]

            def run(self, output_names, feeds):
                session_runs.append(feeds)
                scores = [40.0, 42.0, 41.0]
                if len(feeds["input_ids"]) == 1:
                    rows = [[scores[len(session_runs) - 1]]]
                else:
                    rows = [[score] for score in scores[: len(feeds["input_ids"])]]
                return [FakeTensor(rows)]

        session = FakeSession()
        numpy_module = types.ModuleType("numpy")
        numpy_module.int64 = "int64"
        numpy_module.int32 = "int32"
        numpy_module.asarray = lambda value, dtype=None: value
        ort_module = types.ModuleType("onnxruntime")
        ort_module.SessionOptions = type("SessionOptions", (), {})
        ort_module.ExecutionMode = types.SimpleNamespace(ORT_SEQUENTIAL="sequential")
        ort_module.InferenceSession = lambda *args, **kwargs: session
        transformers_module = types.ModuleType("transformers")
        transformers_module.AutoTokenizer = FakeTokenizer
        model = {
            "id": "bge-v2-m3-onnx-fp32",
            "local_path": "model",
            "tokenizer_path": "tokenizer",
            "sha256": "a" * 64,
            "tokenizer_sha256": "b" * 64,
            "model_file": "model.onnx",
        }
        with tempfile.TemporaryDirectory() as directory:
            model_root = Path(directory) / "model"
            model_root.mkdir()
            (model_root / "model.onnx").write_bytes(b"synthetic")
            tokenizer_root = Path(directory) / "tokenizer"
            tokenizer_root.mkdir()
            with (
                patch.dict(
                    sys.modules,
                    {
                        "numpy": numpy_module,
                        "onnxruntime": ort_module,
                        "transformers": transformers_module,
                    },
                ),
                patch.object(
                    retrieval_benchmark,
                    "_resolve_model_dir",
                    side_effect=[model_root, tokenizer_root],
                ),
                patch.object(
                    retrieval_benchmark,
                    "_tree_digest",
                    side_effect=["a" * 64, "b" * 64],
                ),
            ):
                infer = retrieval_benchmark.build_onnx_reranker(
                    model, threads=2, max_length=2
                )
                scores, truncated = infer(
                    "query",
                    [
                        {"content": "a"},
                        {"content": "bb"},
                        {"content": "ccc"},
                    ],
                    float("inf"),
                )
                successful_session_runs = list(session_runs)
                successful_tokenized_pairs = list(tokenized_pairs)
                session_runs.clear()
                with (
                    patch.object(
                        retrieval_benchmark.time,
                        "monotonic",
                        side_effect=[0.0, 10.1],
                    ),
                    self.assertRaisesRegex(
                        TimeoutError,
                        "reranker query deadline exceeded",
                    ),
                ):
                    infer("query", [{"content": "preprocessing-expired"}], 10.0)
                self.assertEqual(session_runs, [])

        self.assertEqual(
            tokenized_pairs[-2:],
            [
                ("query", "preprocessing-expired"),
                ("query", "preprocessing-expired"),
            ],
        )
        self.assertEqual(len(successful_session_runs), 3)
        self.assertEqual(
            [len(feed["input_ids"]) for feed in successful_session_runs],
            [1, 1, 1],
        )
        self.assertEqual(
            successful_tokenized_pairs,
            [
                ("query", "a"),
                ("query", "a"),
                ("query", "bb"),
                ("query", "bb"),
                ("query", "ccc"),
                ("query", "ccc"),
            ],
        )
        self.assertEqual(truncated, 1)
        for score, expected in zip(
            scores,
            [40.0, 42.0, 41.0],
            strict=True,
        ):
            self.assertEqual(score, expected)
        ranked = retrieval_benchmark.rank_candidates(
            [
                {"content": "a"},
                {"content": "bb"},
                {"content": "ccc"},
            ],
            scores,
        )
        self.assertEqual([item["content"] for item in ranked], ["bb", "ccc", "a"])

    def test_retrieval_runs_reranking_when_embedding_corpus_is_blocked(self):
        with tempfile.TemporaryDirectory() as temporary:
            results = Path(temporary) / "results"
            with patch.object(
                retrieval_benchmark,
                "run_reranking",
                return_value={
                    "execution_status": "BLOCKED",
                    "evaluation_status": "NOT_EVALUATED",
                    "completed_cases": 0,
                    "failed_cases": 0,
                    "not_run_cases": 30,
                    "models": {},
                },
            ) as reranking, patch.object(
                retrieval_benchmark,
                "run_embedding",
                return_value={
                    "execution_status": "BLOCKED",
                    "evaluation_status": "NOT_EVALUATED",
                    "completed_cases": 0,
                    "failed_cases": 0,
                    "not_run_cases": 30,
                    "models": {},
                },
            ) as embedding:
                summary = retrieval_benchmark.run_retrieval_suite(results)

            self.assertEqual(reranking.call_count, 1)
            self.assertEqual(embedding.call_count, 1)
            self.assertEqual(summary["suite_id"], "nexus-retrieval-v1")
            self.assertEqual(summary["sub_suites"]["reranking"]["execution_status"], "BLOCKED")
            self.assertEqual(summary["sub_suites"]["embedding"]["execution_status"], "BLOCKED")
            run_dir = results / summary["run_id"]
            self.assertTrue((run_dir / "summary.json").is_file())
            self.assertTrue((run_dir / "details.jsonl").is_file())
            self.assertTrue((run_dir / "report.md").is_file())
            loaded = json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))
            details = [
                json.loads(line)
                for line in (run_dir / "details.jsonl").read_text(encoding="utf-8").splitlines()
            ]
            self.assertEqual(
                retrieval_benchmark.render_retrieval_report(loaded, details),
                (run_dir / "report.md").read_text(encoding="utf-8"),
            )

    def test_fixture_case_details_are_saved_and_rendered_by_integrated_suite(self):
        with tempfile.TemporaryDirectory() as directory:
            results = Path(directory) / "results"
            model_result = {
                "execution_status": "SUCCESS",
                "evaluation_status": "PASS",
                "completed_cases": 1,
                "failed_cases": 0,
                "not_run_cases": 0,
                "metrics": {"mrr": 1.0, "p95_ms": 1.0},
                "measurement_source": "fixture",
                "details": [{
                    "case_id": "Q00",
                    "execution_status": "SUCCESS",
                    "rank": 1,
                    "elapsed_ms": 1.0,
                    "failure_code": None,
                }],
            }
            sub_suite = {
                "execution_status": "SUCCESS",
                "evaluation_status": "PASS",
                "completed_cases": 1,
                "failed_cases": 0,
                "not_run_cases": 0,
                "metrics": {},
                "models": {
                    "fixture-model": model_result,
                    "fixture-model-2": {
                        **model_result,
                        "metrics": {"mrr": 0.8, "p50_ms": 2.0, "p95_ms": 3.0},
                    },
                },
            }
            with (
                patch.object(retrieval_benchmark, "run_reranking", return_value=sub_suite),
                patch.object(retrieval_benchmark, "run_embedding", return_value=sub_suite),
            ):
                summary = retrieval_benchmark.run_retrieval_suite(
                    results,
                    config=retrieval_benchmark.load_registry(),
                )
            run_dir = results / summary["run_id"]
            rows = [
                json.loads(line)
                for line in (run_dir / "details.jsonl").read_text(encoding="utf-8").splitlines()
            ]
            self.assertTrue(any(row.get("case_id") == "Q00" for row in rows))
            report = (run_dir / "report.md").read_text(encoding="utf-8")
            self.assertIn("| Sub-suite | Model | Case | Status | Rank | Error |", report)
            self.assertIn(
                "| reranking | fixture-model | Q00 | SUCCESS | 1 | — |",
                report,
            )
            self.assertIn(
                "| embedding | fixture-model-2 | Q00 | SUCCESS | 1 | — |",
                report,
            )
            self.assertEqual(summary["metrics"]["p50_ms"], 2.0)
            self.assertEqual(summary["metrics"]["p95_ms"], 3.0)
            self.assertEqual(summary["measurement_source"], "fixture")
            self.assertEqual(summary["comparison_identity"]["measurement_source"], "fixture")
            comparison = retrieval_benchmark.benchmark_tools.compare_runs(summary, summary)
            self.assertEqual(comparison["status"], "REFERENCE_ONLY")
            self.assertFalse(comparison["performance_regression_judged"])

    def test_runtime_comparison_identity_records_verified_model_evidence(self):
        reranker_identity = {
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
        }
        embedder_identity = {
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
        }

        def completed_sub_suite(model_id, identity):
            return {
                "execution_status": "SUCCESS",
                "evaluation_status": "PASS",
                "completed_cases": 30,
                "failed_cases": 0,
                "not_run_cases": 0,
                "models": {
                    model_id: {
                        "execution_status": "SUCCESS",
                        "evaluation_status": "PASS",
                        "completed_cases": 30,
                        "failed_cases": 0,
                        "not_run_cases": 0,
                        "measurement_source": "runtime",
                        "model_identity": identity,
                        "metrics": {"p50_ms": 10, "p95_ms": 20},
                    }
                },
            }

        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(
                retrieval_benchmark,
                "run_reranking",
                return_value=completed_sub_suite("bge", reranker_identity),
            ),
            patch.object(
                retrieval_benchmark,
                "run_embedding",
                return_value=completed_sub_suite("bge", embedder_identity),
            ),
        ):
            summary = retrieval_benchmark.run_retrieval_suite(
                Path(directory) / "results",
                config=retrieval_benchmark.load_registry(),
            )

        self.assertEqual(
            summary["comparison_identity"]["model_identity"],
            {
                "reranking/bge": reranker_identity,
                "embedding/bge": embedder_identity,
            },
        )
        self.assertEqual(summary["comparison_identity"]["measurement_source"], "runtime")
        self.assertEqual(
            retrieval_benchmark.benchmark_tools.compare_runs(summary, summary)["status"],
            "COMPARABLE",
        )

    def test_successful_reranker_records_its_pinned_runtime_identity(self):
        config = retrieval_benchmark.load_registry()
        model = next(
            item for item in config["models"]
            if item["id"] == "bge-v2-m3-onnx-fp32"
        )
        model.update({
            "approved": True,
            "revision": "rev-a",
            "sha256": "a" * 64,
            "tokenizer_sha256": "b" * 64,
        })
        config["models"] = [model]
        cases = [{"id": f"Q{i:02}"} for i in range(30)]
        workload = [{"case": case, "query": "q", "candidates": []} for case in cases]
        measured = {
            "execution_status": "SUCCESS",
            "evaluation_status": "INCONCLUSIVE",
            "completed_cases": 30,
            "failed_cases": 0,
            "not_run_cases": 0,
            "metrics": {
                "mrr": 1.0,
                "ndcg_at_5": 1.0,
                "hit_at_5": 1.0,
                "p95_ms": 10.0,
            },
            "measurement_source": "runtime",
            "details": [],
        }

        with (
            patch.dict("os.environ", {"NEXUS_RETRIEVAL_REPO": "/synthetic/nexus"}),
            patch.object(retrieval_benchmark, "_fixed_assets_status", return_value=None),
            patch.object(
                retrieval_benchmark,
                "load_fixed_workload",
                return_value=(cases, workload),
            ),
            patch.object(retrieval_benchmark, "_resource_guard", return_value=lambda: None),
            patch.object(retrieval_benchmark, "build_reranker_adapter", return_value=lambda *args: [1.0]),
            patch.object(retrieval_benchmark, "run_reranker_model", return_value=measured),
            patch.object(
                retrieval_benchmark,
                "_reranker_runtime_versions",
                return_value={"onnxruntime": "1.20.0", "transformers": "4.46.0"},
            ),
        ):
            result = retrieval_benchmark.run_reranking(config)

        identity = result["models"]["bge-v2-m3-onnx-fp32"]["model_identity"]
        self.assertEqual(identity["sha256"], "a" * 64)
        self.assertEqual(identity["tokenizer_sha256"], "b" * 64)
        self.assertEqual(identity["runtime_version"]["onnxruntime"], "1.20.0")
        self.assertEqual(identity["backend"], "CPUExecutionProvider")
        self.assertEqual(identity["max_length"], 256)

    def test_reranking_releases_prior_adapter_before_next_resource_check(self):
        config = retrieval_benchmark.load_registry(UNAPPROVED_REGISTRY)
        approved = {"horizon-multilingual-reranker-small", "bge-v2-m3-onnx-fp32"}
        for model in config["models"]:
            if model["id"] in approved:
                model.update({
                    "approved": True,
                    "revision": "rev-a",
                    "sha256": "a" * 64,
                    "tokenizer_sha256": "b" * 64,
                })
        cases = [{"id": f"Q{i:02}"} for i in range(30)]
        workload = [{"case": case, "query": "q", "candidates": []} for case in cases]
        first_adapter = [None]
        resource_checks = [0]
        released_at_next_check = []
        built = []

        def resource_check():
            resource_checks[0] += 1
            if resource_checks[0] == 2:
                released_at_next_check.append(first_adapter[0]() is None)

        def build_adapter(model, **kwargs):
            def infer(query, candidates, deadline):
                return [1.0] * len(candidates)

            built.append(model["id"])
            if len(built) == 1:
                first_adapter[0] = weakref.ref(infer)
            return infer

        def run_model(model_id, cases, workload, infer, **kwargs):
            return {
                "execution_status": "SUCCESS",
                "evaluation_status": "INCONCLUSIVE",
                "completed_cases": 30,
                "failed_cases": 0,
                "not_run_cases": 0,
                "metrics": {
                    "mrr": 1.0,
                    "ndcg_at_5": 1.0,
                    "hit_at_5": 1.0,
                    "p95_ms": 10.0,
                },
                "measurement_source": "runtime",
                "details": [],
            }

        with (
            patch.dict("os.environ", {"NEXUS_RETRIEVAL_REPO": "/synthetic/nexus"}),
            patch.object(retrieval_benchmark, "_fixed_assets_status", return_value=None),
            patch.object(
                retrieval_benchmark,
                "load_fixed_workload",
                return_value=(cases, workload),
            ),
            patch.object(
                retrieval_benchmark,
                "_resource_guard",
                return_value=resource_check,
            ),
            patch.object(
                retrieval_benchmark,
                "build_reranker_adapter",
                new=build_adapter,
            ),
            patch.object(retrieval_benchmark, "run_reranker_model", new=run_model),
            patch.object(
                retrieval_benchmark,
                "_reranker_runtime_versions",
                return_value={"onnxruntime": "1.20.0", "transformers": "4.46.0"},
            ),
        ):
            retrieval_benchmark.run_reranking(config)

        self.assertEqual(resource_checks[0], 2)
        self.assertEqual(released_at_next_check, [True])

    def test_report_command_rebuilds_measurement_source_from_saved_summary(self):
        summary = {
            "run_id": "retrieval-fixture",
            "suite_id": "nexus-retrieval-v1",
            "execution_status": "SUCCESS",
            "evaluation_status": "PASS",
            "measurement_source": "fixture",
            "sub_suites": {},
            "policy_hash": "policy",
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "results"
            with patch.object(
                retrieval_benchmark.benchmark_tools,
                "_validated_results_path",
                side_effect=lambda path: Path(path),
            ):
                run_dir = retrieval_benchmark.benchmark_tools.save_run(
                    root, summary["run_id"], summary, [], report="stale report\n"
                )
                output = io.StringIO()
                with redirect_stdout(output):
                    status = retrieval_benchmark.benchmark_tools.main(
                        ["report", "--results", str(root)]
                    )

            self.assertEqual(status, 0)
            report = (run_dir / "report.md").read_text(encoding="utf-8")
            self.assertIn("Measurement source: **fixture**", report)
            self.assertEqual(output.getvalue(), report)

    def test_retrieval_report_is_rebuilt_from_saved_summary_and_details(self):
        summary = {
            "run_id": "retrieval-fixture",
            "measurement_source": "mixed",
            "execution_status": "BLOCKED",
            "evaluation_status": "NOT_EVALUATED",
            "sub_suites": {
                "reranking": {
                    "execution_status": "SUCCESS",
                    "models": {
                        "fixture": {
                            "execution_status": "SUCCESS",
                            "evaluation_status": "PASS",
                            "quality_gate": "PASS",
                            "speed_gate": "PASS",
                            "measurement_source": "fixture",
                            "metrics": {"mrr": 1.0, "p95_ms": 12.5},
                        }
                    },
                },
                "embedding": {"execution_status": "BLOCKED", "reason": "corpus is unavailable"},
            },
        }

        report = retrieval_benchmark.render_retrieval_report(summary, [])

        self.assertIn("Measurement source: **mixed**", report)
        self.assertIn("| reranking | SUCCESS", report)
        self.assertIn("| reranking | fixture | fixture | SUCCESS", report)
        self.assertIn("| PASS | PASS | 1.0 | 12.5 |", report)
        self.assertIn("| embedding | BLOCKED", report)
        self.assertIn("corpus is unavailable", report)


class FixedWorkloadTests(unittest.TestCase):
    """load_fixed_workload against the capture format real_search.benchmark writes."""

    def setUp(self):
        from real_search import benchmark as real_search

        self.real_search = real_search
        self.cases = real_search.load_cases()["cases"]
        self.sources = {}
        for case in self.cases:
            lines = self.sources.setdefault(case["path"], [])
            lines.extend([""] * (case["line"] - len(lines)))
            lines[case["line"] - 1] = case["anchor"]

    def capture(self):
        return {
            "schema": 1,
            "status": "CAPTURED_OWNER_ATTESTED_RUNTIME",
            "source_commit": retrieval_benchmark.NEXUS_SOURCE_REVISION,
            "cases_sha256": retrieval_benchmark.CASE_SHA256,
            "runtime_attestation": "test",
            "queries": [
                {
                    "id": case["id"],
                    "retrieval_ms": 1.0,
                    "candidates": [{"file": case["path"], "content": case["anchor"]}],
                }
                for case in self.cases
            ],
        }

    def load(self, capture, cases=None):
        def read(path):
            return "\n".join(self.sources[path])

        with tempfile.TemporaryDirectory() as root:
            Path(root, "capture.json").write_text(
                json.dumps(capture, ensure_ascii=False), encoding="utf-8"
            )
            with (
                patch.object(retrieval_benchmark, "_asset_root", return_value=Path(root)),
                patch.object(self.real_search, "verify_repo"),
                patch.object(self.real_search, "source_reader", return_value=read),
                patch.object(
                    self.real_search,
                    "regenerated_import_reader",
                    return_value=lambda path, source: frozenset(),
                ),
                patch.object(
                    self.real_search,
                    "load_cases",
                    return_value={"cases": self.cases if cases is None else cases},
                ),
            ):
                return retrieval_benchmark.load_fixed_workload(
                    Path(root), {"capture_path": "capture.json"}
                )

    def test_query_text_comes_from_the_fixed_cases(self):
        cases, workload = self.load(self.capture())

        self.assertEqual(len(workload), 30)
        self.assertEqual(
            [(row["case"]["id"], row["query"]) for row in workload],
            [(case["id"], case["query"]) for case in cases],
        )

    def test_capture_query_equal_to_the_case_query_is_accepted(self):
        capture = self.capture()
        for row, case in zip(capture["queries"], self.cases):
            row["query"] = case["query"]

        _, workload = self.load(capture)

        self.assertEqual(workload[0]["query"], self.cases[0]["query"])

    def test_capture_query_that_differs_from_the_case_query_is_rejected(self):
        for value in ("different text", "", None, 7):
            capture = self.capture()
            for row, case in zip(capture["queries"], self.cases):
                row["query"] = case["query"]
            capture["queries"][3]["query"] = value
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.load(capture)

    def test_case_query_must_be_non_blank_text(self):
        for value in ("", "   ", None, 7):
            cases = [dict(case) for case in self.cases]
            cases[0]["query"] = value
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.load(self.capture(), cases=cases)

    def test_capture_rows_must_match_case_ids_order_and_count(self):
        reordered, short, extra = self.capture(), self.capture(), self.capture()
        reordered["queries"][:2] = reversed(reordered["queries"][:2])
        short["queries"].pop()
        extra["queries"].append(dict(extra["queries"][-1]))
        for name, capture in (("reordered", reordered), ("short", short), ("extra", extra)):
            with self.subTest(name), self.assertRaises(ValueError):
                self.load(capture)

    def test_source_anchor_check_still_applies(self):
        case = self.cases[0]
        self.sources[case["path"]][case["line"] - 1] = "something else"
        capture = self.capture()
        for row in capture["queries"]:
            row["candidates"] = []

        with self.assertRaises(ValueError):
            self.load(capture)

class CommittedRegistryTests(unittest.TestCase):
    """The registry tracked by Git must not carry owner approvals or identity pins.

    Local, unstaged approvals in the working tree are allowed and never read.
    """

    def test_committed_default_registry_stays_unapproved(self):
        if not (REPO_ROOT / ".git").exists():
            self.skipTest("UNVERIFIED: no Git metadata, committed registry was not checked")
        assert_committed_registry_unapproved(REPO_ROOT)

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.repo = Path(temporary.name)

    def registry(self):
        return json.loads(UNAPPROVED_REGISTRY.read_text(encoding="utf-8"))

    def approved_registry(self):
        config = self.registry()
        model = next(m for m in config["models"] if m["id"] == "bge-m3")
        model.update(approved=True, tag="bge-m3", digest="sha256:" + "a" * 64)
        return config

    def write(self, config):
        (self.repo / REGISTRY_NAME).write_text(json.dumps(config), encoding="utf-8")

    def stage(self, config):
        self.write(config)
        run_git(self.repo, "add", REGISTRY_NAME)

    def commit(self, config):
        self.stage(config)
        run_git(
            self.repo,
            "-c", "user.name=test", "-c", "user.email=test@example.invalid",
            "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null",
            "commit", "-q", "-m", "synthetic",
        )

    def init_repo(self):
        run_git(self.repo, "init", "-q")
        self.commit(self.registry())

    def test_unstaged_local_approval_does_not_change_the_result(self):
        self.init_repo()
        self.write(self.approved_registry())

        assert_committed_registry_unapproved(self.repo)

    def test_committed_approval_is_rejected(self):
        self.init_repo()
        self.commit(self.approved_registry())

        with self.assertRaisesRegex(AssertionError, "HEAD"):
            assert_committed_registry_unapproved(self.repo)

    def test_staged_approval_is_rejected(self):
        self.init_repo()
        self.stage(self.approved_registry())

        with self.assertRaisesRegex(AssertionError, "index"):
            assert_committed_registry_unapproved(self.repo)

    def test_committed_approval_is_rejected_even_with_a_staged_revert(self):
        self.init_repo()
        self.commit(self.approved_registry())
        self.stage(self.registry())

        with self.assertRaisesRegex(AssertionError, "HEAD"):
            assert_committed_registry_unapproved(self.repo)

    def test_committed_identity_pin_without_approval_is_rejected(self):
        self.init_repo()
        config = self.registry()
        config["models"][0]["sha256"] = "a" * 64
        self.commit(config)

        with self.assertRaisesRegex(ValueError, "must not pin"):
            assert_committed_registry_unapproved(self.repo)

    def test_committed_corpus_approval_is_rejected(self):
        self.init_repo()
        config = self.registry()
        config["corpus"] = {
            "manifest_path": "manifest.json",
            "manifest_sha256": "b" * 64,
            "chunks_path": "chunks.jsonl",
            "chunks_sha256": "c" * 64,
            "owner_approved_complete": True,
        }
        self.commit(config)

        with self.assertRaisesRegex(AssertionError, "corpus=True"):
            assert_committed_registry_unapproved(self.repo)

    def test_committed_legacy_schema_identity_pin_without_approval_is_rejected(self):
        self.init_repo()
        legacy = self.registry()
        legacy["policy"] = {"id": "issue-31-retrieval-v2"}
        legacy["models"][-1]["sha256"] = "a" * 64
        self.commit(legacy)

        with self.assertRaisesRegex(AssertionError, "pins unapproved models"):
            assert_committed_registry_unapproved(self.repo)

    def test_missing_git_metadata_is_reported_as_unverified(self):
        with patch(f"{__name__}.REPO_ROOT", self.repo):
            with self.assertRaisesRegex(unittest.SkipTest, "UNVERIFIED"):
                self.test_committed_default_registry_stays_unapproved()

    def test_broken_git_metadata_fails_instead_of_skipping(self):
        (self.repo / ".git").mkdir()

        with patch(f"{__name__}.REPO_ROOT", self.repo):
            with self.assertRaises(subprocess.CalledProcessError):
                self.test_committed_default_registry_stays_unapproved()


if __name__ == "__main__":
    unittest.main()
