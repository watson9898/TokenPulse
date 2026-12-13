from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from omnirouter.api.server import create_app
from omnirouter.config import load_config
from omnirouter.core.cli_monitor import (
    _discover_antigravity_profiles,
    _scan_claude_code,
    _scan_codex_cli,
)
from omnirouter.core.quota_manager import QuotaManager
from omnirouter.domain.enums import ComplexityTier, ProviderType, normalize_provider_type
from omnirouter.domain.models import AccountConfig
from omnirouter.storage.database import Database
from omnirouter.storage.repositories import Repository


def test_normalize_provider_type_aliases() -> None:
    assert normalize_provider_type("claude_code") == ProviderType.CLAUDE_CODE
    assert normalize_provider_type("claude") == ProviderType.CLAUDE_CODE
    assert normalize_provider_type("openai_codex") == ProviderType.OPENAI_CODEX
    assert normalize_provider_type("openai_gpt") == ProviderType.OPENAI_CODEX
    assert normalize_provider_type("deepseek") == ProviderType.DEEPSEEK_API
    with pytest.raises(ValueError):
        normalize_provider_type("provedor_inexistente")


@pytest.mark.asyncio
async def test_quota_manager_filters_allowed_providers(tmp_path: Path) -> None:
    cfg, _ = load_config(tmp_path)
    db = Database(tmp_path / "test.db")
    await db.initialize()
    repo = Repository(db)
    accounts = [
        AccountConfig(account_id="acc_claude", label="Claude Pro", provider_type=ProviderType.CLAUDE_CODE),
        AccountConfig(account_id="acc_codex", label="Codex", provider_type=ProviderType.OPENAI_CODEX),
        AccountConfig(account_id="acc_gem", label="Gemini A", provider_type=ProviderType.GEMINI_API),
    ]
    await repo.upsert_accounts(accounts)
    qm = QuotaManager(cfg, repo)

    chosen, _ = await qm.select_and_reserve(
        correlation_id="corr_1",
        tier=ComplexityTier.TIER_4_PRO,
        model_name="gemini-2.5-pro",
        estimated_prompt_tokens=100,
        estimated_completion_tokens=100,
        allowed_providers={ProviderType.GEMINI_API, ProviderType.GEMINI_CLI},
    )
    assert chosen.account_id == "acc_gem"
    assert chosen.provider_type == ProviderType.GEMINI_API

    await repo.delete_account("acc_codex")
    remaining = [r["account_id"] for r in await repo.list_accounts()]
    assert "acc_codex" not in remaining


def test_scan_claude_code_reads_credentials_and_jsonl(tmp_path: Path) -> None:
    claude_dir = tmp_path / ".claude"
    proj_dir = claude_dir / "projects" / "demo"
    proj_dir.mkdir(parents=True)

    (claude_dir / ".credentials.json").write_text(
        json.dumps({"claudeAiOauth": {"subscriptionType": "pro", "rateLimitTier": "default_claude_ai"}}),
        encoding="utf-8",
    )
    now_iso = datetime.now(timezone.utc).isoformat()
    sample_lines = [
        json.dumps({"timestamp": now_iso, "message": {"model": "<synthetic>", "usage": {"input_tokens": 0}}}),
        json.dumps({
            "timestamp": now_iso,
            "message": {
                "model": "claude-sonnet-4-6",
                "usage": {
                    "input_tokens": 120,
                    "output_tokens": 380,
                    "cache_creation_input_tokens": 500,
                    "cache_read_input_tokens": 1000,
                },
            },
        }),
    ]
    (proj_dir / "sess1.jsonl").write_text("\n".join(sample_lines), encoding="utf-8")

    now_ts = time.time()
    stats = _scan_claude_code(claude_dir, day_ts=now_ts - 3600, week_ts=now_ts - 86400, active_windows=[])
    assert stats["paid"] is True
    assert stats["subscription_type"] == "pro"
    assert stats["last_model"] == "claude-sonnet-4-6"
    assert stats["window_5h_messages"] == 1
    assert stats["window_5h_tokens"] == 2000
    assert stats["day_messages"] == 1
    assert stats["week_tokens"] == 2000


