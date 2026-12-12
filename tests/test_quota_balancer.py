from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from omnirouter.config import AppConfig
from omnirouter.core.quota_manager import QuotaManager, compute_load_index
from omnirouter.domain.enums import CircuitState, ComplexityTier, ProviderType
from omnirouter.domain.models import AccountConfig
from omnirouter.storage.database import Database
from omnirouter.storage.repositories import Repository


def _cfg(tmp_path: Path) -> AppConfig:
    return AppConfig(
        project_root=tmp_path,
        db_path=tmp_path / "quota.db",
        log_dir=tmp_path / "logs",
        accounts=[
            AccountConfig(
                account_id="account_a",
                label="Conta A",
                provider_type=ProviderType.GEMINI_API,
                daily_token_limit=100_000,
                weekly_token_limit=500_000,
                rpm_limit=50,
            ),
            AccountConfig(
                account_id="account_b",
                label="Conta B",
                provider_type=ProviderType.GEMINI_API,
                daily_token_limit=100_000,
                weekly_token_limit=500_000,
                rpm_limit=50,
            ),
        ],
    )


def test_load_index_formula() -> None:
    li_low = compute_load_index(100_000, 500_000, 10_000, 100_000, 1, 15)
    li_high = compute_load_index(400_000, 500_000, 80_000, 100_000, 10, 15)
    assert li_low < li_high


@pytest.mark.asyncio
async def test_uniform_balancing_under_concurrency(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    db = Database(cfg.db_path)
    await db.initialize()
    repo = Repository(db)
    await repo.upsert_accounts(cfg.accounts)
    qm = QuotaManager(cfg, repo)

    async def _reserve(idx: int) -> str:
        acc, ledger_id = await qm.select_and_reserve(
            correlation_id=f"c_{idx}",
            tier=ComplexityTier.TIER_4_PRO,
            model_name="gemini-2.5-pro",
            estimated_prompt_tokens=2000,
            estimated_completion_tokens=2000,
        )
        await repo.commit_usage(ledger_id, 2000, 2000, 0, 0, 50)
        return acc.account_id

    chosen = await asyncio.gather(*[_reserve(i) for i in range(10)])
    assert chosen.count("account_a") == 5
    assert chosen.count("account_b") == 5


@pytest.mark.asyncio
async def test_circuit_breaker_failover(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    db = Database(cfg.db_path)
    await db.initialize()
    repo = Repository(db)
    await repo.upsert_accounts(cfg.accounts)
    qm = QuotaManager(cfg, repo)

    await qm.trip_circuit_breaker("account_a")
    acc, _ = await qm.select_and_reserve(
        "c_failover", ComplexityTier.TIER_4_PRO, "gemini-2.5-pro", 500, 500
    )
    assert acc.account_id == "account_b"
    telemetry = await qm.get_telemetry()
    a_state = next(t for t in telemetry if t.account_id == "account_a").circuit_state
    assert a_state == CircuitState.OPEN
