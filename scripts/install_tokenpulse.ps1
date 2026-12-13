$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $PSScriptRoot
$IconPath    = Join-Path $ProjectRoot "assets\tokenpulse.ico"
$HubIconPath = Join-Path $ProjectRoot "assets\central_ia.ico"
if (-not (Test-Path $HubIconPath)) { $HubIconPath = $IconPath }
$VbsLauncher = Join-Path $ProjectRoot "scripts\launch_tokenpulse.vbs"
$HubVbs      = Join-Path $ProjectRoot "scripts\launch_central_ias.vbs"
$HubPs1      = Join-Path $ProjectRoot "scripts\smart_ai_hub.ps1"
$PywExe      = Join-Path $ProjectRoot ".venv\Scripts\pythonw.exe"
$PyExe       = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
$UninstallPs = Join-Path $ProjectRoot "scripts\uninstall_tokenpulse.ps1"

Write-Host "[TokenPulse] Instalando v2.8.0 a partir de: $ProjectRoot" -ForegroundColor Cyan

# 1b. Verifica e instala CLIs de IA ausentes (Ollama, Claude Code, Codex GPT, OpenCode) para o usuario so fazer login
Write-Host "[TokenPulse] Verificando CLIs de IA instaladas..." -ForegroundColor Cyan
$hasWinget = [bool](Get-Command winget -ErrorAction SilentlyContinue)
$hasNpm    = [bool](Get-Command npm -ErrorAction SilentlyContinue)
if (-not (Get-Command ollama -ErrorAction SilentlyContinue) -and $hasWinget) {
    Write-Host "  -> Instalando Ollama Local (gratis) via winget..." -ForegroundColor DarkCyan
    try { & winget install -e --id Ollama.Ollama --silent --accept-package-agreements --accept-source-agreements 2>&1 | Out-Null } catch {}
}
if (-not (Get-Command claude -ErrorAction SilentlyContinue) -and $hasNpm) {
    Write-Host "  -> Instalando Claude Code CLI via npm..." -ForegroundColor DarkYellow
    try { & npm install -g @anthropic-ai/claude-code 2>&1 | Out-Null } catch {}
}
if (-not (Get-Command codex -ErrorAction SilentlyContinue) -and $hasNpm) {
    Write-Host "  -> Instalando OpenAI Codex CLI (GPT) via npm..." -ForegroundColor Green
    try { & npm install -g @openai/codex 2>&1 | Out-Null } catch {}
}
if (-not (Get-Command opencode -ErrorAction SilentlyContinue) -and $hasNpm) {
    Write-Host "  -> Instalando OpenCode CLI (DeepSeek) via npm..." -ForegroundColor Magenta
    try { & npm install -g opencode-ai 2>&1 | Out-Null } catch {}
}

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

# 2. Configura tema calmo futurista ("TokenPulse Calm") no Windows Terminal (se instalado)
$wtSettingsCandidates = @(
    (Join-Path $env:LOCALAPPDATA "Packages\Microsoft.WindowsTerminal_8wekyb3d8bbwe\LocalState\settings.json"),
    (Join-Path $env:USERPROFILE "Tools\Terminais\Antigravity-Preto\settings\settings.json")
)
$calmScheme = [ordered]@{
    name                = "TokenPulse Calm"
    background          = "#171513"
    foreground          = "#EFE7DA"
    cursorColor         = "#D97757"
    selectionBackground = "#332B24"
    black               = "#1F1C18"
    red                 = "#E07268"
    green               = "#76C494"
    yellow              = "#E8A968"
    blue                = "#7EB8E8"
    purple              = "#B49CE0"
    cyan                = "#7BC5C8"
    white               = "#EFE7DA"
    brightBlack         = "#8A7E70"
    brightRed           = "#F09B93"
    brightGreen         = "#9CD9B3"
    brightYellow        = "#F2C694"
    brightBlue          = "#A8D1F2"
    brightPurple        = "#CEC0EB"
    brightCyan          = "#A6DCDE"
    brightWhite         = "#FAF6F0"
}
$hubProfileGuid = "{70ce0b1e-5a1f-4d88-9b30-70ce0b1e2300}"
$hubProfileObj = [ordered]@{
    guid              = $hubProfileGuid
    name              = "TokenPulse - Central de IAs"
    commandline       = "powershell.exe -NoExit -ExecutionPolicy Bypass -File `"$HubPs1`""
    startingDirectory = $env:USERPROFILE
    icon              = $HubIconPath
    colorScheme       = "TokenPulse Calm"
    tabColor          = "#241F1B"
    padding           = "22, 18, 22, 18"
    useAcrylic        = $true
    opacity           = 95
    font              = [ordered]@{ face = "Cascadia Code"; size = 12 }
}

foreach ($wtCfg in $wtSettingsCandidates) {
    if (Test-Path $wtCfg) {
        try {
            $raw = Get-Content $wtCfg -Raw -Encoding UTF8
            $json = $raw | ConvertFrom-Json
            if ($null -eq $json.schemes) { $json | Add-Member -NotePropertyName schemes -NotePropertyValue @() }
            $schemes = @($json.schemes | Where-Object { $_.name -ne "TokenPulse Calm" })
            $schemes += [PSCustomObject]$calmScheme
            $json.schemes = $schemes

            if ($json.profiles -and $json.profiles.list) {
                $plist = @($json.profiles.list | Where-Object { $_.guid -ne $hubProfileGuid -and $_.name -ne "TokenPulse - Central de IAs" })
                $plist += [PSCustomObject]$hubProfileObj
                $json.profiles.list = $plist
            }
            $json | ConvertTo-Json -Depth 16 | Set-Content -Path $wtCfg -Encoding UTF8
            Write-Host "[TokenPulse] Tema 'TokenPulse Calm' configurado em: $wtCfg" -ForegroundColor Green
        } catch {}
    }
}

# 3. Cria/atualiza atalhos com icone (Dashboard + Central Unificada de IAs)
$Wsh = New-Object -ComObject WScript.Shell
$dashShortcuts = @(
    (Join-Path $env:USERPROFILE "Desktop\TokenPulse.lnk"),
    (Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\TokenPulse.lnk")
)
$pinnedPath = Join-Path $env:APPDATA "Microsoft\Internet Explorer\Quick Launch\User Pinned\TaskBar\TokenPulse.lnk"
if (Test-Path $pinnedPath) { $dashShortcuts += $pinnedPath }

foreach ($lnk in $dashShortcuts) {
    $sc = $Wsh.CreateShortcut($lnk)
    $sc.TargetPath = "$env:SystemRoot\System32\wscript.exe"
    $sc.Arguments = "`"$VbsLauncher`""
    $sc.WorkingDirectory = $ProjectRoot
    $sc.Description = "TokenPulse — Painel de Cotas & IAs"
    if (Test-Path $IconPath) { $sc.IconLocation = "$IconPath,0" }
    $sc.Save()
}

