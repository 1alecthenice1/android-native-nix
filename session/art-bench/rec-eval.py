"""rec-eval: can PP-OCRv5 mobile's recogniser read the writing in artworks on its own?

Stage 3 gate of the art feed study (lineage-rango-android-native-nix docs/art-feed-claude.md):
an on-device draft shown while Claude works (and maybe handed to Claude as a hint) is only
worth building if the recogniser reads this content. Runs on a computer's CPU with ONNX
Runtime — no Claude requests.

Pipeline as PaddleOCR's: the detector (det-eval.py) on the image at long edge 960 → each box
cropped from the full-resolution image with a perspective warp → crops at least 1.5x taller
than wide rotated 90° (vertical text) → recogniser at height 48 (width by aspect, max 3200)
→ greedy CTC decoding with the model's dictionary (inference.yml). Text order: columns right
to left (vertical boxes), else rows top to bottom.

Scored like read-eval.py: character-weighted recall of the museum transcription's CJK
characters (LCS) over the 40 Cleveland works (~/.cache/read-eval).

  python rec-eval.py           → table + per-work lines, writes ~/.cache/read-eval/rec-results.json
Model: PaddlePaddle/PP-OCRv5_mobile_rec_onnx (Apache-2.0) in ~/.cache/ppocr/rec-onnx.
"""
import importlib.util
import json
import os
import re

import cv2
import numpy as np
import onnxruntime as ort

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.expanduser("~/.cache/read-eval")
REC = os.path.expanduser("~/.cache/ppocr/rec-onnx")


def load(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), os.path.join(HERE, name + ".py"))
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m); return m


def dictionary():
    """character_dict from inference.yml (one '  - X' line per entry after the key)"""
    chars, on = [], False
    for line in open(os.path.join(REC, "inference.yml"), encoding="utf-8"):
        if line.strip() == "character_dict:":
            on = True; continue
        if on:
            if not line.startswith("  - ") and not line.startswith("  -\n"):
                break
            chars.append(line[4:].rstrip("\n") if len(line) > 4 else " ")
    return chars


def crop_quad(img, q):
    q = np.array(q, np.float32)
    # order: top-left, top-right, bottom-right, bottom-left
    s, d = q.sum(1), np.diff(q, axis=1).ravel()
    q = np.array([q[np.argmin(s)], q[np.argmin(d)], q[np.argmax(s)], q[np.argmax(d)]], np.float32)
    w = int(max(np.linalg.norm(q[0] - q[1]), np.linalg.norm(q[2] - q[3])))
    h = int(max(np.linalg.norm(q[0] - q[3]), np.linalg.norm(q[1] - q[2])))
    if w < 2 or h < 2:
        return None
    M = cv2.getPerspectiveTransform(q, np.array([[0, 0], [w, 0], [w, h], [0, h]], np.float32))
    c = cv2.warpPerspective(img, M, (w, h), borderMode=cv2.BORDER_REPLICATE)
    if h >= 1.5 * w:
        c = np.rot90(c)                      # PaddleOCR: tall crop → rotate 90° counter-clockwise
    return c


def recognise(sess, chars, crop):
    h, w = crop.shape[:2]
    W = min(3200, max(16, int(round(48 * w / h))))
    x = cv2.resize(crop, (W, 48)).astype(np.float32) / 255.0
    x = ((x - 0.5) / 0.5).transpose(2, 0, 1)[None]
    p = sess.run(None, {"x": x})[0][0]       # T x C
    idx = p.argmax(1)
    out, prev = [], -1
    for i in idx:
        if i != prev and i != 0 and i - 1 < len(chars):
            out.append(chars[i - 1])
        prev = i
    return "".join(out)


def main():
    det, rev = load("det-eval"), load("read-eval")
    dsess = ort.InferenceSession(det.MODEL, providers=["CPUExecutionProvider"])
    rsess = ort.InferenceSession(os.path.join(REC, "inference.onnx"), providers=["CPUExecutionProvider"])
    chars = dictionary()
    works = json.load(open(os.path.join(CACHE, "works.json")))
    res, tot, hit, tot_l, hit_l = {}, 0, 0, 0, 0
    for w in works:
        path = os.path.join(CACHE, "img", f"{w['id']}.jpg")
        img = cv2.imread(path)
        H, W = img.shape[:2]
        x, ratio = det.preprocess(img)
        prob = dsess.run(None, {"x": x})[0][0, 0]
        boxes = det.boxes_from(prob, ratio)
        items = []
        for q, _ in boxes:
            c = crop_quad(img, q)
            if c is None:
                continue
            cx, cy = q[:, 0].mean(), q[:, 1].mean()
            vertical = (q[:, 1].max() - q[:, 1].min()) >= 1.5 * (q[:, 0].max() - q[:, 0].min())
            items.append((vertical, cx, cy, recognise(rsess, chars, c)))
        # columns right to left first, then rows top to bottom
        items.sort(key=lambda t: (0, -t[1], t[2]) if t[0] else (1, t[2], t[1]))
        text = "".join(t[3] for t in items)
        truth, pred = w["truth"], rev.cjk(text)
        k = rev.lcs(truth, pred)
        res[w["id"]] = {"text": text, "recall": k / len(truth), "boxes": len(boxes)}
        tot += len(truth); hit += k
        if len(truth) >= 20:
            tot_l += len(truth); hit_l += k
        print(f"{w['id']}  {k / len(truth):.2f}  truth {truth[:16]}  read {pred[:24]}")
    json.dump(res, open(os.path.join(CACHE, "rec-results.json"), "w"), ensure_ascii=False, indent=1)
    print(f"\nPP-OCRv5 mobile rec alone: char-weighted recall {hit / tot:.3f} (all 40), {hit_l / tot_l:.3f} (>= 20 chars)")


if __name__ == "__main__":
    main()
