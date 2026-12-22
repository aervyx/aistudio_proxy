import base64
import io
import json
import os
import socket
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

import httpx
from PIL import Image, ImageDraw
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
BASE = os.environ.get("PROXY_URL", "http://127.0.0.1:8770").rstrip("/") + "/v1beta"
OUT_DIR = Path(os.environ.get("IMAGE_OUT_DIR", str(ROOT / "tests" / "_output" / "image_live")))
os.makedirs(OUT_DIR, exist_ok=True)
HEADERS = {
    "x-goog-api-key": "AIzaBOGUS_CLIENT_KEY_must_not_reach_routerai",
    "Content-Type": "application/json",
}
TIMEOUT = httpx.Timeout(float(os.environ.get("LIVE_TEST_TIMEOUT", "620")), connect=10.0)
fails = []


def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + (f" :: {str(extra)[:300]}" if extra and not cond else ""), flush=True)
    if not cond:
        fails.append(name)


def wait_proxy():
    parsed = urlparse(BASE)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    for _ in range(80):
        try:
            socket.create_connection((host, port), timeout=1).close()
            return True
        except OSError:
            time.sleep(0.25)
    return False


def save(name, data, mime):
    ext = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp", "image/svg+xml": "svg"}.get(mime, "bin")
    p = os.path.join(OUT_DIR, f"{name}.{ext}")
    with open(p, "wb") as f:
        f.write(data)
    return p


def decode_inline(part):
    blob = part.get("inlineData") or {}
    return blob.get("mimeType"), base64.b64decode(blob.get("data") or "")


def parse_sse(text):
    events = []
    for line in text.splitlines():
        if line.startswith("data:"):
            raw = line[5:].strip()
            if raw and raw != "[DONE]":
                events.append(json.loads(raw))
    return events


def gen_nonstream(body):
    return httpx.post(BASE + "/models/gemini-nano-banana-3:generateContent", headers=HEADERS, json=body, timeout=TIMEOUT)


def inter_nonstream(body):
    return httpx.post(BASE + "/interactions", headers=HEADERS, json=body, timeout=TIMEOUT)


def inter_stream(body):
    events = []
    with httpx.stream("POST", BASE + "/interactions", headers=HEADERS, json=body, timeout=TIMEOUT) as r:
        status = r.status_code
        text = r.read().decode("utf-8", errors="replace")
    return status, parse_sse(text), text


def interaction_images(resp_json):
    imgs = []
    for step in resp_json.get("steps") or []:
        if step.get("type") == "model_output":
            for block in step.get("content") or []:
                if block.get("type") == "image":
                    imgs.append(block)
    return imgs


def image_info(data):
    im = Image.open(io.BytesIO(data))
    return im


def alpha_stats(im):
    if im.mode not in ("RGBA", "LA") and not (im.mode == "P" and "transparency" in im.info):
        return None
    a = im.convert("RGBA").getchannel("A")
    hist = a.histogram()
    total = im.width * im.height
    transparent = sum(hist[:8]) / total
    opaque = sum(hist[248:]) / total
    return {"transparent_frac": round(transparent, 4), "opaque_frac": round(opaque, 4)}


def run_text2img_gen():
    r = gen_nonstream({
        "contents": [{"role": "user", "parts": [{"text": "A photo of a red apple on a wooden table, simple composition."}]}],
        "generationConfig": {"responseModalities": ["TEXT", "IMAGE"], "imageConfig": {"aspectRatio": "16:9", "imageSize": "1K"}},
    })
    check("gen text2img HTTP 200", r.status_code == 200, r.text[:400])
    if r.status_code != 200:
        return None
    j = r.json()
    parts = j["candidates"][0]["content"]["parts"]
    inline = [p for p in parts if "inlineData" in p]
    check("gen text2img inlineData present", len(inline) >= 1, parts[:2])
    if not inline:
        return None
    mime, data = decode_inline(inline[0])
    im = image_info(data)
    info = {"w": im.width, "h": im.height, "mode": im.mode, "mime": mime, "bytes": len(data)}
    print("   image info:", info, "| other parts:", [p.get("text", "")[:60] for p in parts if "text" in p], flush=True)
    check("gen text2img mime is image", mime in ("image/jpeg", "image/png", "image/webp"), mime)
    check("gen text2img aspect ~16:9", abs(im.width / im.height - 16 / 9) < 0.08, info)
    check("gen text2img 1K scale", 1000 <= max(im.width, im.height) <= 1500, info)
    p = save("gen_apple_16x9", data, mime)
    print("   saved", p, flush=True)
    return {"path": p, "info": info}


