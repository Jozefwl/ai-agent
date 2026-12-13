# ai-agent

A self-hosted research agent for a small Kubernetes (k3s) cluster. You give it a task in a chat page: "research X and write it up as a Word document". It searches the web, reads pages, runs Python in a throwaway sandbox, and attaches the finished `.docx`, `.pdf` or `.md` file to the chat.

Everything runs on your own nodes. Nothing is exposed outside the cluster.

```
 browser ──port-forward──▶ Open WebUI (ns ai, power: medium)
                              │  native tool calling
          ┌───────────────────┼──────────────────────────────┐
          ▼                   ▼                              ▼
   Ollama (ns llm,     SearXNG (ns llm,        Sandbox Jobs (ns ai-sandbox, power: medium)
   power: high, GPU)   power: medium)          one Job per tool call, deleted afterwards,
   Qwen3.5 4B, 16k ctx  search_web/fetch_url    internet only, no LAN/cluster access
```

| Piece | Where | Why |
|---|---|---|
| Ollama + model alias `agent` | `k8s/llm` | Model on the GPU node; unloads from the GPU after 5 idle minutes |
| SearXNG | `k8s/llm` | Private metasearch for `search_web` |
| Open WebUI | `k8s/ai` | Chat page, agent loop, built-in web search and page reading; egress locked to DNS, `llm` and the public internet |
| Sandbox tool | `tools/sandbox_tool.py` | `run_python` and `create_document`. Pasted into Open WebUI as a tool |
| Sandbox runner | `tools/sandbox_runner.py` | Runs inside each Job. Mounted from ConfigMap `sandbox-helpers` |
| Sandbox namespace | `k8s/ai-sandbox` | Pod Security `restricted`, internet-only egress, resource quota, Python libraries volume |

## Requirements

- A Kubernetes cluster (built for k3s) with:
  - a node labelled `power=high` that has an NVIDIA GPU (4 GB is enough) and the NVIDIA device plugin, so pods can request `nvidia.com/gpu`
  - a node labelled `power=medium` for everything else (about 2–3 GB RAM free)
  - the `local-path` StorageClass (default on k3s)
  - NetworkPolicy enforcement (default on k3s) and CoreDNS labelled `k8s-app=kube-dns`
- `kubectl` pointed at the cluster.
- For the tests and the sandbox smoke script: Python 3.10+ and `pip install -r requirements-dev.txt`.

Nodes labelled `power=low` are not used.

## Deploy

```bash
# 0. (only if migrating from an older llm-api install) remove its LiteLLM pieces
kubectl -n llm delete deploy/litellm svc/litellm cm/litellm-config cm/searxng-endpoint secret/litellm-master-key --ignore-not-found

# 1. secrets (random, never stored in git; see SECRETS.md)
bash scripts/create-secrets.sh          # or: powershell -File scripts\create-secrets.ps1
powershell -ExecutionPolicy Bypass -File .\scripts\create-secrets.ps1  # if running scripts is not allowed

# 2. preview, then apply everything
kubectl kustomize . | less
kubectl apply -k .

# 3. let Open WebUI reach the Kubernetes API through its network lock (reads the
#    API server address from the cluster; re-run if that address ever changes)
bash scripts/allow-apiserver.sh         # or: powershell -ExecutionPolicy Bypass -File scripts\allow-apiserver.ps1

# 4. wait for the pods and the one-time library install
kubectl -n llm rollout status deploy/ollama deploy/searxng
kubectl -n ai-sandbox wait --for=condition=complete job/pylibs-install --timeout=15m
kubectl -n ai rollout status deploy/open-webui --timeout=15m
kubectl get pods -A -o wide | grep -E "llm|ai"   # ollama on the power=high node, the rest on power=medium
```

### Model

```bash
kubectl -n llm exec deploy/ollama -- ollama pull hf.co/unsloth/Qwen3.5-4B-GGUF:Q4_K_M
kubectl -n llm exec deploy/ollama -- ollama create agent -f /modelfile/Modelfile
bash scripts/smoke-tool-call.sh          # must print PASS
```

If it fails twice, change `FROM` in `k8s/llm/ollama-modelfile.yaml` to `qwen3.5:4b`, re-apply, pull that model, run `ollama create` again and rerun the smoke test.

**Measure the context fit:**

```bash
kubectl -n llm exec deploy/ollama -- ollama run agent --verbose "Write 300 words about rivers."
kubectl -n llm exec deploy/ollama -- ollama ps
kubectl -n llm logs deploy/ollama | grep -iE "flash|kv_cache|offload"
```

