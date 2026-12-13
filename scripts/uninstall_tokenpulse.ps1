$ErrorActionPreference = "SilentlyContinue"
$ProjectRoot = Split-Path -Parent $PSScriptRoot

# 1. Encerra processos ativos do TokenPulse
Get-CimInstance Win32_Process | Where-Object {
    $_.ProcessId -ne $PID -and ($_.CommandLine -match 'omnirouter\.main' -or $_.CommandLine -match 'TokenPulse\\data\\app_window_profile')
} | ForEach-Object {
    Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
}

# 2. Remove inicializacao automatica e atalhos
$toRemove = @(
    (Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\Startup\TokenPulse.vbs"),
    (Join-Path $env:USERPROFILE "Desktop\TokenPulse.lnk"),
    (Join-Path $env:USERPROFILE "Desktop\Central de IAs.lnk"),
    (Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\TokenPulse.lnk"),
    (Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\Central de IAs (TokenPulse).lnk")
)
foreach ($item in $toRemove) {
    if (Test-Path $item) { Remove-Item -Path $item -Force -ErrorAction SilentlyContinue }
}

# 3. Remove registro do Painel de Controle -> Programas e Recursos
$regPath = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\TokenPulse"
if (Test-Path $regPath) { Remove-Item -Path $regPath -Recurse -Force -ErrorAction SilentlyContinue }

# 4. Notificacao de confirmacao
Add-Type -AssemblyName System.Windows.Forms
[System.Windows.Forms.MessageBox]::Show(
    "TokenPulse foi desinstalado do Windows (atalhos, inicializacao e Painel de Controle removidos).`n`nOs arquivos do projeto em:`n$ProjectRoot`nforam preservados por seguranca.",
    "TokenPulse — Desinstalado",
    [System.Windows.Forms.MessageBoxButtons]::OK,
    [System.Windows.Forms.MessageBoxIcon]::Information
) | Out-Null
