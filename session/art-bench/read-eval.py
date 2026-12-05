"""read-eval: how well does Claude read writing in artworks, per image-preparation variant?

Stage 0 of the art feed study (lineage-rango-android-native-nix docs/art-feed-claude.md).
Ground truth = the Cleveland Museum of Art's own
transcriptions (Open Access API, `inscriptions[].inscription`, CC0 images). Measured on
CJK writing (calligraphy, colophons, seals, signatures): the CJK characters of the museum
transcription vs the CJK characters in Claude's answer.

Claude is asked exactly as the art feed asks (art-ask.py: same system prompt, READ
prompt, catalogue lines, model for "read"), through the Agent SDK on this machine's Claude
Code login — every call is a real request on the user's plan.

  python read-eval.py collect [-n 40]       works + print-size JPEGs → ~/.cache/read-eval
  python read-eval.py run [--variants A,B] [--jobs 2] [--limit N]   resumable (results.jsonl)
  python read-eval.py report

Variants (image as sent to Claude):
  A  today's app: long edge 1568 px, JPEG q85 (ClaudeAsk.jpeg: Bitmap.createScaledBitmap, bilinear)
  B  high-res tier (Claude 4.7+): largest size with long edge <= 2576 and
     ceil(w/28)*ceil(h/28) <= 4784 tokens, JPEG q92
  C  stage 2: PP-OCRv5 mobile text detector (det-eval.py, ONNX
     Runtime on this computer — the phone runs it on the TPU) → Image 1 = the whole work at
     1568 px, Images 2..5 = up to 4 full-resolution crops of the detected writing regions
     (handscrolls detected in overlapping sections; oversized boxes dropped; small crops
     enlarged up to 2x to a 448 px short side; regions too big for Claude's limits split along
     their long side, at most 6 details), each labelled; no regions → variant B
Metrics per work: recall = LCS(truth, answer) / len(truth) (order-preserving, CJK only);
set recall = share of truth characters that occur anywhere in the answer; image tokens
(computed), input tokens + seconds (reported by the SDK).
"""
import argparse
import asyncio
import importlib.util
import io
import json
import math
import os
import re
import sys
import time
import urllib.parse
import urllib.request

from PIL import Image

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.expanduser("~/.cache/read-eval")
API = "https://openaccess-api.clevelandart.org/api/artworks/"
QUERIES = ["calligraphy", "inscription", "colophon", "poem", "hanging scroll", "handscroll", "album leaf",
           "fan", "sutra", "seal", "Japanese painting", "Korean", "couplet", "letter"]
CJK = re.compile(r"[぀-ヿ㐀-䶿一-鿿豈-﫿가-힯\U00020000-\U0002ebef]")
VARIANTS = {
    "A": dict(edge=1568, tokens=None, q=85),
    "B": dict(edge=2576, tokens=4784, q=92),
    "C": dict(crops=4),
    # D: regions by rank until the images reach a token budget (instead of 4 regions / 6 crops);
    # <= 16 details keeps the request under 20 images (Claude's stricter per-image limit above)
    "D": dict(crops=99, budget=12000, max_details=16),
}
CROPS_PROMPT = """Image 1 is the whole work. The other images are full-resolution details of areas \
where an automatic detector found possible writing. The detector can be wrong: a detail may \
show no writing, and it may have missed some. Use the details to read small writing and the \
whole work for context and positions. Report each piece of writing once, even if it appears in \
several images.

"""


