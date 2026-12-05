# NOTICE

`ppocrv5-mobile-det-960-fp16.tflite` is a converted form of PaddlePaddle's PP-OCRv5 mobile text
detection model (`PaddlePaddle/PP-OCRv5_mobile_det_onnx` on Hugging Face, `inference.onnx`,
sha256 `a431985659dc921974177a95adcfbb90fd9e51989a5e04d70d0b75f597b6e61d`), licensed under the
Apache License 2.0 by the PaddlePaddle Authors. Changes: the input fixed to 1×3×960×960 and the
graph simplified (`convert/static.py`, onnxsim), converted to TFLite (NHWC) with float16 weights
by onnx2tf 1.28.8 (`convert/README.md`). sha256 of the result:
`3cd7e84b5ed3b49de24d7acb0be0164eb22ccb517f1e6119bd64bcac5a93792a`.

`tpu-detect.c` uses LiteRT's C API (Apache-2.0, Google LLC); the runtime libraries
(libLiteRt.so, libLiteRtDispatch_GoogleTensor.so, libLiteRtCompilerPlugin_google_tensor.so) are
downloaded at build time from Google's Maven repository (Apache-2.0) and not part of this repo.
