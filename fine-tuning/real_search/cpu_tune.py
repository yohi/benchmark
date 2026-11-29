"""Fixed-capture BGE CPU tuning; no downloads, training or product changes."""
import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import platform
import resource
import statistics
import subprocess
import sys
import time

from local_paths import existing_directory, existing_file, model_directory, new_output
from real_search.benchmark import (
    CASE_FILE, aggregate, digest, first_rank, load_cases, model_identity,
    normalize_candidates, publish, regenerated_import_reader, scorer,
    source_reader, stable_order, verify_repo,
)

BASELINE = (16, 1)
DEFAULT_CONFIGS = "16:1,6:4,8:8,12:4,12:8,16:8,12:20,16:20"
MAX_PAYLOAD = 32 * 1024**2
QUALITY_KEYS = ("mrr", "ndcg_at_5", "recall_at_5")


def parse_configs(value, available):
    configs = [BASELINE]
    for item in value.split(","):
        parts = item.split(":")
        if len(parts) != 2:
            raise ValueError("use threads:batch")
        t, b = map(int, parts)
        configs.append((t, b))
    configs = list(dict.fromkeys(configs))
    if len(configs) > 16 or any(not 1 <= t <= available or not 1 <= b <= 20 for t, b in configs):
        raise ValueError("invalid configuration or CPU affinity; at most 16 configurations")
    return configs


def load_workload(root, capture):
    data = load_cases()
    verify_repo(root, data["source_commit"])
    read = source_reader(root, data["source_commit"])
    regenerate = regenerated_import_reader(root)
    record = json.loads(existing_file(capture).read_text(encoding="utf-8"))
    cases = data["cases"]
    queries = record["queries"]
    if (record.get("schema") != 1 or record.get("source_commit") != data["source_commit"]
            or record.get("cases_sha256") != digest(CASE_FILE)
            or [q["id"] for q in queries] != [c["id"] for c in cases]):
        raise ValueError("capture identity mismatch")
    work = []
    for case, query in zip(cases, queries):
        lines = read(case["path"]).splitlines()
        if not 1 <= case["line"] <= len(lines) or case["anchor"] not in lines[case["line"]-1]:
            raise ValueError("anchor mismatch")
        candidates = normalize_candidates(query["candidates"], root, read, regenerate)
        work.append({"case": case, "candidates": candidates})
    if sum(len(w["candidates"]) for w in work) != 600 or any(len(w["candidates"]) != 20 for w in work):
        raise ValueError("expected original 30 x 20 candidate workload")
    return data["source_commit"], work


def p95(values):
    if not values or not all(math.isfinite(v) and v >= 0 for v in values):
        raise ValueError("invalid latency")
    return sorted(values)[math.ceil(len(values)*.95)-1]


def summarize(ranks, times):
    if len(ranks) != 30 or len(times) != 30:
        raise ValueError("incomplete workload")
    return dict(aggregate(ranks), p50_ms=statistics.median(times), p95_ms=p95(times))


def choose(results, baseline):
    # Tuning on a known pilot; preserve the baseline aggregate quality with zero
    # permitted loss. Anchor reachability must remain invariant.
    eligible = [r for r in results if
                r["summary"]["anchor_hit_at_20"] == baseline["summary"]["anchor_hit_at_20"]
                and all(r["summary"][k] >= baseline["summary"][k] - 1e-12 for k in QUALITY_KEYS)]
    return min(eligible, key=lambda r: (r["summary"]["p95_ms"], r["threads"], r["batch_size"])) if eligible else None


def run_worker(payload):
    import torch
    threads, batch = payload["threads"], payload["batch_size"]
    if type(threads) is not int or not 1 <= threads <= len(os.sched_getaffinity(0)):
        raise ValueError("invalid threads")
    if type(batch) is not int or not 1 <= batch <= 20:
        raise ValueError("invalid batch")
    root = model_directory(payload["model"])
    work = payload["work"]
    if len(work) != 30 or any(len(w["candidates"]) != 20 for w in work):
        raise ValueError("invalid workload")
    torch.set_num_interop_threads(1)
    infer = scorer(str(root), True, threads, batch, 256)
    warm = work[0]
    stable_order(warm["candidates"], infer(warm["case"]["query"], warm["candidates"]))
    ranks, times = [], []
    cpu_start, wall_start = time.process_time(), time.perf_counter()
    for w in work:
        start = time.perf_counter()
        ranked = stable_order(w["candidates"], infer(w["case"]["query"], w["candidates"]))
        times.append((time.perf_counter()-start)*1000)
        ranks.append(first_rank(ranked, w["case"]))
    wall = time.perf_counter()-wall_start
    return {"threads": threads, "batch_size": batch, "actual_threads": torch.get_num_threads(),
            "ranks": ranks, "latency_ms": times, "summary": summarize(ranks, times),
            "peak_rss_bytes": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss*1024,
            "process_cpu_percent": (time.process_time()-cpu_start)*100/wall,
            "torch": torch.__version__}


