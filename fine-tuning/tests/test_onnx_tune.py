import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from real_search.onnx_tune import disjoint_output, parse_ort_configs, prior_baseline, read_conversion, GRAPH
from real_search.benchmark import CASE_FILE, digest


class OnnxTuneTests(unittest.TestCase):
    def test_config_bounds(self):
        with patch("real_search.onnx_tune.os.sched_getaffinity", return_value=set(range(24))):
            self.assertEqual(parse_ort_configs("16:1,16:4,16:1"), [(16,1),(16,4)])
            for raw in ("25:1","16:21","16:0","bad","1:1,2:1,3:1,4:1,5:1"):
                with self.subTest(raw=raw), self.assertRaises(ValueError):
                    parse_ort_configs(raw)

    def test_disjoint_output(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d).resolve()
            model=root/"model"
            model.mkdir()
            with self.assertRaises(ValueError):
                disjoint_output(model/"nested", model)
            self.assertEqual(disjoint_output(root/"out", model),root/"out")

    def test_conversion_identity_mismatch_before_graph_load(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            (root/GRAPH).write_bytes(b"not a graph")
            (root/"conversion.json").write_text(json.dumps({"status":"CONVERSION_COMPLETE_NOT_ADOPTED",
                "backend":"ort_fp32","source_sha256":{"model.safetensors":"wrong"},"graph_sha256":{}}))
            with patch("real_search.onnx_tune.validate_graph") as checker:
                with self.assertRaises(ValueError):
                    read_conversion(root, {"model.safetensors":"expected"}, "ort_fp32")
                checker.assert_not_called()

    def test_stage_a_identity(self):
        work=[{"case":{"path":"a","anchor":"x"},"candidates":[{"file":"a","content":"x"}]}]*30
        baseline={"threads":16,"batch_size":1,"actual_threads":16,"ranks":[1]*30,"latency_ms":[3]*30}
        data={"source_commit":"rev","capture_sha256":"capture","cases_sha256":digest(CASE_FILE),
              "model_sha256":{"m":"sha"},"max_length":256,"target_met":False,"baseline":baseline}
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/"stage-a.json"
            p.write_text(json.dumps(data))
            self.assertEqual(prior_baseline(p,{"m":"sha"},"capture","rev",work)["summary"]["mrr"],1)
            with self.assertRaises(ValueError):
                prior_baseline(p,{"m":"other"},"capture","rev",work)
