import unittest
import tempfile
import json
from pathlib import Path
import sys
import autotune
from autotune import percentile,positive_csv,recommend

class TuneTests(unittest.TestCase):
    def test_worker_command_uses_fixed_argv_and_preserves_paths(self):
        command_builder = getattr(autotune, "worker_command", None)
        self.assertTrue(callable(command_builder), "worker_command must be available")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            model = root / "model with spaces"
            model.mkdir()
            dataset = root / "data set.jsonl"
            dataset.write_text("{}", encoding="utf-8")

            command, payload = command_builder(
                model, dataset, "ranking", 256, 10, 5, 4, 8
            )

            self.assertEqual(
                command,
                [sys.executable, str(Path(autotune.__file__).resolve()), "--internal-worker"],
            )
            self.assertEqual(json.loads(payload), {
                "model": str(model.resolve()),
                "dataset": str(dataset.resolve()),
                "task": "ranking",
                "max_length": 256,
                "iterations": 10,
                "warmup": 5,
                "worker_threads": 4,
                "worker_batch": 8,
            })

    def test_worker_command_rejects_untrusted_paths_and_parameters(self):
        command_builder = getattr(autotune, "worker_command", None)
        self.assertTrue(callable(command_builder), "worker_command must be available")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            model = root / "model"
            model.mkdir()
            dataset = root / "data.jsonl"
            dataset.write_text("{}", encoding="utf-8")

            invalid_cases = [
                (root / "missing-model", dataset, "ranking", 256, 10, 5, 4, 8),
                (Path("relative-model"), dataset, "ranking", 256, 10, 5, 4, 8),
                (root / "bad\nmodel", dataset, "ranking", 256, 10, 5, 4, 8),
                (model, root / "missing-data", "ranking", 256, 10, 5, 4, 8),
                (model, dataset, "--help", 256, 10, 5, 4, 8),
                (model, dataset, "ranking", "256", 10, 5, 4, 8),
                (model, dataset, "ranking", 0, 10, 5, 4, 8),
                (model, dataset, "ranking", 256, -1, 5, 4, 8),
                (model, dataset, "ranking", 256, 10, 5, 0, 8),
                (model, dataset, "ranking", 256, 10, 5, 4, -1),
            ]
            for args in invalid_cases:
                with self.subTest(args=args), self.assertRaises(ValueError):
                    command_builder(*args)

    def test_parse_worker_payload_rejects_malformed_values(self):
        parse_payload = getattr(autotune, "parse_worker_payload", None)
        self.assertTrue(callable(parse_payload), "parse_worker_payload must be available")
        valid = {
            "model": "/models/model",
            "dataset": "/data/train.jsonl",
            "task": "ranking",
            "max_length": 256,
            "iterations": 10,
            "warmup": 5,
            "worker_threads": 4,
            "worker_batch": 8,
        }
        invalid_payloads = [
            {key: value for key, value in valid.items() if key != "task"},
            dict(valid, unexpected=True),
            dict(valid, task="--help"),
            dict(valid, task=[]),
            dict(valid, max_length=0),
            dict(valid, iterations=True),
            dict(valid, warmup="5"),
            dict(valid, worker_threads=-1),
            dict(valid, worker_batch=0),
        ]
        for payload in invalid_payloads:
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                parse_payload(json.dumps(payload))

    def test_percentile(self):
        self.assertEqual(percentile([5,1,2],.95),5)
    def test_threads(self):
        self.assertEqual(positive_csv("4,1,4"),[1,4])
        with self.assertRaises(ValueError): positive_csv("0")
    def test_quality_and_limits(self):
        a=dict(threads=1,batch_size=1,quality_stable=True,quality={"mrr":1},p95_workload_ms=10,peak_rss_bytes=10)
        b=dict(a,threads=4,p95_workload_ms=2,quality={"mrr":.5})
        self.assertEqual(recommend([a,b],{"mrr":1},0,None,None),a)
        self.assertIsNone(recommend([a,b],{"mrr":1},0,1,None))
