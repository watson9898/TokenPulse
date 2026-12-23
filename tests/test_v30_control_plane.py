from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from omnirouter.api.server import create_app
from omnirouter.config import AppConfig, SecretStore
from omnirouter.core.bandit_router import (
    BANDIT_DIM,
    ContextualBanditRouter,
    extract_context_features,
    sherman_morrison_update,
)
from omnirouter.core.context_compressor import compress_context
from omnirouter.core.quota_manager import QuotaManager
from omnirouter.core.router import OmniRouterEngine
from omnirouter.core.semantic_cache import SemanticCacheManager
from omnirouter.core.verifier import verify_response_deterministically
from omnirouter.domain.enums import CircuitState, ComplexityTier, ExecutionMode, ProviderType
from omnirouter.domain.models import AccountConfig, RouteRequest
from omnirouter.providers.base import ProviderResult, estimate_tokens
from omnirouter.storage.database import Database
from omnirouter.storage.repositories import Repository


@pytest.mark.asyncio
async def test_semantic_cache_hits_paraphrase_and_blocks_numeric_mismatch(tmp_path: Path) -> None:
    db = Database(tmp_path / "sem.db", persistent=True)
    await db.initialize()
    try:
        repo = Repository(db)
        sem = SemanticCacheManager(repo, similarity_threshold=0.80)

        await sem.store(
            prompt="Gere uma descricao SEO completa para suporte articulado de fone gamer no Mercado Livre",
            system_prompt=None,
            tier=ComplexityTier.TIER_1_LOCAL,
            model_name="qwen2.5:3b",
            response_schema=None,
            response_body="Suporte articulado gamer premium...",
            parsed_json=None,
            estimated_tokens=220,
        )

        # Parafrase proxima -> deve dar HIT semantico
        hit = await sem.lookup(
            prompt="Gere uma descricao SEO completa para suporte articulado de fone gamer para Mercado Livre",
            system_prompt=None,
            tier=ComplexityTier.TIER_1_LOCAL,
            response_schema=None,
        )
        assert hit is not None
        assert hit["response_body"] == "Suporte articulado gamer premium..."
        assert hit["similarity"] >= 0.80

        # Guarda de invariante numerico: 15 mm NAO pode acertar 20 mm
        await sem.store(
            prompt="Crie uma peca cilindrica parametrica com diametro externo de 15 mm em OpenSCAD",
            system_prompt=None,
            tier=ComplexityTier.TIER_2_DEEPSEEK,
            model_name="deepseek-chat",
            response_schema=None,
            response_body="cylinder(d=15, h=10);",
            parsed_json=None,
            estimated_tokens=150,
        )
        miss_num = await sem.lookup(
            prompt="Crie uma peca cilindrica parametrica com diametro externo de 20 mm em OpenSCAD",
            system_prompt=None,
            tier=ComplexityTier.TIER_2_DEEPSEEK,
            response_schema=None,
        )
        assert miss_num is None

        # Guarda de invariante de caminho de arquivo
        await sem.store(
            prompt=r"Analise e corrija o bug de memoria no arquivo C:\projetos\app\modulo_a.py",
            system_prompt=None,
            tier=ComplexityTier.TIER_2_DEEPSEEK,
            model_name="deepseek-chat",
            response_schema=None,
            response_body="Fix modulo_a",
            parsed_json=None,
            estimated_tokens=100,
        )
        miss_path = await sem.lookup(
            prompt=r"Analise e corrija o bug de memoria no arquivo C:\projetos\app\modulo_b.py",
            system_prompt=None,
            tier=ComplexityTier.TIER_2_DEEPSEEK,
            response_schema=None,
        )
        assert miss_path is None
    finally:
        await db.close()


def test_python_ast_context_compressor_preserves_target_and_prunes_noise() -> None:
    lines = ["import os", "import json", ""]
    # Funcao longa irrelevante
    lines.append("def unrelated_helper(x):")
    lines.append('    """Helper irrelevante."""')
    for i in range(35):
        lines.append(f"    v_{i} = x + {i}")
    lines.append("    return v_34")
    lines.append("")
    # Funcao alvo mencionada na instrucao
    lines.append("def calculate_quota_balance(used, limit):")
    for i in range(20):
        lines.append(f"    step_{i} = used + {i}")
    lines.append("    return step_19 / max(1, limit)")

    source = "\n".join(lines)
    comp = compress_context(
        source,
        instruction="Corrija divisao por zero em calculate_quota_balance",
        language="python",
        max_chars=4000,
    )
    assert comp.strategy == "python_ast_pruning"
    assert comp.tokens_saved > 0
    assert "def calculate_quota_balance(used, limit):" in comp.text
    assert "return step_19 / max(1, limit)" in comp.text
    assert "linhas omitidas pelo AST Diet" in comp.text
    assert "v_30 = x + 30" not in comp.text


