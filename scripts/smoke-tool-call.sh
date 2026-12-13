#!/usr/bin/env bash
# Checks that the `qwen-research` model really makes tool calls (not just chat).
# Usage: bash scripts/smoke-tool-call.sh [model]   -> prints PASS/FAIL, exit 0/1
set -euo pipefail
MODEL=${1:-qwen-research}
PORT=${PORT:-11434}

kubectl -n llm port-forward svc/ollama "$PORT:11434" >/dev/null 2>&1 &
PF=$!
trap 'kill $PF 2>/dev/null || true' EXIT
for _ in $(seq 1 20); do curl -fsS "http://127.0.0.1:$PORT/" >/dev/null 2>&1 && break; sleep 0.5; done

body=$(cat <<JSON
{"model": "$MODEL", "think": false, "stream": false,
 "messages": [{"role": "user", "content": "What's the weather in Paris?"}],
 "tools": [{"type": "function", "function": {
   "name": "get_weather", "description": "Get current weather for a city",
   "parameters": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}}}]}
JSON
)
resp=$(curl -fsS --max-time 600 "http://127.0.0.1:$PORT/api/chat" -d "$body")
python3 - "$resp" <<'PY'
import json, sys
r = json.loads(sys.argv[1])
calls = (r.get("message") or {}).get("tool_calls") or []
ok = bool(calls) and calls[0]["function"]["name"] == "get_weather" \
     and "paris" in json.dumps(calls[0]["function"]["arguments"]).lower()
print("PASS" if ok else "FAIL")
if not ok:
    print(json.dumps(r.get("message"), indent=2)[:1500])
sys.exit(0 if ok else 1)
PY
