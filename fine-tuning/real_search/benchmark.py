"""Paired, source-anchored Nexus retrieval pilot. No product integration."""
import argparse
import hashlib
import http.client
import json
import math
import os
from pathlib import Path
import re
from local_paths import existing_file, existing_directory, model_directory, new_output, relative_source_path
import statistics
import subprocess
import sys
import time

CASE_FILE = Path(__file__).with_name("cases.json")
LIMIT = 20
MAX_RESPONSE = 8 * 1024**2
MODEL_SHA = "9dce2e7ffc0f4f22d9e5b63f213f5e784d7cbb58422ce65b194c71a365173fea"
TOKENIZER_SHA = "d171a15df0bf95ecfb8dc022de30d68e5c911bd6b87a2a8d88df90e3a8180ede"


def digest(path):
    with existing_file(path).open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def git(root, *args):
    return subprocess.run(["git", "--literal-pathspecs", "-C", str(root), *args], check=True,
                          capture_output=True, text=True, timeout=30).stdout


def verify_repo(root, revision):
    if git(root, "rev-parse", "HEAD").strip() != revision:
        raise ValueError("Nexus HEAD differs from fixed corpus")
    if git(root, "status", "--porcelain"):
        raise ValueError("Nexus worktree must be clean (including untracked files)")


def source_reader(root, revision):
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError("fixed Git commit required")
    cache = {}
    def read(path):
        relative_source_path(path)
        if path not in cache:
            entry = git(root, "ls-tree", "-z", revision, "--", path)
            match = re.fullmatch(r"(100644|100755) blob ([0-9a-f]{40})\t([^\x00]+)\x00", entry)
            if not match or match.group(3) != path:
                raise ValueError(f"not a tracked ordinary source file: {path}")
            cache[path] = git(root, "cat-file", "blob", match.group(2))
        return cache[path]
    return read


def load_cases():
    data = json.loads(CASE_FILE.read_text(encoding="utf-8"))
    if data["schema"] != 1 or len(data["cases"]) != 30:
        raise ValueError("unexpected case set")
    if len({c["id"] for c in data["cases"]}) != 30:
        raise ValueError("duplicate case")
    return data


# Fixed Nexus .nexus.json setting used by the isolated benchmark runtime.
CHUNK_MAX_CHARS = 1000
TS_EXTENSIONS = {".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts"}
CHUNK_HELPER = Path(__file__).with_name("regenerate_imports.mjs")


def regenerated_import_reader(root):
    """Cache exact native legacy import chunks per file for this capture/compare."""
    cache = {}

    def read(path, source):
        if Path(path).suffix not in TS_EXTENSIONS:
            return frozenset()
        if path not in cache:
            # Source is the already validated pinned Git blob, never live file text.
            payload = json.dumps({"filePath": path, "source": source,
                                  "maxChunkChars": CHUNK_MAX_CHARS}, ensure_ascii=False)
            result = subprocess.run(
                ["node", str(CHUNK_HELPER.resolve()), str(root)],
                input=payload, encoding="utf-8", capture_output=True,
                check=True, timeout=30, cwd=root,
            )
            chunks = json.loads(result.stdout)
            if not isinstance(chunks, list) or not all(isinstance(c, str) and c.strip() for c in chunks):
                raise ValueError("invalid regenerated import chunks")
            cache[path] = frozenset(chunks)
        return cache[path]

    return read


def normalize_candidates(results, root, read, regenerate_imports=None):
    if not isinstance(results, list) or len(results) > LIMIT:
        raise ValueError("unexpected result count")
    items = []
    for r in results:
        if not isinstance(r, dict) or not isinstance(r.get("file"), str) or not isinstance(r.get("content"), str):
            raise ValueError("invalid Nexus result")
        p = Path(r["file"])
        if p.is_absolute():
            p = p.relative_to(root)
        path = p.as_posix()
        content = r["content"]
        source = read(path)
        if not content.strip():
            raise ValueError(f"empty candidate: {path}")
        if content.strip() not in source:
            # Only exact output from the native import aggregation is accepted.
            # No whitespace normalization, arbitrary subsequence, or live file fallback.
            if regenerate_imports is None or content not in regenerate_imports(path, source):
                raise ValueError(f"candidate not verified against pinned source: {path}")
        items.append({"file": path, "content": content})
    return items


def search(port, query, timeout):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        start = time.perf_counter()
        conn.request("POST", "/api/search", json.dumps({"query": query}).encode(),
                     {"Content-Type": "application/json"})
        res = conn.getresponse()
        if res.status != 200:
            raise ValueError(f"Nexus returned HTTP {res.status}")
        raw = res.read(MAX_RESPONSE+1)
        elapsed = (time.perf_counter()-start)*1000
        if len(raw) > MAX_RESPONSE:
            raise ValueError("response too large")
        return json.loads(raw)["results"], elapsed
    finally:
        conn.close()


