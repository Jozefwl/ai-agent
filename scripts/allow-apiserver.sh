#!/usr/bin/env bash
# Lets Open WebUI reach the Kubernetes API (it starts the sandbox Jobs) through the
# ai namespace's egress lock. Reads the API server's addresses from the live cluster,
# so nothing cluster-specific is stored in git. Re-run if the server's IP changes.
set -euo pipefail

ips=$(kubectl get endpoints kubernetes -n default -o jsonpath='{.subsets[*].addresses[*].ip}')
port=$(kubectl get endpoints kubernetes -n default -o jsonpath='{.subsets[0].ports[0].port}')
svc=$(kubectl get service kubernetes -n default -o jsonpath='{.spec.clusterIP}')
[ -n "$ips" ] && [ -n "$port" ] && [ -n "$svc" ] || { echo "could not read the API server address" >&2; exit 1; }

{
  cat <<YAML
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: open-webui-apiserver
  namespace: ai
spec:
  podSelector:
    matchLabels:
      app.kubernetes.io/name: open-webui
  policyTypes:
    - Egress
  egress:
    - to:
YAML
  for ip in $ips; do
    printf '        - ipBlock:\n            cidr: %s/32\n' "$ip"
  done
  cat <<YAML
      ports:
        - protocol: TCP
          port: $port
    # some network plugins check policy before the Service address is translated
    - to:
        - ipBlock:
            cidr: $svc/32
      ports:
        - protocol: TCP
          port: 443
YAML
} | kubectl apply -f -
