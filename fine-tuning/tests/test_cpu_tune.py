import unittest
from real_search.cpu_tune import parse_configs, summarize, choose, validate_result

class CpuTuneTests(unittest.TestCase):
    def test_configs(self):
        self.assertEqual(parse_configs("16:1,8:8,8:8",24),[(16,1),(8,8)])
        for value in ("8:0","25:1","8:21","bad","8:1:2"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_configs(value,24)

    def test_quality_preserving_selection(self):
        base={"threads":16,"batch_size":1,"summary":summarize([1]*14+[None]*16,[2000]*30)}
        fast=dict(base,threads=8,batch_size=8,summary=summarize([1]*14+[None]*16,[400]*30))
        bad=dict(base,threads=6,batch_size=4,summary=summarize([2]*14+[None]*16,[200]*30))
        self.assertIs(choose([base,fast,bad],base),fast)
        self.assertIs(choose([base,bad],base),base)

    def test_invalid_latency(self):
        for value in (float("nan"),float("inf"),-1):
            with self.subTest(value=value), self.assertRaises(ValueError):
                summarize([1]*30,[value]*30)

    def test_candidate_invariance(self):
        work=[{"case":{"path":"a","anchor":"x"},"candidates":[{"file":"a","content":"x"}]}]*30
        result={"threads":16,"batch_size":1,"actual_threads":16,"ranks":[1]*30,"latency_ms":[1]*30}
        self.assertEqual(validate_result(result,16,1,work)["summary"]["mrr"],1)
        with self.assertRaises(ValueError):
            validate_result(dict(result,ranks=[None]*30),16,1,work)
