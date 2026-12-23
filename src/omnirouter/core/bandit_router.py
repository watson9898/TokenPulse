from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from typing import Any

from omnirouter.domain.enums import ComplexityTier
from omnirouter.storage.repositories import Repository

BANDIT_DIM = 8
CANDIDATE_TIERS: tuple[ComplexityTier, ...] = (
    ComplexityTier.TIER_1_LOCAL,
    ComplexityTier.TIER_2_DEEPSEEK,
    ComplexityTier.TIER_3_FLASH,
    ComplexityTier.TIER_4_PRO,
)

_CODE_MARKERS_RE = re.compile(r"(```|\bdef\s+|\bclass\s+|\bimport\s+|\bfunction\s+|=>|\{\s*\n)")
_ERROR_MARKERS_RE = re.compile(r"(?i)(traceback|exception|error:|syntaxerror|assertionerror|stack trace|failed)")
_PT_MARKERS_RE = re.compile(r"(?i)\b(para|com|como|fazer|crie|gere|corrija|codigo|arquivo|descricao|titulo|roteiro)\b")


def extract_context_features(
    prompt: str,
    estimated_input_tokens: int,
    has_schema: bool,
    heuristic_tier: ComplexityTier,
) -> list[float]:
    """Vetor de contexto x in R^8 normalizado em [0, 1] para LinUCB."""
    length = max(1, len(prompt))
    log_tok = min(1.0, math.log1p(max(0, estimated_input_tokens)) / math.log1p(12000))
    code_hits = len(_CODE_MARKERS_RE.findall(prompt))
    code_density = min(1.0, code_hits / 6.0)
    err_flag = 1.0 if _ERROR_MARKERS_RE.search(prompt) else 0.0
    pt_hits = len(_PT_MARKERS_RE.findall(prompt))
    pt_ratio = min(1.0, pt_hits / 5.0)
    heur_norm = max(0.0, min(1.0, int(heuristic_tier) / 4.0))

    # Entropia de caracteres aproximada (distingue logs/hashes/codigo denso de prosa simples)
    sample = prompt[:1500]
    counts: dict[str, int] = {}
    for ch in sample:
        counts[ch] = counts.get(ch, 0) + 1
    n = max(1, len(sample))
    entropy = -sum((c / n) * math.log2(c / n) for c in counts.values())
    entropy_norm = min(1.0, entropy / 6.0)
    struct_density = min(1.0, (prompt.count("{") + prompt.count("[") + prompt.count(";")) / max(20.0, length / 20.0))

    return [
        1.0,  # bias
        round(log_tok, 4),
        round(code_density, 4),
        1.0 if has_schema else 0.0,
        err_flag,
        round(pt_ratio, 4),
        round(heur_norm, 4),
        round(0.5 * entropy_norm + 0.5 * struct_density, 4),
    ]


def _identity_matrix(d: int) -> list[list[float]]:
    return [[1.0 if i == j else 0.0 for j in range(d)] for i in range(d)]


def _mat_vec(mat: list[list[float]], vec: list[float]) -> list[float]:
    return [sum(row[j] * vec[j] for j in range(len(vec))) for row in mat]


def _dot(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b))


def sherman_morrison_update(
    a_inv: list[list[float]], x: list[float]
) -> list[list[float]]:
    """Atualizacao exata rank-1 da inversa: (A + x x^T)^(-1) = A^-1 - (A^-1 x x^T A^-1) / (1 + x^T A^-1 x)."""
    d = len(x)
    ax = _mat_vec(a_inv, x)
    denom = 1.0 + _dot(x, ax)
    if denom <= 1e-12:
        return a_inv
    inv_denom = 1.0 / denom
    updated: list[list[float]] = []
    for i in range(d):
        axi = ax[i]
        row = a_inv[i]
        updated.append([row[j] - (axi * ax[j]) * inv_denom for j in range(d)])
    return updated


def compute_composite_reward(
    *,
    succeeded: bool,
    tier: ComplexityTier,
    latency_ms: int,
    cost_usd: float = 0.0,
    verifier_passed: bool | None = None,
    was_escalated_or_retried: bool = False,
) -> float:
    """Funcao de recompensa composta r in [0, 1] que penaliza falhas, retrabalho, latencia e custo."""
    if not succeeded:
        return 0.0

    quality = 1.0
    if verifier_passed is False:
        quality = 0.15
    elif was_escalated_or_retried:
        quality = 0.25

    # Penalidade relativa de custo de cota por tier (Tier 1 gratis -> 0.0, Tier 4 Pro -> 0.28)
    tier_cost_prior = {
        ComplexityTier.TIER_0_DETERMINISTIC: 0.0,
        ComplexityTier.TIER_1_LOCAL: 0.02,
        ComplexityTier.TIER_2_DEEPSEEK: 0.07,
        ComplexityTier.TIER_3_FLASH: 0.14,
        ComplexityTier.TIER_4_PRO: 0.28,
    }.get(tier, 0.20)
    usd_penalty = min(0.15, cost_usd * 5.0)
    lat_penalty = min(0.22, (max(0, latency_ms) / 30_000.0) * 0.22)

    reward = quality - tier_cost_prior - usd_penalty - lat_penalty
    return round(max(0.0, min(1.0, reward)), 4)


@dataclass
class BanditArmState:
    arm_id: str
    tier: ComplexityTier
    pulls: int
    total_reward: float
    a_inv: list[list[float]]
    b_vec: list[float]

    @property
    def mean_reward(self) -> float:
        return round(self.total_reward / self.pulls, 4) if self.pulls > 0 else 0.0


