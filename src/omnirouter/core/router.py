from __future__ import annotations

import asyncio
import json
import time
import uuid
from typing import Any, Callable

from omnirouter.config import AppConfig, SecretStore
from omnirouter.core.bandit_router import (
    ContextualBanditRouter,
    compute_composite_reward,
    extract_context_features,
)
from omnirouter.core.cache_manager import CacheManager
from omnirouter.core.checkpoint import CheckpointManager
from omnirouter.core.classifier import ComplexityClassifier
from omnirouter.core.context_compressor import compress_context
from omnirouter.core.queue_worker import PriorityQueueWorker
from omnirouter.core.quota_manager import QuotaExhaustedError, QuotaManager
from omnirouter.core.secret_guard import detect_secrets, scrub_secrets
from omnirouter.core.semantic_cache import SemanticCacheManager
from omnirouter.core.verifier import verify_response_deterministically
from omnirouter.domain.enums import (
    ApprovalStatus,
    ComplexityTier,
    ExecutionMode,
    ProviderType,
)
from omnirouter.domain.models import (
    AccountConfig,
    ApprovalRequest,
    ClassificationResult,
    RouteMetadata,
    RouteRequest,
    RouteResponse,
)
from omnirouter.providers.base import ProviderError, ProviderResult, RateLimitError
from omnirouter.providers.deepseek_provider import DeepSeekAPIProvider, OpenCodeCLIProvider
from omnirouter.providers.deterministic import DeterministicProvider
from omnirouter.providers.gemini_api import GeminiAPIProvider
from omnirouter.providers.gemini_cli import GeminiCLIProvider
from omnirouter.providers.ollama_local import OllamaLocalProvider
from omnirouter.providers.openai_compat_pool import OpenAICompatiblePoolProvider
from omnirouter.storage.repositories import Repository


def _extract_json(raw: str) -> Any | None:
    text = raw.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if len(lines) >= 3:
            text = "\n".join(lines[1:-1]).strip()
    try:
        return json.loads(text)
    except Exception:
        return None


