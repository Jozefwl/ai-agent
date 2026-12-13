#!/usr/bin/env bash
# Runs one sandbox Job exactly as the Open WebUI tool would, prints its log, deletes it.
# Needs: kubectl, python3 with requirements-dev.txt installed (imports tools/sandbox_tool.py).
#
#   bash scripts/smoke-sandbox.sh python "print('hello')"
#   bash scripts/smoke-sandbox.sh document pdf
#   DEADLINE=20 bash scripts/smoke-sandbox.sh python "while True: pass"
set -euo pipefail
cd "$(dirname "$0")/.."
MODE=${1:?usage: smoke-sandbox.sh python CODE | document FORMAT}
ARG=${2:?missing CODE or FORMAT}
DEADLINE=${DEADLINE:-300}

manifest=$(MODE="$MODE" ARG="$ARG" DEADLINE="$DEADLINE" python3 - <<'PY'
import json, os, sys
sys.path.insert(0, "tools")
from sandbox_tool import Tools, build_job_manifest, make_job_name
v = Tools.Valves(deadline_seconds=int(os.environ["DEADLINE"]))
if os.environ["MODE"] == "python":
    env = {"MODE": "python", "CODE": os.environ["ARG"]}
else:
    env = {"MODE": "document", "DOC_NAME": "smoke", "DOC_FORMAT": os.environ["ARG"],
           "MARKDOWN": "# Smoke test\n\nHello from the **sandbox**.\n\n| a | b |\n|---|---|\n| 1 | 2 |\n"}
print(json.dumps(build_job_manifest(make_job_name("smoke"), "smoke", env, v)))
PY
)
name=$(python3 -c 'import json,sys; print(json.load(sys.stdin)["metadata"]["name"])' <<<"$manifest")
echo "job: ai-sandbox/$name"
echo "$manifest" | kubectl create -f - >/dev/null
trap 'kubectl -n ai-sandbox delete job "$name" --wait=false >/dev/null 2>&1 || true' EXIT

state=running
for _ in $(seq 1 $(( (DEADLINE + 60) / 2 ))); do
  state=$(kubectl -n ai-sandbox get job "$name" -o jsonpath='{range .status.conditions[?(@.status=="True")]}{.type}:{.reason}{" "}{end}')
  case "$state" in *Complete*|*Failed*) break;; esac
  sleep 2
done
echo "state: ${state:-running (gave up waiting)}"
echo "--- log ---"
kubectl -n ai-sandbox logs "job/$name" 2>/dev/null || echo "(no log)"
