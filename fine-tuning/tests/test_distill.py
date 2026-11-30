import copy
import importlib.util
import unittest
from dataset_generator.extractor import Symbol
from distill_contract import reject_overlap, select_groups, validate_splits, group_rows
from distill_train import group_metrics, group_loss

def rows(split, groups):
    return [{"id":f"{split}-{g}-{i}","group":f"{split}-{g}",
             "input":{"query":f"{split} query {g}","candidate":f"{split} code {g} {i}"},
             "label":"relevant" if i==0 else "irrelevant",
             "provenance":{"query_path":f"src/{split}/q{g}.ts",
                           "candidate_path":f"src/{split}/c{g}-{i}.ts","label_kind":"WEAK_RULE"},
             "teacher_logit":float(10-i)}
            for g in range(groups) for i in range(10)]

class DistillationTests(unittest.TestCase):
    def test_exclusions(self):
        data=[Symbol("src/hold.ts","a","unrelated source code"),
              Symbol("src/other.ts","b","prefix shared held out content suffix"),
              Symbol("src/ok.ts","c","completely different code implementation")]
        self.assertEqual(reject_overlap(data,{"src/hold.ts"},["shared held out content"]),data[2:])
        selected=select_groups(rows("train",3),{"trainquery0"},1)
        self.assertEqual(len(selected),10)
        self.assertEqual(selected[0]["group"],"train-1")

    def test_split_validation(self):
        good={"train":rows("train",20),"dev":rows("dev",10)}
        validate_splits(good,scored=True)
        for key,value in (("teacher_logit",float("nan")),("teacher_logit",True)):
            bad=copy.deepcopy(good)
            bad["train"][0][key]=value
            with self.assertRaises(ValueError):
                validate_splits(bad,scored=True)
        bad=copy.deepcopy(good)
        bad["dev"][0]["provenance"]["candidate_path"]=bad["train"][0]["provenance"]["candidate_path"]
        with self.assertRaises(ValueError):
            validate_splits(bad,scored=True)
        with self.assertRaises(ValueError):
            group_rows(good["train"][:-1])

    def test_metrics(self):
        result=group_metrics([10,9,8,7,6,5,4,3,2,1],[10,9,8,7,6,5,4,3,2,1],0)
        self.assertEqual(result["weak_mrr"],1)
        self.assertEqual(result["teacher_top1_agreement"],1)
        self.assertEqual(result["teacher_top5_overlap"],1)

    @unittest.skipUnless(importlib.util.find_spec("torch"),"optional PyTorch")
    def test_loss_gradient_and_nonfinite(self):
        import torch
        x=torch.zeros((10,2),requires_grad=True)
        teacher=torch.arange(10,dtype=torch.float32)
        loss,_=group_loss(x,teacher,9)
        loss.backward()
        self.assertTrue(torch.isfinite(x.grad).all().item())
        self.assertGreater(x.grad[9,0].item(),0)
        with self.assertRaises(ValueError):
            group_loss(x,torch.full((10,),float("nan")),9)
