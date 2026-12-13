#!/usr/bin/env bash
# Opt-in LAN access to Open WebUI through k3s's built-in Traefik, HTTPS only.
# The hostname is passed in, so it never lives in git.
#
#   bash scripts/expose.sh ai.mydomain.local      # create/update
#   kubectl -n ai delete ingress open-webui       # remove again
#
# Traefik serves its built-in self-signed certificate: each browser warns once.
set -euo pipefail

HOST=${1:-}
if ! [[ "$HOST" =~ ^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$ ]]; then
  echo "usage: expose.sh HOSTNAME   (lowercase letters, digits, dots, dashes; e.g. ai.home.lan)" >&2
  exit 2
fi

kubectl get ingressclass traefik >/dev/null 2>&1 || { echo "no 'traefik' IngressClass found (is Traefik disabled in k3s?)" >&2; exit 1; }

kubectl apply -f - <<YAML
apiVersion: networking.k8s.io/v1
kind: Ingress
metadata:
  name: open-webui
  namespace: ai
  annotations:
    # HTTPS only: the login password never crosses the LAN in plain text.
    traefik.ingress.kubernetes.io/router.entrypoints: websecure
    traefik.ingress.kubernetes.io/router.tls: "true"
spec:
  ingressClassName: traefik
  rules:
    - host: $HOST
      http:
        paths:
          - path: /
            pathType: Prefix
            backend:
              service:
                name: open-webui
                port:
                  number: 8080
YAML

ips=$(kubectl -n kube-system get service traefik -o jsonpath='{.status.loadBalancer.ingress[*].ip}' 2>/dev/null || true)
echo
echo "Open https://$HOST"
echo "Point $HOST at one of these addresses (hosts file or router DNS): ${ips:-<any node IP>}"
