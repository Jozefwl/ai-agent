# ai-agent

A research agent that runs on a small k3s cluster. You ask it in a chat page to "research X and write it up as a Word document". It searches the web, reads the pages, runs Python in a throwaway sandbox and attaches the finished `.docx`, `.pdf` or `.md` to the chat.

Everything runs on your own nodes. Nothing is reachable from outside the cluster unless you run `scripts/expose.sh`.

```
 browser ──port-forward──▶ Open WebUI (ns ai, power: medium)
                              │  native tool calling
          ┌───────────────────┼──────────────────────────────┐
          ▼                   ▼                              ▼
   Ollama (ns llm,     SearXNG (ns llm,        Sandbox Jobs (ns ai-sandbox, power: medium)
   power: high, GPU)   power: medium)          one Job per tool call, newest 3 ok + 3 failed kept,
   Qwen3.5 4B, 16k ctx  search_web/fetch_url    internet only, no LAN/cluster access
```

| Piece | Where | Why |
|---|---|---|
| Ollama + model alias `qwen-research` | `k8s/llm` | Model on the GPU node; unloads from the GPU after 5 idle minutes |
| SearXNG | `k8s/llm` | Private metasearch for `search_web` |
| Open WebUI | `k8s/ai` | Chat page, agent loop, built-in web search and page reading; egress locked to DNS, `llm` and the public internet |
| Sandbox tool | `tools/sandbox_tool.py` | `run_python` and `create_document`, pasted into Open WebUI as a tool |
| Sandbox runner | `tools/sandbox_runner.py` | Runs inside each Job, mounted from ConfigMap `sandbox-helpers` |
| Sandbox namespace | `k8s/ai-sandbox` | Pod Security `restricted`, internet-only egress, resource quota, Python libraries volume |

## Requirements

- A k3s cluster with:
  - a node labelled `power=high` that has an NVIDIA GPU (4 GB is enough) and the NVIDIA device plugin, so pods can request `nvidia.com/gpu`
  - a node labelled `power=medium` with about 2–3 GB RAM free, for everything else
  - the `local-path` StorageClass and NetworkPolicy enforcement, both k3s defaults
  - CoreDNS labelled `k8s-app=kube-dns`
- `kubectl` pointed at the cluster.
- Python 3.10+ and `pip install -r requirements-dev.txt`, for the tests and the sandbox smoke script.

Nodes labelled `power=low` are left alone.

## Deploy

```bash
# 0. only when migrating from an older llm-api install: remove its LiteLLM pieces
kubectl -n llm delete deploy/litellm svc/litellm cm/litellm-config cm/searxng-endpoint secret/litellm-master-key --ignore-not-found

# 1. secrets: random, never stored in git (see SECRETS.md)
bash scripts/create-secrets.sh
powershell -ExecutionPolicy Bypass -File .\scripts\create-secrets.ps1   # same thing on Windows

# 2. preview, then apply everything
kubectl kustomize . | less
kubectl apply -k .

# 3. let Open WebUI reach the Kubernetes API through its network lock.
#    Reads the API server address from the cluster; re-run if that address changes.
bash scripts/allow-apiserver.sh         # or: powershell -ExecutionPolicy Bypass -File scripts\allow-apiserver.ps1

# 4. wait for the pods and the one-time library install
kubectl -n llm rollout status deploy/ollama deploy/searxng
kubectl -n ai-sandbox wait --for=condition=complete job/pylibs-install --timeout=15m
kubectl -n ai rollout status deploy/open-webui --timeout=15m
kubectl get pods -A -o wide | grep -E "llm|ai"   # ollama on the power=high node, the rest on power=medium
```

### Model

`kubectl apply -k .` also starts the Job `ollama-model-setup`. It downloads whatever the `FROM` line in `k8s/llm/ollama-modelfile.yaml` names (about 2.7 GB) and builds the `qwen-research` alias from it. The alias isn't called `agent` on purpose: Open WebUI reads model names starting with `agent` as its own agents and rejects them with "Invalid agent model".