def test_scan_codex_cli_reads_rate_limits_and_tokens(tmp_path: Path) -> None:
    codex_dir = tmp_path / ".codex"
    sess_dir = codex_dir / "sessions" / "2026"
    sess_dir.mkdir(parents=True)

    now_iso = datetime.now(timezone.utc).isoformat()
    reset_ts = int(time.time()) + 7200
    line = json.dumps({
        "timestamp": now_iso,
        "type": "event_msg",
        "payload": {
            "type": "token_count",
            "info": {"total_token_usage": {"total_tokens": 12345}},
            "rate_limits": {
                "plan_type": "plus",
                "primary": {"used_percent": 15.0, "window_minutes": 300, "resets_at": reset_ts},
                "secondary": {"used_percent": 5.0, "window_minutes": 10080, "resets_at": reset_ts + 86400},
            },
        },
    })
    (sess_dir / "rollout-1.jsonl").write_text(line + "\n", encoding="utf-8")

    now_ts = time.time()
    stats = _scan_codex_cli(codex_dir, day_ts=now_ts - 3600, week_ts=now_ts - 86400, active_windows=[])
    assert stats["quota_ok"] is True
    assert stats["plan_type"] == "plus"
    assert stats["primary"]["used_pct"] == 15.0
    assert stats["primary"]["remaining_pct"] == 85.0
    assert stats["primary"]["window_label"] == "5h"
    assert stats["secondary"]["remaining_pct"] == 95.0
    assert stats["day_tokens"] == 12345


def test_accounts_manage_api_supports_claude_codex_and_delete(tmp_path: Path) -> None:
    app = create_app(project_root=tmp_path)
    cfg, _ = load_config(tmp_path)
    headers = {"Authorization": f"Bearer {cfg.auth_token}"}

    with TestClient(app) as client:
        r1 = client.post(
            "/v1/accounts/manage",
            headers=headers,
            json={"account_id": "acc_claude", "label": "Claude Pro", "provider_type": "claude_code"},
        )
        assert r1.status_code == 200

        # Legacy alias openai_gpt must normalize cleanly without 500
        r2 = client.post(
            "/v1/accounts/manage",
            headers=headers,
            json={"account_id": "acc_codex", "label": "Codex", "provider_type": "openai_gpt"},
        )
        assert r2.status_code == 200
        saved = {a["account_id"]: a["provider_type"] for a in r2.json()["accounts"]}
        assert saved["acc_claude"] == "claude_code"
        assert saved["acc_codex"] == "openai_codex"

        # Invalid provider returns clean 400 (not 500)
        r_bad = client.post(
            "/v1/accounts/manage",
            headers=headers,
            json={"account_id": "acc_bad", "label": "Bad", "provider_type": "invalid_xyz"},
        )
        assert r_bad.status_code == 400

        # Delete removes cleanly from both YAML and SQLite
        r_del = client.delete("/v1/accounts/manage/acc_codex", headers=headers)
        assert r_del.status_code == 200
        r_status = client.get("/v1/quotas/status", headers=headers)
        assert r_status.status_code == 200
        ids_in_db = [a["account_id"] for a in r_status.json()["accounts"]]
        assert "acc_codex" not in ids_in_db
        assert "acc_claude" in ids_in_db


def test_discover_antigravity_profiles_dynamic(tmp_path: Path) -> None:
    profiles_dir = tmp_path / ".agy-profiles"
    (profiles_dir / "alpha").mkdir(parents=True)
    (profiles_dir / "trabalho").mkdir(parents=True)

    discovered = _discover_antigravity_profiles(tmp_path)
    names = [p[1] for p in discovered]
    assert names == ["default", "alpha", "trabalho"]
    assert discovered[0][0] == "account_a"
    assert discovered[1][0] == "account_b"
    assert discovered[2][0] == "agy_trabalho"


def test_accounts_connect_without_manual_id_or_limits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TOKENPULSE_NO_LAUNCH_LOGIN", "1")
    app = create_app(project_root=tmp_path)
    cfg, _ = load_config(tmp_path)
    headers = {"Authorization": f"Bearer {cfg.auth_token}"}

    with TestClient(app) as client:
        r_cl = client.post(
            "/v1/accounts/connect",
            headers=headers,
            json={"provider_type": "claude_code", "launch_login": False},
        )
        assert r_cl.status_code == 200
        assert r_cl.json()["ok"] is True
        assert r_cl.json()["account_id"] == "account_claude"

        r_ds_err = client.post(
            "/v1/accounts/connect",
            headers=headers,
            json={"provider_type": "deepseek_api", "api_key": "", "launch_login": False},
        )
        assert r_ds_err.status_code == 400

        r_ds_ok = client.post(
            "/v1/accounts/connect",
            headers=headers,
            json={"provider_type": "deepseek_api", "api_key": "sk-test-12345", "launch_login": False},
        )
        assert r_ds_ok.status_code == 200
        assert "DEEPSEEK_API_KEY=sk-test-12345" in (tmp_path / ".env").read_text(encoding="utf-8")
