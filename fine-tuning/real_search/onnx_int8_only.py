"""Final bounded P1 measurement: new INT8 only, historical baselines."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys

from local_paths import existing_directory, existing_file, model_directory
from real_search.benchmark import CASE_FILE, digest, model_identity, publish, verify_repo
from real_search.cpu_tune import BASELINE, QUALITY_KEYS, load_workload, validate_result
from real_search.onnx_fold import coverage
from real_search.onnx_tune import (
    MAX_LENGTH, disjoint_output, execute_arm, prior_baseline, read_conversion,
    validate_graph, versions,
)


def historical_results(data, source_id, revision, capture_hash, stage_a_hash, prior, work):
    expected = {"status": "COMPARED_NOT_ADOPTED", "source_commit": revision,
                "capture_sha256": capture_hash, "stage_a_sha256": stage_a_hash,
                "cases_sha256": digest(CASE_FILE), "source_model_sha256": source_id,
                "max_length": MAX_LENGTH, "baseline_ranks_match_stage_a": True,
                "failures": [], "target_met": False}
    if any(data.get(key) != value for key, value in expected.items()):
        raise ValueError("historical Stage B identity or completion mismatch")
    if data["baseline"]["ranks"] != prior["ranks"]:
        raise ValueError("historical baseline differs from Stage A")
    results = {}
    for backend in ("pytorch", "ort_fp32"):
        matches = [r for r in data["results"] if r.get("backend") == backend
                   and (r.get("threads"), r.get("batch_size")) == BASELINE]
        if len(matches) != 1:
            raise ValueError("missing or duplicate historical 16:1 arm")
        results[backend] = validate_result(matches[0], *BASELINE, work)
    if results["pytorch"]["ranks"] != prior["ranks"]:
        raise ValueError("historical PyTorch ranks differ from Stage A")
    if validate_result(data["baseline"], *BASELINE, work) != results["pytorch"]:
        raise ValueError("historical PyTorch result inconsistent")
    return results


def verify_lineage(historical, folded, quantized, source_id):
    old = historical["conversion_receipts"]["ort_fp32"]
    fs, qs = folded["settings"], quantized["settings"]
    if (old.get("backend") != "ort_fp32" or old.get("source_sha256") != source_id
            or old.get("status") != "CONVERSION_COMPLETE_NOT_ADOPTED"
            or old["settings"].get("synthetic_parity") is not True
            or fs.get("method") != "constant_transpose_folding"
            or fs.get("synthetic_parity") is not True
            or fs.get("original_fp32_graph_sha256") != old["graph_sha256"]
            or qs.get("fp32_graph_sha256") != folded["graph_sha256"]
            or qs.get("synthetic_finite_shape_check") is not True):
        raise ValueError("historical/folded/INT8 conversion lineage mismatch")
    report = qs.get("coverage")
    # Full coverage is an exact integer count contract, not a rounded ratio.
    # The entire receipt (including its derived ratio) is checked against the
    # independently recomputed graph coverage before starting the worker.
    if not isinstance(report, dict):
        raise ValueError("complete constant matrix coverage required")
    targets = report.get("target_nodes")
    matched = report.get("matched_nodes")
    folded_targets = fs.get("constant_matrix_targets")
    if (type(targets) is not int or targets < 1
            or type(matched) is not int or matched != targets
            or type(folded_targets) is not int or folded_targets != targets
            or report.get("complete") is not True
            or report.get("dynamic_preserved") is not True
            or report.get("missing_outputs") != []):
        raise ValueError("complete constant matrix coverage required")
    return report


def quality_checks(result, references):
    actual = result["summary"]
    return {name: (actual["anchor_hit_at_20"] == ref["summary"]["anchor_hit_at_20"]
                  and all(actual[k] >= ref["summary"][k] - 1e-12 for k in QUALITY_KEYS))
            for name, ref in references.items()}


def outcome(result, references):
    checks = quality_checks(result, references) if result is not None else None
    latency_met = result["summary"]["p95_ms"] <= 500 if result is not None else None
    quality_met = all(checks.values()) if checks is not None else None
    return {"status": "INT8_MEASURED_NOT_ADOPTED" if result is not None else "INCOMPLETE_NOT_ADOPTED",
            "latency_target_met": latency_met, "quality_preserved": quality_met,
            "quality_against": checks,
            "target_met": latency_met and quality_met if result is not None else None}


def host_snapshot():
    pressure = {}
    for name in ("cpu", "memory", "io"):
        try:
            pressure[name] = (Path("/proc/pressure") / name).read_text(encoding="utf-8")
        except OSError:
            pressure[name] = None
    return {"loadavg": list(os.getloadavg()), "pressure": pressure,
            "cpu_affinity": sorted(os.sched_getaffinity(0))}


def measure(args):
    root = existing_directory(args.repo)
    model, fp32, int8 = (model_directory(p) for p in (args.model, args.fp32, args.int8))
    output = disjoint_output(args.output, model, fp32, int8, root)
    paths = {name: existing_file(value) for name, value in
             (("capture", args.capture), ("stage_a", args.stage_a), ("stage_b", args.stage_b))}
    hashes = {name: digest(path) for name, path in paths.items()}
    source_id = model_identity(model)
    revision, work = load_workload(root, paths["capture"])
    prior = prior_baseline(paths["stage_a"], source_id, hashes["capture"], revision, work)
    historical = json.loads(paths["stage_b"].read_text(encoding="utf-8"))
    refs = historical_results(historical, source_id, revision, hashes["capture"], hashes["stage_a"], prior, work)
    refs["stage_a_pytorch"] = prior
    folded = read_conversion(fp32, source_id, "ort_fp32")
    quantized = read_conversion(int8, source_id, "ort_int8")
    expected = verify_lineage(historical, folded, quantized, source_id)
    actual = coverage(validate_graph(fp32), validate_graph(int8))
    if actual != expected or actual["complete"] is not True:
        raise ValueError("INT8 graph coverage differs from receipt")
    if len(os.sched_getaffinity(0)) < BASELINE[0]:
        raise ValueError("16 available CPUs required for fixed 16:1 measurement")
    before = host_snapshot()
    result, failure = None, None
    try:
        result = execute_arm("ort_int8", int8, model, work, *BASELINE, args.timeout)
    except (subprocess.SubprocessError, ValueError, TypeError, KeyError) as exc:
        failure = {"backend": "ort_int8", "threads": 16, "batch_size": 1, "error": type(exc).__name__}
        print(f"[FAILED] ort_int8 16:1 {type(exc).__name__}", file=sys.stderr, flush=True)
    after = host_snapshot()
    verify_repo(root, revision)
    if ({name: digest(path) for name, path in paths.items()} != hashes
            or model_identity(model) != source_id
            or read_conversion(fp32, source_id, "ort_fp32") != folded
            or read_conversion(int8, source_id, "ort_int8") != quantized):
        raise ValueError("input identity changed during measurement")
    report = dict(outcome(result, refs),
                  source_commit=revision, cases_sha256=digest(CASE_FILE),
                  capture_sha256=hashes["capture"], stage_a_sha256=hashes["stage_a"],
                  stage_b_sha256=hashes["stage_b"], source_model_sha256=source_id,
                  conversion_receipts={"ort_fp32": folded, "ort_int8": quantized},
                  coverage=actual, max_length=MAX_LENGTH,
                  historical_references=refs, new_result=result,
                  failures=[failure] if failure else [], target_p95_ms=500,
                  speed_comparison="HISTORICAL_NON_PAIRED_REFERENCE_ONLY",
                  host_before=before, host_after=after, versions=versions(),
                  limitations=["historical latency is not a same-load comparison",
                               "host snapshots are not continuous load measurement",
                               "known 30-query pilot, not independent adoption evaluation",
                               "one sequential pass, full-query warmup; no concurrency or retrieval latency"])
    publish(output, report)
    print(json.dumps({k: report[k] for k in ("status", "latency_target_met", "quality_preserved",
                                            "target_met", "failures")}, indent=2))
    return 0 if result is not None else 2


def main():
    if sys.platform != "linux":
        raise SystemExit("Linux only")
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ("repo", "capture", "stage-a", "stage-b", "model", "fp32", "int8", "output"):
        parser.add_argument("--"+flag, required=True)
    parser.add_argument("--timeout", type=int, default=600)
    args = parser.parse_args()
    if not 1 <= args.timeout <= 900:
        parser.error("invalid timeout")
    raise SystemExit(measure(args))


if __name__ == "__main__":
    main()