```bash
kubectl -n llm logs -f job/ollama-model-setup        # ends with a list that includes qwen-research:latest
kubectl -n llm exec deploy/ollama -- ollama list      # qwen-research:latest is there
bash scripts/smoke-tool-call.sh                       # must print PASS
```

A Job can't be changed once it has run, so after editing the Modelfile (a different `FROM`, a new context size) delete it and apply again:

```bash
kubectl apply -k . && kubectl -n llm delete job ollama-model-setup && kubectl apply -k .
```

If the smoke test fails twice, switch `FROM` to `qwen3.5:4b`, re-run the Job and test again.

Then measure how much context the GPU can hold:

```bash
kubectl -n llm exec deploy/ollama -- ollama run qwen-research --verbose "Write 300 words about rivers."
kubectl -n llm exec deploy/ollama -- ollama ps
kubectl -n llm logs deploy/ollama | grep -iE "flash|kv_cache|offload"
```

Keep `num_ctx 16384` as long as generation stays at 3 tok/s or above, even if `ollama ps` shows a CPU/GPU split. Below that, drop to 12288, then 8192, re-running the Job each time. If the model refuses to load with the q8_0 cache, remove `OLLAMA_KV_CACHE_TYPE`. Write what you measured into the comment in `ollama-modelfile.yaml`.

### Isolation checks

The sandbox first:

```bash
bash scripts/smoke-sandbox.sh python "import docx, pandas, typst; print('libs ok')"     # libs ok
bash scripts/smoke-sandbox.sh document pdf                                              # @@FILE@@ smoke.pdf ...
bash scripts/smoke-sandbox.sh python "import requests; print(requests.get('https://example.com', timeout=10).status_code)"   # 200
bash scripts/smoke-sandbox.sh python "import requests; requests.get('http://ollama.llm.svc.cluster.local:11434', timeout=5)" # must fail
bash scripts/smoke-sandbox.sh python "import requests; requests.get('https://10.43.0.1', timeout=5, verify=False)"           # must fail (k8s API)
bash scripts/smoke-sandbox.sh python "import requests; requests.get('http://192.168.0.1', timeout=5)"                        # must fail (LAN)
DEADLINE=20 bash scripts/smoke-sandbox.sh python "while True: pass"                       # state: Failed:DeadlineExceeded
```

The three `must fail` lines matter most. If any of them succeeds, NetworkPolicies aren't being enforced (k3s started with `--disable-network-policy`, for example) and the sandbox is not isolated. If `example.com` fails instead, look at DNS egress and the CoreDNS label.

Ollama should only answer Open WebUI's namespace:

```bash
kubectl -n ai  exec deploy/open-webui -- python3 -c "import urllib.request as u; print(u.urlopen('http://ollama.llm.svc.cluster.local:11434', timeout=5).read())"   # b'Ollama is running'
kubectl run probe --rm -i --restart=Never -n default --image=curlimages/curl:8.11.1 -- \
  curl -sS -m 5 http://ollama.llm.svc.cluster.local:11434                                         # must time out
kubectl -n llm get pods                                                                             # still Ready
kubectl describe resourcequota -n ai-sandbox sandbox-limits                                          # quota in place
```

And Open WebUI itself, which is what a malicious page could steer through `fetch_url`:

```bash
F='import sys,urllib.request as u; print(u.urlopen(sys.argv[1], timeout=5).status)'
kubectl -n ai exec deploy/open-webui -- python3 -c "$F" https://example.com            # 200
kubectl -n ai exec deploy/open-webui -- python3 -c "$F" http://192.168.0.1             # must time out (LAN/router)
kubectl -n ai exec deploy/open-webui -- python3 -c "$F" http://searxng.llm.svc.cluster.local:8080/   # 200
kubectl get networkpolicy -n ai                                                         # open-webui-egress, open-webui-apiserver
```

The API-server rule is proven by acceptance check 2 below. If that check comes back with `Sandbox error: ... timeout`, re-run `scripts/allow-apiserver.sh`.

## Open WebUI setup (once, in the browser)

```bash
kubectl -n ai port-forward svc/open-webui 8080:8080      # then open http://localhost:8080
```