@dataclass
class BanditRecommendation:
    tier: ComplexityTier
    ucb_score: float
    expected_reward: float
    uncertainty: float
    ready_to_override: bool
    arm_scores: dict[int, float]


class ContextualBanditRouter:
    """Roteador adaptativo Disjoint LinUCB com persistencia SQLite e protecao de cold-start."""

    def __init__(
        self,
        repo: Repository,
        alpha: float = 0.35,
        min_pulls_per_arm: int = 5,
    ):
        self.repo = repo
        self.alpha = alpha
        self.min_pulls_per_arm = min_pulls_per_arm
        self._arms: dict[ComplexityTier, BanditArmState] = {}
        self._loaded = False

    async def load(self) -> None:
        rows = await self.repo.list_bandit_arms()
        by_id = {str(r["arm_id"]): r for r in rows}
        self._arms = {}
        for tier in CANDIDATE_TIERS:
            arm_id = f"tier_{int(tier)}"
            if arm_id in by_id:
                r = by_id[arm_id]
                try:
                    a_inv = json.loads(r["a_inv_json"])
                    b_vec = json.loads(r["b_vec_json"])
                    if len(a_inv) == BANDIT_DIM and len(b_vec) == BANDIT_DIM:
                        self._arms[tier] = BanditArmState(
                            arm_id=arm_id,
                            tier=tier,
                            pulls=int(r["pulls"]),
                            total_reward=float(r["total_reward"]),
                            a_inv=a_inv,
                            b_vec=b_vec,
                        )
                        continue
                except Exception:
                    pass
            self._arms[tier] = BanditArmState(
                arm_id=arm_id,
                tier=tier,
                pulls=0,
                total_reward=0.0,
                a_inv=_identity_matrix(BANDIT_DIM),
                b_vec=[0.0] * BANDIT_DIM,
            )
        self._loaded = True

    async def recommend(
        self,
        features: list[float],
        available_tiers: list[ComplexityTier] | None = None,
    ) -> BanditRecommendation:
        if not self._loaded:
            await self.load()

        tiers = [t for t in (available_tiers or list(CANDIDATE_TIERS)) if t in self._arms]
        if not tiers:
            tiers = [ComplexityTier.TIER_3_FLASH]

        best_tier = tiers[0]
        best_ucb = -1e9
        best_exp = 0.0
        best_unc = 0.0
        scores: dict[int, float] = {}
        total_pulls = sum(self._arms[t].pulls for t in tiers)
        all_warm = all(self._arms[t].pulls >= self.min_pulls_per_arm for t in tiers)

        for t in tiers:
            arm = self._arms[t]
            theta = _mat_vec(arm.a_inv, arm.b_vec)
            expected = _dot(theta, features)
            ax = _mat_vec(arm.a_inv, features)
            var = max(0.0, _dot(features, ax))
            uncertainty = self.alpha * math.sqrt(var)
            ucb = expected + uncertainty
            scores[int(t)] = round(ucb, 4)
            if ucb > best_ucb:
                best_ucb = ucb
                best_tier = t
                best_exp = expected
                best_unc = uncertainty

        # So assume override automatico quando os bracos tem dados suficientes
        ready = all_warm and total_pulls >= (self.min_pulls_per_arm * len(tiers))
        return BanditRecommendation(
            tier=best_tier,
            ucb_score=round(best_ucb, 4),
            expected_reward=round(best_exp, 4),
            uncertainty=round(best_unc, 4),
            ready_to_override=ready,
            arm_scores=scores,
        )

    async def record_outcome(
        self,
        *,
        correlation_id: str,
        tier: ComplexityTier,
        features: list[float],
        reward: float,
        source: str = "auto_telemetry",
    ) -> None:
        if not self._loaded:
            await self.load()
        if tier not in self._arms:
            return
        arm = self._arms[tier]
        arm.a_inv = sherman_morrison_update(arm.a_inv, features)
        arm.b_vec = [arm.b_vec[i] + reward * features[i] for i in range(BANDIT_DIM)]
        arm.pulls += 1
        arm.total_reward += reward

        await self.repo.upsert_bandit_arm(
            arm_id=arm.arm_id,
            tier=int(tier),
            pulls=arm.pulls,
            total_reward=arm.total_reward,
            a_inv_json=json.dumps(arm.a_inv),
            b_vec_json=json.dumps(arm.b_vec),
        )
        await self.repo.log_bandit_observation(
            correlation_id=correlation_id,
            tier=int(tier),
            features_json=json.dumps(features),
            reward=reward,
            source=source,
        )

    async def get_status(self) -> dict[str, Any]:
        if not self._loaded:
            await self.load()
        arms_info = []
        total_pulls = 0
        for tier in CANDIDATE_TIERS:
            arm = self._arms[tier]
            total_pulls += arm.pulls
            theta = _mat_vec(arm.a_inv, arm.b_vec)
            arms_info.append(
                {
                    "arm_id": arm.arm_id,
                    "tier": int(tier),
                    "pulls": arm.pulls,
                    "mean_reward": arm.mean_reward,
                    "bias_weight": round(theta[0], 4),
                    "warm": arm.pulls >= self.min_pulls_per_arm,
                }
            )
        return {
            "algorithm": "Disjoint LinUCB (Sherman-Morrison exact rank-1)",
            "alpha": self.alpha,
            "min_pulls_per_arm": self.min_pulls_per_arm,
            "total_observations": total_pulls,
            "active_routing_ready": all(a["warm"] for a in arms_info),
            "arms": arms_info,
        }
