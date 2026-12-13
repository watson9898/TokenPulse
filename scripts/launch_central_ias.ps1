$ErrorActionPreference = "SilentlyContinue"
$ProjectRoot = Split-Path -Parent $PSScriptRoot
$HubPs1 = Join-Path $ProjectRoot "scripts\smart_ai_hub.ps1"

# Calcula tamanho grande (~80% da tela) e posicao centralizada
Add-Type -AssemblyName System.Windows.Forms
$wa = [System.Windows.Forms.Screen]::PrimaryScreen.WorkingArea
$targetW = [math]::Min(1480, [int]($wa.Width  * 0.82))
$targetH = [math]::Min(880,  [int]($wa.Height * 0.86))
$cols = [math]::Max(118, [int]($targetW / 9.8))
$rows = [math]::Max(34,  [int]($targetH / 22.0))
$posX = $wa.Left + [int](($wa.Width  - $targetW) / 2)
$posY = $wa.Top  + [int](($wa.Height - $targetH) / 2)

$wtPortable = Join-Path $env:USERPROFILE "Tools\Terminais\Antigravity-Preto\WindowsTerminal.exe"
$wtSystem   = Join-Path $env:LOCALAPPDATA "Microsoft\WindowsApps\wt.exe"
$wtExe = if (Test-Path $wtPortable) { $wtPortable } elseif (Test-Path $wtSystem) { $wtSystem } else { $null }

if ($wtExe) {
    # PowerShell 5.1 requer string unica com aspas explicitas para nomes com espacos!
    $argStr = "-w new --pos $posX,$posY --size $cols,$rows -p `"TokenPulse - Central de IAs`""
    $p = Start-Process -FilePath $wtExe -ArgumentList $argStr -PassThru
    # Garante centralizacao via Win32 MoveWindow caso o WT ignore --pos
    Start-Sleep -Milliseconds 900
    Add-Type @"
using System;
using System.Runtime.InteropServices;
public class WinCenter {
    [DllImport("user32.dll")] public static extern bool MoveWindow(IntPtr hWnd, int X, int Y, int nWidth, int nHeight, bool bRepaint);
    [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
}
"@
    $hwnd = if ($p -and $p.MainWindowHandle -ne [IntPtr]::Zero) { $p.MainWindowHandle } else { [WinCenter]::GetForegroundWindow() }
    if ($hwnd -ne [IntPtr]::Zero) {
        [WinCenter]::MoveWindow($hwnd, $posX, $posY, $targetW, $targetH, $true) | Out-Null
    }
} else {
    Start-Process -FilePath "powershell.exe" -ArgumentList "-NoExit -ExecutionPolicy Bypass -File `"$HubPs1`""
}
