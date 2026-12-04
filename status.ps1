$ErrorActionPreference = "SilentlyContinue"
$BaseDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RuntimeFile = Join-Path $BaseDir "logs\runtime.json"

if (-not (Test-Path $RuntimeFile)) {
    Write-Host "[status] Not running (logs\runtime.json not found)."
    exit 1
}

$rt = Get-Content $RuntimeFile -Raw | ConvertFrom-Json
Write-Host "Started At     : $($rt.started_at)"
Write-Host "Tunnel Provider: $($rt.tunnel_provider)"
Write-Host "Colab MCP URL  : $($rt.colab_mcp_url)"
if ($rt.gflow_mcp_url) {
    Write-Host "gflow MCP URL  : $($rt.gflow_mcp_url)"
}

foreach ($name in @("supervisor", "gateway", "gflow", "tunnel")) {
    $procId = $rt.pids.$name
    if ($procId) {
        $alive = [bool](Get-Process -Id $procId -ErrorAction SilentlyContinue)
        Write-Host ("Process {0,-12}: PID={1} Alive={2}" -f $name, $procId, $alive)
    }
}

try {
    $health = Invoke-RestMethod -Uri "$($rt.local_origin)/health" -TimeoutSec 3
    Write-Host ("Health Check   : " + ($health | ConvertTo-Json -Compress))
} catch {
    Write-Host "Health Check   : UNREACHABLE ($($_.Exception.Message))"
}
