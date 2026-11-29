"""Small supervised classifier / pairwise relevance scorer. Explicit local output."""
import argparse
import hashlib
import json
import math
import random
import sys
import time
import tempfile
import shutil
from pathlib import Path
from lab import load, validate
from local_paths import existing_file, model_directory, new_output, write_new_text


def metrics(rows, scores, labels, task):
    pred = [labels[max(range(len(s)), key=s.__getitem__)] for s in scores]
    result = {"accuracy": sum(p == r["label"] for p, r in zip(pred, rows)) / len(rows)}
    if task == "ranking":
        groups = {}
        for row, score in zip(rows, scores):
            groups.setdefault(row["group"], []).append((score[labels.index("relevant")], row["label"]))
        rr, ndcg, recall = [], [], []
        for items in groups.values():
            ranked = sorted(items, key=lambda x: -x[0])
            hits = [int(label == "relevant") for _, label in ranked]
            total = sum(hits)
            if not total:
                raise ValueError("ranking group lacks relevant candidate")
            rr.append(1 / (hits.index(1) + 1))
            ndcg.append(sum(h / math.log2(i + 2) for i, h in enumerate(hits[:5])) /
                        sum(1 / math.log2(i + 2) for i in range(min(total, 5))))
            recall.append(sum(hits[:5]) / total)
        result.update(mrr=sum(rr)/len(rr), ndcg_at_5=sum(ndcg)/len(ndcg), recall_at_5=sum(recall)/len(recall))
    return result


def pair(row):
    x = row["input"]
    if not isinstance(x.get("query"), str) or not isinstance(x.get("candidate"), str):
        raise ValueError("input requires query and candidate strings")
    return x["query"], x["candidate"]


def batches(rows, size):
    if size < 1:
        raise ValueError("batch size must be positive")
    for i in range(0, len(rows), size):
        yield rows[i:i+size]


def progress(stage, step, total, started, extra=""):
    elapsed = time.perf_counter() - started
    eta = elapsed * (total-step) / step if step else None
    remaining = f"{eta:.1f}s" if eta is not None else "unknown"
    print(f"[{stage}] {step}/{total} elapsed={elapsed:.1f}s ETA={remaining} {extra}", file=sys.stderr, flush=True)


