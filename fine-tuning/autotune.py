"""CPU thread/batch tuning. Fresh process per configuration; local model only."""
import argparse
import hashlib
import itertools
import json
import math
import os
import platform
import resource
import statistics
import subprocess
import sys
import time
import tempfile
from pathlib import Path
from lab import load, validate
from mvp import metrics, pair
from local_paths import existing_file, model_directory, new_output


def percentile(values, q):
    if not values or not 0 < q <= 1:
        raise ValueError("invalid percentile")
    return sorted(values)[math.ceil(len(values)*q)-1]


def positive_csv(text):
    values = sorted(set(int(x) for x in text.split(",")))
    if not values or min(values) < 1:
        raise ValueError("positive values required")
    return values


def worker(a):
    import torch
    from transformers import AutoTokenizer, AutoModelForSequenceClassification
    torch.set_num_threads(a.worker_threads)
    torch.set_num_interop_threads(1)
    rows = load(a.dataset)
    tok = AutoTokenizer.from_pretrained(a.model, local_files_only=True, trust_remote_code=False)
    model = AutoModelForSequenceClassification.from_pretrained(
        a.model, local_files_only=True, trust_remote_code=False, use_safetensors=True).eval()
    labels = [model.config.id2label[i] for i in range(model.config.num_labels)]
    if any(r["label"] not in labels for r in rows):
        raise ValueError("unknown label")
    batches = [rows[i:i+a.worker_batch] for i in range(0, len(rows), a.worker_batch)]

    def infer(batch):
        pairs = [pair(r) for r in batch]
        enc = tok([p[0] for p in pairs], [p[1] for p in pairs],
                  padding=True, truncation=True, max_length=a.max_length, return_tensors="pt")
        logits = model(**enc).logits
        if not torch.isfinite(logits).all().item():
            raise ValueError("non-finite evaluation logits")
        values = logits.softmax(-1)
        if not torch.isfinite(values).all().item():
            raise ValueError("non-finite evaluation scores")
        return values.tolist()

    times, normalized, rounds, scores = [], [], [], []
    with torch.inference_mode():
        for i in range(a.warmup):
            infer(batches[i % len(batches)])
        cpu_start, wall_start = time.process_time(), time.perf_counter()
        for _ in range(a.iterations):
            cycle_start = time.perf_counter()
            current = []
            for batch in batches:
                start = time.perf_counter()
                current.extend(infer(batch))
                elapsed = (time.perf_counter()-start)*1000
                times.append(elapsed)
                normalized.append(elapsed/len(batch))
            rounds.append((time.perf_counter()-cycle_start)*1000)
            scores.append(metrics(rows, current, labels, a.task))
        wall = time.perf_counter()-wall_start
        cpu = time.process_time()-cpu_start
    return dict(threads=a.worker_threads, batch_size=a.worker_batch, actual_threads=torch.get_num_threads(),
                p50_batch_ms=percentile(times,.5), p95_batch_ms=percentile(times,.95),
                p99_batch_ms=percentile(times,.99), p50_amortized_ms=percentile(normalized,.5),
                p95_workload_ms=percentile(rounds,.95), throughput_pairs_s=len(rows)*a.iterations/wall,
                peak_rss_bytes=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss*1024,
                process_cpu_percent=100*cpu/wall, samples=len(times),
                quality=scores[0], quality_stable=all(s==scores[0] for s in scores))


def recommend(results, baseline, max_loss, max_p95, max_rss):
    eligible = [r for r in results if r.get("quality_stable") and
                all(r["quality"].get(k, -1) >= v-max_loss for k,v in baseline.items()) and
                (max_p95 is None or r["p95_workload_ms"] <= max_p95) and
                (max_rss is None or r["peak_rss_bytes"] <= max_rss)]
    return min(eligible, key=lambda r:(r["p95_workload_ms"], r["threads"], r["batch_size"])) if eligible else None


def failure_record(t, b, exc):
    stderr = getattr(exc, "stderr", None)
    if isinstance(stderr, bytes):
        stderr = stderr.decode("utf-8", errors="replace")
    return dict(threads=t, batch_size=b, error=type(exc).__name__,
                stderr=(stderr or "")[-1000:])


