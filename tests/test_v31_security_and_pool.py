from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from omnirouter.config import AppConfig
from omnirouter.core.classifier import ComplexityClassifier
from omnirouter.core.router import OmniRouterEngine
from omnirouter.core.secret_guard import detect_secrets, scrub_secrets
from omnirouter.domain.enums import ComplexityTier, ExecutionMode
from omnirouter.domain.models import RouteRequest
from omnirouter.providers.base import ProviderResult
from omnirouter.providers.openai_compat_pool import OpenAICompatiblePoolProvider
from omnirouter.storage.database import Database
from omnirouter.storage.repositories import Repository


class _MemorySecrets:
    def __init__(self, data: dict[str, str] | None = None):
        self._data = dict(data or {})

    def get(self, key: str) -> str | None:
        return self._data.get(key)

    def set(self, key: str, value: str) -> str:
        self._data[key] = value
        return "memory"


def test_secret_guard_detects_and_redacts_keys() -> None:
    sample = (
        "Use a chave nvapi-1234567890abcdefghij123456 e sk-proj-abcdefghijklmnopqrstuvwxyz123456 "
        "ou gsk_abcdefghijklmnopqrstuvwxyz123456 no header.\n"
        "DB_PASSWORD=super_secret_password_999"
    )
    types = detect_secrets(sample)
    assert "NVIDIA_API_KEY" in types
    assert "OPENAI_OR_DEEPSEEK_KEY" in types
    assert "GROQ_API_KEY" in types
    assert "ENV_SECRET_ASSIGN" in types

    report = scrub_secrets(sample)
    assert report.found_count >= 4
    assert "nvapi-1234567890" not in report.scrubbed_text
    assert "sk-proj-abcdef" not in report.scrubbed_text
    assert "gsk_abcdef" not in report.scrubbed_text
    assert "super_secret_password_999" not in report.scrubbed_text
    assert "<REDACTED_" in report.scrubbed_text


@pytest.mark.asyncio
async def test_fast_pool_marks_404_410_as_model_deprecated() -> None:
    secrets = _MemorySecrets({"GROQ_API_KEY": "gsk_test_1234567890abcdef"})

    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text='{"error":{"code":"model_not_found"}}')

    pool = OpenAICompatiblePoolProvider(secrets=secrets)
    pool._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        probes = await pool.probe_all_configured()
        assert len(probes) == 1
        assert probes[0]["ok"] is False
        assert probes[0]["state"] == "MODEL_DEPRECATED"
        status = pool.get_status()
        groq_st = next(e for e in status["endpoints"] if e["endpoint_id"] == "groq")
        assert groq_st["state"] == "MODEL_DEPRECATED"
        # Nao deve voltar a entrar como candidato enquanto aposentado
        assert pool._rank_candidates() == []
    finally:
        await pool.aclose()


@pytest.mark.asyncio
async def test_stage3_classifier_uses_fast_pool_when_no_secrets(tmp_path: Path) -> None:
    cfg = AppConfig(
        project_root=tmp_path,
        db_path=tmp_path / "cls.db",
        log_dir=tmp_path / "logs",
        ollama_enabled=False,
    )

    class _FakePool:
        def is_ready(self) -> bool:
            return True

        async def generate(self, **_kw: Any) -> ProviderResult:
            return ProviderResult(
                text=json.dumps({"tier": 2, "confidence": 0.91, "reason": "Codigo simples."}),
                model_name="groq:qwen/qwen3.8-27b",
            )

    cls = ComplexityClassifier(cfg, ollama=None, fast_pool=_FakePool())
    res = await cls.classify(RouteRequest(prompt="Analise esta mensagem ambigua sem keywords"))
    assert res.stage_used == "stage3_fast_pool_semantic"
    assert res.tier == ComplexityTier.TIER_2_DEEPSEEK


@pytest.mark.asyncio
async def test_router_secret_guard_scrubs_cloud_and_promotes_large_tier1(tmp_path: Path) -> None:
    db = Database(tmp_path / "sg.db")
    await db.initialize()
    repo = Repository(db)
    cfg = AppConfig(
        project_root=tmp_path,
        db_path=tmp_path / "sg.db",
        log_dir=tmp_path / "logs",
        default_mode=ExecutionMode.AUTO,
        ollama_enabled=False,
        deepseek_enabled=True,
        accounts=[],
    )
    secrets = _MemorySecrets({"GROQ_API_KEY": "gsk_test_1234567890abcdef"})
    engine = OmniRouterEngine(cfg, secrets, repo)  # type: ignore[arg-type]

    sent_prompts: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        sent_prompts.append(body["messages"][-1]["content"])
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "Resumo concluido com seguranca."}}],
                "usage": {"prompt_tokens": 50, "completion_tokens": 10},
            },
        )

    engine.fast_pool._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    await engine.initialize()
    try:
        # 1. Prompt com segredo indo para Tier 2 (Ollama desabilitado) -> DEVE redigir antes de sair
        res_sec = await engine.route(
            RouteRequest(
                prompt="Corrija este header Authorization: Bearer secret_token_xyz1234567890",
                force_tier=ComplexityTier.TIER_2_DEEPSEEK,
                use_cache=False,
            ),
            bypass_approval=True,
        )
        assert res_sec.metadata.secrets_redacted >= 1
        assert "secret_token_xyz1234567890" not in sent_prompts[-1]
        assert "<REDACTED_" in sent_prompts[-1]

        # 2. Prompt Tier 1 grande (> 1500 chars) sem segredos -> auto-promove para Fast Pool gratis (< 1s)
        big_clean = "Resumo de produto para catalogo: " + ("item de impressao 3D em PLA premium. " * 60)
        res_big = await engine.route(
            RouteRequest(
                prompt=big_clean,
                force_tier=ComplexityTier.TIER_1_LOCAL,
                use_cache=False,
            ),
            bypass_approval=True,
        )
        assert res_big.metadata.tier == ComplexityTier.TIER_2_DEEPSEEK
        assert res_big.metadata.model.startswith("groq:")
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_finops_roi_window_filters_old_legacy_rows(tmp_path: Path) -> None:
    db = Database(tmp_path / "win.db")
    await db.initialize()
    repo = Repository(db)

    # Insere 1 erro antigo (2020) + 1 sucesso agora
    old_id = await repo.reserve_usage("old_c", None, ComplexityTier.TIER_3_FLASH, "gemini-2.5-flash", 10, 10)
    await repo.release_usage(old_id, error_code="LEGACY")
    async with db.write_connection() as conn:
        await conn.execute("BEGIN IMMEDIATE;")
        await conn.execute(
            "UPDATE usage_ledger SET created_at = '2020-01-01T00:00:00.000000Z' WHERE id = ?",
            (old_id,),
        )
        await conn.execute("COMMIT;")

    new_id = await repo.reserve_usage("new_c", None, ComplexityTier.TIER_2_DEEPSEEK, "groq:qwen", 20, 10)
    await repo.commit_usage(new_id, 20, 10, 0, 30, 500)

    roi_24h = await repo.get_honest_finops_roi(window="24h")
    roi_all = await repo.get_honest_finops_roi(window="all")
    assert roi_24h["window"] == "24h"
    assert roi_24h["overall_success_rate_pct"] == 100.0
    assert roi_all["overall_success_rate_pct"] == 50.0
