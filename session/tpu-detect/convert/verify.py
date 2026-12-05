# TFLite (float32 / float16) vs the original ONNX on letterboxed 960x960 inputs: probability-map diffs
import numpy as np, onnxruntime as ort
from ai_edge_litert.interpreter import Interpreter
a = np.load("/out/calib.npy")                                   # (20,960,960,3) BGR 0..1
x = (a - np.array([0.485, 0.456, 0.406], np.float32)) / np.array([0.229, 0.224, 0.225], np.float32)
sess = ort.InferenceSession("/model/inference.onnx", providers=["CPUExecutionProvider"])
for name in ("det960_float32", "det960_float16"):
    it = Interpreter(model_path=f"/out/tf/{name}.tflite"); it.allocate_tensors()
    i, o = it.get_input_details()[0], it.get_output_details()[0]
    worst, agree = 0.0, []
    for k in range(len(x)):
        ref = sess.run(None, {"x": x[k].transpose(2, 0, 1)[None].astype(np.float32)})[0][0, 0]
        it.set_tensor(i["index"], x[k][None].astype(np.float32)); it.invoke()
        out = it.get_tensor(o["index"]).reshape(960, 960)
        worst = max(worst, float(np.abs(out - ref).max()))
        agree.append(float(((out > 0.3) == (ref > 0.3)).mean()))
    print(f"{name}: in {i['shape']} {i['dtype'].__name__}, out {o['shape']}; max |diff| {worst:.5f}; "
          f"text-mask agreement (p>0.3) min {min(agree):.5f} mean {np.mean(agree):.5f}")
