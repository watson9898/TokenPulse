from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any


class ProviderError(Exception):
    """Erro generico de execucao do provider."""


class RateLimitError(ProviderError):
    """Erro 429 / ResourceExhausted indicando cota esgotada ou throttling."""


@dataclass
class ProviderResult:
    text: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_tokens: int = 0
    model_name: str = ""
    raw_metadata: dict[str, Any] | None = None


def estimate_tokens(text: str | None) -> int:
    if not text:
        return 0
    return max(1, len(text) // 4)


class BaseLLMProvider(ABC):
    @abstractmethod
    async def generate(
        self,
        prompt: str,
        model_name: str,
        system_prompt: str | None = None,
        response_schema: dict[str, Any] | None = None,
        remote_cache_id: str | None = None,
    ) -> ProviderResult:
        raise NotImplementedError
