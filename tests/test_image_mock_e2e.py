import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ["ROUTERAI_API_KEY"] = "test-server-key"
os.environ["ROUTERAI_BASE_URL"] = "http://127.0.0.1:8782/api/v1"

PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M/wHwAF/gL+X1kQ3wAAAABJRU5ErkJggg=="
JPG = "/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAAgGBgcGBQgHBwcJCQgKDBQNDAsLDBkSEw8UHRofHh0aHBwcJC4nICIsIxwcKDcpLDAxNDQ0Hyc5PTgyPC4zNDL/wAALCAABAAEBAREA/8QAFAABAAAAAAAAAAAAAAAAAAAACf/EABQQAQAAAAAAAAAAAAAAAAAAAAD/2gAIAQEAAD8AKp//2Q=="

RECORDS = []


def data_urls(body):
    modalities = body.get("modalities") or []
    if "image" not in modalities:
        return []
    image_cfg = body.get("image_config") or {}
    png = {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{PNG}"}}
    jpg = {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{JPG}"}}
    if image_cfg.get("task") == "layers":
        return [png, jpg]
    if image_cfg.get("background") == "transparent":
        return [png]
    return [png]


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("content-length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        RECORDS.append({"path": self.path, "auth": self.headers.get("authorization"), "body": body})
        stream = bool(body.get("stream"))
        raw_body = json.dumps(body, ensure_ascii=False)
        marker_error = "TRIGGER_HTTP200_ERROR" in raw_body
        marker_filter = "TRIGGER_CONTENT_FILTER" in raw_body
        marker_400 = "TRIGGER_HTTP400" in raw_body

        if marker_error or marker_filter or marker_400:
            if marker_400:
                status, err = 400, {
                    "message": "Invalid aspect_ratio value",
                    "type": "invalid_request_error",
                    "code": "invalid_request_error",
                }
            elif marker_filter:
                status, err = 200, {"code": "content_filter", "message": "Blocked by content filter"}
            else:
                status, err = 200, {"code": "no_image", "message": "No image generated"}
            if stream:
                chunk = "data: " + json.dumps({"error": err}) + "\n\n"
                payload = chunk.encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            payload = json.dumps({"error": err}).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return

        images = data_urls(body)
        wants_image = "modalities" in body
        text = "Generated image" if wants_image else "pong"
        usage = {"prompt_tokens": 7, "completion_tokens": 21, "total_tokens": 28}

        if not stream:
            msg = {"role": "assistant", "content": text}
            if images:
                msg["images"] = images
            resp = {
                "id": "mock-1",
                "choices": [{"index": 0, "message": msg, "finish_reason": "stop"}],
                "usage": usage,
            }
            payload = json.dumps(resp).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return

        chunks = [
            ": PROCESSING\n",
            "data: " + json.dumps({"id": "mock-1", "choices": [{"index": 0, "delta": {"role": "assistant", "content": text}}]}) + "\n",
        ]
        for img in images:
            chunks.append(
                "data: "
                + json.dumps({"id": "mock-1", "choices": [{"index": 0, "delta": {"images": [img]}}]})
                + "\n"
            )
        chunks.append(
            "data: "
            + json.dumps({"id": "mock-1", "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}], "usage": usage})
            + "\n"
        )
        chunks.append("data: [DONE]\n")
        payload = ("\n".join(chunks) + "\n").encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


server = ThreadingHTTPServer(("127.0.0.1", 8782), Handler)
threading.Thread(target=server.serve_forever, daemon=True).start()

from fastapi.testclient import TestClient  # noqa: E402

import proxy  # noqa: E402

client = TestClient(proxy.app)
HEADERS = {"x-goog-api-key": "AIzaBOGUS_CLIENT_KEY", "Content-Type": "application/json"}
fails = []


def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + (f" :: {str(extra)[:400]}" if extra and not cond else ""))
    if not cond:
        fails.append(name)


# 1. generateContent non-stream text-to-image
r = client.post(
    "/v1beta/models/gemini-nano-banana-3:generateContent",
    headers=HEADERS,
    json={
        "contents": [{"role": "user", "parts": [{"text": "A red circle"}]}],
        "generationConfig": {"responseModalities": ["TEXT", "IMAGE"], "imageConfig": {"aspectRatio": "16:9", "imageSize": "2K"}},
    },
)
check("gen non-stream 200", r.status_code == 200, r.text)
parts = r.json()["candidates"][0]["content"]["parts"] if r.status_code == 200 else []
check("gen non-stream returns inlineData png",
      {"inlineData": {"mimeType": "image/png", "data": PNG}} in parts, parts)
rec = RECORDS[-1]
check("upstream auth is server key", rec["auth"] == "Bearer test-server-key", rec["auth"])
check("upstream no client key leak", "AIzaBOGUS" not in json.dumps(rec), rec["auth"])
check("upstream payload modalities", rec["body"].get("modalities") == ["image", "text"], rec["body"])
check("upstream payload image_config",
      rec["body"].get("image_config") == {"aspect_ratio": "16:9", "image_size": "2K"}, rec["body"])
check("upstream model resolved", rec["body"].get("model") == "google/gemini-nano-banana-3", rec["body"].get("model"))
check("upstream path", rec["path"] == "/api/v1/chat/completions", rec["path"])

# 2. generateContent stream
r = client.post(
    "/v1beta/models/gemini-nano-banana-3:streamGenerateContent?alt=sse",
    headers=HEADERS,
    json={
        "contents": [{"role": "user", "parts": [{"text": "A red circle"}]}],
        "generationConfig": {"responseModalities": ["TEXT", "IMAGE"]},
    },
)
stream_parts = []
for line in r.text.splitlines():
    if line.startswith("data: "):
        obj = json.loads(line[6:])
        for cand in obj.get("candidates", []):
            stream_parts.extend(cand["content"]["parts"])
check("gen stream 200", r.status_code == 200, r.text[:300])
check("gen stream has text part", {"text": "Generated image"} in stream_parts, stream_parts)
check("gen stream has inlineData part",
      {"inlineData": {"mimeType": "image/png", "data": PNG}} in stream_parts, stream_parts)
check("gen stream finishReason", any('"finishReason": "STOP"' in line or '"finishReason":"STOP"' in line for line in r.text.splitlines()), r.text[:500])

# 3. generateContent layers (multiple images)
r = client.post(
    "/v1beta/models/gemini-nano-banana-3:generateContent",
    headers=HEADERS,
    json={
        "contents": [{"role": "user", "parts": [
            {"inlineData": {"mimeType": "image/png", "data": PNG}},
            {"text": "Decompose into layers"},
        ]}],
        "generationConfig": {"responseModalities": ["TEXT", "IMAGE"],
                             "imageConfig": {"task": "layers", "aspectRatio": "3:4", "imageSize": "2K"}},
    },
)
parts = r.json()["candidates"][0]["content"]["parts"] if r.status_code == 200 else []
if r.status_code != 200:
    check("gen layers 200", False, r.text)
else:
    check("gen layers 200", True)
inline = [p["inlineData"] for p in parts if "inlineData" in p]
check("gen layers get 2 images", len(inline) == 2, inline)
check("gen layers image mimes", [i["mimeType"] for i in inline] == ["image/png", "image/jpeg"], inline)
rec = RECORDS[-1]
check("gen layers upstream task", rec["body"].get("image_config", {}).get("task") == "layers", rec["body"])
check("gen layers input image forwarded",
      any(isinstance(m.get("content"), list) and any(p.get("type") == "image_url" for p in m["content"])
          for m in rec["body"].get("messages", [])), rec["body"].get("messages"))

# 4. interactions non-stream image with transparent background
r = client.post(
    "/v1beta/interactions",
    headers=HEADERS,
    json={
        "model": "gemini-nano-banana-3",
        "input": "Sticker of a compass, transparent background",
        "stream": False,
        "response_format": {"type": "image", "mime_type": "image/png", "aspect_ratio": "1:1",
                            "image_size": "2K", "background": "transparent"},
    },
)
check("inter non-stream 200", r.status_code == 200, r.text[:300])
j = r.json() if r.status_code == 200 else {}
blocks = [b for s in j.get("steps", []) if s.get("type") == "model_output" for b in s.get("content", [])]
check("inter non-stream image block",
      {"type": "image", "mime_type": "image/png", "data": PNG} in blocks, blocks)
check("inter non-stream output_image",
      j.get("output_image") == {"type": "image", "mime_type": "image/png", "data": PNG}, j.get("output_image"))
rec = RECORDS[-1]
check("inter upstream modalities+image_config",
      rec["body"].get("modalities") == ["image", "text"]
      and rec["body"].get("image_config") == {"aspect_ratio": "1:1", "image_size": "2K", "background": "transparent"},
      rec["body"])
check("inter upstream no response_format", "response_format" not in rec["body"], rec["body"])

# 5. interactions stream (layers -> two image deltas)
r = client.post(
    "/v1beta/interactions",
    headers=HEADERS,
    json={
        "model": "gemini-nano-banana-3",
        "input": "Decompose into layers",
        "stream": True,
        "generation_config": {"image_config": {"task": "layers", "image_size": "2K"}},
    },
)
events = [json.loads(line[6:]) for line in r.text.splitlines() if line.startswith("data: ")]
img_deltas = [e for e in events if e.get("event_type") == "step.delta" and e.get("delta", {}).get("type") == "image"]
text_deltas = [e for e in events if e.get("event_type") == "step.delta" and e.get("delta", {}).get("type") == "text"]
completed = [e for e in events if e.get("event_type") == "interaction.completed"]
check("inter stream 200", r.status_code == 200, r.text[:300])
check("inter stream has text delta", any(d["delta"]["text"] == "Generated image" for d in text_deltas), events)
check("inter stream has 2 image deltas", len(img_deltas) == 2, img_deltas)
check("inter stream image delta shape",
      img_deltas and img_deltas[0]["delta"] == {"type": "image", "mime_type": "image/png", "data": PNG}, img_deltas[:1])
check("inter stream has completed", len(completed) == 1 and completed[0]["interaction"]["status"] == "completed", completed)
check("inter stream image step opened",
      any(e.get("event_type") == "step.start" and e.get("step", {}).get("type") == "model_output" for e in events), events)
check("inter stream image delta index matches step",
      img_deltas and img_deltas[0]["index"] == img_deltas[1]["index"], img_deltas)
rec = RECORDS[-1]
check("inter stream upstream image_config", rec["body"].get("image_config") == {"image_size": "2K", "task": "layers"}, rec["body"])
check("inter stream upstream modalities", rec["body"].get("modalities") == ["image", "text"], rec["body"])

# 6. interactions mask extraction through HTTP
r = client.post(
    "/v1beta/interactions",
    headers=HEADERS,
    json={
        "model": "gemini-nano-banana-3",
        "input": [
            {"type": "image", "mime_type": "image/png", "data": PNG,
             "annotations": [{"type": "image_metadata", "reference_type": "base_image"}]},
            {"type": "image", "mime_type": "image/png", "data": JPG,
             "annotations": [{"type": "image_metadata", "reference_type": "mask"}]},
            {"type": "text", "text": "Replace the object in white area"},
        ],
        "response_format": {"type": "image", "mime_type": "image/png"},
    },
)
check("inter mask 200", r.status_code == 200, r.text[:300])
rec = RECORDS[-1]
check("inter mask upstream mask field",
      rec["body"].get("mask") == {"image_url": {"url": f"data:image/png;base64,{JPG}"}}, rec["body"].get("mask"))
user_msgs = [m for m in rec["body"].get("messages", []) if m.get("role") == "user"]
check("inter mask upstream messages keep base only",
      len(user_msgs) == 1 and len([p for p in user_msgs[0]["content"] if p.get("type") == "image_url"]) == 1,
      user_msgs)

# 7. plain text regression via generateContent and interactions
r = client.post(
    "/v1beta/models/gemini-3.8-flash:generateContent",
    headers=HEADERS,
    json={"contents": [{"role": "user", "parts": [{"text": "ping"}]}]},
)
check("plain gen 200 pong", r.status_code == 200 and r.json()["candidates"][0]["content"]["parts"] == [{"text": "pong"}], r.text[:300])
rec = RECORDS[-1]
check("plain gen no modalities", "modalities" not in rec["body"] and "image_config" not in rec["body"], rec["body"])

r = client.post(
    "/v1beta/interactions",
    headers=HEADERS,
    json={"model": "gemini-3.8-flash", "input": "ping", "stream": True, "store": False},
)
check("plain inter stream 200", r.status_code == 200 and "step.delta" in r.text and "interaction.completed" in r.text, r.text[:300])
rec = RECORDS[-1]
check("plain inter no modalities", "modalities" not in rec["body"], rec["body"])

# 8. встроенная ошибка RouterAI с HTTP 200 в теле {"error": ...}
r = client.post(
    "/v1beta/interactions",
    headers=HEADERS,
    json={
        "model": "gemini-nano-banana-3",
        "input": "TRIGGER_HTTP200_ERROR",
        "response_format": {"type": "image", "mime_type": "image/png"},
    },
)
check("inter embedded no_image -> 502", r.status_code == 502, (r.status_code, r.text[:300]))
j = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
check("inter embedded error message", j.get("error", {}).get("message") == "No image generated", j)
check("inter embedded error code/status", j.get("error", {}).get("code") == 502 and j.get("error", {}).get("status") == "no_image", j)

r = client.post(
    "/v1beta/interactions",
    headers=HEADERS,
    json={"model": "gemini-nano-banana-3", "input": "TRIGGER_CONTENT_FILTER", "response_format": {"type": "image"}},
)
check("inter embedded content_filter -> 400", r.status_code == 400, (r.status_code, r.text[:300]))
j = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
check("inter embedded content_filter message", j.get("error", {}).get("message") == "Blocked by content filter", j)

r = client.post(
    "/v1beta/models/gemini-nano-banana-3:generateContent",
    headers=HEADERS,
    json={
        "contents": [{"role": "user", "parts": [{"text": "TRIGGER_HTTP200_ERROR"}]}],
        "generationConfig": {"responseModalities": ["TEXT", "IMAGE"]},
    },
)
check("gen embedded no_image -> 502", r.status_code == 502, (r.status_code, r.text[:300]))
j = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
check("gen embedded error message", j.get("error", {}).get("message") == "No image generated", j)

# 9. HTTP 4xx RouterAI: чистое сообщение и статус из JSON-тела
r = client.post(
    "/v1beta/interactions",
    headers=HEADERS,
    json={"model": "gemini-nano-banana-3", "input": "TRIGGER_HTTP400", "response_format": {"type": "image"}},
)
check("inter upstream 400 preserved", r.status_code == 400, (r.status_code, r.text[:300]))
j = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
check("inter upstream 400 message", j.get("error", {}).get("message") == "Invalid aspect_ratio value", j)
check("inter upstream 400 status tag", j.get("error", {}).get("status") == "invalid_request_error", j)

# 10. ошибка внутри SSE-потока
r = client.post(
    "/v1beta/interactions",
    headers=HEADERS,
    json={"model": "gemini-nano-banana-3", "input": "TRIGGER_HTTP200_ERROR", "stream": True},
)
events = [json.loads(line[6:]) for line in r.text.splitlines() if line.startswith("data: ")]
check(
    "inter stream error event",
    any(e.get("event_type") == "error" and e.get("error", {}).get("message") == "No image generated"
        and e.get("error", {}).get("code") == 502 for e in events),
    events,
)

r = client.post(
    "/v1beta/models/gemini-nano-banana-3:streamGenerateContent?alt=sse",
    headers=HEADERS,
    json={"contents": [{"role": "user", "parts": [{"text": "TRIGGER_CONTENT_FILTER"}]}]},
)
stream_events = [json.loads(line[6:]) for line in r.text.splitlines() if line.startswith("data: ")]
check(
    "gen stream error data",
    any(e.get("error", {}).get("message") == "Blocked by content filter"
        and e.get("error", {}).get("code") == 400 for e in stream_events),
    stream_events,
)

# 11. декомпозиция на слои только промптом: авто task=layers
layer_prompt = (
    "Decompose this anime character illustration into 4 separate full-canvas registered "
    "transparent RGBA PNG layers, preserving the EXACT painterly art style and pixel coordinates."
)
def layer_req(extra_gen_cfg=None, with_image=True):
    inp = [{"type": "text", "text": layer_prompt}]
    if with_image:
        inp.insert(0, {"type": "image", "mime_type": "image/png", "data": PNG})
    gen_cfg = {"thinking_level": "high"}
    if extra_gen_cfg:
        gen_cfg.update(extra_gen_cfg)
    return {
        "model": "gemini-nano-banana-3",
        "input": inp,
        "response_format": {"type": "image", "mime_type": "image/png", "image_size": "1K", "aspect_ratio": "3:4"},
        "generation_config": gen_cfg,
    }

r = client.post("/v1beta/interactions", headers=HEADERS, json=layer_req())
check("layer prompt 200", r.status_code == 200, r.text[:300])
j = r.json() if r.status_code == 200 else {}
blocks = [b for s in j.get("steps", []) if s.get("type") == "model_output" for b in s.get("content", [])]
check("layer prompt gets 2 image blocks", [b.get("mime_type") for b in blocks if b.get("type") == "image"] == ["image/png", "image/jpeg"], blocks)
rec = RECORDS[-1]
check(
    "layer prompt upstream task layers",
    rec["body"].get("image_config") == {"aspect_ratio": "3:4", "image_size": "1K", "task": "layers"},
    rec["body"].get("image_config"),
)
check("layer prompt modalities", rec["body"].get("modalities") == ["image", "text"], rec["body"].get("modalities"))

r = client.post("/v1beta/interactions", headers=HEADERS, json=layer_req({"image_config": {"task": "svg_layering"}}))
check("explicit task 200", r.status_code == 200, r.text[:300])
rec = RECORDS[-1]
check("explicit task preserved", rec["body"].get("image_config", {}).get("task") == "svg", rec["body"].get("image_config"))

r = client.post("/v1beta/interactions", headers=HEADERS, json=layer_req(with_image=False))
check("text-only layer prompt 200", r.status_code == 200, r.text[:300])
rec = RECORDS[-1]
check("text-only no task inference", rec["body"].get("image_config") == {"aspect_ratio": "3:4", "image_size": "1K"}, rec["body"].get("image_config"))

server.shutdown()
print()
print("FAILED:", fails if fails else "none")
sys.exit(1 if fails else 0)