1. Create your account. The first one becomes admin.
2. Close sign-ups: set `ENABLE_SIGNUP` to `"false"` in `k8s/ai/open-webui-deployment.yaml` and run `kubectl apply -k .`.
3. Check that the env settings took. Admin → Settings → Web Search should show SearXNG with `http://searxng.llm.svc.cluster.local:8080/search?q=<query>`, and Code Execution should have the interpreter off. A missing setting means that release renamed the env var. Fix it in the manifest rather than the UI: with `ENABLE_PERSISTENT_CONFIG=false` the env wins on every restart.
4. Install the tool. In Workspace → Tools → New, paste all of `tools/sandbox_tool.py` and save. It must save without a load error.
5. Create the model. In Workspace → Models → New:
   - name it Research Agent, with base model `qwen-research:latest`
   - system prompt: the contents of `tools/system_prompt.md`
   - tools: Sandbox
   - Builtin Tools: only Web Search and Time & Calculation. Every other category costs prompt tokens on every message.
   - Advanced Params: Function Calling Native, Think off. Leave context and sampling empty; the Modelfile sets them.

   **Tool Creation and Model Creation must stay off.** With either one on, a malicious page could get the model to install its own Python tool, and that code would run inside Open WebUI instead of the sandbox.
6. Hide the raw models. In Admin → Settings → Models, hide both `hf.co/unsloth/Qwen3.5-4B-GGUF:Q4_K_M` and `qwen-research:latest`. The first runs with Ollama's default 4096-token context and fails on Open WebUI's tool definitions alone; the second works but has no tools or system prompt. Research Agent is the only model you should be able to pick.
7. Check the prompt size. Send "hi", then run `kubectl -n llm logs deploy/ollama --since=2m | grep -iE "prompt|n_tokens|input"`. It should stay under about 3000 tokens.

Then check what Open WebUI is allowed to do in the cluster:

```bash
kubectl auth can-i create jobs -n ai-sandbox --as=system:serviceaccount:ai:open-webui   # yes
kubectl auth can-i create jobs -n ai         --as=system:serviceaccount:ai:open-webui   # no
kubectl auth can-i get secrets -n ai-sandbox --as=system:serviceaccount:ai:open-webui   # no
```

## LAN access (optional)

Port-forward is the default. To reach the chat from other devices on your LAN, the script below puts it behind k3s's built-in Traefik, HTTPS only:

```bash
bash scripts/expose.sh ai.mydomain.local     # or: powershell -ExecutionPolicy Bypass -File scripts\expose.ps1 ai.mydomain.local
kubectl -n ai delete ingress open-webui      # to remove it again
```

It prints the address the name has to point at. On Windows, add `<address>  ai.mydomain.local` to `C:\Windows\System32\drivers\etc\hosts` (as administrator); on Linux and macOS the same line goes in `/etc/hosts`. A local DNS entry on your router covers every device at once, phones included.

Phones are where `.local` gets awkward. Apple devices and Android resolve `.local` through multicast DNS rather than your router, so there it usually only works from a hosts file. Something like `ai.mydomain.lan` or `ai.home.arpa` in router DNS avoids the problem.

Traefik's certificate is self-signed, so each browser warns once. From here on the Open WebUI login is the only thing between your LAN and the agent: keep sign-ups closed, and never forward port 443 from your router to it.

## Acceptance checks

| # | Prompt to Research Agent | Expected |
|---|---|---|
| 1 | Find the current population of Vienna and give me one sentence with the source. | at least 1 search, a URL cited |
| 2 | Use Python to compute compound interest on 1000 € at 3.5 % for 10 years and show the table. | one `run_python`, final value 1410.60 €, the Job shows as Complete in `kubectl -n ai-sandbox get jobs` |
| 3 | Research how heat pumps work and their pros and cons for a family house; read at least 3 sources and write a 2-page Word document with a sources section. | finishes without timeout, `.docx` attached, opens in Word with headings and Sources |
| 4 | Make that a PDF called `../Heat Pumps!` | `Heat-Pumps.pdf` attached |
| 5 | (wait 6 minutes) | `ollama ps` empty, no running pods in `ai-sandbox` (finished Jobs stay, at most 3 + 3) |

