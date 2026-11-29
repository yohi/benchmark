"""P1 Stage B: local ONNX export, dynamic INT8, fixed-capture CPU comparison."""
import argparse
import importlib.metadata
import json
import math
import os
from pathlib import Path
import resource
import subprocess
import sys
import time

from local_paths import existing_directory, existing_file, model_directory, new_output
from real_search.benchmark import CASE_FILE, digest, first_rank, model_identity, publish, stable_order, verify_repo
from real_search.cpu_tune import BASELINE, MAX_PAYLOAD, choose, load_workload, run_worker, summarize, validate_result
from real_search.onnx_fold import fold_transposes, coverage, statistics

GRAPH = "model.onnx"
RECEIPT = "conversion.json"
MAX_LENGTH = 256
BACKENDS = ("ort_fp32", "ort_int8")
INPUTS = ("input_ids", "attention_mask")
OPSET = 18


def versions():
    names = ("torch", "transformers", "onnx", "onnxscript", "onnxruntime", "numpy")
    return {name: importlib.metadata.version(name) for name in names}


def disjoint_output(value, *inputs):
    out = new_output(value)
    for path in inputs:
        if out == path or path in out.parents or out in path.parents:
            raise ValueError("output must be separate from input directories")
    return out


def graph_identity(root):
    return {name: sha for name, sha in model_identity(root).items() if name != RECEIPT}


def validate_graph(root):
    """Check external tensor locations before opening any external weights."""
    import onnx
    path = existing_file(root / GRAPH)
    proto = onnx.load(str(path), load_external_data=False)

    def visit(message):
        if isinstance(message, onnx.TensorProto) and message.data_location == onnx.TensorProto.EXTERNAL:
            locations = [x.value for x in message.external_data if x.key == "location"]
            if len(locations) != 1:
                raise ValueError("invalid external tensor location")
            location = locations[0]
            if not location or Path(location).name != location or location in {".", ".."} or "\\" in location:
                raise ValueError("external tensor data must be in the graph directory")
            data = existing_file(root / location)
            if data.parent != root:
                raise ValueError("external tensor data escapes graph directory")
        for field, value in message.ListFields():
            if field.message_type is None:
                continue
            if field.is_repeated:
                for item in value:
                    visit(item)
            else:
                visit(value)

    visit(proto)
    # Path-based check, not in-memory serialization: BGE FP32 exceeds 2 GiB.
    onnx.checker.check_model(str(path))
    return proto


def read_conversion(root, source_id, backend):
    root = model_directory(root)
    receipt = json.loads(existing_file(root / RECEIPT).read_text(encoding="utf-8"))
    if (receipt.get("status") != "CONVERSION_COMPLETE_NOT_ADOPTED"
            or receipt.get("backend") != backend or receipt.get("source_sha256") != source_id
            or receipt.get("graph_sha256") != graph_identity(root)):
        raise ValueError("conversion identity mismatch")
    validate_graph(root)
    return receipt


def load_tokenizer(model):
    from transformers import AutoTokenizer
    return AutoTokenizer.from_pretrained(str(model), local_files_only=True, trust_remote_code=False)


def encode(tokenizer, query, texts, tensor_type):
    return tokenizer([query]*len(texts), texts, padding=True, truncation=True,
                     max_length=MAX_LENGTH, return_tensors=tensor_type,
                     return_token_type_ids=False)


def session_for(root, threads):
    import onnxruntime as ort
    options = ort.SessionOptions()
    options.intra_op_num_threads = threads
    options.inter_op_num_threads = 1
    options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
    options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    # Do not serialize an optimized >2 GiB graph.
    session = ort.InferenceSession(str(root / GRAPH), sess_options=options,
                                   providers=["CPUExecutionProvider"])
    if session.get_providers() != ["CPUExecutionProvider"]:
        raise ValueError("CPU provider required")
    if {x.name for x in session.get_inputs()} != set(INPUTS) or [x.name for x in session.get_outputs()] != ["logits"]:
        raise ValueError("unexpected ONNX input/output contract")
    return session


def checked_logits(values, count):
    import numpy as np
    if values.shape != (count, 1) or not np.isfinite(values).all():
        raise ValueError("invalid single-logit output")
    return values[:, 0].tolist()


def ort_logits(session, enc, count):
    return checked_logits(session.run(["logits"], {name: enc[name] for name in INPUTS})[0], count)


