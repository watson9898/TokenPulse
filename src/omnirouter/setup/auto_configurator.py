from __future__ import annotations

import asyncio
import os
import platform
import shutil
import subprocess
from pathlib import Path
from typing import Any, Awaitable, Callable

import yaml

from omnirouter.config import AppConfig, SecretStore, load_config
from omnirouter.domain.enums import ProviderType
from omnirouter.domain.models import ConsentSetupPayload, HardwareProfile
from omnirouter.setup.hardware_advisor import recommend_local_models
from omnirouter.setup.workspace_diet import register_mcp_in_hosts
from omnirouter.storage.database import Database
from omnirouter.storage.repositories import Repository


ProgressCallback = Callable[[str, int, str], Awaitable[None]]


async def _noop_progress(step: str, pct: int, message: str) -> None:
    return None


async def run_autonomous_configuration(
    project_root: Path,
    profile: HardwareProfile,
    payload: ConsentSetupPayload,
    on_progress: ProgressCallback | None = None,
) -> dict[str, Any]:
    """Executa toda a configuracao de forma autonoma e idempotente apos consentimento."""
    if not payload.consent_granted:
        raise ValueError("Consentimento explicito e obrigatorio para iniciar a configuracao.")

    report = on_progress or _noop_progress
    logs: list[str] = []

    async def log(step: str, pct: int, msg: str) -> None:
        logs.append(f"[{pct}%] {msg}")
        await report(step, pct, msg)

    rec = recommend_local_models(profile)
    cfg, secrets = load_config(project_root)

    # 1. Credenciais seguras
    await log("credentials", 15, "Salvando credenciais e parametros no cofre local...")
    secrets.set("OMNI_PORT", str(profile.recommended_port))
    secrets.set("OMNI_TIMEZONE", profile.timezone)
    secrets.set("OMNI_MODE", payload.initial_mode.value)

    if payload.account_a_api_key:
        where_a = secrets.set("GEMINI_ACCOUNT_A_API_KEY", payload.account_a_api_key.strip())
        await log("credentials", 20, f"Conta A salva com seguranca ({where_a}).")
    if payload.account_b_api_key:
        where_b = secrets.set("GEMINI_ACCOUNT_B_API_KEY", payload.account_b_api_key.strip())
        await log("credentials", 25, f"Conta B salva com seguranca ({where_b}).")
    if payload.deepseek_api_key:
        where_ds = secrets.set("DEEPSEEK_API_KEY", payload.deepseek_api_key.strip())
        await log("credentials", 28, f"Chave DeepSeek salva com seguranca ({where_ds}).")

    # 2. Ollama local (opcional conforme hardware e consentimento)
    ollama_enabled = rec.enable_ollama
    if ollama_enabled and payload.install_ollama and not profile.ollama_installed:
        if platform.system() == "Windows" and shutil.which("winget"):
            await log("ollama_install", 35, "Instalando Ollama via winget (modo silencioso)...")
            proc = await asyncio.create_subprocess_exec(
                "winget", "install", "-e", "--id", "Ollama.Ollama",
                "--accept-package-agreements", "--accept-source-agreements", "--silent",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            await proc.communicate()
        else:
            await log("ollama_install", 35, "Winget indisponivel; mantendo Ollama pronto para deteccao posterior.")

    ollama_exe = shutil.which("ollama")
    if not ollama_exe and platform.system() == "Windows":
        cand = os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs", "Ollama", "ollama.exe")
        if os.path.exists(cand):
            ollama_exe = cand

    if ollama_enabled and payload.pull_recommended_model and ollama_exe:
        if rec.tier1_model not in profile.ollama_models:
            await log("ollama_pull", 50, f"Baixando modelo local {rec.tier1_model} no Ollama...")
            proc = await asyncio.create_subprocess_exec(
                ollama_exe, "pull", rec.tier1_model,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            await proc.communicate()
            if rec.classifier_model != rec.tier1_model and rec.classifier_model not in profile.ollama_models:
                proc2 = await asyncio.create_subprocess_exec(
                    ollama_exe, "pull", rec.classifier_model,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                )
                await proc2.communicate()

    # 3. Gerar quotas.yaml calibrado (v2.1)
    await log("config_yaml", 70, "Gerando config/quotas.yaml calibrado (2x Gemini Pro + DeepSeek + Ollama)...")
    quotas_data = {
        "version": "2.1",
        "port": profile.recommended_port,
        "timezone": profile.timezone,
        "weekly_reset_weekday": 0,
        "soft_limit_ratio": 0.85,
        "hard_limit_ratio": 0.98,
        "circuit_breaker_cooldown_seconds": 300,
        "models": {
            "tier1_ollama": rec.tier1_model,
            "classifier_ollama": rec.classifier_model,
            "tier2_deepseek_chat": "deepseek-chat",
            "tier2_deepseek_reasoner": "deepseek-reasoner",
            "tier3_gemini_flash": "gemini-2.5-flash",
            "tier4_gemini_pro": "gemini-2.5-pro",
        },
        "ollama": {
            "enabled": ollama_enabled,
            "base_url": "http://127.0.0.1:11434",
            "timeout_seconds": 90,
        },
        "deepseek": {
            "enabled": True,
            "mode": payload.deepseek_mode.value,
            "base_url": "https://api.deepseek.com/v1",
            "timeout_seconds": 120,
        },
        "accounts": [
            {
                "account_id": "account_a",
                "label": "Conta Gemini Pro A",
                "enabled": True,
                "provider_type": payload.account_a_mode.value,
                "api_key_env": "GEMINI_ACCOUNT_A_API_KEY",
                "cli_profile_dir": ".profiles/account_a",
                "daily_token_limit": payload.daily_token_limit,
                "weekly_token_limit": payload.weekly_token_limit,
                "daily_request_limit": 500,
                "weekly_request_limit": 2500,
                "rpm_limit": 15,
                "tpm_limit": 250000,
            },
            {
                "account_id": "account_b",
                "label": "Conta Gemini Pro B",
                "enabled": True,
                "provider_type": payload.account_b_mode.value,
                "api_key_env": "GEMINI_ACCOUNT_B_API_KEY",
                "cli_profile_dir": ".profiles/account_b",
                "daily_token_limit": payload.daily_token_limit,
                "weekly_token_limit": payload.weekly_token_limit,
                "daily_request_limit": 500,
                "weekly_request_limit": 2500,
                "rpm_limit": 15,
                "tpm_limit": 250000,
            },
        ],
    }
    quotas_path = project_root / "config" / "quotas.yaml"
    quotas_path.parent.mkdir(parents=True, exist_ok=True)
    quotas_path.write_text(
        yaml.safe_dump(quotas_data, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )

    # 4. Inicializar SQLite WAL e sincronizar contas
    await log("database", 85, "Inicializando banco de dados SQLite WAL e tabelas de cotas...")
    reloaded_cfg, _ = load_config(project_root)
    db = Database(reloaded_cfg.db_path)
    await db.initialize()
    repo = Repository(db)
    await repo.upsert_accounts(reloaded_cfg.accounts)
    await repo.set_system_config("execution_mode", payload.initial_mode.value)

    # 5. Registro MCP no Antigravity / Claude Code (opcional com backup .omni.bak)
    mcp_result: dict[str, Any] = {}
    if payload.register_mcp:
        await log("mcp", 89, "Registrando servidor MCP enxuto (omnirouter-mcp) nos hosts detectados...")
        mcp_result = register_mcp_in_hosts(project_root, dry_run=False)

    # 6. Atalho de inicializacao do Windows (sem admin)
    startup_registered = False
    if payload.enable_windows_startup and platform.system() == "Windows":
        await log("startup", 94, "Registrando inicializacao automatica na bandeja do Windows...")
        startup_registered = _register_windows_startup(project_root)

    marker = project_root / "data" / ".setup_complete"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("configured=true\nversion=2.1\n", encoding="utf-8")

    await log("done", 100, "OmniRouter AI v2.1 configurado com sucesso!")
    return {
        "ok": True,
        "port": reloaded_cfg.port,
        "mode": payload.initial_mode.value,
        "ollama_enabled": ollama_enabled,
        "tier1_model": rec.tier1_model,
        "startup_registered": startup_registered,
        "mcp_registration": mcp_result,
        "logs": logs,
    }


def _register_windows_startup(project_root: Path) -> bool:
    appdata = os.environ.get("APPDATA")
    if not appdata:
        return False
    startup_dir = Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
    if not startup_dir.exists():
        return False
    launcher = startup_dir / "OmniRouterAI.vbs"
    venv_pythonw = project_root / ".venv" / "Scripts" / "pythonw.exe"
    target_exe = str(venv_pythonw if venv_pythonw.exists() else (project_root / ".venv" / "Scripts" / "python.exe"))
    vbs_content = (
        'Set WshShell = CreateObject("WScript.Shell")\n'
        f'WshShell.CurrentDirectory = "{project_root}"\n'
        f'WshShell.Run """{target_exe}"" -m omnirouter.main", 0, False\n'
    )
    try:
        launcher.write_text(vbs_content, encoding="utf-8")
        return True
    except Exception:
        return False
