from __future__ import annotations

import json
import random
import re
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

from omnirouter.providers.base import (
    ProviderError,
    ProviderResult,
    RateLimitError,
    estimate_tokens,
)
from omnirouter.providers.deepseek_provider import estimate_deepseek_cost_usd

_THINK_BLOCK_RE = re.compile(r"<think>(.*?)</think>", re.DOTALL | re.IGNORECASE)


def _extract_text_and_reasoning(message: dict[str, Any]) -> tuple[str, str | None]:
    """Extrai texto limpo e rastro de raciocinio (reasoning_content / <think>) para nao quebrar verificadores AST/JSON."""
    raw_content = str(message.get("content") or "")
    reasoning = message.get("reasoning_content") or message.get("reasoning")
    reasoning_parts: list[str] = []
    if isinstance(reasoning, str) and reasoning.strip():
        reasoning_parts.append(reasoning.strip())

    if "<think>" in raw_content.lower():
        for match in _THINK_BLOCK_RE.findall(raw_content):
            if match.strip():
                reasoning_parts.append(match.strip())
        cleaned = _THINK_BLOCK_RE.sub("", raw_content).strip()
        if cleaned:
            raw_content = cleaned
    else:
        raw_content = raw_content.strip()

    combined_reasoning = "\n\n".join(reasoning_parts) if reasoning_parts else None
    if not raw_content and combined_reasoning:
        raw_content = combined_reasoning
    return raw_content, combined_reasoning


@dataclass
class FastPoolEndpointConfig:
    endpoint_id: str
    label: str
    base_url: str
    api_key_env: str
    default_model: str
    reasoner_model: str | None = None
    reasoner_fallback_models: tuple[str, ...] = ()
    is_free_tier: bool = True
    priority_weight: int = 10
    reasoner_priority_weight: int | None = None
    extra_headers: dict[str, str] = field(default_factory=dict)
    enabled: bool = True
    signup_hint: str = ""


# Perfis padrao de alta velocidade / tier gratis (ativados automaticamente se a chave existir no cofre/.env)
DEFAULT_FAST_POOL_PROFILES: tuple[FastPoolEndpointConfig, ...] = (
    FastPoolEndpointConfig(
        endpoint_id="groq",
        label="Groq LPU (Gratis — 300+ tok/s)",
        base_url="https://api.groq.com/openai/v1",
        api_key_env="GROQ_API_KEY",
        default_model="qwen/qwen3.8-27b",
        reasoner_model="openai/gpt-oss-120b",
        is_free_tier=True,
        priority_weight=1,
        reasoner_priority_weight=3,
        signup_hint="console.groq.com/keys",
    ),
    FastPoolEndpointConfig(
        endpoint_id="nvidia_nim",
        label="NVIDIA NIM — Poolside Laguna + Nemotron 3 Ultra 550B (Gratis)",
        base_url="https://integrate.api.nvidia.com/v1",
        api_key_env="NVIDIA_API_KEY",
        default_model="poolside/laguna-xs-2.1",
        reasoner_model="nvidia/nemotron-3-ultra-550b-a55b",
        reasoner_fallback_models=("nvidia/nemotron-3.5-super-vl-120b-a12b",),
        is_free_tier=True,
        priority_weight=2,
        reasoner_priority_weight=1,
        signup_hint="build.nvidia.com",
    ),
    FastPoolEndpointConfig(
        endpoint_id="google_aistudio",
        label="Google AI Studio (Gemini Flash Gratis — 1M ctx)",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        api_key_env="GOOGLE_AISTUDIO_API_KEY",
        default_model="gemini-flash-lite-latest",
        reasoner_model="gemini-3-flash-preview",
        is_free_tier=True,
        priority_weight=3,
        reasoner_priority_weight=4,
        signup_hint="aistudio.google.com/apikey",
    ),
    FastPoolEndpointConfig(
        endpoint_id="openrouter_free",
        label="OpenRouter (:free + Nemotron 3 Ultra 550B)",
        base_url="https://openrouter.ai/api/v1",
        api_key_env="OPENROUTER_API_KEY",
        default_model="openrouter/free",
        reasoner_model="nvidia/nemotron-3-ultra-550b-a55b:free",
        reasoner_fallback_models=("openrouter/free",),
        is_free_tier=True,
        priority_weight=4,
        reasoner_priority_weight=2,
        extra_headers={
            "HTTP-Referer": "https://github.com/TokenPulse",
            "X-Title": "TokenPulse Local Control Plane",
        },
        signup_hint="openrouter.ai/keys",
    ),
    FastPoolEndpointConfig(
        endpoint_id="deepseek_api",
        label="DeepSeek API Direta (V3/R1 Pay-as-you-go)",
        base_url="https://api.deepseek.com/v1",
        api_key_env="DEEPSEEK_API_KEY",
        default_model="deepseek-chat",
        reasoner_model="deepseek-reasoner",
        is_free_tier=False,
        priority_weight=5,
        signup_hint="platform.deepseek.com",
    ),
    FastPoolEndpointConfig(
        endpoint_id="cerebras",
        label="Cerebras Inference (Trial $5 / Pay-as-you-go)",
        base_url="https://api.cerebras.ai/v1",
        api_key_env="CEREBRAS_API_KEY",
        default_model="llama-3.3-70b",
        reasoner_model="llama-3.3-70b",
        is_free_tier=False,
        priority_weight=6,
        signup_hint="cloud.cerebras.ai (requer cartao)",
    ),
)


