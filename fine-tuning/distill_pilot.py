"""One frozen known-capture student pilot, separate from training."""
import argparse
import json
import os
import resource
import sys
import time

from distill_contract import MAX_LENGTH
from local_paths import existing_directory, existing_file, model_directory
from real_search.benchmark import CASE_FILE, digest, first_rank, model_identity, publish, scorer, stable_order, verify_repo
from real_search.cpu_tune import BASELINE, QUALITY_KEYS, load_workload, summarize, validate_result
from real_search.onnx_tune import disjoint_output, prior_baseline


def check_student(model, receipt, capture_hash, revision):
    if (receipt.get("status") != "DISTILLED_NOT_ADOPTED"
            or receipt.get("max_length") != MAX_LENGTH
            or receipt["dataset_manifest"].get("source_commit") != revision
            or receipt["dataset_manifest"]["excluded_input_sha256"].get("capture") != capture_hash
            or receipt["dataset_manifest"].get("cases_sha256") != digest(CASE_FILE)
            or receipt["artifact_sha256"] != {k:v for k,v in model_identity(model).items() if k!="manifest.json"}):
        raise ValueError("student identity or holdout exclusion contract mismatch")


def run(args):
    root, model = existing_directory(args.repo), model_directory(args.model)
    capture, stage_a = existing_file(args.capture), existing_file(args.stage_a)
    out = disjoint_output(args.output, root, model)
    capture_hash, stage_a_hash = digest(capture), digest(stage_a)
    identity = model_identity(model)
    receipt = json.loads(existing_file(model/"manifest.json").read_text(encoding="utf-8"))
    revision, work = load_workload(root, capture)
    check_student(model, receipt, capture_hash, revision)
    prior = prior_baseline(stage_a, receipt["dataset_manifest"]["teacher_source_sha256"], capture_hash, revision, work)
    if len(os.sched_getaffinity(0)) < BASELINE[0]:
        raise ValueError("16 available CPUs required")
    import torch
    torch.set_num_interop_threads(1)
    infer = scorer(str(model), False, *BASELINE, MAX_LENGTH)
    warm = work[0]
    stable_order(warm["candidates"], infer(warm["case"]["query"], warm["candidates"]))
    ranks, times = [], []
    for w in work:
        start = time.perf_counter()
        ranked = stable_order(w["candidates"], infer(w["case"]["query"], w["candidates"]))
        times.append((time.perf_counter()-start)*1000)
        ranks.append(first_rank(ranked, w["case"]))
        print(f"[pilot] {len(ranks)}/30", file=sys.stderr, flush=True)
    result = validate_result({"threads":16,"batch_size":1,"actual_threads":torch.get_num_threads(),
                              "ranks":ranks,"latency_ms":times,
                              "peak_rss_bytes":resource.getrusage(resource.RUSAGE_SELF).ru_maxrss*1024},
                             *BASELINE,work)
    verify_repo(root, revision)
    if model_identity(model)!=identity or digest(capture)!=capture_hash or digest(stage_a)!=stage_a_hash:
        raise ValueError("pilot inputs changed")
    summary, reference = result["summary"], prior["summary"]
    quality = all(summary[k] >= reference[k]-1e-12 for k in QUALITY_KEYS)
    report = {"status":"KNOWN_PILOT_NOT_ADOPTED","source_commit":revision,"capture_sha256":capture_hash,
              "stage_a_sha256":stage_a_hash,"student_sha256":identity,"student":result,
              "teacher_historical":prior,"quality_target_met":quality,
              "latency_target_met":summary["p95_ms"]<=500,
              "limitations":["known pilot, not independent","historical teacher latency reference only",
                             "fixed candidate set; no retrieval or concurrency test"]}
    publish(out,report)
    print(json.dumps(report,indent=2,allow_nan=False))


def main():
    os.environ["HF_HUB_OFFLINE"]="1"
    os.environ["TRANSFORMERS_OFFLINE"]="1"
    os.environ["TOKENIZERS_PARALLELISM"]="false"
    p=argparse.ArgumentParser(description=__doc__)
    for flag in ("repo","capture","stage-a","model","output"):
        p.add_argument("--"+flag,required=True)
    p.add_argument("--approve-pilot",action="store_true")
    a=p.parse_args()
    if not a.approve_pilot:
        p.error("freeze student and approve known pilot first")
    run(a)


if __name__=="__main__":
    main()
