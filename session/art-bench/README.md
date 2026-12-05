# art-bench: measuring how well Claude reads writing in artworks

The scripts behind the study in lineage-rango-android-native-nix `docs/art-feed-claude.md`.
Run them on a computer (aarch64 or x86-64) with Python 3.11+.

- **`read-eval.py`:** reading accuracy per image-preparation variant.
  - Ground truth: the Cleveland Museum of Art's Open Access transcriptions (CC0 images).
  - Claude is asked exactly as art-ask asks (it imports `../art-ask/art-ask.py`), through
    the Claude Agent SDK on your own Claude Code login. **Every request counts against your
    plan:** 40 works × 4 variants is ~160 requests, enough to hit a 5-hour limit. Use
    `--limit` and `--jobs 1`.
  - `collect` downloads 40 works with CJK inscriptions, `run --variants A,B,C,D` runs the
    variants (resumable), and `report` prints character-weighted recall, tokens and seconds.
  - Variants: A = 1,568 px q85, B = 2,576 px / 4,784 tokens q92, C = overview + 6 detector
    crops, D = overview + crops up to 12,000 tokens (what art-ask does).
- **`det-eval.py`:** the PP-OCRv5 mobile detector with ONNX Runtime on the CPU.
  - It produces boxes, region statistics and contact sheets.
  - C and D use it in place of the phone's TPU, so the same model runs on both.
  - Model: `PaddlePaddle/PP-OCRv5_mobile_det_onnx` → `~/.cache/ppocr/det-onnx/inference.onnx`.
  - Its `run` / `sheet` use the image set `writing-eval.py collect` + `controls` builds
    (works with writing, without, East Asian without, Latin writing).

Python packages: `claude-agent-sdk`, `pillow`, and for C, D and `det-eval` also
`onnxruntime`, `numpy`, `opencv-python` (or nixpkgs' `opencv4`) and `pyclipper`.

- **`rec-eval.py`:** stage 3. Can PP-OCRv5's mobile recogniser read this on its own? It
  runs the detector, perspective crops, the recogniser and CTC decoding on the CPU, with no
  Claude requests. Result: 9.0 % of the characters, so there's no on-device draft. Model:
  `PaddlePaddle/PP-OCRv5_mobile_rec_onnx` → `~/.cache/ppocr/rec-onnx/`.
- **`writing-eval.py`:** stage 1, the rejected "writing detected" badge from EmbeddingGemma
  embeddings.
  - `collect`, `controls` and `tiles` prepare the images on the computer.
  - `run` and `tiles` embed on the phone over adb. They need a shell-user folder
    (`TPU_EMBED_DIR`, default `/data/local/tmp/tpu2`) with `tpu-embed`, the EmbeddingGemma 2
    Tensor G5 model as `m.litertlm` and its libraries. That embedding runner isn't part of
    this repo.
