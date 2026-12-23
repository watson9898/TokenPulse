from __future__ import annotations

import json
from typing import Any

import httpx

from omnirouter.providers.base import BaseLLMProvider, ProviderError, ProviderResult, estimate_tokens


class OllamaLocalProvider(BaseLLMProvider):
    """Adapter assincrono para modelos locais no Ollama (custo zero de cota cloud)."""

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:11434",
        timeout_seconds: int = 90,
        num_gpu: int | None = None,
        num_ctx: int = 2048,
    ):
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self.num_gpu = num_gpu
        self.num_ctx = num_ctx
        self._client: httpx.AsyncClient | None = None

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                timeout=self.timeout_seconds,
                limits=httpx.Limits(max_connections=10, max_keepalive_connections=4),
            )
        return self._client

    async def aclose(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
            self._client = None

    async def is_online(self) -> bool:
        try:
            client = self._get_client()
            resp = await client.get(f"{self.base_url}/api/tags", timeout=2.5)
            return resp.status_code == 200
        except Exception:
            return False

    async def list_models(self) -> list[str]:
        try:
            client = self._get_client()
            resp = await client.get(f"{self.base_url}/api/tags", timeout=4.0)
            if resp.status_code != 200:
                return []
            data = resp.json()
            return [m.get("name", "") for m in data.get("models", []) if m.get("name")]
        except Exception:
            return []

    async def generate(
        self,
        prompt: str,
        model_name: str,
        system_prompt: str | None = None,
        response_schema: dict[str, Any] | None = None,
        remote_cache_id: str | None = None,
    ) -> ProviderResult:
        options: dict[str, Any] = {
            "num_ctx": self.num_ctx,
            "num_predict": 768,
        }
        if self.num_gpu is not None:
            options["num_gpu"] = self.num_gpu
        payload: dict[str, Any] = {
            "model": model_name,
            "prompt": prompt,
            "stream": False,
            "options": options,
        }
        if system_prompt:
            payload["system"] = system_prompt
        if response_schema is not None:
            # Structured Outputs nativo do Ollama (gramatica GBNF direta — sem ecoar o schema)
            payload["format"] = response_schema
            payload["prompt"] = (
                f"{prompt}\n\nRetorne APENAS o objeto JSON com os valores solicitados (nao repita a definicao do schema)."
            )

        try:
            client = self._get_client()
            resp = await client.post(f"{self.base_url}/api/generate", json=payload)
        except Exception as exc:
            raise ProviderError(f"Ollama indisponivel em {self.base_url}: {exc}") from exc

        if resp.status_code != 200:
            raise ProviderError(f"Ollama retornou HTTP {resp.status_code}: {resp.text[:300]}")

        data = resp.json()
        text = str(data.get("response", "")).strip()
        p_tokens = int(data.get("prompt_eval_count") or estimate_tokens(prompt))
        c_tokens = int(data.get("eval_count") or estimate_tokens(text))
        return ProviderResult(
            text=text,
            prompt_tokens=p_tokens,
            completion_tokens=c_tokens,
            cached_tokens=0,
            model_name=model_name,
        )
