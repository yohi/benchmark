import json
import math
import tempfile
import unittest
from pathlib import Path

import corpus_manifest
import retrieval_benchmark

REVISION = "cb8d613eecee3986e9c07c02221ad994de2614e4"
ROOT = "/fixed/nexus-checkout"


def _capture_rows():
    lines = []
    specs = [
        ("legacy", "src/a.ts", 1, 3, "alpha anchor", f"{ROOT}/src/a.ts:1-3:x"),
        ("structured", "src/a.ts", 1, 3, "beta anchor", f"{ROOT}/src/a.ts:1-3:x"),
        ("legacy", "src/b.py", 4, 9, "gamma anchor", f"{ROOT}/src/b.py:4-9:y"),
        ("legacy", "src/b.py", 4, 9, "gamma anchor", f"{ROOT}/src/b.py:4-9:y"),
    ]
    file_order = {}
    for kind, path, start, end, content, native in specs:
        order = file_order.get(path, 0)
        file_order[path] = order + 1
        lines.append(json.dumps({
            "kind": kind, "path": path, "order": order, "startLine": start,
            "endLine": end, "id": native, "content": content,
        }, ensure_ascii=False))
    return "\n".join(lines) + "\n"


class CorpusManifestV2Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir="/dev/shm")
        self.capture = Path(self.tmp.name, "chunks.jsonl")
        self.capture.write_text(_capture_rows(), encoding="utf-8")
        self.rows, self.capture_sha = corpus_manifest.load_chunk_rows(
            self.capture, nexus_root=ROOT,
        )
        self.chunker = {"id": "nexus-native", "config": {"maxChunkChars": 1000}}

    def tearDown(self):
        self.tmp.cleanup()

    def build(self):
        return corpus_manifest.build_corpus_manifest_v2(
            self.rows,
            source_revision=REVISION,
            chunk_source_sha256=self.capture_sha,
            chunker=self.chunker,
            owner_approved_complete=True,
        )

    def validate(self, manifest, *, rows=None, expected=None):
        return corpus_manifest.validate_corpus_manifest_v2(
            manifest,
            source_revision=REVISION,
            rows=self.rows if rows is None else rows,
            chunk_source_sha256=self.capture_sha,
            expected_manifest_sha256=manifest["manifest_sha256"] if expected is None else expected,
        )

    def test_native_root_is_normalised_and_kept(self):
        self.assertEqual(self.rows[0]["native_id"], "<nexus>/src/a.ts:1-3:x")

    def test_build_is_deterministic_and_ids_are_unique_despite_duplicate_native_ids(self):
        first = self.build()
        second = self.build()
        self.assertEqual(first, second)
        ids = [chunk["id"] for chunk in first["chunks"]]
        self.assertEqual(len(ids), len(set(ids)))
        # The two identical legacy rows keep their native id but differ by order.
        self.assertEqual(first["chunks"][2]["native_id"], first["chunks"][3]["native_id"])
        self.assertNotEqual(first["chunks"][2]["id"], first["chunks"][3]["id"])

    def test_validation_accepts_regenerated_manifest_and_returns_bodies(self):
        manifest = self.build()
        verified = self.validate(manifest)
        self.assertEqual([chunk["content"] for chunk in verified["chunks"]],
                         [row["content"] for row in self.rows])
        self.assertEqual(verified["manifest_sha256"], manifest["manifest_sha256"])

    def test_validation_rejects_tampered_chunk_order(self):
        manifest = self.build()
        manifest["chunks"][0], manifest["chunks"][1] = manifest["chunks"][1], manifest["chunks"][0]
        body = {key: value for key, value in manifest.items() if key != "manifest_sha256"}
        manifest["manifest_sha256"] = corpus_manifest._canonical_hash(body)
        with self.assertRaisesRegex(ValueError, "regeneration"):
            self.validate(manifest, expected=manifest["manifest_sha256"])

    def test_validation_rejects_changed_capture_body(self):
        manifest = self.build()
        changed = [dict(row) for row in self.rows]
        changed[1] = {**changed[1], "content": "tampered"}
        with self.assertRaisesRegex(ValueError, "regeneration"):
            self.validate(manifest, rows=changed)

    def test_validation_rejects_registered_hash_mismatch(self):
        manifest = self.build()
        with self.assertRaisesRegex(ValueError, "registered"):
            self.validate(manifest, expected="0" * 64)

    def test_validation_rejects_unapproved_and_wrong_source(self):
        manifest = self.build()
        manifest["owner_approved_complete"] = False
        with self.assertRaisesRegex(ValueError, "owner-approved"):
            self.validate(manifest, expected=manifest["manifest_sha256"])
        manifest = self.build()
        with self.assertRaisesRegex(ValueError, "source revision"):
            corpus_manifest.validate_corpus_manifest_v2(
                manifest,
                source_revision="0" * 40,
                rows=self.rows,
                chunk_source_sha256=self.capture_sha,
                expected_manifest_sha256=manifest["manifest_sha256"],
            )

    def test_global_index_is_position_and_file_order_is_kept(self):
        self.assertEqual([row["index"] for row in self.rows], [0, 1, 2, 3])
        self.assertEqual([row["order"] for row in self.rows], [0, 1, 0, 1])

    def test_non_integer_file_order_is_rejected(self):
        bad = Path(self.tmp.name, "bad.jsonl")
        first = json.loads(self.capture.read_text(encoding="utf-8").splitlines()[0])
        first["order"] = "0"
        bad.write_text(json.dumps(first) + "\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "integer"):
            corpus_manifest.load_chunk_rows(bad, nexus_root=ROOT)

    def test_path_traversal_is_rejected(self):
        rows = [{**self.rows[0], "path": "../escape.ts"}]
        with self.assertRaisesRegex(ValueError, "relative"):
            corpus_manifest.build_corpus_manifest_v2(
                rows,
                source_revision=REVISION,
                chunk_source_sha256=self.capture_sha,
                chunker=self.chunker,
                owner_approved_complete=True,
            )


class JsonlSplitTests(unittest.TestCase):
    def test_unicode_line_separators_inside_a_record_do_not_split_it(self):
        records = [
            {"kind": "legacy", "path": "src/a.txt", "order": 0, "startLine": 1, "endLine": 1,
             "id": f"{ROOT}/src/a.txt:1-1:x", "content": "left\u2028right\u2029end\u0085tail"},
            {"kind": "legacy", "path": "src/a.txt", "order": 1, "startLine": 2, "endLine": 2,
             "id": f"{ROOT}/src/a.txt:2-2:y", "content": "plain"},
        ]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, "chunks.jsonl")
            path.write_bytes("".join(
                json.dumps(record, ensure_ascii=False) + "\n" for record in records
            ).encode("utf-8"))
            rows, _ = corpus_manifest.load_chunk_rows(path, nexus_root=ROOT)

        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["content"], records[0]["content"])
        self.assertEqual(rows[1]["content"], "plain")


