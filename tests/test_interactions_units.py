import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = Path(__file__).resolve().parent / "fixtures" / "capture_requests.jsonl"
sys.path.insert(0, str(ROOT))
os.environ.setdefault("ROUTERAI_API_KEY", "dummy")
import proxy  # noqa: E402

fails = []


def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + ((" :: " + str(extra)) if (extra and not cond) else ""))
    if not cond:
        fails.append(name)


lines = FIXTURE.read_text(encoding="utf-8").splitlines()
req0 = json.loads(lines[0])["body"]
req4 = None
for ln in lines:
    b = json.loads(ln)["body"]
    if b.get("model") == "gemini-3.8-flash" and any(s.get("type") == "function_result" for s in b.get("input", [])):
        req4 = b
        break

# --- 1. request with tools/system ---
p = proxy.interactions_to_openai_payload(req0, proxy.resolve_model_name(req0["model"]), stream=True)
check("req0 model resolved", p["model"] == "google/gemini-3.8-flash", p["model"])
check("req0 stream", p["stream"] is True)
check("req0 messages roles", [m["role"] for m in p["messages"]] == ["system", "user"])
check("req0 system text matches", p["messages"][0]["content"] == req0["system_instruction"])
check("req0 user text", p["messages"][1]["content"] == "Reply with exactly: pong")
check("req0 tools count", len(p.get("tools", [])) == 12, len(p.get("tools", [])))
names = [t["function"]["name"] for t in p["tools"]]
check("req0 tool names", "edit" in names and "glob" in names and "execute" in names, names)
glob_tool = next(t for t in p["tools"] if t["function"]["name"] == "glob")
check("req0 glob schema type", glob_tool["function"]["parameters"].get("type") == "object")
check("req0 max_tokens", p.get("max_tokens") == 65536, p.get("max_tokens"))
check("req0 no tool_choice", "tool_choice" not in p)
check("req0 no reasoning", "reasoning_effort" not in p)

# --- 2. tool follow-up ---
p4 = proxy.interactions_to_openai_payload(req4, "google/gemini-3.8-flash", stream=True)
roles = [m["role"] for m in p4["messages"]]
check("req4 roles", roles == ["system", "user", "assistant", "tool"], roles)
asst = p4["messages"][2]
check("req4 assistant content None", asst.get("content") is None, asst)
check("req4 assistant tool_calls len", len(asst.get("tool_calls", [])) == 1)
tc = asst["tool_calls"][0]
check("req4 tc id", tc["id"] == "call_test_1", tc)
check("req4 tc name", tc["function"]["name"] == "glob")
check("req4 tc args parsed json", json.loads(tc["function"]["arguments"]) == {"pattern": "*.py", "path": "."})
tool_msg = p4["messages"][3]
check("req4 tool_call_id", tool_msg["tool_call_id"] == "call_test_1")
check("req4 tool result text", "capture_server.py" in tool_msg["content"], tool_msg)

# --- 3. thought skipped, model_output + function_call merged ---
body = {
    "model": "gemini-3.8-flash",
    "input": [
        {"type": "user_input", "content": "hi"},
        {"type": "thought", "summary": [{"type": "text", "text": "thinking"}]},
        {"type": "model_output", "content": [{"type": "text", "text": "Let me check."}]},
        {"type": "function_call", "id": "c1", "name": "f", "arguments": {"a": 1}},
        {"type": "function_call", "id": "c2", "name": "g", "arguments": "{\"b\":2}"},
        {"type": "function_result", "call_id": "c1", "name": "f", "result": {"ok": True}},
        {"type": "function_result", "call_id": "c2", "name": "g", "result": [{"type": "text", "text": "line1"}, {"type": "text", "text": "line2"}]},
        {"type": "model_output", "content": [{"type": "text", "text": "Done"}]},
    ],
}
p3 = proxy.interactions_to_openai_payload(body, "google/gemini-3.8-flash", stream=False)
roles3 = [m["role"] for m in p3["messages"]]
check("merge roles", roles3 == ["user", "assistant", "tool", "tool", "assistant"], roles3)
check("merged assistant content", p3["messages"][1]["content"] == "Let me check.", p3["messages"][1])
check("merged assistant tool_calls", [t["id"] for t in p3["messages"][1]["tool_calls"]] == ["c1", "c2"])
check("tool result dict json", json.loads(p3["messages"][2]["content"]) == {"ok": True}, p3["messages"][2])
check("tool result blocks", p3["messages"][3]["content"] == "line1\nline2", p3["messages"][3])

