import unittest
import json
import subprocess
from unittest.mock import patch
from pathlib import Path
from real_search.benchmark import aggregate, first_rank, normalize_candidates, stable_order, load_cases, regenerated_import_reader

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

    def test_aggregated_import_exact_match_and_mutation(self):
        root=Path("/repo")
        source="import a from 'a';\n\nimport b from 'b';"
        candidate="import a from 'a';\nimport b from 'b';"
        read=lambda path: source
        with patch("real_search.benchmark.subprocess.run") as run:
            run.return_value.stdout=json.dumps([candidate])
            regen=regenerated_import_reader(root)
            items=[{"file":"src/a.ts","content":candidate}]
            self.assertEqual(normalize_candidates(items,root,read,regen),items)
            self.assertEqual(normalize_candidates(items,root,read,regen),items)
            run.assert_called_once()
            self.assertEqual(json.loads(run.call_args.kwargs["input"])["source"],source)
            self.assertEqual(json.loads(run.call_args.kwargs["input"])["maxChunkChars"],1000)
            for modified in (candidate+" ",candidate.replace("'b'","'c'"),"import b from 'b';\nimport a from 'a';"):
                with self.assertRaises(ValueError):
                    normalize_candidates([{"file":"src/a.ts","content":modified}],root,read,regen)
            run.assert_called_once()

    def test_regeneration_failure_is_not_acceptance(self):
        root=Path("/repo")
        read=lambda path: "source"
        with patch("real_search.benchmark.subprocess.run",side_effect=subprocess.TimeoutExpired(["node"],30)):
            with self.assertRaises(subprocess.TimeoutExpired):
                normalize_candidates([{"file":"src/a.ts","content":"different"}],root,read,regenerated_import_reader(root))

    def test_no_regeneration_for_other_languages_or_contiguous_text(self):
        root=Path("/repo")
        with patch("real_search.benchmark.subprocess.run") as run:
            regen=regenerated_import_reader(root)
            read=lambda path: "source"
            self.assertEqual(normalize_candidates([{"file":"src/a.ts","content":"source"}],root,read,regen)[0]["content"],"source")
            with self.assertRaises(ValueError):
                normalize_candidates([{"file":"src/a.py","content":"different"}],root,read,regen)
            run.assert_not_called()