- Keep `num_ctx 16384` while generation stays at or above 3 tok/s, even if `ollama ps` shows a CPU/GPU split.
- Otherwise drop to 12288, then 8192, and run `ollama create` again after each change.
- If the model won't load with the q8_0 cache, remove `OLLAMA_KV_CACHE_TYPE`.
- Write the numbers into the comment in `ollama-modelfile.yaml`.

### Sandbox checks

```bash
bash scripts/smoke-sandbox.sh python "import docx, pandas, typst; print('libs ok')"     # libs ok
bash scripts/smoke-sandbox.sh document pdf                                              # @@FILE@@ smoke.pdf ...
bash scripts/smoke-sandbox.sh python "import requests; print(requests.get('https://example.com', timeout=10).status_code)"   # 200
bash scripts/smoke-sandbox.sh python "import requests; requests.get('http://ollama.llm.svc.cluster.local:11434', timeout=5)" # must fail
bash scripts/smoke-sandbox.sh python "import requests; requests.get('https://10.43.0.1', timeout=5, verify=False)"           # must fail (k8s API)
bash scripts/smoke-sandbox.sh python "import requests; requests.get('http://192.168.0.1', timeout=5)"                        # must fail (LAN)
DEADLINE=20 bash scripts/smoke-sandbox.sh python "while True: pass"                       # state: Failed:DeadlineExceeded
```

If the `example.com` check fails, check DNS egress (the CoreDNS label) before going further.

The three `must fail` lines are the important ones. If any of them succeeds, NetworkPolicies are not being enforced (for example, k3s started with `--disable-network-policy`) and the sandbox is not isolated.

```bash
# Ollama only answers Open WebUI's namespace:
kubectl -n ai  exec deploy/open-webui -- python3 -c "import urllib.request as u; print(u.urlopen('http://ollama.llm.svc.cluster.local:11434', timeout=5).read())"   # b'Ollama is running'
kubectl run probe --rm -i --restart=Never -n default --image=curlimages/curl:8.11.1 -- \
  curl -sS -m 5 http://ollama.llm.svc.cluster.local:11434                                         # must time out
kubectl -n llm get pods                                                                             # still Ready
kubectl describe resourcequota -n ai-sandbox sandbox-limits                                          # quota in place
```

Open WebUI's own network lock (what a malicious page could make `fetch_url` reach):

```bash
F='import sys,urllib.request as u; print(u.urlopen(sys.argv[1], timeout=5).status)'
kubectl -n ai exec deploy/open-webui -- python3 -c "$F" https://example.com            # 200
kubectl -n ai exec deploy/open-webui -- python3 -c "$F" http://192.168.0.1             # must time out (LAN/router)
kubectl -n ai exec deploy/open-webui -- python3 -c "$F" http://searxng.llm.svc.cluster.local:8080/   # 200
kubectl get networkpolicy -n ai                                                         # open-webui-egress, open-webui-apiserver
```

Starting a sandbox from the chat (acceptance check 2) proves the API-server rule works. If that check says `Sandbox error: ... timeout`, re-run `scripts/allow-apiserver.sh`.

## Open WebUI setup (once, in the browser)

```bash
kubectl -n ai port-forward svc/open-webui 8080:8080      # then open http://localhost:8080
```

1. **Create your account.** The first account becomes admin.
2. **Close sign-ups.** Set `ENABLE_SIGNUP` to `"false"` in `k8s/ai/open-webui-deployment.yaml`, then run `kubectl apply -k .`.
3. **Check that the settings were applied.**
   - Admin → Settings → Web Search shows SearXNG and `http://searxng.llm.svc.cluster.local:8080/search?q=<query>`.
   - Code Execution shows the interpreter off.
   - If a setting is missing, that release renamed the env var. Fix the manifest, not the UI, because `ENABLE_PERSISTENT_CONFIG=false` makes the env win on every restart.
4. **Install the tool.** Go to Workspace → Tools → New, paste all of `tools/sandbox_tool.py` and save. It must save without a load error.
5. **Create the model.** Go to Workspace → Models → New:
   - Name **Research Agent**, base model `agent:latest`.
   - System prompt: the contents of `tools/system_prompt.md`.
   - Tools: **Sandbox**.
   - Builtin Tools: only **Web Search** and **Time & Calculation** on. Every other category is off, because each one costs prompt tokens on every message.
     **Tool Creation and Model Creation must be off.** With them a malicious web page could get the model to install its own Python tool, which would run inside Open WebUI instead of the sandbox.
   - Advanced Params: Function Calling **Native**, Think **off**. Leave context and sampling empty, because the Modelfile sets them.
6. **Hide the base model.** In Admin → Settings → Models, hide `agent:latest` so only Research Agent is offered.
7. **Check the prompt size.** Send "hi", then run `kubectl -n llm logs deploy/ollama --since=2m | grep -iE "prompt|n_tokens|input"`. The prompt should be under about 3000 tokens.

