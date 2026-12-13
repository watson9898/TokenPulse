param(
    [switch]$DryRun
)

$ErrorActionPreference = "SilentlyContinue"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$OutputEncoding = [System.Text.Encoding]::UTF8

$ProjectRoot = Split-Path -Parent $PSScriptRoot
$AgyExe = Join-Path $env:LOCALAPPDATA "agy\bin\agy.exe"
$SmartClaudePs1 = Join-Path $ProjectRoot "scripts\smart_claude.ps1"
$OllamaCliPs1 = Join-Path $ProjectRoot "scripts\ollama_cli.ps1"
$LaunchTpVbs = Join-Path $ProjectRoot "scripts\launch_tokenpulse.vbs"

# ANSI TrueColor (paleta calma low-eye-strain: fundo #111520 + Claude Terracotta + Antigravity Cyan + Ollama Pearl)
$ESC = [char]27
$RST = "$ESC[0m"
$BOLD = "$ESC[1m"
$DIM = "$ESC[2m"
$C_TEXT   = "$ESC[38;2;226;232;240m"   # #E2E8F0 texto principal suave
$C_SOFT   = "$ESC[38;2;148;163;184m"   # #94A3B8 legenda calma
$C_MUTED  = "$ESC[38;2;100;116;139m"   # #64748B divisores
$C_CLAUDE = "$ESC[38;2;224;137;104m"   # #E08968 Claude terracota quente
$C_AGY    = "$ESC[38;2;96;165;250m"    # #60A5FA Antigravity azul calmo
$C_CYAN   = "$ESC[38;2;56;189;248m"    # #38BDF8 pico cristal
$C_OLLAMA = "$ESC[38;2;241;245;249m"   # #F1F5F9 lhama branca
$C_MINT   = "$ESC[38;2;110;231;183m"   # #6EE7B7 menta calma (OK)
$C_AMBER  = "$ESC[38;2;251;191;36m"    # #FBBF24 ambar suave (atencao)
$C_CORAL  = "$ESC[38;2;248;113;113m"   # #F87171 coral suave (critico)
$C_PURPLE = "$ESC[38;2;167;139;250m"   # #A78BFA lavanda DeepSeek

function Format-Bar([int]$pct) {
    $clamped = [math]::Max(0, [math]::Min(100, $pct))
    $filled = [int][math]::Round($clamped / 10.0)
    $empty = 10 - $filled
    $col = if ($clamped -ge 55) { $C_MINT } elseif ($clamped -ge 25) { $C_AMBER } else { $C_CORAL }
    return "$col" + ([string]::new([char]0x2588, $filled)) + "$C_MUTED" + ([string]::new([char]0x2591, $empty)) + "$RST"
}

function Get-TokenPulseData {
    $res = @{ cli = $null; status = $null }
    try {
        $py = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
        $tok = & $py -c "from omnirouter.config import load_config; c,_ = load_config(); print(c.auth_token)" 2>$null
        if (-not $tok) { return $res }
        $h = @{ Authorization = "Bearer $($tok.Trim())" }
        try { $res.status = Invoke-RestMethod -Uri "http://127.0.0.1:8765/v1/quotas/status" -Headers $h -TimeoutSec 4 } catch {}
        try { $res.cli = Invoke-RestMethod -Uri "http://127.0.0.1:8765/v1/cli-monitor" -Headers $h -TimeoutSec 15 } catch {}
    } catch {}
    return $res
}

# Descobre dinamicamente o que esta instalado na maquina
$hasAgy = Test-Path $AgyExe
$hasClaude = [bool](Get-Command claude -ErrorAction SilentlyContinue)
$hasOpenCode = [bool](Get-Command opencode -ErrorAction SilentlyContinue)
$hasOllama = [bool](Get-Command ollama -ErrorAction SilentlyContinue)

# Descobre perfil secundario do Antigravity (se existir)
$profilesRoot = Join-Path $env:USERPROFILE ".agy-profiles"
$secondaryProfile = $null
if (Test-Path $profilesRoot) {
    $sub = Get-ChildItem $profilesRoot -Directory -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($sub) { $secondaryProfile = $sub.FullName }
}

$data = Get-TokenPulseData
$accounts = @()
if ($data.cli -and $data.cli.antigravity_accounts) {
    foreach ($acc in $data.cli.antigravity_accounts) {
        $r5 = [math]::Round([double]($acc.gemini_5h.remaining_pct))
        $rw = [math]::Round([double]($acc.gemini_weekly.remaining_pct))
        $accounts += [PSCustomObject]@{
            id = $acc.account_id
            label = ($acc.label -replace '^Antigravity Pro\s*[^A-Za-z0-9]+\s*', '')
            r5 = $r5; rw = $rw
            c5 = $acc.gemini_5h.countdown; cw = $acc.gemini_weekly.countdown
            score = [math]::Min($r5, $rw)
            ok = [bool]$acc.quota_ok
        }
    }
}
if ($accounts.Count -eq 0 -and $hasAgy) {
    $accounts += [PSCustomObject]@{ id = "account_a"; label = "Conta Principal"; r5 = 100; rw = 100; c5 = "--"; cw = "--"; score = 100; ok = $false }
    if ($secondaryProfile) {
        $accounts += [PSCustomObject]@{ id = "account_b"; label = "Conta Secundaria"; r5 = 100; rw = 100; c5 = "--"; cw = "--"; score = 100; ok = $false }
    }
}

