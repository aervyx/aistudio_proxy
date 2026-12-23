import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ["ROUTERAI_API_KEY"] = "test-server-key"
os.environ["ROUTERAI_BASE_URL"] = "http://upstream.invalid/api/v1"

import proxy  # noqa: E402

fails = []


def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + (f" :: {str(extra)[:300]}" if extra and not cond else ""))
    if not cond:
        fails.append(name)


PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M/wHwAF/gL+X1kQ3wAAAABJRU5ErkJggg=="
JPG = "/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAAgGBgcGBQgHBwcJCQgKDBQNDAsLDBkSEw8UHRofHh0aHBwcJC4nICIsIxwcKDcpLDAxNDQ0Hyc5PTgyPC4zNDL/wAALCAABAAEBAREA/8QAFAABAAAAAAAAAAAAAAAAAAAACf/EABQQAQAAAAAAAAAAAAAAAAAAAAD/2gAIAQEAAD8AKp//2Q=="

# ---------- model aliases ----------
check("alias nano-banana-3", proxy.resolve_model_name("gemini-nano-banana-3") == "google/gemini-nano-banana-3")
check("alias nano-banana-2.1", proxy.resolve_model_name("gemini-nano-banana-2.1") == "google/gemini-nano-banana-2.1")
check("alias 3-pro-image", proxy.resolve_model_name("gemini-3-pro-image") == "google/gemini-3-pro-image")
check("alias pro preview", proxy.resolve_model_name("nano-banana-pro-preview") == "google/gemini-3-pro-image-preview")
check("alias flash image", proxy.resolve_model_name("gemini-3.1-flash-image") == "google/gemini-3.1-flash-image")
check("alias 2.5 image", proxy.resolve_model_name("gemini-2.5-flash-image") == "google/gemini-2.5-flash-image")
check("alias gemini 1.5 unknown prefix", proxy.resolve_model_name("gemini-x-image") == "google/gemini-x-image")

# ---------- generateContent request mapping ----------
gen_body = {
    "contents": [{"role": "user", "parts": [{"text": "A red circle"}]}],
    "generationConfig": {
        "responseModalities": ["TEXT", "IMAGE"],
        "imageConfig": {"aspectRatio": "16:9", "imageSize": "2K"},
    },
}
p = proxy.gemini_to_openai_payload(gen_body, "google/gemini-nano-banana-3", stream=False)
check("gen modalities image", p.get("modalities") == ["image", "text"], p)
check(
    "gen image_config aspect/size",
    p.get("image_config") == {"aspect_ratio": "16:9", "image_size": "2K"},
    p.get("image_config"),
)

gen_body2 = {
    "contents": [{"role": "user", "parts": [{"text": "Sticker, transparent"}]}],
    "generationConfig": {
        "responseModalities": ["IMAGE"],
        "imageConfig": {"aspect_ratio": "1:1", "image_size": "4k", "background": "transparent"},
    },
}
p2 = proxy.gemini_to_openai_payload(gen_body2, "google/gemini-nano-banana-3", stream=False)
check("gen image_config snake+4k+bg", p2.get("image_config") == {
    "aspect_ratio": "1:1", "image_size": "4K", "background": "transparent"
}, p2.get("image_config"))
check("gen modalities snake", p2.get("modalities") == ["image", "text"], p2.get("modalities"))

gen_body3 = {
    "contents": [{"role": "user", "parts": [{"text": "Decompose into layers"}]}],
    "generationConfig": {
        "responseModalities": ["TEXT", "IMAGE"],
        "imageConfig": {"task": "layers", "imageSize": "2K", "aspectRatio": "3:4"},
    },
}
p3 = proxy.gemini_to_openai_payload(gen_body3, "google/gemini-nano-banana-3", stream=False)
check("gen task layers", p3.get("image_config") == {
    "aspect_ratio": "3:4", "image_size": "2K", "task": "layers"
}, p3.get("image_config"))

