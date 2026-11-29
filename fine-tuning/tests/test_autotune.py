import unittest
import tempfile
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

            command = command_builder(
                model, dataset, "ranking", 256, 10, 5, 4, 8
            )

            self.assertEqual(command[0], sys.executable)
            self.assertEqual(command[1], str(Path(autotune.__file__).resolve()))
            self.assertEqual(
                command[2:],
                [
                    "--model", str(model.resolve()),
                    "--dataset", str(dataset.resolve()),
                    "--task", "ranking",
                    "--max-length", "256",
                    "--iterations", "10",
                    "--warmup", "5",
                    "--worker-threads", "4",
                    "--worker-batch", "8",
                ],
            )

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
