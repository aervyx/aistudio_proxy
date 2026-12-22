import json, os, subprocess, sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import proxy  # noqa: E402

fails = []

def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + ((" | " + str(extra)) if extra and not cond else ""))
    if not cond:
        fails.append(name)

# payload with tool roundtrip (no ids)
body = {
    "contents": [
        {"role": "user", "parts": [{"text": "weather?"}]},
        {"role": "model", "parts": [{"functionCall": {"name": "get_weather", "args": {"city": "Moscow"}}}]},
        {"role": "user", "parts": [{"functionResponse": {"name": "get_weather", "response": {"temp": 5}}}]},
        {"role": "model", "parts": [{"functionCall": {"name": "get_weather", "args": {"city": "SPb"}}}, {"functionCall": {"name": "get_time", "args": {}}}]},
        {"role": "user", "parts": [
            {"functionResponse": {"name": "get_weather", "response": {"temp": 7}}},
            {"functionResponse": {"name": "get_time", "response": {"time": "12:00"}}},
        ]},
    ],
    "tools": [{"functionDeclarations": [{"name": "get_weather", "parameters": {"type": "OBJECT", "properties": {"city": {"type": "STRING"}}}}]}],
    "generationConfig": {
        "temperature": 0.2, "topP": 0.9, "topK": 20, "maxOutputTokens": 100,
        "candidateCount": 2, "seed": 7, "presencePenalty": 0.1, "frequencyPenalty": 0.2,
        "stopSequences": ["STOP"], "responseMimeType": "application/json",
        "responseSchema": {"type": "OBJECT", "propertyOrdering": ["a"], "properties": {"a": {"type": "STRING", "nullable": True}}, "required": ["a"]},
        "thinkingConfig": {"thinkingBudget": 4096, "includeThoughts": True},
    },
}
p = proxy.gemini_to_openai_payload(body, "google/gemini-3.5-flash", stream=False)
msgs = p["messages"]
print(json.dumps(p, ensure_ascii=False, indent=1)[:2500])
assistant1 = next(m for m in msgs if m["role"] == "assistant" and m.get("tool_calls"))
tool_msgs = [m for m in msgs if m["role"] == "tool"]
check("all tool msgs ids match assistant tool_calls", {m["tool_call_id"] for m in tool_msgs} <= {tc["id"] for m in msgs if m.get("tool_calls") for tc in m["tool_calls"]}, [m["tool_call_id"] for m in tool_msgs])
check("multiturn tool ids distinct", len({tc["id"] for m in msgs if m.get("tool_calls") for tc in m["tool_calls"]}) == 3)
check("mapped temperature/top_p/top_k/max_tokens", p.get("temperature") == 0.2 and p.get("top_p") == 0.9 and p.get("top_k") == 20 and p.get("max_tokens") == 100)
check("mapped n/seed/penalties/stop", p.get("n") == 2 and p.get("seed") == 7 and p.get("presence_penalty") == 0.1 and p.get("frequency_penalty") == 0.2 and p.get("stop") == ["STOP"])
rf = p.get("response_format", {})
schema = rf.get("json_schema", {}).get("schema", {})
check("response_format json_schema", rf.get("type") == "json_schema" and schema.get("properties", {}).get("a", {}).get("type") == ["string", "null"], rf)
check("propertyOrdering stripped", "propertyOrdering" not in json.dumps(schema))
check("thinkingBudget 4096 -> medium", p.get("reasoning_effort") == "medium", p.get("reasoning_effort"))
check("includeThoughts detected", proxy.should_include_thoughts(body) is True)