# image config alone implies image modalities
p3b = proxy.gemini_to_openai_payload(
    {"contents": [{"role": "user", "parts": [{"text": "x"}]}],
     "generationConfig": {"imageConfig": {"aspectRatio": "1:1"}}},
    "google/gemini-nano-banana-3", stream=False,
)
check("gen imageConfig alone -> modalities", p3b.get("modalities") == ["image", "text"], p3b)

# plain text request must not get image fields
plain = proxy.gemini_to_openai_payload(
    {"contents": [{"role": "user", "parts": [{"text": "hi"}]}]},
    "google/gemini-3.8-flash", stream=False,
)
check("plain no modalities", "modalities" not in plain and "image_config" not in plain, plain)

# unknown task/background are ignored, not passed
weird = proxy.gemini_to_openai_payload(
    {"contents": [{"role": "user", "parts": [{"text": "x"}]}],
     "generationConfig": {"responseModalities": ["IMAGE"], "imageConfig": {"task": "bogus", "aspectRatio": "16:9"}}},
    "google/gemini-nano-banana-3", stream=False,
)
check("weird task dropped", weird.get("image_config") == {"aspect_ratio": "16:9"}, weird.get("image_config"))

# top-level mask passthrough (generateContent)
mask_obj = {"image_url": {"url": f"data:image/png;base64,{PNG}"}}
pm = proxy.gemini_to_openai_payload(
    {"contents": [{"role": "user", "parts": [{"text": "x"}]}], "mask": mask_obj,
     "generationConfig": {"responseModalities": ["IMAGE"], "imageConfig": {"task": "layers"}}},
    "google/gemini-nano-banana-3", stream=False,
)
check("gen mask passthrough", pm.get("mask") == mask_obj, pm.get("mask"))

# input image editing (inlineData -> image_url)
edit_body = {
    "contents": [{"role": "user", "parts": [
        {"inlineData": {"mimeType": "image/png", "data": PNG}},
        {"text": "Make it blue"},
    ]}],
    "generationConfig": {"responseModalities": ["TEXT", "IMAGE"]},
}
pe = proxy.gemini_to_openai_payload(edit_body, "google/gemini-nano-banana-3", stream=False)
user_parts = pe["messages"][0]["content"]
check("edit input image kept", user_parts[0]["type"] == "image_url" and user_parts[0]["image_url"]["url"].endswith(PNG), user_parts)
check("edit text kept", user_parts[1] == {"type": "text", "text": "Make it blue"}, user_parts)

# ---------- generateContent response mapping ----------
resp_data = {
    "id": "rai-1",
    "choices": [{
        "index": 0,
        "message": {
            "role": "assistant",
            "content": None,
            "images": [
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{PNG}"}},
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{JPG}"}},
            ],
        },
        "finish_reason": "stop",
    }],
    "usage": {"prompt_tokens": 10, "completion_tokens": 100, "total_tokens": 110},
}
g = proxy.openai_to_gemini_response(resp_data, "gemini-nano-banana-3")
parts = g["candidates"][0]["content"]["parts"]
check("gen resp two image parts", len(parts) == 2, parts)
check("gen resp inlineData png", parts[0] == {"inlineData": {"mimeType": "image/png", "data": PNG}}, parts[0])
check("gen resp inlineData jpeg", parts[1] == {"inlineData": {"mimeType": "image/jpeg", "data": JPG}}, parts[1])
check("gen resp finish STOP", g["candidates"][0].get("finishReason") == "STOP", g["candidates"][0])

resp_text_img = {
    "choices": [{
        "message": {
            "role": "assistant",
            "content": "Here you go",
            "images": [{"image_url": {"url": f"data:image/png;base64,{PNG}"}}],
        },
        "finish_reason": "stop",
    }],
}
g2 = proxy.openai_to_gemini_response(resp_text_img, "gemini-nano-banana-3")
parts2 = g2["candidates"][0]["content"]["parts"]
check("gen resp text+image", parts2 == [
    {"text": "Here you go"},
    {"inlineData": {"mimeType": "image/png", "data": PNG}},
], parts2)