def test_sherman_morrison_exact_inverse_and_token_estimator() -> None:
    d = BANDIT_DIM
    a_mat = [[1.0 if i == j else 0.0 for j in range(d)] for i in range(d)]
    a_inv = [[1.0 if i == j else 0.0 for j in range(d)] for i in range(d)]

    samples = [
        [1.0, 0.4, 0.8, 1.0, 0.0, 0.5, 0.5, 0.6],
        [1.0, 0.9, 0.2, 0.0, 1.0, 0.3, 1.0, 0.7],
        [1.0, 0.1, 0.0, 1.0, 0.0, 0.9, 0.25, 0.4],
    ]
    for x in samples:
        for i in range(d):
            for j in range(d):
                a_mat[i][j] += x[i] * x[j]
        a_inv = sherman_morrison_update(a_inv, x)

    # Verifica A * A_inv == I com erro numerico < 1e-9
    for i in range(d):
        for j in range(d):
            val = sum(a_mat[i][k] * a_inv[k][j] for k in range(d))
            expected = 1.0 if i == j else 0.0
            assert abs(val - expected) < 1e-9

    assert estimate_tokens("def soma(a: int, b: int) -> int: return a + b") > 10


@pytest.mark.asyncio
async def test_linucb_bandit_learns_and_persists(tmp_path: Path) -> None:
    db = Database(tmp_path / "bandit.db")
    await db.initialize()
    try:
        repo = Repository(db)
        bandit = ContextualBanditRouter(repo, alpha=0.25, min_pulls_per_arm=3)
        await bandit.load()

        feats = extract_context_features(
            "Implemente pytest para modulo de autenticacao Python ```python\ndef f(): pass\n```",
            estimated_input_tokens=300,
            has_schema=False,
            heuristic_tier=ComplexityTier.TIER_2_DEEPSEEK,
        )

        # Cold-start: nao pode assumir override antes de min_pulls_per_arm
        rec_cold = await bandit.recommend(
            feats, available_tiers=[ComplexityTier.TIER_1_LOCAL, ComplexityTier.TIER_2_DEEPSEEK]
        )
        assert rec_cold.ready_to_override is False

        # Treina: Tier 1 falha (reward 0.1), Tier 2 resolve bem (reward 0.92)
        for i in range(4):
            await bandit.record_outcome(
                correlation_id=f"c1_{i}",
                tier=ComplexityTier.TIER_1_LOCAL,
                features=feats,
                reward=0.10,
            )
            await bandit.record_outcome(
                correlation_id=f"c2_{i}",
                tier=ComplexityTier.TIER_2_DEEPSEEK,
                features=feats,
                reward=0.92,
            )

        # Recarrega do SQLite para provar persistencia
        bandit2 = ContextualBanditRouter(repo, alpha=0.25, min_pulls_per_arm=3)
        await bandit2.load()
        rec_warm = await bandit2.recommend(
            feats, available_tiers=[ComplexityTier.TIER_1_LOCAL, ComplexityTier.TIER_2_DEEPSEEK]
        )
        assert rec_warm.ready_to_override is True
        assert rec_warm.tier == ComplexityTier.TIER_2_DEEPSEEK
    finally:
        await db.close()


def test_deterministic_verifier_gates() -> None:
    # 1. JSON Schema
    schema = {
        "type": "object",
        "properties": {"title": {"type": "string"}, "tags": {"type": "array", "items": {"type": "string"}}},
        "required": ["title", "tags"],
    }
    bad_json = verify_response_deterministically(text='{"title": "ok"}', response_schema=schema)
    assert bad_json.passed is False
    assert "tags" in (bad_json.error_detail or "")

    ok_json = verify_response_deterministically(text='{"title": "ok", "tags": ["3d"]}', response_schema=schema)
    assert ok_json.passed is True
    assert ok_json.parsed_json == {"title": "ok", "tags": ["3d"]}

    # 2. Python AST
    bad_py = verify_response_deterministically(
        text="```python\ndef broken(:\n    return 1\n```", language="python"
    )
    assert bad_py.passed is False
    assert bad_py.gate == "python_ast"

    ok_py = verify_response_deterministically(
        text="```python\ndef ok(x):\n    return x + 1\n```", language="python"
    )
    assert ok_py.passed is True

    # 3. OpenSCAD delimiter balance
    bad_scad = verify_response_deterministically(
        text="```openscad\nmodule box() { cube([10, 10, 10]);\n```", language="openscad"
    )
    assert bad_scad.passed is False
    assert bad_scad.gate == "delimiter_balance"


