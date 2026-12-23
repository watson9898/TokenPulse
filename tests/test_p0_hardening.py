from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest

from omnirouter.config import AppConfig, SecretStore
from omnirouter.core.cache_manager import CacheManager
from omnirouter.core.classifier import ComplexityClassifier
from omnirouter.core.queue_worker import PriorityQueueWorker
from omnirouter.core.router import OmniRouterEngine
from omnirouter.domain.enums import ComplexityTier, PriorityLevel
from omnirouter.domain.models import ClassificationResult, RouteRequest
from omnirouter.providers.base import ProviderError
from omnirouter.storage.database import Database
from omnirouter.storage.repositories import Repository


@pytest.mark.asyncio
async def test_reap_stale_reservations_and_error_fields(tmp_path: Path) -> None:
    db = Database(tmp_path / "test.db")
    await db.initialize()
    repo = Repository(db)

    ledger_id = await repo.reserve_usage("corr_1", None, ComplexityTier.TIER_1_LOCAL, "qwen2.5:3b", 100, 50)
    await repo.release_usage(ledger_id, error_code="TimeoutError", error_message="boom")

    async with db.read_connection() as conn:
        row = await (await conn.execute("SELECT status, error_code, error_message FROM usage_ledger WHERE id = ?", (ledger_id,))).fetchone()
    assert row["status"] == "RELEASED"
    assert row["error_code"] == "TimeoutError"
    assert row["error_message"] == "boom"

    orphan_id = await repo.reserve_usage("corr_2", None, ComplexityTier.TIER_2_DEEPSEEK, "deepseek-chat", 200, 100)
    async with db.write_connection() as conn:
        await conn.execute("BEGIN IMMEDIATE;")
        await conn.execute(
            "UPDATE usage_ledger SET created_at = '2020-01-01T00:00:00.000000Z' WHERE id = ?",
            (orphan_id,),
        )
        await conn.execute("COMMIT;")

    reaped = await repo.reap_stale_reservations(max_age_seconds=300)
    assert reaped == 1

    async with db.read_connection() as conn:
        row2 = await (await conn.execute("SELECT status, error_code FROM usage_ledger WHERE id = ?", (orphan_id,))).fetchone()
    assert row2["status"] == "RELEASED"
    assert row2["error_code"] == "ORPHAN_REAPED"


def test_word_boundary_keyword_hits() -> None:
    assert ComplexityClassifier._count_keyword_hits(["unity", "apk", "crud"], "community napkin crude") == 0
    assert ComplexityClassifier._count_keyword_hits(["unity", "apk", "crud"], "build an apk in unity") == 2


def test_cache_key_distinguishes_model_and_mode() -> None:
    k1 = CacheManager.build_response_key("oi", None, ComplexityTier.TIER_2_DEEPSEEK, None, model_name="deepseek-chat", mode="chat")
    k2 = CacheManager.build_response_key("oi", None, ComplexityTier.TIER_2_DEEPSEEK, None, model_name="deepseek-reasoner", mode="reasoner")
    k3 = CacheManager.build_response_key("oi", None, ComplexityTier.TIER_2_DEEPSEEK, None, model_name="deepseek-chat", mode="chat")
    assert k1 != k2
    assert k1 == k3


@pytest.mark.asyncio
async def test_failover_prevents_tier1_tier2_cycle(tmp_path: Path) -> None:
    db = Database(tmp_path / "test_cycle.db")
    await db.initialize()
    repo = Repository(db)
    cfg = AppConfig(
        project_root=tmp_path,
        db_path=tmp_path / "test_cycle.db",
        log_dir=tmp_path / "logs",
        ollama_enabled=True,
        deepseek_enabled=True,
        accounts=[],
    )
    engine = OmniRouterEngine(cfg, SecretStore(tmp_path / ".env"), repo)

    async def always_online() -> bool:
        return True

    async def always_fail(*_args, **_kwargs):
        raise ProviderError("simulated failure")

    engine.ollama.is_online = always_online  # type: ignore[method-assign]
    engine.ollama.generate = always_fail  # type: ignore[method-assign]
    engine.fast_pool.is_ready = lambda: False  # type: ignore[method-assign]
    engine.is_deepseek_ready = lambda: True  # type: ignore[method-assign]

    req = RouteRequest(prompt="short task")
    cls = ClassificationResult(
        tier=ComplexityTier.TIER_1_LOCAL,
        confidence=0.9,
        stage_used="test",
        reason="test",
        recommended_model="qwen2.5:3b",
        estimated_input_tokens=10,
        estimated_output_tokens=10,
    )
    with pytest.raises(ProviderError):
        await engine._dispatch_with_failover(req, cls, ComplexityTier.TIER_1_LOCAL, "c1", time.perf_counter())


@pytest.mark.asyncio
async def test_priority_queue_runs_concurrently() -> None:
    worker = PriorityQueueWorker(batch_pacing_seconds=0.0, max_concurrency=2)
    await worker.start()
    try:
        async def slow_job() -> str:
            await asyncio.sleep(0.15)
            return "ok"

        t0 = time.perf_counter()
        results = await asyncio.gather(
            worker.submit(PriorityLevel.HIGH, slow_job),
            worker.submit(PriorityLevel.HIGH, slow_job),
        )
        elapsed = time.perf_counter() - t0
        assert results == ["ok", "ok"]
        assert elapsed < 0.27
    finally:
        await worker.stop()
