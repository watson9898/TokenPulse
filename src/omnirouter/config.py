from __future__ import annotations

import os
import secrets
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field

from omnirouter.domain.enums import ExecutionMode, ProviderType, normalize_provider_type
from omnirouter.domain.models import AccountConfig

KEYRING_SERVICE = "OmniRouterAI"


def get_project_root() -> Path:
    env_root = os.environ.get("OMNIROUTER_ROOT")
    if env_root:
        return Path(env_root).resolve()
    candidate = Path(__file__).resolve().parents[2]
    if (candidate / "config").exists():
        return candidate
    return Path.cwd().resolve()


class SecretStore:
    """Armazenamento seguro via Windows Credential Manager (keyring) com fallback .env."""

    def __init__(self, env_path: Path):
        self.env_path = env_path
        self._keyring_available = False
        try:
            import keyring  # type: ignore

            self._keyring = keyring
            self._keyring_available = True
        except Exception:
            self._keyring = None

    def get(self, key: str) -> str | None:
        env_val = os.environ.get(key)
        if env_val:
            return env_val.strip()
        if self._keyring_available and self._keyring is not None:
            try:
                val = self._keyring.get_password(KEYRING_SERVICE, key)
                if val:
                    return val.strip()
            except Exception:
                pass
        return self._read_from_env_file(key)

    def set(self, key: str, value: str) -> str:
        """Salva secret no keyring; faz fallback seguro para .env se keyring indisponivel."""
        os.environ[key] = value
        if self._keyring_available and self._keyring is not None:
            try:
                self._keyring.set_password(KEYRING_SERVICE, key, value)
                return "keyring"
            except Exception:
                pass
        self._write_to_env_file(key, value)
        return "dotenv"

    def _read_from_env_file(self, key: str) -> str | None:
        if not self.env_path.exists():
            return None
        for line in self.env_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k.strip() == key:
                cleaned = v.strip().strip('"').strip("'")
                return cleaned or None
        return None

    def _write_to_env_file(self, key: str, value: str) -> None:
        lines: list[str] = []
        found = False
        if self.env_path.exists():
            for line in self.env_path.read_text(encoding="utf-8").splitlines():
                if line.strip().startswith(f"{key}="):
                    lines.append(f"{key}={value}")
                    found = True
                else:
                    lines.append(line)
        if not found:
            lines.append(f"{key}={value}")
        self.env_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


class AppConfig(BaseModel):
    project_root: Path
    host: str = "127.0.0.1"
    port: int = 8765
    auth_token: str = ""
    db_path: Path
    log_dir: Path
    timezone: str = "America/Sao_Paulo"
    weekly_reset_weekday: int = 0
    default_mode: ExecutionMode = ExecutionMode.SUGGEST
    soft_limit_ratio: float = 0.85
    hard_limit_ratio: float = 0.98
    circuit_breaker_cooldown_seconds: int = 300
    ollama_enabled: bool = True
    ollama_base_url: str = "http://127.0.0.1:11434"
    ollama_timeout_seconds: int = 90
    ollama_num_gpu: int | None = None
    ollama_num_ctx: int = 2048
    tier1_ollama_model: str = "qwen2.5:3b"
    classifier_ollama_model: str = "qwen2.5:3b"
    deepseek_enabled: bool = True
    deepseek_mode: ProviderType = ProviderType.DEEPSEEK_API
    deepseek_base_url: str = "https://api.deepseek.com/v1"
    deepseek_chat_model: str = "deepseek-chat"
    deepseek_reasoner_model: str = "deepseek-reasoner"
    deepseek_timeout_seconds: int = 120
    tier3_gemini_model: str = "gemini-2.5-flash"
    tier4_gemini_model: str = "gemini-2.5-pro"
    accounts: list[AccountConfig] = Field(default_factory=list)
    routing_rules: dict[str, Any] = Field(default_factory=dict)
    setup_completed: bool = False


