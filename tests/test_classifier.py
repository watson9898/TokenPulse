from __future__ import annotations

from pathlib import Path

import pytest

from omnirouter.config import AppConfig
from omnirouter.core.classifier import ComplexityClassifier
from omnirouter.domain.enums import ComplexityTier
from omnirouter.domain.models import RouteRequest


def _make_cfg(tmp_path: Path) -> AppConfig:
    return AppConfig(
        project_root=tmp_path,
        db_path=tmp_path / "test.db",
        log_dir=tmp_path / "logs",
        ollama_enabled=False,
        routing_rules={
            "pipeline_rules": {
                "youtube_upload": {"tier": 0, "script_key": "youtube_uploader", "reason": "Upload 0 tokens"},
                "marketplace_copy": {"tier": 1, "reason": "Copy local"},
            },
            "deterministic_patterns": [
                {"pattern": r"(?i)^subir video\b", "script_key": "youtube_uploader", "reason": "Regex T0"}
            ],
            "heuristics": {
                "confidence_threshold": 0.85,
                "tier1_keywords": ["mercado livre", "hotmart", "cults3d", "tags seo"],
                "tier2_keywords": ["boilerplate", "teste unitario", "pytest", "script python"],
                "tier3_keywords": ["roteiro", "youtube", "7 videos"],
                "tier4_keywords": ["apk", "android", "openscad do zero", "arquitetura"],
            },
        },
    )


@pytest.mark.asyncio
async def test_stage1_pipeline_rule(tmp_path: Path) -> None:
    clf = ComplexityClassifier(_make_cfg(tmp_path))
    res = await clf.classify(RouteRequest(prompt="qualquer coisa", pipeline_tag="youtube_upload"))
    assert res.tier == ComplexityTier.TIER_0_DETERMINISTIC
    assert res.stage_used == "stage1_pipeline_rule"


@pytest.mark.asyncio
async def test_stage1_regex_deterministic(tmp_path: Path) -> None:
    clf = ComplexityClassifier(_make_cfg(tmp_path))
    res = await clf.classify(RouteRequest(prompt="Subir video da semana para o canal 1"))
    assert res.tier == ComplexityTier.TIER_0_DETERMINISTIC
    assert res.stage_used == "stage1_deterministic_regex"


@pytest.mark.asyncio
async def test_stage2_heuristics(tmp_path: Path) -> None:
    clf = ComplexityClassifier(_make_cfg(tmp_path))
    r1 = await clf.classify(RouteRequest(prompt="Criar tags SEO para Mercado Livre e Cults3D"))
    assert r1.tier == ComplexityTier.TIER_1_LOCAL

    r2 = await clf.classify(RouteRequest(prompt="Gerar boilerplate e teste unitario em pytest para script python"))
    assert r2.tier == ComplexityTier.TIER_2_DEEPSEEK

    r3 = await clf.classify(RouteRequest(prompt="Escreva roteiro de 7 videos para YouTube"))
    assert r3.tier == ComplexityTier.TIER_3_FLASH

    r4 = await clf.classify(RouteRequest(prompt="Desenhe a arquitetura de um APK Android com OpenSCAD do zero"))
    assert r4.tier == ComplexityTier.TIER_4_PRO
