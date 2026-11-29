"""Stage B-3: fold only rank-2 FLOAT initializer transposes feeding MatMul B."""
from collections import Counter
import json
import math
from pathlib import Path
import shutil

from local_paths import existing_file

INTEGER_OPS = {"MatMulInteger": 1, "QLinearMatMul": 3, "DynamicQuantizeMatMul": 1}


def analyze(proto):
    import onnx
    graph = proto.graph
    if graph.sparse_initializer or any(
        a.type in (onnx.AttributeProto.GRAPH, onnx.AttributeProto.GRAPHS)
        for n in graph.node for a in n.attribute
    ):
        raise ValueError("nested/sparse graphs outside folding contract")
    init = {t.name: t for t in graph.initializer}
    inputs = {x.name for x in graph.input}
    producers = {v: n for n in graph.node for v in n.output if v}
    targets, folds, dynamic, unsupported = {}, {}, [], []
    for n in graph.node:
        if n.op_type not in ("MatMul", "Gemm") or n.domain not in ("", "ai.onnx"):
            continue
        if len(n.input) < 2 or len(n.output) != 1 or not n.output[0]:
            raise ValueError("unexpected matrix node")
        b, output = n.input[1], n.output[0]
        if b in init and b not in inputs:
            weight = init[b]
            if weight.data_type != onnx.TensorProto.FLOAT or len(weight.dims) != 2:
                unsupported.append(output)
                continue
            dims = list(weight.dims)
            if n.op_type == "Gemm" and any(a.name == "transB" and a.i == 1 for a in n.attribute):
                dims.reverse()
            targets[output] = {"shape": dims, "inputs": list(n.input), "kind": "direct"}
            continue
        p = producers.get(b)
        if p is not None and p.op_type == "Transpose" and p.domain in ("", "ai.onnx") and len(p.input) == 1 and len(p.output) == 1:
            weight = init.get(p.input[0])
            if weight is not None and weight.name not in inputs:
                perm = [list(a.ints) for a in p.attribute if a.name == "perm"]
                if (n.op_type == "MatMul" and weight.data_type == onnx.TensorProto.FLOAT
                        and len(weight.dims) == 2 and (not perm or perm == [[1, 0]])
                        and all(a.name == "perm" for a in p.attribute)):
                    folds[b] = weight.name
                    targets[output] = {"shape": list(reversed(weight.dims)),
                                       "inputs": list(n.input), "kind": "transpose"}
                else:
                    unsupported.append(output)
                continue
        dynamic.append(output)
    return targets, folds, dynamic, unsupported


def statistics(proto):
    import onnx
    counts = Counter()
    for t in proto.graph.initializer:
        counts[onnx.TensorProto.DataType.Name(t.data_type)] += math.prod(t.dims)
    return {"initializer_elements": dict(counts),
            "operators": dict(Counter(n.op_type for n in proto.graph.node))}


def external_locations(proto):
    import onnx
    locations = set()
    def walk(msg):
        if isinstance(msg, onnx.TensorProto) and msg.data_location == onnx.TensorProto.EXTERNAL:
            values = [x.value for x in msg.external_data if x.key == "location"]
            if len(values) != 1 or Path(values[0]).name != values[0] or values[0] in ("", ".", "..") or "\\" in values[0]:
                raise ValueError("invalid external data location")
            locations.add(values[0])
        for field, value in msg.ListFields():
            if field.message_type is not None:
                if field.is_repeated:
                    for child in value:
                        walk(child)
                else:
                    walk(value)
    walk(proto)
    return locations


