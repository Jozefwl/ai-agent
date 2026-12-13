# Create the random secrets this stack needs. Safe to re-run: existing secrets are kept.
# Values are never printed. See SECRETS.md. Works in Windows PowerShell 5.1 and PowerShell 7.
$ErrorActionPreference = 'Stop'

if (-not (Get-Command kubectl -ErrorAction SilentlyContinue)) { throw 'kubectl not found' }

function New-RandomHex {
    $bytes = New-Object byte[] 32
    $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    try { $rng.GetBytes($bytes) } finally { $rng.Dispose() }
    ($bytes | ForEach-Object { $_.ToString('x2') }) -join ''
}

function Confirm-Namespace([string]$Ns) {
    kubectl create namespace $Ns --dry-run=client -o yaml | kubectl apply -f - | Out-Null
}

function Test-Secret([string]$Ns, [string]$Name) {
    # Windows PowerShell 5.1 turns a native command's stderr into a terminating error
    # when ErrorActionPreference is Stop, even if redirected. "NotFound" is expected here.
    $prev = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try { kubectl -n $Ns get secret $Name *> $null } finally { $ErrorActionPreference = $prev }
    return ($LASTEXITCODE -eq 0)
}

function Confirm-Secret([string]$Ns, [string]$Name, [string]$Key) {
    Confirm-Namespace $Ns
    if (Test-Secret $Ns $Name) {
        Write-Host "kept     $Ns/$Name (already exists)"
    } else {
        kubectl -n $Ns create secret generic $Name "--from-literal=$Key=$(New-RandomHex)" | Out-Null
        if ($LASTEXITCODE -ne 0) { throw "failed to create $Ns/$Name" }
        Write-Host "created  $Ns/$Name"
    }
}

Confirm-Secret 'ai'  'open-webui-secret' 'WEBUI_SECRET_KEY'
Confirm-Secret 'llm' 'searxng-secret'    'SEARXNG_SECRET'