def load_art_ask():
    # art-ask.py one folder up, or in ../art-ask/ (android-native-nix session layout)
    path = next(p for p in (os.path.join(HERE, "..", "art-ask.py"), os.path.join(HERE, "..", "art-ask", "art-ask.py"))
                if os.path.exists(p))
    spec = importlib.util.spec_from_file_location("art_ask", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def cjk(s: str) -> str:
    return "".join(CJK.findall(s or ""))


def get(url: str, timeout=60) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "read-eval/1 (personal research)"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


# ---- collect ------------------------------------------------------------------------------
def collect(n: int):
    os.makedirs(os.path.join(CACHE, "img"), exist_ok=True)
    # one work per transcription (a couplet listed as pair + left + right scroll shares one
    # truth, of which each scroll shows half) and at most 2 per title family (album leaves)
    works, seen, truths, family = [], set(), set(), {}
    for q in QUERIES:
        params = urllib.parse.urlencode({"q": q, "has_image": 1, "limit": 100,
                                         "fields": "id,title,creators,creation_date,culture,technique,inscriptions,images"})
        data = json.loads(get(f"{API}?{params}"))["data"]
        for a in data:
            if a["id"] in seen:
                continue
            truth = "".join(cjk(i.get("inscription")) for i in (a.get("inscriptions") or []))
            img = ((a.get("images") or {}).get("print") or {})
            fam = re.sub(r"[,:(].*", "", a.get("title", ""))[:30]
            if len(truth) < 4 or not img.get("url") or truth in truths or family.get(fam, 0) >= 2:
                continue
            seen.add(a["id"]); truths.add(truth); family[fam] = family.get(fam, 0) + 1
            works.append({
                "id": a["id"], "title": a.get("title", ""), "truth": truth,
                "inscriptions": a.get("inscriptions"), "image": img["url"],
                "meta": {"title": a.get("title", ""),
                         "artist": "; ".join(c.get("description", "") for c in (a.get("creators") or [])),
                         "date": a.get("creation_date", ""), "origin": "; ".join(a.get("culture") or []),
                         "medium": a.get("technique", ""), "museum": "The Cleveland Museum of Art"}})
        print(f"{q}: {len(works)} works so far", file=sys.stderr)
        if len(works) >= n:
            break
    works = works[:n]
    for w in works:
        path = os.path.join(CACHE, "img", f"{w['id']}.jpg")
        if not os.path.exists(path):
            data = get(w["image"], timeout=120)
            with open(path + ".part", "wb") as f:
                f.write(data)
            os.replace(path + ".part", path)
        with Image.open(path) as im:
            w["size"] = im.size
    with open(os.path.join(CACHE, "works.json"), "w") as f:
        json.dump(works, f, ensure_ascii=False, indent=1)
    lens = sorted(len(w["truth"]) for w in works)
    print(f"{len(works)} works, truth length median {lens[len(lens) // 2]} (min {lens[0]}, max {lens[-1]}) → {CACHE}")


# ---- variants -----------------------------------------------------------------------------
def fit(w: int, h: int, edge: int, tokens):
    s = min(1.0, edge / max(w, h))
    if tokens:
        while math.ceil(w * s / 28) * math.ceil(h * s / 28) > tokens:
            s *= 0.995
    return max(1, round(w * s)), max(1, round(h * s))


def prepare(path: str, v: dict):
    with Image.open(path) as im:
        im = im.convert("RGB")
        size = fit(*im.size, v["edge"], v["tokens"])
        if size != im.size:
            im = im.resize(size, Image.BILINEAR)
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=v["q"])
    return buf.getvalue(), size


_det = None


def detector():
    global _det
    if _det is None:
        spec = importlib.util.spec_from_file_location("det_eval", os.path.join(HERE, "det-eval.py"))
        mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
        import onnxruntime as ort
        _det = (mod, ort.InferenceSession(mod.MODEL, providers=["CPUExecutionProvider"]))
    return _det


def detect_regions(path: str):
    """text boxes on the full image (axis-aligned rects in original pixels); images more than
    2.5x longer than wide are detected in overlapping sections (else the text shrinks away)"""
    import cv2
    import numpy as np
    mod, sess = detector()
    bgr = cv2.imread(path); H, W = bgr.shape[:2]
    long_, short = max(H, W), min(H, W)
    L = long_ if long_ <= 2.5 * short else int(2.2 * short)
    rects = []
    starts = [0] if L >= long_ else sorted(set(list(range(0, long_ - L, max(1, int(L * 0.8)))) + [long_ - L]))
    for start in starts:
        chunk = bgr[:, start:start + L] if W >= H else bgr[start:start + L, :]
        x, ratio = mod.preprocess(chunk)
        prob = sess.run(None, {"x": x})[0][0, 0]
        for q, sc in mod.boxes_from(prob, ratio):
            x0, y0 = q.min(0); x1, y1 = q.max(0)
            if W >= H:
                x0 += start; x1 += start
            else:
                y0 += start; y1 += start
            rects.append([max(0, x0), max(0, y0), min(W, x1), min(H, y1), sc])
    rects = [r for r in rects if (r[2] - r[0]) * (r[3] - r[1]) <= 0.25 * W * H]
    return rects, (W, H)


