from __future__ import annotations

import hashlib
import json
from typing import Any

from omnirouter.domain.enums import ComplexityTier
from omnirouter.providers.base import estimate_tokens
from omnirouter.providers.gemini_api import GeminiAPIProvider
from omnirouter.storage.repositories import Repository


class CacheManager:
    """Gerencia cache exato local (SHA-256) e Context Caching remoto da API Gemini."""

    def __init__(self, repo: Repository):
        self.repo = repo

    @staticmethod
    def build_response_key(
        prompt: str,
        system_prompt: str | None,
        tier: ComplexityTier,
        response_schema: dict[str, Any] | None,
        model_name: str | None = None,
        mode: str | None = None,
    ) -> str:
        payload: dict[str, Any] = {
            "p": prompt.strip(),
            "s": (system_prompt or "").strip(),
            "t": int(tier),
            "mode": (mode or "").strip().lower(),
            "schema": response_schema,
        }
        if model_name:
            payload["m"] = model_name.strip()
        raw = json.dumps(payload, sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    @staticmethod
    def hash_system_context(system_prompt: str) -> str:
        return hashlib.sha256(system_prompt.strip().encode("utf-8")).hexdigest()

    async def get_exact(
        self,
        prompt: str,
        system_prompt: str | None,
        tier: ComplexityTier,
        response_schema: dict[str, Any] | None,
        model_name: str | None = None,
        mode: str | None = None,
    ) -> dict[str, Any] | None:
        key = self.build_response_key(
            prompt, system_prompt, tier, response_schema, model_name=model_name, mode=mode
        )
        return await self.repo.get_cached_response(key)

    async def put_exact(
        self,
        prompt: str,
        system_prompt: str | None,
        tier: ComplexityTier,
        model_name: str,
        response_schema: dict[str, Any] | None,
        response_body: str,
        parsed_json: Any | None,
        estimated_tokens: int,
        ttl_seconds: int = 86400,
        mode: str | None = None,
        include_model_in_key: bool = False,
    ) -> None:
        key = self.build_response_key(
            prompt,
            system_prompt,
            tier,
            response_schema,
            model_name=model_name if include_model_in_key else None,
            mode=mode,
        )
        await self.repo.put_cached_response(
            cache_key=key,
            tier=tier,
            model_name=model_name,
            response_body=response_body,
            parsed_json=parsed_json,
            estimated_tokens=estimated_tokens,
            ttl_seconds=ttl_seconds,
        )

    async def get_or_create_remote_context_cache(
        self,
        provider: GeminiAPIProvider,
        account_id: str,
        model_name: str,
        system_prompt: str | None,
        ttl_seconds: int = 3600,
    ) -> str | None:
        """Ativa Context Caching remoto apenas para instrucoes fixas grandes (>= 1024 tokens)."""
        if not system_prompt or estimate_tokens(system_prompt) < 1024:
            return None
        content_hash = self.hash_system_context(system_prompt)
        existing = await self.repo.get_context_cache(content_hash, account_id, model_name)
        if existing:
            return str(existing["remote_cache_id"])

        created = await provider.create_context_cache(
            model_name=model_name, system_prompt=system_prompt, ttl_seconds=ttl_seconds
        )
        if not created:
            return None
        remote_id, token_count = created
        await self.repo.save_context_cache(
            content_hash=content_hash,
            account_id=account_id,
            model_name=model_name,
            remote_cache_id=remote_id,
            token_count=token_count,
            ttl_seconds=ttl_seconds,
        )
        return remote_id
