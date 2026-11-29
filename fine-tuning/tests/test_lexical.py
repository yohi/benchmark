import unittest
from lexical_baseline import evaluate

class LexicalTests(unittest.TestCase):
    def test_overlap(self):
        rows=[{"group":"g","input":{"query":"release lock","candidate":"def inspect(): pass"},"label":"irrelevant"},
              {"group":"g","input":{"query":"release lock","candidate":"def release_lock(): pass"},"label":"relevant"}]
        self.assertEqual(evaluate(rows)["mrr"],1)