resp_alt = {
    "choices": [{
        "message": {
            "role": "assistant",
            "content": [{"type": "text", "text": "hi"}],
            "images": [
                {"b64_json": PNG, "media_type": "image/png"},
                {"url": "https://cdn.example.com/out.webp"},
            ],
        },
        "finish_reason": "stop",
    }],
}
g3 = proxy.openai_to_gemini_response(resp_alt, "gemini-nano-banana-3")
parts3 = g3["candidates"][0]["content"]["parts"]
check("gen resp b64_json alt", parts3[1] == {"inlineData": {"mimeType": "image/png", "data": PNG}}, parts3)
check("gen resp remote url -> fileData",
      parts3[2] == {"fileData": {"mimeType": "image/webp", "fileUri": "https://cdn.example.com/out.webp"}}, parts3)

# ---------- Interactions request mapping ----------
inter_body = {
    "model": "gemini-nano-banana-3",
    "input": "A brass compass icon",
    "response_format": {
        "type": "image",
        "mime_type": "image/png",
        "aspect_ratio": "1:1",
        "image_size": "2K",
        "background": "transparent",
    },
}
ip = proxy.interactions_to_openai_payload(inter_body, "google/gemini-nano-banana-3", stream=False)
check("inter response_format image -> modalities", ip.get("modalities") == ["image", "text"], ip)
check("inter image_config", ip.get("image_config") == {
    "aspect_ratio": "1:1", "image_size": "2K", "background": "transparent"
}, ip.get("image_config"))
check("inter image no response_format passed", "response_format" not in ip, ip)

inter_layers = {
    "model": "gemini-nano-banana-3",
    "input": [
        {"type": "image", "mime_type": "image/png", "data": PNG},
        {"type": "text", "text": "Decompose into layers"},
    ],
    "generation_config": {"thinking_level": "high"},
    "response_format": {"type": "image", "mime_type": "image/png", "aspect_ratio": "3:4", "image_size": "2K"},
}
il = proxy.interactions_to_openai_payload(inter_layers, "google/gemini-nano-banana-3", stream=True)
check("inter layers image_config", il.get("image_config") == {"aspect_ratio": "3:4", "image_size": "2K"}, il)
check("inter layers reasoning_effort", il.get("reasoning_effort") == "high", il)
user_content = il["messages"][0]["content"]
check("inter layers input image", il["messages"][0]["role"] == "user" and user_content[0]["type"] == "image_url", il["messages"])
check("inter layers input text", user_content[1] == {"type": "text", "text": "Decompose into layers"}, user_content)

inter_task = {
    "model": "gemini-nano-banana-3",
    "input": "x",
    "generation_config": {"image_config": {"task": "layers", "image_size": "4K"}},
}
it = proxy.interactions_to_openai_payload(inter_task, "google/gemini-nano-banana-3", stream=False)
check("inter gen image_config task+size+modalities",
      it.get("image_config") == {"image_size": "4K", "task": "layers"} and it.get("modalities") == ["image", "text"], it)

# Gemini task svg_layering -> RouterAI task svg
inter_svg = {
    "model": "gemini-nano-banana-3",
    "input": "Poster",
    "response_modalities": ["text", "image"],
    "generation_config": {"image_config": {"task": "svg_layering"}, "thinking_level": "medium"},
    "response_format": {"type": "image", "aspect_ratio": "3:4", "image_size": "2K"},
}
isvg = proxy.interactions_to_openai_payload(inter_svg, "google/gemini-nano-banana-3", stream=False)
check("inter svg_layering -> svg", isvg.get("image_config", {}).get("task") == "svg", isvg.get("image_config"))
check("inter svg image_config merged", isvg.get("image_config") == {"aspect_ratio": "3:4", "image_size": "2K", "task": "svg"}, isvg.get("image_config"))
check("inter top-level response_modalities -> modalities", isvg.get("modalities") == ["image", "text"], isvg.get("modalities"))

