from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from omnirouter.config import AppConfig
from omnirouter.core.parallel_swarm import run_live_arena
from omnirouter.core.router import OmniRouterEngine
from omnirouter.domain.enums import ComplexityTier, ExecutionMode
from omnirouter.domain.models import RouteRequest
from omnirouter.mcp import server as mcp_server
from omnirouter.providers.openai_compat_pool import (
    OpenAICompatiblePoolProvider,
    _extract_text_and_reasoning,
)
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
async def test_nemotron_3_ultra_profiles_and_free_reasoner_ranking() -> None:
    secrets = _MemorySecrets(
        {
            "GROQ_API_KEY": "gsk_test_key_1234567890",
            "NVIDIA_API_KEY": "nvapi-test_key_1234567890abcdef",
            "OPENROUTER_API_KEY": "sk-or-test_key_1234567890abcdef",
            "GOOGLE_AISTUDIO_API_KEY": "AIzaSyTestKey1234567890abcdef",
        }
    )
    pool = OpenAICompatiblePoolProvider(secrets=secrets)
    try:
        status = pool.get_status()
        by_id = {ep["endpoint_id"]: ep for ep in status["endpoints"]}

        assert by_id["nvidia_nim"]["reasoner_model"] == "nvidia/nemotron-3-ultra-550b-a55b"
        assert "nvidia/nemotron-3.5-super-vl-120b-a12b" in by_id["nvidia_nim"]["reasoner_fallback_models"]
        assert by_id["openrouter_free"]["reasoner_model"] == "nvidia/nemotron-3-ultra-550b-a55b:free"
        assert "openrouter/free" in by_id["openrouter_free"]["reasoner_fallback_models"]

        chat_order = [ep.endpoint_id for ep in pool._rank_candidates(mode="chat")]
        reasoner_order = [ep.endpoint_id for ep in pool._rank_candidates(mode="reasoner")]

        assert chat_order[0] == "groq"
        assert reasoner_order[0] == "nvidia_nim"
        assert reasoner_order[1] == "openrouter_free"
    finally:
        await pool.aclose()


def test_extract_text_and_reasoning_strips_think_blocks() -> None:
    text, reasoning = _extract_text_and_reasoning(
        {
            "content": "<think>Passo 1: validar entrada</think>\n```python\ndef ok(): return 1\n```",
            "reasoning_content": "Raciocinio extra do modelo",
        }
    )
    assert "<think>" not in text
    assert "def ok(): return 1" in text
    assert reasoning is not None
    assert "Passo 1: validar entrada" in reasoning
    assert "Raciocinio extra do modelo" in reasoning


@pytest.mark.asyncio
async def test_nemotron_3_ultra_chat_template_kwargs_and_thinking_extraction() -> None:
    secrets = _MemorySecrets({"NVIDIA_API_KEY": "nvapi-test_key_1234567890abcdef"})
    captured_bodies: list[dict[str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        captured_bodies.append(body)
        if body.get("chat_template_kwargs", {}).get("enable_thinking") is False:
            content = '{"status": "ok"}'
        else:
            content = "<think>Verificando regex de CEP</think>\n```python\ndef ok():\n    return True\n```"
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": content, "reasoning_content": "trace interno"}}],
                "usage": {"prompt_tokens": 42, "completion_tokens": 28},
            },
        )

    pool = OpenAICompatiblePoolProvider(secrets=secrets)
    pool._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        res_reason = await pool.generate(prompt="Resolva problema complexo", mode="reasoner")
        assert res_reason.model_name == "nvidia_nim:nvidia/nemotron-3-ultra-550b-a55b"
        assert "<think>" not in res_reason.text
        assert "def ok():" in res_reason.text
        assert "trace interno" in (res_reason.raw_metadata or {}).get("reasoning_content", "")
        assert captured_bodies[0]["chat_template_kwargs"] == {
            "enable_thinking": True,
            "force_nonempty_content": True,
        }

        res_json = await pool.generate(
            prompt="Retorne status",
            mode="reasoner",
            response_schema={"type": "object", "properties": {"status": {"type": "string"}}, "required": ["status"]},
        )
        assert res_json.text == '{"status": "ok"}'
        assert captured_bodies[1]["chat_template_kwargs"] == {
            "enable_thinking": False,
            "force_nonempty_content": True,
        }
    finally:
        await pool.aclose()


