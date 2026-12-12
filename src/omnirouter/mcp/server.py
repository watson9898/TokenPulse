from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

try:
    from mcp.server.mcpserver import MCPServer as _MCPServer
except ImportError:
    from mcp.server.fastmcp import FastMCP as _MCPServer  # type: ignore[no-redef]

from omnirouter.config import load_config
from omnirouter.core.router import OmniRouterEngine
from omnirouter.domain.enums import ComplexityTier
from omnirouter.domain.models import RouteRequest
from omnirouter.storage.database import Database
from omnirouter.storage.repositories import Repository

mcp = _MCPServer("tokenpulse-mcp")

_ERROR_PATTERN = re.compile(
    r"(?i)(error|exception|traceback|failed|fatal|caused by|syntaxerror|assert|exit code|warning:)"
)


async def _get_engine() -> OmniRouterEngine:
    cfg, secrets = load_config()
    db = Database(cfg.db_path)
    await db.initialize()
    repo = Repository(db)
    engine = OmniRouterEngine(cfg, secrets, repo)
    await engine.initialize()
    return engine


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
) -> str:
    """Offload boilerplate, tests, web/iOS screens, OpenSCAD edits, or lint fixes to DeepSeek/OpenCode (saves Antigravity/Claude quota)."""
    engine = await _get_engine()
    try:
        lang_hdr = f"Linguagem: {language}\n" if language else ""
        ctx_hdr = f"Contexto:\n{file_context[:12000]}\n\n" if file_context else ""
        prompt = f"{lang_hdr}{ctx_hdr}Tarefa:\n{instruction}"
        req = RouteRequest(
            prompt=prompt,
            pipeline_tag="code_boilerplate",
            force_tier=ComplexityTier.TIER_2_DEEPSEEK,
            metadata={"source": "mcp", "deepseek_mode": "reasoner" if mode == "reasoner" else "chat"},
        )
        res = await engine.route(req, bypass_approval=True)
        return json.dumps(
            {
                "model": res.metadata.model,
                "provider": res.metadata.provider.value,
                "tokens_saved": res.metadata.estimated_pro_tokens_saved,
                "cost_usd": res.metadata.cost_usd,
                "output": res.response or "",
            },
            ensure_ascii=False,
        )
    finally:
        await engine.shutdown()


@mcp.tool()
async def delegate_bulk_copy(
    items_json: str,
    marketplace_or_channel: str,
) -> str:
    """Generate bulk titles, descriptions, and SEO tags for Mercado Livre, Hotmart, Cults3D, or YouTube via local Ollama/DeepSeek."""
    engine = await _get_engine()
    try:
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
            metadata={"source": "mcp"},
        )
        res = await engine.route(req, bypass_approval=True)
        return json.dumps(
            {
                "model": res.metadata.model,
                "provider": res.metadata.provider.value,
                "tokens_saved": res.metadata.estimated_pro_tokens_saved,
                "parsed_json": res.parsed_json,
                "raw": None if res.parsed_json is not None else (res.response or ""),
            },
            ensure_ascii=False,
        )
    finally:
        await engine.shutdown()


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
    engine = await _get_engine()
    try:
        prompt = (
            f"Resuma a causa raiz deste log (foco: {focus}) em NO MAXIMO 25 linhas objetivas, "
            f"citando arquivo/linha e acao corretiva:\n\n{filtered[:8000]}"
        )
        target_tier = (
            ComplexityTier.TIER_1_LOCAL
            if (engine.config.ollama_enabled and await engine.ollama.is_online())
            else ComplexityTier.TIER_2_DEEPSEEK
        )
        req = RouteRequest(
            prompt=prompt,
            pipeline_tag="log_summary",
            force_tier=target_tier,
            metadata={"source": "mcp"},
        )
        try:
            res = await engine.route(req, bypass_approval=True)
            lines = (res.response or "").splitlines()[:25]
            return "\n".join(lines)
        except Exception:
            return "\n".join(filtered.splitlines()[:25])
    finally:
        await engine.shutdown()


@mcp.tool()
async def check_budget_and_route(task_description: str) -> str:
    """Classify task complexity (0 tokens) and recommend the best tool/account plus current daily/weekly quota balances."""
    engine = await _get_engine()
    try:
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
                "recommended_tier": int(tier),
                "recommended_tool": tool_map.get(tier, "Gemini Pro"),
                "recommended_model": suggestion.metadata.model,
                "recommended_account": best_acc,
                "reason": suggestion.metadata.reason,
                "tokens_saved_total": finops["total_tokens_saved"],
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
    finally:
        await engine.shutdown()


def run_mcp_stdio() -> None:
    """Inicia o servidor MCP enxuto em modo stdio."""
    mcp.run(transport="stdio")
