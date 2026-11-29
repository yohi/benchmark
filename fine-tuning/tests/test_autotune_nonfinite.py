"""Offline process-level regression: simulate model outputs, use real CLI/worker."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest

AUTOTUNE = Path(__file__).resolve().parents[1] / "autotune.py"

# Minimal deterministic stand-ins for ML dependencies, no download or real inference.
TORCH = """
import math
from contextlib import nullcontext

threads = 1
def set_num_threads(n):
    global threads
    threads = n
def set_num_interop_threads(n):
    pass
def get_num_threads():
    return threads
def inference_mode():
    return nullcontext()
class Boolean:
    def __init__(self, value):
        self.value = value
    def all(self):
        return self
    def item(self):
        return self.value
def isfinite(tensor):
    return Boolean(all(math.isfinite(v) for row in tensor.rows for v in row))
"""

TRANSFORMERS = """
import os
from types import SimpleNamespace

class Tensor:
    def __init__(self, rows, bad_scores=False):
        self.rows = rows
        self.bad_scores = bad_scores
    def softmax(self, dim):
        if self.bad_scores:
            return Tensor([[float(os.environ["FT_TEST_BAD"]), 0.5] for _ in self.rows])
        return Tensor([[0.5, 0.5] for _ in self.rows])
    def tolist(self):
        return self.rows

class AutoTokenizer:
    @classmethod
    def from_pretrained(cls, *args, **kwargs):
        return cls()
    def __call__(self, queries, candidates, **kwargs):
        return {"count": len(queries)}

class AutoModelForSequenceClassification:
    config = SimpleNamespace(id2label={0:"irrelevant", 1:"relevant"}, num_labels=2)
    calls = 0
    @classmethod
    def from_pretrained(cls, *args, **kwargs):
        return cls()
    def eval(self):
        return self
    def __call__(self, count):
        self.calls += 1
        fail = (str(count) == os.environ.get("FT_TEST_BAD_BATCH")
                and self.calls >= int(os.environ.get("FT_TEST_BAD_CALL", "1")))
        bad_scores = fail and os.environ.get("FT_TEST_STAGE") == "scores"
        value = float(os.environ["FT_TEST_BAD"]) if fail and not bad_scores else 0.0
        return SimpleNamespace(logits=Tensor([[value, 0.0] for _ in range(count)], bad_scores))
"""


@unittest.skipUnless(sys.platform == "linux", "Autotuner requires Linux")
class NonFiniteWorkerTests(unittest.TestCase):
    def run_tuner(self, bad, batch, stage="logits", call=1):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "torch.py").write_text(textwrap.dedent(TORCH), encoding="utf-8")
            (root / "transformers.py").write_text(textwrap.dedent(TRANSFORMERS), encoding="utf-8")
            model = root / "model"
            model.mkdir()
            data = root / "dev.jsonl"
            rows = [
                {"id": "a", "group": "g", "input": {"query": "q", "candidate": "a"}, "label": "relevant"},
                {"id": "b", "group": "g", "input": {"query": "q", "candidate": "b"}, "label": "irrelevant"},
            ]
            data.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
            output = root / "result.json"
            env = dict(os.environ, PYTHONPATH=str(root), FT_TEST_BAD=bad,
                       FT_TEST_BAD_BATCH=str(batch), FT_TEST_STAGE=stage,
                       FT_TEST_BAD_CALL=str(call))
            proc = subprocess.run(
                [sys.executable, str(AUTOTUNE), "--model", str(model), "--dataset", str(data),
                 "--threads", "1", "--batch-sizes", "1,2", "--warmup", "1",
                 "--iterations", "1", "--timeout", "15", "--output", str(output)],
                env=env, capture_output=True, text=True, timeout=45,
            )
            self.assertTrue(output.is_file(), proc.stderr)
            return proc, json.loads(output.read_text(encoding="utf-8"))

    def test_finite_workers_are_eligible(self):
        proc, report = self.run_tuner("nan", 0)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(report["failures"], [])
        self.assertEqual(len(report["results"]), 2)
        self.assertEqual(report["status"], "CANDIDATE")

    def test_nonfinite_logits_and_scores_exclude_candidate(self):
        for stage in ("logits", "scores"):
            for bad in ("nan", "inf", "-inf"):
                with self.subTest(stage=stage, bad=bad):
                    proc, report = self.run_tuner(bad, 2, stage)
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    self.assertEqual([r["batch_size"] for r in report["results"]], [1])
                    self.assertEqual(report["recommended"]["batch_size"], 1)
                    self.assertEqual(len(report["failures"]), 1)
                    failed = report["failures"][0]
                    self.assertEqual(failed["batch_size"], 2)
                    self.assertEqual(failed["error"], "CalledProcessError")
                    self.assertIn("non-finite evaluation " + stage, failed["stderr"])

    def test_nonfinite_after_warmup(self):
        proc, report = self.run_tuner("nan", 2, "scores", call=2)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(report["recommended"]["batch_size"], 1)
        self.assertEqual(len(report["failures"]), 1)
        self.assertIn("non-finite evaluation scores", report["failures"][0]["stderr"])

    def test_failed_baseline_prevents_recommendation(self):
        proc, report = self.run_tuner("-inf", 1)
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertEqual(report["status"], "NO_RECOMMENDATION")
        self.assertIsNone(report["recommended"])
        self.assertEqual(report["results"], [])
        self.assertEqual(len(report["failures"]), 1)
        self.assertEqual(report["failures"][0]["batch_size"], 1)
        self.assertIn("non-finite evaluation logits", report["failures"][0]["stderr"])
