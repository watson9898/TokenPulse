param(
    [switch]$DryRun
)

$ErrorActionPreference = "SilentlyContinue"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$OutputEncoding = [System.Text.Encoding]::UTF8

$IsAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $DryRun -and -not $IsAdmin) {
    $wtCentral = Join-Path $env:USERPROFILE "Tools\Terminais\Central-IAs\WindowsTerminal.exe"
    $wtPortable = Join-Path $env:USERPROFILE "Tools\Terminais\Antigravity-Preto\WindowsTerminal.exe"
    $wtPick = if (Test-Path $wtCentral) { $wtCentral } elseif (Test-Path $wtPortable) { $wtPortable } else { $null }
    if ($wtPick) {
        Start-Process -FilePath $wtPick -Verb RunAs -ArgumentList "-w new -p `"TokenPulse - Central de IAs`""
    } else {
        Start-Process -FilePath "powershell.exe" -Verb RunAs -ArgumentList "-NoExit -ExecutionPolicy Bypass -File `"$PSCommandPath`""
    }
    exit 0
}

$ProjectRoot = Split-Path -Parent $PSScriptRoot
$AgyExe = Join-Path $env:LOCALAPPDATA "agy\bin\agy.exe"
$SmartClaudePs1 = Join-Path $ProjectRoot "scripts\smart_claude.ps1"
$OllamaCliPs1 = Join-Path $ProjectRoot "scripts\ollama_cli.ps1"
$LaunchTpVbs = Join-Path $ProjectRoot "scripts\launch_tokenpulse.vbs"

# Paleta Claude Code Fosca & Calma (Laranja Terracota + Bege Fosco + Carvao Quente #171513)
$ESC = [char]27
$RST = "$ESC[0m"
$BOLD = "$ESC[1m"
$C_BEIGE  = "$ESC[38;2;239;231;218m"   # #EFE7DA bege fosco principal
$C_SAND   = "$ESC[38;2;204;190;170m"   # #CCBEAA bege medio calmo
$C_MUTED  = "$ESC[38;2;138;126;112m"   # #8A7E70 bordas / divisores
$C_CLAUDE = "$ESC[38;2;217;119;87m"    # #D97757 laranja fosco Claude Code
$C_AMBER  = "$ESC[38;2;232;169;104m"   # #E8A968 ambar quente suave
$C_AGY    = "$ESC[38;2;126;184;232m"   # #7EB8E8 azul suave Antigravity
$C_OLLAMA = "$ESC[38;2;245;240;232m"   # #F5F0E8 marfim Ollama
$C_SAGE   = "$ESC[38;2;118;196;148m"   # #76C494 verde salvia calmo (OK)
$C_CORAL  = "$ESC[38;2;224;114;104m"   # #E07268 coral fosco (critico)
$C_LAV    = "$ESC[38;2;180;156;224m"   # #B49CE0 lavanda fosca DeepSeek

function Format-Bar([int]$pct) {
    $clamped = [math]::Max(0, [math]::Min(100, $pct))
    $filled = [int][math]::Round($clamped / 5.0)   # 20 blocos para destaque grande
    $empty = 20 - $filled
    $col = if ($clamped -ge 55) { $C_SAGE } elseif ($clamped -ge 25) { $C_AMBER } else { $C_CORAL }
    return "$col" + ([string]::new([char]0x2588, $filled)) + "$C_MUTED" + ([string]::new([char]0x2591, $empty)) + "$RST"
}

