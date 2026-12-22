import json, os, sys, time
import httpx

BASE = os.environ.get("PROXY_URL", "http://127.0.0.1:8765").rstrip("/")
c = httpx.Client(timeout=180)

def show(title, r, limit=700):
    print(f"\n=== {title} ===")
    print("HTTP", r.status_code, r.headers.get("content-type"))
    print(r.text[:limit])

# 0. wait for server
for _ in range(50):
    try:
        r = c.get(BASE + "/v1beta/models")
        break
    except Exception:
        time.sleep(0.2)

# A. list models
show("A. GET models", r, 400)

# B. non-stream generateContent
body = {
    "contents": [{"role": "user", "parts": [{"text": "Reply with exactly: OK"}]}],
    "generationConfig": {"maxOutputTokens": 300},
}
r = c.post(BASE + "/v1beta/models/gemini-3.5-flash:generateContent", json=body)
show("B. generateContent gemini-3.5-flash", r, 900)

# B2. default mapped bad model
r = c.post(BASE + "/v1beta/models/gemini-2.5-flash:generateContent", json=body)
show("B2. generateContent gemini-2.5-flash (in default map)", r, 400)

# C. stream
t0 = time.time()
with c.stream("POST", BASE + "/v1beta/models/gemini-3.5-flash:streamGenerateContent?alt=sse", json=body) as r:
    print("\n=== C. streamGenerateContent ===")
    print("HTTP", r.status_code, r.headers.get("content-type"))
    n = 0
    for line in r.iter_lines():
        if line:
            n += 1
            if n <= 6:
                print(line[:300])
    print("non-empty lines:", n, "elapsed:", round(time.time() - t0, 2))

# D. function calling non-stream, then roundtrip
tools = [{
    "functionDeclarations": [{
        "name": "get_weather",
        "description": "Get current weather for a city",
        "parameters": {
            "type": "OBJECT",
            "properties": {"city": {"type": "STRING", "description": "City name"}},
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
show("D1. function calling generateContent", r, 1200)
try:
    data = r.json()
    fc_part = None
    for cand in data.get("candidates", []):
        for p in cand.get("content", {}).get("parts", []):
            if "functionCall" in p:
                fc_part = p
    print("parsed functionCall:", fc_part)
    if fc_part:
        model_content = data["candidates"][0]["content"]
        follow = {
            "contents": [
                {"role": "user", "parts": [{"text": "What is the weather in Moscow right now? Use the tool."}]},
                model_content,
                {"role": "user", "parts": [{"functionResponse": {"name": "get_weather", "response": {"temp": 5, "condition": "cloudy"}}}]},
            ],
            "tools": tools,
            "generationConfig": {"maxOutputTokens": 300},
        }
        r2 = c.post(BASE + "/v1beta/models/gemini-3.5-flash:generateContent", json=follow)
        show("D2. functionResponse roundtrip (no id in functionResponse)", r2, 900)
        # roundtrip WITH id
        if fc_part.get("functionCall", {}).get("id"):
            cid = fc_part["functionCall"]["id"]
            follow_id = json.loads(json.dumps(follow))
            follow_id["contents"][2]["parts"][0]["functionResponse"]["id"] = cid
            r3 = c.post(BASE + "/v1beta/models/gemini-3.5-flash:generateContent", json=follow_id)
            show("D3. functionResponse roundtrip (with id)", r3, 600)
except Exception as e:
    print("parse err", e)

# E. function calling stream
print("\n=== E. function calling stream ===")
try:
    with c.stream("POST", BASE + "/v1beta/models/gemini-3.5-flash:streamGenerateContent?alt=sse", json=fc_body) as r:
        print("HTTP", r.status_code)
        for line in r.iter_lines():
            if line:
                print(line[:500])
except Exception as e:
    print("ERR", e)

# F. client token behavior
print("\n=== F. client tokens ===")
r = c.post(BASE + "/v1beta/models/gemini-3.5-flash:generateContent",
           headers={"X-Goog-Api-Key": "AIzaFAKE_GOOGLE_KEY"},
           json={"contents": [{"role": "user", "parts": [{"text": "hi"}]}], "generationConfig": {"maxOutputTokens": 10}})
show("F1. bogus client key as X-Goog-Api-Key (ALLOW_CLIENT_TOKEN=true)", r, 300)
r = c.get(BASE + "/v1beta/models?key=AIzaFAKE_GOOGLE_KEY")
show("F2. bogus client key as ?key=", r, 300)

# G. structured output / generation config extras
print("\n=== G. responseMimeType/responseSchema ===")
so_body = {
    "contents": [{"role": "user", "parts": [{"text": "Give a person: name John, age 30"}]}],
    "generationConfig": {
        "responseMimeType": "application/json",
        "responseSchema": {"type": "OBJECT", "properties": {"name": {"type": "STRING"}, "age": {"type": "INTEGER"}}, "required": ["name", "age"]},
        "maxOutputTokens": 300,
    },
}
r = c.post(BASE + "/v1beta/models/gemini-3.5-flash:generateContent", json=so_body)
show("G. structured output", r, 800)