def run_stream_gen():
    body = {
        "contents": [{"role": "user", "parts": [{"text": "A simple blue five-pointed star on a white background, flat icon."}]}],
        "generationConfig": {"responseModalities": ["TEXT", "IMAGE"], "imageConfig": {"aspectRatio": "1:1", "imageSize": "1K"}},
    }
    events = []
    with httpx.stream("POST", BASE + "/models/gemini-nano-banana-3:streamGenerateContent?alt=sse", headers=HEADERS, json=body, timeout=TIMEOUT) as r:
        status = r.status_code
        text = r.read().decode("utf-8", errors="replace")
    check("gen stream HTTP 200", status == 200, text[:300])
    events = parse_sse(text)
    inline = []
    for ev in events:
        for cand in ev.get("candidates", []):
            for part in cand.get("content", {}).get("parts", []):
                if "inlineData" in part:
                    inline.append(part)
    check("gen stream has inlineData chunk", len(inline) >= 1, f"events={len(events)}")
    if inline:
        mime, data = decode_inline(inline[0])
        im = image_info(data)
        info = {"w": im.width, "h": im.height, "mode": im.mode, "mime": mime, "bytes": len(data)}
        print("   stream image info:", info, flush=True)
        check("gen stream mime image", mime in ("image/jpeg", "image/png", "image/webp"), mime)
        check("gen stream aspect ~1:1", abs(im.width / im.height - 1.0) < 0.08, info)
        print("   saved", save("gen_star_stream_1x1", data, mime), flush=True)
    check("gen stream STOP finish seen", any("STOP" in json.dumps(e.get("candidates", [])) for e in events), text[-300:])


def run_inter_transparent():
    r = inter_nonstream({
        "model": "gemini-nano-banana-3",
        "input": "A simple brass key icon, flat vector style, centered, crisp silhouette edges, on a transparent background. No text.",
        "stream": False,
        "response_format": {"type": "image", "mime_type": "image/png", "aspect_ratio": "1:1", "image_size": "1K", "background": "transparent"},
    })
    check("inter transparent HTTP 200", r.status_code == 200, r.text[:400])
    if r.status_code != 200:
        return None
    j = r.json()
    imgs = interaction_images(j)
    check("inter transparent image block", len(imgs) >= 1, j.get("steps"))
    if not imgs:
        return None
    block = imgs[0]
    data = base64.b64decode(block["data"])
    im = image_info(data)
    stats = alpha_stats(im)
    info = {"w": im.width, "h": im.height, "mode": im.mode, "mime": block.get("mime_type"), "bytes": len(data), "alpha": stats}
    print("   transparent info:", info, flush=True)
    print("   output_image matches:", j.get("output_image") == block, flush=True)
    check("inter transparent mime png", block.get("mime_type") == "image/png", block.get("mime_type"))
    check("inter transparent RGBA/png", im.mode in ("RGBA", "LA", "P") and stats is not None, info)
    check("inter transparent has transparent pixels", stats is not None and stats["transparent_frac"] > 0.02, info)
    check("inter transparent output_image", j.get("output_image") == block)
    p = save("inter_key_transparent_1x1", data, "image/png")
    print("   saved", p, flush=True)
    return {"path": p, "data": data, "mime": "image/png", "info": info}


def run_inter_stream():
    status, events, text = inter_stream({
        "model": "gemini-nano-banana-3",
        "input": "A simple green leaf icon on a white background, flat vector style.",
        "stream": True,
        "response_format": {"type": "image", "aspect_ratio": "1:1", "image_size": "1K"},
    })
    check("inter stream HTTP 200", status == 200, text[:300])
    if status != 200:
        return
    types = [e.get("event_type") for e in events]
    img_deltas = [e for e in events if e.get("event_type") == "step.delta" and e.get("delta", {}).get("type") == "image"]
    completed = [e for e in events if e.get("event_type") == "interaction.completed"]
    print("   event types:", types, flush=True)
    check("inter stream image delta", len(img_deltas) >= 1, types)
    check("inter stream completed", len(completed) == 1 and completed[0]["interaction"]["status"] == "completed", completed)
    if img_deltas:
        d = img_deltas[0]["delta"]
        data = base64.b64decode(d.get("data") or "")
        im = image_info(data)
        info = {"w": im.width, "h": im.height, "mode": im.mode, "mime": d.get("mime_type"), "bytes": len(data)}
        print("   stream delta image:", info, flush=True)
        check("inter stream delta has step index", isinstance(img_deltas[0].get("index"), int), img_deltas[0].get("index"))
        check("inter stream delta mime image", d.get("mime_type") in ("image/jpeg", "image/png", "image/webp"), d.get("mime_type"))
        check("inter stream delta 1:1", abs(im.width / im.height - 1.0) < 0.08, info)
        print("   saved", save("inter_leaf_stream_1x1", data, d.get("mime_type") or "image/png"), flush=True)


