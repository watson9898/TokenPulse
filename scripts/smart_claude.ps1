param(
    [switch]$Eco,
    [switch]$DryRun
)

$ErrorActionPreference = "SilentlyContinue"

# Estrategia automatica de economia no Claude Code:
# Padrao: Sonnet (otimo custo-beneficio, evita gastar Opus) + fallback automatico para Haiku + effort medium
# Modo -Eco: Haiku (ultra-economico, effort low) + fallback para Sonnet
if ($Eco) {
    $model = "haiku"
    $fallback = "sonnet"
    $effort = "low"
    $modeLabel = "Economia Maxima (Haiku -> Sonnet fallback)"
} else {
    $model = "sonnet"
    $fallback = "haiku"
    $effort = "medium"
    $modeLabel = "Economia Inteligente (Sonnet -> Haiku fallback, sem queimar Opus)"
}

Write-Host ""
Write-Host "  [TokenPulse Auto-Economia | Claude Code]" -ForegroundColor DarkYellow
Write-Host "  Modelo: $model  |  Fallback: $fallback  |  Esforco: $effort" -ForegroundColor Gray
Write-Host "  $modeLabel" -ForegroundColor DarkGray
Write-Host "  Dica: use /model dentro do chat so quando precisar de Opus para algo muito complexo." -ForegroundColor DarkGray
Write-Host ""

if ($DryRun) {
    Write-Output "DRYRUN: model=$model fallback=$fallback effort=$effort"
    exit 0
}

& claude --model $model --fallback-model $fallback --effort $effort