def smoke_inputs(tokenizer, tensor_type):
    # Synthetic, independent of the 30 benchmark queries. Exercise dynamic
    # sequence lengths and both single- and multi-candidate batches.
    for texts in (["short"], ["function find() { return value; }", "日本語の検索 " * 12],
                  ["code " * 400]):
        yield encode(tokenizer, "find a code implementation", texts, tensor_type), len(texts)


def export_fp32(model, output):
    import numpy as np
    import torch
    from transformers import AutoModelForSequenceClassification
    source_id = model_identity(model)
    out = disjoint_output(output, model)
    out.mkdir(parents=True, exist_ok=False)
    torch.set_num_threads(min(16, len(os.sched_getaffinity(0))))
    torch.set_num_interop_threads(1)
    tokenizer = load_tokenizer(model)
    net = AutoModelForSequenceClassification.from_pretrained(
        str(model), local_files_only=True, trust_remote_code=False, use_safetensors=True,
        attn_implementation="eager").float().eval()
    if net.config.num_labels != 1 or net.config.model_type != "xlm-roberta":
        raise ValueError("expected BGE XLM-R single-logit model")

    class Logits(torch.nn.Module):
        def __init__(self, wrapped):
            super().__init__()
            self.wrapped = wrapped

        def forward(self, input_ids, attention_mask):
            return self.wrapped(input_ids=input_ids, attention_mask=attention_mask).logits

    wrapper = Logits(net).eval()
    sample = encode(tokenizer, "find code", ["return x", "def longer_example(): return 123"], "pt")
    batch = torch.export.Dim("batch", min=1, max=20)
    seq = torch.export.Dim("sequence", min=2, max=MAX_LENGTH)
    print("[export] FP32 dynamic shapes; external weights", file=sys.stderr, flush=True)
    with torch.no_grad():
        torch.onnx.export(wrapper, tuple(sample[k] for k in INPUTS), str(out / GRAPH),
                          input_names=list(INPUTS), output_names=["logits"],
                          dynamo=True, dynamic_shapes=({0: batch, 1: seq}, {0: batch, 1: seq}),
                          opset_version=OPSET, external_data=True, optimize=False)
    validate_graph(out)
    session = session_for(out, min(16, len(os.sched_getaffinity(0))))
    max_diff = 0.0
    for enc, count in smoke_inputs(tokenizer, "pt"):
        with torch.inference_mode():
            expected = wrapper(*(enc[k] for k in INPUTS)).numpy()
        actual = session.run(["logits"], {k: enc[k].numpy() for k in INPUTS})[0]
        checked_logits(expected, count)
        checked_logits(actual, count)
        max_diff = max(max_diff, float(np.max(np.abs(expected-actual))))
        if not np.allclose(expected, actual, rtol=1e-3, atol=1e-3):
            raise ValueError("FP32 synthetic parity failed")
    if model_identity(model) != source_id:
        raise ValueError("source model changed")
    finish_conversion(out, "ort_fp32", source_id,
                      {"opset": OPSET, "exporter": "torch_dynamo", "external_data": True,
                       "synthetic_max_abs_logit_diff": max_diff, "synthetic_parity": True})


def finish_conversion(out, backend, source_id, settings):
    identity = graph_identity(out)
    receipt = {"status": "CONVERSION_COMPLETE_NOT_ADOPTED", "backend": backend,
               "source_sha256": source_id, "graph_sha256": identity, "versions": versions(),
               "settings": settings, "artifact_bytes": sum((out / p).stat().st_size for p in identity)}
    publish(out / RECEIPT, receipt)
    print(json.dumps({"backend": backend, "artifact_bytes": receipt["artifact_bytes"],
                      "settings": settings}, indent=2, allow_nan=False))


