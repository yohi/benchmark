import unittest
from autotune import percentile,positive_csv,recommend

class TuneTests(unittest.TestCase):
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