def regions(rects, W, H, k):
    """merge boxes whose padded rects overlap; rank regions by text area; top k"""
    pad = 0.02 * max(W, H)
    groups = [[r] for r in rects]
    merged = True
    while merged:
        merged = False
        for i in range(len(groups)):
            for j in range(i + 1, len(groups)):
                a = [min(r[0] for r in groups[i]) - pad, min(r[1] for r in groups[i]) - pad,
                     max(r[2] for r in groups[i]) + pad, max(r[3] for r in groups[i]) + pad]
                b = [min(r[0] for r in groups[j]), min(r[1] for r in groups[j]),
                     max(r[2] for r in groups[j]), max(r[3] for r in groups[j])]
                if a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]:
                    groups[i] += groups.pop(j); merged = True; break
            if merged:
                break
    out = []
    for g in groups:
        x0, y0 = min(r[0] for r in g), min(r[1] for r in g)
        x1, y1 = max(r[2] for r in g), max(r[3] for r in g)
        m = 0.03 * max(W, H)
        out.append((sum((r[2] - r[0]) * (r[3] - r[1]) for r in g),
                    (int(max(0, x0 - m)), int(max(0, y0 - m)), int(min(W, x1 + m)), int(min(H, y1 + m)))))
    return [b for _, b in sorted(out, reverse=True)[:k]]


def where(box, W, H):
    cx, cy = (box[0] + box[2]) / 2 / W, (box[1] + box[3]) / 2 / H
    v = "top" if cy < 0.33 else "bottom" if cy > 0.67 else "middle"
    h = "left" if cx < 0.33 else "right" if cx > 0.67 else "centre"
    return f"{v} {h}"


def prepare_crops(path: str, k: int, budget: int = 0, max_details: int = 6):
    """[(label, jpeg, size)] for variants C / D (budget: total image tokens, 0 = no budget)"""
    rects, (W, H) = detect_regions(path)
    boxes = regions(rects, W, H, k)
    if not boxes:
        j, sz = prepare(path, VARIANTS["B"])
        return [("Image 1: the whole work (no writing detected)", j, sz)], 0
    items = []
    j, sz = prepare(path, VARIANTS["A"] | {"q": 92})
    items.append(("Image 1: the whole work", j, sz))
    pieces = []                                     # (box, label position) after splitting
    for b in boxes:
        w, h = b[2] - b[0], b[3] - b[1]
        up = min(2.0, 448 / min(w, h)) if min(w, h) < 448 else 1.0
        sw, sh = w * up, h * up
        # too big to send at this scale (a handscroll's text band): split along the long side
        # into pieces that each fit Claude's limits, instead of shrinking the text
        n = max(1, math.ceil(max(max(sw, sh) / 2576, math.ceil(sw / 28) * math.ceil(sh / 28) / 4784)))
        for i in range(n):
            if w >= h:
                x0 = b[0] + i * w // n - (w // (20 * n) if i else 0); x1 = b[0] + (i + 1) * w // n + (w // (20 * n) if i < n - 1 else 0)
                pieces.append((x0, b[1], x1, b[3]))
            else:
                y0 = b[1] + i * h // n - (h // (20 * n) if i else 0); y1 = b[1] + (i + 1) * h // n + (h // (20 * n) if i < n - 1 else 0)
                pieces.append((b[0], y0, b[2], y1))
    pieces = pieces[:max_details]
    used = math.ceil(items[0][2][0] / 28) * math.ceil(items[0][2][1] / 28)
    with Image.open(path) as im:
        im = im.convert("RGB")
        for n, b in enumerate(pieces, 2):
            c = im.crop(b)
            w, h = c.size
            up = min(2.0, 448 / min(w, h)) if min(w, h) < 448 else 1.0
            if up > 1:
                c = c.resize((round(w * up), round(h * up)), Image.BICUBIC)
            size = fit(*c.size, 2576, 4784)
            if size != c.size:
                c = c.resize(size, Image.BILINEAR)
            cost = math.ceil(c.size[0] / 28) * math.ceil(c.size[1] / 28)
            if budget and used + cost > budget:
                continue                            # a smaller, lower-ranked one may still fit
            used += cost
            buf = io.BytesIO(); c.save(buf, "JPEG", quality=92)
            items.append((f"Image {len(items) + 1}: detail at full resolution, {where(b, W, H)} of the work", buf.getvalue(), c.size))
    return items, len(rects)