class OmniRouterEngine:
    """Orquestrador central: Cache -> Checkpoint -> Classificacao -> Aprovacao -> Failover -> FinOps."""

    def __init__(
        self,
        config: AppConfig,
        secrets: SecretStore,
        repo: Repository,
        event_broadcaster: Callable[[dict[str, Any]], None] | None = None,
    ):
        self.config = config
        self.secrets = secrets
        self.repo = repo
        self.broadcast = event_broadcaster or (lambda _evt: None)

        self.ollama = OllamaLocalProvider(
            base_url=config.ollama_base_url,
            timeout_seconds=config.ollama_timeout_seconds,
            num_gpu=config.ollama_num_gpu,
            num_ctx=config.ollama_num_ctx,
        )
        self.deterministic = DeterministicProvider(
            registered_scripts=(config.routing_rules or {}).get("registered_scripts", {})
        )
        self.fast_pool = OpenAICompatiblePoolProvider(
            secrets=secrets,
            timeout_seconds=min(90, config.deepseek_timeout_seconds),
        )
        self.classifier = ComplexityClassifier(config, self.ollama, fast_pool=self.fast_pool)
        self.quota_manager = QuotaManager(config, repo)
        self.cache_manager = CacheManager(repo)
        self.semantic_cache = SemanticCacheManager(repo)
        self.bandit = ContextualBanditRouter(repo)
        self.checkpoint_manager = CheckpointManager(repo)
        self.queue_worker = PriorityQueueWorker()
        self._provider_semaphores: dict[str, asyncio.Semaphore] = {
            "ollama": asyncio.Semaphore(1),
            "deepseek": asyncio.Semaphore(4),
            "gemini": asyncio.Semaphore(3),
        }
        self._deepseek_api_provider: DeepSeekAPIProvider | None = None
        self._mode: ExecutionMode = config.default_mode

    @property
    def mode(self) -> ExecutionMode:
        return self._mode

    async def set_mode(self, new_mode: ExecutionMode) -> None:
        self._mode = new_mode
        await self.repo.set_system_config("execution_mode", new_mode.value)
        self.broadcast({"type": "mode_changed", "mode": new_mode.value})

    async def initialize(self) -> None:
        await self.repo.upsert_accounts(self.config.accounts)
        try:
            await self.repo.reap_stale_reservations(max_age_seconds=300)
        except Exception:
            pass
        saved_mode = await self.repo.get_system_config("execution_mode")
        if saved_mode:
            try:
                self._mode = ExecutionMode(saved_mode)
            except ValueError:
                pass
        await self.bandit.load()
        await self.queue_worker.start()

    async def shutdown(self) -> None:
        await self.queue_worker.stop()
        try:
            await self.ollama.aclose()
        except Exception:
            pass
        if self._deepseek_api_provider is not None:
            try:
                await self._deepseek_api_provider.aclose()
            except Exception:
                pass
            self._deepseek_api_provider = None
        try:
            await self.fast_pool.aclose()
        except Exception:
            pass
        try:
            await self.repo.db.close()
        except Exception:
            pass

    def _find_account_config(self, account_id: str) -> AccountConfig:
        for acc in self.config.accounts:
            if acc.account_id == account_id:
                return acc
        raise ProviderError(f"Conta '{account_id}' nao encontrada na configuracao.")

    def _build_gemini_provider(self, acc: AccountConfig) -> GeminiAPIProvider | GeminiCLIProvider:
        if acc.provider_type == ProviderType.GEMINI_CLI:
            profile_path = (self.config.project_root / acc.cli_profile_dir).resolve()
            return GeminiCLIProvider(profile_dir=profile_path)
        api_key = self.secrets.get(acc.api_key_env) or ""
        return GeminiAPIProvider(api_key=api_key)

    def _build_deepseek_provider(self) -> DeepSeekAPIProvider | OpenCodeCLIProvider:
        if self.config.deepseek_mode == ProviderType.OPENCODE_CLI:
            return OpenCodeCLIProvider(timeout_seconds=self.config.deepseek_timeout_seconds)
        api_key = self.secrets.get("DEEPSEEK_API_KEY") or ""
        if (
            self._deepseek_api_provider is None
            or self._deepseek_api_provider.api_key != api_key.strip()
            or self._deepseek_api_provider.base_url != self.config.deepseek_base_url.rstrip("/")
        ):
            self._deepseek_api_provider = DeepSeekAPIProvider(
                api_key=api_key,
                base_url=self.config.deepseek_base_url,
                timeout_seconds=self.config.deepseek_timeout_seconds,
            )
        return self._deepseek_api_provider

    def is_deepseek_ready(self) -> bool:
        if self.fast_pool.is_ready():
            return True
        if not self.config.deepseek_enabled:
            return False
        prov = self._build_deepseek_provider()
        if isinstance(prov, OpenCodeCLIProvider):
            return prov.is_available()
        return prov.is_configured()

    async def suggest(self, request: RouteRequest) -> RouteResponse:
        corr_id = uuid.uuid4().hex[:12]
        classification = await self.classifier.classify(request)
        est_total = classification.estimated_input_tokens + classification.estimated_output_tokens
        saved = est_total if classification.tier < ComplexityTier.TIER_4_PRO else 0
        return RouteResponse(
            status="suggested",
            response=None,
            classification=classification,
            metadata=RouteMetadata(
                correlation_id=corr_id,
                tier=classification.tier,
                model=classification.recommended_model,
                provider=self._provider_type_for_tier(classification.tier),
                estimated_pro_tokens_saved=saved,
                mode=self._mode,
                reason=classification.reason,
            ),
        )

    async def route(self, request: RouteRequest, bypass_approval: bool = False) -> RouteResponse:
        t0 = time.perf_counter()
        prefix = "mcp_" if request.metadata.get("source") == "mcp" else ""
        corr_id = f"{prefix}{uuid.uuid4().hex[:12]}"

        # 1. Checkpoint idempotente: se a etapa ja foi concluida, retorna direto (0 tokens)
        if request.run_id and request.step_name:
            done_step = await self.checkpoint_manager.get_completed_step(
                request.run_id, request.step_name
            )
            if done_step and done_step.output_payload is not None:
                parsed = _extract_json(done_step.output_payload) if request.response_schema else None
                return RouteResponse(
                    status="completed",
                    response=done_step.output_payload,
                    parsed_json=parsed,
                    metadata=RouteMetadata(
                        correlation_id=corr_id,
                        tier=ComplexityTier.TIER_0_DETERMINISTIC,
                        model="checkpoint_replay",
                        provider=ProviderType.DETERMINISTIC,
                        cache_hit=True,
                        estimated_pro_tokens_saved=done_step.tokens_used,
                        latency_ms=int((time.perf_counter() - t0) * 1000),
                        mode=self._mode,
                        reason="Etapa recuperada de checkpoint local sem gastar tokens.",
                    ),
                )

        # 2. Classificacao em 3 estagios
        classification = await self.classifier.classify(request)
        if request.dry_run:
            est_total = classification.estimated_input_tokens + classification.estimated_output_tokens
            saved = est_total if classification.tier < ComplexityTier.TIER_4_PRO else 0
            return RouteResponse(
                status="suggested",
                response=None,
                classification=classification,
                metadata=RouteMetadata(
                    correlation_id=corr_id,
                    tier=classification.tier,
                    model=classification.recommended_model,
                    provider=self._provider_type_for_tier(classification.tier),
                    estimated_pro_tokens_saved=saved,
                    mode=self._mode,
                    reason=classification.reason,
                ),
            )

        effective_tier = classification.tier
        bandit_used = False
        features = extract_context_features(
            prompt=request.prompt,
            estimated_input_tokens=classification.estimated_input_tokens,
            has_schema=request.response_schema is not None,
            heuristic_tier=classification.tier,
        )

        # Estagio Adaptativo (LinUCB Contextual Bandit): assume quando bracos estao aquecidos
        if (
            request.force_tier is None
            and self._mode == ExecutionMode.AUTO
            and classification.tier != ComplexityTier.TIER_0_DETERMINISTIC
            and classification.stage_used != "stage1_pipeline_rule"
        ):
            avail_tiers = [ComplexityTier.TIER_3_FLASH, ComplexityTier.TIER_4_PRO]
            if self.config.ollama_enabled:
                avail_tiers.insert(0, ComplexityTier.TIER_1_LOCAL)
            if self.is_deepseek_ready():
                avail_tiers.insert(1 if self.config.ollama_enabled else 0, ComplexityTier.TIER_2_DEEPSEEK)
            bandit_rec = await self.bandit.recommend(features, available_tiers=avail_tiers)
            if bandit_rec.ready_to_override:
                effective_tier = bandit_rec.tier
                bandit_used = True

        if self._mode == ExecutionMode.SHADOW and request.force_tier is None:
            effective_tier = ComplexityTier.TIER_4_PRO

        ds_mode = str(request.metadata.get("deepseek_mode", "chat")).lower()
        cache_mode = ds_mode if effective_tier == ComplexityTier.TIER_2_DEEPSEEK else None

        # 3a. Cache exato local SHA-256 (0 tokens)
        if request.use_cache:
            cached = await self.cache_manager.get_exact(
                request.prompt,
                request.system_prompt,
                effective_tier,
                request.response_schema,
                mode=cache_mode,
            )
            if cached:
                parsed = json.loads(cached["parsed_json"]) if cached.get("parsed_json") else None
                est_saved = int(cached.get("estimated_tokens") or 0)
                return RouteResponse(
                    status="completed",
                    response=cached["response_body"],
                    parsed_json=parsed,
                    classification=classification,
                    metadata=RouteMetadata(
                        correlation_id=corr_id,
                        tier=ComplexityTier(int(cached["tier"])),
                        model=cached["model_name"],
                        provider=self._provider_type_for_tier(ComplexityTier(int(cached["tier"]))),
                        cache_hit=True,
                        estimated_pro_tokens_saved=est_saved,
                        latency_ms=int((time.perf_counter() - t0) * 1000),
                        mode=self._mode,
                        reason="Resposta entregue pelo cache local SHA-256 (0 tokens gastos).",
                    ),
                )

            # 3b. Cache semantico local (cosine similarity + guarda de invariantes)
            sem_hit = await self.semantic_cache.lookup(
                request.prompt,
                request.system_prompt,
                effective_tier,
                request.response_schema,
                mode=cache_mode,
            )
            if sem_hit:
                parsed = json.loads(sem_hit["parsed_json"]) if sem_hit.get("parsed_json") else None
                est_saved = int(sem_hit.get("estimated_tokens") or 0)
                sim_val = float(sem_hit.get("similarity") or 0.90)
                return RouteResponse(
                    status="completed",
                    response=sem_hit["response_body"],
                    parsed_json=parsed,
                    classification=classification,
                    metadata=RouteMetadata(
                        correlation_id=corr_id,
                        tier=ComplexityTier(int(sem_hit["tier"])),
                        model=sem_hit["model_name"],
                        provider=self._provider_type_for_tier(ComplexityTier(int(sem_hit["tier"]))),
                        cache_hit=True,
                        semantic_cache_hit=True,
                        semantic_similarity=sim_val,
                        estimated_pro_tokens_saved=est_saved,
                        latency_ms=int((time.perf_counter() - t0) * 1000),
                        mode=self._mode,
                        reason=f"Resposta entregue pelo cache semantico local (sim={sim_val:.2f}, 0 tokens gastos).",
                    ),
                )

        decision_id = f"dec_{uuid.uuid4().hex[:10]}"

        # 4. Modo SUGGEST: pausa para aprovacao em 1 clique no Dashboard/CLI
        if self._mode == ExecutionMode.SUGGEST and not bypass_approval:
            await self.repo.save_routing_decision(
                decision_id=decision_id,
                correlation_id=corr_id,
                prompt_preview=request.prompt,
                request_payload=request.model_dump_json(),
                stage_used=classification.stage_used,
                detected_tier=classification.tier,
                confidence=classification.confidence,
                recommended_model=classification.recommended_model,
                mode=self._mode,
                approval_status=ApprovalStatus.PENDING,
                reason=classification.reason,
            )
            self.broadcast(
                {
                    "type": "approval_pending",
                    "decision_id": decision_id,
                    "tier": int(classification.tier),
                    "model": classification.recommended_model,
                    "reason": classification.reason,
                }
            )
            return RouteResponse(
                status="pending_approval",
                response=None,
                classification=classification,
                metadata=RouteMetadata(
                    correlation_id=corr_id,
                    decision_id=decision_id,
                    tier=classification.tier,
                    model=classification.recommended_model,
                    provider=self._provider_type_for_tier(classification.tier),
                    mode=self._mode,
                    reason=classification.reason,
                ),
            )

        await self.repo.save_routing_decision(
            decision_id=decision_id,
            correlation_id=corr_id,
            prompt_preview=request.prompt,
            request_payload=None,
            stage_used=classification.stage_used,
            detected_tier=classification.tier,
            confidence=classification.confidence,
            recommended_model=classification.recommended_model,
            mode=self._mode,
            approval_status=ApprovalStatus.APPROVED,
            reason=classification.reason,
        )

        # 5. Execucao na fila com prioridade
        return await self.queue_worker.submit(
            request.priority,
            lambda: self._execute_tier(
                request=request,
                classification=classification,
                effective_tier=effective_tier,
                corr_id=corr_id,
                decision_id=decision_id,
                started_at=t0,
                features=features,
                bandit_used=bandit_used,
            ),
        )

    async def record_user_feedback(
        self, correlation_id: str, accepted: bool, escalated_to_tier: int | None = None
    ) -> dict[str, Any]:
        """Alimenta o Bandit LinUCB com feedback explicito do usuario (ou sinal de retrabalho)."""
        obs = await self.repo.get_bandit_observation_by_corr(correlation_id)
        if not obs:
            return {"ok": False, "detail": "correlation_id nao encontrado no historico do Bandit."}
        tier = ComplexityTier(int(obs["tier"]))
        features = json.loads(obs["features_json"])
        reward = 1.0 if accepted else (0.10 if escalated_to_tier is not None else 0.0)
        await self.bandit.record_outcome(
            correlation_id=correlation_id,
            tier=tier,
            features=features,
            reward=reward,
            source="user_feedback_accepted" if accepted else "user_feedback_rejected",
        )
        return {"ok": True, "correlation_id": correlation_id, "tier": int(tier), "reward": reward}

    async def resolve_approval(
        self, decision_id: str, approval: ApprovalRequest
    ) -> RouteResponse:
        row = await self.repo.get_routing_decision(decision_id)
        if not row:
            raise ProviderError(f"Decisao '{decision_id}' nao encontrada.")

        if approval.action == ApprovalStatus.REJECTED:
            await self.repo.update_approval(decision_id, ApprovalStatus.REJECTED)
            self.broadcast({"type": "approval_resolved", "decision_id": decision_id, "status": "REJECTED"})
            return RouteResponse(
                status="rejected",
                response=None,
                metadata=RouteMetadata(
                    correlation_id=row["correlation_id"],
                    decision_id=decision_id,
                    tier=ComplexityTier(int(row["detected_tier"])),
                    model=row["recommended_model"],
                    provider=ProviderType.DETERMINISTIC,
                    mode=self._mode,
                    reason="Execucao cancelada pelo usuario.",
                ),
            )

        raw_req = row.get("request_payload")
        if not raw_req:
            raise ProviderError("Payload original nao disponivel para esta decisao.")
        req = RouteRequest.model_validate_json(raw_req)
        if approval.override_tier is not None:
            req.force_tier = approval.override_tier
        if approval.override_account_id:
            req.force_account_id = approval.override_account_id

        final_status = (
            ApprovalStatus.OVERRIDDEN
            if approval.override_tier is not None
            else ApprovalStatus.APPROVED
        )
        await self.repo.update_approval(decision_id, final_status, approval.override_tier)
        result = await self.route(req, bypass_approval=True)
        self.broadcast({"type": "approval_resolved", "decision_id": decision_id, "status": final_status.value})
        return result

    async def _execute_tier(
        self,
        request: RouteRequest,
        classification: ClassificationResult,
        effective_tier: ComplexityTier,
        corr_id: str,
        decision_id: str,
        started_at: float,
        features: list[float] | None = None,
        bandit_used: bool = False,
    ) -> RouteResponse:
        if request.run_id and request.step_name:
            await self.checkpoint_manager.start_step(
                run_id=request.run_id,
                pipeline_name=request.pipeline_tag or "generic_pipeline",
                step_index=request.step_index,
                step_name=request.step_name,
                input_payload=request.prompt,
            )

        # P2: Context Diet (AST pruning / signal dedup) opcional antes do envio
        diet_tokens_saved = int(request.metadata.get("diet_tokens_saved") or 0)
        exec_request = request
        if request.metadata.get("compress_context") and len(request.prompt) > 4000:
            comp = compress_context(
                request.prompt,
                instruction=str(request.metadata.get("instruction", "")),
                language=str(request.metadata.get("language", "")),
                max_chars=int(request.metadata.get("max_context_chars") or 10000),
            )
            if comp.tokens_saved > 0:
                diet_tokens_saved += comp.tokens_saved
                exec_request = request.model_copy(update={"prompt": comp.text})

        # SecretGuard: protege chaves/JWT/PEM antes de sair para nuvem gratuita
        secrets_redacted = 0
        prompt_has_secrets = bool(
            detect_secrets(exec_request.prompt) or detect_secrets(exec_request.system_prompt)
        )
        dispatch_tier = effective_tier

        # Auto-promocao de Tier 1 grande (> 1500 chars) para Fast Pool gratis (< 1s) quando SEM segredos
        if (
            dispatch_tier == ComplexityTier.TIER_1_LOCAL
            and not prompt_has_secrets
            and len(exec_request.prompt) > 1500
            and self.fast_pool.is_ready()
            and not bool(request.metadata.get("force_offline", False))
        ):
            dispatch_tier = ComplexityTier.TIER_2_DEEPSEEK

        # Se contiver segredos e iria para nuvem, redige antes do envio (ou mantem offline se Tier 1)
        if prompt_has_secrets and dispatch_tier != ComplexityTier.TIER_1_LOCAL:
            if (
                dispatch_tier == ComplexityTier.TIER_2_DEEPSEEK
                and self.config.ollama_enabled
                and len(exec_request.prompt) <= 3000
                and await self.ollama.is_online()
            ):
                dispatch_tier = ComplexityTier.TIER_1_LOCAL
            else:
                p_scrub = scrub_secrets(exec_request.prompt)
                s_scrub = scrub_secrets(exec_request.system_prompt) if exec_request.system_prompt else None
                secrets_redacted = p_scrub.found_count + (s_scrub.found_count if s_scrub else 0)
                if secrets_redacted > 0:
                    exec_request = exec_request.model_copy(
                        update={
                            "prompt": p_scrub.scrubbed_text,
                            "system_prompt": s_scrub.scrubbed_text if s_scrub else exec_request.system_prompt,
                        }
                    )

        ctx_features = features or extract_context_features(
            prompt=request.prompt,
            estimated_input_tokens=classification.estimated_input_tokens,
            has_schema=request.response_schema is not None,
            heuristic_tier=classification.tier,
        )

        try:
            result, provider_type, account_id, used_tier, ledger_id = await self._dispatch_with_failover(
                request=exec_request,
                classification=classification,
                target_tier=dispatch_tier,
                corr_id=corr_id,
                started_at=started_at,
                diet_tokens_saved=diet_tokens_saved,
            )

            parsed_json: Any | None = None
            json_repaired = False
            language = str(request.metadata.get("language", ""))
            speculative_escalated = False

            # P2: Gate Deterministico (Zero-LLM Verifier: JSON Schema / Python AST / Delimiters)
            ver = verify_response_deterministically(
                text=result.text,
                response_schema=request.response_schema,
                language=language,
                pipeline_tag=request.pipeline_tag,
            )
            if request.response_schema is not None:
                parsed_json = ver.parsed_json if ver.passed else _extract_json(result.text)
                if not ver.passed and self.config.ollama_enabled:
                    repaired = await self._repair_json_locally(result.text, request.response_schema)
                    if repaired is not None:
                        result.text = json.dumps(repaired, ensure_ascii=False)
                        json_repaired = True
                        ver = verify_response_deterministically(
                            text=result.text,
                            response_schema=request.response_schema,
                            language=language,
                            pipeline_tag=request.pipeline_tag,
                        )
                        parsed_json = ver.parsed_json if ver.passed else repaired

            # P2: Cascading Speculative Escalation com erro exato do verificador
            speculative_enabled = bool(request.metadata.get("speculative_verify", True))
            if (
                speculative_enabled
                and not ver.passed
                and used_tier in (ComplexityTier.TIER_1_LOCAL, ComplexityTier.TIER_2_DEEPSEEK)
            ):
                # Penaliza o braco do tier barato que falhou na verificacao deterministica
                fail_reward = compute_composite_reward(
                    succeeded=True,
                    tier=used_tier,
                    latency_ms=int((time.perf_counter() - started_at) * 1000),
                    cost_usd=float((result.raw_metadata or {}).get("cost_usd", 0.0)),
                    verifier_passed=False,
                    was_escalated_or_retried=True,
                )
                await self.bandit.record_outcome(
                    correlation_id=corr_id,
                    tier=used_tier,
                    features=ctx_features,
                    reward=fail_reward,
                    source="speculative_verifier_fail",
                )
                current_ds_mode = str(exec_request.metadata.get("deepseek_mode", "chat")).lower()
                use_free_reasoner_escalation = (
                    used_tier == ComplexityTier.TIER_2_DEEPSEEK
                    and current_ds_mode != "reasoner"
                    and self.fast_pool.is_ready()
                )
                if use_free_reasoner_escalation:
                    next_tier = ComplexityTier.TIER_2_DEEPSEEK
                    esc_visited: set[ComplexityTier] = set()
                    esc_meta = {**exec_request.metadata, "deepseek_mode": "reasoner"}
                else:
                    next_tier = (
                        ComplexityTier.TIER_2_DEEPSEEK
                        if used_tier == ComplexityTier.TIER_1_LOCAL and self.is_deepseek_ready()
                        else ComplexityTier.TIER_3_FLASH
                    )
                    esc_visited = {used_tier}
                    esc_meta = dict(exec_request.metadata)
                fix_prompt = (
                    f"{exec_request.prompt}\n\n"
                    f"[VERIFICADOR DETERMINISTICO FALHOU ({ver.gate})]: {ver.error_detail}\n"
                    f"Corrija a saida anterior atendendo estritamente ao contrato."
                )
                esc_req = exec_request.model_copy(update={"prompt": fix_prompt, "metadata": esc_meta})
                try:
                    result, provider_type, account_id, used_tier, ledger_id = await self._dispatch_with_failover(
                        request=esc_req,
                        classification=classification,
                        target_tier=next_tier,
                        corr_id=corr_id,
                        started_at=started_at,
                        visited_tiers=esc_visited,
                        diet_tokens_saved=diet_tokens_saved,
                    )
                    speculative_escalated = True
                    ver = verify_response_deterministically(
                        text=result.text,
                        response_schema=request.response_schema,
                        language=language,
                        pipeline_tag=request.pipeline_tag,
                    )
                    if request.response_schema is not None:
                        parsed_json = ver.parsed_json if ver.passed else _extract_json(result.text)
                except Exception:
                    pass

            total_tokens = result.prompt_tokens + result.completion_tokens
            cost_usd = float((result.raw_metadata or {}).get("cost_usd", 0.0))
            est_pro_saved = diet_tokens_saved
            if used_tier == ComplexityTier.TIER_0_DETERMINISTIC:
                est_pro_saved += max(500, classification.estimated_input_tokens + classification.estimated_output_tokens)
            elif used_tier in (ComplexityTier.TIER_1_LOCAL, ComplexityTier.TIER_2_DEEPSEEK):
                est_pro_saved += total_tokens
            elif used_tier == ComplexityTier.TIER_3_FLASH:
                est_pro_saved += int(total_tokens * 0.70)

            latency_ms = int((time.perf_counter() - started_at) * 1000)

            # Atualiza ledger com metadados finais do verificador + diet
            if ledger_id is not None:
                await self.repo.commit_usage(
                    ledger_id,
                    result.prompt_tokens,
                    result.completion_tokens,
                    result.cached_tokens,
                    est_pro_saved,
                    latency_ms,
                    cost_usd=cost_usd,
                    diet_tokens_saved=diet_tokens_saved,
                    verifier_passed=ver.passed if ver.gate != "none" else None,
                )

            # Alimenta Bandit LinUCB com a recompensa observada
            if used_tier != ComplexityTier.TIER_0_DETERMINISTIC:
                obs_reward = compute_composite_reward(
                    succeeded=True,
                    tier=used_tier,
                    latency_ms=latency_ms,
                    cost_usd=cost_usd,
                    verifier_passed=ver.passed if ver.gate != "none" else None,
                    was_escalated_or_retried=speculative_escalated,
                )
                await self.bandit.record_outcome(
                    correlation_id=corr_id,
                    tier=used_tier,
                    features=ctx_features,
                    reward=obs_reward,
                    source="auto_telemetry",
                )

            # So grava em cache (exato + semantico) se passou na verificacao deterministica
            if request.use_cache and result.text and ver.passed:
                ds_mode = str(request.metadata.get("deepseek_mode", "chat")).lower()
                eff_mode = ds_mode if effective_tier == ComplexityTier.TIER_2_DEEPSEEK else None
                await self.cache_manager.put_exact(
                    prompt=request.prompt,
                    system_prompt=request.system_prompt,
                    tier=effective_tier,
                    model_name=result.model_name,
                    response_schema=request.response_schema,
                    response_body=result.text,
                    parsed_json=parsed_json,
                    estimated_tokens=total_tokens,
                    mode=eff_mode,
                )
                await self.semantic_cache.store(
                    prompt=request.prompt,
                    system_prompt=request.system_prompt,
                    tier=effective_tier,
                    model_name=result.model_name,
                    response_schema=request.response_schema,
                    response_body=result.text,
                    parsed_json=parsed_json,
                    estimated_tokens=total_tokens,
                    mode=eff_mode,
                )
                if used_tier != effective_tier:
                    used_mode = ds_mode if used_tier == ComplexityTier.TIER_2_DEEPSEEK else None
                    await self.cache_manager.put_exact(
                        prompt=request.prompt,
                        system_prompt=request.system_prompt,
                        tier=used_tier,
                        model_name=result.model_name,
                        response_schema=request.response_schema,
                        response_body=result.text,
                        parsed_json=parsed_json,
                        estimated_tokens=total_tokens,
                        mode=used_mode,
                    )
                    await self.semantic_cache.store(
                        prompt=request.prompt,
                        system_prompt=request.system_prompt,
                        tier=used_tier,
                        model_name=result.model_name,
                        response_schema=request.response_schema,
                        response_body=result.text,
                        parsed_json=parsed_json,
                        estimated_tokens=total_tokens,
                        mode=used_mode,
                    )

            if request.run_id and request.step_name:
                await self.checkpoint_manager.complete_step(
                    run_id=request.run_id,
                    step_index=request.step_index,
                    step_name=request.step_name,
                    output_payload=result.text,
                    tokens_used=total_tokens,
                )

            self.broadcast(
                {
                    "type": "route_completed",
                    "tier": int(used_tier),
                    "model": result.model_name,
                    "account_id": account_id,
                    "tokens_used": total_tokens,
                    "tokens_saved": est_pro_saved,
                    "diet_tokens_saved": diet_tokens_saved,
                    "verifier_gate": ver.gate,
                    "verifier_passed": ver.passed,
                    "speculative_escalated": speculative_escalated,
                }
            )

            return RouteResponse(
                status="completed",
                response=result.text,
                parsed_json=parsed_json,
                classification=classification,
                metadata=RouteMetadata(
                    correlation_id=corr_id,
                    decision_id=decision_id,
                    tier=used_tier,
                    model=result.model_name,
                    provider=provider_type,
                    account_id=account_id,
                    prompt_tokens=result.prompt_tokens,
                    completion_tokens=result.completion_tokens,
                    cached_tokens=result.cached_tokens,
                    estimated_pro_tokens_saved=est_pro_saved,
                    cache_hit=False,
                    latency_ms=latency_ms,
                    mode=self._mode,
                    reason=classification.reason,
                    json_repaired=json_repaired,
                    cost_usd=cost_usd,
                    diet_tokens_saved=diet_tokens_saved,
                    verifier_gate=ver.gate if ver.gate != "none" else None,
                    verifier_passed=ver.passed if ver.gate != "none" else None,
                    speculative_escalated=speculative_escalated,
                    bandit_used=bandit_used,
                    secrets_redacted=secrets_redacted,
                ),
            )
        except Exception as exc:
            if effective_tier != ComplexityTier.TIER_0_DETERMINISTIC:
                try:
                    await self.bandit.record_outcome(
                        correlation_id=corr_id,
                        tier=effective_tier,
                        features=ctx_features,
                        reward=0.0,
                        source="provider_failure",
                    )
                except Exception:
                    pass
            if request.run_id and request.step_name:
                await self.checkpoint_manager.fail_step(
                    run_id=request.run_id,
                    step_index=request.step_index,
                    step_name=request.step_name,
                    error_trace=str(exc),
                )
            raise

    async def _dispatch_with_failover(
        self,
        request: RouteRequest,
        classification: ClassificationResult,
        target_tier: ComplexityTier,
        corr_id: str,
        started_at: float,
        visited_tiers: set[ComplexityTier] | None = None,
        diet_tokens_saved: int = 0,
    ) -> tuple[ProviderResult, ProviderType, str | None, ComplexityTier, int | None]:
        visited = set(visited_tiers) if visited_tiers else set()
        if target_tier in visited:
            raise ProviderError(
                f"Ciclo de failover evitado no tier {int(target_tier)} (visitados: {sorted(int(t) for t in visited)})."
            )
        visited.add(target_tier)

        # Tier 0: Deterministico (0 tokens)
        if target_tier == ComplexityTier.TIER_0_DETERMINISTIC:
            res = await self.deterministic.execute(
                script_key=classification.script_key,
                prompt=request.prompt,
                metadata=request.metadata,
            )
            ledger_id = await self.repo.reserve_usage(
                corr_id, None, target_tier, res.model_name, 0, 0
            )
            await self.repo.commit_usage(
                ledger_id, 0, 0, 0, max(500, classification.estimated_input_tokens),
                int((time.perf_counter() - started_at) * 1000),
                diet_tokens_saved=diet_tokens_saved,
            )
            return res, ProviderType.DETERMINISTIC, None, target_tier, ledger_id

        # Tier 1: Ollama Local (com fallback seguro para Tier 2 DeepSeek ou Tier 3 Flash)
        if target_tier == ComplexityTier.TIER_1_LOCAL:
            if self.config.ollama_enabled and await self.ollama.is_online():
                model_name = self.config.tier1_ollama_model
                ledger_id = await self.repo.reserve_usage(
                    corr_id, None, target_tier, model_name,
                    classification.estimated_input_tokens, classification.estimated_output_tokens,
                )
                try:
                    async with self._provider_semaphores["ollama"]:
                        res = await self.ollama.generate(
                            prompt=request.prompt,
                            model_name=model_name,
                            system_prompt=request.system_prompt,
                            response_schema=request.response_schema,
                        )
                    total = res.prompt_tokens + res.completion_tokens
                    await self.repo.commit_usage(
                        ledger_id, res.prompt_tokens, res.completion_tokens, 0, total,
                        int((time.perf_counter() - started_at) * 1000),
                        diet_tokens_saved=diet_tokens_saved,
                    )
                    return res, ProviderType.OLLAMA, None, target_tier, ledger_id
                except Exception as exc:
                    await self.repo.release_usage(
                        ledger_id, error_code=type(exc).__name__, error_message=str(exc)
                    )
            target_tier = (
                ComplexityTier.TIER_2_DEEPSEEK
                if self.is_deepseek_ready() and ComplexityTier.TIER_2_DEEPSEEK not in visited
                else ComplexityTier.TIER_3_FLASH
            )
            visited.add(target_tier)

        # Tier 2: Fast OpenAI-Compatible Pool (Groq/Cerebras/NVIDIA NIM/OpenRouter/DeepSeek API) -> fallback OpenCode CLI
        if target_tier == ComplexityTier.TIER_2_DEEPSEEK:
            ds_mode = str(request.metadata.get("deepseek_mode", "chat")).lower()

            # 2a. Preferencia absoluta pelo Fast HTTP Pool (sub-segundo a 2s, failover 429 automatico)
            if self.fast_pool.is_ready():
                preferred_ep = request.metadata.get("preferred_fast_endpoint")
                model_override = request.metadata.get("fast_pool_model")
                ledger_id = await self.repo.reserve_usage(
                    corr_id, None, target_tier, "fast_pool:auto",
                    classification.estimated_input_tokens, classification.estimated_output_tokens,
                )
                try:
                    async with self._provider_semaphores["deepseek"]:
                        res = await self.fast_pool.generate(
                            prompt=request.prompt,
                            system_prompt=request.system_prompt,
                            response_schema=request.response_schema,
                            mode=ds_mode,
                            preferred_endpoint_id=str(preferred_ep) if preferred_ep else None,
                            model_override=str(model_override) if model_override else None,
                        )
                    total = res.prompt_tokens + res.completion_tokens
                    cost_usd = float((res.raw_metadata or {}).get("cost_usd", 0.0))
                    await self.repo.commit_usage(
                        ledger_id, res.prompt_tokens, res.completion_tokens,
                        res.cached_tokens, total,
                        int((time.perf_counter() - started_at) * 1000),
                        cost_usd=cost_usd,
                        diet_tokens_saved=diet_tokens_saved,
                        model_name=res.model_name,
                    )
                    return res, ProviderType.DEEPSEEK_API, None, target_tier, ledger_id
                except Exception as exc:
                    await self.repo.release_usage(
                        ledger_id, error_code=type(exc).__name__, error_message=str(exc)
                    )

            # 2b. Fallback legado: DeepSeek API direta ou OpenCode CLI
            if self.config.deepseek_enabled:
                ds_provider = self._build_deepseek_provider()
                can_run = (
                    ds_provider.is_available()
                    if isinstance(ds_provider, OpenCodeCLIProvider)
                    else getattr(ds_provider, "is_configured", lambda: True)()
                )
                if can_run:
                    ds_model = (
                        self.config.deepseek_reasoner_model
                        if ds_mode == "reasoner"
                        else self.config.deepseek_chat_model
                    )
                    ledger_id = await self.repo.reserve_usage(
                        corr_id, None, target_tier, ds_model,
                        classification.estimated_input_tokens, classification.estimated_output_tokens,
                    )
                    try:
                        async with self._provider_semaphores["deepseek"]:
                            res = await ds_provider.generate(
                                prompt=request.prompt,
                                model_name=ds_model,
                                system_prompt=request.system_prompt,
                                response_schema=request.response_schema,
                            )
                        total = res.prompt_tokens + res.completion_tokens
                        cost_usd = float((res.raw_metadata or {}).get("cost_usd", 0.0))
                        await self.repo.commit_usage(
                            ledger_id, res.prompt_tokens, res.completion_tokens,
                            res.cached_tokens, total,
                            int((time.perf_counter() - started_at) * 1000),
                            cost_usd=cost_usd,
                            diet_tokens_saved=diet_tokens_saved,
                        )
                        prov_type = (
                            ProviderType.OPENCODE_CLI
                            if isinstance(ds_provider, OpenCodeCLIProvider)
                            else ProviderType.DEEPSEEK_API
                        )
                        return res, prov_type, None, target_tier, ledger_id
                    except Exception as exc:
                        await self.repo.release_usage(
                            ledger_id, error_code=type(exc).__name__, error_message=str(exc)
                        )
            # Failover controlado: Ollama se curto, online e ainda nao visitado
            if (
                ComplexityTier.TIER_1_LOCAL not in visited
                and classification.estimated_input_tokens <= 400
                and self.config.ollama_enabled
                and await self.ollama.is_online()
            ):
                return await self._dispatch_with_failover(
                    request, classification, ComplexityTier.TIER_1_LOCAL, corr_id, started_at, visited, diet_tokens_saved
                )
            target_tier = ComplexityTier.TIER_3_FLASH
            visited.add(target_tier)

        # Tier 3 (Gemini Flash) ou Tier 4 (Gemini Pro) com failover entre Conta A e Conta B
        model_name = (
            self.config.tier3_gemini_model
            if target_tier == ComplexityTier.TIER_3_FLASH
            else self.config.tier4_gemini_model
        )
        excluded: set[str] = set()
        last_error: Exception | None = None

        for _ in range(max(2, len(self.config.accounts))):
            try:
                acc_tel, ledger_id = await self.quota_manager.select_and_reserve(
                    correlation_id=corr_id,
                    tier=target_tier,
                    model_name=model_name,
                    estimated_prompt_tokens=classification.estimated_input_tokens,
                    estimated_completion_tokens=classification.estimated_output_tokens,
                    exclude_accounts=excluded,
                    force_account_id=request.force_account_id,
                    allowed_providers={ProviderType.GEMINI_API, ProviderType.GEMINI_CLI},
                )
            except QuotaExhaustedError as exc:
                last_error = exc
                break

            acc_cfg = self._find_account_config(acc_tel.account_id)
            provider = self._build_gemini_provider(acc_cfg)
            remote_cache_id: str | None = None

            if isinstance(provider, GeminiAPIProvider) and request.system_prompt:
                remote_cache_id = await self.cache_manager.get_or_create_remote_context_cache(
                    provider=provider,
                    account_id=acc_cfg.account_id,
                    model_name=model_name,
                    system_prompt=request.system_prompt,
                )

            try:
                async with self._provider_semaphores["gemini"]:
                    res = await provider.generate(
                        prompt=request.prompt,
                        model_name=model_name,
                        system_prompt=request.system_prompt,
                        response_schema=request.response_schema,
                        remote_cache_id=remote_cache_id,
                    )
                total = res.prompt_tokens + res.completion_tokens
                saved = int(total * 0.70) if target_tier == ComplexityTier.TIER_3_FLASH else 0
                await self.repo.commit_usage(
                    ledger_id, res.prompt_tokens, res.completion_tokens,
                    res.cached_tokens, saved, int((time.perf_counter() - started_at) * 1000),
                    diet_tokens_saved=diet_tokens_saved,
                )
                # Fecha disjuntor adaptativo (HALF_OPEN -> CLOSED) e zera falhas consecutivas
                await self.quota_manager.record_success(acc_cfg.account_id)
                return res, acc_cfg.provider_type, acc_cfg.account_id, target_tier, ledger_id
            except RateLimitError as exc:
                await self.repo.release_usage(
                    ledger_id, error_code="RATE_LIMIT_429", error_message=str(exc)
                )
                await self.quota_manager.trip_circuit_breaker(acc_cfg.account_id)
                excluded.add(acc_cfg.account_id)
                last_error = exc
                self.broadcast(
                    {
                        "type": "failover_429",
                        "account_id": acc_cfg.account_id,
                        "message": f"429 na {acc_cfg.label}; migrando para outra conta.",
                    }
                )
            except Exception as exc:
                await self.repo.release_usage(
                    ledger_id, error_code=type(exc).__name__, error_message=str(exc)
                )
                excluded.add(acc_cfg.account_id)
                last_error = exc

        # Politica de downgrade gracioso se todas as contas falharem em Tier 4
        policy = (self.config.routing_rules or {}).get("exhaustion_policy", {})
        if (
            target_tier == ComplexityTier.TIER_4_PRO
            and ComplexityTier.TIER_3_FLASH not in visited
            and policy.get("allow_downgrade_to_tier3", True)
        ):
            return await self._dispatch_with_failover(
                request, classification, ComplexityTier.TIER_3_FLASH, corr_id, started_at, visited, diet_tokens_saved
            )
        if (
            target_tier == ComplexityTier.TIER_3_FLASH
            and ComplexityTier.TIER_2_DEEPSEEK not in visited
            and policy.get("allow_downgrade_to_tier2", True)
            and self.is_deepseek_ready()
        ):
            downgraded_req = request
            if (
                ComplexityTier.TIER_4_PRO in visited
                and "deepseek_mode" not in (request.metadata or {})
            ):
                downgraded_req = request.model_copy(
                    update={"metadata": {**(request.metadata or {}), "deepseek_mode": "reasoner"}}
                )
            return await self._dispatch_with_failover(
                downgraded_req, classification, ComplexityTier.TIER_2_DEEPSEEK, corr_id, started_at, visited, diet_tokens_saved
            )
        if (
            ComplexityTier.TIER_1_LOCAL not in visited
            and policy.get("allow_downgrade_to_tier1", False)
            and self.config.ollama_enabled
        ):
            if await self.ollama.is_online():
                return await self._dispatch_with_failover(
                    request, classification, ComplexityTier.TIER_1_LOCAL, corr_id, started_at, visited, diet_tokens_saved
                )

        raise ProviderError(
            f"Nao foi possivel concluir a requisicao em nenhuma conta disponivel: {last_error}"
        )

    async def _repair_json_locally(
        self, broken_text: str, schema: dict[str, Any]
    ) -> Any | None:
        if not await self.ollama.is_online():
            return None
        prompt = (
            "Corrija a sintaxe JSON do texto abaixo sem alterar o conteudo. "
            "Retorne APENAS o JSON valido.\n\n"
            f"ESQUEMA:\n{json.dumps(schema, ensure_ascii=False)}\n\n"
            f"TEXTO QUEBRADO:\n{broken_text[:3000]}"
        )
        try:
            repaired = await self.ollama.generate(
                prompt=prompt,
                model_name=self.config.tier1_ollama_model,
                response_schema=schema,
            )
            return _extract_json(repaired.text)
        except Exception:
            return None

    def _provider_type_for_tier(self, tier: ComplexityTier) -> ProviderType:
        if tier == ComplexityTier.TIER_0_DETERMINISTIC:
            return ProviderType.DETERMINISTIC
        if tier == ComplexityTier.TIER_1_LOCAL:
            return ProviderType.OLLAMA
        if tier == ComplexityTier.TIER_2_DEEPSEEK:
            return self.config.deepseek_mode
        return ProviderType.GEMINI_API
