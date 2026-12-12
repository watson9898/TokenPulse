$Host.UI.RawUI.WindowTitle = "Ollama CLI — IA Local (0 tokens)"
$ollama = "$env:LOCALAPPDATA\Programs\Ollama\ollama.exe"
if (-not (Test-Path $ollama)) {
    $cmd = Get-Command ollama -ErrorAction SilentlyContinue
    if ($cmd) { $ollama = $cmd.Source }
}

Clear-Host
Write-Host "============================================================" -ForegroundColor Cyan
Write-Host "   Ollama CLI — IA Local Gratuita (0 tokens na nuvem)" -ForegroundColor White
Write-Host "   Modelo: qwen2.5-fast (qwen2.5:3b otimizado p/ seu PC)" -ForegroundColor DarkCyan
Write-Host "   Dica: digite /bye para sair | /clear para limpar chat" -ForegroundColor DarkGray
Write-Host "============================================================" -ForegroundColor Cyan
Write-Host ""

& $ollama run qwen2.5-fast
