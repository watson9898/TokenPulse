$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $PSScriptRoot
$IconPath    = Join-Path $ProjectRoot "assets\tokenpulse.ico"
$VbsLauncher = Join-Path $ProjectRoot "scripts\launch_tokenpulse.vbs"
$PywExe      = Join-Path $ProjectRoot ".venv\Scripts\pythonw.exe"
$PyExe       = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
$UninstallPs = Join-Path $ProjectRoot "scripts\uninstall_tokenpulse.ps1"

Write-Host "[TokenPulse] Instalando a partir de: $ProjectRoot" -ForegroundColor Cyan

# 1. Garante ambiente virtual e dependencias
if (-not (Test-Path $PywExe)) {
    Push-Location $ProjectRoot
    if (Get-Command uv -ErrorAction SilentlyContinue) {
        & uv venv .venv --python 3.11
        & uv pip install --python $PyExe -e .
    } else {
        & python -m venv .venv
        & (Join-Path $ProjectRoot ".venv\Scripts\pip.exe") install -e .
    }
    Pop-Location
}

# 2. Cria/atualiza atalhos com icone
$Wsh = New-Object -ComObject WScript.Shell
$shortcutPaths = @(
    (Join-Path $env:USERPROFILE "Desktop\TokenPulse.lnk"),
    (Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\TokenPulse.lnk")
)
$pinnedPath = Join-Path $env:APPDATA "Microsoft\Internet Explorer\Quick Launch\User Pinned\TaskBar\TokenPulse.lnk"
if (Test-Path $pinnedPath) { $shortcutPaths += $pinnedPath }

foreach ($lnk in $shortcutPaths) {
    $sc = $Wsh.CreateShortcut($lnk)
    $sc.TargetPath = "$env:SystemRoot\System32\wscript.exe"
    $sc.Arguments = "`"$VbsLauncher`""
    $sc.WorkingDirectory = $ProjectRoot
    $sc.Description = "TokenPulse — Central de Cotas & IAs"
    if (Test-Path $IconPath) { $sc.IconLocation = "$IconPath,0" }
    $sc.Save()
}

# Atualiza atalho Ollama CLI na Area de Trabalho se existir
$ollamaLnk = Join-Path $env:USERPROFILE "Desktop\Ollama CLI.lnk"
$ollamaPs1 = Join-Path $ProjectRoot "scripts\ollama_cli.ps1"
if ((Test-Path $ollamaLnk) -and (Test-Path $ollamaPs1)) {
    $sc = $Wsh.CreateShortcut($ollamaLnk)
    $sc.Arguments = "-w new --title `"Ollama CLI`" powershell.exe -NoProfile -ExecutionPolicy Bypass -File `"$ollamaPs1`""
    $sc.Save()
}

# 3. Inicializacao automatica silenciosa com o Windows (Startup)
$startupVbs = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\Startup\TokenPulse.vbs"
$vbsContent = @"
Set WshShell = CreateObject("WScript.Shell")
WshShell.CurrentDirectory = "$ProjectRoot"
WshShell.Run """$PywExe"" -m omnirouter.main", 0, False
"@
Set-Content -Path $startupVbs -Value $vbsContent -Encoding ASCII

# 4. Registra no Painel de Controle -> Programas e Recursos (HKCU Uninstall)
$regPath = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\TokenPulse"
if (-not (Test-Path $regPath)) { New-Item -Path $regPath -Force | Out-Null }
$sizeKB = [int][math]::Round(((Get-ChildItem $ProjectRoot -Recurse -File -ErrorAction SilentlyContinue | Measure-Object -Property Length -Sum).Sum) / 1KB)
Set-ItemProperty -Path $regPath -Name "DisplayName"      -Value "TokenPulse"
Set-ItemProperty -Path $regPath -Name "DisplayVersion"   -Value "2.2.0"
Set-ItemProperty -Path $regPath -Name "Publisher"        -Value "TokenPulse Local AI"
Set-ItemProperty -Path $regPath -Name "InstallLocation"  -Value $ProjectRoot
Set-ItemProperty -Path $regPath -Name "InstallDate"      -Value (Get-Date -Format "yyyyMMdd")
Set-ItemProperty -Path $regPath -Name "EstimatedSize"    -Value $sizeKB -Type DWord
Set-ItemProperty -Path $regPath -Name "NoModify"         -Value 1 -Type DWord
Set-ItemProperty -Path $regPath -Name "NoRepair"         -Value 1 -Type DWord
if (Test-Path $IconPath) {
    Set-ItemProperty -Path $regPath -Name "DisplayIcon"  -Value $IconPath
}
Set-ItemProperty -Path $regPath -Name "UninstallString"  -Value "powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$UninstallPs`""

# 5. Atualiza referencias MCP antigas (omnirouter-ai-v2 -> TokenPulse)
$mcpFiles = @(
    (Join-Path $env:USERPROFILE ".claude.json"),
    (Join-Path $env:USERPROFILE ".gemini\antigravity\mcp_config.json")
)
foreach ($mf in $mcpFiles) {
    if (Test-Path $mf) {
        $raw = Get-Content $mf -Raw -Encoding UTF8
        if ($raw -match 'omnirouter-ai-v2') {
            $updated = $raw.Replace("omnirouter-ai-v2\\omnirouter", "TokenPulse").Replace("omnirouter-ai-v2/omnirouter", "TokenPulse").Replace("omnirouter-ai-v2\omnirouter", "TokenPulse")
            Set-Content -Path $mf -Value $updated -Encoding UTF8 -NoNewline
            Write-Host "[TokenPulse] Atualizado caminho MCP em: $mf" -ForegroundColor Green
        }
    }
}

# 6. Promove icone na bandeja do Windows 11
Get-ChildItem "HKCU:\Control Panel\NotifyIconSettings" -ErrorAction SilentlyContinue | ForEach-Object {
    $p = Get-ItemProperty $_.PSPath -ErrorAction SilentlyContinue
    if ($p.InitialTooltip -match 'TokenPulse|OmniRouter' -or $p.ExecutablePath -match 'cpython-3\.11.*pythonw') {
        Set-ItemProperty -Path $_.PSPath -Name "IsPromoted" -Value 1 -Type DWord -ErrorAction SilentlyContinue
    }
}

Write-Host "[TokenPulse] Instalacao concluida com sucesso!" -ForegroundColor Green
