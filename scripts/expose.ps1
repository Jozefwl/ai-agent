# Opt-in LAN access to Open WebUI through k3s's built-in Traefik, HTTPS only.
# The hostname is passed in, so it never lives in git.
#
#   powershell -ExecutionPolicy Bypass -File .\scripts\expose.ps1 ai.mydomain.local
#   kubectl -n ai delete ingress open-webui       # remove again
#
# Traefik serves its built-in self-signed certificate: each browser warns once.
param([Parameter(Mandatory = $true)][string]$HostName)
$ErrorActionPreference = 'Stop'

if ($HostName -cnotmatch '^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$') {
    throw 'HostName: lowercase letters, digits, dots, dashes; e.g. ai.home.lan'
}

$prev = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
try { kubectl get ingressclass traefik *> $null } finally { $ErrorActionPreference = $prev }
if ($LASTEXITCODE -ne 0) { throw "no 'traefik' IngressClass found (is Traefik disabled in k3s?)" }

$yaml = @"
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
    - host: $HostName
      http:
        paths:
          - path: /
            pathType: Prefix
            backend:
              service:
                name: open-webui
                port:
                  number: 8080
"@
$yaml | kubectl apply -f -
if ($LASTEXITCODE -ne 0) { throw 'kubectl apply failed' }

$ips = kubectl -n kube-system get service traefik -o jsonpath='{.status.loadBalancer.ingress[*].ip}'
Write-Host ''
Write-Host "Open https://$HostName"
Write-Host "Point $HostName at one of these addresses (hosts file or router DNS): $ips"
