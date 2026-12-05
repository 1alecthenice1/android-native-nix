"""writing-eval: can EmbeddingGemma on the phone's TPU tell whether an artwork has writing?

Stage 1 of the art feed study (lineage-rango-android-native-nix docs/art-feed-claude.md): a
"writing detected" hint for the art
feed (badge, suggest "Read the text", warn before asking Claude about an image without any)
from the embedding the feed already computes for search — no new model.

Positives: the stage-0 set (Cleveland works with CJK inscriptions, ~/.cache/read-eval).
Negatives: Cleveland works whose record lists no inscription (still lifes, landscapes,
portraits, sculpture, vessels) — label noise possible (an unlisted signature).
Images go to the phone's shell-user test dir (museum images only, CC0) at feed size
(long edge 1024), are embedded by tpu-embed (EmbeddingGemma 2 text+vision, Tensor G5) next
to text prompts, and are deleted again.

  python writing-eval.py collect [-n 40]   negatives + feed-size copies of both sets
  python writing-eval.py run               push, embed on the phone (adb), pull, score
  python writing-eval.py tiles [--grid 3]  best tile of whole + grid×grid overlapping tiles
  python writing-eval.py controls [-n 20]  confound check: East Asian works WITHOUT inscriptions
                                           ("asn-") + works with Latin-script writing ("lat-"),
                                           scored with the same prompts (then `run` again)

Score per image = max cosine to the "writing" prompts − max cosine to the "no writing"
prompts. Reported: ROC AUC, the best threshold's accuracy, and each prompt's AUC alone.
"""
import argparse
import io
import json
import math
import os
import struct
import subprocess
import sys
import urllib.parse
import urllib.request

from PIL import Image

CACHE = os.path.expanduser("~/.cache/read-eval")
EMB = os.path.join(CACHE, "emb")
API = "https://openaccess-api.clevelandart.org/api/artworks/"
# shell-user test dir on the phone with tpu-embed + EmbeddingGemma (m.litertlm) + its libraries
PHONE = os.environ.get("TPU_EMBED_DIR", "/data/local/tmp/tpu2")
NEG_QUERIES = ["still life", "landscape painting", "portrait painting", "sculpture", "vase",
               "textile", "bowl", "figure", "jar", "animal"]
WRITING = ["calligraphy", "Chinese calligraphy with red seals", "an inscription in Chinese characters",
           "Japanese calligraphy", "handwritten text", "a page of handwriting",
           "a poem written on a painting", "a signature and a seal stamp", "a caption written under a picture",
           "characters carved or written on an object"]
NO_WRITING = ["a painting without any writing", "a landscape", "a portrait of a person", "a still life",
              "a sculpture", "a ceramic vessel", "a textile pattern", "an animal"]


