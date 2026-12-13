#!/usr/bin/env bash
# Create the random secrets this stack needs. Safe to re-run: existing secrets are kept.
# Values are never printed. See SECRETS.md.
set -euo pipefail

command -v kubectl >/dev/null || { echo "kubectl not found" >&2; exit 1; }

rand_hex() {
  if command -v openssl >/dev/null; then openssl rand -hex 32
  else head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n'; fi
}

ensure_ns() {
  kubectl create namespace "$1" --dry-run=client -o yaml | kubectl apply -f - >/dev/null
}

ensure_secret() { # namespace name key
  local ns=$1 name=$2 key=$3
  ensure_ns "$ns"
  if kubectl -n "$ns" get secret "$name" >/dev/null 2>&1; then
    echo "kept     $ns/$name (already exists)"
  else
    kubectl -n "$ns" create secret generic "$name" --from-literal="$key=$(rand_hex)" >/dev/null
    echo "created  $ns/$name"
  fi
}

ensure_secret ai  open-webui-secret WEBUI_SECRET_KEY
ensure_secret llm searxng-secret    SEARXNG_SECRET