# ---- run ----------------------------------------------------------------------------------
async def ask(aa, args, meta: dict, images):
    """images: one JPEG (bytes) or [(label, jpeg, size)] — labelled, image before text"""
    from claude_agent_sdk import (AssistantMessage, ClaudeAgentOptions, ClaudeSDKClient,
                                  ResultMessage, TextBlock)
    import base64
    import tempfile

    def img(j):
        return {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                            "data": base64.b64encode(j).decode()}}

    if isinstance(images, bytes):
        content = [img(images), {"type": "text", "text": aa.prompt_text("read", meta, False)}]
    else:
        content = []
        for label, j, _ in images:
            content += [{"type": "text", "text": label}, img(j)]
        content.append({"type": "text", "text": (CROPS_PROMPT if len(images) > 1 else "") + aa.prompt_text("read", meta, False)})

    async def messages():
        yield {"type": "user", "session_id": "default", "parent_tool_use_id": None,
               "message": {"role": "user", "content": content}}

    text, usage, t0 = [], {}, time.monotonic()
    with tempfile.TemporaryDirectory(prefix="read-eval-") as empty:
        opts = ClaudeAgentOptions(
            cli_path=args.claude, model=args.model, cwd=empty, system_prompt=aa.SYSTEM,
            tools=[], mcp_servers={}, strict_mcp_config=True, setting_sources=[],
            can_use_tool=aa.deny, permission_mode="default", max_turns=1)
        async with ClaudeSDKClient(opts) as client:
            await client.query(messages())
            async for m in client.receive_response():
                if isinstance(m, AssistantMessage):
                    text += [b.text for b in m.content if isinstance(b, TextBlock)]
                elif isinstance(m, ResultMessage):
                    usage = m.usage or {}
                    if m.is_error:
                        raise RuntimeError(str(m.result)[:300])
    return "".join(text), usage, time.monotonic() - t0


async def run(args):
    aa = load_art_ask()
    works = json.load(open(os.path.join(CACHE, "works.json")))[: args.limit or None]
    out = os.path.join(CACHE, "results.jsonl")
    done = set()
    if os.path.exists(out):
        for line in open(out):
            r = json.loads(line)
            if "answer" in r:
                done.add((r["id"], r["variant"]))
    todo = [(w, v) for w in works for v in args.variants.split(",") if (w["id"], v) not in done]
    print(f"{len(todo)} requests to make ({len(done)} already done), model {args.model}", file=sys.stderr)
    sem = asyncio.Semaphore(args.jobs)
    lock = asyncio.Lock()

    async def one(w, v):
        async with sem:
            path = os.path.join(CACHE, "img", f"{w['id']}.jpg")
            if "crops" in VARIANTS[v]:
                items, nboxes = await asyncio.to_thread(prepare_crops, path, VARIANTS[v]["crops"],
                                                        VARIANTS[v].get("budget", 0), VARIANTS[v].get("max_details", 6))
                payload, size = items, items[0][2]
                rec = {"id": w["id"], "variant": v, "sent": [list(i[2]) for i in items], "boxes": nboxes,
                       "bytes": sum(len(i[1]) for i in items),
                       "image_tokens": sum(math.ceil(i[2][0] / 28) * math.ceil(i[2][1] / 28) for i in items),
                       "labels": [i[0] for i in items], "model": args.model}
            else:
                payload, size = prepare(path, VARIANTS[v])
                rec = {"id": w["id"], "variant": v, "sent": size, "bytes": len(payload),
                       "image_tokens": math.ceil(size[0] / 28) * math.ceil(size[1] / 28), "model": args.model}
            try:
                rec["answer"], rec["usage"], rec["seconds"] = await ask(aa, args, w["meta"], payload)
            except Exception as e:                       # noqa: BLE001 — recorded, retried next run
                rec["error"] = f"{type(e).__name__}: {e}"[:300]
            async with lock:
                with open(out, "a") as f:
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            print(f"{w['id']} {v} {size[0]}x{size[1]} "
                  f"{'%.0f s' % rec['seconds'] if 'seconds' in rec else rec.get('error')}", file=sys.stderr)

    await asyncio.gather(*(one(w, v) for w, v in todo))