$ocDay = 0; $ocWeek = 0; $ocModel = "DeepSeek"
if ($data.cli -and $data.cli.opencode) {
    $ocDay = [int]($data.cli.opencode.day_messages)
    $ocWeek = [int]($data.cli.opencode.week_messages)
    if ($data.cli.opencode.last_model) { $ocModel = $data.cli.opencode.last_model }
}

$ollamaOnline = $false; $ollamaModel = "qwen2.5:3b"; $savedTok = 0; $tpMode = "AUTO"
if ($data.status) {
    $ollamaOnline = [bool]($data.status.ollama_online)
    if ($data.status.ollama_model) { $ollamaModel = $data.status.ollama_model }
    $savedTok = [int]($data.status.total_tokens_saved)
    if ($data.status.mode) { $tpMode = $data.status.mode }
}

# Monta lista dinamica de opcoes disponiveis
$options = @()
$bestAgyIdx = -1; $bestScore = -1
foreach ($a in $accounts) {
    if ($hasAgy) {
        $idx = $options.Count + 1
        if ($a.score -gt $bestScore) { $bestScore = $a.score; $bestAgyIdx = $idx }
        $options += [PSCustomObject]@{ num = $idx; kind = "agy"; data = $a }
    }
}
if ($hasClaude)   { $options += [PSCustomObject]@{ num = ($options.Count + 1); kind = "claude"; data = $null } }
if ($hasOpenCode) { $options += [PSCustomObject]@{ num = ($options.Count + 1); kind = "opencode"; data = $null } }
if ($hasOllama)   { $options += [PSCustomObject]@{ num = ($options.Count + 1); kind = "ollama"; data = $null } }
$options += [PSCustomObject]@{ num = ($options.Count + 1); kind = "dashboard"; data = $null }

$defaultNum = if ($bestAgyIdx -gt 0) { $bestAgyIdx } else { 1 }

if ($DryRun) {
    Write-Output "HUB_V23_OK: options=$($options.Count) default=$defaultNum agy=$($accounts.Count) claude=$hasClaude opencode=$hasOpenCode ollama=$hasOllama ollamaOnline=$ollamaOnline saved=$savedTok"
    exit 0
}

# Aplica cor de fundo calma no terminal via OSC 11 (#111520) e limpa tela
Write-Host -NoNewline "$ESC]11;#111520$ESC\"
Clear-Host

# Banner dos 3 Mascotes: Claude (terracota) + Montanha Antigravity (azul-ciano) + Ollama (lhama branca)
Write-Host ""
Write-Host "    ${C_CLAUDE}  ▄████▄  ${RST}      ${C_CYAN}     ▲     ${RST}      ${C_OLLAMA}  ▄  ▄  ${RST}    ${BOLD}${C_TEXT}TokenPulse${RST} ${C_SOFT}v2.3${RST}"
Write-Host "    ${C_CLAUDE} ▐█▀██▀█▌ ${RST}      ${C_AGY}    ◢█◣    ${RST}      ${C_OLLAMA} ▐█▄▄█▌ ${RST}    ${C_CLAUDE}Claude${RST} ${C_MUTED}•${RST} ${C_AGY}Antigravity${RST} ${C_MUTED}•${RST} ${C_OLLAMA}Ollama${RST} ${C_MUTED}•${RST} ${C_PURPLE}DeepSeek${RST}"
Write-Host "    ${C_CLAUDE}  ▀████▀  ${RST}      ${C_AGY}   ◢███◣   ${RST}      ${C_OLLAMA} ▐█▀▀█▌ ${RST}    ${C_SOFT}Modo:${RST} ${C_MINT}${BOLD}$tpMode${RST}  ${C_MUTED}|${RST}  ${C_SOFT}Economia:${RST} ${C_CLAUDE}${BOLD}$($savedTok.ToString('N0')) tokens${RST}"
Write-Host "    ${C_CLAUDE}   ▌  ▐   ${RST}      ${C_CYAN} ◢███████◣ ${RST}      ${C_OLLAMA}  ████  ${RST}    ${C_MUTED}Tema Conforto Visual • Economia Multi-IA Ativa${RST}"
Write-Host ""
Write-Host "  ${C_MUTED}╭──────────────────────────────────────────────────────────────────────────╮${RST}"

