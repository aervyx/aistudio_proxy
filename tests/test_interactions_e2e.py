import json
import os
import socket
import sys
import time
from urllib.parse import urlparse

import httpx

BASE = os.environ.get("PROXY_URL", "http://127.0.0.1:8770").rstrip("/") + "/v1beta"
TIMEOUT = httpx.Timeout(float(os.environ.get("LIVE_TEST_TIMEOUT", "180")), connect=10.0)
fails = []


def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + ((" :: " + str(extra)[:400]) if (extra and not cond) else ""))
    if not cond:
        fails.append(name)


_parsed = urlparse(BASE)
_host = _parsed.hostname or "127.0.0.1"
_port = _parsed.port or (443 if _parsed.scheme == "https" else 80)
for _ in range(80):
    try:
        socket.create_connection((_host, _port), timeout=1).close()
        break
    except OSError:
        time.sleep(0.25)

HEADERS = {"x-goog-api-key": "AIzaBOGUS_CLIENT_KEY_must_not_reach_routerai", "Content-Type": "application/json"}


def post_json(body, path="/interactions"):
    r = httpx.post(BASE + path, headers=HEADERS, json=body, timeout=TIMEOUT)
    return r


def stream_interactions(body, path="/interactions"):
    events = []
    raw_lines = []
    with httpx.stream("POST", BASE + path, headers=HEADERS, json=body, timeout=TIMEOUT) as r:
        status = r.status_code
        ctype = r.headers.get("content-type", "")
        buf = ""
        for chunk in r.iter_text():
            buf += chunk
            while "\n" in buf:
                line, buf = buf.split("\n", 1)
                line = line.rstrip("\r")
                raw_lines.append(line)
                if line.startswith("data:"):
                    raw = line[5:].strip()
                    if raw:
                        try:
                            events.append(json.loads(raw))
                        except json.JSONDecodeError:
                            events.append({"_bad_json": raw})
    return status, ctype, events, raw_lines


def validate_and_collect(events):
    """Эмулирует разбор SSE-событий Interactions в OpenCode (схема + state machine)."""
    errors = []
    steps = {}
    deltas = {}
    created_id = None
    completed = None
    terminal_seen = False
    for ev in events:
        if terminal_seen:
            errors.append("event after interaction.completed")
        et = ev.get("event_type")
        if et == "interaction.created":
            created_id = (ev.get("interaction") or {}).get("id")
            if not created_id:
                errors.append("created without id")
        elif et == "step.start":
            idx = ev.get("index")
            st = ev.get("step") or {}
            if idx is None or not isinstance(st.get("type"), str):
                errors.append(f"bad step.start: {ev}")
                continue
            if idx in steps:
                errors.append(f"duplicate step.start index {idx}")
            typ = st["type"]
            if typ == "function_call":
                if not st.get("id") or not st.get("name"):
                    errors.append(f"function_call requires id and name: {st}")
                if not isinstance(st.get("arguments", {}), dict):
                    errors.append(f"function_call arguments must be object: {st}")
            elif typ not in ("model_output", "thought"):
                errors.append(f"unsupported step type: {typ}")
            steps[idx] = st
            deltas[idx] = []
        elif et == "step.delta":
            idx = ev.get("index")
            d = ev.get("delta") or {}
            if idx not in steps:
                errors.append(f"delta for unknown step {idx}")
                continue
            typ = d.get("type")
            stype = steps[idx]["type"]
            if typ == "text" and stype == "model_output" and isinstance(d.get("text"), str):
                deltas[idx].append(d["text"])
            elif typ == "thought_summary" and stype == "thought" and isinstance((d.get("content") or {}).get("text"), str):
                deltas[idx].append(d["content"]["text"])
            elif typ == "arguments_delta" and stype == "function_call" and isinstance(d.get("arguments"), str):
                deltas[idx].append(d["arguments"])
            elif typ == "text_annotation_delta" and stype == "model_output":
                pass
            elif typ == "thought_signature" and stype == "thought":
                steps[idx]["signature"] = d.get("signature")
            else:
                errors.append(f"unsupported delta {typ} for step type {stype}")
        elif et == "step.stop":
            idx = ev.get("index")
            if idx not in steps:
                errors.append(f"step.stop for unknown step {idx}")
        elif et == "interaction.completed":
            completed = ev.get("interaction") or {}
            terminal_seen = True
            if not completed.get("id") or not completed.get("status"):
                errors.append(f"completed missing id/status: {ev}")
            if completed.get("status") not in ("completed", "requires_action", "incomplete", "requires_continuation"):
                errors.append(f"unexpected terminal status: {completed.get('status')}")
        elif et == "error":
            errors.append(f"error event: {ev.get('error')}")
        elif et in ("interaction.status_update", "unknown"):
            pass
        else:
            errors.append(f"unknown event_type: {et}")

    if not created_id:
        errors.append("no interaction.created")
    if completed is None:
        errors.append("no interaction.completed")

    summary = {"steps": [], "completed": completed, "created_id": created_id, "errors": errors}
    for idx in sorted(steps):
        st = steps[idx]
        text = "".join(deltas[idx])
        item = {"index": idx, "type": st["type"], "text": text}
        if st["type"] == "function_call":
            item["id"] = st["id"]
            item["name"] = st["name"]
            try:
                item["arguments"] = json.loads(text) if text else {}
            except json.JSONDecodeError:
                item["arguments"] = None
                errors.append(f"tool args not valid json: {text!r}")
        summary["steps"].append(item)
    return summary


