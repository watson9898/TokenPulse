from __future__ import annotations

from typing import Any

from omnirouter.domain.models import HardwareProfile
from omnirouter.setup.hardware_advisor import recommend_local_models


def build_consent_plan(profile: HardwareProfile) -> dict[str, Any]:
    """Monta o Plano de Acao Transparente exibido ao usuario antes do clique em 'Concordo'."""
    rec = recommend_local_models(profile)
    actions: list[dict[str, str]] = []

    if rec.enable_ollama:
        if not profile.ollama_installed:
            actions.append(
                {
                    "id": "install_ollama",
                    "title": "Instalar motor de IA local (Ollama)",
                    "detail": "Instalacao silenciosa via winget para processar descricoes de Mercado Livre, Hotmart e Cults3D a custo zero de cota.",
                }
            )
        if rec.tier1_model not in profile.ollama_models:
            actions.append(
                {
                    "id": "pull_model",
                    "title": f"Baixar modelo local otimizado ({rec.tier1_model})",
                    "detail": rec.rationale,
                }
            )
        else:
            actions.append(
                {
                    "id": "reuse_model",
                    "title": f"Reaproveitar modelo local ja instalado ({rec.tier1_model})",
                    "detail": "Ja encontrado no seu PC — nenhum download extra necessario.",
                }
            )
    else:
        actions.append(
            {
                "id": "cloud_light_mode",
                "title": "Ativar modo leve com cache agressivo",
                "detail": rec.rationale,
            }
        )

    actions.extend(
        [
            {
                "id": "secure_credentials",
                "title": "Salvar credenciais das 2 contas Gemini Pro com seguranca",
                "detail": "Armazenadas no Windows Credential Manager (cofre nativo do sistema) + token local aleatorio para proteger a API em 127.0.0.1.",
            },
            {
                "id": "calibrate_balancer",
                "title": "Configurar balanceador uniforme (Conta A <-> Conta B)",
                "detail": f"Resets sincronizados no fuso {profile.timezone}, limite suave em 85%, failover automatico em erro 429 e algoritmo Least-Used diario/semanal.",
            },
            {
                "id": "init_database",
                "title": "Criar banco local SQLite WAL (cache + checkpoints)",
                "detail": "Permite retomar pipelines de YouTube, 3D/STL e APK do ponto exato de falha sem gastar tokens novamente.",
            },
            {
                "id": "deepseek_opencode",
                "title": "Configurar Operario de Codigo (DeepSeek API / OpenCode CLI)",
                "detail": "Descarrega implementacao rotineira, testes e logs para DeepSeek/OpenCode sem gastar cota do Antigravity ou Claude Code.",
            },
            {
                "id": "mcp_server",
                "title": "Registrar Servidor MCP enxuto (omnirouter-mcp)",
                "detail": "Expoe 4 ferramentas leves no Antigravity e Claude Code com backup automatico (.omni.bak).",
            },
            {
                "id": "windows_tray",
                "title": "Ativar icone de monitoramento na bandeja do Windows",
                "detail": "Indicador visual de cor (Verde/Amarelo/Vermelho) + acesso em 1 clique ao Dashboard e troca de modo (AUTO / SUGGEST / SHADOW).",
            },
        ]
    )

    return {
        "hardware": profile.model_dump(),
        "recommendation": {
            "enable_ollama": rec.enable_ollama,
            "tier1_model": rec.tier1_model,
            "classifier_model": rec.classifier_model,
            "rationale": rec.rationale,
        },
        "actions": actions,
    }