class EmbeddingBatchTests(unittest.TestCase):
    def setUp(self):
        self.cases = [
            {"id": f"Q{i:02}", "path": f"src/{i}.py", "anchor": f"anchor-{i}", "query": f"q{i}"}
            for i in range(30)
        ]
        self.chunks = [
            {"id": f"c{i}", "path": f"src/{i}.py", "content": f"anchor-{i}"}
            for i in range(20)
        ]
        self.model = {
            "id": "bge-m3", "query_prefix": "", "document_prefix": "",
            "normalize_embeddings": True, "expected_dimensions": 4,
        }

    def _embedder(self, calls, *, poison=None):
        def embed_texts(texts, deadline):
            calls.append(list(texts))
            vectors = []
            for text in texts:
                vector = [0.0, 0.0, 0.0, 0.0]
                vector[len(text) % 4] = 1.0
                if poison is not None and text == poison:
                    vector[0] = float("nan")
                vectors.append(vector)
            return vectors
        return embed_texts

    def test_batches_keep_order_and_tail_batch(self):
        calls = []
        result = retrieval_benchmark.run_embedding_model(
            self.model,
            self.cases,
            {"chunks": self.chunks, "manifest_sha256": "f" * 64},
            self._embedder(calls),
            request_timeout_seconds=120,
            model_timeout_seconds=3600,
            batch_size=8,
        )
        document_calls = calls[:3]
        self.assertEqual([len(call) for call in document_calls], [8, 8, 4])
        flattened = [text for call in document_calls for text in call]
        self.assertEqual(flattened, [chunk["content"] for chunk in self.chunks])
        self.assertIn(result["execution_status"], {"SUCCESS", "PARTIAL"})

    def test_non_finite_batch_output_is_rejected(self):
        calls = []
        with self.assertRaisesRegex(ValueError, "non-finite"):
            retrieval_benchmark.run_embedding_model(
                self.model,
                self.cases,
                {"chunks": self.chunks, "manifest_sha256": "f" * 64},
                self._embedder(calls, poison="anchor-9"),
                request_timeout_seconds=120,
                model_timeout_seconds=3600,
                batch_size=8,
            )

    def test_batch_count_mismatch_is_rejected(self):
        def short_embedder(texts, deadline):
            return [[1.0, 0.0, 0.0, 0.0]] * max(len(texts) - 1, 0)

        with self.assertRaisesRegex(ValueError, "count"):
            retrieval_benchmark.run_embedding_model(
                self.model,
                self.cases,
                {"chunks": self.chunks, "manifest_sha256": "f" * 64},
                short_embedder,
                request_timeout_seconds=120,
                model_timeout_seconds=3600,
                batch_size=8,
            )

    def test_invalid_batch_size_is_rejected(self):
        for value in (0, -1, 2.0, True):
            with self.subTest(value=value), self.assertRaises(ValueError):
                retrieval_benchmark.run_embedding_model(
                    self.model,
                    self.cases,
                    {"chunks": self.chunks, "manifest_sha256": "f" * 64},
                    self._embedder([]),
                    request_timeout_seconds=120,
                    model_timeout_seconds=3600,
                    batch_size=value,
                )

    def test_policy_v3_is_the_fixed_embedding_condition(self):
        embedding = retrieval_benchmark.EXPECTED_POLICY["embedding"]
        self.assertEqual(retrieval_benchmark.EXPECTED_POLICY["id"], "issue-31-retrieval-v3")
        self.assertEqual(embedding["model_timeout_seconds"], 10800)
        self.assertEqual(embedding["total_deadline_seconds"], 21600)
        self.assertEqual(embedding["batch_size"], 8)
        self.assertTrue(math.isfinite(embedding["request_timeout_seconds"]))


if __name__ == "__main__":
    unittest.main()
