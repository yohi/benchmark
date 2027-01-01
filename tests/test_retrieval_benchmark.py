import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import retrieval_benchmark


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
        registry = retrieval_benchmark.load_registry()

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
            patch("real_search.benchmark.scorer", return_value=lambda query, candidates: [0.75] * len(candidates)),
        ):
            infer = retrieval_benchmark.build_student_reranker(model, threads=2, max_length=128)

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

        self.assertIsNone(retrieval_benchmark._fixed_assets_status(registry))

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
        scores = retrieval_benchmark.normalize_onnx_scores([[0.1], [0.2]], 2)
        self.assertAlmostEqual(scores[0], 0.5249791875)
        self.assertAlmostEqual(scores[1], 0.5498339973)
        for output, count in (([[0.1]], 2), ([[0.1, 0.2]], 1), ([[float("nan")]], 1)):
            with self.subTest(output=output), self.assertRaises(ValueError):
                retrieval_benchmark.normalize_onnx_scores(output, count)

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
            self.assertIn("Q00", (run_dir / "report.md").read_text(encoding="utf-8"))
            self.assertEqual(summary["metrics"]["p50_ms"], 2.0)
            self.assertEqual(summary["metrics"]["p95_ms"], 3.0)
            self.assertEqual(summary["measurement_source"], "fixture")
            self.assertEqual(summary["comparison_identity"]["measurement_source"], "fixture")
            comparison = retrieval_benchmark.benchmark_tools.compare_runs(summary, summary)
            self.assertEqual(comparison["status"], "REFERENCE_ONLY")
            self.assertFalse(comparison["performance_regression_judged"])

    def test_retrieval_report_is_rebuilt_from_saved_summary_and_details(self):
        summary = {
            "run_id": "retrieval-fixture",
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
                            "metrics": {"mrr": 1.0, "p95_ms": 12.5},
                        }
                    },
                },
                "embedding": {"execution_status": "BLOCKED", "reason": "corpus is unavailable"},
            },
        }

        report = retrieval_benchmark.render_retrieval_report(summary, [])

        self.assertIn("| reranking | SUCCESS", report)
        self.assertIn("| PASS | PASS | 1.0 | 12.5 |", report)
        self.assertIn("| embedding | BLOCKED", report)
        self.assertIn("corpus is unavailable", report)


if __name__ == "__main__":
    unittest.main()