def run_inter_layers(src):
    if not src:
        check("inter layers skipped (no source)", False)
        return None
    body = {
        "model": "gemini-nano-banana-3",
        "input": [
            {"type": "image", "mime_type": src["mime"], "data": base64.b64encode(src["data"]).decode()},
            {"type": "text", "text": "Decompose this image into separate layers: one clean inpainted background layer, then one layer per object (the key) on a transparent background. Keep every layer at the exact original position and canvas size."},
        ],
        "stream": False,
        "generation_config": {"image_config": {"task": "layers"}, "thinking_level": "low"},
        "response_format": {"type": "image", "mime_type": "image/png", "aspect_ratio": "1:1", "image_size": "1K"},
    }
    t0 = time.time()
    r = inter_nonstream(body)
    print(f"   layers elapsed {time.time()-t0:.1f}s status {r.status_code}", flush=True)
    check("inter layers HTTP 200", r.status_code == 200, r.text[:400])
    if r.status_code != 200:
        return None
    j = r.json()
    imgs = interaction_images(j)
    print("   layers count:", len(imgs), "status:", j.get("status"), "usage:", j.get("usage"), flush=True)
    check("inter layers >= 2 images", len(imgs) >= 2, len(imgs))
    layers = []
    for i, block in enumerate(imgs):
        data = base64.b64decode(block["data"])
        im = image_info(data)
        stats = alpha_stats(im)
        mime = block.get("mime_type")
        p = save(f"layer_{i}", data, mime or "image/png")
        layers.append({"path": p, "mime": mime, "w": im.width, "h": im.height, "mode": im.mode, "alpha": stats})
        print(f"   layer {i}: mime={mime} {im.width}x{im.height} mode={im.mode} alpha={stats} -> {p}", flush=True)
    check("inter layers all same size as base", all(l["w"] == src["info"]["w"] and l["h"] == src["info"]["h"] for l in layers), layers)
    check("inter layers have png/alpha layers", sum(1 for l in layers if l["alpha"] is not None) >= 1, layers)
    return layers


def run_inter_upscale(src):
    if not src:
        check("inter upscale skipped (no source)", False)
        return
    body = {
        "model": "gemini-nano-banana-3",
        "input": [{"type": "image", "mime_type": src["mime"], "data": base64.b64encode(src["data"]).decode()}],
        "stream": False,
        "generation_config": {"image_config": {"task": "upscale"}},
        "response_format": {"type": "image", "mime_type": "image/png", "image_size": "2K"},
    }
    t0 = time.time()
    r = inter_nonstream(body)
    print(f"   upscale elapsed {time.time()-t0:.1f}s status {r.status_code}", flush=True)
    check("inter upscale HTTP 200", r.status_code == 200, r.text[:400])
    if r.status_code != 200:
        return
    j = r.json()
    imgs = interaction_images(j)
    check("inter upscale one image", len(imgs) == 1, len(imgs))
    if not imgs:
        return
    block = imgs[0]
    data = base64.b64decode(block["data"])
    im = image_info(data)
    info = {"w": im.width, "h": im.height, "mode": im.mode, "mime": block.get("mime_type")}
    print("   upscale info:", info, "base:", src["info"]["w"], "x", src["info"]["h"], flush=True)
    check("inter upscale ~2x", im.width >= src["info"]["w"] * 1.8 and im.height >= src["info"]["h"] * 1.8, info)
    check("inter upscale square", abs(im.width / im.height - 1.0) < 0.05, info)
    print("   saved", save("inter_key_upscaled_2K", data, block.get("mime_type") or "image/png"), flush=True)