function Get-TokenPulseData {
    $res = @{ cli = $null; status = $null }
    $dataDir = Join-Path $ProjectRoot "data"
    $tokFile = Join-Path $dataDir "hub_auth_token.txt"
    $cacheFile = Join-Path $dataDir "hub_cache.json"
    try {
        $tok = $null
        if (Test-Path $tokFile) {
            $tok = (Get-Content -Path $tokFile -Raw -ErrorAction SilentlyContinue).Trim()
        }
        if (-not $tok) {
            $py = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
            $tok = (& $py -c "from omnirouter.config import load_config; c,_ = load_config(); print(c.auth_token)" 2>$null)
            if ($tok) {
                $tok = $tok.Trim()
                New-Item -ItemType Directory -Path $dataDir -Force | Out-Null
                Set-Content -Path $tokFile -Value $tok -Encoding ASCII -NoNewline
            }
        }
        if (-not $tok) { return $res }
        $h = @{ Authorization = "Bearer $tok" }
        try { $res.status = Invoke-RestMethod -Uri "http://127.0.0.1:8765/v1/quotas/status" -Headers $h -TimeoutSec 2 } catch {}
        try { $res.cli = Invoke-RestMethod -Uri "http://127.0.0.1:8765/v1/cli-monitor" -Headers $h -TimeoutSec 3 } catch {}
        if ($res.cli -and $res.status) {
            try { $res | ConvertTo-Json -Depth 6 | Set-Content -Path $cacheFile -Encoding UTF8 } catch {}
        } elseif (Test-Path $cacheFile) {
            try {
                $cached = Get-Content -Path $cacheFile -Raw -Encoding UTF8 | ConvertFrom-Json
                if (-not $res.cli) { $res.cli = $cached.cli }
                if (-not $res.status) { $res.status = $cached.status }
            } catch {}
        }
    } catch {}
    return $res
}

$hasAgy = Test-Path $AgyExe
$hasClaude = [bool](Get-Command claude -ErrorAction SilentlyContinue)
$hasCodex = [bool](Get-Command codex -ErrorAction SilentlyContinue)
$hasOpenCode = [bool](Get-Command opencode -ErrorAction SilentlyContinue)
$hasOllama = [bool](Get-Command ollama -ErrorAction SilentlyContinue)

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

$ocDay = 0; $ocWeek = 0; $ocModel = "DeepSeek Free (deepseek-v4.1-flash-free)"
if ($data.cli -and $data.cli.opencode) {
    $ocDay = [int]($data.cli.opencode.day_messages)
    $ocWeek = [int]($data.cli.opencode.week_messages)
}

$clPlan = "FREE"; $cl5hRem = 100; $cl5hMsgs = 0; $clDayMsgs = 0; $clModel = "sonnet"
if ($data.cli -and $data.cli.claude_code) {
    if ($data.cli.claude_code.subscription_type) { $clPlan = ([string]$data.cli.claude_code.subscription_type).ToUpper() }
    if ($null -ne $data.cli.claude_code.window_5h_est_remaining_pct) { $cl5hRem = [math]::Round([double]$data.cli.claude_code.window_5h_est_remaining_pct) }
    $cl5hMsgs = [int]($data.cli.claude_code.window_5h_messages)
    $clDayMsgs = [int]($data.cli.claude_code.day_messages)
    if ($data.cli.claude_code.last_model) { $clModel = [string]$data.cli.claude_code.last_model }
}

$cxPlan = "FREE"; $cxOk = $false; $cxRem = 100; $cxWin = "Janela"; $cxCd = "--"
if ($data.cli -and $data.cli.codex) {
    $cxOk = [bool]($data.cli.codex.quota_ok)
    if ($data.cli.codex.plan_type) { $cxPlan = ([string]$data.cli.codex.plan_type).ToUpper() }
    if ($data.cli.codex.primary -and $null -ne $data.cli.codex.primary.remaining_pct) {
        $cxRem = [math]::Round([double]$data.cli.codex.primary.remaining_pct)
        if ($data.cli.codex.primary.window_label) { $cxWin = [string]$data.cli.codex.primary.window_label }
        if ($data.cli.codex.primary.countdown) { $cxCd = [string]$data.cli.codex.primary.countdown }
    }
}

$ollamaOnline = $false; $ollamaModel = "qwen2.5:3b"; $savedTok = 0; $tpMode = "AUTO"
if ($data.status) {
    $ollamaOnline = [bool]($data.status.ollama_online)
    if ($data.status.ollama_model) { $ollamaModel = $data.status.ollama_model }
    $savedTok = [int]($data.status.total_tokens_saved)
    if ($data.status.mode) { $tpMode = $data.status.mode }
}

