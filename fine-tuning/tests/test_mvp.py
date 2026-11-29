import unittest
from mvp import metrics, pair, batches, save_checkpoint

class MVPTests(unittest.TestCase):
    def test_ranking(self):
        rows = [{"group":"a","label":"relevant"},{"group":"a","label":"irrelevant"}]
        result = metrics(rows, [[.1,.9],[.9,.1]], ["irrelevant","relevant"], "ranking")
        self.assertEqual(result["mrr"], 1)
        self.assertEqual(result["accuracy"], 1)
    def test_pair(self):
        with self.assertRaises(ValueError):
            pair({"input":{}})

    def test_batches(self):
        self.assertEqual(list(batches([1,2,3,4,5],2)),[[1,2],[3,4],[5]])
        with self.assertRaises(ValueError): list(batches([1],0))

    def test_checkpoint(self):
        import tempfile
        from pathlib import Path
        class Fake:
            def save_pretrained(self,path,**kwargs):
                (path/'fake.txt').write_text('ok')
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            save_checkpoint(Fake(),Fake(),root,1)
            self.assertTrue((root/'epoch-001'/'checkpoint.json').is_file())
            with self.assertRaises(FileExistsError): save_checkpoint(Fake(),Fake(),root,1)
