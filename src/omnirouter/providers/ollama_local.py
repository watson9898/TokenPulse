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

    async def is_online(self) -> bool:
        try:
            async with httpx.AsyncClient(timeout=2.5) as client:
                resp = await client.get(f"{self.base_url}/api/tags")
                return resp.status_code == 200
        except Exception:
            return False

    async def list_models(self) -> list[str]:
        try:
            async with httpx.AsyncClient(timeout=4.0) as client:
                resp = await client.get(f"{self.base_url}/api/tags")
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
        options: dict[str, Any] = {"num_ctx": self.num_ctx}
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
            payload["format"] = "json"
            payload["prompt"] = (
                f"{prompt}\n\nResponda EXCLUSIVAMENTE em JSON valido seguindo este esquema:\n"
                f"{json.dumps(response_schema, ensure_ascii=False)}"
            )

        try:
            async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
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