# --- 4. function_result without call_id falls back to pending queue ---
body_q = {
    "input": [
        {"type": "user_input", "content": "x"},
        {"type": "function_call", "name": "f", "arguments": {}},
        {"type": "function_result", "name": "f", "result": "ok"},
    ]
}
pq = proxy.interactions_to_openai_payload(body_q, "m", stream=True)
call_id = pq["messages"][1]["tool_calls"][0]["id"]
check("fallback call id matches", pq["messages"][2]["tool_call_id"] == call_id, pq["messages"])

# --- 5. images / bare content ---
body_img = {
    "input": [
        {"type": "text", "text": "look"},
        {"type": "image", "data": "AAAA", "mime_type": "image/png"},
        {"type": "user_input", "content": [{"type": "text", "text": "second"}, {"type": "image", "uri": "https://example.com/a.jpg"}]},
    ]
}
pi = proxy.interactions_to_openai_payload(body_img, "m", stream=True)
check("bare content merged into one user msg", len(pi["messages"]) == 2, [m["role"] for m in pi["messages"]])
c0 = pi["messages"][0]["content"]
check("image data uri part", c0[0] == {"type": "text", "text": "look"} and c0[1]["image_url"]["url"] == "data:image/png;base64,AAAA", c0)
c1 = pi["messages"][1]["content"]
check("image uri part", c1[1]["image_url"]["url"] == "https://example.com/a.jpg", c1)

# plain string input
ps = proxy.interactions_to_openai_payload({"input": "hello"}, "m", stream=True)
check("string input", ps["messages"] == [{"role": "user", "content": "hello"}], ps["messages"])

# --- 6. tools & tool_choice ---
body_t = {
    "input": "hi",
    "tools": [
        {"type": "function", "name": "get_weather", "description": "d", "parameters": {"type": "OBJECT", "properties": {"city": {"type": "string", "nullable": True}}, "propertyOrdering": ["city"]}},
        {"type": "google_search"},
        {"type": "function", "function": {"name": "f2", "parameters": {"type": "object", "properties": {}}}},
    ],
    "generation_config": {"tool_choice": {"allowed_tools": {"mode": "any", "tools": ["get_weather"]}}, "thinking_level": "high", "thinking_summaries": "none", "temperature": 0.2, "top_p": 0.9, "seed": 7, "stop_sequences": ["END"]},
}
pt = proxy.interactions_to_openai_payload(body_t, "m", stream=True)
check("tools filtered/renamed", [t["function"]["name"] for t in pt["tools"]] == ["get_weather", "f2"], pt.get("tools"))
schema = pt["tools"][0]["function"]["parameters"]
check("schema sanitized", "propertyOrdering" not in schema and schema["type"] == "object" and schema["properties"]["city"]["type"] == ["string", "null"], schema)
check("tool_choice single", pt.get("tool_choice") == {"type": "function", "function": {"name": "get_weather"}}, pt.get("tool_choice"))
check("gen cfg mapped", pt.get("temperature") == 0.2 and pt.get("top_p") == 0.9 and pt.get("seed") == 7 and pt.get("stop") == ["END"], {k: pt.get(k) for k in ("temperature", "top_p", "seed", "stop")})
check("thinking level -> reasoning_effort", pt.get("reasoning_effort") == "high", pt.get("reasoning_effort"))
check("thinking_summaries none -> no thoughts", proxy.interaction_includes_thoughts(body_t) is False)
check("thinking_summaries auto -> thoughts", proxy.interaction_includes_thoughts({"generation_config": {"thinking_summaries": "auto"}}) is True)
check("tool_choice any string", proxy.interaction_tool_choice_to_openai({"allowed_tools": {"mode": "any"}}) == "required")
check("tool_choice none", proxy.interaction_tool_choice_to_openai("none") == "none")
check("xhigh mapped", proxy.interactions_to_openai_payload({"input": "x", "generation_config": {"thinking_level": "xhigh"}}, "m", True).get("reasoning_effort") == "high")
check("minimal mapped", proxy.interactions_to_openai_payload({"input": "x", "generation_config": {"thinking_level": "minimal"}}, "m", True).get("reasoning_effort") == "minimal")