# 1. non-stream simple
r = post_json({"model": "gemini-3.8-flash", "input": "Reply with exactly: pong", "stream": False})
check("non-stream status 200", r.status_code == 200, r.text[:400])
j = r.json() if r.status_code == 200 else {}
step_types = [s.get("type") for s in j.get("steps", [])]
texts = "".join(c.get("text", "") for s in j.get("steps", []) if s.get("type") == "model_output" for c in s.get("content", []))
check("non-stream completed", j.get("status") == "completed", j)
check("non-stream has text pong", "pong" in texts.lower(), texts)
check("non-stream usage", isinstance(j.get("usage"), dict) and j["usage"].get("total_tokens", 0) > 0, j.get("usage"))
print("   non-stream steps:", step_types, "| usage:", j.get("usage"))

# 2. stream simple
status, ctype, events, raw = stream_interactions({"model": "gemini-3.8-flash", "input": "Reply with exactly: pong", "stream": True})
s = validate_and_collect(events)
check("stream simple 200", status == 200, status)
check("stream simple content-type", "text/event-stream" in ctype, ctype)
check("stream simple schema valid", not s["errors"], s["errors"])
out_text = "".join(x["text"] for x in s["steps"] if x["type"] == "model_output")
check("stream simple text pong", "pong" in out_text.lower(), out_text)
check("stream simple completed", (s["completed"] or {}).get("status") == "completed", s["completed"])
check("stream simple usage", isinstance((s["completed"] or {}).get("usage"), dict), s["completed"])
print("   simple steps:", [(x["type"], x["text"][:40]) for x in s["steps"]], "| completed:", s["completed"])

# 3. stream with thinking high
# RouterAI периодически не присылает reasoning в стриме (thought-токены при этом есть в usage),
# поэтому делаем до 5 попыток, пока провайдер не отдаст thought-дельту.
think_req = {
    "model": "gemini-3.8-flash",
    "input": "What is 17*23? Answer with just the number.",
    "stream": True,
    "generation_config": {"thinking_level": "high", "thinking_summaries": "auto"},
}
for attempt in range(1, 6):
    status, ctype, events, raw = stream_interactions(think_req)
    s = validate_and_collect(events)
    has_thought = any(x["type"] == "thought" for x in s["steps"])
    if status == 200 and not s["errors"] and has_thought:
        break
    if attempt < 5:
        print(f"   thinking attempt {attempt}: no thought step yet, retrying")
check("stream thinking 200", status == 200, status)
check("stream thinking schema valid", not s["errors"], s["errors"])
thought_text = "".join(x["text"] for x in s["steps"] if x["type"] == "thought")
out_text = "".join(x["text"] for x in s["steps"] if x["type"] == "model_output")
check("stream thinking answer 391", "391" in out_text, out_text)
check("stream thinking has thought step", any(x["type"] == "thought" for x in s["steps"]), [(x["type"], len(x["text"])) for x in s["steps"]])
print("   thinking steps:", [(x["type"], len(x["text"])) for x in s["steps"]], "| thought preview:", thought_text[:120].replace("\n", " "))

# 3b. thinking_summaries none suppresses thought steps
status, ctype, events, raw = stream_interactions({
    "model": "gemini-3.8-flash",
    "input": "What is 12*12? Answer with just the number.",
    "stream": True,
    "generation_config": {"thinking_level": "low", "thinking_summaries": "none"},
})
s = validate_and_collect(events)
check("summaries none valid", not s["errors"] and status == 200, s["errors"])
check("summaries none no thought steps", not any(x["type"] == "thought" for x in s["steps"]), [x["type"] for x in s["steps"]])
check("summaries none answer 144", "144" in "".join(x["text"] for x in s["steps"] if x["type"] == "model_output"))