$options = @()
$bestAgyIdx = -1; $bestScore = -1
foreach ($a in $accounts) {
    if ($hasAgy) {
        $idx = $options.Count + 1
        if ($a.score -gt $bestScore) { $bestScore = $a.score; $bestAgyIdx = $idx }
        $options += [PSCustomObject]@{ num = $idx; kind = "agy"; data = $a }
    }
}
$options += [PSCustomObject]@{ num = ($options.Count + 1); kind = "claude"; data = $null }
$options += [PSCustomObject]@{ num = ($options.Count + 1); kind = "codex"; data = $null }
$options += [PSCustomObject]@{ num = ($options.Count + 1); kind = "opencode"; data = $null }
$options += [PSCustomObject]@{ num = ($options.Count + 1); kind = "ollama"; data = $null }
$options += [PSCustomObject]@{ num = ($options.Count + 1); kind = "dashboard"; data = $null }
$options += [PSCustomObject]@{ num = ($options.Count + 1); kind = "arsenal"; data = $null }

$defaultNum = if ($bestAgyIdx -gt 0) { $bestAgyIdx } else { 1 }

if ($DryRun) {
    Write-Output "HUB_V241_OK: options=$($options.Count) default=$defaultNum agy=$($accounts.Count) claude=$hasClaude opencode=$hasOpenCode ollama=$hasOllama"
    exit 0
}

# Fundo fosco quente (#171513) e limpa tela
Write-Host -NoNewline "$ESC]11;#171513$ESC\"
Clear-Host

Write-Host ""
Write-Host "    ${C_CLAUDE}╭────────────────────────────────────────────────────────────────────────────────────────────╮${RST}"
Write-Host "    ${C_CLAUDE}│${RST}                                                                                            ${C_CLAUDE}│${RST}"
Write-Host "    ${C_CLAUDE}│${RST}   ${C_CLAUDE}${BOLD}✦ CLAUDE${RST}   ${C_MUTED}│${RST}   ${C_AGY}${BOLD}▲ ANTIGRAVITY${RST}   ${C_MUTED}│${RST}   ${C_SAGE}${BOLD}◉ GPT CODEX${RST}   ${C_MUTED}│${RST}   ${C_OLLAMA}${BOLD}◈ OLLAMA${RST}   ${C_MUTED}│${RST}   ${C_LAV}${BOLD}◇ DEEPSEEK${RST}   ${C_CLAUDE}│${RST}"
Write-Host "    ${C_CLAUDE}│${RST}                                                                                            ${C_CLAUDE}│${RST}"
$adminBadge = if ($IsAdmin) { "${C_SAGE}${BOLD}ADMIN${RST}" } else { "${C_AMBER}USER${RST}" }
Write-Host "    ${C_CLAUDE}│${RST}    ${BOLD}${C_BEIGE}TokenPulse v2.9${RST}  ${C_MUTED}•${RST}  ${C_SAND}Modo:${RST} ${C_CLAUDE}${BOLD}$tpMode${RST}  ${C_MUTED}•${RST}  ${C_SAND}Tokens Economizados:${RST} ${C_SAGE}${BOLD}$($savedTok.ToString('N0'))${RST}   ${C_MUTED}•${RST}  [$adminBadge]           ${C_CLAUDE}│${RST}"
Write-Host "    ${C_CLAUDE}╰────────────────────────────────────────────────────────────────────────────────────────────╯${RST}"
Write-Host ""
Write-Host "    ${C_MUTED}╭────────────────────────────────────────────────────────────────────────────────────────────╮${RST}"

