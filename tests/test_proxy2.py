import json, os, time, sys
import httpx

BASE = os.environ.get("PROXY_URL", "http://127.0.0.1:8765").rstrip("/")
c = httpx.Client(timeout=180)

def show(title, r, limit=600):
    print(f"\n=== {title} ===")
    print("HTTP", r.status_code, r.headers.get("content-type"))
    print(r.text[:limit])

# wait for server
for _ in range(60):
    try:
        c.get(BASE + "/v1beta/models")
        break
    except Exception:
        time.sleep(0.2)

fails = []

def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + ((" | " + extra) if extra and not cond else ""))
    if not cond:
        fails.append(name)

# 1. models list + single model + unknown model
r = c.get(BASE + "/v1beta/models")
check("GET /models 200", r.status_code == 200 and len(r.json()["models"]) > 100)
r = c.get(BASE + "/v1beta/models/gemini-3.5-flash")
check("GET model 200", r.status_code == 200 and r.json()["name"] == "models/gemini-3.5-flash", r.text[:200])
r = c.get(BASE + "/v1beta/models/google/gemini-3.5-flash")
check("GET model with prefix 200", r.status_code == 200, r.text[:200])
r = c.get(BASE + "/v1beta/models/gemini-2.5-flash")
check("GET mapped model 200", r.status_code == 200, r.text[:200])
r = c.get(BASE + "/v1beta/models/does-not-exist")
check("GET unknown model 404", r.status_code == 404, r.text[:200])

# 2. default mapped models work
for m in ["gemini-2.5-flash", "gemini-2.5-pro", "gemini-3.8-flash", "gemini-3.5-flash"]:
    body = {"contents": [{"role": "user", "parts": [{"text": "Reply with exactly: OK"}]}],
            "generationConfig": {"maxOutputTokens": 512}}
    r = c.post(BASE + f"/v1beta/models/{m}:generateContent", json=body)
    ok = r.status_code == 200
    text = ""
    if ok:
        try:
            d = r.json()
            text = "".join(p.get("text", "") for p in d["candidates"][0]["content"]["parts"]).strip()
        except Exception as e:
            ok = False
    check(f"generateContent {m}", ok and "OK" in text, r.text[:300])

# 3. client bogus Google key must not override server key (ALLOW_CLIENT_TOKEN default false)
body = {"contents": [{"role": "user", "parts": [{"text": "Reply with exactly: OK"}]}],
        "generationConfig": {"maxOutputTokens": 300}}
r = c.post(BASE + "/v1beta/models/gemini-3.5-flash:generateContent",
           headers={"X-Goog-Api-Key": "AIzaFAKE_GOOGLE_KEY"}, json=body)
check("bogus client key ignored, server key used", r.status_code == 200, r.text[:200])
r = c.post(BASE + "/v1beta/models/gemini-3.5-flash:generateContent?key=AIzaFAKE_GOOGLE_KEY", json=body)
check("bogus ?key= ignored, server key used", r.status_code == 200, r.text[:200])

# 4. streaming basic + modelVersion normalized
t0 = time.time()
events = []
with c.stream("POST", BASE + "/v1beta/models/gemini-3.5-flash:streamGenerateContent?alt=sse", json=body) as r:
    check("stream status 200 + sse", r.status_code == 200 and "text/event-stream" in r.headers.get("content-type", ""))
    for line in r.iter_lines():
        if line.startswith("data:"):
            events.append(json.loads(line[5:].strip()))
text = "".join(p.get("text", "") for e in events for cand in e.get("candidates", []) for p in cand["content"]["parts"])
check("stream text OK", "OK" in text, str(text)[:100])
check("stream modelVersion normalized", all(e.get("modelVersion") == "gemini-3.5-flash" for e in events), str([e.get("modelVersion") for e in events]))
check("stream has usage", any("usageMetadata" in e for e in events))

# 5. stream error returns real HTTP status
bad = {"contents": [{"role": "user", "parts": [{"text": "hi"}]}]}
r = c.post(BASE + "/v1beta/models/nonexistent-model-xyz:streamGenerateContent?alt=sse", json=bad)
check("stream upstream error -> 4xx JSON", r.status_code >= 400 and "application/json" in r.headers.get("content-type", ""), f"{r.status_code} {r.text[:150]}")

