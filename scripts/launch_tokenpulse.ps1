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

# Calcula posicao centralizada na tela principal
Add-Type -AssemblyName System.Windows.Forms
$wa = [System.Windows.Forms.Screen]::PrimaryScreen.WorkingArea
$winW = [math]::Min(1360, [int]($wa.Width * 0.86))
$winH = [math]::Min(880,  [int]($wa.Height * 0.88))
$posX = $wa.Left + [int](($wa.Width  - $winW) / 2)
$posY = $wa.Top  + [int](($wa.Height - $winH) / 2)

# Abre em modo Aplicativo Nativo do Windows 11 centralizado
$browsers = @(
    "$env:ProgramFiles (x86)\Microsoft\Edge\Application\msedge.exe",
    "$env:ProgramFiles\Microsoft\Edge\Application\msedge.exe",
    "$env:ProgramFiles\Google\Chrome\Application\chrome.exe",
    "$env:LOCALAPPDATA\Google\Chrome\Application\chrome.exe"
)
$appExe = $browsers | Where-Object { Test-Path $_ } | Select-Object -First 1

if ($appExe) {
    $profileDir = Join-Path $ProjectRoot "data\app_window_profile"
    Start-Process -FilePath $appExe -ArgumentList "--app=$Url", "--user-data-dir=`"$profileDir`"", "--window-size=$winW,$winH", "--window-position=$posX,$posY"
} else {
    Start-Process $Url
}
