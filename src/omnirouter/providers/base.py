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


import re

_TOKEN_CHUNK_RE = re.compile(r"[A-Za-zÀ-ÿ]+|\d+|[^\sA-Za-zÀ-ÿ\d]")


def estimate_tokens(text: str | None) -> int:
    """Estimativa calibrada de tokens (aproxima BPE para PT-BR e codigo fonte sem dependencias externas)."""
    if not text:
        return 0
    chunks = _TOKEN_CHUNK_RE.findall(text)
    if not chunks:
        return max(1, len(text) // 4)
    est = 0.0
    for c in chunks:
        n = len(c)
        if c.isalpha():
            # Palavras PT-BR/EN longas costumam dividir em ~1 token a cada 4.2 chars
            est += 1.0 if n <= 5 else (n / 4.2)
        elif c.isdigit():
            est += max(1.0, n / 2.5)
        else:
            # Pontuacao e simbolos de codigo geralmente custam ~0.8-1.0 token
            est += 0.85
    return max(1, int(round(est)))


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
