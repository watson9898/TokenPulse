from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass
from typing import Any

from omnirouter.core.bandit_router import compute_composite_reward, extract_context_features
from omnirouter.core.secret_guard import detect_secrets, scrub_secrets
from omnirouter.core.verifier import verify_response_deterministically
from omnirouter.domain.enums import ComplexityTier


@dataclass
class SwarmTaskItem:
    task_id: str
    prompt: str
    system_prompt: str | None = None
    language: str = ""
    response_schema: dict[str, Any] | None = None
    mode: str = "chat"


async def run_parallel_map_reduce(
    engine: Any,
    items: list[SwarmTaskItem],
    max_concurrency: int = 4,
) -> dict[str, Any]:
    """Mini-Enxame Map-Reduce: distribui subtarefas em paralelo pelos provedores gratis ativos com verificador Zero-LLM."""
    t_wall0 = time.perf_counter()
    if not items:
        return {"ok": True, "wall_ms": 0, "sum_latency_ms": 0, "speedup": 1.0, "results": []}

    configured = engine.fast_pool.configured_endpoints()
    ep_ids = [ep.endpoint_id for ep in configured]
    sem = asyncio.Semaphore(max(1, min(max_concurrency, max(1, len(ep_ids) * 2))))

    async def _run_one(idx: int, item: SwarmTaskItem) -> dict[str, Any]:
        t0 = time.perf_counter()
        corr_id = f"swarm_{uuid.uuid4().hex[:10]}"
        prompt_text = item.prompt
        sys_text = item.system_prompt
        redacted = 0

        if detect_secrets(prompt_text) or detect_secrets(sys_text):
            ps = scrub_secrets(prompt_text)
            ss = scrub_secrets(sys_text) if sys_text else None
            prompt_text = ps.scrubbed_text
            sys_text = ss.scrubbed_text if ss else sys_text
            redacted = ps.found_count + (ss.found_count if ss else 0)

        preferred = ep_ids[idx % len(ep_ids)] if ep_ids else None

        async with sem:
            try:
                if ep_ids:
                    res = await engine.fast_pool.generate(
                        prompt=prompt_text,
                        system_prompt=sys_text,
                        response_schema=item.response_schema,
                        mode=item.mode,
                        preferred_endpoint_id=preferred,
                    )
                    ver = verify_response_deterministically(
                        text=res.text,
                        response_schema=item.response_schema,
                        language=item.language,
                    )
                    retried = False
                    # Se falhou no verificador deterministico e ha outro provedor no pool, tenta 1x com o erro exato
                    if not ver.passed and len(ep_ids) > 1:
                        alt = ep_ids[(idx + 1) % len(ep_ids)]
                        fix_prompt = (
                            f"{prompt_text}\n\n"
                            f"[VERIFICADOR DETERMINISTICO FALHOU ({ver.gate})]: {ver.error_detail}\n"
                            f"Corrija a saida atendendo estritamente ao contrato."
                        )
                        try:
                            res2 = await engine.fast_pool.generate(
                                prompt=fix_prompt,
                                system_prompt=sys_text,
                                response_schema=item.response_schema,
                                mode=item.mode,
                                preferred_endpoint_id=alt,
                            )
                            ver2 = verify_response_deterministically(
                                text=res2.text,
                                response_schema=item.response_schema,
                                language=item.language,
                            )
                            res, ver, retried = res2, ver2, True
                        except Exception:
                            pass

                    ms = int((time.perf_counter() - t0) * 1000)
                    total_tok = res.prompt_tokens + res.completion_tokens
                    cost_usd = float((res.raw_metadata or {}).get("cost_usd", 0.0))
                    ledger_id = await engine.repo.reserve_usage(
                        corr_id, None, ComplexityTier.TIER_2_DEEPSEEK, res.model_name,
                        res.prompt_tokens, res.completion_tokens,
                    )
                    await engine.repo.commit_usage(
                        ledger_id, res.prompt_tokens, res.completion_tokens,
                        res.cached_tokens, total_tok, ms,
                        cost_usd=cost_usd,
                        verifier_passed=ver.passed if ver.gate != "none" else None,
                        model_name=res.model_name,
                    )
                    return {
                        "task_id": item.task_id,
                        "ok": True,
                        "correlation_id": corr_id,
                        "endpoint_assigned": preferred,
                        "model": res.model_name,
                        "latency_ms": ms,
                        "tokens": total_tok,
                        "cost_usd": cost_usd,
                        "verifier_gate": ver.gate if ver.gate != "none" else None,
                        "verifier_passed": ver.passed if ver.gate != "none" else None,
                        "retried_on_verifier_fail": retried,
                        "secrets_redacted": redacted,
                        "parsed_json": ver.parsed_json,
                        "output": res.text,
                        "error": None,
                    }

                # Fallback para Ollama se nao houver nenhuma chave no Fast Pool
                res = await engine.ollama.generate(
                    prompt=prompt_text,
                    model_name=engine.config.tier1_ollama_model,
                    system_prompt=sys_text,
                    response_schema=item.response_schema,
                )
                ver = verify_response_deterministically(
                    text=res.text,
                    response_schema=item.response_schema,
                    language=item.language,
                )
                ms = int((time.perf_counter() - t0) * 1000)
                return {
                    "task_id": item.task_id,
                    "ok": True,
                    "correlation_id": corr_id,
                    "endpoint_assigned": "ollama_local",
                    "model": res.model_name,
                    "latency_ms": ms,
                    "tokens": res.prompt_tokens + res.completion_tokens,
                    "cost_usd": 0.0,
                    "verifier_gate": ver.gate if ver.gate != "none" else None,
                    "verifier_passed": ver.passed if ver.gate != "none" else None,
                    "retried_on_verifier_fail": False,
                    "secrets_redacted": redacted,
                    "parsed_json": ver.parsed_json,
                    "output": res.text,
                    "error": None,
                }
            except Exception as exc:
                ms = int((time.perf_counter() - t0) * 1000)
                return {
                    "task_id": item.task_id,
                    "ok": False,
                    "correlation_id": corr_id,
                    "endpoint_assigned": preferred,
                    "model": None,
                    "latency_ms": ms,
                    "tokens": 0,
                    "cost_usd": 0.0,
                    "verifier_gate": None,
                    "verifier_passed": False,
                    "retried_on_verifier_fail": False,
                    "secrets_redacted": redacted,
                    "parsed_json": None,
                    "output": "",
                    "error": str(exc)[:260],
                }

    results = await asyncio.gather(*[_run_one(i, it) for i, it in enumerate(items)])
    wall_ms = max(1, int((time.perf_counter() - t_wall0) * 1000))
    sum_ms = sum(int(r["latency_ms"]) for r in results)
    ok_count = sum(1 for r in results if r["ok"])
    total_tokens = sum(int(r["tokens"]) for r in results)
    total_cost = round(sum(float(r["cost_usd"]) for r in results), 6)

    engine.broadcast(
        {
            "type": "swarm_completed",
            "tasks": len(items),
            "succeeded": ok_count,
            "wall_ms": wall_ms,
            "speedup": round(sum_ms / wall_ms, 2),
        }
    )

    return {
        "ok": ok_count == len(items),
        "tasks_total": len(items),
        "tasks_succeeded": ok_count,
        "providers_used": sorted({str(r["model"]).split(":")[0] for r in results if r.get("model")}),
        "wall_ms": wall_ms,
        "sum_latency_ms": sum_ms,
        "speedup": round(sum_ms / wall_ms, 2),
        "total_tokens": total_tokens,
        "total_cost_usd": total_cost,
        "results": results,
    }


