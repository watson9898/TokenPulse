from __future__ import annotations

import asyncio
import json
import re
import time
from pathlib import Path
from typing import Any

import httpx

try:
    from mcp.server.mcpserver import MCPServer as _MCPServer
except ImportError:
    from mcp.server.fastmcp import FastMCP as _MCPServer  # type: ignore[no-redef]

from omnirouter.config import AppConfig, load_config
from omnirouter.core.context_compressor import compress_context
from omnirouter.core.router import OmniRouterEngine
from omnirouter.domain.enums import ComplexityTier
from omnirouter.domain.models import RouteRequest, RouteResponse
from omnirouter.storage.database import Database
from omnirouter.storage.repositories import Repository

mcp = _MCPServer("tokenpulse-mcp")

_ERROR_PATTERN = re.compile(
    r"(?i)(error|exception|traceback|failed|fatal|caused by|syntaxerror|assert|exit code|warning:)"
)

_ENGINE_INSTANCE: OmniRouterEngine | None = None
_ENGINE_LOCK: asyncio.Lock | None = None
_HTTP_CLIENT: httpx.AsyncClient | None = None
_CACHED_CFG: AppConfig | None = None
_DAEMON_ONLINE: bool = False
_DAEMON_CHECKED_AT: float = 0.0


def _get_cfg() -> AppConfig:
    global _CACHED_CFG
    if _CACHED_CFG is None:
        cfg, _ = load_config()
        _CACHED_CFG = cfg
    return _CACHED_CFG


def _get_http_client() -> httpx.AsyncClient:
    global _HTTP_CLIENT
    if _HTTP_CLIENT is None or _HTTP_CLIENT.is_closed:
        _HTTP_CLIENT = httpx.AsyncClient(
            timeout=180.0,
            limits=httpx.Limits(max_connections=8, max_keepalive_connections=4),
        )
    return _HTTP_CLIENT


async def _is_daemon_online() -> bool:
    """Verifica com cache de 10s se o Control Plane HTTP (127.0.0.1:8765) esta ativo."""
    global _DAEMON_ONLINE, _DAEMON_CHECKED_AT
    now = time.monotonic()
    if now - _DAEMON_CHECKED_AT < 10.0:
        return _DAEMON_ONLINE
    cfg = _get_cfg()
    try:
        client = _get_http_client()
        resp = await client.get(f"http://{cfg.host}:{cfg.port}/health", timeout=1.5)
        _DAEMON_ONLINE = resp.status_code == 200
    except Exception:
        _DAEMON_ONLINE = False
    _DAEMON_CHECKED_AT = now
    return _DAEMON_ONLINE


async def _get_engine() -> OmniRouterEngine:
    """Fallback local singleton quando o daemon HTTP nao esta rodando."""
    global _ENGINE_INSTANCE, _ENGINE_LOCK
    if _ENGINE_LOCK is None:
        _ENGINE_LOCK = asyncio.Lock()
    async with _ENGINE_LOCK:
        if _ENGINE_INSTANCE is None:
            cfg, secrets = load_config()
            db = Database(cfg.db_path)
            await db.initialize()
            repo = Repository(db)
            engine = OmniRouterEngine(cfg, secrets, repo)
            await engine.initialize()
            _ENGINE_INSTANCE = engine
        return _ENGINE_INSTANCE


async def _route_via_control_plane(req: RouteRequest) -> RouteResponse:
    """Roteia preferencialmente pelo daemon HTTP unico (evita disputa SQLite e emite SSE ao vivo)."""
    if await _is_daemon_online():
        cfg = _get_cfg()
        try:
            client = _get_http_client()
            resp = await client.post(
                f"http://{cfg.host}:{cfg.port}/v1/route",
                headers={
                    "Authorization": f"Bearer {cfg.auth_token}",
                    "X-TokenPulse-Bypass-Approval": "1",
                },
                json=req.model_dump(mode="json"),
            )
            if resp.status_code == 200:
                return RouteResponse.model_validate(resp.json())
        except Exception:
            global _DAEMON_ONLINE
            _DAEMON_ONLINE = False

    engine = await _get_engine()
    return await engine.route(req, bypass_approval=True)


