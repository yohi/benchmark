import unittest
from dataset_generator.extractor import Symbol,extract
from dataset_generator.generate import make_splits

class GeneratorTests(unittest.TestCase):
    def test_python(self):
        self.assertEqual(extract("src/a.py","def hello():\n    return 1\n")[0].name,"hello")
    def test_splits(self):
        symbols=[Symbol(f"src/{i}.py",f"func_{i}_{j}",f"def func_{i}_{j}(): return {i*10+j}") for i in range(10) for j in range(4)]
        a=make_splits(symbols,42,3)
        self.assertEqual(a,make_splits(symbols,42,3))
        paths=[{r["provenance"]["candidate_path"] for r in rows} for rows in a.values()]
        self.assertFalse(paths[0]&paths[1] or paths[1]&paths[2] or paths[0]&paths[2])
        for rows in a.values():
            for group in {r["group"] for r in rows}:
                labels=[r["label"] for r in rows if r["group"]==group]
                self.assertEqual(len(labels),3)
                self.assertEqual(labels.count("relevant"),1)
    def test_cap(self):
        symbols=[Symbol(f"src/{i}.py",f"unique_{i}_{j}",f"def unique_{i}_{j}(): return {i*10+j}") for i in range(10) for j in range(4)]
        splits=make_splits(symbols,42,3,max_symbols=2)
        self.assertTrue(all(len(rows)<=12 for rows in splits.values()))