foreach ($opt in $options) {
    $n = $opt.num
    switch ($opt.kind) {
        "agy" {
            $a = $opt.data
            $recTag = if ($n -eq $bestAgyIdx) { "   ${C_CLAUDE}${BOLD}★ RECOMENDADA AGORA${RST}" } else { "" }
            $bar5 = Format-Bar $a.r5
            $barW = Format-Bar $a.rw
            Write-Host ("    ${C_MUTED}│${RST}   ${C_CLAUDE}${BOLD}[$n]${RST}  ${C_BEIGE}${BOLD}Antigravity CLI${RST}  ${C_SAND}— $($a.label)${RST}$recTag")
            Write-Host ("    ${C_MUTED}│${RST}        ${C_SAND}Janela 5h:${RST} $bar5 ${C_BEIGE}${BOLD}$($a.r5)%${RST} ${C_MUTED}($($a.c5))${RST}")
            Write-Host ("    ${C_MUTED}│${RST}        ${C_SAND}Semanal  :${RST} $barW ${C_BEIGE}${BOLD}$($a.rw)%${RST} ${C_MUTED}($($a.cw))${RST}")
            Write-Host "    ${C_MUTED}│${RST}"
        }
        "claude" {
            $cTag = if ($hasClaude) { "${C_SAGE}[$clPlan]${RST}" } else { "${C_AMBER}[Instalar 1-clique]${RST}" }
            $barCl = Format-Bar $cl5hRem
            Write-Host "    ${C_MUTED}│${RST}   ${C_CLAUDE}${BOLD}[$n]${RST}  ${C_BEIGE}${BOLD}Claude Code${RST}      ${C_SAND}— $clModel (Auto-Economia)${RST}  $cTag"
            Write-Host "    ${C_MUTED}│${RST}        ${C_SAND}5h (est.):${RST} $barCl ${C_BEIGE}${BOLD}$cl5hRem%${RST} ${C_MUTED}($cl5hMsgs msgs 5h • $clDayMsgs hoje)${RST}"
            Write-Host "    ${C_MUTED}│${RST}"
        }
        "codex" {
            $gTag = if ($hasCodex) { "${C_SAGE}[$cxPlan]${RST}" } else { "${C_AMBER}[Instalar 1-clique]${RST}" }
            Write-Host "    ${C_MUTED}│${RST}   ${C_SAGE}${BOLD}[$n]${RST}  ${C_BEIGE}${BOLD}OpenAI Codex${RST}     ${C_SAND}— ChatGPT / GPT CLI${RST}  $gTag"
            if ($cxOk) {
                $barCx = Format-Bar $cxRem
                Write-Host "    ${C_MUTED}│${RST}        ${C_SAND}$($cxWin.PadRight(9)):${RST} $barCx ${C_BEIGE}${BOLD}$cxRem%${RST} ${C_MUTED}($cxCd)${RST}"
            } else {
                Write-Host "    ${C_MUTED}│${RST}        ${C_MUTED}Abra o Codex CLI ao menos uma vez para ler a cota oficial${RST}"
            }
            Write-Host "    ${C_MUTED}│${RST}"
        }
        "opencode" {
            $ocTag = if ($hasOpenCode) { "${C_SAGE}[PRONTO]${RST}" } else { "${C_AMBER}[Instalar 1-clique]${RST}" }
            Write-Host "    ${C_MUTED}│${RST}   ${C_LAV}${BOLD}[$n]${RST}  ${C_BEIGE}${BOLD}OpenCode CLI${RST}     ${C_SAND}— $ocModel${RST}  $ocTag"
            Write-Host "    ${C_MUTED}│${RST}        ${C_MUTED}Hoje: $ocDay msgs  •  Semana: $ocWeek msgs  •  Otimo para scripts e codigo rotineiro${RST}"
            Write-Host "    ${C_MUTED}│${RST}"
        }
        "ollama" {
            $stTxt = if (-not $hasOllama) { "${C_AMBER}Instalar 1-clique${RST}" } elseif ($ollamaOnline) { "${C_SAGE}${BOLD}ONLINE${RST}" } else { "${C_AMBER}PARADO${RST}" }
            Write-Host "    ${C_MUTED}│${RST}   ${C_OLLAMA}${BOLD}[$n]${RST}  ${C_BEIGE}${BOLD}Ollama Local${RST}     ${C_SAND}— $ollamaModel${RST}  [$stTxt]"
            Write-Host "    ${C_MUTED}│${RST}        ${C_MUTED}100% gratis na sua GPU/RAM • ideal para SEO, textos em lote e resumo de logs${RST}"
            Write-Host "    ${C_MUTED}│${RST}"
        }
        "dashboard" {
            Write-Host "    ${C_MUTED}│${RST}   ${C_AMBER}${BOLD}[$n]${RST}  ${C_BEIGE}${BOLD}Painel TokenPulse${RST} ${C_SAND}— Dashboard Windows 11 + Graficos & Simulador${RST}"
            Write-Host "    ${C_MUTED}│${RST}"
        }
        "arsenal" {
            Write-Host "    ${C_MUTED}│${RST}   ${C_SAGE}${BOLD}[$n]${RST}  ${C_BEIGE}${BOLD}Arsenal & Skills${RST}  ${C_SAND}— 24 Ferramentas/Repositorios (3D, Video, APKs, Web, FinOps)${RST}"
        }
    }
}