def _extract_relevant_log_lines(raw_text: str, focus: str = "errors", max_lines: int = 120) -> str:
    lines = raw_text.splitlines()
    if len(lines) <= max_lines:
        return "\n".join(lines)
    matched: list[str] = []
    focus_re = re.compile(re.escape(focus), re.IGNORECASE) if focus and focus != "errors" else _ERROR_PATTERN
    for idx, line in enumerate(lines):
        if focus_re.search(line) or _ERROR_PATTERN.search(line):
            start = max(0, idx - 1)
            end = min(len(lines), idx + 3)
            for snippet in lines[start:end]:
                if snippet not in matched[-4:]:
                    matched.append(snippet)
        if len(matched) >= max_lines:
            break
    if not matched:
        matched = lines[-max_lines:]
    return "\n".join(matched[:max_lines])


@mcp.tool()
async def delegate_code_task(
    instruction: str,
    file_context: str = "",
    language: str = "",
    mode: str = "chat",
    preferred_endpoint: str = "",
) -> str:
    """Offload code, tests, refactoring, OpenSCAD edits, or deep reasoning (mode='reasoner' -> NVIDIA Nemotron 3 Ultra 550B 1M ctx $0) to Fast Pool with AST Context Diet & deterministic verification."""
    is_reasoner = mode == "reasoner"
    diet_tokens_saved = 0
    diet_strategy = "passthrough"
    ctx_hdr = ""
    if file_context:
        comp = compress_context(
            file_context,
            instruction=instruction,
            language=language,
            max_chars=32000 if is_reasoner else 12000,
        )
        diet_tokens_saved = comp.tokens_saved
        diet_strategy = comp.strategy
        ctx_hdr = f"Contexto:\n{comp.text}\n\n"

    lang_hdr = f"Linguagem: {language}\n" if language else ""
    prompt = f"{lang_hdr}{ctx_hdr}Tarefa:\n{instruction}"
    meta: dict[str, Any] = {
        "source": "mcp",
        "language": language,
        "deepseek_mode": "reasoner" if is_reasoner else "chat",
        "diet_tokens_saved": diet_tokens_saved,
        "speculative_verify": True,
    }
    if preferred_endpoint.strip():
        meta["preferred_fast_endpoint"] = preferred_endpoint.strip().lower()
    req = RouteRequest(
        prompt=prompt,
        pipeline_tag="code_boilerplate",
        force_tier=ComplexityTier.TIER_2_DEEPSEEK,
        metadata=meta,
    )
    res = await _route_via_control_plane(req)
    return json.dumps(
        {
            "correlation_id": res.metadata.correlation_id,
            "model": res.metadata.model,
            "provider": res.metadata.provider.value,
            "tokens_saved": res.metadata.estimated_pro_tokens_saved,
            "diet_tokens_saved": res.metadata.diet_tokens_saved,
            "diet_strategy": diet_strategy,
            "cache_hit": res.metadata.cache_hit,
            "semantic_cache_hit": res.metadata.semantic_cache_hit,
            "verifier_gate": res.metadata.verifier_gate,
            "verifier_passed": res.metadata.verifier_passed,
            "speculative_escalated": res.metadata.speculative_escalated,
            "cost_usd": res.metadata.cost_usd,
            "output": res.response or "",
        },
        ensure_ascii=False,
    )