@pytest.mark.asyncio
async def test_nemotron_3_ultra_fallback_on_400_degraded_and_404_keeps_endpoint_ready() -> None:
    secrets = _MemorySecrets({"NVIDIA_API_KEY": "nvapi-test_key_1234567890abcdef"})
    seen_models: list[str] = []
    mode_flag = {"ultra_status": 400}

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        model = body["model"]
        seen_models.append(model)
        if model == "nvidia/nemotron-3-ultra-550b-a55b":
            if mode_flag["ultra_status"] == 400:
                return httpx.Response(
                    400,
                    text='{"status":400,"title":"Bad Request","detail":"DEGRADED function cannot be invoked"}',
                )
            return httpx.Response(404, text='{"detail":"Function not found for account"}')
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "Resposta de fallback bem-sucedida"}}],
                "usage": {"prompt_tokens": 20, "completion_tokens": 10},
            },
        )

    pool = OpenAICompatiblePoolProvider(secrets=secrets)
    pool._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        # 1) HTTP 400 DEGRADED -> fallback automatico para Nemotron 3.5 Super 120B sem marcar endpoint depreciado
        res1 = await pool.generate(prompt="Analise arquitetura", mode="reasoner")
        assert res1.model_name == "nvidia_nim:nvidia/nemotron-3.5-super-vl-120b-a12b"
        assert (res1.raw_metadata or {}).get("fallback_from") == "nvidia/nemotron-3-ultra-550b-a55b"
        st1 = next(e for e in pool.get_status()["endpoints"] if e["endpoint_id"] == "nvidia_nim")
        assert st1["state"] == "READY"
        assert st1["deprecated_models"] == []

        # 2) HTTP 404 Function not found -> fallback para 120B e marca apenas Ultra em deprecated_models (endpoint segue READY)
        mode_flag["ultra_status"] = 404
        res2 = await pool.generate(prompt="Analise arquitetura 2", mode="reasoner")
        assert res2.model_name == "nvidia_nim:nvidia/nemotron-3.5-super-vl-120b-a12b"
        st2 = next(e for e in pool.get_status()["endpoints"] if e["endpoint_id"] == "nvidia_nim")
        assert st2["state"] == "READY"
        assert "nvidia/nemotron-3-ultra-550b-a55b" in st2["deprecated_models"]
        assert seen_models == [
            "nvidia/nemotron-3-ultra-550b-a55b",
            "nvidia/nemotron-3.5-super-vl-120b-a12b",
            "nvidia/nemotron-3-ultra-550b-a55b",
            "nvidia/nemotron-3.5-super-vl-120b-a12b",
        ]
    finally:
        await pool.aclose()