def run_inter_mask(src):
    if not src:
        check("inter mask skipped (no source)", False)
        return
    base_im = Image.open(src["path"]).convert("RGB")
    w, h = base_im.size
    # Маска: белая область справа (перерисовывается), чёрное — сохраняется.
    mask = Image.new("RGB", (w, h), "black")
    ImageDraw.Draw(mask).rectangle([int(w * 0.62), int(h * 0.15), int(w * 0.95), int(h * 0.85)], fill="white")
    mask_buf = io.BytesIO()
    mask.save(mask_buf, format="PNG")
    mask_b64 = base64.b64encode(mask_buf.getvalue()).decode()
    body = {
        "model": "gemini-nano-banana-3",
        "input": [
            {"type": "image", "mime_type": src["mime"], "data": base64.b64encode(src["data"]).decode(),
             "annotations": [{"type": "image_metadata", "reference_type": "base_image"}]},
            {"type": "image", "mime_type": "image/png", "data": mask_b64,
             "annotations": [{"type": "image_metadata", "reference_type": "mask"}]},
            {"type": "text", "text": "In the editable white area, add a small bright blue ceramic cup. Keep the rest of the image completely unchanged."},
        ],
        "stream": False,
        "response_format": {"type": "image", "mime_type": "image/png"},
    }
    t0 = time.time()
    r = inter_nonstream(body)
    print(f"   mask elapsed {time.time()-t0:.1f}s status {r.status_code}", flush=True)
    check("inter mask HTTP 200", r.status_code == 200, r.text[:400])
    if r.status_code != 200:
        return
    j = r.json()
    imgs = interaction_images(j)
    check("inter mask returns image", len(imgs) == 1, len(imgs))
    if not imgs:
        return
    block = imgs[0]
    data = base64.b64decode(block["data"])
    out_im = Image.open(io.BytesIO(data)).convert("RGB")
    print("   saved", save("inter_mask_edit", data, block.get("mime_type") or "image/png"), flush=True)
    check("inter mask same size", out_im.size == base_im.size, (out_im.size, base_im.size))
    a = np.asarray(base_im, dtype=np.int16)
    b = np.asarray(out_im, dtype=np.int16)
    diff = np.abs(a - b).mean(axis=2)
    mx0, mx1 = int(w * 0.62), int(w * 0.95)
    my0, my1 = int(h * 0.15), int(h * 0.85)
    mask_np = np.zeros((h, w), dtype=bool)
    mask_np[my0:my1, mx0:mx1] = True
    left = diff[:, : int(w * 0.55)]
    inside = diff[my0:my1, mx0:mx1]
    outside = diff[~mask_np]
    print(f"   diff mean: inside={inside.mean():.2f} left={left.mean():.2f} outside={outside.mean():.2f} max_inside={inside.max():.0f}", flush=True)
    check("inter mask edited inside mask", inside.mean() > 4 or inside.max() > 40, f"inside={inside.mean():.2f}")
    check("inter mask preserved outside", outside.mean() < max(6.0, inside.mean() * 0.5 + 2), f"outside={outside.mean():.2f} inside={inside.mean():.2f}")


def run_inter_svg():
    body = {
        "model": "gemini-nano-banana-3",
        "input": "A simple flat geometric icon of a coffee cup with steam, minimal shapes, clean vector style.",
        "stream": False,
        "response_modalities": ["text", "image"],
        "generation_config": {"image_config": {"task": "svg_layering"}, "thinking_level": "low"},
        "response_format": {"type": "image", "aspect_ratio": "1:1"},
    }
    t0 = time.time()
    r = inter_nonstream(body)
    print(f"   svg elapsed {time.time()-t0:.1f}s status {r.status_code}", flush=True)
    check("inter svg HTTP 200", r.status_code == 200, r.text[:400])
    if r.status_code != 200:
        return
    j = r.json()
    imgs = interaction_images(j)
    print("   svg images:", [(b.get("mime_type"), len(base64.b64decode(b.get("data") or ""))) for b in imgs], flush=True)
    svg = [b for b in imgs if "svg" in (b.get("mime_type") or "")]
    png = [b for b in imgs if (b.get("mime_type") or "") != "image/svg+xml" and b.get("data")]
    check("inter svg returns svg+xml block", len(svg) >= 1, [b.get("mime_type") for b in imgs])
    if svg:
        txt = base64.b64decode(svg[0]["data"]).decode("utf-8", errors="replace")
        check("inter svg content has <svg", "<svg" in txt.lower(), txt[:120])
        print("   saved", save("inter_svg_task", base64.b64decode(svg[0]["data"]), "image/svg+xml"), flush=True)
    check("inter svg returns preview image", len(png) >= 1, [b.get("mime_type") for b in imgs])


TESTS = ["text2img_gen", "stream_gen", "transparent", "stream_inter", "layers", "upscale", "mask", "svg"]

if __name__ == "__main__":
    check("proxy reachable", wait_proxy())
    selected = sys.argv[1:] or TESTS
    ctx = {}
    if "text2img_gen" in selected:
        ctx["apple"] = run_text2img_gen()
    if "stream_gen" in selected:
        run_stream_gen()
    src = None
    if "transparent" in selected:
        src = run_inter_transparent()
    if "stream_inter" in selected:
        run_inter_stream()
    if "layers" in selected:
        run_inter_layers(src)
    if "upscale" in selected:
        run_inter_upscale(src)
    if "mask" in selected:
        ctx_mask = ctx.get("apple")
        if ctx_mask:
            # перечитываем байты из файла (apple сохранён)
            with open(ctx_mask["path"], "rb") as f:
                data = f.read()
            run_inter_mask({"path": ctx_mask["path"], "data": data, "mime": "image/jpeg" if ctx_mask["path"].endswith(".jpg") else "image/png", "info": ctx_mask["info"]})
        else:
            check("inter mask skipped (no apple)", False)
    if "svg" in selected:
        run_inter_svg()
    print()
    print("FAILED:", fails if fails else "none")
    sys.exit(1 if fails else 0)