async def run_live_arena(
    engine: Any,
    prompt: str,
    *,
    system_prompt: str | None = None,
    language: str = "",
    response_schema: dict[str, Any] | None = None,
    mode: str = "chat",
    endpoint_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Arena Ao Vivo: dispara o mesmo prompt em paralelo nos provedores configurados e valida todos com Zero-LLM Verifier."""
    t_wall0 = time.perf_counter()
    arena_id = f"arena_{uuid.uuid4().hex[:10]}"

    prompt_text = prompt
    sys_text = system_prompt
    redacted = 0
    if detect_secrets(prompt_text) or detect_secrets(sys_text):
        ps = scrub_secrets(prompt_text)
        ss = scrub_secrets(sys_text) if sys_text else None
        prompt_text = ps.scrubbed_text
        sys_text = ss.scrubbed_text if ss else sys_text
        redacted = ps.found_count + (ss.found_count if ss else 0)

    configured = engine.fast_pool.configured_endpoints()
    if endpoint_ids:
        wanted = {e.strip().lower() for e in endpoint_ids}
        configured = [ep for ep in configured if ep.endpoint_id in wanted]

    async def _compete(ep: Any) -> dict[str, Any]:
        t0 = time.perf_counter()
        try:
            res = await engine.fast_pool._call_endpoint(
                ep=ep,
                prompt=prompt_text,
                system_prompt=sys_text,
                response_schema=response_schema,
                mode=mode,
            )
            ms = int((time.perf_counter() - t0) * 1000)
            ver = verify_response_deterministically(
                text=res.text,
                response_schema=response_schema,
                language=language,
            )
            raw_meta = res.raw_metadata or {}
            return {
                "endpoint_id": ep.endpoint_id,
                "label": ep.label,
                "model": res.model_name,
                "ok": True,
                "latency_ms": ms,
                "tokens": res.prompt_tokens + res.completion_tokens,
                "cost_usd": float(raw_meta.get("cost_usd", 0.0)),
                "verifier_gate": ver.gate if ver.gate != "none" else None,
                "verifier_passed": ver.passed if ver.gate != "none" else None,
                "verifier_error": ver.error_detail,
                "reasoning_content": raw_meta.get("reasoning_content"),
                "fallback_from": raw_meta.get("fallback_from"),
                "output": res.text,
                "error": None,
            }
        except Exception as exc:
            ms = int((time.perf_counter() - t0) * 1000)
            attempted_model = (ep.reasoner_model or ep.default_model) if mode == "reasoner" else ep.default_model
            return {
                "endpoint_id": ep.endpoint_id,
                "label": ep.label,
                "model": f"{ep.endpoint_id}:{attempted_model}",
                "ok": False,
                "latency_ms": ms,
                "tokens": 0,
                "cost_usd": 0.0,
                "verifier_gate": None,
                "verifier_passed": False,
                "verifier_error": None,
                "reasoning_content": None,
                "fallback_from": None,
                "output": "",
                "error": str(exc)[:240],
            }

    contenders = await asyncio.gather(*[_compete(ep) for ep in configured])
    # Ordena: quem passou no verificador primeiro -> ok -> menor latencia
    contenders.sort(
        key=lambda c: (
            0 if c["ok"] else 1,
            0 if c["verifier_passed"] is not False else 1,
            c["latency_ms"],
        )
    )
    wall_ms = max(1, int((time.perf_counter() - t_wall0) * 1000))
    return {
        "arena_id": arena_id,
        "wall_ms": wall_ms,
        "secrets_redacted": redacted,
        "contenders_count": len(contenders),
        "contenders": contenders,
    }


async def record_arena_vote(
    engine: Any,
    *,
    arena_id: str,
    winner_endpoint_id: str,
    prompt: str,
    winner_latency_ms: int = 1000,
    losers: list[str] | None = None,
) -> dict[str, Any]:
    """Registra o voto do usuario na Arena e treina o Bandit LinUCB + EMA do Fast Pool."""
    features = extract_context_features(
        prompt=prompt,
        estimated_input_tokens=max(10, len(prompt) // 4),
        has_schema=False,
        heuristic_tier=ComplexityTier.TIER_2_DEEPSEEK,
    )
    reward = compute_composite_reward(
        succeeded=True,
        tier=ComplexityTier.TIER_2_DEEPSEEK,
        latency_ms=winner_latency_ms,
        cost_usd=0.0,
        verifier_passed=True,
    )
    await engine.bandit.record_outcome(
        correlation_id=f"{arena_id}_{winner_endpoint_id}",
        tier=ComplexityTier.TIER_2_DEEPSEEK,
        features=features,
        reward=min(1.0, reward + 0.15),
        source=f"arena_winner:{winner_endpoint_id}",
    )
    return {
        "ok": True,
        "arena_id": arena_id,
        "winner": winner_endpoint_id,
        "losers": losers or [],
        "bandit_reward": round(min(1.0, reward + 0.15), 4),
    }