# Atalho Central Unificada de IAs (abre centralizada e ~2.5x maior via launch_central_ias.vbs)
$hubShortcuts = @(
    (Join-Path $env:USERPROFILE "Desktop\Central de IAs.lnk"),
    (Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\Central de IAs (TokenPulse).lnk")
)
foreach ($hlnk in $hubShortcuts) {
    $sc = $Wsh.CreateShortcut($hlnk)
    $sc.TargetPath = "$env:SystemRoot\System32\wscript.exe"
    $sc.Arguments = "`"$HubVbs`""
    $sc.WorkingDirectory = $env:USERPROFILE
    $sc.Description = "Central Unificada de IAs (Antigravity + Claude Code + OpenCode DeepSeek + Ollama + Arsenal)"
    if (Test-Path $HubIconPath) { $sc.IconLocation = "$HubIconPath,0" }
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

# 4. Inicializacao automatica silenciosa com o Windows (Startup)
$startupVbs = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\Startup\TokenPulse.vbs"
$vbsContent = @"
Set WshShell = CreateObject("WScript.Shell")
WshShell.CurrentDirectory = "$ProjectRoot"
WshShell.Run """$PywExe"" -m omnirouter.main", 0, False
"@
Set-Content -Path $startupVbs -Value $vbsContent -Encoding ASCII

# 5. Registra no Painel de Controle -> Programas e Recursos (HKCU Uninstall)
$regPath = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\TokenPulse"
if (-not (Test-Path $regPath)) { New-Item -Path $regPath -Force | Out-Null }
$sizeKB = [int][math]::Round(((Get-ChildItem $ProjectRoot -Recurse -File -ErrorAction SilentlyContinue | Measure-Object -Property Length -Sum).Sum) / 1KB)
Set-ItemProperty -Path $regPath -Name "DisplayName"      -Value "TokenPulse"
Set-ItemProperty -Path $regPath -Name "DisplayVersion"   -Value "2.8.0"
Set-ItemProperty -Path $regPath -Name "Publisher"        -Value "TokenPulse Local AI"
Set-ItemProperty -Path $regPath -Name "InstallLocation"  -Value $ProjectRoot
Set-ItemProperty -Path $regPath -Name "InstallDate"      -Value (Get-Date -Format "yyyyMMdd")
Set-ItemProperty -Path $regPath -Name "EstimatedSize"    -Value $sizeKB -Type DWord
Set-ItemProperty -Path $regPath -Name "NoModify"         -Value 1 -Type DWord
Set-ItemProperty -Path $regPath -Name "NoRepair"         -Value 1 -Type DWord
if (Test-Path $HubIconPath) {
    Set-ItemProperty -Path $regPath -Name "DisplayIcon"  -Value $HubIconPath
}
Set-ItemProperty -Path $regPath -Name "UninstallString"  -Value "powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$UninstallPs`""

# 6. Atualiza referencias MCP antigas se existirem
$mcpFiles = @(
    (Join-Path $env:USERPROFILE ".claude.json"),
    (Join-Path $env:USERPROFILE ".gemini\antigravity\mcp_config.json"),
    (Join-Path $env:USERPROFILE ".gemini\config\mcp_config.json")
)
foreach ($mf in $mcpFiles) {
    if (Test-Path $mf) {
        $raw = Get-Content $mf -Raw -Encoding UTF8
        if ($raw -match 'omnirouter-ai-v2') {
            $updated = $raw.Replace("omnirouter-ai-v2\\omnirouter", "TokenPulse").Replace("omnirouter-ai-v2/omnirouter", "TokenPulse").Replace("omnirouter-ai-v2\omnirouter", "TokenPulse")
            Set-Content -Path $mf -Value $updated -Encoding UTF8 -NoNewline
        }
    }
}

# 7. Promove icone na bandeja do Windows 11
Get-ChildItem "HKCU:\Control Panel\NotifyIconSettings" -ErrorAction SilentlyContinue | ForEach-Object {
    $p = Get-ItemProperty $_.PSPath -ErrorAction SilentlyContinue
    if ($p.InitialTooltip -match 'TokenPulse|OmniRouter' -or $p.ExecutablePath -match 'cpython-3\.11.*pythonw') {
        Set-ItemProperty -Path $_.PSPath -Name "IsPromoted" -Value 1 -Type DWord -ErrorAction SilentlyContinue
    }
}

Write-Host "[TokenPulse] Instalacao v2.8.0 concluida com sucesso!" -ForegroundColor Green
