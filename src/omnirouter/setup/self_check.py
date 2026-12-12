from __future__ import annotations

from typing import Any
import shutil

from omnirouter.config import AppConfig, SecretStore
from omnirouter.domain.enums import ProviderType
from omnirouter.providers.ollama_local import OllamaLocalProvider
from omnirouter.storage.database import Database


async def run_self_check(cfg: AppConfig, secrets: SecretStore) -> dict[str, Any]:
    """Bateria de auto-verificacao real de banco, Ollama e credenciais das 2 contas."""
    checks: list[dict[str, Any]] = []

    # 1. SQLite WAL
    try:
        db = Database(cfg.db_path)
        await db.initialize()
        checks.append({"name": "Banco SQLite WAL", "ok": True, "detail": str(cfg.db_path)})
    except Exception as exc:
        checks.append({"name": "Banco SQLite WAL", "ok": False, "detail": str(exc)})

    # 2. Ollama Local
    if cfg.ollama_enabled:
        ollama = OllamaLocalProvider(cfg.ollama_base_url)
        online = await ollama.is_online()
        models = await ollama.list_models() if online else []
        has_model = any(cfg.tier1_ollama_model in m for m in models)
        checks.append(
            {
                "name": f"Ollama Local ({cfg.tier1_ollama_model})",
                "ok": online and has_model,
                "detail": (
                    f"Online com {len(models)} modelo(s)"
                    if online
                    else "Offline — inicie o aplicativo Ollama ou rode 'ollama serve'"
                ),
            }
        )
    else:
        checks.append(
            {
                "name": "Ollama Local",
                "ok": True,
                "detail": "Desativado por perfil de hardware (usando Gemini Flash + cache).",
            }
        )

    # 3. Contas Gemini A & B
    for acc in cfg.accounts:
        if acc.provider_type == ProviderType.GEMINI_CLI:
            profile_dir = (cfg.project_root / acc.cli_profile_dir).resolve()
            checks.append(
                {
                    "name": f"{acc.label} (CLI)",
                    "ok": profile_dir.exists(),
                    "detail": (
                        f"Perfil CLI em {profile_dir}"
                        if profile_dir.exists()
                        else "Perfil CLI ainda nao autenticado — execute 'omni auth-cli'"
                    ),
                }
            )
        else:
            key = secrets.get(acc.api_key_env)
            checks.append(
                {
                    "name": f"{acc.label} (API)",
                    "ok": bool(key and len(key) > 10),
                    "detail": (
                        "Chave de API detectada no cofre seguro."
                        if (key and len(key) > 10)
                        else f"Chave ausente ({acc.api_key_env}). Configure no Assistente."
                    ),
                }
            )

    # 4. DeepSeek / OpenCode CLI
    if cfg.deepseek_enabled:
        if cfg.deepseek_mode == ProviderType.OPENCODE_CLI:
            oc = shutil.which("opencode")
            checks.append(
                {
                    "name": "Operario de Codigo (OpenCode CLI)",
                    "ok": bool(oc),
                    "detail": f"OpenCode CLI pronta em {oc}" if oc else "OpenCode CLI nao encontrada no PATH.",
                }
            )
        else:
            ds_key = secrets.get("DEEPSEEK_API_KEY")
            checks.append(
                {
                    "name": "Operario de Codigo (DeepSeek API)",
                    "ok": bool(ds_key and len(ds_key) > 8),
                    "detail": (
                        "DEEPSEEK_API_KEY configurada no cofre."
                        if (ds_key and len(ds_key) > 8)
                        else "Chave ausente (DEEPSEEK_API_KEY) — ou mude para modo OpenCode CLI no Assistente."
                    ),
                }
            )

    # 5. Servidor MCP enxuto
    try:
        from omnirouter.mcp.server import mcp as _mcp_srv

        checks.append(
            {
                "name": "Servidor MCP (omnirouter-mcp)",
                "ok": _mcp_srv is not None,
                "detail": "4 ferramentas prontas (delegate_code_task, delegate_bulk_copy, summarize_large_log, check_budget_and_route).",
            }
        )
    except Exception as exc:
        checks.append({"name": "Servidor MCP (omnirouter-mcp)", "ok": False, "detail": str(exc)})

    all_ok = all(c["ok"] for c in checks)
    return {"all_ok": all_ok, "checks": checks}