inter_rm_only = {
    "model": "gemini-nano-banana-3",
    "input": "Draw",
    "response_modalities": ["image"],
}
irm = proxy.interactions_to_openai_payload(inter_rm_only, "google/gemini-nano-banana-3", stream=False)
check("inter response_modalities alone -> modalities", irm.get("modalities") == ["image", "text"], irm)

# json schema response_format still works (top-level too)
json_body = {
    "model": "gemini-3.8-flash",
    "input": "json",
    "response_format": {"type": "json_schema", "json_schema": {"name": "x", "schema": {"type": "object"}}},
}
ij = proxy.interactions_to_openai_payload(json_body, "google/gemini-3.8-flash", stream=False)
check("inter json_schema top-level kept", ij.get("response_format") == json_body["response_format"], ij)
check("inter json_schema no modalities", "modalities" not in ij, ij)

# mask extraction: mask image goes to payload.mask, base image stays in messages
mask_body = {
    "model": "gemini-nano-banana-3",
    "input": [
        {"type": "image", "mime_type": "image/png", "data": PNG,
         "annotations": [{"type": "image_metadata", "reference_type": "base_image"}]},
        {"type": "image", "mime_type": "image/png", "data": JPG,
         "annotations": [{"type": "image_metadata", "reference_type": "mask"}]},
        {"type": "text", "text": "Replace the cup"},
    ],
    "response_format": {"type": "image", "mime_type": "image/png"},
}
im = proxy.interactions_to_openai_payload(mask_body, "google/gemini-nano-banana-3", stream=False)
check("inter mask extracted", im.get("mask") == {"image_url": {"url": f"data:image/png;base64,{JPG}"}}, im.get("mask"))
mc = im["messages"][0]["content"]
check("inter mask removed from message", len([p for p in mc if p["type"] == "image_url"]) == 1, mc)
check("inter mask base image kept", mc[0]["image_url"]["url"].endswith(PNG), mc)

# input as list of bare content blocks with mask annotation
mask_bare = {
    "model": "gemini-nano-banana-3",
    "input": [
        {"type": "image", "mime_type": "image/png", "data": PNG},
        {"type": "image", "mime_type": "image/png", "data": JPG,
         "annotations": [{"reference_type": "mask"}]},
        {"type": "text", "text": "Edit"},
    ],
    "response_format": {"type": "image"},
}
imb = proxy.interactions_to_openai_payload(mask_bare, "google/gemini-nano-banana-3", stream=False)
check("inter bare mask extracted", imb.get("mask") == {"image_url": {"url": f"data:image/png;base64,{JPG}"}}, imb.get("mask"))
check("inter bare mask kept base", imb["messages"][0]["content"][0]["image_url"]["url"].endswith(PNG), imb["messages"])

# ---------- Interactions response mapping ----------
inter_resp = {
    "id": "rai-2",
    "choices": [{
        "index": 0,
        "message": {
            "role": "assistant",
            "content": "Layers below",
            "images": [
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{PNG}"}},
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{JPG}"}},
            ],
        },
        "finish_reason": "stop",
    }],
    "usage": {"prompt_tokens": 30, "completion_tokens": 2000, "total_tokens": 2030},
}
ir = proxy.openai_to_interaction_response(inter_resp, "gemini-nano-banana-3")
check("inter resp completed", ir.get("status") == "completed", ir.get("status"))
out_step = next((s for s in ir["steps"] if s["type"] == "model_output"), None)
check("inter resp model_output exists", out_step is not None, ir["steps"])
oc = out_step["content"] if out_step else []
check("inter resp text block", oc[0] == {"type": "text", "text": "Layers below"}, oc)
check("inter resp image blocks", oc[1:] == [
    {"type": "image", "mime_type": "image/png", "data": PNG},
    {"type": "image", "mime_type": "image/png", "data": JPG},
], oc)
check("inter resp output_image set", ir.get("output_image") == {"type": "image", "mime_type": "image/png", "data": PNG}, ir.get("output_image"))

