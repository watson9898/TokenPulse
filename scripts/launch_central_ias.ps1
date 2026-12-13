$ErrorActionPreference = "SilentlyContinue"
$ProjectRoot = Split-Path -Parent $PSScriptRoot
$HubPs1 = Join-Path $ProjectRoot "scripts\smart_ai_hub.ps1"

# Calcula tamanho grande (~2.5x padrao, ~80% da tela) e posicao centralizada
Add-Type -AssemblyName System.Windows.Forms
$wa = [System.Windows.Forms.Screen]::PrimaryScreen.WorkingArea

# Estima colunas/linhas proporcionais para Cascadia Code 12pt (~10px x 22px)
$targetW = [math]::Min(1540, [int]($wa.Width  * 0.82))
$targetH = [math]::Min(920,  [int]($wa.Height * 0.86))
$cols = [math]::Max(118, [int]($targetW / 9.8))
$rows = [math]::Max(36,  [int]($targetH / 22.0))
$posX = $wa.Left + [int](($wa.Width  - $targetW) / 2)
$posY = $wa.Top  + [int](($wa.Height - $targetH) / 2)

$wtPortable = Join-Path $env:USERPROFILE "Tools\Terminais\Antigravity-Preto\WindowsTerminal.exe"
$wtSystem   = Join-Path $env:LOCALAPPDATA "Microsoft\WindowsApps\wt.exe"
$wtExe = if (Test-Path $wtPortable) { $wtPortable } elseif (Test-Path $wtSystem) { $wtSystem } else { $null }

if ($wtExe) {
    Start-Process -FilePath $wtExe -ArgumentList "-w", "new", "--pos", "$posX,$posY", "--size", "$cols,$rows", "-p", "TokenPulse - Central de IAs"
} else {
    Start-Process -FilePath "powershell.exe" -ArgumentList "-NoExit", "-ExecutionPolicy", "Bypass", "-File", "`"$HubPs1`""
}