@mcp.tool()
async def delegate_bulk_copy(
    items_json: str,
    marketplace_or_channel: str,
) -> str:
    """Generate bulk titles, descriptions, and SEO tags for Mercado Livre, Hotmart, Cults3D, or YouTube via local Ollama/DeepSeek."""
    schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "channel": {"type": "string"},
            "items": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "title": {"type": "string"},
                        "description": {"type": "string"},
                        "tags": {"type": "array", "items": {"type": "string"}},
                    },
                    "required": ["title", "description", "tags"],
                },
            },
        },
        "required": ["channel", "items"],
    }
    prompt = (
        f"Gere titulos, descricoes e tags SEO otimizadas para {marketplace_or_channel} "
        f"a partir dos itens abaixo. Retorne APENAS JSON valido.\n\nITENS:\n{items_json[:10000]}"
    )
    req = RouteRequest(
        prompt=prompt,
        pipeline_tag="marketplace_copy",
        force_tier=ComplexityTier.TIER_1_LOCAL,
        response_schema=schema,
        metadata={"source": "mcp", "speculative_verify": True},
    )
    res = await _route_via_control_plane(req)
    return json.dumps(
        {
            "correlation_id": res.metadata.correlation_id,
            "model": res.metadata.model,
            "provider": res.metadata.provider.value,
            "tokens_saved": res.metadata.estimated_pro_tokens_saved,
            "cache_hit": res.metadata.cache_hit,
            "semantic_cache_hit": res.metadata.semantic_cache_hit,
            "verifier_passed": res.metadata.verifier_passed,
            "speculative_escalated": res.metadata.speculative_escalated,
            "parsed_json": res.parsed_json,
            "raw": None if res.parsed_json is not None else (res.response or ""),
        },
        ensure_ascii=False,
    )


@mcp.tool()
async def summarize_large_log(
    log_text_or_path: str,
    focus: str = "errors",
) -> str:
    """Filter and summarize huge Gradle/FFmpeg/Blender/pytest logs locally into <=25 root-cause lines to avoid bloating host context."""
    raw = log_text_or_path
    maybe_path = Path(log_text_or_path.strip().strip('"').strip("'"))
    if len(log_text_or_path) < 400 and maybe_path.exists() and maybe_path.is_file():
        raw = maybe_path.read_text(encoding="utf-8", errors="replace")

    filtered = _extract_relevant_log_lines(raw, focus=focus, max_lines=100)
    comp = compress_context(filtered, instruction=focus, max_chars=8000)
    prompt = (
        f"Resuma a causa raiz deste log (foco: {focus}) em NO MAXIMO 25 linhas objetivas, "
        f"citando arquivo/linha e acao corretiva:\n\n{comp.text}"
    )
    cfg = _get_cfg()
    req = RouteRequest(
        prompt=prompt,
        pipeline_tag="log_summary",
        force_tier=ComplexityTier.TIER_1_LOCAL if cfg.ollama_enabled else ComplexityTier.TIER_2_DEEPSEEK,
        metadata={"source": "mcp", "diet_tokens_saved": comp.tokens_saved},
    )
    try:
        res = await _route_via_control_plane(req)
        lines = (res.response or "").splitlines()[:25]
        return "\n".join(lines)
    except Exception:
        return "\n".join(filtered.splitlines()[:25])