def get(url, timeout=60):
    req = urllib.request.Request(url, headers={"User-Agent": "writing-eval/1 (personal research)"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def feed_copy(src: str, dst: str):
    with Image.open(src) as im:
        im = im.convert("RGB")
        s = min(1.0, 1024 / max(im.size))
        if s < 1:
            im = im.resize((round(im.size[0] * s), round(im.size[1] * s)), Image.BILINEAR)
        im.save(dst, "JPEG", quality=88)


def collect(n: int):
    os.makedirs(EMB, exist_ok=True)
    pos = json.load(open(os.path.join(CACHE, "works.json")))
    negs, seen, fam = [], {w["id"] for w in pos}, {}
    for q in NEG_QUERIES:
        params = urllib.parse.urlencode({"q": q, "has_image": 1, "limit": 60,
                                         "fields": "id,title,inscriptions,images,type"})
        for a in json.loads(get(f"{API}?{params}"))["data"]:
            f = (a.get("title") or "")[:25]
            url = (((a.get("images") or {}).get("web")) or {}).get("url")
            if a["id"] in seen or a.get("inscriptions") or not url or fam.get(f, 0) >= 1:
                continue
            seen.add(a["id"]); fam[f] = 1
            negs.append({"id": a["id"], "title": a.get("title", ""), "type": a.get("type"), "image": url})
            if sum(1 for x in negs if x.get("q") == q) >= 4:
                break
            negs[-1]["q"] = q
        print(f"{q}: {len(negs)} negatives", file=sys.stderr)
        if len(negs) >= n:
            break
    negs = negs[:n]
    for w in negs:
        dst = os.path.join(EMB, f"neg-{w['id']}.jpg")
        if not os.path.exists(dst):
            tmp = dst + ".src"
            open(tmp, "wb").write(get(w["image"], 120))
            feed_copy(tmp, dst); os.remove(tmp)
    for w in pos:
        dst = os.path.join(EMB, f"pos-{w['id']}.jpg")
        if not os.path.exists(dst):
            feed_copy(os.path.join(CACHE, "img", f"{w['id']}.jpg"), dst)
    json.dump(negs, open(os.path.join(CACHE, "negatives.json"), "w"), ensure_ascii=False, indent=1)
    print(f"{len(pos)} positives, {len(negs)} negatives → {EMB}")


ASIAN = ["Chinese painting", "Japanese screen", "Korean ceramic", "Chinese landscape", "Japanese print", "Chinese porcelain"]
LATIN = ["manuscript", "illuminated", "map", "title page", "letter", "lettering"]
CJK_RE = __import__("re").compile(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]")


def controls(n: int):
    """asn-: culture China/Japan/Korea, no inscription listed; lat-: inscription text in Latin
    letters only (≥ 12 letters, no CJK) — signatures/captions/manuscript text"""
    os.makedirs(EMB, exist_ok=True)
    taken = {f.split("-", 1)[1][:-4] for f in os.listdir(EMB) if f.endswith(".jpg")}
    for prefix, queries in (("asn", ASIAN), ("lat", LATIN)):
        got, fam = 0, set()
        for q in queries:
            params = urllib.parse.urlencode({"q": q, "has_image": 1, "limit": 80,
                                             "fields": "id,title,culture,inscriptions,images"})
            for a in json.loads(get(f"{API}?{params}"))["data"]:
                url = (((a.get("images") or {}).get("web")) or {}).get("url")
                f = (a.get("title") or "")[:25]
                if not url or str(a["id"]) in taken or f in fam:
                    continue
                cult = " ".join(a.get("culture") or [])
                ins = " ".join(i.get("inscription") or "" for i in (a.get("inscriptions") or []))
                if prefix == "asn" and (a.get("inscriptions") or not any(k in cult for k in ("China", "Japan", "Korea"))):
                    continue
                if prefix == "lat" and (CJK_RE.search(ins) or sum(ch.isalpha() for ch in ins) < 12 or any(k in cult for k in ("China", "Japan", "Korea"))):
                    continue
                fam.add(f); taken.add(str(a["id"]))
                tmp = os.path.join(EMB, f"{prefix}-{a['id']}.src")
                open(tmp, "wb").write(get(url, 120))
                feed_copy(tmp, tmp[:-4] + ".jpg"); os.remove(tmp)
                got += 1
                if got >= n:
                    break
            if got >= n:
                break
        print(f"{prefix}: {got} works", file=sys.stderr)


def adb(*args, inp=None):
    return subprocess.run(["adb", *args], input=inp, capture_output=True, check=True).stdout


def vectors(blob: bytes):
    out, i = [], 0
    while i < len(blob):
        (d,) = struct.unpack_from("<I", blob, i); i += 4
        out.append(list(struct.unpack_from(f"<{d}f", blob, i)) if d else None); i += 4 * d
    return out


def norm(v):
    n = math.sqrt(sum(x * x for x in v)); return [x / n for x in v]


def cos(a, b):
    return sum(x * y for x, y in zip(a, b))


def auc(pos, neg):
    wins = sum((p > q) + 0.5 * (p == q) for p in pos for q in neg)
    return wins / (len(pos) * len(neg))


def run():
    files = sorted(f for f in os.listdir(EMB) if f.endswith(".jpg"))
    d = f"{PHONE}/weval"
    adb("shell", f"rm -rf {d} && mkdir -p {d}")
    subprocess.run(["adb", "push", "-q", *[os.path.join(EMB, f) for f in files], d + "/"], check=True)
    env = f"cd {PHONE} && TMPDIR=$PWD/cache LD_LIBRARY_PATH=."
    try:
        img = vectors(adb("shell", f"{env} ./tpu-embed -q -m m.litertlm -b npu -i",
                          inp="".join(f"{d}/{f}\n" for f in files).encode()))
        txt = vectors(adb("shell", f"{env} ./tpu-embed -q -m m.litertlm -b npu",
                          inp="".join(p + "\n" for p in WRITING + NO_WRITING).encode()))
    finally:
        adb("shell", f"rm -rf {d}")           # museum copies off the phone again
    assert len(img) == len(files) and len(txt) == len(WRITING + NO_WRITING), (len(img), len(txt))
    bad = [f for f, v in zip(files, img) if v is None]
    if bad:
        print(f"{len(bad)} images failed to embed: {bad[:5]}", file=sys.stderr)
    W = [norm(v) for v in txt[:len(WRITING)]]
    N = [norm(v) for v in txt[len(WRITING):]]
    rows = []
    for f, v in zip(files, img):
        if v is None:
            continue
        v = norm(v)
        sw, sn = [cos(v, w) for w in W], [cos(v, n) for n in N]
        rows.append((f.startswith("pos-"), max(sw) - max(sn), sw, f))
    extra = [r for r in rows if r[3][:4] in ("asn-", "lat-")]
    rows = [r for r in rows if r[3][:4] in ("pos-", "neg-")]
    P = [r for r in rows if r[0]]; Q = [r for r in rows if not r[0]]
    a = auc([r[1] for r in P], [r[1] for r in Q])
    best = max(((sum(r[1] > t for r in P) + sum(r[1] <= t for r in Q)) / len(rows), t)
               for t in sorted(r[1] for r in rows))
    print(f"{len(P)} with writing, {len(Q)} without — ROC AUC {a:.3f}; best threshold {best[1]:+.4f}: accuracy {best[0]:.1%}")
    for pre, label, want in (("asn-", "East Asian, no inscription", False), ("lat-", "Latin-script writing", True)):
        g = [r for r in extra if r[3].startswith(pre)]
        if g:
            hit = sum((r[1] > best[1]) == want for r in g)
            print(f"control {label}: {len(g)} works, {hit}/{len(g)} classified correctly; "
                  f"AUC vs the {'negatives' if want else 'positives'}: "
                  f"{auc([r[1] for r in g], [r[1] for r in Q]) if want else auc([r[1] for r in P], [r[1] for r in g]):.3f}")
    print("\nper writing prompt alone (AUC of cosine):")
    for i, p in enumerate(WRITING):
        print(f"  {auc([r[2][i] for r in P], [r[2][i] for r in Q]):.3f}  {p}")
    print("\nmisclassified at the best threshold:")
    for r in sorted(rows, key=lambda r: r[1]):
        if (r[1] > best[1]) != r[0]:
            print(f"  {'writing' if r[0] else 'none   '} {r[1]:+.4f} {r[3]}")
    json.dump([{"file": r[3], "writing": r[0], "score": r[1], "prompts": r[2]} for r in rows + extra],
              open(os.path.join(CACHE, "writing-scores.json"), "w"), indent=1)


# East Asian controls that DO show writing at feed size (contact sheet 2026-12-05: a book
# cover with title + seal, a book case with title labels, a screen with poem panels) —
# label noise, left out of the "no writing" control group
ASN_WITH_WRITING = {"asn-151985.jpg", "asn-151974.jpg", "asn-146144.jpg"}


def tiles(grid: int):
    """Tiling: the whole image + grid×grid overlapping tiles (each 2/(grid+1) of the width and
    height, stride half a tile), each embedded; an image scores by its best tile, so a seal or
    signature fills more of what the embedding sees. Per prompt: max cosine over tiles."""
    tdir = os.path.join(CACHE, f"tiles{grid}")
    os.makedirs(tdir, exist_ok=True)
    files = sorted(f for f in os.listdir(EMB) if f.endswith(".jpg"))
    names = []
    for f in files:
        with Image.open(os.path.join(EMB, f)) as im:
            im = im.convert("RGB"); w, h = im.size
            tw, th = 2 * w // (grid + 1), 2 * h // (grid + 1)
            names.append((f, f"{f[:-4]}~whole.jpg")); im.save(os.path.join(tdir, names[-1][1]), quality=88)
            for i in range(grid):
                for j in range(grid):
                    x, y = i * tw // 2, j * th // 2
                    n = f"{f[:-4]}~{i}{j}.jpg"
                    im.crop((x, y, x + tw, y + th)).save(os.path.join(tdir, n), quality=88)
                    names.append((f, n))
    d = f"{PHONE}/weval"
    adb("shell", f"rm -rf {d} && mkdir -p {d}")
    subprocess.run(["adb", "push", "-q", *[os.path.join(tdir, n) for _, n in names], d + "/"], check=True)
    env = f"cd {PHONE} && TMPDIR=$PWD/cache LD_LIBRARY_PATH=."
    try:
        img = vectors(adb("shell", f"{env} ./tpu-embed -q -m m.litertlm -b npu -i",
                          inp="".join(f"{d}/{n}\n" for _, n in names).encode()))
        txt = vectors(adb("shell", f"{env} ./tpu-embed -q -m m.litertlm -b npu",
                          inp="".join(p + "\n" for p in WRITING + NO_WRITING).encode()))
    finally:
        adb("shell", f"rm -rf {d}")
    assert len(img) == len(names), (len(img), len(names))
    W = [norm(v) for v in txt[:len(WRITING)]]
    N = [norm(v) for v in txt[len(WRITING):]]
    per = {}                                    # image → (per-prompt max over tiles, best tile combined)
    for (f, n), v in zip(names, img):
        if v is None:
            continue
        v = norm(v)
        sw, sn = [cos(v, w) for w in W], [cos(v, x) for x in N]
        pm, comb = per.get(f, ([-1.0] * len(W), -9.0))
        per[f] = ([max(a, b) for a, b in zip(pm, sw)], max(comb, max(sw) - max(sn)))
    groups = {
        "writing (CJK)": [f for f in per if f.startswith("pos-")],
        "East Asian, no visible writing": [f for f in per if f.startswith("asn-") and f not in ASN_WITH_WRITING],
        "Latin writing": [f for f in per if f.startswith("lat-")],
        "other, no writing": [f for f in per if f.startswith("neg-")],
    }
    print(f"{len(names)} embeddings ({grid}x{grid} tiles + whole), groups: " +
          ", ".join(f"{k} {len(v)}" for k, v in groups.items()))
    pos, asn, lat, neg = groups.values()
    nowrite = asn + neg
    print(f"\n{'score':42} {'CJK vs EastAsian':>16} {'Latin vs other':>15} {'all writing vs all none':>24}")
    def line(label, key):
        print(f"  {label:40} {auc([key(f) for f in pos], [key(f) for f in asn]):16.3f} "
              f"{auc([key(f) for f in lat], [key(f) for f in neg]):15.3f} "
              f"{auc([key(f) for f in pos + lat], [key(f) for f in nowrite]):24.3f}")
    line("combined (best tile: max W - max N)", lambda f: per[f][1])
    for i, p in enumerate(WRITING):
        line(p, lambda f, i=i: per[f][0][i])
    json.dump({f: {"combined": c, "prompts": pm} for f, (pm, c) in per.items()},
              open(os.path.join(CACHE, f"writing-tiles{grid}.json"), "w"), indent=1)


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("collect"); c.add_argument("-n", type=int, default=40)
    sub.add_parser("run")
    c2 = sub.add_parser("controls"); c2.add_argument("-n", type=int, default=20)
    c3 = sub.add_parser("tiles"); c3.add_argument("--grid", type=int, default=3)
    a = ap.parse_args()
    if a.cmd == "collect":
        collect(a.n)
    elif a.cmd == "controls":
        controls(a.n)
    elif a.cmd == "tiles":
        tiles(a.grid)
    else:
        run()


if __name__ == "__main__":
    main()
