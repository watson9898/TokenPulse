from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
from typing import Any

import httpx

from omnirouter.providers.base import (
    BaseLLMProvider,
    ProviderError,
    ProviderResult,
    RateLimitError,
    estimate_tokens,
)

# Precos aproximados em USD por 1M de tokens (DeepSeek V3 / R1)
DEEPSEEK_PRICING_PER_1M: dict[str, dict[str, float]] = {
    "deepseek-chat": {"input_miss": 0.27, "input_hit": 0.07, "output": 1.10},
    "deepseek-reasoner": {"input_miss": 0.55, "input_hit": 0.14, "output": 2.19},
}


def estimate_deepseek_cost_usd(
    model_name: str,
    prompt_tokens: int,
    completion_tokens: int,
    cached_tokens: int = 0,
) -> float:
    pricing = DEEPSEEK_PRICING_PER_1M.get(
        model_name, DEEPSEEK_PRICING_PER_1M["deepseek-chat"]
    )
    uncached = max(0, prompt_tokens - cached_tokens)
    cost = (
        (uncached / 1_000_000.0) * pricing["input_miss"]
        + (cached_tokens / 1_000_000.0) * pricing["input_hit"]
        + (completion_tokens / 1_000_000.0) * pricing["output"]
    )
    return round(cost, 6)


class DeepSeekAPIProvider(BaseLLMProvider):
    """Adapter assincrono OpenAI-compatible para DeepSeek API (deepseek-chat / deepseek-reasoner)."""

    def __init__(
        self,
        api_key: str,
        base_url: str = "https://api.deepseek.com/v1",
        timeout_seconds: int = 120,
    ):
        self.api_key = api_key.strip()
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self._client: httpx.AsyncClient | None = None

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                timeout=self.timeout_seconds,
                limits=httpx.Limits(max_connections=16, max_keepalive_connections=6),
            )
        return self._client

    async def aclose(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
            self._client = None

    def is_configured(self) -> bool:
        return len(self.api_key) > 8

    async def generate(
        self,
        prompt: str,
        model_name: str = "deepseek-chat",
        system_prompt: str | None = None,
        response_schema: dict[str, Any] | None = None,
        remote_cache_id: str | None = None,
    ) -> ProviderResult:
        if not self.is_configured():
            raise ProviderError("DEEPSEEK_API_KEY nao configurada no cofre local.")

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

        body: dict[str, Any] = {
            "model": model_name,
            "messages": messages,
        }
        if response_schema is not None and model_name == "deepseek-chat":
            body["response_format"] = {"type": "json_object"}

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

        client = self._get_client()
        resp = await client.post(
            f"{self.base_url}/chat/completions",
            headers=headers,
            json=body,
        )

        if resp.status_code == 429:
            raise RateLimitError(f"DeepSeek API retornou 429: {resp.text[:240]}")
        if resp.status_code >= 400:
            raise ProviderError(
                f"DeepSeek API erro HTTP {resp.status_code}: {resp.text[:300]}"
            )

        data = resp.json()
        choices = data.get("choices") or []
        if not choices:
            raise ProviderError("DeepSeek API retornou resposta sem choices.")

        text = str(choices[0].get("message", {}).get("content", "") or "")
        usage = data.get("usage") or {}
        prompt_tokens = int(usage.get("prompt_tokens") or estimate_tokens(prompt))
        completion_tokens = int(usage.get("completion_tokens") or estimate_tokens(text))
        cached_tokens = int(usage.get("prompt_cache_hit_tokens") or 0)
        cost_usd = estimate_deepseek_cost_usd(
            model_name, prompt_tokens, completion_tokens, cached_tokens
        )

        return ProviderResult(
            text=text,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            cached_tokens=cached_tokens,
            model_name=model_name,
            raw_metadata={"cost_usd": cost_usd, "provider": "deepseek_api"},
        )


class OpenCodeCLIProvider(BaseLLMProvider):
    """Adapter assincrono opcional para delegar codigo via OpenCode CLI."""

    def __init__(self, timeout_seconds: int = 180):
        self.timeout_seconds = timeout_seconds

    def is_available(self) -> bool:
        return shutil.which("opencode") is not None

    async def generate(
        self,
        prompt: str,
        model_name: str = "deepseek-chat",
        system_prompt: str | None = None,
        response_schema: dict[str, Any] | None = None,
        remote_cache_id: str | None = None,
    ) -> ProviderResult:
        exe = shutil.which("opencode")
        if not exe:
            raise ProviderError("OpenCode CLI nao encontrada no PATH.")

        full_prompt = prompt
        if system_prompt:
            full_prompt = f"{system_prompt}\n\n{prompt}"

        proc = await asyncio.create_subprocess_exec(
            exe,
            "run",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        try:
            stdout_b, stderr_b = await asyncio.wait_for(
                proc.communicate(input=full_prompt.encode("utf-8")),
                timeout=self.timeout_seconds,
            )
        except asyncio.TimeoutError as exc:
            proc.kill()
            raise ProviderError("OpenCode CLI excedeu o tempo limite.") from exc

        stdout = stdout_b.decode("utf-8", errors="replace").strip()
        stderr = stderr_b.decode("utf-8", errors="replace").strip()
        if proc.returncode != 0:
            raise ProviderError(
                f"OpenCode CLI falhou (exit {proc.returncode}): {stderr[:300] or stdout[:300]}"
            )

        p_tok = estimate_tokens(full_prompt)
        c_tok = estimate_tokens(stdout)
        return ProviderResult(
            text=stdout,
            prompt_tokens=p_tok,
            completion_tokens=c_tok,
            cached_tokens=0,
            model_name=f"opencode:{model_name}",
            raw_metadata={"cost_usd": 0.0, "provider": "opencode_cli"},
        )
