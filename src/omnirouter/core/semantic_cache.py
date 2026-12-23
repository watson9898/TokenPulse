from __future__ import annotations

import hashlib
import json
import math
import re
from typing import Any

from omnirouter.domain.enums import ComplexityTier
from omnirouter.storage.repositories import Repository

_TOKEN_RE = re.compile(r"[a-zA-Z0-9_à-ÿ]+", re.UNICODE)
_INVARIANT_NUM_RE = re.compile(r"\b\d+(?:[.,]\d+)?\b")
_INVARIANT_PATH_RE = re.compile(r"(?:[A-Za-z]:\\|/)[\w./\\-]+")


def _extract_invariants(text: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Extrai numeros e caminhos de arquivo que DEVEM coincidir para evitar falso cache hit."""
    nums = tuple(sorted(set(_INVARIANT_NUM_RE.findall(text))))
    paths = tuple(sorted(set(p.lower() for p in _INVARIANT_PATH_RE.findall(text))))
    return nums, paths


def _hash_feature(feature: str, dim: int) -> tuple[int, float]:
    digest = hashlib.blake2b(feature.encode("utf-8"), digest_size=8).digest()
    val = int.from_bytes(digest, "little")
    idx = val % dim
    sign = 1.0 if ((val >> 63) & 1) == 0 else -1.0
    return idx, sign


def compute_local_embedding(text: str, dim: int = 192) -> list[float]:
    """Vetorizacao densa local sem dependencias externas (Signed Feature Hashing: palavras + bigramas + char 3-grams)."""
    clean = " ".join(text.lower().split())
    if not clean:
        return [0.0] * dim

    vec = [0.0] * dim
    words = _TOKEN_RE.findall(clean)

    # 1. Palavras (peso 2.0)
    for w in words:
        idx, sign = _hash_feature(f"w:{w}", dim)
        vec[idx] += 2.0 * sign

    # 2. Bigramas de palavras (peso 1.5)
    for i in range(len(words) - 1):
        idx, sign = _hash_feature(f"b:{words[i]}_{words[i + 1]}", dim)
        vec[idx] += 1.5 * sign

    # 3. Char 3-grams para capturar morfologia PT-BR e variacoes leves (peso 0.6)
    padded = f" {clean[:2000]} "
    for i in range(len(padded) - 2):
        gram = padded[i : i + 3]
        idx, sign = _hash_feature(f"c:{gram}", dim)
        vec[idx] += 0.6 * sign

    norm = math.sqrt(sum(v * v for v in vec))
    if norm <= 1e-12:
        return [0.0] * dim
    return [round(v / norm, 5) for v in vec]


def cosine_similarity(a: list[float], b: list[float]) -> float:
    if len(a) != len(b) or not a:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na <= 1e-12 or nb <= 1e-12:
        return 0.0
    return dot / (na * nb)


class SemanticCacheManager:
    """Cache semantico local (SQLite + cosine similarity + guarda de invariantes numericos/paths)."""

    def __init__(
        self,
        repo: Repository,
        similarity_threshold: float = 0.90,
        dim: int = 192,
        max_candidates: int = 150,
    ):
        self.repo = repo
        self.similarity_threshold = similarity_threshold
        self.dim = dim
        self.max_candidates = max_candidates

    @staticmethod
    def _context_scope_hash(
        system_prompt: str | None,
        response_schema: dict[str, Any] | None,
        mode: str | None,
    ) -> str:
        raw = json.dumps(
            {
                "s": (system_prompt or "").strip(),
                "schema": response_schema,
                "mode": (mode or "").strip().lower(),
            },
            sort_keys=True,
            ensure_ascii=False,
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]

    async def lookup(
        self,
        prompt: str,
        system_prompt: str | None,
        tier: ComplexityTier,
        response_schema: dict[str, Any] | None,
        mode: str | None = None,
    ) -> dict[str, Any] | None:
        if len(prompt.strip()) < 16:
            return None

        scope_hash = self._context_scope_hash(system_prompt, response_schema, mode)
        candidates = await self.repo.list_semantic_cache_candidates(
            tier=tier, scope_hash=scope_hash, limit=self.max_candidates
        )
        if not candidates:
            return None

        q_vec = compute_local_embedding(prompt, dim=self.dim)
        q_invariants = _extract_invariants(prompt)

        best_row: dict[str, Any] | None = None
        best_sim = 0.0

        for row in candidates:
            try:
                stored_invariants = json.loads(row["invariants_json"])
                stored_tuple = (
                    tuple(stored_invariants.get("nums", [])),
                    tuple(stored_invariants.get("paths", [])),
                )
            except Exception:
                continue

            # Guarda de invariantes: impede "15 mm" de acertar cache de "20 mm"
            if stored_tuple != q_invariants:
                continue

            try:
                vec = json.loads(row["embedding_json"])
            except Exception:
                continue

            sim = cosine_similarity(q_vec, vec)
            if sim >= self.similarity_threshold and sim > best_sim:
                best_sim = sim
                best_row = row

        if best_row is not None:
            await self.repo.increment_semantic_cache_hit(int(best_row["id"]))
            best_row["similarity"] = round(best_sim, 4)
        return best_row

    async def store(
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
    ) -> None:
        if len(prompt.strip()) < 16 or not response_body:
            return
        scope_hash = self._context_scope_hash(system_prompt, response_schema, mode)
        vec = compute_local_embedding(prompt, dim=self.dim)
        nums, paths = _extract_invariants(prompt)
        invariants_json = json.dumps({"nums": list(nums), "paths": list(paths)})
        prompt_hash = hashlib.sha256(f"{scope_hash}:{prompt.strip()}".encode("utf-8")).hexdigest()

        await self.repo.put_semantic_cache_entry(
            prompt_hash=prompt_hash,
            scope_hash=scope_hash,
            tier=tier,
            model_name=model_name,
            prompt_preview=prompt[:240],
            embedding_json=json.dumps(vec),
            invariants_json=invariants_json,
            response_body=response_body,
            parsed_json=parsed_json,
            estimated_tokens=estimated_tokens,
            ttl_seconds=ttl_seconds,
        )
