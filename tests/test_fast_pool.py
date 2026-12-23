from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from omnirouter.api.server import create_app
from omnirouter.config import AppConfig, load_config
from omnirouter.core.router import OmniRouterEngine
from omnirouter.domain.enums import ComplexityTier, ExecutionMode
from omnirouter.domain.models import RouteRequest
from omnirouter.providers.openai_compat_pool import OpenAICompatiblePoolProvider
from omnirouter.storage.database import Database
from omnirouter.storage.repositories import Repository


class _MemorySecrets:
    def __init__(self, initial: dict[str, str] | None = None):
        self._data = dict(initial or {})

    def get(self, key: str) -> str | None:
        return self._data.get(key)

    def set(self, key: str, value: str) -> str:
        self._data[key] = value
        return "memory"


@pytest.mark.asyncio
async def test_fast_pool_429_failover_groq_to_cerebras() -> None:
    secrets = _MemorySecrets(
        {
            "GROQ_API_KEY": "gsk_test_key_1234567890",
            "CEREBRAS_API_KEY": "csk_test_key_1234567890",
        }
    )
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        calls.append(url)
        if "api.groq.com" in url:
            return httpx.Response(429, text="rate limit exceeded")
        if "api.cerebras.ai" in url:
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": "def ok(): return 42"}}],
                    "usage": {"prompt_tokens": 25, "completion_tokens": 12},
                },
            )
        return httpx.Response(500, text="unexpected url")

    pool = OpenAICompatiblePoolProvider(secrets=secrets, base_cooldown_seconds=60)
    pool._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        res = await pool.generate(prompt="Escreva uma funcao python simples.")
        assert len(calls) == 2
        assert res.text == "def ok(): return 42"
        assert res.model_name.startswith("cerebras:")
        assert res.prompt_tokens == 25
        assert res.completion_tokens == 12

        status = pool.get_status()
        by_id = {e["endpoint_id"]: e for e in status["endpoints"]}
        assert by_id["groq"]["state"] == "COOLDOWN"
        assert by_id["groq"]["rate_limit_count"] == 1
        assert by_id["cerebras"]["state"] == "READY"
        assert by_id["cerebras"]["success_count"] == 1
    finally:
        await pool.aclose()


@pytest.mark.asyncio
async def test_fast_pool_reasoner_mode_prefers_deepseek_when_configured() -> None:
    secrets = _MemorySecrets(
        {
            "GROQ_API_KEY": "gsk_test_key_1234567890",
            "DEEPSEEK_API_KEY": "sk_test_deepseek_1234567890",
        }
    )
    pool = OpenAICompatiblePoolProvider(secrets=secrets)
    try:
        chat_order = [ep.endpoint_id for ep in pool._rank_candidates(mode="chat")]
        reasoner_order = [ep.endpoint_id for ep in pool._rank_candidates(mode="reasoner")]
        assert chat_order[0] == "groq"
        assert reasoner_order[0] == "deepseek_api"
    finally:
        await pool.aclose()


@pytest.mark.asyncio
async def test_router_tier2_uses_fast_pool_and_records_exact_model(tmp_path: Path) -> None:
    db = Database(tmp_path / "fp.db")
    await db.initialize()
    repo = Repository(db)
    cfg = AppConfig(
        project_root=tmp_path,
        db_path=tmp_path / "fp.db",
        log_dir=tmp_path / "logs",
        default_mode=ExecutionMode.AUTO,
        ollama_enabled=False,
        deepseek_enabled=True,
        accounts=[],
    )
    secrets = _MemorySecrets({"GROQ_API_KEY": "gsk_test_key_1234567890"})
    engine = OmniRouterEngine(cfg, secrets, repo)  # type: ignore[arg-type]

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "```python\ndef add(a, b):\n    return a + b\n```"}}],
                "usage": {"prompt_tokens": 30, "completion_tokens": 18},
            },
        )

    engine.fast_pool._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    await engine.initialize()
    try:
        res = await engine.route(
            RouteRequest(
                prompt="Escreva funcao python add(a, b)",
                force_tier=ComplexityTier.TIER_2_DEEPSEEK,
                metadata={"language": "python"},
            ),
            bypass_approval=True,
        )
        assert res.metadata.model.startswith("groq:")
        assert res.metadata.verifier_passed is True
        assert res.metadata.cost_usd == 0.0

        async with db.read_connection() as conn:
            row = await (
                await conn.execute("SELECT model_name, status FROM usage_ledger ORDER BY id DESC LIMIT 1")
            ).fetchone()
        assert row["status"] == "COMMITTED"
        assert row["model_name"].startswith("groq:")
    finally:
        await engine.shutdown()


def test_fast_pool_status_endpoint(tmp_path: Path) -> None:
    app = create_app(project_root=tmp_path)
    with TestClient(app) as client:
        cfg, _ = load_config(tmp_path)
        headers = {"Authorization": f"Bearer {cfg.auth_token}"}

        r = client.get("/v1/fast-pool/status", headers=headers)
        assert r.status_code == 200
        data: dict[str, Any] = r.json()
        ids = {ep["endpoint_id"] for ep in data["endpoints"]}
        assert {"groq", "cerebras", "nvidia_nim", "openrouter_free", "deepseek_api"}.issubset(ids)
