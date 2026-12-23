from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from omnirouter.config import AppConfig
from omnirouter.core.parallel_swarm import (
    SwarmTaskItem,
    record_arena_vote,
    run_live_arena,
    run_parallel_map_reduce,
)
from omnirouter.core.router import OmniRouterEngine
from omnirouter.domain.enums import ExecutionMode
from omnirouter.storage.database import Database
from omnirouter.storage.repositories import Repository


class _MemorySecrets:
    def __init__(self, data: dict[str, str]):
        self._data = dict(data)

    def get(self, key: str) -> str | None:
        return self._data.get(key)

    def set(self, key: str, value: str) -> str:
        self._data[key] = value
        return "memory"


@pytest.mark.asyncio
async def test_parallel_map_reduce_distributes_across_providers_and_retries_verifier(tmp_path: Path) -> None:
    db = Database(tmp_path / "swarm.db")
    await db.initialize()
    repo = Repository(db)
    cfg = AppConfig(
        project_root=tmp_path,
        db_path=tmp_path / "swarm.db",
        log_dir=tmp_path / "logs",
        default_mode=ExecutionMode.AUTO,
        ollama_enabled=False,
        accounts=[],
    )
    secrets = _MemorySecrets(
        {
            "GROQ_API_KEY": "gsk_test_1234567890abcdef",
            "NVIDIA_API_KEY": "nvapi-1234567890abcdefghij123456",
        }
    )
    engine = OmniRouterEngine(cfg, secrets, repo)  # type: ignore[arg-type]

    seen_hosts: list[str] = []
    seen_bodies: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        host = req.url.host
        seen_hosts.append(host)
        body = json.loads(req.content.decode("utf-8"))
        user_msg = body["messages"][-1]["content"]
        seen_bodies.append(user_msg)
        # Simula 1a resposta quebrada de sintaxe Python no Groq, corrigida no retry pela NVIDIA
        if "broken_first" in user_msg and host == "api.groq.com":
            content = "```python\ndef bad(:\n    return 1\n```"
        else:
            content = "```python\ndef good(x):\n    return x + 1\n```"
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": content}}],
                "usage": {"prompt_tokens": 20, "completion_tokens": 12},
            },
        )

    engine.fast_pool._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    await engine.initialize()
    try:
        items = [
            SwarmTaskItem(task_id="t1", prompt="broken_first: escreva funcao python", language="python"),
            SwarmTaskItem(
                task_id="t2",
                prompt="Analise com segredo sk-proj-abcdefghijklmnopqrstuvwxyz123456",
                language="python",
            ),
        ]
        out = await run_parallel_map_reduce(engine, items, max_concurrency=4)
        assert out["ok"] is True
        assert out["tasks_succeeded"] == 2
        assert "api.groq.com" in seen_hosts
        assert "integrate.api.nvidia.com" in seen_hosts

        by_id = {r["task_id"]: r for r in out["results"]}
        # t1 falhou sintaxe no Groq e foi corrigida automaticamente no retry pela NVIDIA!
        assert by_id["t1"]["retried_on_verifier_fail"] is True
        assert by_id["t1"]["verifier_passed"] is True
        # t2 teve o segredo mascarado antes de sair
        assert by_id["t2"]["secrets_redacted"] >= 1
        assert all("sk-proj-abcdef" not in b for b in seen_bodies)
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_live_arena_compares_all_configured_and_records_vote(tmp_path: Path) -> None:
    db = Database(tmp_path / "arena.db")
    await db.initialize()
    repo = Repository(db)
    cfg = AppConfig(
        project_root=tmp_path,
        db_path=tmp_path / "arena.db",
        log_dir=tmp_path / "logs",
        default_mode=ExecutionMode.AUTO,
        ollama_enabled=False,
        accounts=[],
    )
    secrets = _MemorySecrets(
        {
            "GROQ_API_KEY": "gsk_test_1234567890abcdef",
            "NVIDIA_API_KEY": "nvapi-1234567890abcdefghij123456",
        }
    )
    engine = OmniRouterEngine(cfg, secrets, repo)  # type: ignore[arg-type]

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "api.groq.com":
            txt = "```python\ndef cep(s): return len(s) == 8\n```"
        else:
            txt = "```python\nimport re\ndef cep(s): return bool(re.match(r'^\\d{5}-?\\d{3}$', s))\n```"
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": txt}}],
                "usage": {"prompt_tokens": 18, "completion_tokens": 16},
            },
        )

    engine.fast_pool._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    await engine.initialize()
    try:
        arena = await run_live_arena(engine, prompt="Valide CEP em Python", language="python")
        assert arena["contenders_count"] == 2
        assert all(c["ok"] and c["verifier_passed"] for c in arena["contenders"])

        vote = await record_arena_vote(
            engine,
            arena_id=arena["arena_id"],
            winner_endpoint_id="nvidia_nim",
            prompt="Valide CEP em Python",
            winner_latency_ms=440,
            losers=["groq"],
        )
        assert vote["ok"] is True
        assert vote["winner"] == "nvidia_nim"
        bandit_st = await engine.bandit.get_status()
        assert bandit_st["total_observations"] >= 1
    finally:
        await engine.shutdown()