@pytest.mark.asyncio
async def test_speculative_escalation_with_verifier_feedback(tmp_path: Path) -> None:
    db = Database(tmp_path / "spec.db")
    await db.initialize()
    repo = Repository(db)
    cfg = AppConfig(
        project_root=tmp_path,
        db_path=tmp_path / "spec.db",
        log_dir=tmp_path / "logs",
        default_mode=ExecutionMode.AUTO,
        ollama_enabled=True,
        deepseek_enabled=True,
        deepseek_mode=ProviderType.DEEPSEEK_API,
        accounts=[],
    )
    secrets = SecretStore(tmp_path / ".env")
    engine = OmniRouterEngine(cfg, secrets, repo)
    await engine.initialize()

    try:
        async def ollama_online() -> bool:
            return True

        async def ollama_broken_py(*_a: Any, **_kw: Any) -> ProviderResult:
            return ProviderResult(
                text="```python\ndef calc(x:\n    return x * 2\n```",
                prompt_tokens=40,
                completion_tokens=20,
                model_name="qwen2.5:3b",
            )

        captured_prompts: list[str] = []

        class FakeDeepSeek:
            async def generate(self, prompt: str, model_name: str = "deepseek-chat", **_kw: Any) -> ProviderResult:
                captured_prompts.append(prompt)
                return ProviderResult(
                    text="```python\ndef calc(x):\n    return x * 2\n```",
                    prompt_tokens=60,
                    completion_tokens=25,
                    model_name=model_name,
                    raw_metadata={"cost_usd": 0.0001},
                )

        engine.ollama.is_online = ollama_online  # type: ignore[method-assign]
        engine.ollama.generate = ollama_broken_py  # type: ignore[method-assign]
        engine.fast_pool.is_ready = lambda: False  # type: ignore[method-assign]
        engine.is_deepseek_ready = lambda: True  # type: ignore[method-assign]
        engine._build_deepseek_provider = lambda: FakeDeepSeek()  # type: ignore[method-assign]

        req = RouteRequest(
            prompt="Escreva uma funcao python calc(x) que multiplica por 2.",
            force_tier=ComplexityTier.TIER_1_LOCAL,
            metadata={"language": "python", "speculative_verify": True},
        )
        res = await engine.route(req, bypass_approval=True)

        assert res.metadata.speculative_escalated is True
        assert res.metadata.tier == ComplexityTier.TIER_2_DEEPSEEK
        assert res.metadata.verifier_passed is True
        assert res.metadata.verifier_gate == "python_ast"
        assert captured_prompts and "VERIFICADOR DETERMINISTICO FALHOU" in captured_prompts[0]
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_adaptive_circuit_breaker_half_open_and_exponential_backoff(tmp_path: Path) -> None:
    db = Database(tmp_path / "cb.db")
    await db.initialize()
    try:
        repo = Repository(db)
        acc = AccountConfig(account_id="acc_1", label="A1", provider_type=ProviderType.GEMINI_API)
        cfg = AppConfig(
            project_root=tmp_path,
            db_path=tmp_path / "cb.db",
            log_dir=tmp_path / "logs",
            circuit_breaker_cooldown_seconds=60,
            accounts=[acc],
        )
        await repo.upsert_accounts([acc])
        qm = QuotaManager(cfg, repo)

        # 1a falha -> ~60s, 2a falha -> ~120s
        iso1 = await qm.trip_circuit_breaker("acc_1")
        iso2 = await qm.trip_circuit_breaker("acc_1")
        dt1 = datetime.fromisoformat(iso1.replace("Z", "+00:00"))
        dt2 = datetime.fromisoformat(iso2.replace("Z", "+00:00"))
        assert dt2 > dt1

        # Simula cooldown expirado -> transita para HALF_OPEN (nao CLOSED direto)
        past = (datetime.now(timezone.utc) - timedelta(seconds=5)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        await repo.set_circuit_state("acc_1", CircuitState.OPEN, past)
        tel = await qm.get_telemetry()
        assert tel[0].circuit_state == CircuitState.HALF_OPEN

        # Sucesso na sonda fecha o circuito e zera falhas consecutivas
        await qm.record_success("acc_1")
        tel2 = await qm.get_telemetry()
        assert tel2[0].circuit_state == CircuitState.CLOSED
        rows = await repo.list_accounts()
        assert int(rows[0]["consecutive_failures"]) == 0
    finally:
        await db.close()


def test_finops_roi_and_bandit_api_endpoints(tmp_path: Path) -> None:
    app = create_app(project_root=tmp_path)
    with TestClient(app) as client:
        # Recupera token gerado no .env do tmp_path
        from omnirouter.config import load_config

        cfg, _ = load_config(tmp_path)
        headers = {"Authorization": f"Bearer {cfg.auth_token}"}

        r_roi = client.get("/v1/finops/roi", headers=headers)
        assert r_roi.status_code == 200
        roi = r_roi.json()
        assert "overall_success_rate_pct" in roi
        assert "semantic_cache" in roi
        assert "context_diet_tokens_saved" in roi
        assert "deterministic_verifier" in roi
        assert "bandit" in roi

        r_bandit = client.get("/v1/bandit/status", headers=headers)
        assert r_bandit.status_code == 200
        assert r_bandit.json()["algorithm"].startswith("Disjoint LinUCB")

        r_fb = client.post(
            "/v1/feedback",
            headers=headers,
            json={"correlation_id": "nonexistent", "accepted": False},
        )
        assert r_fb.status_code == 200
        assert r_fb.json()["ok"] is False