foreach ($opt in $options) {
    $n = $opt.num
    switch ($opt.kind) {
        "agy" {
            $a = $opt.data
            $recTag = if ($n -eq $bestAgyIdx) { " ${C_MINT}${BOLD}★ RECOMENDADA${RST}" } else { "" }
            $bar5 = Format-Bar $a.r5
            $barW = Format-Bar $a.rw
            Write-Host ("  ${C_MUTED}│${RST}  ${C_AGY}${BOLD}[$n]${RST} ${C_TEXT}${BOLD}Antigravity${RST} ${C_SOFT}— $($a.label)${RST}$recTag")
            Write-Host ("  ${C_MUTED}│${RST}      ${C_SOFT}5h:${RST} $bar5 ${C_TEXT}$($a.r5)%${RST} ${C_MUTED}($($a.c5))${RST}   ${C_SOFT}Semanal:${RST} $barW ${C_TEXT}$($a.rw)%${RST} ${C_MUTED}($($a.cw))${RST}")
            Write-Host "  ${C_MUTED}│${RST}"
        }
        "claude" {
            Write-Host "  ${C_MUTED}│${RST}  ${C_CLAUDE}${BOLD}[$n]${RST} ${C_TEXT}${BOLD}Claude Code${RST} ${C_SOFT}— Sonnet → Haiku fallback (Auto-Economia)${RST}"
            Write-Host "  ${C_MUTED}│${RST}      ${C_MUTED}Economiza Opus por padrao; use /model so quando precisar${RST}"
            Write-Host "  ${C_MUTED}│${RST}"
        }
        "opencode" {
            Write-Host "  ${C_MUTED}│${RST}  ${C_PURPLE}${BOLD}[$n]${RST} ${C_TEXT}${BOLD}OpenCode CLI${RST} ${C_SOFT}— $ocModel${RST}"
            Write-Host "  ${C_MUTED}│${RST}      ${C_MUTED}Hoje: $ocDay msgs  •  Semana: $ocWeek msgs  •  Codigo economico${RST}"
            Write-Host "  ${C_MUTED}│${RST}"
        }
        "ollama" {
            $stTxt = if ($ollamaOnline) { "${C_MINT}ONLINE${RST}" } else { "${C_AMBER}PARADO${RST}" }
            Write-Host "  ${C_MUTED}│${RST}  ${C_OLLAMA}${BOLD}[$n]${RST} ${C_TEXT}${BOLD}Ollama Local${RST} ${C_SOFT}— $ollamaModel${RST} [$stTxt]"
            Write-Host "  ${C_MUTED}│${RST}      ${C_MUTED}100% gratis na sua maquina — ideal para SEO, textos e resumos${RST}"
            Write-Host "  ${C_MUTED}│${RST}"
        }
        "dashboard" {
            Write-Host "  ${C_MUTED}│${RST}  ${C_CYAN}${BOLD}[$n]${RST} ${C_TEXT}${BOLD}Painel TokenPulse${RST} ${C_SOFT}— Graficos, Cotas & Simulador (Windows 11)${RST}"
        }
    }
}

Write-Host "  ${C_MUTED}╰──────────────────────────────────────────────────────────────────────────╯${RST}"
Write-Host ""
$pick = Read-Host "  Escolha [1-$($options.Count)] ou Enter para abrir a recomendada [$defaultNum]"
if (-not $pick -or $pick.Trim() -eq "") { $pick = "$defaultNum" }

$selected = $options | Where-Object { "$($_.num)" -eq $pick.Trim() } | Select-Object -First 1
if (-not $selected) { $selected = $options | Where-Object { $_.num -eq $defaultNum } | Select-Object -First 1 }

switch ($selected.kind) {
    "agy" {
        $a = $selected.data
        $effort = if ($a.score -ge 60) { "medium" } else { "low" }
        Write-Host "`n  ${C_AGY}▶ Iniciando Antigravity ($($a.label) | effort=$effort)...${RST}`n"
        if ($a.id -eq "account_b" -and $secondaryProfile) {
            $env:USERPROFILE = $secondaryProfile
            $env:AGY_CLI_FORCE_FILE_TOKEN_STORAGE = "1"
        }
        & $AgyExe --dangerously-skip-permissions --effort $effort
    }
    "claude" {
        if (Test-Path $SmartClaudePs1) { & $SmartClaudePs1 } else { & claude --model sonnet --fallback-model haiku --effort medium }
    }
    "opencode" {
        Write-Host "`n  ${C_PURPLE}▶ Iniciando OpenCode CLI (DeepSeek)...${RST}`n"
        & opencode
    }
    "ollama" {
        if (Test-Path $OllamaCliPs1) { & $OllamaCliPs1 } else { & ollama run $ollamaModel }
    }
    "dashboard" {
        if (Test-Path $LaunchTpVbs) { Start-Process "wscript.exe" -ArgumentList "`"$LaunchTpVbs`"" }
    }
}
