$ErrorActionPreference = "SilentlyContinue"
$ProjectRoot = Split-Path -Parent $PSScriptRoot
$Url = "http://127.0.0.1:8765/dashboard"
$HealthUrl = "http://127.0.0.1:8765/docs"

function Test-ServerUp {
    try {
        $r = Invoke-WebRequest -Uri $HealthUrl -UseBasicParsing -TimeoutSec 2
        return ($r.StatusCode -eq 200)
    } catch {
        return $false
    }
}

if (-not (Test-ServerUp)) {
    $pyw = Join-Path $ProjectRoot ".venv\Scripts\pythonw.exe"
    if (Test-Path $pyw) {
        Start-Process -FilePath $pyw -ArgumentList "-m", "omnirouter.main" -WorkingDirectory $ProjectRoot -WindowStyle Hidden
        for ($i = 0; $i -lt 20; $i++) {
            Start-Sleep -Milliseconds 400
            if (Test-ServerUp) { break }
        }
    }
}

# Abre em modo Aplicativo Nativo do Windows 11 (janela propria, sem abas)
$browsers = @(
    "$env:ProgramFiles (x86)\Microsoft\Edge\Application\msedge.exe",
    "$env:ProgramFiles\Microsoft\Edge\Application\msedge.exe",
    "$env:ProgramFiles\Google\Chrome\Application\chrome.exe",
    "$env:LOCALAPPDATA\Google\Chrome\Application\chrome.exe"
)
$appExe = $browsers | Where-Object { Test-Path $_ } | Select-Object -First 1

if ($appExe) {
    $profileDir = Join-Path $ProjectRoot "data\app_window_profile"
    Start-Process -FilePath $appExe -ArgumentList "--app=$Url", "--user-data-dir=`"$profileDir`"", "--window-size=1320,860"
} else {
    Start-Process $Url
}