# no schema -> json_object
p2 = proxy.gemini_to_openai_payload({"contents": [], "generationConfig": {"responseMimeType": "application/json"}}, "m", False)
check("mime only -> json_object", p2.get("response_format") == {"type": "json_object"})
# budget 0 -> none ; level overrides
p3 = proxy.gemini_to_openai_payload({"contents": [], "generationConfig": {"thinkingConfig": {"thinkingBudget": 0}}}, "m", False)
check("budget 0 -> none", p3.get("reasoning_effort") == "none")
p4 = proxy.gemini_to_openai_payload({"contents": [], "generationConfig": {"thinkingConfig": {"thinkingLevel": "HIGH"}}}, "m", False)
check("thinkingLevel -> high", p4.get("reasoning_effort") == "high")
p5 = proxy.gemini_to_openai_payload({"contents": [], "generationConfig": {"thinkingConfig": {"thinkingBudget": -1}}}, "m", False)
check("budget -1 leaves default", "reasoning_effort" not in p5)

# model resolution
check("resolve legacy flash", proxy.resolve_model_name("gemini-2.5-flash") == "~google/gemini-flash-latest", proxy.resolve_model_name("gemini-2.5-flash"))
check("resolve legacy pro", proxy.resolve_model_name("gemini-2.5-pro") == "~google/gemini-pro-latest")
check("resolve unknown no slash -> google/", proxy.resolve_model_name("gemini-x") == "google/gemini-x")
check("resolve alias kept", proxy.resolve_model_name("~google/gemini-flash-latest") == "~google/gemini-flash-latest")

# response conversion with thoughts + tool call
resp = {
    "id": "x", "model": "whatever",
    "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "4", "reasoning": "thinking..."}}],
    "usage": {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3},
}
g = proxy.openai_to_gemini_response(resp, "gemini-3.5-flash", include_thoughts=True)
parts = g["candidates"][0]["content"]["parts"]
check("thoughts converted when enabled", parts[0] == {"text": "thinking...", "thought": True} and parts[1] == {"text": "4"}, parts)
g2 = proxy.openai_to_gemini_response(resp, "gemini-3.5-flash", include_thoughts=False)
check("thoughts hidden when disabled", g2["candidates"][0]["content"]["parts"] == [{"text": "4"}], g2)
check("modelVersion is requested model", g2["modelVersion"] == "gemini-3.5-flash")

# countTokens estimate
n = proxy.estimate_token_count({"contents": [{"role": "user", "parts": [{"text": "a" * 400}]}], "generationConfig": {"temperature": 0}})
check("estimate_token_count ~100", 95 <= n <= 110, n)

# token precedence in isolated subprocesses
code = r'''
import sys, json, os
sys.path.insert(0, os.environ["PROXY_TESTS_ROOT"])
import proxy
print(json.dumps({
    "server": bool(proxy.ROUTERAI_API_KEY),
    "none": proxy.extract_token(None, None, None),
    "xgoog": proxy.extract_token("AIzaFAKE", None, None),
    "key": proxy.extract_token(None, None, "client-key"),
    "bearer": proxy.extract_token(None, "Bearer client-key", None),
    "allow": proxy.ALLOW_CLIENT_TOKEN,
}))
'''
def run(env_extra):
    env = dict(os.environ)
    env.pop("ROUTERAI_API_KEY", None)
    env.pop("ROUTERAI_ALLOW_CLIENT_TOKEN", None)
    env["PROXY_TESTS_ROOT"] = str(ROOT)
    env.update(env_extra)
    out = subprocess.check_output([sys.executable, "-c", code], env=env, text=True)
    return json.loads(out.strip().splitlines()[-1])

a = run({"ROUTERAI_API_KEY": "server-key"})
check("default: server key wins over client", a["none"] == "server-key" and a["xgoog"] == "server-key" and a["key"] == "server-key" and a["allow"] is False, a)
b = run({})
check("no server key: client key fallback works", b["none"] is None and b["xgoog"] == "AIzaFAKE" and b["bearer"] == "client-key", b)
c = run({"ROUTERAI_API_KEY": "server-key", "ROUTERAI_ALLOW_CLIENT_TOKEN": "true"})
check("ALLOW_CLIENT_TOKEN=true: client key wins", c["xgoog"] == "AIzaFAKE" and c["none"] == "server-key", c)

print("\nFAILS:", fails or "none")
sys.exit(1 if fails else 0)
