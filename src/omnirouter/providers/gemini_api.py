from __future__ import annotations

import asyncio
import json
from typing import Any

from omnirouter.providers.base import (
    BaseLLMProvider,
    ProviderError,
    ProviderResult,
    RateLimitError,
    estimate_tokens,
)


def _is_rate_limit_exception(exc: Exception) -> bool:
    msg = str(exc).upper()
    return any(
        marker in msg
        for marker in ("429", "RESOURCE_EXHAUSTED", "QUOTA", "RATE LIMIT", "TOO MANY REQUESTS")
    )


class GeminiAPIProvider(BaseLLMProvider):
    """Adapter Google GenAI API (google-genai) com suporte a JSON Mode e Context Caching."""

    def __init__(self, api_key: str):
        self.api_key = api_key

    def _call_sync(
        self,
        prompt: str,
        model_name: str,
        system_prompt: str | None,
        response_schema: dict[str, Any] | None,
        remote_cache_id: str | None,
    ) -> ProviderResult:
        if not self.api_key:
            raise ProviderError("API Key da conta Gemini nao configurada.")
        try:
            from google import genai  # type: ignore
            from google.genai import types  # type: ignore
        except ImportError as exc:
            raise ProviderError(
                "Pacote 'google-genai' nao instalado. Execute install.bat para reparar."
            ) from exc

        client = genai.Client(api_key=self.api_key)
        config_kwargs: dict[str, Any] = {}
        if system_prompt and not remote_cache_id:
            config_kwargs["system_instruction"] = system_prompt
        if remote_cache_id:
            config_kwargs["cached_content"] = remote_cache_id
        if response_schema is not None:
            config_kwargs["response_mime_type"] = "application/json"
            prompt = (
                f"{prompt}\n\nRetorne APENAS JSON valido conforme o esquema:\n"
                f"{json.dumps(response_schema, ensure_ascii=False)}"
            )

        gen_config = types.GenerateContentConfig(**config_kwargs) if config_kwargs else None

        try:
            resp = client.models.generate_content(
                model=model_name,
                contents=prompt,
                config=gen_config,
            )
        except Exception as exc:
            if _is_rate_limit_exception(exc):
                raise RateLimitError(f"Gemini API Rate Limit (429): {exc}") from exc
            raise ProviderError(f"Erro na chamada Gemini API: {exc}") from exc

        text = getattr(resp, "text", None) or ""
        usage = getattr(resp, "usage_metadata", None)
        p_tokens = int(getattr(usage, "prompt_token_count", 0) or estimate_tokens(prompt))
        c_tokens = int(getattr(usage, "candidates_token_count", 0) or estimate_tokens(text))
        cached_tokens = int(getattr(usage, "cached_content_token_count", 0) or 0)

        return ProviderResult(
            text=text.strip(),
            prompt_tokens=p_tokens,
            completion_tokens=c_tokens,
            cached_tokens=cached_tokens,
            model_name=model_name,
        )

    async def generate(
        self,
        prompt: str,
        model_name: str,
        system_prompt: str | None = None,
        response_schema: dict[str, Any] | None = None,
        remote_cache_id: str | None = None,
    ) -> ProviderResult:
        return await asyncio.to_thread(
            self._call_sync,
            prompt,
            model_name,
            system_prompt,
            response_schema,
            remote_cache_id,
        )

    def _create_cache_sync(
        self, model_name: str, system_prompt: str, ttl_seconds: int = 3600
    ) -> tuple[str, int] | None:
        if not self.api_key:
            return None
        try:
            from google import genai  # type: ignore
            from google.genai import types  # type: ignore

            client = genai.Client(api_key=self.api_key)
            cache = client.caches.create(
                model=model_name,
                config=types.CreateCachedContentConfig(
                    system_instruction=system_prompt,
                    contents=["Contexto base registrado para reutilizacao."],
                    ttl=f"{ttl_seconds}s",
                ),
            )
            token_count = int(
                getattr(getattr(cache, "usage_metadata", None), "total_token_count", 0)
                or estimate_tokens(system_prompt)
            )
            return str(cache.name), token_count
        except Exception:
            return None

    async def create_context_cache(
        self, model_name: str, system_prompt: str, ttl_seconds: int = 3600
    ) -> tuple[str, int] | None:
        return await asyncio.to_thread(
            self._create_cache_sync, model_name, system_prompt, ttl_seconds
        )