def load_config(project_root: Path | None = None) -> tuple[AppConfig, SecretStore]:
    root = (project_root or get_project_root()).resolve()
    data_dir = root / "data"
    log_dir = root / "logs"
    config_dir = root / "config"
    data_dir.mkdir(parents=True, exist_ok=True)
    log_dir.mkdir(parents=True, exist_ok=True)
    config_dir.mkdir(parents=True, exist_ok=True)

    secrets_store = SecretStore(root / ".env")

    quotas_path = config_dir / "quotas.yaml"
    rules_path = config_dir / "routing_rules.yaml"

    quotas_data: dict[str, Any] = {}
    if quotas_path.exists():
        quotas_data = yaml.safe_load(quotas_path.read_text(encoding="utf-8")) or {}

    rules_data: dict[str, Any] = {}
    if rules_path.exists():
        rules_data = yaml.safe_load(rules_path.read_text(encoding="utf-8")) or {}

    auth_token = secrets_store.get("OMNI_AUTH_TOKEN")
    if not auth_token:
        auth_token = secrets.token_urlsafe(32)
        secrets_store.set("OMNI_AUTH_TOKEN", auth_token)

    models_cfg = quotas_data.get("models", {})
    ollama_cfg = quotas_data.get("ollama", {})
    deepseek_cfg = quotas_data.get("deepseek", {})

    accounts: list[AccountConfig] = []
    for raw_acc in quotas_data.get("accounts", []):
        acc_dict = dict(raw_acc)
        if "provider_type" in acc_dict:
            try:
                acc_dict["provider_type"] = normalize_provider_type(acc_dict["provider_type"])
            except ValueError:
                acc_dict["provider_type"] = ProviderType.GEMINI_API
        accounts.append(AccountConfig(**acc_dict))
    if not accounts:
        accounts = [
            AccountConfig(
                account_id="account_a",
                label="Conta Gemini Pro A",
                provider_type=ProviderType.GEMINI_API,
                api_key_env="GEMINI_ACCOUNT_A_API_KEY",
                cli_profile_dir=".profiles/account_a",
            ),
            AccountConfig(
                account_id="account_b",
                label="Conta Gemini Pro B",
                provider_type=ProviderType.GEMINI_API,
                api_key_env="GEMINI_ACCOUNT_B_API_KEY",
                cli_profile_dir=".profiles/account_b",
            ),
        ]

    port_str = secrets_store.get("OMNI_PORT") or str(quotas_data.get("port", 8765))
    try:
        port = int(port_str)
    except ValueError:
        port = 8765

    mode_str = (
        secrets_store.get("OMNI_MODE")
        or rules_data.get("default_mode")
        or ExecutionMode.SUGGEST.value
    )
    try:
        default_mode = ExecutionMode(mode_str.upper())
    except ValueError:
        default_mode = ExecutionMode.SUGGEST

    setup_marker = data_dir / ".setup_complete"

    cfg = AppConfig(
        project_root=root,
        host=secrets_store.get("OMNI_HOST") or "127.0.0.1",
        port=port,
        auth_token=auth_token,
        db_path=data_dir / "omnirouter.db",
        log_dir=log_dir,
        timezone=secrets_store.get("OMNI_TIMEZONE") or quotas_data.get("timezone", "America/Sao_Paulo"),
        weekly_reset_weekday=int(quotas_data.get("weekly_reset_weekday", 0)),
        default_mode=default_mode,
        soft_limit_ratio=float(quotas_data.get("soft_limit_ratio", 0.85)),
        hard_limit_ratio=float(quotas_data.get("hard_limit_ratio", 0.98)),
        circuit_breaker_cooldown_seconds=int(quotas_data.get("circuit_breaker_cooldown_seconds", 300)),
        ollama_enabled=bool(ollama_cfg.get("enabled", True)),
        ollama_base_url=secrets_store.get("OLLAMA_BASE_URL") or ollama_cfg.get("base_url", "http://127.0.0.1:11434"),
        ollama_timeout_seconds=int(ollama_cfg.get("timeout_seconds", 90)),
        ollama_num_gpu=ollama_cfg.get("num_gpu", None),
        ollama_num_ctx=int(ollama_cfg.get("num_ctx", 2048)),
        tier1_ollama_model=str(models_cfg.get("tier1_ollama", "qwen2.5:3b")),
        classifier_ollama_model=str(models_cfg.get("classifier_ollama", "qwen2.5:3b")),
        deepseek_enabled=bool(deepseek_cfg.get("enabled", True)),
        deepseek_mode=ProviderType(str(deepseek_cfg.get("mode", ProviderType.DEEPSEEK_API.value))),
        deepseek_base_url=str(deepseek_cfg.get("base_url", "https://api.deepseek.com/v1")),
        deepseek_chat_model=str(models_cfg.get("tier2_deepseek_chat", "deepseek-chat")),
        deepseek_reasoner_model=str(models_cfg.get("tier2_deepseek_reasoner", "deepseek-reasoner")),
        deepseek_timeout_seconds=int(deepseek_cfg.get("timeout_seconds", 120)),
        tier3_gemini_model=str(
            models_cfg.get("tier3_gemini_flash", models_cfg.get("tier2_gemini", "gemini-2.5-flash"))
        ),
        tier4_gemini_model=str(
            models_cfg.get("tier4_gemini_pro", models_cfg.get("tier3_gemini", "gemini-2.5-pro"))
        ),
        accounts=accounts,
        routing_rules=rules_data,
        setup_completed=setup_marker.exists(),
    )
    return cfg, secrets_store
