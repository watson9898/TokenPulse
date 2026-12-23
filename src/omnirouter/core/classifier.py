from __future__ import annotations

import json
import re
from typing import Any

from omnirouter.config import AppConfig
from omnirouter.core.secret_guard import detect_secrets
from omnirouter.domain.enums import ComplexityTier, ProviderType
from omnirouter.domain.models import ClassificationResult, RouteRequest
from omnirouter.providers.base import estimate_tokens
from omnirouter.providers.ollama_local import OllamaLocalProvider


class ComplexityClassifier:
    """Motor de classificacao em 3 estagios para 5 Tiers (0=Det, 1=Ollama, 2=FastPool/DeepSeek, 3=Flash, 4=Pro)."""

    def __init__(
        self,
        config: AppConfig,
        ollama: OllamaLocalProvider | None = None,
        fast_pool: Any | None = None,
    ):
        self.config = config
        self.ollama = ollama
        self.fast_pool = fast_pool

    def _model_for_tier(self, tier: ComplexityTier, script_key: str | None = None) -> str:
        if tier == ComplexityTier.TIER_0_DETERMINISTIC:
            return f"deterministic:{script_key or 'generic_dispatcher'}"
        if tier == ComplexityTier.TIER_1_LOCAL:
            if self.config.ollama_enabled:
                return self.config.tier1_ollama_model
            return self.config.tier3_gemini_model
        if tier == ComplexityTier.TIER_2_DEEPSEEK:
            if self.config.deepseek_mode == ProviderType.OPENCODE_CLI:
                return f"opencode:{self.config.deepseek_chat_model}"
            return self.config.deepseek_chat_model
        if tier == ComplexityTier.TIER_3_FLASH:
            return self.config.tier3_gemini_model
        return self.config.tier4_gemini_model

    async def classify(self, request: RouteRequest) -> ClassificationResult:
        est_in = estimate_tokens(request.prompt) + estimate_tokens(request.system_prompt)
        est_out = min(4096, max(200, int(est_in * 0.8)))

        if request.force_tier is not None:
            return ClassificationResult(
                tier=request.force_tier,
                confidence=1.0,
                stage_used="manual_override",
                reason="Tier definido explicitamente na requisicao.",
                recommended_model=self._model_for_tier(request.force_tier),
                estimated_input_tokens=est_in,
                estimated_output_tokens=est_out,
            )

        rules = self.config.routing_rules or {}

        # Estagio 1: Match deterministico por pipeline_tag ou regex (0 tokens)
        pipeline_rules = rules.get("pipeline_rules", {})
        if request.pipeline_tag and request.pipeline_tag in pipeline_rules:
            pr = pipeline_rules[request.pipeline_tag]
            tier = ComplexityTier(int(pr.get("tier", 3)))
            script_key = pr.get("script_key")
            return ClassificationResult(
                tier=tier,
                confidence=0.99,
                stage_used="stage1_pipeline_rule",
                reason=str(pr.get("reason", f"Regra fixa para pipeline '{request.pipeline_tag}'.")),
                recommended_model=self._model_for_tier(tier, script_key),
                estimated_input_tokens=0 if tier == ComplexityTier.TIER_0_DETERMINISTIC else est_in,
                estimated_output_tokens=0 if tier == ComplexityTier.TIER_0_DETERMINISTIC else est_out,
                script_key=script_key,
            )

        for pat in rules.get("deterministic_patterns", []):
            regex = pat.get("pattern")
            if regex and re.search(regex, request.prompt):
                script_key = pat.get("script_key", "generic_dispatcher")
                return ClassificationResult(
                    tier=ComplexityTier.TIER_0_DETERMINISTIC,
                    confidence=0.97,
                    stage_used="stage1_deterministic_regex",
                    reason=str(pat.get("reason", "Padrao deterministico detectado (0 tokens).")),
                    recommended_model=self._model_for_tier(
                        ComplexityTier.TIER_0_DETERMINISTIC, script_key
                    ),
                    estimated_input_tokens=0,
                    estimated_output_tokens=0,
                    script_key=script_key,
                )

        # Estagio 2: Heuristica ponderada (0 tokens, < 5ms)
        heur = rules.get("heuristics", {})
        threshold = float(heur.get("confidence_threshold", 0.85))
        text_lower = f"{request.prompt} {request.system_prompt or ''}".lower()

        t1_hits = self._count_keyword_hits(heur.get("tier1_keywords", []), text_lower)
        t2_hits = self._count_keyword_hits(heur.get("tier2_keywords", []), text_lower)
        t3_hits = self._count_keyword_hits(heur.get("tier3_keywords", []), text_lower)
        t4_hits = self._count_keyword_hits(heur.get("tier4_keywords", []), text_lower)

        has_code_block = "```" in request.prompt or "class " in request.prompt or "def " in request.prompt
        if has_code_block and est_in > 400 and t4_hits == 0:
            t2_hits += 2
        if est_in > 6000:
            t4_hits += 1

        heuristic_result = self._score_heuristic(t1_hits, t2_hits, t3_hits, t4_hits, est_in, est_out)
        if heuristic_result.confidence >= threshold:
            return heuristic_result

        # Estagio 3: Classificador semantico — Fast Pool gratis (< 0.5s, se sem segredos) -> fallback Ollama local
        has_secrets = bool(detect_secrets(request.prompt))
        if not has_secrets and self.fast_pool is not None and self.fast_pool.is_ready():
            fast_sem = await self._classify_with_fast_pool(request, est_in, est_out)
            if fast_sem is not None:
                return fast_sem

        if self.config.ollama_enabled and self.ollama is not None:
            semantic = await self._classify_with_ollama(request, est_in, est_out)
            if semantic is not None:
                return semantic

        return heuristic_result

    @staticmethod
    def _count_keyword_hits(keywords: list[str], text_lower: str) -> int:
        hits = 0
        for kw in keywords:
            token = kw.lower().strip()
            if not token:
                continue
            pattern = rf"(?<!\w){re.escape(token)}(?!\w)"
            if re.search(pattern, text_lower):
                hits += 1
        return hits

    def _score_heuristic(
        self, t1: int, t2: int, t3: int, t4: int, est_in: int, est_out: int
    ) -> ClassificationResult:
        if t4 > 0 and t4 >= max(t1, t2, t3):
            conf = min(0.96, 0.78 + 0.08 * t4)
            return ClassificationResult(
                tier=ComplexityTier.TIER_4_PRO,
                confidence=conf,
                stage_used="stage2_heuristic",
                reason="Alta complexidade tecnica (arquitetura, APK/Android, 3D parametrico do zero ou debugging profundo) -> Gemini Pro.",
                recommended_model=self._model_for_tier(ComplexityTier.TIER_4_PRO),
                estimated_input_tokens=est_in,
                estimated_output_tokens=est_out,
            )
        if t2 > 0 and t2 >= max(t1, t3) and t4 == 0:
            conf = min(0.95, 0.78 + 0.08 * t2)
            return ClassificationResult(
                tier=ComplexityTier.TIER_2_DEEPSEEK,
                confidence=conf,
                stage_used="stage2_heuristic",
                reason="Implementacao rotineira de codigo/testes/logs -> DeepSeek/OpenCode (preserva cota Antigravity & Claude).",
                recommended_model=self._model_for_tier(ComplexityTier.TIER_2_DEEPSEEK),
                estimated_input_tokens=est_in,
                estimated_output_tokens=est_out,
            )
        if t1 > 0 and t1 >= t3 and t2 == 0 and t4 == 0:
            conf = min(0.95, 0.78 + 0.08 * t1)
            return ClassificationResult(
                tier=ComplexityTier.TIER_1_LOCAL,
                confidence=conf,
                stage_used="stage2_heuristic",
                reason="Tarefa de baixa complexidade (copy, SEO, formatacao ou marketplaces) -> Ollama Local (0 cota cloud).",
                recommended_model=self._model_for_tier(ComplexityTier.TIER_1_LOCAL),
                estimated_input_tokens=est_in,
                estimated_output_tokens=est_out,
            )
        if t3 > 0:
            conf = min(0.94, 0.76 + 0.08 * t3)
            return ClassificationResult(
                tier=ComplexityTier.TIER_3_FLASH,
                confidence=conf,
                stage_used="stage2_heuristic",
                reason="Complexidade media (roteiros semanais, textos longos) -> Gemini Flash (Conta A/B).",
                recommended_model=self._model_for_tier(ComplexityTier.TIER_3_FLASH),
                estimated_input_tokens=est_in,
                estimated_output_tokens=est_out,
            )

        if est_in <= 180:
            return ClassificationResult(
                tier=ComplexityTier.TIER_1_LOCAL,
                confidence=0.68,
                stage_used="stage2_heuristic_fallback",
                reason="Prompt curto sem requisitos complexos; sugerindo Ollama Local.",
                recommended_model=self._model_for_tier(ComplexityTier.TIER_1_LOCAL),
                estimated_input_tokens=est_in,
                estimated_output_tokens=est_out,
            )
        return ClassificationResult(
            tier=ComplexityTier.TIER_3_FLASH,
            confidence=0.70,
            stage_used="stage2_heuristic_fallback",
            reason="Complexidade intermediaria padrao; roteando para Gemini Flash para preservar cota Pro.",
            recommended_model=self._model_for_tier(ComplexityTier.TIER_3_FLASH),
            estimated_input_tokens=est_in,
            estimated_output_tokens=est_out,
        )

    async def _classify_with_fast_pool(
        self, request: RouteRequest, est_in: int, est_out: int
    ) -> ClassificationResult | None:
        classifier_prompt = (
            "Classifique o pedido abaixo em um tier de complexidade (1 a 4) para economia de tokens:\n"
            "- tier 1: descricao de produto, SEO, resumo curto, traducao, JSON simples\n"
            "- tier 2: implementacao de codigo rotineiro, testes unitarios, boilerplate, variacao STL, resumo de log\n"
            "- tier 3: roteiro de video semanal, adaptacao de texto longo\n"
            "- tier 4: arquitetura de software/APK, jogos Android, codigo 3D STL/OpenSCAD do zero, debug profundo\n\n"
            f"PEDIDO: {request.prompt[:1200]}\n\n"
            'Retorne APENAS JSON: {"tier": 1|2|3|4, "confidence": 0.0-1.0, "reason": "explicacao curta em portugues"}'
        )
        schema = {
            "type": "object",
            "properties": {
                "tier": {"type": "integer", "enum": [1, 2, 3, 4]},
                "confidence": {"type": "number"},
                "reason": {"type": "string"},
            },
            "required": ["tier", "confidence", "reason"],
        }
        try:
            res = await self.fast_pool.generate(
                prompt=classifier_prompt,
                response_schema=schema,
                mode="chat",
            )
            raw = (res.text or "").strip()
            if raw.startswith("```"):
                lines = raw.splitlines()
                if len(lines) >= 3:
                    raw = "\n".join(lines[1:-1]).strip()
            parsed = json.loads(raw)
            tier_val = max(1, min(4, int(parsed.get("tier", 3))))
            tier = ComplexityTier(tier_val)
            conf = max(0.5, min(1.0, float(parsed.get("confidence", 0.85))))
            reason = str(parsed.get("reason", "Classificado semanticamente via Fast Pool gratis."))
            return ClassificationResult(
                tier=tier,
                confidence=conf,
                stage_used="stage3_fast_pool_semantic",
                reason=reason,
                recommended_model=self._model_for_tier(tier),
                estimated_input_tokens=est_in,
                estimated_output_tokens=est_out,
            )
        except Exception:
            return None

    async def _classify_with_ollama(
        self, request: RouteRequest, est_in: int, est_out: int
    ) -> ClassificationResult | None:
        assert self.ollama is not None
        if not await self.ollama.is_online():
            return None
        classifier_prompt = (
            "Classifique o pedido abaixo em um tier de complexidade (1 a 4) para economia de tokens:\n"
            "- tier 1: descricao de produto, SEO, resumo curto, traducao, JSON simples (Ollama local)\n"
            "- tier 2: implementacao de codigo rotineiro, testes unitarios, boilerplate, variacao STL, resumo de log (DeepSeek/OpenCode)\n"
            "- tier 3: roteiro de video semanal, adaptacao de texto longo (Gemini Flash)\n"
            "- tier 4: arquitetura de software/APK, jogos Android, codigo 3D STL/OpenSCAD do zero, debug profundo (Gemini Pro)\n\n"
            f"PEDIDO: {request.prompt[:1200]}\n\n"
            'Retorne APENAS JSON: {"tier": 1|2|3|4, "confidence": 0.0-1.0, "reason": "explicacao curta em portugues"}'
        )
        try:
            res = await self.ollama.generate(
                prompt=classifier_prompt,
                model_name=self.config.classifier_ollama_model,
                response_schema={
                    "type": "object",
                    "properties": {
                        "tier": {"type": "integer", "enum": [1, 2, 3, 4]},
                        "confidence": {"type": "number"},
                        "reason": {"type": "string"},
                    },
                    "required": ["tier", "confidence", "reason"],
                },
            )
            parsed = json.loads(res.text)
            tier_val = max(1, min(4, int(parsed.get("tier", 3))))
            tier = ComplexityTier(tier_val)
            conf = max(0.5, min(1.0, float(parsed.get("confidence", 0.85))))
            reason = str(parsed.get("reason", "Classificado semanticamente pelo modelo local."))
            return ClassificationResult(
                tier=tier,
                confidence=conf,
                stage_used="stage3_ollama_semantic",
                reason=reason,
                recommended_model=self._model_for_tier(tier),
                estimated_input_tokens=est_in,
                estimated_output_tokens=est_out,
            )
        except Exception:
            return None
