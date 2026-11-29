import importlib.util
from pathlib import Path
import tempfile
import unittest

from real_search.onnx_fold import analyze, fold_transposes, coverage

HAS_ONNX = importlib.util.find_spec("onnx") is not None and importlib.util.find_spec("onnxruntime") is not None


@unittest.skipUnless(HAS_ONNX, "optional ONNX smoke dependencies")
class FoldTests(unittest.TestCase):
    def model(self):
        import numpy as np
        import onnx
        from onnx import helper, numpy_helper, TensorProto
        # A real constant transpose and an activation transpose: only the first
        # is eligible. Direct Gemm exercises ORT's Gemm-to-MatMul conversion.
        nodes = [
            helper.make_node("Transpose", ["w"], ["wt"], perm=[1,0], name="constant_t"),
            helper.make_node("MatMul", ["x","wt"], ["linear"], name="linear"),
            helper.make_node("Transpose", ["x"], ["xt"], perm=[1,0], name="dynamic_t"),
            helper.make_node("MatMul", ["x","xt"], ["attention"], name="attention"),
            helper.make_node("Gemm", ["linear","w2","bias"], ["y"], transB=1, name="head"),
        ]
        graph=helper.make_graph(nodes,"fixture",
            [helper.make_tensor_value_info("x",TensorProto.FLOAT,[2,3])],
            [helper.make_tensor_value_info("y",TensorProto.FLOAT,[2,2]),
             helper.make_tensor_value_info("attention",TensorProto.FLOAT,[2,2])],
            [numpy_helper.from_array(np.arange(12,dtype=np.float32).reshape(4,3)/12,name="w"),
             numpy_helper.from_array(np.arange(8,dtype=np.float32).reshape(2,4)/8,name="w2"),
             numpy_helper.from_array(np.zeros(2,dtype=np.float32),name="bias")])
        return helper.make_model(graph,opset_imports=[helper.make_opsetid("",18)],ir_version=9)

    def test_fold_quantize_and_coverage(self):
        import numpy as np
        import onnx
        import onnxruntime as ort
        from onnxruntime.quantization import quantize_dynamic, QuantType
        with tempfile.TemporaryDirectory() as temp:
            src, dst, quant = [Path(temp)/p for p in ("src","dst","quant")]
            for p in (src,dst,quant): p.mkdir()
            onnx.save_model(self.model(),str(src/"model.onnx"),save_as_external_data=True,
                            all_tensors_to_one_file=True,location="weights.data",size_threshold=0)
            proto=onnx.load(str(src/"model.onnx"),load_external_data=False)
            targets, folds, dynamic, unsupported=analyze(proto)
            self.assertEqual(set(targets),{"linear","y"})
            self.assertEqual(folds,{"wt":"w"})
            self.assertEqual(dynamic,["attention"])
            self.assertEqual(unsupported,[])
            stats=fold_transposes(proto,src,dst)
            self.assertEqual(stats["folded_transposes"],1)
            onnx.checker.check_model(str(dst/"model.onnx"))
            x=np.arange(6,dtype=np.float32).reshape(2,3)
            a=ort.InferenceSession(str(src/"model.onnx"),providers=["CPUExecutionProvider"])
            b=ort.InferenceSession(str(dst/"model.onnx"),providers=["CPUExecutionProvider"])
            for want,got in zip(a.run(None,{"x":x}),b.run(None,{"x":x})):
                np.testing.assert_allclose(want,got,rtol=1e-6,atol=1e-6)
            quantize_dynamic(str(dst/"model.onnx"),str(quant/"model.onnx"),per_channel=True,
                             weight_type=QuantType.QInt8,op_types_to_quantize=["MatMul","Gemm"],
                             use_external_data_format=True,extra_options={"MatMulConstBOnly":True})
            q=onnx.load(str(quant/"model.onnx"),load_external_data=False)
            report=coverage(proto,q)
            self.assertTrue(report["complete"],report)
            self.assertEqual(report["matched_nodes"],2)
            self.assertFalse(coverage(proto,proto)["complete"])
            c=ort.InferenceSession(str(quant/"model.onnx"),providers=["CPUExecutionProvider"])
            self.assertTrue(all(np.isfinite(v).all() for v in c.run(None,{"x":x})))