@dataclass
class _EndpointRuntimeState:
    consecutive_failures: int = 0
    cooldown_until: float = 0.0
    ema_latency_ms: float = 1200.0
    success_count: int = 0
    rate_limit_count: int = 0
    error_count: int = 0
    last_error: str | None = None
    model_deprecated: bool = False
    deprecated_model_id: str | None = None
    deprecated_models: set[str] = field(default_factory=set)


class OpenAICompatiblePoolProvider:
    """Pool HTTP keep-alive OpenAI-compativel (Groq, Cerebras, NVIDIA NIM, OpenRouter, DeepSeek) com failover 429 e EMA de latencia."""

    def __init__(
        self,
        secrets: Any,
        profiles: list[FastPoolEndpointConfig] | None = None,
        timeout_seconds: int = 90,
        base_cooldown_seconds: int = 45,
    ):
        self.secrets = secrets
        self.profiles: list[FastPoolEndpointConfig] = (
            list(profiles) if profiles is not None else list(DEFAULT_FAST_POOL_PROFILES)
        )
        self.timeout_seconds = timeout_seconds
        self.base_cooldown_seconds = base_cooldown_seconds
        self._states: dict[str, _EndpointRuntimeState] = {
            p.endpoint_id: _EndpointRuntimeState() for p in self.profiles
        }
        self._client: httpx.AsyncClient | None = None

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                timeout=self.timeout_seconds,
                limits=httpx.Limits(max_connections=24, max_keepalive_connections=8),
            )
        return self._client

    async def aclose(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
            self._client = None

    def _api_key_for(self, ep: FastPoolEndpointConfig) -> str:
        val = self.secrets.get(ep.api_key_env) if self.secrets is not None else None
        return (val or "").strip()

    def is_endpoint_configured(self, ep: FastPoolEndpointConfig) -> bool:
        return ep.enabled and len(self._api_key_for(ep)) > 8

    def configured_endpoints(self) -> list[FastPoolEndpointConfig]:
        return [ep for ep in self.profiles if self.is_endpoint_configured(ep)]

    def is_ready(self) -> bool:
        return len(self.configured_endpoints()) > 0

    def _rank_candidates(
        self, mode: str = "chat", exclude: set[str] | None = None
    ) -> list[FastPoolEndpointConfig]:
        now = time.monotonic()
        excluded = exclude or set()
        ready: list[FastPoolEndpointConfig] = []

        for ep in self.configured_endpoints():
            if ep.endpoint_id in excluded:
                continue
            st = self._states.setdefault(ep.endpoint_id, _EndpointRuntimeState())
            if st.model_deprecated:
                continue
            if st.cooldown_until > now:
                continue
            ready.append(ep)

        def score(ep: FastPoolEndpointConfig) -> tuple[int, int, float]:
            st = self._states.setdefault(ep.endpoint_id, _EndpointRuntimeState())
            # Para modo reasoner, prioriza DeepSeek se configurado; entre provedores gratis prioriza Nemotron 3 Ultra 550B
            if mode == "reasoner" and ep.endpoint_id == "deepseek_api":
                return (0, 0, st.ema_latency_ms)
            free_rank = 0 if ep.is_free_tier else 1
            weight = (
                ep.reasoner_priority_weight
                if mode == "reasoner" and ep.reasoner_priority_weight is not None
                else ep.priority_weight
            )
            return (free_rank, weight, st.ema_latency_ms)

        ready.sort(key=score)
        return ready

    def _trip_cooldown(self, endpoint_id: str, reason: str, is_rate_limit: bool) -> None:
        st = self._states.setdefault(endpoint_id, _EndpointRuntimeState())
        st.consecutive_failures += 1
        if is_rate_limit:
            st.rate_limit_count += 1
        else:
            st.error_count += 1
        st.last_error = reason[:240]
        exp_sec = min(1800.0, self.base_cooldown_seconds * (2 ** min(st.consecutive_failures - 1, 5)))
        jitter = random.uniform(0.85, 1.15)
        st.cooldown_until = time.monotonic() + max(15.0, exp_sec * jitter)

    def _mark_deprecated(self, endpoint_id: str, model_name: str, reason: str) -> None:
        st = self._states.setdefault(endpoint_id, _EndpointRuntimeState())
        st.model_deprecated = True
        st.deprecated_model_id = model_name
        st.deprecated_models.add(model_name)
        st.error_count += 1
        st.last_error = f"MODEL_DEPRECATED ({model_name}): {reason[:200]}"

    def reset_endpoint_state(self, endpoint_id: str) -> None:
        self._states[endpoint_id] = _EndpointRuntimeState()

    def _record_success(self, endpoint_id: str, latency_ms: float) -> None:
        st = self._states.setdefault(endpoint_id, _EndpointRuntimeState())
        st.consecutive_failures = 0
        st.cooldown_until = 0.0
        st.model_deprecated = False
        st.deprecated_model_id = None
        st.success_count += 1
        st.last_error = None
        # Media movel exponencial (alpha=0.3) para favorecer provedores mais rapidos
        st.ema_latency_ms = round(0.7 * st.ema_latency_ms + 0.3 * max(50.0, latency_ms), 1)

    def _candidate_models_for(
        self,
        ep: FastPoolEndpointConfig,
        mode: str,
        model_override: str | None = None,
    ) -> list[str]:
        if model_override and model_override.strip():
            return [model_override.strip()]
        if mode != "reasoner":
            return [ep.default_model]
        raw_list = [ep.reasoner_model or ep.default_model, *ep.reasoner_fallback_models]
        deduped: list[str] = []
        for m in raw_list:
            if m and m not in deduped:
                deduped.append(m)
        st = self._states.setdefault(ep.endpoint_id, _EndpointRuntimeState())
        active = [m for m in deduped if m not in st.deprecated_models]
        return active if active else deduped

    async def generate(
        self,
        prompt: str,
        system_prompt: str | None = None,
        response_schema: dict[str, Any] | None = None,
        mode: str = "chat",
        preferred_endpoint_id: str | None = None,
        model_override: str | None = None,
    ) -> ProviderResult:
        candidates = self._rank_candidates(mode=mode)
        if preferred_endpoint_id:
            candidates.sort(key=lambda ep: 0 if ep.endpoint_id == preferred_endpoint_id else 1)

        if not candidates:
            raise ProviderError(
                "Nenhum provedor configurado ou disponivel no Fast Pool (todos ausentes ou em cooldown)."
            )

        last_err: Exception | None = None
        for ep in candidates:
            try:
                override_for_ep = (
                    model_override
                    if (model_override and (not preferred_endpoint_id or ep.endpoint_id == preferred_endpoint_id))
                    else None
                )
                return await self._call_endpoint(
                    ep=ep,
                    prompt=prompt,
                    system_prompt=system_prompt,
                    response_schema=response_schema,
                    mode=mode,
                    model_override=override_for_ep,
                )
            except RateLimitError as exc:
                self._trip_cooldown(ep.endpoint_id, str(exc), is_rate_limit=True)
                last_err = exc
            except Exception as exc:
                st = self._states.setdefault(ep.endpoint_id, _EndpointRuntimeState())
                if not st.model_deprecated:
                    self._trip_cooldown(ep.endpoint_id, str(exc), is_rate_limit=False)
                last_err = exc

        raise ProviderError(f"Todos os endpoints do Fast Pool falharam: {last_err}")

    async def _call_endpoint(
        self,
        *,
        ep: FastPoolEndpointConfig,
        prompt: str,
        system_prompt: str | None,
        response_schema: dict[str, Any] | None,
        mode: str,
        model_override: str | None = None,
    ) -> ProviderResult:
        api_key = self._api_key_for(ep)
        if len(api_key) <= 8:
            raise ProviderError(f"{ep.api_key_env} nao configurada.")

        candidate_models = self._candidate_models_for(ep, mode=mode, model_override=model_override)
        st = self._states.setdefault(ep.endpoint_id, _EndpointRuntimeState())

        messages: list[dict[str, str]] = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        if response_schema is not None:
            schema_note = (
                "Responda APENAS com JSON valido aderente a este esquema:\n"
                + json.dumps(response_schema, ensure_ascii=False)
            )
            messages.append({"role": "system", "content": schema_note})
        messages.append({"role": "user", "content": prompt})

        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            **ep.extra_headers,
        }

        client = self._get_client()
        fallback_from: str | None = None
        last_exc: Exception | None = None

        for idx, model_name in enumerate(candidate_models):
            has_next = idx + 1 < len(candidate_models)
            body: dict[str, Any] = {
                "model": model_name,
                "messages": messages,
            }
            if "kimi-k3" in model_name:
                body["reasoning_effort"] = "low"
            if "nemotron-3-ultra" in model_name.lower() and ep.endpoint_id == "nvidia_nim":
                # Recomendacao oficial NVIDIA NIM: garante content nao-vazio e desliga thinking quando JSON estrito e exigido
                body["chat_template_kwargs"] = {
                    "enable_thinking": response_schema is None and mode == "reasoner",
                    "force_nonempty_content": True,
                }
            if (
                response_schema is not None
                and ep.endpoint_id in ("groq", "cerebras", "deepseek_api")
                and model_name != "deepseek-reasoner"
            ):
                body["response_format"] = {"type": "json_object"}

            t0 = time.perf_counter()
            resp = await client.post(
                f"{ep.base_url.rstrip('/')}/chat/completions",
                headers=headers,
                json=body,
            )
            elapsed_ms = (time.perf_counter() - t0) * 1000.0

            if resp.status_code == 429:
                rl_err = RateLimitError(f"{ep.endpoint_id} retornou 429: {resp.text[:220]}")
                if has_next:
                    fallback_from = fallback_from or model_name
                    last_exc = rl_err
                    continue
                raise rl_err
            if resp.status_code in (404, 410):
                st.deprecated_models.add(model_name)
                dep_err = ProviderError(
                    f"{ep.endpoint_id} modelo aposentado/indisponivel (HTTP {resp.status_code}): {resp.text[:220]}"
                )
                if has_next:
                    fallback_from = fallback_from or model_name
                    last_exc = dep_err
                    continue
                if mode != "reasoner" or model_name == ep.default_model:
                    self._mark_deprecated(ep.endpoint_id, model_name, resp.text[:220])
                raise dep_err
            if resp.status_code >= 400:
                body_snippet = resp.text[:260]
                is_transient_model_error = (
                    resp.status_code >= 500
                    or (resp.status_code == 400 and "degraded" in body_snippet.lower())
                )
                http_err = ProviderError(
                    f"{ep.endpoint_id} erro HTTP {resp.status_code}: {body_snippet}"
                )
                if has_next and is_transient_model_error:
                    fallback_from = fallback_from or model_name
                    last_exc = http_err
                    continue
                raise http_err

            data = resp.json()
            choices = data.get("choices") or []
            if not choices:
                empty_err = ProviderError(f"{ep.endpoint_id} retornou resposta sem choices.")
                if has_next:
                    fallback_from = fallback_from or model_name
                    last_exc = empty_err
                    continue
                raise empty_err

            msg = choices[0].get("message") or {}
            text, reasoning_content = _extract_text_and_reasoning(msg)
            usage = data.get("usage") or {}
            prompt_tokens = int(usage.get("prompt_tokens") or estimate_tokens(prompt))
            completion_tokens = int(usage.get("completion_tokens") or estimate_tokens(text))
            cached_tokens = int(usage.get("prompt_cache_hit_tokens") or 0)

            cost_usd = (
                estimate_deepseek_cost_usd(model_name, prompt_tokens, completion_tokens, cached_tokens)
                if ep.endpoint_id == "deepseek_api"
                else 0.0
            )

            self._record_success(ep.endpoint_id, elapsed_ms)

            raw_meta: dict[str, Any] = {
                "cost_usd": cost_usd,
                "provider": ep.endpoint_id,
                "is_free_tier": ep.is_free_tier,
                "endpoint_latency_ms": int(elapsed_ms),
            }
            if reasoning_content:
                raw_meta["reasoning_content"] = reasoning_content[:4000]
            if fallback_from:
                raw_meta["fallback_from"] = fallback_from

            return ProviderResult(
                text=text,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                cached_tokens=cached_tokens,
                model_name=f"{ep.endpoint_id}:{model_name}",
                raw_metadata=raw_meta,
            )

        raise last_exc or ProviderError(f"{ep.endpoint_id} sem modelos candidatos disponiveis.")

    async def probe_all_configured(self) -> list[dict[str, Any]]:
        """Executa sonda rapida (1 micro-prompt) em cada endpoint configurado para verificar saude e latencia real."""
        results: list[dict[str, Any]] = []
        for ep in self.configured_endpoints():
            self.reset_endpoint_state(ep.endpoint_id)
            t0 = time.perf_counter()
            try:
                res = await self._call_endpoint(
                    ep=ep,
                    prompt="Responda apenas com a palavra: OK",
                    system_prompt=None,
                    response_schema=None,
                    mode="chat",
                )
                ms = int((time.perf_counter() - t0) * 1000)
                results.append(
                    {
                        "endpoint_id": ep.endpoint_id,
                        "ok": True,
                        "model": res.model_name,
                        "latency_ms": ms,
                        "state": "READY",
                        "error": None,
                    }
                )
            except RateLimitError as exc:
                self._trip_cooldown(ep.endpoint_id, str(exc), is_rate_limit=True)
                ms = int((time.perf_counter() - t0) * 1000)
                results.append(
                    {
                        "endpoint_id": ep.endpoint_id,
                        "ok": False,
                        "model": ep.default_model,
                        "latency_ms": ms,
                        "state": "COOLDOWN",
                        "error": str(exc)[:200],
                    }
                )
            except Exception as exc:
                st = self._states.setdefault(ep.endpoint_id, _EndpointRuntimeState())
                if not st.model_deprecated:
                    self._trip_cooldown(ep.endpoint_id, str(exc), is_rate_limit=False)
                ms = int((time.perf_counter() - t0) * 1000)
                results.append(
                    {
                        "endpoint_id": ep.endpoint_id,
                        "ok": False,
                        "model": ep.default_model,
                        "latency_ms": ms,
                        "state": "MODEL_DEPRECATED" if st.model_deprecated else "COOLDOWN",
                        "error": str(exc)[:200],
                    }
                )
        return results

    def get_status(self) -> dict[str, Any]:
        now = time.monotonic()
        endpoints = []
        configured_count = 0
        for ep in self.profiles:
            configured = self.is_endpoint_configured(ep)
            if configured:
                configured_count += 1
            st = self._states.setdefault(ep.endpoint_id, _EndpointRuntimeState())
            cooldown_rem = max(0, int(round(st.cooldown_until - now)))
            if not configured:
                state_str = "UNCONFIGURED"
            elif st.model_deprecated:
                state_str = "MODEL_DEPRECATED"
            elif cooldown_rem > 0:
                state_str = "COOLDOWN"
            else:
                state_str = "READY"
            endpoints.append(
                {
                    "endpoint_id": ep.endpoint_id,
                    "label": ep.label,
                    "base_url": ep.base_url,
                    "api_key_env": ep.api_key_env,
                    "default_model": ep.default_model,
                    "reasoner_model": ep.reasoner_model,
                    "reasoner_fallback_models": list(ep.reasoner_fallback_models),
                    "is_free_tier": ep.is_free_tier,
                    "configured": configured,
                    "state": state_str,
                    "cooldown_remaining_s": cooldown_rem,
                    "ema_latency_ms": st.ema_latency_ms,
                    "success_count": st.success_count,
                    "rate_limit_count": st.rate_limit_count,
                    "error_count": st.error_count,
                    "last_error": st.last_error,
                    "deprecated_models": sorted(st.deprecated_models),
                    "signup_hint": ep.signup_hint,
                }
            )
        return {
            "ready": configured_count > 0,
            "configured_count": configured_count,
            "total_profiles": len(self.profiles),
            "endpoints": endpoints,
        }