def save_checkpoint(model, tokenizer, directory, epoch):
    target = new_output(directory / f"epoch-{epoch:03d}")
    temp = Path(tempfile.mkdtemp(prefix=".partial-", dir=directory))
    try:
        model.save_pretrained(temp, safe_serialization=True)
        tokenizer.save_pretrained(temp)
        write_new_text(temp/"checkpoint.json", json.dumps({
            "epoch":epoch,"status":"WEIGHTS_ONLY_NOT_ADOPTED",
            "optimizer_state_saved":False
        }))
        temp.rename(target)
    except BaseException:
        shutil.rmtree(temp, ignore_errors=True)
        raise
    print(f"[checkpoint] saved {target}", file=sys.stderr, flush=True)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("command", choices=["train", "evaluate", "predict"])
    p.add_argument("--model", required=True)
    p.add_argument("--revision")
    p.add_argument("--train")
    p.add_argument("--dev")
    p.add_argument("--test")
    p.add_argument("--output")
    p.add_argument("--query")
    p.add_argument("--candidate")
    p.add_argument("--task", choices=["classification", "ranking"], default="ranking")
    p.add_argument("--device", choices=["cpu", "cuda"], default="cpu")
    p.add_argument("--epochs", type=int, default=2)
    p.add_argument("--batch-size", type=int, default=8)
    p.add_argument("--eval-batch-size", type=int, default=1)
    p.add_argument("--checkpoint-dir", help="new directory for epoch weight snapshots (not resumable optimizer state)")
    p.add_argument("--local-only", action="store_true", help="require local safetensors model directory")
    p.add_argument("--log-every", type=int, default=10)
    p.add_argument("--max-length", type=int, default=256)
    p.add_argument("--seed", type=int, default=42)
    a = p.parse_args()
    if min(a.epochs, a.batch_size, a.eval_batch_size, a.max_length, a.log_every) < 1:
        p.error("positive training parameters required")
    if a.command == "train" and (not all([a.train, a.dev, a.test, a.output, a.revision]) or Path(a.output).exists()):
        p.error("train requires all splits, model revision and new output directory")
    if a.local_only and not Path(a.model).is_dir():
        p.error("--local-only requires existing model directory")
    checkpoint_dir = new_output(a.checkpoint_dir) if a.checkpoint_dir else None
    if checkpoint_dir:
        if a.command != "train" or checkpoint_dir.exists():
            p.error("checkpoint directory must be new and used only for train")
        output_dir=new_output(a.output)
        if checkpoint_dir == output_dir or checkpoint_dir in output_dir.parents or output_dir in checkpoint_dir.parents:
            p.error("checkpoint directory and final model must be separate")
    if a.command == "train":
        a.output = str(new_output(a.output))
        a.train, a.dev, a.test = (str(existing_file(p)) for p in (a.train, a.dev, a.test))
    elif a.command == "evaluate" and a.test:
        a.test = str(existing_file(a.test))
    if Path(a.model).is_dir():
        a.model = str(model_directory(a.model))
    print("[setup] importing PyTorch and Transformers", file=sys.stderr, flush=True)
    import torch
    import transformers
    from transformers import AutoTokenizer, AutoModelForSequenceClassification
    random.seed(a.seed)
    torch.manual_seed(a.seed)
    if a.device == "cuda" and not torch.cuda.is_available():
        p.error("CUDA unavailable")
    kwargs = {"trust_remote_code": False}
    local = Path(a.model).is_dir()
    if a.local_only or local:
        kwargs["local_files_only"] = True
    elif a.revision:
        kwargs["revision"] = a.revision
    model_kwargs = dict(kwargs, use_safetensors=True) if a.local_only or local else kwargs
    if a.command == "train":
        print("[setup] validating dataset splits", file=sys.stderr, flush=True)
        evidence = validate([a.train, a.dev, a.test])
        train, dev = load(a.train), load(a.dev)
    print("[load] tokenizer", file=sys.stderr, flush=True)
    tokenizer = AutoTokenizer.from_pretrained(a.model, **kwargs)
    print("[load] model weights; target="+a.device, file=sys.stderr, flush=True)
    if a.command == "train":
        labels = sorted({r["label"] for r in train})
        if len(labels) < 2 or any(r["label"] not in labels for r in dev):
            p.error("invalid label vocabulary")
        if a.task == "ranking" and labels != ["irrelevant", "relevant"]:
            p.error("ranking requires irrelevant/relevant labels")
        model = AutoModelForSequenceClassification.from_pretrained(
            a.model, num_labels=len(labels), id2label=dict(enumerate(labels)),
            label2id={v:k for k,v in enumerate(labels)}, **model_kwargs).to(a.device)
    else:
        model = AutoModelForSequenceClassification.from_pretrained(a.model, **model_kwargs).to(a.device)
        labels = [model.config.id2label[i] for i in range(model.config.num_labels)]

    if a.device == "cuda":
        torch.cuda.synchronize()
        print(f"[load] GPU={torch.cuda.get_device_name(0)} allocated={torch.cuda.memory_allocated()/1024**2:.1f} MiB", file=sys.stderr, flush=True)
    else:
        print("[load] CPU model ready", file=sys.stderr, flush=True)

    def encode(rows):
        pairs = [pair(r) for r in rows]
        return tokenizer([x[0] for x in pairs], [x[1] for x in pairs],
                         padding=True, truncation=True, max_length=a.max_length,
                         return_tensors="pt").to(a.device)

    def score(rows, stage="predict"):
        model.eval()
        scores, latency, amortized = [], [], []
        started = time.perf_counter()
        total = math.ceil(len(rows)/a.eval_batch_size)
        progress(stage, 0, total, started)
        with torch.inference_mode():
            for step, batch in enumerate(batches(rows, a.eval_batch_size), 1):
                start = time.perf_counter()
                values = model(**encode(batch)).logits.softmax(-1)
                if not torch.isfinite(values).all().item():
                    raise ValueError("non-finite evaluation scores")
                scores.extend(values.cpu().tolist())
                elapsed = (time.perf_counter()-start)*1000
                latency.append(elapsed)
                amortized.append(elapsed/len(batch))
                if step == 1 or step % a.log_every == 0 or step == total:
                    progress(stage, step, total, started)
        return scores, sorted(latency), sorted(amortized)

    def report(rows, stage):
        if any(r["label"] not in labels for r in rows):
            raise ValueError("unknown evaluation label")
        scores, times, amortized = score(rows, stage)
        result = metrics(rows, scores, labels, a.task)
        p50=times[math.ceil(len(times)*.5)-1]
        p95=times[math.ceil(len(times)*.95)-1]
        # Preserve original single-pair CLI fields; distinguish batch latency.
        if a.eval_batch_size == 1:
            result.update(p50_ms=p50,p95_ms=p95)
        else:
            result.update(p50_batch_ms=p50,p95_batch_ms=p95,
                          p50_amortized_ms=amortized[math.ceil(len(amortized)*.5)-1],
                          eval_batch_size=a.eval_batch_size)
        return result

    if a.command == "train":
        before = report(dev, "dev-before")
        optimizer = torch.optim.AdamW(model.parameters(), lr=2e-5)
        if checkpoint_dir:
            checkpoint_dir.mkdir(parents=True, exist_ok=False)
        start = time.perf_counter()
        for epoch in range(1, a.epochs+1):
            model.train()
            random.shuffle(train)
            total = math.ceil(len(train)/a.batch_size)
            epoch_start=time.perf_counter()
            stage=f"train epoch={epoch}/{a.epochs}"
            progress(stage,0,total,epoch_start)
            for step, batch in enumerate(batches(train,a.batch_size),1):
                target = torch.tensor([labels.index(r["label"]) for r in batch], device=a.device)
                optimizer.zero_grad()
                loss = model(**encode(batch), labels=target).loss
                loss_value=loss.item()
                if not math.isfinite(loss_value):
                    raise ValueError("non-finite training loss")
                loss.backward()
                optimizer.step()
                if step == 1 or step % a.log_every == 0 or step == total:
                    progress(stage,step,total,epoch_start,f"loss={loss_value:.6f}")
            if checkpoint_dir:
                save_checkpoint(model,tokenizer,checkpoint_dir,epoch)
        after = report(dev,"dev-after")
        print("[save] final model",file=sys.stderr,flush=True)
        out = new_output(a.output)
        out.mkdir(parents=True, exist_ok=False)
        model.save_pretrained(out, safe_serialization=True)
        tokenizer.save_pretrained(out)
        manifest = {"status":"TRAINED_NOT_ADOPTED", "arguments":vars(a),
                    "resolved_model_revision":getattr(model.config, "_commit_hash", None),
                    "requested_model_revision":a.revision, "local_model":local,
                    "dataset_sha256":evidence["sha256"], "dev_before":before, "dev_after":after,
                    "elapsed_seconds":time.perf_counter()-start,
                    "torch":torch.__version__, "transformers":transformers.__version__,
                    "artifact_sha256":{f.name:hashlib.sha256(f.read_bytes()).hexdigest()
                                       for f in out.iterdir() if f.is_file()}}
        write_new_text(out/"manifest.json", json.dumps(manifest, indent=2))
        print(json.dumps(manifest, indent=2))
    elif a.command == "evaluate":
        if not a.test:
            p.error("--test required")
        validate([a.test])
        print(json.dumps(report(load(a.test), "evaluation"), indent=2))
    else:
        if a.query is None or a.candidate is None:
            p.error("--query and --candidate required")
        scores, _, _ = score([{"input":{"query":a.query,"candidate":a.candidate}}])
        print(json.dumps(dict(zip(labels, scores[0])), indent=2))


if __name__ == "__main__":
    main()