@pytest.mark.asyncio
async def test_router_tier2_verifier_fail_escalates_to_nemotron_ultra_and_tier4_downgrade_uses_reasoner(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "ultra.db")
    await db.initialize()
    repo = Repository(db)
    cfg = AppConfig(
        project_root=tmp_path,
        db_path=tmp_path / "ultra.db",
        log_dir=tmp_path / "logs",
        default_mode=ExecutionMode.AUTO,
        ollama_enabled=False,
        deepseek_enabled=True,
        accounts=[],
    )
    secrets = _MemorySecrets(
        {
            "GROQ_API_KEY": "gsk_test_key_1234567890",
            "NVIDIA_API_KEY": "nvapi-test_key_1234567890abcdef",
        }
    )
    engine = OmniRouterEngine(cfg, secrets, repo)  # type: ignore[arg-type]

    seen_calls: list[tuple[str, str]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        seen_calls.append((req.url.host, body["model"]))
        if req.url.host == "api.groq.com":
            # Primeira resposta em modo chat com erro de sintaxe Python
            content = "```python\ndef f(x:\n    return x\n```"
        else:
            content = "<think>Corrigindo sintaxe</think>\n```python\ndef f(x):\n    return x\n```"
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": content}}],
                "usage": {"prompt_tokens": 30, "completion_tokens": 15},
            },
        )

    engine.fast_pool._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    await engine.initialize()
    try:
        # 1) Tier 2 chat falha no AST -> escala para Tier 2 Reasoner (Nemotron 3 Ultra 550B $0)
        res = await engine.route(
            RouteRequest(
                prompt="Escreva funcao python f(x)",
                force_tier=ComplexityTier.TIER_2_DEEPSEEK,
                use_cache=False,
                metadata={"language": "python", "speculative_verify": True},
            ),
            bypass_approval=True,
        )
        assert res.metadata.speculative_escalated is True
        assert res.metadata.verifier_passed is True
        assert res.metadata.model == "nvidia_nim:nvidia/nemotron-3-ultra-550b-a55b"
        assert res.metadata.cost_usd == 0.0

        # 2) Tier 4 sem contas Gemini -> downgrade gracioso usa modo reasoner (Nemotron 3 Ultra 550B $0)
        res_t4 = await engine.route(
            RouteRequest(
                prompt="Projete a arquitetura distribuida com failover",
                force_tier=ComplexityTier.TIER_4_PRO,
                use_cache=False,
            ),
            bypass_approval=True,
        )
        assert res_t4.metadata.tier == ComplexityTier.TIER_2_DEEPSEEK
        assert res_t4.metadata.model == "nvidia_nim:nvidia/nemotron-3-ultra-550b-a55b"
        assert ("integrate.api.nvidia.com", "nvidia/nemotron-3-ultra-550b-a55b") in seen_calls
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_arena_reasoner_exposes_reasoning_and_mcp_has_delegate_reasoning(tmp_path: Path) -> None:
    db = Database(tmp_path / "arena_ultra.db")
    await db.initialize()
    repo = Repository(db)
    cfg = AppConfig(
        project_root=tmp_path,
        db_path=tmp_path / "arena_ultra.db",
        log_dir=tmp_path / "logs",
        default_mode=ExecutionMode.AUTO,
        ollama_enabled=False,
        accounts=[],
    )
    secrets = _MemorySecrets({"NVIDIA_API_KEY": "nvapi-test_key_1234567890abcdef"})
    engine = OmniRouterEngine(cfg, secrets, repo)  # type: ignore[arg-type]

    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": "```python\ndef dobro(n): return n * 2\n```",
                            "reasoning_content": "Analisei os casos de borda.",
                        }
                    }
                ],
                "usage": {"prompt_tokens": 18, "completion_tokens": 12},
            },
        )

    engine.fast_pool._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    await engine.initialize()
    try:
        arena = await run_live_arena(
            engine,
            prompt="Crie funcao dobro(n)",
            language="python",
            mode="reasoner",
        )
        assert arena["contenders_count"] == 1
        c0 = arena["contenders"][0]
        assert c0["model"] == "nvidia_nim:nvidia/nemotron-3-ultra-550b-a55b"
        assert c0["verifier_passed"] is True
        assert c0["reasoning_content"] == "Analisei os casos de borda."

        # Garante que delegate_code_task aceita preferred_endpoint para acionar Nemotron 3 Ultra 550B mantendo 4 tools enxutas
        import inspect

        sig = inspect.signature(mcp_server.delegate_code_task)
        assert "preferred_endpoint" in sig.parameters
        assert "mode" in sig.parameters
    finally:
        await engine.shutdown()