Write-Host "    ${C_MUTED}╰────────────────────────────────────────────────────────────────────────────────────────────╯${RST}"
Write-Host ""
$pick = Read-Host "    Escolha [1-$($options.Count)] ou pressione Enter para abrir a recomendada [$defaultNum]"
if (-not $pick -or $pick.Trim() -eq "") { $pick = "$defaultNum" }

$selected = $options | Where-Object { "$($_.num)" -eq $pick.Trim() } | Select-Object -First 1
if (-not $selected) { $selected = $options | Where-Object { $_.num -eq $defaultNum } | Select-Object -First 1 }

switch ($selected.kind) {
    "agy" {
        $a = $selected.data
        $effort = if ($a.score -ge 60) { "medium" } else { "low" }
        Write-Host "`n    ${C_CLAUDE}▶ Abrindo Antigravity ($($a.label) | effort=$effort)...${RST}`n"
        if ($a.id -eq "account_b" -and $secondaryProfile) {
            $env:USERPROFILE = $secondaryProfile
            $env:AGY_CLI_FORCE_FILE_TOKEN_STORAGE = "1"
        }
        & $AgyExe --dangerously-skip-permissions --effort $effort
    }
    "claude" {
        if (-not $hasClaude) {
            Write-Host "`n    ${C_CLAUDE}▶ Instalando Claude Code CLI via npm...${RST}`n"
            & npm install -g @anthropic-ai/claude-code
        }
        if (Test-Path $SmartClaudePs1) { & $SmartClaudePs1 } else { & claude --model sonnet --fallback-model haiku --effort medium }
    }
    "codex" {
        if (-not $hasCodex) {
            Write-Host "`n    ${C_SAGE}▶ Instalando OpenAI Codex CLI (GPT) via npm...${RST}`n"
            & npm install -g @openai/codex
        }
        Write-Host "`n    ${C_SAGE}▶ Abrindo OpenAI Codex CLI (GPT)...${RST}`n"
        & codex
    }
    "opencode" {
        if (-not $hasOpenCode) {
            Write-Host "`n    ${C_LAV}▶ Instalando OpenCode CLI via npm...${RST}`n"
            & npm install -g opencode-ai
        }
        Write-Host "`n    ${C_LAV}▶ Abrindo OpenCode CLI em DeepSeek Free (opencode/deepseek-v4.1-flash-free)...${RST}`n"
        & opencode -m opencode/deepseek-v4.1-flash-free
    }
    "ollama" {
        if (-not $hasOllama) {
            Write-Host "`n    ${C_SAGE}▶ Instalando Ollama Local via winget...${RST}`n"
            & winget install -e --id Ollama.Ollama --accept-package-agreements --accept-source-agreements
        }
        if (Test-Path $OllamaCliPs1) { & $OllamaCliPs1 } else { & ollama run $ollamaModel }
    }
    "dashboard" {
        if (Test-Path $LaunchTpVbs) { Start-Process "wscript.exe" -ArgumentList "`"$LaunchTpVbs`"" }
    }
    "arsenal" {
        $catFile = Join-Path $ProjectRoot "config\arsenal_catalog.json"
        if (Test-Path $catFile) {
            $cat = Get-Content $catFile -Raw -Encoding UTF8 | ConvertFrom-Json
            Clear-Host
            Write-Host "`n    ${C_CLAUDE}${BOLD}★  ARSENAL RECOMENDADO TOKENPULSE (v2.5)  ★${RST}"
            Write-Host "    ${C_SAND}Ferramentas, Skills e Repositorios em destaque prontos para instalar:${RST}`n"
            foreach ($c in $cat.categories) {
                Write-Host "    ${C_CLAUDE}${BOLD}▸ $($c.title)${RST}  ${C_MUTED}— $($c.desc)${RST}"
                foreach ($it in $c.items) {
                    Write-Host "      ${C_BEIGE}• $($it.name)${RST} ${C_AMBER}[$($it.badge)]${RST}"
                    Write-Host "        ${C_SAND}$($it.summary)${RST}"
                    Write-Host "        ${C_SAGE}Instalar:${RST} ${C_BEIGE}$($it.install_cmd)${RST}  ${C_MUTED}($($it.url))${RST}"
                }
                Write-Host ""
            }
            Write-Host "    ${C_SAND}Dica: abra o Painel TokenPulse -> aba 'Arsenal & Skills' para copiar comandos com 1 clique!${RST}`n"
        }
    }
}