@mcp.tool()
async def check_budget_and_route(task_description: str) -> str:
    """Classify task complexity (0 tokens) and recommend the best tool/account plus current daily/weekly quota balances."""
    cfg = _get_cfg()
    if await _is_daemon_online():
        try:
            client = _get_http_client()
            headers = {"Authorization": f"Bearer {cfg.auth_token}"}
            sug_r, q_r = await asyncio.gather(
                client.post(
                    f"http://{cfg.host}:{cfg.port}/v1/suggest",
                    headers=headers,
                    json={"prompt": task_description},
                ),
                client.get(f"http://{cfg.host}:{cfg.port}/v1/quotas/status", headers=headers),
            )
            if sug_r.status_code == 200 and q_r.status_code == 200:
                sug = sug_r.json()
                q = q_r.json()
                meta = sug.get("metadata") or {}
                tier_int = int(meta.get("tier", 3))
                tier = ComplexityTier(tier_int)
                tool_map = {
                    ComplexityTier.TIER_0_DETERMINISTIC: "Script Local (0 tokens)",
                    ComplexityTier.TIER_1_LOCAL: f"Ollama Local ({cfg.tier1_ollama_model})",
                    ComplexityTier.TIER_2_DEEPSEEK: "OpenCode + DeepSeek (delegate_code_task)",
                    ComplexityTier.TIER_3_FLASH: "Gemini Flash (Conta A/B balanceada)",
                    ComplexityTier.TIER_4_PRO: "Antigravity / Gemini Pro (Conta A/B balanceada) ou Claude Code",
                }
                accounts = q.get("accounts") or []
                enabled_accs = [a for a in accounts if a.get("enabled")]
                enabled_accs.sort(key=lambda a: float(a.get("load_index", 0.0)))
                best_acc = enabled_accs[0]["label"] if enabled_accs else None
                return json.dumps(
                    {
                        "control_plane": "daemon_http",
                        "recommended_tier": tier_int,
                        "recommended_tool": tool_map.get(tier, "Gemini Pro"),
                        "recommended_model": meta.get("model"),
                        "recommended_account": best_acc,
                        "reason": meta.get("reason"),
                        "tokens_saved_total": q.get("total_tokens_saved", 0),
                        "cache_hits": q.get("cache_hits", 0),
                        "accounts": [
                            {
                                "label": a["label"],
                                "daily_pct": round(float(a.get("daily_ratio", 0.0)) * 100, 1),
                                "weekly_pct": round(float(a.get("weekly_ratio", 0.0)) * 100, 1),
                                "load_index": a.get("load_index", 0.0),
                                "circuit": a.get("circuit_state", "CLOSED"),
                            }
                            for a in accounts
                        ],
                    },
                    ensure_ascii=False,
                )
        except Exception:
            pass

    engine = await _get_engine()
    suggestion = await engine.suggest(RouteRequest(prompt=task_description))
    accounts = await engine.quota_manager.get_telemetry()
    finops = await engine.repo.get_finops_summary()
    tier = suggestion.metadata.tier
    tool_map = {
        ComplexityTier.TIER_0_DETERMINISTIC: "Script Local (0 tokens)",
        ComplexityTier.TIER_1_LOCAL: f"Ollama Local ({engine.config.tier1_ollama_model})",
        ComplexityTier.TIER_2_DEEPSEEK: "OpenCode + DeepSeek (delegate_code_task)",
        ComplexityTier.TIER_3_FLASH: "Gemini Flash (Conta A/B balanceada)",
        ComplexityTier.TIER_4_PRO: "Antigravity / Gemini Pro (Conta A/B balanceada) ou Claude Code",
    }
    best_acc = None
    if accounts:
        enabled_accs = [a for a in accounts if a.enabled]
        if enabled_accs:
            enabled_accs.sort(key=lambda a: a.load_index)
            best_acc = enabled_accs[0].label

    return json.dumps(
        {
            "control_plane": "in_process_fallback",
            "recommended_tier": int(tier),
            "recommended_tool": tool_map.get(tier, "Gemini Pro"),
            "recommended_model": suggestion.metadata.model,
            "recommended_account": best_acc,
            "reason": suggestion.metadata.reason,
            "tokens_saved_total": finops["total_tokens_saved"],
            "cache_hits": finops["cache_hits"],
            "accounts": [
                {
                    "label": a.label,
                    "daily_pct": round(a.daily_ratio * 100, 1),
                    "weekly_pct": round(a.weekly_ratio * 100, 1),
                    "load_index": a.load_index,
                    "circuit": a.circuit_state.value,
                }
                for a in accounts
            ],
        },
        ensure_ascii=False,
    )


def run_mcp_stdio() -> None:
    """Inicia o servidor MCP enxuto em modo stdio."""
    mcp.run(transport="stdio")