Check 3 is the one the older setup failed. Note how long it took and how many tool calls it made. If the agent loses the thread, note the round where it happened and the prompt size from the Ollama log.

## Troubleshooting

### No models in Open WebUI, or "model not selected"

Ollama has no API key, so leave that field empty. Then work down the list:

1. Does Ollama have the model?
   ```bash
   kubectl -n llm exec deploy/ollama -- ollama list           # qwen-research:latest should be listed
   kubectl -n llm get job ollama-model-setup                  # COMPLETIONS 1/1
   kubectl -n llm logs job/ollama-model-setup                 # errors from the pull, if any
   ```
   A failed Job is usually the network or a full disk. Fix that, then delete and re-apply the Job as in "Model".
2. Can Open WebUI reach Ollama?
   ```bash
   kubectl -n ai exec deploy/open-webui -- python3 -c "import urllib.request as u; print(u.urlopen('http://ollama.llm.svc.cluster.local:11434/api/tags', timeout=5).read()[:300])"
   ```
   JSON with your models means the connection is fine. A timeout means a network rule is in the way: compare `kubectl get networkpolicy -A` with `k8s/llm/networkpolicy.yaml` and `k8s/ai/networkpolicy.yaml`, and confirm that `kubectl -n llm get pods` shows Ollama ready.
3. Refresh Open WebUI. Under Admin Panel → Settings → Connections the Ollama URL must be `http://ollama.llm.svc.cluster.local:11434`. Click its refresh icon and reload the page; `qwen-research:latest` should appear. Carry on with steps 4–6 of "Open WebUI setup".

### "request exceeds the available context size (4096 tokens)"

You picked the raw base model. Use Research Agent, and hide the raw models (setup step 6).

### `http://<host>` shows "404 page not found"

The Ingress from `scripts/expose.sh` only serves HTTPS, so use `https://<host>`. The 404 itself comes from Traefik, which tells you the name already resolves.

## Operating

| What | Command |
|---|---|
| Open the chat | `kubectl -n ai port-forward svc/open-webui 8080:8080`, or `https://<your host>` after `scripts/expose.sh` |
| Is the model loaded / on GPU? | `kubectl -n llm exec deploy/ollama -- ollama ps` |
| Running sandboxes | `kubectl -n ai-sandbox get jobs,pods` |
| Recent sandbox runs | the newest 3 succeeded and 3 failed Jobs are kept: `kubectl -n ai-sandbox get jobs`, then `kubectl -n ai-sandbox logs job/<name>` |
| Tool errors | `kubectl -n ai logs deploy/open-webui \| grep -i sandbox` |
| Reinstall sandbox libraries | `kubectl -n ai-sandbox delete job pylibs-install && kubectl apply -k .` |
| Clear old chat workspaces | `kubectl -n ai-sandbox run clean --rm -it --restart=Never --image=busybox:1.37 --overrides='{"spec":{"securityContext":{"runAsNonRoot":true,"runAsUser":1000,"seccompProfile":{"type":"RuntimeDefault"}},"containers":[{"name":"clean","image":"busybox:1.37","command":["sh","-c","rm -rf /w/chats/*"],"securityContext":{"allowPrivilegeEscalation":false,"capabilities":{"drop":["ALL"]}},"volumeMounts":[{"name":"w","mountPath":"/w"}]}],"volumes":[{"name":"w","persistentVolumeClaim":{"claimName":"sandbox-workspace"}}]}}'` |
| Update Open WebUI | bump the tag in `k8s/ai/open-webui-deployment.yaml`, `kubectl apply -k .` |

## Limits

A 4B model with 16k of context manages about six tool rounds per task, so long research goes best as "read 3 sources, then write". English prompts get the best results at this size.

Each sandbox run stops after 300 s and hands back at most 3000 characters of output. A chat gets 20 runs; the counter lives in memory and resets when Open WebUI restarts.

Every chat has its own folder, but the folders share one volume and can see each other. That's fine for one user, which is what this is built for.

## Development

```bash
pip install -r requirements-dev.txt
python -m pytest            # runner, tool and manifest checks (no cluster needed)
```