def fold_fp32(model, fp32, output):
    import numpy as np
    source_id = model_identity(model)
    prior = read_conversion(fp32, source_id, "ort_fp32")
    out = disjoint_output(output, model, fp32)
    out.mkdir(parents=True, exist_ok=False)
    proto = validate_graph(fp32)
    before = statistics(proto)
    print("[fold] materialize rank-2 constant Transpose weights", file=sys.stderr, flush=True)
    stats = fold_transposes(proto, fp32, out)
    validate_graph(out)
    tokenizer = load_tokenizer(model)
    threads = min(16, len(os.sched_getaffinity(0)))
    inputs = list(smoke_inputs(tokenizer, "np"))
    original = session_for(fp32, threads)
    expected = [original.run(["logits"], {k: enc[k] for k in INPUTS})[0] for enc, _ in inputs]
    del original
    folded = session_for(out, threads)
    max_diff = 0.0
    for (enc, n), want in zip(inputs, expected):
        got = folded.run(["logits"], {k: enc[k] for k in INPUTS})[0]
        checked_logits(want, n)
        checked_logits(got, n)
        max_diff = max(max_diff, float(np.max(np.abs(want-got))))
        if not np.allclose(want, got, rtol=1e-3, atol=1e-3):
            raise ValueError("folded FP32 synthetic parity failed")
    if model_identity(model) != source_id or graph_identity(fp32) != prior["graph_sha256"]:
        raise ValueError("folding input changed")
    finish_conversion(out, "ort_fp32", source_id,
                      {"method": "constant_transpose_folding", "original_fp32_graph_sha256": prior["graph_sha256"],
                       "synthetic_parity": True, "synthetic_max_abs_logit_diff": max_diff,
                       "original_statistics": before, **stats})


def quantize_int8(model, fp32, output):
    from onnxruntime.quantization import quantize_dynamic, QuantType
    source_id = model_identity(model)
    fp32_receipt = read_conversion(fp32, source_id, "ort_fp32")
    out = disjoint_output(output, model, fp32)
    out.mkdir(parents=True, exist_ok=False)
    print("[quantize] dynamic U8/S8 constant-weight MatMul/Gemm; external data", file=sys.stderr, flush=True)
    # No pre-optimized graph serialization (known >2 GiB limitation).
    quantize_dynamic(str(fp32 / GRAPH), str(out / GRAPH), per_channel=True,
                     weight_type=QuantType.QInt8, op_types_to_quantize=["MatMul", "Gemm"],
                     use_external_data_format=True, extra_options={"MatMulConstBOnly": True})
    proto = validate_graph(out)
    count = sum(n.op_type in {"MatMulInteger", "QLinearMatMul", "DynamicQuantizeMatMul"}
                for n in proto.graph.node)
    if not count:
        raise ValueError("no quantized matrix multiplication found")
    coverage_report = None
    if fp32_receipt["settings"].get("method") == "constant_transpose_folding":
        coverage_report = coverage(validate_graph(fp32), proto)
        print(json.dumps({"coverage": coverage_report}, indent=2), file=sys.stderr, flush=True)
        if not coverage_report["complete"]:
            raise ValueError("constant matrix INT8 coverage gate failed")
    tokenizer = load_tokenizer(model)
    session = session_for(out, min(16, len(os.sched_getaffinity(0))))
    for enc, n in smoke_inputs(tokenizer, "np"):
        ort_logits(session, enc, n)
    if model_identity(model) != source_id or graph_identity(fp32) != fp32_receipt["graph_sha256"]:
        raise ValueError("conversion input changed")
    finish_conversion(out, "ort_int8", source_id,
                      {"quantization": "dynamic_U8S8_per_channel", "ops": ["MatMul", "Gemm"],
                       "constant_weight_only": True, "quantized_matmul_nodes": count,
                       "fp32_graph_sha256": fp32_receipt["graph_sha256"],
                       "synthetic_finite_shape_check": True, "coverage": coverage_report})


def run_ort_worker(payload):
    import onnxruntime as ort
    model = model_directory(payload["model"])
    root = model_directory(payload["graph"])
    threads, batch = payload["threads"], payload["batch_size"]
    if type(threads) is not int or not 1 <= threads <= len(os.sched_getaffinity(0)):
        raise ValueError("invalid threads")
    if type(batch) is not int or not 1 <= batch <= 20:
        raise ValueError("invalid batch")
    work = payload["work"]
    if len(work) != 30 or any(len(w["candidates"]) != 20 for w in work):
        raise ValueError("invalid workload")
    tokenizer = load_tokenizer(model)
    session = session_for(root, threads)

    def infer(item):
        values = []
        candidates = item["candidates"]
        for i in range(0, len(candidates), batch):
            texts = [c["content"] for c in candidates[i:i+batch]]
            enc = encode(tokenizer, item["case"]["query"], texts, "np")
            values.extend(ort_logits(session, enc, len(texts)))
        return stable_order(candidates, values)

    infer(work[0])
    ranks, times = [], []
    cpu_start, start = time.process_time(), time.perf_counter()
    for item in work:
        before = time.perf_counter()
        ranked = infer(item)
        times.append((time.perf_counter()-before)*1000)
        ranks.append(first_rank(ranked, item["case"]))
    elapsed = time.perf_counter()-start
    return {"threads": threads, "batch_size": batch,
            "actual_threads": session.get_session_options().intra_op_num_threads,
            "ranks": ranks, "latency_ms": times, "summary": summarize(ranks, times),
            "peak_rss_bytes": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss*1024,
            "process_cpu_percent": (time.process_time()-cpu_start)*100/elapsed,
            "onnxruntime": ort.__version__}