# image-only response (content null)
inter_img_only = {
    "choices": [{"message": {"role": "assistant", "content": None,
                             "images": [{"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{JPG}"}}]},
                 "finish_reason": "stop"}],
}
io = proxy.openai_to_interaction_response(inter_img_only, "gemini-nano-banana-3")
ostep = next((s for s in io["steps"] if s["type"] == "model_output"), None)
check("inter image-only model_output", ostep == {
    "type": "model_output", "content": [{"type": "image", "mime_type": "image/jpeg", "data": JPG}]
}, ostep)
check("inter image-only output_image", io.get("output_image") == {"type": "image", "mime_type": "image/jpeg", "data": JPG}, io.get("output_image"))

# text request response unchanged: no spurious image blocks
txt = proxy.openai_to_interaction_response(
    {"choices": [{"message": {"role": "assistant", "content": "hello"}, "finish_reason": "stop"}]},
    "gemini-3.8-flash",
)
check("inter text resp unchanged", txt["steps"] == [{"type": "model_output", "content": [{"type": "text", "text": "hello"}]}], txt["steps"])
check("inter text resp no output_image", "output_image" not in txt, txt)

# embedded upstream error handling (HTTP 200 with {"error": ...})
check("embedded error no_image -> 502", proxy.embedded_upstream_error(
    {"error": {"code": "no_image", "message": "No image"}}) == (502, {"code": 502, "message": "No image", "status": "no_image"}))
check("embedded error content_filter -> 400", proxy.embedded_upstream_error(
    {"error": {"code": "content_filter", "message": "Blocked"}}) == (400, {"code": 400, "message": "Blocked", "status": "content_filter"}))
check("embedded error normal response -> None", proxy.embedded_upstream_error({"choices": []}) is None)
up = proxy.upstream_http_error(400, json.dumps({"error": {"message": "Invalid aspect_ratio value", "type": "invalid_request_error"}}))
check("upstream_http_error status/message", up.status_code == 400 and json.loads(up.body) == {
    "error": {"code": 400, "message": "Invalid aspect_ratio value", "status": "invalid_request_error"}
}, up.body)

# decomposition prompt with input image infers task=layers; explicit task is preserved
decompose = "Decompose this anime character illustration into 4 separate full-canvas registered RGBA layers."
def _layer_body(task=None):
    gen = {"thinking_level": "high"}
    if task:
        gen["image_config"] = {"task": task}
    return {
        "input": [
            {"type": "image", "mime_type": "image/png", "data": PNG},
            {"type": "text", "text": decompose},
        ],
        "response_format": {"type": "image", "image_size": "1K", "aspect_ratio": "3:4"},
        "generation_config": gen,
    }
lp = proxy.interactions_to_openai_payload(_layer_body(), "google/gemini-nano-banana-3", False)
check("decompose infers task layers", lp.get("image_config") == {"aspect_ratio": "3:4", "image_size": "1K", "task": "layers"}, lp)
lp2 = proxy.interactions_to_openai_payload(_layer_body("upscale"), "google/gemini-nano-banana-3", False)
check("decompose explicit task kept", lp2.get("image_config") == {"aspect_ratio": "3:4", "image_size": "1K", "task": "upscale"}, lp2)
no_img = {"input": decompose, "response_format": {"type": "image", "image_size": "1K"}}
lp3 = proxy.interactions_to_openai_payload(no_img, "google/gemini-nano-banana-3", False)
check("decompose text-only no inference", lp3.get("image_config") == {"image_size": "1K"}, lp3)

print()
print("FAILED:", fails if fails else "none")
sys.exit(1 if fails else 0)