def validate_result(result, threads, batch, work):
    if (result["threads"], result["batch_size"], result["actual_threads"]) != (threads, batch, threads):
        raise ValueError("worker identity mismatch")
    for rank, item in zip(result["ranks"], work):
        hit = first_rank(item["candidates"], item["case"])
        if (rank is None) != (hit is None) or (rank is not None and (type(rank) is not int or not 1 <= rank <= 20)):
            raise ValueError("invalid rank or changed candidate set")
    if len(result["ranks"]) != len(work):
        raise ValueError("incomplete ranks")
    result["summary"] = summarize(result["ranks"], result["latency_ms"])
    # Reject all nonfinite values before accepting into results.
    json.dumps(result, allow_nan=False)
    return result


def tune(args):
    root = existing_directory(args.repo)
    capture = existing_file(args.capture)
    model = model_directory(args.model)
    output = new_output(args.output)
    capture_hash = digest(capture)
    identity = model_identity(model)
    revision, work = load_workload(root, capture)
    configs = parse_configs(args.configs, len(os.sched_getaffinity(0)))
    results, failures = [], []
    for threads, batch in configs:
        print(f"[START] threads={threads} batch={batch}", file=sys.stderr, flush=True)
        env = dict(os.environ, OMP_NUM_THREADS=str(threads), MKL_NUM_THREADS=str(threads),
                   TOKENIZERS_PARALLELISM="false", HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1")
        payload = json.dumps({"model": str(model), "threads": threads, "batch_size": batch, "work": work},
                             ensure_ascii=False, allow_nan=False)
        if len(payload.encode("utf-8")) > MAX_PAYLOAD:
            raise ValueError("worker payload too large")
        try:
            proc = subprocess.run([sys.executable, "-m", "real_search.cpu_tune", "--internal-worker"],
                                  input=payload, text=True, encoding="utf-8", capture_output=True,
                                  env=env, timeout=args.timeout, check=True, shell=False,
                                  cwd=Path(__file__).resolve().parents[1])
            result = validate_result(json.loads(proc.stdout), threads, batch, work)
            results.append(result)
            print(f"[DONE] {threads}:{batch} p95={result['summary']['p95_ms']:.1f}ms "
                  f"MRR={result['summary']['mrr']:.6f}", file=sys.stderr, flush=True)
        except (subprocess.SubprocessError, ValueError, TypeError, KeyError) as exc:
            # No candidate source or child stderr is published.
            failures.append({"threads": threads, "batch_size": batch, "error": type(exc).__name__})
            print(f"[FAILED] {threads}:{batch} {type(exc).__name__}", file=sys.stderr, flush=True)
            if (threads, batch) == BASELINE:
                break
    verify_repo(root, revision)
    if digest(capture) != capture_hash or model_identity(model) != identity:
        raise ValueError("input identity changed during tuning")
    baseline = next((r for r in results if (r["threads"], r["batch_size"]) == BASELINE), None)
    selected = choose(results, baseline) if baseline else None
    report = {"status": "TUNING_CANDIDATE_NOT_ADOPTED" if selected else "NO_RECOMMENDATION",
              "source_commit": revision, "capture_sha256": capture_hash,
              "cases_sha256": digest(CASE_FILE), "model_sha256": identity,
              "hardware": {"machine": platform.machine(), "affinity": sorted(os.sched_getaffinity(0))},
              "max_length": 256, "backend": "pytorch_fp32_default_dtype",
              "baseline": baseline, "recommended": selected, "results": results, "failures": failures,
              "target_p95_ms": 500, "target_met": bool(selected and selected["summary"]["p95_ms"] <= 500),
              "limitations": ["same 30 known cases; tuning not independent adoption test",
                              "one sequential pass per config; one full-query warmup",
                              "no concurrent load; no retrieval latency; no ONNX or quantization yet"]}
    publish(output, report)
    print(json.dumps({"status": report["status"], "recommended": selected,
                      "target_met": report["target_met"], "failures": failures}, indent=2, allow_nan=False))
    return 0 if selected else 2


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--internal-worker", action="store_true")
    parser.add_argument("--repo")
    parser.add_argument("--capture")
    parser.add_argument("--model")
    parser.add_argument("--output")
    parser.add_argument("--configs", default=DEFAULT_CONFIGS)
    parser.add_argument("--timeout", type=int, default=300)
    args = parser.parse_args()
    if sys.platform != "linux":
        parser.error("Linux CPU affinity and RSS required")
    if args.internal_worker:
        raw = sys.stdin.read(MAX_PAYLOAD+1)
        if len(raw.encode("utf-8")) > MAX_PAYLOAD:
            parser.error("worker input too large")
        print(json.dumps(run_worker(json.loads(raw)), allow_nan=False))
        return
    if not all((args.repo, args.capture, args.model, args.output)) or not 1 <= args.timeout <= 900:
        parser.error("repo, capture, local model, new output and valid timeout required")
    raise SystemExit(tune(args))


if __name__ == "__main__":
    main()
