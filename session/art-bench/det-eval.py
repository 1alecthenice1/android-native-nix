"""det-eval: does PP-OCRv5 mobile's text detector find writing in artworks (calligraphy, seals)?

Stage 2 gate of the art feed study (lineage-rango-android-native-nix docs/art-feed-claude.md),
run on a computer's CPU with ONNX Runtime
before any TPU conversion: if the detector can't find calligraphy and seals, compiling it
for the Tensor G5 is pointless.

Model: PaddlePaddle/PP-OCRv5_mobile_det_onnx (Apache-2.0) in ~/.cache/ppocr/det-onnx.
Images: the stage-1 feed-size copies (~/.cache/read-eval/emb: pos- CJK inscriptions,
asn- East Asian without listed inscription, lat- Latin writing, neg- no writing).
Pre/post-processing as the model's inference.yml: long edge 960 (padded to /32), ImageNet
mean/std applied to the BGR image as decoded (PaddleOCR's DecodeImage img_mode BGR), DB:
prob > 0.3, box score >= 0.6, unclip 1.5.

  python det-eval.py run       per image: boxes, text-area share, best box score → AUCs
  python det-eval.py sheet G   contact sheet with boxes for group G (pos/asn/lat/neg)
"""
import json
import os
import sys

import cv2
import numpy as np
import onnxruntime as ort
import pyclipper

CACHE = os.path.expanduser("~/.cache/read-eval")
EMB = os.path.join(CACHE, "emb")
MODEL = os.path.expanduser("~/.cache/ppocr/det-onnx/inference.onnx")
ASN_WITH_WRITING = {"asn-151985.jpg", "asn-151974.jpg", "asn-146144.jpg"}
LONG, THRESH, BOX_THRESH, UNCLIP = 960, 0.3, 0.6, 1.5


def preprocess(bgr):
    h, w = bgr.shape[:2]
    s = LONG / max(h, w)
    nh, nw = max(32, int(round(h * s / 32)) * 32), max(32, int(round(w * s / 32)) * 32)
    img = cv2.resize(bgr, (nw, nh)).astype(np.float32) / 255.0
    img = (img - np.array([0.485, 0.456, 0.406], np.float32)) / np.array([0.229, 0.224, 0.225], np.float32)
    return img.transpose(2, 0, 1)[None], (h / nh, w / nw)


def boxes_from(prob, ratio):
    """DBPostProcess (quadrilateral boxes): contours of prob > THRESH, mean prob inside as the
    score, unclip by area*ratio/perimeter, min-area rectangle back in original pixels"""
    bitmap = (prob > THRESH).astype(np.uint8)
    contours, _ = cv2.findContours(bitmap, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    out = []
    for c in contours[:1000]:
        rect = cv2.minAreaRect(c)
        if min(rect[1]) < 3:
            continue
        mask = np.zeros_like(bitmap); cv2.fillPoly(mask, [c], 1)
        score = float(prob[mask.astype(bool)].mean())
        if score < BOX_THRESH:
            continue
        pts = cv2.boxPoints(rect)
        area, peri = cv2.contourArea(pts), cv2.arcLength(pts, True)
        off = pyclipper.PyclipperOffset(); off.AddPath(pts.astype(np.int64).tolist(), pyclipper.JT_ROUND, pyclipper.ET_CLOSEDPOLYGON)
        exp = off.Execute(area * UNCLIP / max(peri, 1e-6))
        if not exp:
            continue
        r2 = cv2.minAreaRect(np.array(exp[0], np.float32))
        if min(r2[1]) < 5:
            continue
        q = cv2.boxPoints(r2) * np.array([ratio[1], ratio[0]], np.float32)
        out.append((q, score))
    return out


def detect(sess, path):
    bgr = cv2.imread(path)
    x, ratio = preprocess(bgr)
    prob = sess.run(None, {"x": x})[0][0, 0]
    bx = boxes_from(prob, ratio)
    h, w = bgr.shape[:2]
    area = sum(cv2.contourArea(q) for q, _ in bx) / (h * w)
    return bgr, bx, area


def auc(pos, neg):
    return sum((p > q) + 0.5 * (p == q) for p in pos for q in neg) / (len(pos) * len(neg))


def run():
    sess = ort.InferenceSession(MODEL, providers=["CPUExecutionProvider"])
    res = {}
    for f in sorted(os.listdir(EMB)):
        if not f.endswith(".jpg"):
            continue
        _, bx, area = detect(sess, os.path.join(EMB, f))
        res[f] = {"n": len(bx), "area": area, "best": max((s for _, s in bx), default=0.0),
                  "boxes": [[q.tolist(), s] for q, s in bx]}
    json.dump(res, open(os.path.join(CACHE, "det-results.json"), "w"))
    g = {"pos": [f for f in res if f.startswith("pos-")],
         "asn": [f for f in res if f.startswith("asn-") and f not in ASN_WITH_WRITING],
         "lat": [f for f in res if f.startswith("lat-")],
         "neg": [f for f in res if f.startswith("neg-")]}
    names = {"pos": "CJK writing", "asn": "East Asian, no visible writing", "lat": "Latin writing", "neg": "other, no writing"}
    print(f"{'group':32} {'n':>3} {'any box':>8} {'median boxes':>13} {'median text area':>17}")
    for k, fs in g.items():
        ns = sorted(res[f]["n"] for f in fs); ar = sorted(res[f]["area"] for f in fs)
        print(f"{names[k]:32} {len(fs):3} {sum(n > 0 for n in ns):4}/{len(fs):<3} {ns[len(ns) // 2]:13} {ar[len(ar) // 2]:17.2%}")
    for key in ("n", "area", "best"):
        k = lambda f: res[f][key]                                       # noqa: E731
        print(f"AUC by {key:5}: CJK vs EastAsian {auc([k(f) for f in g['pos']], [k(f) for f in g['asn']]):.3f} | "
              f"Latin vs other {auc([k(f) for f in g['lat']], [k(f) for f in g['neg']]):.3f} | "
              f"all writing vs all none {auc([k(f) for f in g['pos'] + g['lat']], [k(f) for f in g['asn'] + g['neg']]):.3f}")


def sheet(group):
    res = json.load(open(os.path.join(CACHE, "det-results.json")))
    fs = sorted(f for f in res if f.startswith(group + "-"))[:20]
    tiles = []
    for f in fs:
        img = cv2.imread(os.path.join(EMB, f))
        for q, s in res[f]["boxes"]:
            cv2.polylines(img, [np.array(q, np.int32)], True, (0, 0, 255), 3)
        h, w = img.shape[:2]; sc = 360 / max(h, w)
        img = cv2.resize(img, (int(w * sc), int(h * sc)))
        canvas = np.full((390, 360, 3), 255, np.uint8); canvas[:img.shape[0], :img.shape[1]] = img
        cv2.putText(canvas, f"{f} n={res[f]['n']}", (4, 384), cv2.FONT_HERSHEY_SIMPLEX, 0.4, (0, 0, 0), 1)
        tiles.append(canvas)
    while len(tiles) % 5:
        tiles.append(np.full((390, 360, 3), 255, np.uint8))
    rows = [np.hstack(tiles[i:i + 5]) for i in range(0, len(tiles), 5)]
    out = os.path.join(CACHE, f"det-{group}.jpg")
    cv2.imwrite(out, np.vstack(rows), [cv2.IMWRITE_JPEG_QUALITY, 85])
    print(out)


if __name__ == "__main__":
    run() if sys.argv[1] == "run" else sheet(sys.argv[2])