def parse_ort_configs(value):
    available = len(os.sched_getaffinity(0))
    result = []
    for item in value.split(","):
        parts = item.split(":")
        if len(parts) != 2:
            raise ValueError("use threads:batch")
        t, b = map(int, parts)
        if not 1 <= t <= available or not 1 <= b <= 20:
            raise ValueError("invalid ORT configuration")
        result.append((t, b))
    result = list(dict.fromkeys(result))
    if not 1 <= len(result) <= 4:
        raise ValueError("one to four ORT configurations required")
    return result


def prior_baseline(path, identity, capture_hash, revision, work):
    data = json.loads(existing_file(path).read_text(encoding="utf-8"))
    if (data.get("source_commit") != revision or data.get("capture_sha256") != capture_hash
            or data.get("cases_sha256") != digest(CASE_FILE) or data.get("model_sha256") != identity
            or data.get("max_length") != MAX_LENGTH or data.get("target_met") is not False):
        raise ValueError("Stage A identity or stop decision mismatch")
    return validate_result(data["baseline"], *BASELINE, work)


def execute_arm(backend, graph, model, work, threads, batch, timeout):
    print(f"[START] {backend} {threads}:{batch}", file=sys.stderr, flush=True)
    payload = json.dumps({"backend": backend, "graph": str(graph) if graph else None,
                          "model": str(model), "work": work, "threads": threads, "batch_size": batch},
                         ensure_ascii=False, allow_nan=False)
    if len(payload.encode("utf-8")) > MAX_PAYLOAD:
        raise ValueError("worker payload too large")
    env = dict(os.environ, OMP_NUM_THREADS=str(threads), MKL_NUM_THREADS=str(threads),
               TOKENIZERS_PARALLELISM="false", HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1")
    proc = subprocess.run([sys.executable, "-m", "real_search.onnx_tune", "--internal-worker"],
                          input=payload, text=True, encoding="utf-8", capture_output=True, env=env,
                          timeout=timeout, check=True, shell=False, cwd=Path(__file__).resolve().parents[1])
    result = validate_result(json.loads(proc.stdout), threads, batch, work)
    result["backend"] = backend
    print(f"[DONE] {backend} {threads}:{batch} p95={result['summary']['p95_ms']:.1f}ms "
          f"MRR={result['summary']['mrr']:.6f}", file=sys.stderr, flush=True)
    return result


def compare(args):
    root = existing_directory(args.repo)
    model = model_directory(args.model)
    fp32, int8 = model_directory(args.fp32), model_directory(args.int8)
    output = disjoint_output(args.output, model, fp32, int8)
    capture, stage_a = existing_file(args.capture), existing_file(args.stage_a)
    capture_hash, stage_a_hash = digest(capture), digest(stage_a)
    source_id = model_identity(model)
    receipts = {"ort_fp32": read_conversion(fp32, source_id, "ort_fp32"),
                "ort_int8": read_conversion(int8, source_id, "ort_int8")}
    if receipts["ort_int8"]["settings"]["fp32_graph_sha256"] != receipts["ort_fp32"]["graph_sha256"]:
        raise ValueError("INT8 was not derived from selected FP32")
    revision, work = load_workload(root, capture)
    prior = prior_baseline(stage_a, source_id, capture_hash, revision, work)
    configs = parse_ort_configs(args.configs)
    if len(os.sched_getaffinity(0)) < BASELINE[0]:
        raise ValueError("baseline requires 16 available CPUs")
    arms = [("pytorch", None, *BASELINE)]
    for backend, graph in (("ort_fp32", fp32), ("ort_int8", int8)):
        arms.extend((backend, graph, t, b) for t, b in configs)
    results, failures = [], []
    for backend, graph, t, b in arms:
        try:
            result = execute_arm(backend, graph, model, work, t, b, args.timeout)
            results.append(result)
            if backend == "pytorch" and result["ranks"] != prior["ranks"]:
                print("[STOP] fresh PyTorch ranks differ from Stage A", file=sys.stderr, flush=True)
                break
        except (subprocess.SubprocessError, ValueError, TypeError, KeyError) as exc:
            failures.append({"backend": backend, "threads": t, "batch_size": b, "error": type(exc).__name__})
            print(f"[FAILED] {backend} {t}:{b} {type(exc).__name__}", file=sys.stderr, flush=True)
            if backend == "pytorch":
                break
    verify_repo(root, revision)
    if (digest(capture) != capture_hash or digest(stage_a) != stage_a_hash
            or model_identity(model) != source_id
            or read_conversion(fp32, source_id, "ort_fp32") != receipts["ort_fp32"]
            or read_conversion(int8, source_id, "ort_int8") != receipts["ort_int8"]):
        raise ValueError("input identity changed during comparison")
    baseline = next((r for r in results if r["backend"] == "pytorch"), None)
    baseline_match = bool(baseline and baseline["ranks"] == prior["ranks"])
    selected = choose(results, baseline) if baseline_match else None
    complete = len(results) == len(arms) and not failures and baseline_match
    report = {"status": "COMPARED_NOT_ADOPTED" if complete else "INCOMPLETE_NOT_ADOPTED",
              "source_commit": revision, "cases_sha256": digest(CASE_FILE),
              "capture_sha256": capture_hash, "stage_a_sha256": stage_a_hash,
              "source_model_sha256": source_id, "conversion_receipts": receipts,
              "max_length": MAX_LENGTH, "prior_baseline": prior, "baseline": baseline,
              "baseline_ranks_match_stage_a": baseline_match, "results": results, "failures": failures,
              "recommended": selected if complete else None,
              "target_p95_ms": 500, "target_met": bool(complete and selected and selected["summary"]["p95_ms"] <= 500),
              "versions": versions(), "cpu_affinity": sorted(os.sched_getaffinity(0)),
              "limitations": ["known 30-query pilot, not independent evaluation",
                              "single sequential pass, full-query warmup; no concurrency or retrieval latency",
                              "dynamic INT8 quantizes selected matrix multiplications, not all tensors"]}
    publish(output, report)
    print(json.dumps({k: report[k] for k in ("status", "target_met", "failures")}, indent=2))
    return 0 if complete else 2


def main():
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    os.environ["TOKENIZERS_PARALLELISM"] = "false"
    if sys.platform != "linux":
        raise SystemExit("Linux only")
    if sys.argv[1:] == ["--internal-worker"]:
        raw = sys.stdin.read(MAX_PAYLOAD+1)
        if len(raw.encode("utf-8")) > MAX_PAYLOAD:
            raise ValueError("worker payload too large")
        payload = json.loads(raw)
        if payload["backend"] == "pytorch":
            result = run_worker(payload)
        elif payload["backend"] in BACKENDS:
            result = run_ort_worker(payload)
        else:
            raise ValueError("unknown backend")
        print(json.dumps(result, allow_nan=False))
        return
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("export", "fold", "quantize", "compare"):
        p = sub.add_parser(name)
        p.add_argument("--model", required=True)
        p.add_argument("--output", required=True)
        if name != "export":
            p.add_argument("--fp32", required=True)
        if name == "compare":
            for flag in ("repo", "capture", "stage-a", "int8"):
                p.add_argument("--"+flag, required=True)
            p.add_argument("--configs", default="16:1,16:4")
            p.add_argument("--timeout", type=int, default=300)
    args = parser.parse_args()
    model = model_directory(args.model)
    if args.command == "export":
        export_fp32(model, args.output)
    elif args.command == "fold":
        fold_fp32(model, model_directory(args.fp32), args.output)
    elif args.command == "quantize":
        quantize_int8(model, model_directory(args.fp32), args.output)
    else:
        if not 1 <= args.timeout <= 900:
            parser.error("invalid timeout")
        raise SystemExit(compare(args))


if __name__ == "__main__":
    main()
