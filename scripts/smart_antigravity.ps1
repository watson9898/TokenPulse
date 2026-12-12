param(
    [ValidateSet("auto", "account_a", "account_b")]
    [string]$Account = "auto",
    [string]$Prompt = "",
    [switch]$DryRun
)

$ErrorActionPreference = "SilentlyContinue"
$ProjectRoot = Split-Path -Parent $PSScriptRoot
$AgyExe = Join-Path $env:LOCALAPPDATA "agy\bin\agy.exe"
$SecondaryProfile = if ($env:TOKENPULSE_PROFILE_B_DIR) { $env:TOKENPULSE_PROFILE_B_DIR } else { Join-Path $env:USERPROFILE ".agy-profiles\secondary" }
$OllamaCliPs1 = Join-Path $ProjectRoot "scripts\ollama_cli.ps1"

function Get-TokenPulseSnapshot {
    try {
        $py = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
        $tok = & $py -c "from omnirouter.config import load_config; c,_ = load_config(); print(c.auth_token)" 2>$null
        if (-not $tok) { return $null }
        return Invoke-RestMethod -Uri "http://127.0.0.1:8765/v1/cli-monitor" -Headers @{ Authorization = "Bearer $($tok.Trim())" } -TimeoutSec 12
    } catch {
        return $null
    }
}

$snap = Get-TokenPulseSnapshot
$a5 = 100; $aw = 100; $a5Reset = "--"; $awReset = "--"
$b5 = 100; $bw = 100; $b5Reset = "--"; $bwReset = "--"

if ($snap -and $snap.antigravity_accounts) {
    $accA = $snap.antigravity_accounts | Where-Object { $_.account_id -eq 'account_a' } | Select-Object -First 1
    $accB = $snap.antigravity_accounts | Where-Object { $_.account_id -eq 'account_b' } | Select-Object -First 1
    if ($accA) { $a5 = [math]::Round([double]($accA.gemini_5h.remaining_pct)); $aw = [math]::Round([double]($accA.gemini_weekly.remaining_pct)); $a5Reset = $accA.gemini_5h.countdown; $awReset = $accA.gemini_weekly.countdown }
    if ($accB) { $b5 = [math]::Round([double]($accB.gemini_5h.remaining_pct)); $bw = [math]::Round([double]($accB.gemini_weekly.remaining_pct)); $b5Reset = $accB.gemini_5h.countdown; $bwReset = $accB.gemini_weekly.countdown }
}

$scoreA = [math]::Min($a5, $aw)
$scoreB = [math]::Min($b5, $bw)
$recAccount = if ($scoreB -gt $scoreA) { "account_b" } else { "account_a" }
$recNum = if ($recAccount -eq "account_b") { "2" } else { "1" }

$chosen = $Account
$rem5h = $a5; $remWeek = $aw

if ($Account -eq "auto" -and -not $Prompt -and -not $DryRun) {
    Clear-Host
    Write-Host ""
    Write-Host "  ================================================================" -ForegroundColor DarkCyan
    Write-Host "    TokenPulse  |  Smart Account Selector (Antigravity CLI)" -ForegroundColor Cyan
    Write-Host "  ================================================================" -ForegroundColor DarkCyan
    Write-Host ""
    Write-Host ("  [1] Account A (Primary)   - 5h: {0}% free ({1}) | Weekly: {2}% free ({3})" -f $a5, $a5Reset, $aw, $awReset) -ForegroundColor Green
    Write-Host ("  [2] Account B (Secondary) - 5h: {0}% free ({1}) | Weekly: {2}% free ({3})" -f $b5, $b5Reset, $bw, $bwReset) -ForegroundColor Green
    Write-Host "  [3] Ollama CLI (100% Free Local Model)" -ForegroundColor Cyan
    Write-Host ""
    $pick = Read-Host "  Choose [1, 2, 3] or press Enter for recommended [$recNum]"
    if ($pick -eq "3") {
        if (Test-Path $OllamaCliPs1) { & $OllamaCliPs1 } else { & ollama run qwen2.5:3b }
        exit 0
    } elseif ($pick -eq "1") { $chosen = "account_a"; $rem5h = $a5; $remWeek = $aw }
    elseif ($pick -eq "2") { $chosen = "account_b"; $rem5h = $b5; $remWeek = $bw }
    else { $chosen = $recAccount; if ($chosen -eq "account_b") { $rem5h = $b5; $remWeek = $bw } }
} elseif ($Account -eq "auto") {
    $chosen = $recAccount
    if ($chosen -eq "account_b") { $rem5h = $b5; $remWeek = $bw }
}

$effort = if ([math]::Min($rem5h, $remWeek) -ge 60) { "medium" } else { "low" }
Write-Host "  [TokenPulse] Account: $chosen | 5h: $rem5h% | Weekly: $remWeek% | Effort: $effort" -ForegroundColor Cyan
if ($DryRun) { exit 0 }

if ($chosen -eq "account_b" -and (Test-Path $SecondaryProfile)) {
    $env:USERPROFILE = $SecondaryProfile
    $env:AGY_CLI_FORCE_FILE_TOKEN_STORAGE = "1"
}

if ($Prompt -and $Prompt.Trim().Length -gt 0) {
    & $AgyExe --dangerously-skip-permissions --effort $effort -i $Prompt
} else {
    & $AgyExe --dangerously-skip-permissions --effort $effort
}
