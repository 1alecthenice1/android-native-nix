# make PP-OCRv5 det static at 1x3x960x960: drop exported intermediate shapes, fix the input, simplify
import onnx, onnxsim
m = onnx.load("/model/inference.onnx")
del m.graph.value_info[:]
for o in m.graph.output:
    o.type.tensor_type.shape.ClearField("dim")   # rank unknown → recomputed
d = m.graph.input[0].type.tensor_type.shape.dim
for i, v in enumerate([1, 3, 960, 960]):
    d[i].ClearField("dim_param"); d[i].dim_value = v
m, ok = onnxsim.simplify(m, overwrite_input_shapes={"x": [1, 3, 960, 960]})
assert ok
onnx.save(m, "/out/det960.onnx")
print("output shape:", [x.dim_value for x in m.graph.output[0].type.tensor_type.shape.dim], "nodes:", len(m.graph.node))
