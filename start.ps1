param(
    [ValidateSet("auto", "cloudflared", "localhost.run", "none")]
    [string]$Tunnel = "auto",
    [switch]$NoGflow
)

$ErrorActionPreference = "Stop"
$BaseDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$VenvPy = Join-Path $BaseDir ".venv\Scripts\python.exe"
$LogsDir = Join-Path $BaseDir "logs"
$RuntimeFile = Join-Path $LogsDir "runtime.json"

New-Item -ItemType Directory -Force -Path $LogsDir | Out-Null

# Clean previous run cleanly
& (Join-Path $BaseDir "stop.ps1") -Quiet

$env:TUNNEL_PROVIDER = $Tunnel
if ($NoGflow) {
    $env:ENABLE_GFLOW = "0"
} else {
    Remove-Item Env:ENABLE_GFLOW -ErrorAction SilentlyContinue
}

$supOut = Join-Path $LogsDir "supervisor.out.log"
$supErr = Join-Path $LogsDir "supervisor.err.log"
Remove-Item $supOut, $supErr, $RuntimeFile -Force -ErrorAction SilentlyContinue

$proc = Start-Process `
    -FilePath $VenvPy `
    -ArgumentList @((Join-Path $BaseDir "run_stack.py")) `
    -WorkingDirectory $BaseDir `
    -WindowStyle Hidden `
    -RedirectStandardOutput $supOut `
    -RedirectStandardError $supErr `
    -PassThru

Write-Host "[start] supervisor launched (PID $($proc.Id)), waiting for bridge + HTTPS tunnel..."

$ready = $false
for ($i = 0; $i -lt 90; $i++) {
    Start-Sleep -Milliseconds 500
    if ($proc.HasExited) {
        $o = if (Test-Path $supOut) { Get-Content $supOut -Raw } else { "" }
        $e = if (Test-Path $supErr) { Get-Content $supErr -Raw } else { "" }
        throw "Supervisor exited early (code $($proc.ExitCode)):`n$o`n$e"
    }
    if (Test-Path $RuntimeFile) {
        $ready = $true
        break
    }
}

if (-not $ready) {
    throw "Timed out waiting for runtime.json."
}

$rt = Get-Content $RuntimeFile -Raw | ConvertFrom-Json
Write-Host ""
Write-Host "================ MCP BRIDGE READY ================"
Write-Host "Tunnel Provider            : $($rt.tunnel_provider)"
Write-Host "Colab GPU MCP (Web Gemini) : $($rt.colab_mcp_url)"
if ($rt.gflow_mcp_url) {
    Write-Host "gflow MCP     (Web Gemini) : $($rt.gflow_mcp_url)"
}
Write-Host "Local Health               : $($rt.local_origin)/health"
Write-Host "Runtime State              : $RuntimeFile"
Write-Host "=================================================="