def publish_record(path, record):
    # Serialize first, then publish a complete file without overwriting another run.
    payload = json.dumps(record, indent=2, allow_nan=False) + "\n"
    path = new_output(path)
    fd, name = tempfile.mkstemp(prefix=".autotune-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        os.link(name, path)
    finally:
        os.unlink(name)


def worker_command(model, dataset, task, max_length, iterations, warmup, threads, batch):
    paths = []
    for value, kind in ((model, "model directory"), (dataset, "dataset file")):
        raw = os.fspath(value)
        if any(ord(char) < 32 or ord(char) == 127 for char in raw):
            raise ValueError(f"invalid {kind}")
        path = Path(raw)
        if not path.is_absolute():
            raise ValueError(f"absolute {kind} required")
        try:
            resolved = path.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise ValueError(f"existing {kind} required") from exc
        if path != resolved:
            raise ValueError(f"normalized {kind} required")
        if kind == "model directory" and not resolved.is_dir():
            raise ValueError("model directory required")
        if kind == "dataset file" and not resolved.is_file():
            raise ValueError("dataset file required")
        paths.append(str(resolved))
    if task not in {"ranking", "classification"}:
        raise ValueError("invalid task")
    if any(type(value) is not int or value < 1
           for value in (max_length, iterations, warmup, threads, batch)):
        raise ValueError("positive integer worker parameters required")
    model_path, dataset_path = paths
    payload = json.dumps({
        "model": model_path,
        "dataset": dataset_path,
        "task": task,
        "max_length": max_length,
        "iterations": iterations,
        "warmup": warmup,
        "worker_threads": threads,
        "worker_batch": batch,
    })
    return [
        sys.executable, str(Path(__file__).resolve()), "--internal-worker",
    ], payload


def parse_worker_payload(payload):
    try:
        config = json.loads(payload)
    except (TypeError, json.JSONDecodeError) as exc:
        raise ValueError("invalid worker configuration") from exc
    expected = {
        "model", "dataset", "task", "max_length", "iterations", "warmup",
        "worker_threads", "worker_batch",
    }
    if not isinstance(config, dict) or set(config) != expected:
        raise ValueError("invalid worker configuration fields")
    for key in ("model", "dataset"):
        value = config[key]
        if not isinstance(value, str) or not Path(value).is_absolute() or any(
            ord(char) < 32 or ord(char) == 127 for char in value
        ):
            raise ValueError(f"invalid worker {key} path")
    if not isinstance(config["task"], str) or config["task"] not in {
        "ranking", "classification"
    }:
        raise ValueError("invalid task")
    if any(type(config[key]) is not int or config[key] < 1 for key in (
        "max_length", "iterations", "warmup", "worker_threads", "worker_batch"
    )):
        raise ValueError("positive integer worker parameters required")
    return argparse.Namespace(**config)


def main():
    p=argparse.ArgumentParser()
    p.add_argument("--internal-worker", action="store_true")
    p.add_argument("--model")
    p.add_argument("--dataset")
    p.add_argument("--threads", default="1,2,4,6,8,12,16,24")
    p.add_argument("--batch-sizes", default="1,4,8,16")
    p.add_argument("--warmup", type=int, default=5)
    p.add_argument("--iterations", type=int, default=10, help="complete dataset passes")
    p.add_argument("--max-length", type=int, default=256)
    p.add_argument("--task", choices=["ranking","classification"], default="ranking")
    p.add_argument("--timeout", type=int, default=180, help="seconds per configuration")
    p.add_argument("--max-quality-loss", type=float, default=0.0)
    p.add_argument("--max-p95-workload-ms", type=float)
    p.add_argument("--max-rss-mib", type=int)
    p.add_argument("--output")
    p.add_argument("--worker-threads", type=int)
    p.add_argument("--worker-batch", type=int)
    a=p.parse_args()
    if sys.platform != "linux":
        p.error("Linux only (RSS units)")
    if a.internal_worker:
        try:
            config = parse_worker_payload(sys.stdin.read())
            config.model = str(model_directory(config.model))
            config.dataset = str(existing_file(config.dataset))
        except (OSError, ValueError) as exc:
            p.error(str(exc))
        print(json.dumps(worker(config), allow_nan=False))
        return
    if not a.model or not a.dataset:
        p.error("--model and --dataset are required")
    if min(a.iterations,a.max_length,a.timeout)<1 or a.warmup<1 or not 0<=a.max_quality_loss<=1:
        p.error("invalid limits")
    try:
        a.model = str(model_directory(a.model))
        a.dataset = str(existing_file(a.dataset))
    except (OSError, ValueError) as exc:
        p.error(str(exc))
    if a.worker_threads is not None:
        if not a.worker_batch or min(a.worker_threads,a.worker_batch)<1:
            p.error("invalid worker config")
        print(json.dumps(worker(a), allow_nan=False))
        return
    if not a.output:
        p.error("new --output required")
    try:
        a.output = str(new_output(a.output))
    except (OSError, ValueError) as exc:
        p.error(str(exc))
    validate([a.dataset])
    affinity=sorted(os.sched_getaffinity(0))
    threads=positive_csv(a.threads)
    batches=positive_csv(a.batch_sizes)
    if max(threads)>len(affinity):
        p.error("thread count exceeds CPU affinity")
    configs=list(dict.fromkeys([(1,1)]+list(itertools.product(threads,batches))))
    results, failures=[],[]
    for t,b in configs:
        print(f"[START] threads={t} batch={b}", file=sys.stderr, flush=True)
        env=dict(os.environ, OMP_NUM_THREADS=str(t), MKL_NUM_THREADS=str(t), TOKENIZERS_PARALLELISM="false")
        cmd, worker_input=worker_command(a.model,a.dataset,a.task,a.max_length,a.iterations,a.warmup,t,b)
        try:
            proc=subprocess.run(cmd,input=worker_input,env=env,capture_output=True,text=True,
                                timeout=a.timeout,check=True,shell=False)
            result=json.loads(proc.stdout)
            results.append(result)
            print(f"threads={t} batch={b}: p95 workload={result['p95_workload_ms']:.2f}ms",file=sys.stderr)
        except (subprocess.SubprocessError, ValueError, KeyError) as exc:
            failures.append(failure_record(t,b,exc))
            print(f"[FAILED] threads={t} batch={b}: {type(exc).__name__}", file=sys.stderr, flush=True)
            if (t,b)==(1,1):
                break
    baseline=next((r for r in results if (r["threads"],r["batch_size"])==(1,1)),None)
    selected=recommend(results,baseline["quality"],a.max_quality_loss,a.max_p95_workload_ms,
                       a.max_rss_mib*1024**2 if a.max_rss_mib else None) if baseline and baseline["quality_stable"] else None
    model_files={str(f.relative_to(a.model)):hashlib.sha256(f.read_bytes()).hexdigest()
                 for f in sorted(Path(a.model).rglob("*")) if f.is_file()}
    record=dict(status="CANDIDATE" if selected else "NO_RECOMMENDATION",recommended=selected,
                results=results,failures=failures,hardware=dict(machine=platform.machine(),
                platform=platform.platform(),affinity=affinity,cpu_model=next((l.split(":",1)[1].strip()
                for l in Path("/proc/cpuinfo").read_text().splitlines() if l.startswith("model name")),"unknown"),
                meminfo=Path("/proc/meminfo").read_text().splitlines()[0]),
                dataset_sha256=hashlib.sha256(Path(a.dataset).read_bytes()).hexdigest(),
                model_sha256=model_files,parameters=vars(a),selection_metric="p95 complete dataset pass",
                caveat="Use dev only; single process; workload latency is not per-query latency.")
    publish_record(a.output, record)
    print(json.dumps(dict(status=record["status"],recommended=selected),indent=2))
    if not selected:
        sys.exit(2)


if __name__=="__main__":
    main()