def publish(path, obj):
    text = json.dumps(obj, ensure_ascii=False, indent=2, allow_nan=False)
    # Files are local private run artifacts; never overwrite prior evidence.
    import tempfile
    path = new_output(path)
    fd, temp = tempfile.mkstemp(prefix=".real-search-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text+"\n")
            f.flush()
            os.fsync(f.fileno())
        os.link(temp, path)
    finally:
        os.unlink(temp)


def capture(a, data):
    root = existing_directory(a.repo)
    verify_repo(root, data["source_commit"])
    read = source_reader(root, data["source_commit"])
    regenerate_imports = regenerated_import_reader(root)
    queries = []
    for c in data["cases"]:
        lines = read(c["path"]).splitlines()
        if not 1 <= c["line"] <= len(lines) or c["anchor"] not in lines[c["line"]-1]:
            raise ValueError(f"anchor mismatch: {c['id']}")
        results, ms = search(a.port, c["query"], a.timeout)
        items = normalize_candidates(results, root, read, regenerate_imports)
        queries.append({"id": c["id"], "retrieval_ms": ms, "candidates": items})
        print(f"[capture] {c['id']} {len(items)} candidates {ms:.1f}ms", file=sys.stderr, flush=True)
    verify_repo(root, data["source_commit"])
    publish(a.output, {"schema":1, "status":"CAPTURED_OWNER_ATTESTED_RUNTIME",
                       "source_commit":data["source_commit"], "cases_sha256":digest(CASE_FILE),
                       "runtime_attestation":a.runtime_attestation, "queries":queries})


def first_rank(candidates, case):
    return next((i for i,r in enumerate(candidates,1)
                 if r["file"] == case["path"] and case["anchor"] in r["content"]), None)


def aggregate(ranks):
    # Exactly one designated evidence anchor per query; other valid answers may exist.
    n = len(ranks)
    if not n:
        raise ValueError("empty evaluation")
    return {"queries":n, "mrr":sum(1/r if r else 0 for r in ranks)/n,
            "ndcg_at_5":sum(1/math.log2(r+1) if r and r<=5 else 0 for r in ranks)/n,
            "recall_at_5":sum(r is not None and r<=5 for r in ranks)/n,
            "anchor_hit_at_20":sum(r is not None and r<=20 for r in ranks)/n}


def stable_order(candidates, scores):
    if len(candidates) != len(scores) or not all(math.isfinite(s) for s in scores):
        raise ValueError("invalid scores")
    return [candidates[i] for i in sorted(range(len(scores)), key=lambda i: (-scores[i],i))]


def model_identity(path):
    path = model_directory(path)
    return {str(f.relative_to(path)):digest(f) for f in sorted(path.rglob("*"))
            if f.is_file() and ".cache" not in f.relative_to(path).parts}


def scorer(path, generic, threads, batch, max_length, *, tokenizer_path=None):
    import torch
    from transformers import AutoTokenizer, AutoModelForSequenceClassification
    torch.set_num_threads(threads)
    tokenizer = AutoTokenizer.from_pretrained(
        tokenizer_path or path,
        local_files_only=True,
        trust_remote_code=False,
    )
    model = AutoModelForSequenceClassification.from_pretrained(
        path, local_files_only=True, trust_remote_code=False, use_safetensors=True).eval()
    if generic:
        if model.config.num_labels != 1:
            raise ValueError("generic BGE arm requires single-logit model")
    elif model.config.id2label != {0:"irrelevant",1:"relevant"}:
        raise ValueError("unexpected custom model label contract")

    def infer(query, candidates):
        values=[]
        with torch.inference_mode():
            for i in range(0,len(candidates),batch):
                group=candidates[i:i+batch]
                enc=tokenizer([query]*len(group),[x["content"] for x in group],
                              padding=True,truncation=True,max_length=max_length,return_tensors="pt")
                logits=model(**enc).logits
                if generic:
                    values.extend(logits[:,0].tolist())
                else:
                    values.extend(logits.softmax(-1)[:,1].tolist())
        return values
    return infer


def compare(a, data):
    if a.threads < 1 or a.batch_size < 1 or a.max_length < 1:
        raise ValueError("positive runtime parameters required")
    root=existing_directory(a.repo)
    verify_repo(root,data["source_commit"])
    read=source_reader(root,data["source_commit"])
    regenerate_imports=regenerated_import_reader(root)
    capture_data=json.loads(existing_file(a.capture).read_text(encoding="utf-8"))
    cases=data["cases"]
    queries=capture_data["queries"]
    if (capture_data.get("schema") != 1 or
        capture_data.get("source_commit") != data["source_commit"] or
        capture_data.get("cases_sha256") != digest(CASE_FILE) or
        [x["id"] for x in queries] != [c["id"] for c in cases]):
        raise ValueError("capture identity mismatch")
    for q in queries:
        q["candidates"]=normalize_candidates(q["candidates"],root,read,regenerate_imports)
    a.custom_model=str(model_directory(a.custom_model))
    custom=model_identity(a.custom_model)
    if custom.get("model.safetensors") != MODEL_SHA or custom.get("tokenizer.json") != TOKENIZER_SHA:
        raise ValueError("custom model/tokenizer differs from fixed v1")
    # Validate all recorded model-file digests (not just weights).
    manifest=json.loads((Path(a.custom_model)/"manifest.json").read_text(encoding="utf-8"))
    if not manifest.get("artifact_sha256"):
        raise ValueError("missing model manifest digests")
    for name, expected in manifest["artifact_sha256"].items():
        if custom.get(name) != expected:
            raise ValueError(f"custom artifact hash mismatch: {name}")
    arms={"nexus":{"ranks":[first_rank(q["candidates"],c) for c,q in zip(cases,queries)],
                   "incremental_ms":[]}}
    identities={"custom":custom}
    if a.generic_model:
        a.generic_model=str(model_directory(a.generic_model))
        identities["generic_bge"]=model_identity(a.generic_model)
    specs=[("custom",a.custom_model,False)]
    if a.generic_model:
        specs.append(("generic_bge",a.generic_model,True))
    import torch
    torch.set_num_interop_threads(1)
    for name,path,generic in specs:
        infer=scorer(path,generic,a.threads,a.batch_size,a.max_length)
        warm=next((q for q in queries if q["candidates"]),None)
        if warm:
            c=next(c for c in cases if c["id"]==warm["id"])
            infer(c["query"],warm["candidates"][:1])
        ranks,latencies=[],[]
        for c,q in zip(cases,queries):
            start=time.perf_counter()
            ranked=stable_order(q["candidates"],infer(c["query"],q["candidates"]))
            latencies.append((time.perf_counter()-start)*1000)
            ranks.append(first_rank(ranked,c))
            print(f"[{name}] {c['id']} rank={ranks[-1]} {latencies[-1]:.1f}ms",file=sys.stderr,flush=True)
        arms[name]={"ranks":ranks,"incremental_ms":latencies}
        del infer
    verify_repo(root,data["source_commit"])
    summary={}
    for name,arm in arms.items():
        summary[name]=aggregate(arm["ranks"])
        ms=arm["incremental_ms"]
        if ms:
            summary[name].update(p50_rerank_ms=statistics.median(ms),
                                 p95_rerank_ms=sorted(ms)[math.ceil(len(ms)*.95)-1])
        if summary[name]["anchor_hit_at_20"] != summary["nexus"]["anchor_hit_at_20"]:
            raise ValueError("reranking changed the candidate set")
    report={"status":"THREE_ARM_PILOT" if a.generic_model else "TWO_ARM_PILOT_GENERIC_NOT_RUN",
            "adoption":"NOT_APPROVED","source_commit":data["source_commit"],
            "cases_sha256":digest(CASE_FILE),"capture_sha256":digest(a.capture),
            "runtime_attestation":capture_data["runtime_attestation"],
            "candidate_counts":[len(q["candidates"]) for q in queries],
            "retrieval_ms":[q["retrieval_ms"] for q in queries],
            "case_ids":[c["id"] for c in cases],"model_sha256":identities,
            "parameters":{"threads":a.threads,"batch_size":a.batch_size,"max_length":a.max_length},
            "summary":summary,"arms":arms,
            "limitations":["same corpus as training; not independent",
                           "single designated anchor; not exhaustive relevance judgments",
                           "runtime root/index identity owner-attested; not remotely proven",
                           "one sequential warm pass; no concurrency or production safety test",
                           "tokenizer warning unresolved"]}
    publish(a.output,report)
    print(json.dumps(summary,indent=2))


def main():
    p=argparse.ArgumentParser(description=__doc__)
    sub=p.add_subparsers(dest="command",required=True)
    c=sub.add_parser("capture")
    c.add_argument("--repo",required=True)
    c.add_argument("--port",type=int,required=True)
    c.add_argument("--runtime-attestation",required=True,help="Owner confirms correct clean root, revision, current index and local embedding")
    c.add_argument("--timeout",type=float,default=60)
    c.add_argument("--output",required=True)
    r=sub.add_parser("compare")
    r.add_argument("--repo",required=True)
    r.add_argument("--capture",required=True)
    r.add_argument("--custom-model",required=True)
    r.add_argument("--generic-model")
    r.add_argument("--threads",type=int,default=16)
    r.add_argument("--batch-size",type=int,default=1)
    r.add_argument("--max-length",type=int,default=256)
    r.add_argument("--output",required=True)
    a=p.parse_args()
    try:
        a.output=str(new_output(a.output))
    except (OSError, ValueError) as exc:
        p.error(str(exc))
    data=load_cases()
    if a.command=="capture":
        if not 1<=a.port<=65535 or not 0<a.timeout<=300 or not a.runtime_attestation.strip():
            p.error("invalid capture limits or attestation")
        capture(a,data)
    else:
        compare(a,data)


if __name__=="__main__":
    main()
