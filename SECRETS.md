# Secrets

No secret is stored in this repo, encrypted or not. Every secret here is a random value that nobody has to remember, so the cluster is the only place it lives. If one is lost, generate a new one. The only consequence is that you get logged out of Open WebUI.

`.gitignore` blocks `*-secret.yaml`, `*.secret.yaml`, `.env` and `.vault-pass*`, so a secret file can't be committed by accident.

| Secret | Namespace | Key | Used by | If regenerated |
|---|---|---|---|---|
| `open-webui-secret` | `ai` | `WEBUI_SECRET_KEY` | Open WebUI (signs login tokens) | everyone has to log in again |
| `searxng-secret` | `llm` | `SEARXNG_SECRET` | SearXNG | nothing visible |

Your Open WebUI admin password is not a Kubernetes secret. You type it into the sign-up page the first time, and Open WebUI stores only a hash of it.

## Create them (once, before `kubectl apply -k k8s`)

The scripts create the namespaces if missing and generate 32 random bytes per secret (64 hex chars). They **skip a secret that already exists**, so running them again is safe and never logs you out. They never print the values.

Linux / WSL / macOS:

```bash
bash scripts/create-secrets.sh
```

Windows PowerShell (5.1 or 7):

```powershell
powershell -ExecutionPolicy Bypass -File scripts\create-secrets.ps1
```

## By hand

```bash
kubectl create namespace ai  --dry-run=client -o yaml | kubectl apply -f -
kubectl create namespace llm --dry-run=client -o yaml | kubectl apply -f -
kubectl -n ai  create secret generic open-webui-secret --from-literal=WEBUI_SECRET_KEY="$(openssl rand -hex 32)"
kubectl -n llm create secret generic searxng-secret    --from-literal=SEARXNG_SECRET="$(openssl rand -hex 32)"
```

```powershell
function New-Hex { $b = New-Object byte[] 32; [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($b); ($b | ForEach-Object { $_.ToString('x2') }) -join '' }
kubectl -n ai  create secret generic open-webui-secret --from-literal=WEBUI_SECRET_KEY=$(New-Hex)
kubectl -n llm create secret generic searxng-secret    --from-literal=SEARXNG_SECRET=$(New-Hex)
```

## Rotate one

```bash
kubectl -n ai delete secret open-webui-secret
bash scripts/create-secrets.sh
kubectl -n ai rollout restart deploy/open-webui
```

## Check what exists (names only)

```bash
kubectl get secret -n ai open-webui-secret; kubectl get secret -n llm searxng-secret
```
