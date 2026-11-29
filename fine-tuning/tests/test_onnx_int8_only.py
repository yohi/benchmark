import argparse
import copy
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from real_search.benchmark import CASE_FILE, digest
from real_search.onnx_int8_only import historical_results, verify_lineage, outcome, measure


class Int8OnlyTests(unittest.TestCase):
    def setUp(self):
        self.work = [{"case":{"path":"a","anchor":"x"},
                      "candidates":[{"file":"a","content":"x"}]*20}]*30
        self.source = {"model.safetensors":"sha"}
        self.base = {"backend":"pytorch","threads":16,"batch_size":1,"actual_threads":16,
                     "ranks":[1]*30,"latency_ms":[2000]*30}
        self.ort = dict(self.base,backend="ort_fp32",latency_ms=[1500]*30)
        self.old = {"backend":"ort_fp32","source_sha256":self.source,
                    "status":"CONVERSION_COMPLETE_NOT_ADOPTED","graph_sha256":{"model.onnx":"old"},
                    "settings":{"synthetic_parity":True}}
        self.folded = {"graph_sha256":{"model.onnx":"folded"},
                       "settings":{"method":"constant_transpose_folding","synthetic_parity":True,
                                   "original_fp32_graph_sha256":self.old["graph_sha256"],
                                   "constant_matrix_targets":146}}
        self.coverage = {"complete":True,"coverage":1.0,"dynamic_preserved":True,"missing_outputs":[],
                         "target_nodes":146,"matched_nodes":146}
        self.quantized = {"settings":{"fp32_graph_sha256":self.folded["graph_sha256"],
                                     "synthetic_finite_shape_check":True,"coverage":self.coverage}}
        self.history = {"status":"COMPARED_NOT_ADOPTED","source_commit":"rev",
                        "capture_sha256":"cap","stage_a_sha256":"a","cases_sha256":digest(CASE_FILE),
                        "source_model_sha256":self.source,"max_length":256,
                        "baseline_ranks_match_stage_a":True,"failures":[],"target_met":False,
                        "baseline":copy.deepcopy(self.base),"results":[copy.deepcopy(self.base),self.ort],
                        "conversion_receipts":{"ort_fp32":self.old}}

    def refs(self, history):
        return historical_results(history,self.source,"rev","cap","a",self.base,self.work)

    def test_historical_identity_and_complete(self):
        refs=self.refs(copy.deepcopy(self.history))
        self.assertEqual(refs["ort_fp32"]["summary"]["p95_ms"],1500)
        for key,value in (("capture_sha256","wrong"),("stage_a_sha256","wrong"),
                          ("source_model_sha256",{}),("status","INCOMPLETE_NOT_ADOPTED"),
                          ("baseline_ranks_match_stage_a",False)):
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.refs(dict(self.history,**{key:value}))

    def test_lineage_and_coverage(self):
        self.assertEqual(verify_lineage(self.history,self.folded,self.quantized,self.source),self.coverage)
        bad=copy.deepcopy(self.quantized)
        bad["settings"]["coverage"]["matched_nodes"]=2
        with self.assertRaises(ValueError):
            verify_lineage(self.history,self.folded,bad,self.source)
        bad=copy.deepcopy(self.folded)
        bad["settings"]["original_fp32_graph_sha256"]={}
        with self.assertRaises(ValueError):
            verify_lineage(self.history,bad,self.quantized,self.source)

    def test_exact_integer_coverage(self):
        for key, value in (("matched_nodes",145),("matched_nodes",146.0),
                           ("target_nodes",146.0),("target_nodes",0),
                           ("complete",False),("dynamic_preserved",False),
                           ("missing_outputs",["missing"])):
            bad=copy.deepcopy(self.quantized)
            # Even a reported ratio of 1.0 cannot bypass exact counts.
            bad["settings"]["coverage"][key]=value
            with self.subTest(key=key,value=value), self.assertRaises(ValueError):
                verify_lineage(self.history,self.folded,bad,self.source)
        bad=copy.deepcopy(self.folded)
        bad["settings"]["constant_matrix_targets"]=146.0
        with self.assertRaises(ValueError):
            verify_lineage(self.history,bad,self.quantized,self.source)

    def test_outcome_separates_latency_quality_and_unknown(self):
        refs=self.refs(copy.deepcopy(self.history))
        from real_search.cpu_tune import summarize
        good=dict(self.base,summary=summarize([1]*30,[400]*30))
        bad=dict(good,summary=summarize([2]*30,[400]*30))
        self.assertTrue(outcome(good,refs)["target_met"])
        self.assertFalse(outcome(bad,refs)["target_met"])
        self.assertTrue(outcome(bad,refs)["latency_target_met"])
        self.assertIsNone(outcome(None,refs)["target_met"])

    def test_measure_only_int8_and_preserve_timeout(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            for name in ("repo","model","fp32","int8"):
                (root/name).mkdir()
            for name in ("capture","stage_a"):
                (root/name).write_text(name)
            history=copy.deepcopy(self.history)
            history["capture_sha256"]=digest(root/"capture")
            history["stage_a_sha256"]=digest(root/"stage_a")
            (root/"stage_b").write_text(json.dumps(history))
            args=argparse.Namespace(**{n:str(root/n) for n in
                ("repo","model","fp32","int8","capture","stage_a","stage_b","output")},timeout=600)
            with patch("real_search.onnx_int8_only.model_identity",return_value=self.source), \
                 patch("real_search.onnx_int8_only.load_workload",return_value=("rev",self.work)), \
                 patch("real_search.onnx_int8_only.prior_baseline",return_value=self.base), \
                 patch("real_search.onnx_int8_only.read_conversion",side_effect=lambda p,s,b: self.folded if b=="ort_fp32" else self.quantized), \
                 patch("real_search.onnx_int8_only.validate_graph"), \
                 patch("real_search.onnx_int8_only.coverage",return_value=self.coverage) as graph_coverage, \
                 patch("real_search.onnx_int8_only.verify_repo"), \
                 patch("real_search.onnx_int8_only.versions",return_value={}), \
                 patch("real_search.onnx_int8_only.os.sched_getaffinity",return_value=set(range(24))), \
                 patch("real_search.onnx_int8_only.execute_arm",side_effect=subprocess.TimeoutExpired("worker",600)) as execute:
                # Receipt's derived ratio must also match the real graph.
                graph_coverage.return_value=dict(self.coverage,coverage=0.999)
                with self.assertRaisesRegex(ValueError,"coverage differs"):
                    measure(args)
                execute.assert_not_called()
                self.assertFalse((root/"output").exists())
                graph_coverage.return_value=self.coverage
                self.assertEqual(measure(args),2)
                execute.assert_called_once_with("ort_int8",root/"int8",root/"model",self.work,16,1,600)
            report=json.loads((root/"output").read_text())
            self.assertIsNone(report["target_met"])
            self.assertIsNone(report["new_result"])
            self.assertEqual(report["failures"][0]["error"],"TimeoutExpired")
