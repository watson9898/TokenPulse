param(
    [switch]$CliOnly,
    [switch]$NoLaunch
)

$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $PSScriptRoot
Set-Location $ProjectRoot

Write-Host "[1/4] Verificando gerenciador de ambiente Python..." -ForegroundColor Cyan

$uvCmd = Get-Command uv -ErrorAction SilentlyContinue
if (-not $uvCmd) {
    $localUv = Join-Path $env:USERPROFILE ".local\bin\uv.exe"
    $cargoUv = Join-Path $env:USERPROFILE ".cargo\bin\uv.exe"
    if (Test-Path $localUv) {
        $env:PATH = "$(Split-Path $localUv);$env:PATH"
        $uvCmd = Get-Command uv -ErrorAction SilentlyContinue
    } elseif (Test-Path $cargoUv) {
        $env:PATH = "$(Split-Path $cargoUv);$env:PATH"
        $uvCmd = Get-Command uv -ErrorAction SilentlyContinue
    }
}

$useUv = $false
if (-not $uvCmd) {
    Write-Host "  -> Instalando 'uv' em espaco de usuario (sem privilegios de administrador)..." -ForegroundColor Yellow
    try {
        irm https://astral.sh/uv/install.ps1 | iex
        $env:PATH = "$env:USERPROFILE\.local\bin;$env:USERPROFILE\.cargo\bin;$env:PATH"
        $uvCmd = Get-Command uv -ErrorAction SilentlyContinue
        if ($uvCmd) { $useUv = $true }
    } catch {
        Write-Host "  -> Nao foi possivel instalar 'uv' automaticamente. Usando fallback Python venv." -ForegroundColor DarkYellow
    }
} else {
    $useUv = $true
}

$VenvDir = Join-Path $ProjectRoot ".venv"
$VenvPython = Join-Path $VenvDir "Scripts\python.exe"
$VenvOmni = Join-Path $VenvDir "Scripts\omni.exe"

Write-Host "[2/4] Provisionando ambiente isolado (.venv)..." -ForegroundColor Cyan
if ($useUv) {
    if (-not (Test-Path $VenvPython)) {
        & uv venv --python 3.11 $VenvDir
        if ($LASTEXITCODE -ne 0) {
            & uv venv $VenvDir
        }
    }
    Write-Host "[3/4] Instalando dependencias do OmniRouter AI..." -ForegroundColor Cyan
    & uv pip install --python $VenvPython -e "$ProjectRoot[windows]"
    if ($LASTEXITCODE -ne 0) {
        & uv pip install --python $VenvPython -e $ProjectRoot
    }
} else {
    $pyCmd = Get-Command python -ErrorAction SilentlyContinue
    if (-not $pyCmd) { $pyCmd = Get-Command py -ErrorAction SilentlyContinue }
    if (-not $pyCmd) {
        Write-Host "[ERRO] Python 3.11+ nao encontrado. Instale Python 3.11+ em https://python.org e execute install.bat novamente." -ForegroundColor Red
        exit 1
    }
    if (-not (Test-Path $VenvPython)) {
        & $pyCmd.Source -m venv $VenvDir
    }
    Write-Host "[3/4] Instalando dependencias via pip..." -ForegroundColor Cyan
    & $VenvPython -m pip install --upgrade pip
    & $VenvPython -m pip install -e "$ProjectRoot[windows]"
    if ($LASTEXITCODE -ne 0) {
        & $VenvPython -m pip install -e $ProjectRoot
    }
}

Write-Host "[4/4] Ambiente pronto!" -ForegroundColor Green

if ($NoLaunch) {
    Write-Host "Instalacao concluida. Execute '.venv\Scripts\omni.exe start' para iniciar." -ForegroundColor Green
    exit 0
}

Write-Host "Abrindo Assistente de Configuracao Autonoma do OmniRouter AI..." -ForegroundColor Cyan
if ($CliOnly) {
    & $VenvOmni setup --cli
} else {
    & $VenvOmni start --open-browser
}