# ---- report -------------------------------------------------------------------------------
def lcs(a: str, b: str) -> int:
    if not a or not b:
        return 0
    prev = [0] * (len(b) + 1)
    for ca in a:
        cur = [0]
        for j, cb in enumerate(b):
            cur.append(prev[j] + 1 if ca == cb else max(prev[j + 1], cur[j]))
        prev = cur
    return prev[-1]


def report():
    works = {w["id"]: w for w in json.load(open(os.path.join(CACHE, "works.json")))}
    res = {}
    for line in open(os.path.join(CACHE, "results.jsonl")):
        r = json.loads(line)
        if "answer" in r:
            res[(r["id"], r["variant"])] = r       # last successful answer wins
    variants = sorted({v for _, v in res})
    rows = {}
    for (wid, v), r in res.items():
        t, p = works[wid]["truth"], cjk(r["answer"])
        k = lcs(t, p)
        rows[(wid, v)] = dict(recall=k / len(t), precision=k / len(p) if p else 0.0,
                              setrec=sum(c in p for c in t) / len(t), tokens=r["image_tokens"],
                              inp=sum((r.get("usage") or {}).get(k) or 0 for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")), sec=r["seconds"])
    print(f"{'variant':8} {'works':>5} {'recall':>7} {'set rec':>7} {'precis.':>7} {'img tok':>7} {'input':>7} {'sec':>6}")
    for v in variants:
        rs = [x for (wid, vv), x in rows.items() if vv == v]
        mean = lambda key: sum(x[key] for x in rs) / len(rs)      # noqa: E731
        print(f"{v:8} {len(rs):5} {mean('recall'):7.3f} {mean('setrec'):7.3f} {mean('precision'):7.3f} "
              f"{mean('tokens'):7.0f} {mean('inp'):7.0f} {mean('sec'):6.1f}")
    # character-weighted (long transcriptions count by their length; short marks of 4–6
    # characters otherwise swing the mean by 0.2 per character)
    for v in variants:
        ids = [w for w in works if (w, v) in res]
        for label, sel in (("all", ids), (">=20 chars", [w for w in ids if len(works[w]["truth"]) >= 20])):
            tot = sum(len(works[w]["truth"]) for w in sel)
            hit = sum(rows[(w, v)]["recall"] * len(works[w]["truth"]) for w in sel)
            print(f"{v:8} char-weighted recall ({label}, {len(sel)} works): {hit / tot:.3f}" if tot else "")
    if len(variants) >= 2:
        a, b = variants[0], variants[1]
        pairs = [(rows[(w, a)]["recall"], rows[(w, b)]["recall"]) for w in works if (w, a) in rows and (w, b) in rows]
        better = sum(y > x + 0.02 for x, y in pairs)
        worse = sum(y < x - 0.02 for x, y in pairs)
        print(f"\npaired {b} vs {a} on {len(pairs)} works: {b} better on {better}, worse on {worse}, "
              f"same (±0.02) on {len(pairs) - better - worse}")
        print("\nbiggest differences (recall):")
        diffs = sorted(((rows[(w, b)]["recall"] - rows[(w, a)]["recall"], w) for w in works
                        if (w, a) in rows and (w, b) in rows), reverse=True)
        for d, w in diffs[:5] + diffs[-3:]:
            print(f"  {d:+.2f}  {w}  {works[w]['title'][:50]}  ({len(works[w]['truth'])} chars, {works[w]['size'][0]}x{works[w]['size'][1]})")


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("collect")
    c.add_argument("-n", type=int, default=40)
    r = sub.add_parser("run")
    r.add_argument("--variants", default="A,B")
    r.add_argument("--jobs", type=int, default=2)
    r.add_argument("--limit", type=int, default=0)
    r.add_argument("--model", default="claude-opus-5-5")     # art-ask's read model
    r.add_argument("--claude", default="claude")
    sub.add_parser("report")
    a = ap.parse_args()
    if a.cmd == "collect":
        collect(a.n)
    elif a.cmd == "run":
        asyncio.run(run(a))
    else:
        report()


if __name__ == "__main__":
    main()