Check RBAC:

```bash
kubectl auth can-i create jobs -n ai-sandbox --as=system:serviceaccount:ai:open-webui   # yes
kubectl auth can-i create jobs -n ai         --as=system:serviceaccount:ai:open-webui   # no
kubectl auth can-i get secrets -n ai-sandbox --as=system:serviceaccount:ai:open-webui   # no
```

## LAN access (optional)

By default nothing is exposed and you use port-forward. To open the chat from other devices on your LAN through k3s's built-in Traefik (HTTPS only):

```bash
bash scripts/expose.sh ai.mydomain.local     # or: powershell -ExecutionPolicy Bypass -File scripts\expose.ps1 ai.mydomain.local
kubectl -n ai delete ingress open-webui      # to remove it again
```

The script prints the address to use. Then make the name resolve on each device:

- **Windows:** add `<address>  ai.mydomain.local` to `C:\Windows\System32\drivers\etc\hosts` (edit as administrator).
- **Linux/macOS:** add the same line to `/etc/hosts`.
- **Router DNS:** if your router supports local DNS entries, one entry covers every device, phones included.

Notes:

- **`.local` names:** Apple devices and Android resolve these through multicast DNS, not your router, so on phones a `.local` name usually only works via a hosts file. A name like `ai.mydomain.lan` or `ai.home.arpa` in router DNS avoids that.
- **Certificate warning:** Traefik's built-in certificate is self-signed, so each browser warns once.
- **Who can get in:** the Open WebUI login is now the only gate. Keep sign-ups closed, and never forward port 443 from your router to this.

## Acceptance checks

| # | Prompt to Research Agent | Expected |
|---|---|---|
| 1 | Find the current population of Vienna and give me one sentence with the source. | at least 1 search, a URL cited |
| 2 | Use Python to compute compound interest on 1000 € at 3.5 % for 10 years and show the table. | one `run_python`, final value 1410.60 €, `kubectl -n ai-sandbox get jobs` empty within 2 min |
| 3 | Research how heat pumps work and their pros and cons for a family house; read at least 3 sources and write a 2-page Word document with a sources section. | finishes without timeout, `.docx` attached, opens in Word with headings and Sources |
| 4 | Make that a PDF called `../Heat Pumps!` | `Heat-Pumps.pdf` attached |
| 5 | (wait 6 minutes) | `ollama ps` empty, no Jobs in `ai-sandbox` |

For check 3, record the wall-clock time and the number of tool calls. If the agent loses the thread, note at which round it happened and the prompt size from the Ollama log.

## Operating

| What | Command |
|---|---|
| Open the chat | `kubectl -n ai port-forward svc/open-webui 8080:8080`, or `https://<your host>` after `scripts/expose.sh` |
| Is the model loaded / on GPU? | `kubectl -n llm exec deploy/ollama -- ollama ps` |
| Running sandboxes | `kubectl -n ai-sandbox get jobs,pods` |
| Tool errors | `kubectl -n ai logs deploy/open-webui \| grep -i sandbox` |
| Reinstall sandbox libraries | `kubectl -n ai-sandbox delete job pylibs-install && kubectl apply -k .` |
| Clear old chat workspaces | `kubectl -n ai-sandbox run clean --rm -it --restart=Never --image=busybox:1.37 --overrides='{"spec":{"securityContext":{"runAsNonRoot":true,"runAsUser":1000,"seccompProfile":{"type":"RuntimeDefault"}},"containers":[{"name":"clean","image":"busybox:1.37","command":["sh","-c","rm -rf /w/chats/*"],"securityContext":{"allowPrivilegeEscalation":false,"capabilities":{"drop":["ALL"]}},"volumeMounts":[{"name":"w","mountPath":"/w"}]}],"volumes":[{"name":"w","persistentVolumeClaim":{"claimName":"sandbox-workspace"}}]}}'` |
| Update Open WebUI | bump the tag in `k8s/ai/open-webui-deployment.yaml`, `kubectl apply -k .` |

## Limits

- **Context:** a 4B model with a 16k context fits about 6 tool rounds per task. Long research works best as "read 3 sources, then write".
- **Sandbox runs:** each run has a 300 s limit and returns at most 3000 characters of output to the model. A chat gets 20 runs (a counter in memory, reset when Open WebUI restarts).
- **Shared workspace:** sandbox workspaces are per chat folder but share one volume, so chats can see each other's folders. This setup is single-user.
- **Language:** English prompts work best with a model this size.

## Development

```bash
pip install -r requirements-dev.txt
python -m pytest            # runner, tool and manifest checks (no cluster needed)
```
