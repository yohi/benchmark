"""Identifier/word overlap ranking baseline for weak-label dataset."""
import argparse
import json
from lab import load, validate
from mvp import metrics
from dataset_generator.generate import tokens

def evaluate(rows):
    scores=[]
    for r in rows:
        q=tokens(r["input"]["query"])
        c=tokens(r["input"]["candidate"])
        score=len(q & c)/max(1,len(q))
        scores.append([1-score,score])
    result=metrics(rows,scores,["irrelevant","relevant"],"ranking")
    result.pop("accuracy")
    return result

def main():
    p=argparse.ArgumentParser()
    p.add_argument("--dataset",required=True)
    a=p.parse_args()
    validate([a.dataset])
    rows=load(a.dataset)
    if any(r["label"] not in {"relevant","irrelevant"} for r in rows):
        p.error("ranking labels required")
    print(json.dumps(evaluate(rows),indent=2))

if __name__=="__main__":
    main()
