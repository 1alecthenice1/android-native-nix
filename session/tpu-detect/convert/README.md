# PP-OCRv5 mobile text detector → TFLite for the Tensor G5 (2026-12-05)

Source: `PaddlePaddle/PP-OCRv5_mobile_det_onnx` (Apache-2.0), `inference.onnx` sha256
`a431985659dc921974177a95adcfbb90fd9e51989a5e04d70d0b75f597b6e61d`.

Converted in a rootless Docker container (`python:3.11-slim`, aarch64) with onnx2tf 1.28.8,
TensorFlow 2.19.1, onnx 1.17, onnxsim, onnxruntime, ai-edge-litert. The folders are mounted
as `/model` (read-only) and `/out`.

1. **`static.py`:** the Paddle export's intermediate shapes clash once the input is fixed
   (ORT "Shape mismatch … {1,96,1,1} != {1,96,2,2}"). The script drops them, fixes x to
   1×3×960×960 and runs onnxsim → `det960.onnx`, 249 nodes.
2. **onnx2tf offline:** onnx2tf downloads sample images; offline, put
   `calibration_image_sample_data_20x128x128x3_float32.npy` (our art images, 0–1) in its
   working directory.
   `onnx2tf -i /out/det960.onnx -o /out/tf -n -cind x /out/calib.npy "[[[[0.485,0.456,0.406]]]]" "[[[[0.229,0.224,0.225]]]]"`
   (calib.npy = 20 letterboxed 960×960 art images, BGR 0–1) →
   `det960_float32.tflite` (4.75 MB) and `det960_float16.tflite` (2.4 MB). NHWC in, 1×960×960×1 out.
3. **`verify.py`:** TFLite vs the original ONNX on the 20 images. float32: max |diff| 0.00094,
   text mask (p > 0.3) identical. float16 weights: max 0.34, mask 99.99 %.

On the phone, `../tpu-detect.c` (LiteRT 2.4.0 CompiledModel C API) is the runner; results are in
lineage-rango-android-native-nix `docs/art-feed-claude.md`.