# 4. streaming tool call + follow-up
TOOLS = [
    {
        "type": "function",
        "name": "get_weather",
        "description": "Get current weather for a city",
        "parameters": {
            "type": "object",
            "properties": {"city": {"type": "string", "description": "City name"}},
            "required": ["city"],
        },
    }
]
tool_req = {
    "model": "gemini-3.8-flash",
    "input": [{"type": "user_input", "content": [{"type": "text", "text": "What is the weather in Paris right now? Use the get_weather tool."}]}],
    "stream": True,
    "store": False,
    "system_instruction": "You are a helpful assistant. Always use tools when asked about weather.",
    "tools": TOOLS,
    "generation_config": {"tool_choice": {"allowed_tools": {"mode": "any", "tools": ["get_weather"]}}},
}
status, ctype, events, raw = stream_interactions(tool_req)
s = validate_and_collect(events)
check("tool stream 200", status == 200, status)
check("tool stream schema valid", not s["errors"], s["errors"])
fc_steps = [x for x in s["steps"] if x["type"] == "function_call"]
check("tool stream function_call present", len(fc_steps) >= 1, s["steps"])
check("tool stream completed requires_action", (s["completed"] or {}).get("status") == "requires_action", s["completed"])
fc = fc_steps[0] if fc_steps else {}
check("tool stream args city Paris", isinstance(fc.get("arguments"), dict) and fc["arguments"].get("city") == "Paris", fc)
check("tool stream id/name", fc.get("id") and fc.get("name") == "get_weather", fc)
print("   tool call:", fc)

followup = {
    "model": "gemini-3.8-flash",
    "input": [
        {"type": "user_input", "content": [{"type": "text", "text": "What is the weather in Paris right now? Use the get_weather tool."}]},
        {"type": "function_call", "id": fc.get("id") or "call_x", "name": "get_weather", "arguments": fc.get("arguments") or {"city": "Paris"}},
        {"type": "function_result", "call_id": fc.get("id") or "call_x", "name": "get_weather", "result": {"temperature_c": 21, "condition": "sunny"}},
    ],
    "stream": True,
    "store": False,
    "system_instruction": "You are a helpful assistant. Always use tools when asked about weather.",
    "tools": TOOLS,
    "generation_config": {"thinking_summaries": "auto"},
}
status, ctype, events, raw = stream_interactions(followup)
s = validate_and_collect(events)
check("followup 200", status == 200, status)
check("followup schema valid", not s["errors"], s["errors"])
final_text = "".join(x["text"] for x in s["steps"] if x["type"] == "model_output")
check("followup completed", (s["completed"] or {}).get("status") == "completed", s["completed"])
check("followup mentions weather data", "21" in final_text and ("sunny" in final_text.lower() or "Paris" in final_text), final_text)
check("followup no repeated tool call", not any(x["type"] == "function_call" for x in s["steps"]), s["steps"])
print("   followup steps:", [(x["type"], x["text"][:80].replace("\n", " ")) for x in s["steps"]])

# 5. title-generation request (OpenCode asks flash-lite-latest with thinking minimal)
status, ctype, events, raw = stream_interactions({
    "model": "gemini-flash-lite-latest",
    "input": [{"type": "user_input", "content": [{"type": "text", "text": "Here is the first message of the conversation:\n\n<message>\nDebug proxy 501 errors\n</message>\n\nReply with only the title."}]}],
    "stream": True,
    "store": False,
    "system_instruction": "You name conversations. Reply with a short title only.",
    "generation_config": {"thinking_level": "minimal", "thinking_summaries": "auto"},
})
s = validate_and_collect(events)
check("title gen 200", status == 200, status)
check("title gen schema valid", not s["errors"], s["errors"])
title_text = "".join(x["text"] for x in s["steps"] if x["type"] == "model_output")
check("title gen nonempty", bool(title_text.strip()), s)
print("   title text:", title_text.strip()[:100])

# 6. unknown model -> HTTP error with Gemini-ish error JSON
r = post_json({"model": "gemini-does-not-exist-zzz", "input": "hi", "stream": True})
check("unknown model HTTP error", r.status_code >= 400, f"{r.status_code} {r.text[:200]}")
try:
    errj = r.json()
    check("unknown model error json", "error" in errj, errj)
except Exception:
    check("unknown model error json", False, r.text[:200])
print("   unknown model response:", r.status_code, r.text[:200].replace("\n", " "))

# 7. malformed json
r = httpx.post(BASE + "/interactions", headers=HEADERS, content=b"{not json", timeout=TIMEOUT)
check("malformed JSON 400", r.status_code == 400, r.status_code)

# 8. missing model
r = post_json({"input": "hi", "stream": True})
check("missing model 400", r.status_code == 400, r.status_code)

print()
print("FAILED:", fails if fails else "none")
sys.exit(1 if fails else 0)