def fold_transposes(proto, source, output):
    """Copy original sidecars; write new weights one at a time, no >2GiB protobuf."""
    import onnx
    import numpy as np
    from onnx import numpy_helper
    from onnx.external_data_helper import set_external_data
    targets, folds, dynamic, unsupported = analyze(proto)
    if unsupported or not folds:
        raise ValueError("unsupported constant matrix weights or no foldable weights")
    graph = proto.graph
    init = {t.name: t for t in graph.initializer}
    name = "folded-weights.data"
    locations = external_locations(proto)
    if name in locations or "model.onnx" in locations or "conversion.json" in locations:
        raise ValueError("external data filename collision")
    for location in sorted(locations):
        # The caller has verified the original graph and local model directory.
        with existing_file(source / location).open("rb") as src, (output / location).open("xb") as dst:
            shutil.copyfileobj(src, dst, length=8*1024**2)
    # Use each transpose output as the initializer name; all consumers observe
    # exactly the same value. Keep original weights if referenced elsewhere.
    new = []
    with (output / name).open("xb") as stream:
        for dest, origin in sorted(folds.items()):
            original = onnx.TensorProto()
            original.CopyFrom(init[origin])
            array = np.ascontiguousarray(numpy_helper.to_array(original, base_dir=str(source)).T, dtype="<f4")
            tensor = numpy_helper.from_array(array, name=dest)
            offset = stream.tell()
            stream.write(tensor.raw_data)
            set_external_data(tensor, name, offset=offset, length=len(tensor.raw_data))
            tensor.ClearField("raw_data")
            new.append(tensor)
    nodes = [n for n in graph.node if not (n.op_type == "Transpose" and len(n.output) == 1 and n.output[0] in folds)]
    used = {v for n in nodes for v in n.input} | {v.name for v in graph.output} | {v.name for v in graph.input}
    removed = set(folds.values()) - used
    kept = [t for t in graph.initializer if t.name not in removed]
    # Repeated message containers copy their members on extend.
    del graph.node[:]
    graph.node.extend(nodes)
    del graph.initializer[:]
    graph.initializer.extend(kept + new)
    after, pending, after_dynamic, after_unsupported = analyze(proto)
    if pending or after_unsupported or set(after) != set(targets) or set(after_dynamic) != set(dynamic):
        raise ValueError("folded graph changed target or dynamic matrix set")
    for key in targets:
        if after[key]["shape"] != targets[key]["shape"] or after[key]["kind"] != "direct":
            raise ValueError("folded weight contract mismatch")
    # All external tensor payloads remain out of the protobuf.
    with (output / "model.onnx").open("xb") as stream:
        stream.write(proto.SerializeToString())
    return {"folded_transposes": len(folds), "constant_matrix_targets": len(targets),
            "dynamic_matrix_nodes": len(dynamic), "removed_initializers": len(removed),
            "before_targets": targets, "folded_statistics": statistics(proto)}


def coverage(before, after):
    """Match each original constant-weight output to a unique INT8 matmul."""
    import onnx
    targets, pending, dynamic, unsupported = analyze(before)
    if pending or unsupported or not targets:
        raise ValueError("quantization input contains unsupported constant matrix weights")
    graph = after.graph
    init = {t.name: t for t in graph.initializer}
    producers = {v: n for n in graph.node for v in n.output if v}
    allowed = {"Add", "Mul", "Cast", "Identity", "Div", "Reshape", "Squeeze", "Unsqueeze", "Transpose"}
    matches, missing = {}, []
    for output, spec in targets.items():
        stop = set(spec["inputs"]) | set(init)
        visited, stack, found = set(), [output], set()
        while stack:
            value = stack.pop()
            if value in stop or value in visited:
                continue
            visited.add(value)
            node = producers.get(value)
            if node is None:
                continue
            if node.op_type in INTEGER_OPS:
                i = INTEGER_OPS[node.op_type]
                weight = init.get(node.input[i]) if len(node.input) > i else None
                if (weight is not None and weight.data_type == onnx.TensorProto.INT8
                        and list(weight.dims) == spec["shape"]):
                    found.add(node.output[0])
            elif node.op_type in allowed:
                stack.extend(node.input)
        if len(found) == 1:
            matches[output] = next(iter(found))
        else:
            missing.append(output)
    matched = len(set(matches.values()))
    # Dynamic attention matrix nodes must remain floating point and keep their
    # original outputs, not be included in the coverage denominator.
    remaining = {n.output[0] for n in graph.node if n.op_type in ("MatMul", "Gemm") and len(n.output) == 1}
    dynamic_preserved = set(dynamic) <= remaining
    int8_elements = sum(math.prod(t.dims) for t in graph.initializer if t.data_type == onnx.TensorProto.INT8)
    float_elements = sum(math.prod(t.dims) for t in graph.initializer if t.data_type == onnx.TensorProto.FLOAT)
    return {"target_nodes": len(targets), "matched_nodes": matched,
            "coverage": matched / len(targets), "missing_outputs": missing,
            "dynamic_matrix_nodes": len(dynamic), "dynamic_preserved": dynamic_preserved,
            "int8_initializer_elements": int8_elements, "float_initializer_elements": float_elements,
            "complete": not missing and matched == len(targets) and dynamic_preserved}
