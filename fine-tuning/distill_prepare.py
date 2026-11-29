"""Generate and score a bounded, local P2 dataset. No uploads or training."""
import argparse
import json
import os
from pathlib import Path
import sys
import time

from dataset_generator.extractor import collect
from dataset_generator.generate import make_splits
from lab import load
from local_paths import existing_directory, existing_file, model_directory, write_new_text
from real_search.benchmark import CASE_FILE, digest, load_cases, model_identity, verify_repo
from real_search.cpu_tune import load_workload
from real_search.onnx_tune import disjoint_output, encode, load_tokenizer, ort_logits, read_conversion, session_for, versions
from distill_contract import (
    GROUP_SIZE, LIMITS, MAX_LENGTH, OLD_TEST_SHA, SCHEMA, SPLITS,
    normalize, reject_overlap, select_groups, split_identities, validate_splits,
)


def exclusion_set(work, old_test):
    old = split_identities(old_test)
    paths = old["path"] | {w["case"]["path"] for w in work}
    paths.update(c["file"] for w in work for c in w["candidates"])
    queries = old["query"] | {normalize(w["case"]["query"]) for w in work}
    code = [r["input"]["candidate"] for r in old_test]
    code.extend(c["content"] for w in work for c in w["candidates"])
    return paths, queries, code


def check_teacher(history, source_id, receipt, revision, capture_hash):
    expected = {"status": "COMPARED_NOT_ADOPTED", "source_commit": revision,
                "capture_sha256": capture_hash, "cases_sha256": digest(CASE_FILE),
                "source_model_sha256": source_id, "max_length": MAX_LENGTH,
                "baseline_ranks_match_stage_a": True, "failures": []}
    if any(history.get(k) != v for k, v in expected.items()):
        raise ValueError("historical teacher identity mismatch")
    if (history["conversion_receipts"]["ort_fp32"] != receipt
            or receipt["settings"].get("synthetic_parity") is not True
            or receipt["settings"].get("method") == "constant_transpose_folding"):
        raise ValueError("require original measured FP32 teacher")


def score(rows, tokenizer, session, deadline, split):
    for i, row in enumerate(rows, 1):
        if time.monotonic() >= deadline:
            raise TimeoutError("teacher scoring deadline reached")
        x = row["input"]
        enc = encode(tokenizer, x["query"], [x["candidate"]], "np")
        row["teacher_logit"] = ort_logits(session, enc, 1)[0]
        if i == 1 or i % 50 == 0 or i == len(rows):
            print(f"[teacher {split}] {i}/{len(rows)}", file=sys.stderr, flush=True)


def prepare(args):
    root, model, fp32 = (existing_directory(args.repo), model_directory(args.teacher),
                         model_directory(args.fp32))
    out = disjoint_output(args.output, root, model, fp32)
    capture, old_test, history_path = (existing_file(p) for p in (args.capture, args.old_test, args.stage_b))
    hashes = {k: digest(p) for k, p in (("capture", capture), ("old_test", old_test), ("stage_b", history_path))}
    if hashes["old_test"] != OLD_TEST_SHA:
        raise ValueError("old v1 test hash differs from recorded holdout")
    revision, work = load_workload(root, capture)
    source_id = model_identity(model)
    receipt = read_conversion(fp32, source_id, "ort_fp32")
    history = json.loads(history_path.read_text(encoding="utf-8"))
    check_teacher(history, source_id, receipt, revision, hashes["capture"])
    blocked_paths, blocked_queries, blocked_code = exclusion_set(work, load(old_test))
    commit, symbols = collect(root, revision, ["src"], 500, 4000)
    if commit != revision:
        raise ValueError("corpus identity mismatch")
    clean = reject_overlap(symbols, blocked_paths, blocked_code)
    generated = make_splits(clean, 43, GROUP_SIZE, max_symbols=100)
    splits = {s: select_groups(generated[s], blocked_queries, LIMITS[s]) for s in SPLITS}
    validate_splits(splits)
    for rows in splits.values():
        ids = split_identities(rows)
        if ids["path"] & blocked_paths or ids["query"] & blocked_queries:
            raise ValueError("held-out overlap")
    print(json.dumps({"eligible_symbols": len(clean), "excluded_paths": len(blocked_paths),
                      "pairs": {s: len(v) for s, v in splits.items()}}), flush=True)
    tokenizer = load_tokenizer(model)
    session = session_for(fp32, args.threads)
    deadline = time.monotonic() + args.seconds
    for s in SPLITS:
        score(splits[s], tokenizer, session, deadline, s)
    validate_splits(splits, scored=True)
    verify_repo(root, revision)
    if (model_identity(model) != source_id or read_conversion(fp32, source_id, "ort_fp32") != receipt
            or any(digest(p) != hashes[k] for k, p in (("capture", capture), ("old_test", old_test), ("stage_b", history_path)))):
        raise ValueError("input changed during scoring")
    out.mkdir(parents=True, exist_ok=False)
    for s in SPLITS:
        write_new_text(out / f"{s}.jsonl", "".join(json.dumps(r, ensure_ascii=False, allow_nan=False)+"\n" for r in splits[s]))
    manifest = {"schema": SCHEMA, "status": "SCORED_NOT_APPROVED", "source_commit": revision,
                "cases_sha256": digest(CASE_FILE), "excluded_input_sha256": hashes,
                "teacher_source_sha256": source_id, "teacher_graph_sha256": receipt["graph_sha256"],
                "teacher_backend": "ort_fp32", "max_length": MAX_LENGTH, "group_size": GROUP_SIZE,
                "seed": 43, "excluded_paths_count": len(blocked_paths), "eligible_symbols": len(clean),
                "counts": {s: len(v) for s, v in splits.items()},
                "sha256": {s: digest(out / f"{s}.jsonl") for s in SPLITS},
                "versions": versions(), "threads": args.threads,
                "limitations": ["same repository, file/query/exact-containment exclusion only",
                                "weak name-derived queries and hard negatives; not real retrieval distribution",
                                "test partition discarded; independent evaluation not generated",
                                "owner must approve transfer; no data sent by this command"]}
    write_new_text(out / "distillation-manifest.json", json.dumps(manifest, indent=2, allow_nan=False))
    print(json.dumps(manifest, indent=2))


def main():
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    os.environ["TOKENIZERS_PARALLELISM"] = "false"
    p = argparse.ArgumentParser(description=__doc__)
    for flag in ("repo", "capture", "old-test", "stage-b", "teacher", "fp32", "output"):
        p.add_argument("--"+flag, required=True)
    p.add_argument("--threads", type=int, default=16)
    p.add_argument("--seconds", type=int, default=1800)
    a = p.parse_args()
    if not 1 <= a.threads <= len(os.sched_getaffinity(0)) or not 1 <= a.seconds <= 3600:
        p.error("invalid CPU/time bounds")
    prepare(a)


if __name__ == "__main__":
    main()
