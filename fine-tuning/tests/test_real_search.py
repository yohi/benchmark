import unittest
from pathlib import Path
from real_search.benchmark import aggregate, first_rank, normalize_candidates, stable_order, load_cases

class RealSearchTests(unittest.TestCase):
    def test_cases(self):
        self.assertEqual(len(load_cases()["cases"]),30)

    def test_absent_anchor_counts_as_miss(self):
        s=aggregate([1,2,None])
        self.assertEqual(s["mrr"],.5)
        self.assertAlmostEqual(s["recall_at_5"],2/3)
        self.assertAlmostEqual(s["anchor_hit_at_20"],2/3)

    def test_anchor_and_ties(self):
        items=[{"file":"a","content":"wrong"},{"file":"a","content":"anchor"},{"file":"b","content":"anchor"}]
        c={"path":"a","anchor":"anchor"}
        self.assertEqual(first_rank(items,c),2)
        self.assertEqual(first_rank(stable_order(items,[0,1,1]),c),1)
        with self.assertRaises(ValueError):
            stable_order(items,[0,float("nan"),1])

    def test_source_verification(self):
        root=Path("/repo")
        read=lambda path: "good" if path=="a" else ""
        self.assertEqual(normalize_candidates([{"file":"/repo/a","content":"good"}],root,read),[{"file":"a","content":"good"}])
        with self.assertRaises(ValueError):
            normalize_candidates([{"file":"a","content":"stale"}],root,read)
        with self.assertRaises(ValueError):
            normalize_candidates([{"file":"/outside/a","content":"good"}],root,read)