# system_input
p_sys = proxy.interactions_to_openai_payload({"input": [
    {"type": "user_input", "content": "a"},
    {"type": "system_input", "content": [{"type": "text", "text": "be brief"}], "added_tools": [{"type": "function", "name": "late_tool", "parameters": {"type": "object", "properties": {}}}]},
    {"type": "user_input", "content": "b"},
]}, "m", True)
check("system_input role", [m["role"] for m in p_sys["messages"]] == ["user", "system", "user"], p_sys["messages"])
check("added_tools merged", [t["function"]["name"] for t in p_sys.get("tools", [])] == ["late_tool"], p_sys.get("tools"))

# --- 7. non-stream response conversion ---
data = {
    "id": "chatcmpl-1",
    "choices": [{
        "finish_reason": "tool_calls",
        "message": {
            "role": "assistant",
            "reasoning": "I should call glob.",
            "content": "",
            "tool_calls": [
                {"id": "call_a", "type": "function", "function": {"name": "glob", "arguments": "{\"pattern\":\"*.py\"}"}},
                {"id": "call_b", "type": "function", "function": {"name": "read", "arguments": "{}"}},
            ],
        },
    }],
    "usage": {"prompt_tokens": 100, "completion_tokens": 30, "total_tokens": 130, "completion_tokens_details": {"reasoning_tokens": 12}, "prompt_tokens_details": {"cached_tokens": 5}},
}
r = proxy.openai_to_interaction_response(data, "gemini-3.8-flash")
check("status requires_action", r["status"] == "requires_action", r["status"])
check("steps thought/output/fc", [s["type"] for s in r["steps"]] == ["thought", "function_call", "function_call"], r["steps"])
check("thought summary", r["steps"][0]["summary"][0]["text"] == "I should call glob.")
check("fc args object", r["steps"][1]["arguments"] == {"pattern": "*.py"} and r["steps"][1]["id"] == "call_a")
check("usage mapped", r["usage"] == {"total_input_tokens": 100, "total_cached_tokens": 5, "total_output_tokens": 18, "total_thought_tokens": 12, "total_tokens": 130}, r.get("usage"))
r2 = proxy.openai_to_interaction_response({"choices": [{"finish_reason": "length", "message": {"content": "abc"}}]}, "m")
check("length -> incomplete with model_output", r2["status"] == "incomplete" and [s["type"] for s in r2["steps"]] == ["model_output"], r2)
r3 = proxy.openai_to_interaction_response({"choices": [{"finish_reason": "stop", "message": {"content": "ok"}}]}, "m")
check("stop -> completed", r3["status"] == "completed")

# --- 8. model map ---
check("flash-lite-latest alias", proxy.resolve_model_name("gemini-flash-lite-latest") == "google/gemini-3.5-flash-lite")
check("flash-latest alias", proxy.resolve_model_name("gemini-flash-latest") == "~google/gemini-flash-latest")
check("pro-latest alias", proxy.resolve_model_name("gemini-pro-latest") == "~google/gemini-pro-latest")
check("gemini-4-carbon prefix", proxy.resolve_model_name("gemini-4-carbon") == "google/gemini-4-carbon")
check("gemini-2.5-flash alias", proxy.resolve_model_name("gemini-2.5-flash") == "~google/gemini-flash-latest")

print()
print("FAILED:", fails if fails else "none")
sys.exit(1 if fails else 0)
