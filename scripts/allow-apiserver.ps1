# Lets Open WebUI reach the Kubernetes API (it starts the sandbox Jobs) through the
# ai namespace's egress lock. Reads the API server's addresses from the live cluster,
# so nothing cluster-specific is stored in git. Re-run if the server's IP changes.
# Run: powershell -ExecutionPolicy Bypass -File .\scripts\allow-apiserver.ps1
$ErrorActionPreference = 'Stop'

$ips  = (kubectl get endpoints kubernetes -n default -o jsonpath='{.subsets[*].addresses[*].ip}') -split '\s+' | Where-Object { $_ }
$port = kubectl get endpoints kubernetes -n default -o jsonpath='{.subsets[0].ports[0].port}'
$svc  = kubectl get service kubernetes -n default -o jsonpath='{.spec.clusterIP}'
if (-not $ips -or -not $port -or -not $svc) { throw 'could not read the API server address' }

$blocks = ($ips | ForEach-Object { "        - ipBlock:`n            cidr: $_/32" }) -join "`n"
$yaml = @"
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
$blocks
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
"@
$yaml | kubectl apply -f -
if ($LASTEXITCODE -ne 0) { throw 'kubectl apply failed' }
