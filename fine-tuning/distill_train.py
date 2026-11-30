"""Explicit local student training: group-wise teacher KL and weak hard labels."""
import argparse
import json
import math
import os
from pathlib import Path
import random
import sys
import time

from distill_contract import BASE_MODEL, BASE_REVISION, MAX_LENGTH, group_rows, load_dataset
from local_paths import existing_directory, model_directory, write_new_text
from real_search.benchmark import digest, model_identity
from real_search.onnx_tune import disjoint_output

TEMPERATURE = 2.0
HARD_WEIGHT = 0.1
EPOCHS = 2
SEED = 42


def group_loss(logits, teacher, positive):
    import torch
    import torch.nn.functional as F
    if logits.ndim != 2 or logits.shape != (teacher.numel(), 2) or teacher.ndim != 1:
        raise ValueError("invalid student or teacher shape")
    if not torch.isfinite(logits).all().item() or not torch.isfinite(teacher).all().item():
        raise ValueError("nonfinite logits")
    margin = logits[:, 1] - logits[:, 0]
    soft = F.kl_div(F.log_softmax(margin/TEMPERATURE, dim=0),
                    F.softmax(teacher/TEMPERATURE, dim=0), reduction="sum") * TEMPERATURE**2
    hard = F.cross_entropy(margin.unsqueeze(0), torch.tensor([positive], device=margin.device))
    loss = (1-HARD_WEIGHT)*soft + HARD_WEIGHT*hard
    if not torch.isfinite(loss).item():
        raise ValueError("nonfinite distillation loss")
    return loss, margin


def group_metrics(margin, teacher, positive):
    order = sorted(range(len(margin)), key=lambda i: (-margin[i], i))
    ref = sorted(range(len(teacher)), key=lambda i: (-teacher[i], i))
    rank = order.index(positive)+1
    # Teacher agreement is distinct from weak-label quality.
    return {"weak_mrr": 1/rank, "weak_ndcg_at_5": 1/math.log2(rank+1) if rank<=5 else 0.0,
            "weak_recall_at_5": int(rank<=5), "teacher_top1_agreement": int(order[0]==ref[0]),
            "teacher_top5_overlap": len(set(order[:5]) & set(ref[:5]))/5}


def run(args):
    import torch
    import transformers
    from transformers import AutoTokenizer, AutoModelForSequenceClassification
    data = existing_directory(args.data)
    base = model_directory(args.base)
    out = disjoint_output(args.output, data, base)
    manifest, splits = load_dataset(data)
    manifest_hash = digest(data / "distillation-manifest.json")
    base_id = model_identity(base)
    random.seed(SEED)
    torch.manual_seed(SEED)
    if not torch.cuda.is_available():
        raise ValueError("CUDA required; no implicit CPU fallback")
    tokenizer = AutoTokenizer.from_pretrained(str(base), local_files_only=True, trust_remote_code=False)
    model = AutoModelForSequenceClassification.from_pretrained(
        str(base), local_files_only=True, trust_remote_code=False, use_safetensors=True,
        num_labels=2, id2label={0:"irrelevant",1:"relevant"},
        label2id={"irrelevant":0,"relevant":1})
    if model.config.model_type != "distilbert":
        raise ValueError("expected multilingual DistilBERT base")
    model.to("cuda")
    groups = {s: group_rows(rows) for s, rows in splits.items()}
    optimizer = torch.optim.AdamW(model.parameters(), lr=2e-5)
    started = time.monotonic()

    def forward(group):
        enc = tokenizer([r["input"]["query"] for r in group],
                        [r["input"]["candidate"] for r in group],
                        padding=True, truncation=True, max_length=MAX_LENGTH,
                        return_tensors="pt").to("cuda")
        teacher = torch.tensor([r["teacher_logit"] for r in group], dtype=torch.float32, device="cuda")
        positive = next(i for i, r in enumerate(group) if r["label"] == "relevant")
        loss, margin = group_loss(model(**enc).logits, teacher, positive)
        return loss, margin, teacher, positive

    def evaluate():
        model.eval()
        stats = []
        with torch.inference_mode():
            for group in groups["dev"]:
                loss, margin, teacher, positive = forward(group)
                stats.append(dict(group_metrics(margin.tolist(),teacher.tolist(),positive),loss=loss.item()))
        return {k: sum(x[k] for x in stats)/len(stats) for k in stats[0]}

    before = evaluate()
    print(json.dumps({"dev_before": before}), flush=True)
    for epoch in range(1, EPOCHS+1):
        model.train()
        random.shuffle(groups["train"])
        for step, group in enumerate(groups["train"], 1):
            optimizer.zero_grad()
            loss, _, _, _ = forward(group)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0, error_if_nonfinite=True)
            optimizer.step()
            if step == 1 or step % 10 == 0 or step == len(groups["train"]):
                print(f"[train] epoch={epoch}/{EPOCHS} group={step}/{len(groups['train'])} loss={loss.item():.6f}",
                      file=sys.stderr, flush=True)
    after = evaluate()
    if digest(data/"distillation-manifest.json") != manifest_hash or model_identity(base) != base_id:
        raise ValueError("training input identity changed")
    load_dataset(data)
    out.mkdir(parents=True, exist_ok=False)
    model.save_pretrained(out, safe_serialization=True)
    tokenizer.save_pretrained(out)
    receipt = {"status":"DISTILLED_NOT_ADOPTED", "base_model": BASE_MODEL,
               "requested_base_revision": BASE_REVISION, "base_identity": base_id,
               "base_revision_attestation": "owner-selected local snapshot; remote provenance not independently proven",
               "dataset_manifest_sha256": manifest_hash, "dataset_manifest": manifest,
               "epochs": EPOCHS, "seed": SEED, "temperature": TEMPERATURE, "hard_weight": HARD_WEIGHT,
               "max_length": MAX_LENGTH, "learning_rate": 2e-5,
               "dev_before": before, "dev_after": after, "gpu": torch.cuda.get_device_name(0),
               "torch": torch.__version__, "transformers": transformers.__version__,
               "elapsed_seconds": time.monotonic()-started, "artifact_sha256": model_identity(out),
               "limitations":["known weak dev labels, not real retrieval or independent holdout",
                              "final epoch fixed in advance; no automatic adoption"]}
    write_new_text(out/"manifest.json", json.dumps(receipt, indent=2, allow_nan=False))
    print(json.dumps(receipt, indent=2, allow_nan=False))


def main():
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    p = argparse.ArgumentParser(description=__doc__)
    for flag in ("data", "base", "output"):
        p.add_argument("--"+flag, required=True)
    p.add_argument("--revision", required=True, choices=[BASE_REVISION])
    p.add_argument("--approve-training", action="store_true")
    a = p.parse_args()
    if not a.approve_training:
        p.error("explicit training approval required")
    run(a)


if __name__ == "__main__":
    main()
