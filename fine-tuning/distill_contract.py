"""Local P2 dataset contracts. No model or GPU dependencies."""
import json
import math
import re
from collections import defaultdict
from pathlib import Path

from lab import load, validate
from local_paths import existing_file, relative_source_path
from real_search.benchmark import digest

SCHEMA = 1
BASE_MODEL = "distilbert/distilbert-base-multilingual-cased"
BASE_REVISION = "45c032ab32cc946ad88a166f7cb282f58c753c2e"
OLD_TEST_SHA = "cd83cd2bed72da25b9b479b60ba92d561a6aab967eb43fb41e12585024583a4c"
MAX_LENGTH = 256
GROUP_SIZE = 10
LIMITS = {"train": 200, "dev": 60}
MIN_GROUPS = {"train": 20, "dev": 10}
SPLITS = ("train", "dev")


def normalize(text):
    return re.sub(r"\s+", "", text).casefold()


def group_rows(rows):
    groups = defaultdict(list)
    for row in rows:
        groups[row["group"]].append(row)
    for members in groups.values():
        queries = {r["input"]["query"] for r in members}
        candidates = {normalize(r["input"]["candidate"]) for r in members}
        if len(members) != GROUP_SIZE or len(queries) != 1 or len(candidates) != GROUP_SIZE:
            raise ValueError("invalid distillation group size or identity")
        if sum(r["label"] == "relevant" for r in members) != 1:
            raise ValueError("expected one weak positive per group")
        for row in members:
            if row["label"] not in ("relevant", "irrelevant"):
                raise ValueError("invalid weak label")
            if not all(isinstance(row["input"].get(k), str) and row["input"][k].strip()
                       for k in ("query", "candidate")):
                raise ValueError("invalid pair text")
            p = row["provenance"]
            if p.get("label_kind") != "WEAK_RULE":
                raise ValueError("unexpected weak label provenance")
            for key in ("query_path", "candidate_path"):
                relative_source_path(p[key])
    return list(groups.values())


def split_identities(rows):
    return {
        "query": {normalize(r["input"]["query"]) for r in rows},
        "code": {normalize(r["input"]["candidate"]) for r in rows},
        "path": {r["provenance"][k] for r in rows for k in ("query_path", "candidate_path")},
    }


def validate_splits(splits, scored=False):
    seen = {k: set() for k in ("query", "code", "path")}
    for name in SPLITS:
        rows = splits[name]
        groups = group_rows(rows)
        if not MIN_GROUPS[name] <= len(groups) <= LIMITS[name]:
            raise ValueError("insufficient or excessive group count")
        if len({r["id"] for r in rows}) != len(rows):
            raise ValueError("duplicate row ID")
        ids = split_identities(rows)
        if any(seen[k] & ids[k] for k in seen):
            raise ValueError("cross-split query/code/path overlap")
        for k in seen:
            seen[k].update(ids[k])
        if scored:
            for row in rows:
                value = row.get("teacher_logit")
                if type(value) not in (int, float) or not math.isfinite(value):
                    raise ValueError("missing or nonfinite teacher logit")
    if {r["id"] for r in splits["train"]} & {r["id"] for r in splits["dev"]}:
        raise ValueError("cross-split row ID")
    if {r["group"] for r in splits["train"]} & {r["group"] for r in splits["dev"]}:
        raise ValueError("cross-split group ID")


def load_dataset(root):
    root = Path(root)
    manifest = json.loads(existing_file(root / "distillation-manifest.json").read_text(encoding="utf-8"))
    if (manifest.get("schema") != SCHEMA or manifest.get("status") != "SCORED_NOT_APPROVED"
            or manifest.get("max_length") != MAX_LENGTH or manifest.get("group_size") != GROUP_SIZE
            or set(manifest.get("sha256", {})) != set(SPLITS)):
        raise ValueError("distillation manifest contract mismatch")
    paths = {s: existing_file(root / f"{s}.jsonl") for s in SPLITS}
    if any(digest(paths[s]) != manifest["sha256"][s] for s in SPLITS):
        raise ValueError("distillation split hash mismatch")
    validate(list(paths.values()))
    splits = {s: load(paths[s]) for s in SPLITS}
    validate_splits(splits, scored=True)
    if manifest["counts"] != {s: len(splits[s]) for s in SPLITS}:
        raise ValueError("manifest count mismatch")
    return manifest, splits


def reject_overlap(symbols, blocked_paths, blocked_code):
    # Conservative exact/containment check for known held-out text. Does not
    # prove semantic or near-duplicate independence.
    fragments = {normalize(x) for x in blocked_code if len(normalize(x)) >= 20}
    result = []
    for symbol in symbols:
        if symbol.path in blocked_paths:
            continue
        code = normalize(symbol.text)
        if any(part in code or code in part for part in fragments):
            continue
        result.append(symbol)
    return result


def select_groups(rows, blocked_queries, limit):
    groups = group_rows(rows)
    selected = []
    for group in groups:
        if normalize(group[0]["input"]["query"]) in blocked_queries:
            continue
        selected.extend(group)
        if len(selected) >= limit * GROUP_SIZE:
            break
    return selected
