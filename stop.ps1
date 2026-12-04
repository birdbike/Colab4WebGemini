param(
    [switch]$Quiet
)

$ErrorActionPreference = "SilentlyContinue"
$BaseDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RuntimeFile = Join-Path $BaseDir "logs\runtime.json"

if (Test-Path $RuntimeFile) {
    $rt = Get-Content $RuntimeFile -Raw | ConvertFrom-Json
    foreach ($name in @("supervisor", "tunnel", "cloudflared", "gateway", "gflow")) {
        $procId = $rt.pids.$name
        if ($procId -and ($procId -gt 0)) {
            $p = Get-Process -Id $procId -ErrorAction SilentlyContinue
            if ($p) {
                Stop-Process -Id $procId -Force -ErrorAction SilentlyContinue
                if (-not $Quiet) {
                    Write-Host "[stop] stopped $name (PID $procId)"
                }
            }
        }
    }
    Remove-Item $RuntimeFile -Force -ErrorAction SilentlyContinue
} elseif (-not $Quiet) {
    Write-Host "[stop] no runtime.json found; nothing to stop."
}
