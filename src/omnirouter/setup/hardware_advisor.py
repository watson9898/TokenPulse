from __future__ import annotations

from dataclasses import dataclass

from omnirouter.domain.models import HardwareProfile


@dataclass
class ModelRecommendation:
    enable_ollama: bool
    tier1_model: str
    classifier_model: str
    rationale: str


def recommend_local_models(profile: HardwareProfile) -> ModelRecommendation:
    """Seleciona automaticamente o modelo Ollama ideal para a GPU/RAM sem travar o PC."""
    if profile.vram_gb >= 8.0:
        return ModelRecommendation(
            enable_ollama=True,
            tier1_model="qwen2.5:7b",
            classifier_model="qwen2.5:3b",
            rationale=(
                f"GPU dedicada detectada ({profile.gpu_name}, {profile.vram_gb} GB VRAM). "
                "Recomendado qwen2.5:7b para tarefas Tier 1 (marketplaces/SEO) e qwen2.5:3b para classificacao rapida."
            ),
        )
    if profile.vram_gb >= 4.0 or profile.ram_gb >= 16.0:
        return ModelRecommendation(
            enable_ollama=True,
            tier1_model="qwen2.5:3b",
            classifier_model="qwen2.5:3b",
            rationale=(
                f"Hardware intermediario ({profile.ram_gb} GB RAM"
                + (f", {profile.vram_gb} GB VRAM" if profile.vram_gb > 0 else ", modo CPU")
                + "). Recomendado qwen2.5:3b (leve, rapido e excelente em JSON/portugues)."
            ),
        )
    return ModelRecommendation(
        enable_ollama=False,
        tier1_model="qwen2.5:3b",
        classifier_model="qwen2.5:3b",
        rationale=(
            f"Hardware compacto detectado ({profile.ram_gb} GB RAM sem GPU dedicada). "
            "Para manter o Windows fluido, o Ollama local sera desativado e Tier 1 usara Gemini Flash com cache agressivo."
        ),
    )