# 6. tool roundtrip WITHOUT functionResponse.id (standard Gemini)
tools = [{
    "functionDeclarations": [{
        "name": "get_weather",
        "description": "Get current weather for a city",
        "parameters": {
            "type": "OBJECT",
            "properties": {"city": {"type": "STRING"}},
            "required": ["city"],
        },
    }]
}]
fc_body = {
    "contents": [{"role": "user", "parts": [{"text": "What is the weather in Moscow right now? Use the tool."}]}],
    "tools": tools,
    "toolConfig": {"functionCallingConfig": {"mode": "ANY", "allowedFunctionNames": ["get_weather"]}},
    "generationConfig": {"maxOutputTokens": 500},
}
r = c.post(BASE + "/v1beta/models/gemini-3.5-flash:generateContent", json=fc_body)
d = r.json()
check("tool call returned", r.status_code == 200 and any("functionCall" in p for p in d["candidates"][0]["content"]["parts"]), r.text[:300])
model_content = d["candidates"][0]["content"]
follow = {
    "contents": [
        {"role": "user", "parts": [{"text": "What is the weather in Moscow right now? Use the tool."}]},
        model_content,
        {"role": "user", "parts": [{"functionResponse": {"name": "get_weather", "response": {"temp": 5, "condition": "cloudy"}}}]},
    ],
    "tools": tools,
    "generationConfig": {"maxOutputTokens": 400},
}
r2 = c.post(BASE + "/v1beta/models/gemini-3.5-flash:generateContent", json=follow)
d2 = r2.json()
parts2 = d2.get("candidates", [{}])[0].get("content", {}).get("parts", [])
text2 = "".join(p.get("text", "") for p in parts2)
has_fc2 = any("functionCall" in p for p in parts2)
check("tool roundtrip no-id uses result (no repeat call)", r2.status_code == 200 and not has_fc2 and ("cloudy" in text2.lower() or "5" in text2), r2.text[:400])
print("  roundtrip text:", text2[:160])

# 7. structured output
so_body = {
    "contents": [{"role": "user", "parts": [{"text": "Give a person: name John, age 30"}]}],
    "generationConfig": {
        "responseMimeType": "application/json",
        "responseSchema": {
            "type": "OBJECT",
            "propertyOrdering": ["name", "age"],
            "properties": {"name": {"type": "STRING"}, "age": {"type": "INTEGER"}, "nick": {"type": "STRING", "nullable": True}},
            "required": ["name", "age"],
        },
        "maxOutputTokens": 300,
    },
}
r = c.post(BASE + "/v1beta/models/gemini-3.5-flash:generateContent", json=so_body)
ok_json = False
txt = ""
if r.status_code == 200:
    txt = "".join(p.get("text", "") for p in r.json()["candidates"][0]["content"]["parts"])
    try:
        parsed = json.loads(txt)
        ok_json = parsed.get("name") == "John" and parsed.get("age") == 30
    except Exception:
        ok_json = False
check("responseSchema returns valid JSON", ok_json, txt[:200])

# 8. thinkingConfig includeThoughts (non-stream + stream)
think_body = {
    "contents": [{"role": "user", "parts": [{"text": "Solve 17*23 step by step. Think carefully."}]}],
    "generationConfig": {"maxOutputTokens": 700, "thinkingConfig": {"includeThoughts": True, "thinkingBudget": 2048}},
}
r = c.post(BASE + "/v1beta/models/gemini-3.5-flash:generateContent", json=think_body)
parts = r.json().get("candidates", [{}])[0].get("content", {}).get("parts", []) if r.status_code == 200 else []
thought_parts = [p for p in parts if p.get("thought") is True]
text_parts = [p for p in parts if not p.get("thought")]
check("thinking non-stream returns thought + answer", bool(thought_parts) and bool(text_parts), r.text[:300])
events = []
with c.stream("POST", BASE + "/v1beta/models/gemini-3.5-flash:streamGenerateContent?alt=sse", json=think_body) as r:
    for line in r.iter_lines():
        if line.startswith("data:"):
            events.append(json.loads(line[5:].strip()))
s_thought = any(p.get("thought") is True for e in events for cand in e.get("candidates", []) for p in cand["content"]["parts"])
s_text = any(p.get("text") and not p.get("thought") for e in events for cand in e.get("candidates", []) for p in cand["content"]["parts"])
check("thinking stream returns thought + answer", s_thought and s_text, f"thought={s_thought} text={s_text}")

# thinking disabled -> no thought parts even with includeThoughts
think_off = {
    "contents": [{"role": "user", "parts": [{"text": "Solve 17*23 step by step."}]}],
    "generationConfig": {"maxOutputTokens": 400, "thinkingConfig": {"includeThoughts": True, "thinkingBudget": 0}},
}
r = c.post(BASE + "/v1beta/models/gemini-3.5-flash:generateContent", json=think_off)
parts = r.json().get("candidates", [{}])[0].get("content", {}).get("parts", []) if r.status_code == 200 else []
check("thinkingBudget=0 yields no thoughts", not any(p.get("thought") for p in parts), r.text[:200])

# 9. countTokens
r = c.post(BASE + "/v1beta/models/gemini-3.5-flash:countTokens", json={"contents": [{"role": "user", "parts": [{"text": "Hello world, count my tokens please."}]}]})
check("countTokens 200 + totalTokens", r.status_code == 200 and r.json().get("totalTokens", 0) > 0, r.text[:200])

# 10. malformed JSON -> 400
r = c.post(BASE + "/v1beta/models/gemini-3.5-flash:generateContent", content=b"{not json", headers={"Content-Type": "application/json"})
check("malformed JSON -> 400", r.status_code == 400, r.text[:200])

print("\nFAILS:", fails or "none")
sys.exit(1 if fails else 0)
