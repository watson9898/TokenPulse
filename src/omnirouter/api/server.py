from __future__ import annotations

import asyncio
import hmac
import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from omnirouter.config import AppConfig, SecretStore, load_config
from omnirouter.core.parallel_swarm import (
    SwarmTaskItem,
    record_arena_vote,
    run_live_arena,
    run_parallel_map_reduce,
)
from omnirouter.core.router import OmniRouterEngine
from omnirouter.domain.enums import ExecutionMode, normalize_provider_type
from omnirouter.domain.models import (
    ApprovalRequest,
    ConsentSetupPayload,
    HardwareProfile,
    QuotaOverview,
    RouteRequest,
)
from omnirouter.setup.auto_configurator import run_autonomous_configuration
from omnirouter.setup.auto_discover import discover_environment
from omnirouter.setup.consent_plan import build_consent_plan
from omnirouter.setup.self_check import run_self_check
from omnirouter.setup.workspace_diet import apply_workspace_diet, register_mcp_in_hosts
from omnirouter.storage.database import Database
from omnirouter.storage.repositories import Repository


class EventHub:
    """Hub pub/sub em memoria para Server-Sent Events (SSE)."""

    def __init__(self) -> None:
        self._queues: set[asyncio.Queue[dict[str, Any]]] = set()

    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=100)
        self._queues.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[dict[str, Any]]) -> None:
        self._queues.discard(q)

    def publish(self, event: dict[str, Any]) -> None:
        for q in list(self._queues):
            try:
                q.put_nowait(event)
            except asyncio.QueueFull:
                pass


class ModeChangeBody(BaseModel):
    mode: ExecutionMode


class BatchPauseBody(BaseModel):
    paused: bool


class BanditFeedbackBody(BaseModel):
    correlation_id: str
    accepted: bool
    escalated_to_tier: int | None = None


class FastPoolKeyBody(BaseModel):
    endpoint_id: str
    api_key: str


class SwarmItemBody(BaseModel):
    task_id: str = ""
    prompt: str
    system_prompt: str | None = None
    language: str = ""
    response_schema: dict[str, Any] | None = None
    mode: str = "chat"


class SwarmMapReduceBody(BaseModel):
    items: list[SwarmItemBody]
    max_concurrency: int = 4


class ArenaCompareBody(BaseModel):
    prompt: str
    system_prompt: str | None = None
    language: str = ""
    response_schema: dict[str, Any] | None = None
    mode: str = "chat"
    endpoint_ids: list[str] | None = None


class ArenaVoteBody(BaseModel):
    arena_id: str
    winner_endpoint_id: str
    prompt: str
    winner_latency_ms: int = 1000
    losers: list[str] = []


class WorkspaceDietBody(BaseModel):
    folder: str


class ApplyOllamaBody(BaseModel):
    tier1_model: str
    classifier_model: str
    num_ctx: int = 2048


class AccountManageBody(BaseModel):
    account_id: str = ""
    label: str = ""
    provider_type: str = "gemini_api"
    enabled: bool = True
    daily_token_limit: int = 1000000
    weekly_token_limit: int = 5000000
    cli_profile_dir: str | None = None


class AccountConnectBody(BaseModel):
    provider_type: str = "gemini_api"
    account_name: str = ""
    profile_name: str = ""
    api_key: str = ""
    launch_login: bool = True


def _recommend_ollama_for_hardware(p: HardwareProfile) -> dict[str, Any]:
    vram = float(p.vram_gb or 0.0)
    ram = float(p.ram_gb or 8.0)
    if vram >= 22.0:
        return {
            "tier_label": f"GPU Enthusiast ({vram:.0f} GB VRAM)",
            "tier1_model": "qwen3.8:27b",
            "classifier_model": "qwen3.5:4b",
            "alt_model": "qwen3-coder:30b",
            "num_ctx": 16384,
            "reason": "VRAM de sobra para rodar modelos grandes em alta velocidade com janelas longas e agentes de codigo locais.",
        }
    if vram >= 11.0:
        return {
            "tier_label": f"GPU Intermediaria-Alta ({vram:.0f} GB VRAM)",
            "tier1_model": "gemma4:12b",
            "classifier_model": "qwen3.5:4b",
            "alt_model": "qwen3.5:9b",
            "num_ctx": 8192,
            "reason": "Excelente equilibrio: gemma4:12b entrega otimo portugues e copy rapido, enquanto qwen3.5:4b classifica em milissegundos.",
        }
    if vram >= 6.0:
        return {
            "tier_label": f"GPU Intermediaria ({vram:.0f} GB VRAM)",
            "tier1_model": "qwen3.5:4b",
            "classifier_model": "qwen3.5:4b",
            "alt_model": "qwen2.5-coder:7b",
            "num_ctx": 4096,
            "reason": "qwen3.5:4b (~3,5 GB) cabe com folga na sua GPU e entrega otima qualidade em portugues, SEO e JSON.",
        }
    if vram >= 3.5:
        return {
            "tier_label": f"GPU Compacta ({vram:.0f} GB VRAM + {ram:.0f} GB RAM)",
            "tier1_model": "qwen2.5:3b",
            "classifier_model": "qwen2.5:3b",
            "alt_model": "qwen3.5:4b",
            "num_ctx": 2048,
            "reason": "qwen2.5:3b (~1,9 GB) cabe 100% na VRAM com folga para manter Windows, navegador e Blender fluidos. Se quiser mais qualidade no limite da GPU, teste qwen3.5:4b.",
        }
    if ram >= 14.0:
        return {
            "tier_label": f"Modo CPU ({ram:.0f} GB RAM)",
            "tier1_model": "qwen2.5:3b",
            "classifier_model": "qwen2.5:3b",
            "alt_model": "qwen2.5:1.5b",
            "num_ctx": 2048,
            "reason": "Sem GPU dedicada detectada; qwen2.5:3b roda estavel na RAM sem travar o sistema.",
        }
    return {
        "tier_label": f"Hardware Leve ({ram:.0f} GB RAM)",
        "tier1_model": "qwen2.5:1.5b",
        "classifier_model": "qwen2.5:1.5b",
        "alt_model": "qwen2.5:0.5b",
        "num_ctx": 1024,
        "reason": "Modelo ultraleve recomendado para preservar memoria RAM livre no Windows.",
    }


def create_app(project_root: Path | None = None) -> FastAPI:
    cfg, secrets = load_config(project_root)
    db = Database(cfg.db_path)
    repo = Repository(db)
    hub = EventHub()
    engine = OmniRouterEngine(cfg, secrets, repo, event_broadcaster=hub.publish)

    state: dict[str, Any] = {
        "cfg": cfg,
        "secrets": secrets,
        "db": db,
        "repo": repo,
        "engine": engine,
        "hub": hub,
        "last_profile": None,
    }

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        import os
        import threading
        await state["db"].initialize()
        await state["engine"].initialize()
        # Pre-aquece o monitor de CLIs em background para abertura instantanea do dashboard
        if not os.environ.get("PYTEST_CURRENT_TEST"):
            from omnirouter.core.cli_monitor import collect_cli_monitor_snapshot

            threading.Thread(
                target=collect_cli_monitor_snapshot,
                kwargs={"force_refresh": False},
                daemon=True,
            ).start()
        yield
        await state["engine"].shutdown()

    app = FastAPI(
        title="TokenPulse v3.0",
        version="3.0.0",
        description="Control Plane local de IA + Fast Pool gratis + SecretGuard + Cache Semantico + Bandit LinUCB + Verificador Zero-LLM + Map-Reduce Swarm & Arena.",
        lifespan=lifespan,
    )

    templates_dir = Path(__file__).parent / "templates"
    templates = Jinja2Templates(directory=str(templates_dir))

    def require_auth(authorization: str | None = Header(default=None)) -> None:
        expected = f"Bearer {state['cfg'].auth_token}"
        if not authorization or not hmac.compare_digest(authorization, expected):
            raise HTTPException(status_code=401, detail="Token de autorizacao local invalido.")

    # ------------------------------------------------------------------
    # Web UI: Setup Wizard & Dashboard
    # ------------------------------------------------------------------
    @app.get("/health", include_in_schema=False)
    async def health() -> dict[str, bool]:
        return {"ok": True}

    @app.get("/favicon.ico", include_in_schema=False)
    async def favicon() -> Response:
        for name in ("central_ia.ico", "tokenpulse.ico"):
            p = state["cfg"].project_root / "assets" / name
            if p.exists():
                return FileResponse(p, media_type="image/x-icon")
        ico = Path.home() / ".claude" / "icones" / "tokenpulse.ico"
        if ico.exists():
            return FileResponse(ico, media_type="image/x-icon")
        return Response(status_code=204)

    @app.get("/assets/{filename}", include_in_schema=False)
    async def serve_asset(filename: str) -> Response:
        if "/" in filename or "\\" in filename or ".." in filename:
            raise HTTPException(status_code=400, detail="Invalid filename")
        p = state["cfg"].project_root / "assets" / filename
        if not p.exists():
            raise HTTPException(status_code=404, detail="Not found")
        media = "image/png" if p.suffix.lower() == ".png" else "image/x-icon"
        return FileResponse(p, media_type=media)

    @app.get("/", response_class=HTMLResponse)
    async def root_redirect() -> RedirectResponse:
        target = "/dashboard" if state["cfg"].setup_completed else "/setup"
        return RedirectResponse(url=target)

    @app.get("/setup", response_class=HTMLResponse)
    async def setup_page(request: Request) -> HTMLResponse:
        return templates.TemplateResponse(
            request=request,
            name="onboarding.html",
            context={"auth_token": state["cfg"].auth_token},
        )

    @app.get("/dashboard", response_class=HTMLResponse)
    async def dashboard_page(request: Request) -> HTMLResponse:
        return templates.TemplateResponse(
            request=request,
            name="dashboard.html",
            context={
                "auth_token": state["cfg"].auth_token,
                "port": state["cfg"].port,
            },
        )

    # ------------------------------------------------------------------
    # Onboarding Autonomo API
    # ------------------------------------------------------------------
    @app.post("/setup/discover")
    async def setup_discover(_auth: None = Depends(require_auth)) -> dict[str, Any]:
        c: AppConfig = state["cfg"]
        profile: HardwareProfile = await discover_environment(c.ollama_base_url, c.port)
        state["last_profile"] = profile
        return build_consent_plan(profile)

    @app.post("/setup/apply")
    async def setup_apply(
        payload: ConsentSetupPayload, _auth: None = Depends(require_auth)
    ) -> dict[str, Any]:
        if not payload.consent_granted:
            raise HTTPException(status_code=400, detail="Consentimento obrigatorio.")
        c: AppConfig = state["cfg"]
        profile: HardwareProfile = state["last_profile"] or await discover_environment(
            c.ollama_base_url, c.port
        )

        async def _emit(step: str, pct: int, msg: str) -> None:
            state["hub"].publish({"type": "setup_progress", "step": step, "pct": pct, "message": msg})

        result = await run_autonomous_configuration(
            project_root=c.project_root,
            profile=profile,
            payload=payload,
            on_progress=_emit,
        )
        # Recarrega configuracao e contas em memoria sem exigir restart manual
        new_cfg, new_secrets = load_config(c.project_root)
        state["cfg"] = new_cfg
        state["secrets"] = new_secrets
        state["engine"].config = new_cfg
        state["engine"].secrets = new_secrets
        await state["repo"].upsert_accounts(new_cfg.accounts)
        await state["engine"].set_mode(payload.initial_mode)

        check = await run_self_check(new_cfg, new_secrets)
        return {"setup": result, "self_check": check}

    @app.get("/setup/self-check")
    async def setup_self_check(_auth: None = Depends(require_auth)) -> dict[str, Any]:
        return await run_self_check(state["cfg"], state["secrets"])

    # ------------------------------------------------------------------
    # Core Routing & FinOps API (/v1/*)
    # ------------------------------------------------------------------
    @app.post("/v1/route")
    async def api_route(
        req: RouteRequest,
        x_tokenpulse_bypass_approval: str | None = Header(default=None),
        _auth: None = Depends(require_auth),
    ) -> JSONResponse:
        try:
            bypass = str(x_tokenpulse_bypass_approval or "").strip().lower() in ("1", "true", "yes")
            res = await state["engine"].route(req, bypass_approval=bypass)
            return JSONResponse(content=res.model_dump(mode="json"))
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.get("/v1/finops/roi")
    async def api_finops_roi(
        window: str = "24h", _auth: None = Depends(require_auth)
    ) -> dict[str, Any]:
        roi = await state["repo"].get_honest_finops_roi(window=window)
        roi["bandit"] = await state["engine"].bandit.get_status()
        roi["fast_pool"] = state["engine"].fast_pool.get_status()
        return roi

    @app.get("/v1/fast-pool/status")
    async def api_fast_pool_status(_auth: None = Depends(require_auth)) -> dict[str, Any]:
        return state["engine"].fast_pool.get_status()

    @app.post("/v1/fast-pool/probe")
    async def api_fast_pool_probe(_auth: None = Depends(require_auth)) -> dict[str, Any]:
        eng: OmniRouterEngine = state["engine"]
        probes = await eng.fast_pool.probe_all_configured()
        return {"ok": True, "probes": probes, "pool": eng.fast_pool.get_status()}

    @app.post("/v1/swarm/map-reduce")
    async def api_swarm_map_reduce(
        body: SwarmMapReduceBody, _auth: None = Depends(require_auth)
    ) -> dict[str, Any]:
        if not body.items:
            raise HTTPException(status_code=400, detail="Envie pelo menos 1 subtarefa em 'items'.")
        if len(body.items) > 20:
            raise HTTPException(status_code=400, detail="Maximo de 20 subtarefas por lote Map-Reduce.")
        tasks = [
            SwarmTaskItem(
                task_id=it.task_id or f"task_{idx + 1}",
                prompt=it.prompt,
                system_prompt=it.system_prompt,
                language=it.language,
                response_schema=it.response_schema,
                mode=it.mode,
            )
            for idx, it in enumerate(body.items)
        ]
        return await run_parallel_map_reduce(
            state["engine"], tasks, max_concurrency=max(1, min(8, body.max_concurrency))
        )

    @app.post("/v1/arena/compare")
    async def api_arena_compare(
        body: ArenaCompareBody, _auth: None = Depends(require_auth)
    ) -> dict[str, Any]:
        if not body.prompt.strip():
            raise HTTPException(status_code=400, detail="Prompt vazio.")
        return await run_live_arena(
            state["engine"],
            prompt=body.prompt,
            system_prompt=body.system_prompt,
            language=body.language,
            response_schema=body.response_schema,
            mode=body.mode,
            endpoint_ids=body.endpoint_ids,
        )

    @app.post("/v1/arena/vote")
    async def api_arena_vote(
        body: ArenaVoteBody, _auth: None = Depends(require_auth)
    ) -> dict[str, Any]:
        return await record_arena_vote(
            state["engine"],
            arena_id=body.arena_id,
            winner_endpoint_id=body.winner_endpoint_id,
            prompt=body.prompt,
            winner_latency_ms=body.winner_latency_ms,
            losers=body.losers,
        )

    @app.post("/v1/fast-pool/key")
    async def api_fast_pool_set_key(
        body: FastPoolKeyBody, _auth: None = Depends(require_auth)
    ) -> dict[str, Any]:
        eng: OmniRouterEngine = state["engine"]
        ep = next(
            (p for p in eng.fast_pool.profiles if p.endpoint_id == body.endpoint_id.strip().lower()),
            None,
        )
        if ep is None:
            valid = [p.endpoint_id for p in eng.fast_pool.profiles]
            raise HTTPException(
                status_code=400,
                detail=f"endpoint_id invalido '{body.endpoint_id}'. Validos: {valid}",
            )
        cleaned = body.api_key.strip()
        if len(cleaned) <= 8:
            raise HTTPException(status_code=400, detail="API key muito curta ou vazia.")
        storage_backend = state["secrets"].set(ep.api_key_env, cleaned)
        return {
            "ok": True,
            "endpoint_id": ep.endpoint_id,
            "api_key_env": ep.api_key_env,
            "stored_in": storage_backend,
            "pool": eng.fast_pool.get_status(),
        }

    @app.get("/v1/bandit/status")
    async def api_bandit_status(_auth: None = Depends(require_auth)) -> dict[str, Any]:
        return await state["engine"].bandit.get_status()

    @app.post("/v1/feedback")
    async def api_bandit_feedback(
        body: BanditFeedbackBody, _auth: None = Depends(require_auth)
    ) -> dict[str, Any]:
        return await state["engine"].record_user_feedback(
            correlation_id=body.correlation_id,
            accepted=body.accepted,
            escalated_to_tier=body.escalated_to_tier,
        )

    @app.post("/v1/suggest")
    async def api_suggest(
        req: RouteRequest, _auth: None = Depends(require_auth)
    ) -> JSONResponse:
        res = await state["engine"].suggest(req)
        return JSONResponse(content=res.model_dump(mode="json"))

    @app.get("/v1/approvals")
    async def api_list_approvals(_auth: None = Depends(require_auth)) -> list[dict[str, Any]]:
        return await state["repo"].list_pending_approvals()

    @app.post("/v1/approvals/{decision_id}")
    async def api_resolve_approval(
        decision_id: str,
        body: ApprovalRequest,
        _auth: None = Depends(require_auth),
    ) -> JSONResponse:
        try:
            res = await state["engine"].resolve_approval(decision_id, body)
            return JSONResponse(content=res.model_dump(mode="json"))
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/v1/quotas/status")
    async def api_quotas_status(_auth: None = Depends(require_auth)) -> JSONResponse:
        eng: OmniRouterEngine = state["engine"]
        accounts = await eng.quota_manager.get_telemetry()
        finops = await state["repo"].get_finops_summary()
        ollama_ok = await eng.ollama.is_online() if state["cfg"].ollama_enabled else False
        color = await eng.quota_manager.health_color(eng.queue_worker.batch_paused)
        overview = QuotaOverview(
            mode=eng.mode,
            batch_paused=eng.queue_worker.batch_paused,
            health_color=color,
            accounts=accounts,
            ollama_online=ollama_ok,
            ollama_model=state["cfg"].tier1_ollama_model,
            deepseek_online=eng.is_deepseek_ready(),
            deepseek_mode=state["cfg"].deepseek_mode.value,
            deepseek_tokens_used=finops.get("deepseek_tokens_used", 0),
            deepseek_cost_usd=finops.get("deepseek_cost_usd", 0.0),
            total_tokens_saved=finops["total_tokens_saved"],
            cache_hits=finops["cache_hits"],
            mcp_delegations=finops.get("mcp_delegations", 0),
        )
        return JSONResponse(content=overview.model_dump(mode="json"))

    @app.post("/v1/workspace-diet")
    async def api_workspace_diet(
        body: WorkspaceDietBody, _auth: None = Depends(require_auth)
    ) -> dict[str, Any]:
        target = Path(body.folder).expanduser()
        if not target.exists():
            raise HTTPException(status_code=400, detail=f"Pasta nao encontrada: {target}")
        return apply_workspace_diet(target)

    @app.post("/v1/mcp/test")
    async def api_mcp_test(_auth: None = Depends(require_auth)) -> dict[str, Any]:
        from omnirouter.mcp.server import mcp as mcp_srv

        tools = list(mcp_srv._tool_manager._tools.keys()) if hasattr(mcp_srv, "_tool_manager") else [
            "delegate_code_task",
            "delegate_bulk_copy",
            "summarize_large_log",
            "check_budget_and_route",
        ]
        return {
            "ok": True,
            "server": "tokenpulse-mcp",
            "tools_count": len(tools),
            "tools": tools,
            "entry": register_mcp_in_hosts(state["cfg"].project_root, dry_run=True),
        }

    @app.post("/v1/mcp/register")
    async def api_mcp_register(_auth: None = Depends(require_auth)) -> dict[str, Any]:
        return register_mcp_in_hosts(state["cfg"].project_root, dry_run=False)

    @app.get("/v1/cli-monitor")
    async def api_cli_monitor(
        refresh: bool = False, _auth: None = Depends(require_auth)
    ) -> dict[str, Any]:
        from omnirouter.core.cli_monitor import collect_cli_monitor_snapshot

        return await asyncio.to_thread(collect_cli_monitor_snapshot, refresh)

    @app.get("/v1/decisions/recent")
    async def api_recent_decisions(_auth: None = Depends(require_auth)) -> list[dict[str, Any]]:
        return await state["repo"].list_recent_decisions(limit=25)

    @app.get("/v1/finops/history")
    async def api_finops_history(
        period: str = "day", _auth: None = Depends(require_auth)
    ) -> dict[str, Any]:
        from omnirouter.core.cli_monitor import collect_multi_ai_activity_history

        base = await state["repo"].get_savings_history(period=period)
        multi = await asyncio.to_thread(collect_multi_ai_activity_history, period)

        keys: list[str] = multi.get("keys") or []
        tok_map: dict[str, dict[str, int]] = multi.get("tokens") or {}
        evt_map: dict[str, dict[str, int]] = multi.get("events") or {}

        pts = base.get("points") or []
        local_vals = [int(p.get("saved", 0)) for p in pts]
        local_evts = [int(p.get("calls", 0)) for p in pts]

        series_meta = [
            ("antigravity", "Antigravity (Gemini)", "#60a5fa"),
            ("claude_code", "Claude Code", "#d97757"),
            ("codex", "OpenAI Codex", "#34d399"),
            ("opencode", "OpenCode / DeepSeek", "#c084fc"),
            ("local_saved", "Economia Local (Ollama/Cache)", "#f59e0b"),
        ]

        series: list[dict[str, Any]] = []
        for sid, slabel, scolor in series_meta:
            if sid == "local_saved":
                vals = local_vals[:len(pts)]
                evts = local_evts[:len(pts)]
            else:
                sb = tok_map.get(sid) or {}
                eb = evt_map.get(sid) or {}
                vals = [int(sb.get(k, 0)) for k in keys][:len(pts)]
                evts = [int(eb.get(k, 0)) for k in keys][:len(pts)]
                if len(vals) < len(pts):
                    vals.extend([0] * (len(pts) - len(vals)))
                    evts.extend([0] * (len(pts) - len(evts)))
            series.append({
                "id": sid,
                "label": slabel,
                "color": scolor,
                "total_tokens": sum(vals),
                "total_events": sum(evts),
                "values": vals,
                "events": evts,
            })

        for idx, pt in enumerate(pts):
            pt["by_ai"] = {s["id"]: s["values"][idx] for s in series}
            pt["total_activity"] = sum(s["values"][idx] for s in series)

        active_series = [s for s in series if s["total_tokens"] > 0]
        top_ai = max(active_series, key=lambda s: s["total_tokens"]) if active_series else None
        base["series"] = series
        base["total_all_ai_tokens"] = sum(s["total_tokens"] for s in series)
        base["top_ai"] = (
            {
                "id": top_ai["id"],
                "label": top_ai["label"],
                "color": top_ai["color"],
                "total_tokens": top_ai["total_tokens"],
                "total_events": top_ai["total_events"],
            }
            if top_ai
            else None
        )
        return base

    @app.get("/v1/system/hardware")
    async def api_system_hardware(_auth: None = Depends(require_auth)) -> dict[str, Any]:
        c: AppConfig = state["cfg"]
        if state["last_profile"] is None:
            state["last_profile"] = await discover_environment(c.ollama_base_url, c.port)
        p: HardwareProfile = state["last_profile"]
        data = p.model_dump(mode="json")
        data["recommendation"] = _recommend_ollama_for_hardware(p)
        data["current_tier1_model"] = c.tier1_ollama_model
        data["current_num_ctx"] = c.ollama_num_ctx
        return data

    @app.post("/v1/system/apply-ollama")
    async def api_apply_ollama(
        body: ApplyOllamaBody, _auth: None = Depends(require_auth)
    ) -> dict[str, Any]:
        import yaml

        c: AppConfig = state["cfg"]
        qpath = c.project_root / "config" / "quotas.yaml"
        qdata = yaml.safe_load(qpath.read_text(encoding="utf-8")) if qpath.exists() else {}
        qdata.setdefault("models", {})["tier1_ollama"] = body.tier1_model
        qdata["models"]["classifier_ollama"] = body.classifier_model
        qdata.setdefault("ollama", {})["enabled"] = True
        qdata["ollama"]["num_ctx"] = int(body.num_ctx)
        qpath.write_text(yaml.safe_dump(qdata, sort_keys=False, allow_unicode=True), encoding="utf-8")

        new_cfg, new_secrets = load_config(c.project_root)
        state["cfg"] = new_cfg
        state["secrets"] = new_secrets
        state["engine"].config = new_cfg
        state["engine"].secrets = new_secrets
        return {
            "ok": True,
            "tier1_model": new_cfg.tier1_ollama_model,
            "classifier_model": new_cfg.classifier_ollama_model,
            "num_ctx": new_cfg.ollama_num_ctx,
        }

    @app.get("/v1/accounts/manage")
    async def api_accounts_list(_auth: None = Depends(require_auth)) -> list[dict[str, Any]]:
        import yaml

        qpath = state["cfg"].project_root / "config" / "quotas.yaml"
        qdata = yaml.safe_load(qpath.read_text(encoding="utf-8")) if qpath.exists() else {}
        return list(qdata.get("accounts") or [])

    @app.post("/v1/accounts/manage")
    async def api_accounts_upsert(
        body: AccountManageBody, _auth: None = Depends(require_auth)
    ) -> dict[str, Any]:
        import re
        import yaml

        slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", body.account_id.strip().lower()).strip("_")
        if not slug:
            raise HTTPException(status_code=400, detail="ID de conta invalido.")
        try:
            prov_enum = normalize_provider_type(body.provider_type)
        except ValueError as exc:
            raise HTTPException(
                status_code=400,
                detail=f"Provedor invalido: '{body.provider_type}'.",
            ) from exc
        c: AppConfig = state["cfg"]
        qpath = c.project_root / "config" / "quotas.yaml"
        qdata = yaml.safe_load(qpath.read_text(encoding="utf-8")) if qpath.exists() else {}
        existing = next(
            (a for a in (qdata.get("accounts") or []) if a.get("account_id") == slug),
            None,
        )
        accs = [a for a in (qdata.get("accounts") or []) if a.get("account_id") != slug]
        base = dict(existing) if existing else {}
        base.update({
            "account_id": slug,
            "label": body.label.strip() or base.get("label") or slug,
            "enabled": bool(body.enabled),
            "provider_type": prov_enum.value,
            "api_key_env": base.get("api_key_env") or f"{slug.upper()}_API_KEY",
            "cli_profile_dir": (
                body.cli_profile_dir.strip()
                if body.cli_profile_dir is not None and body.cli_profile_dir.strip()
                else (base.get("cli_profile_dir") or f".profiles/{slug}")
            ),
            "daily_token_limit": max(1, int(body.daily_token_limit)),
            "weekly_token_limit": max(1, int(body.weekly_token_limit)),
            "daily_request_limit": int(base.get("daily_request_limit", 500)),
            "weekly_request_limit": int(base.get("weekly_request_limit", 2500)),
            "rpm_limit": int(base.get("rpm_limit", 15)),
            "tpm_limit": int(base.get("tpm_limit", 250000)),
        })
        accs.append(base)
        qdata["accounts"] = accs
        qpath.write_text(yaml.safe_dump(qdata, sort_keys=False, allow_unicode=True), encoding="utf-8")

        new_cfg, new_secrets = load_config(c.project_root)
        state["cfg"] = new_cfg
        state["secrets"] = new_secrets
        state["engine"].config = new_cfg
        state["engine"].secrets = new_secrets
        await state["repo"].upsert_accounts(new_cfg.accounts)
        from omnirouter.core.cli_monitor import invalidate_cli_monitor_cache

        invalidate_cli_monitor_cache()
        return {"ok": True, "accounts": accs}

    @app.delete("/v1/accounts/manage/{account_id}")
    async def api_accounts_delete(
        account_id: str, _auth: None = Depends(require_auth)
    ) -> dict[str, Any]:
        import yaml

        c: AppConfig = state["cfg"]
        qpath = c.project_root / "config" / "quotas.yaml"
        qdata = yaml.safe_load(qpath.read_text(encoding="utf-8")) if qpath.exists() else {}
        accs = [a for a in (qdata.get("accounts") or []) if a.get("account_id") != account_id]
        qdata["accounts"] = accs
        qpath.write_text(yaml.safe_dump(qdata, sort_keys=False, allow_unicode=True), encoding="utf-8")

        new_cfg, new_secrets = load_config(c.project_root)
        state["cfg"] = new_cfg
        state["secrets"] = new_secrets
        state["engine"].config = new_cfg
        state["engine"].secrets = new_secrets
        await state["repo"].delete_account(account_id)
        return {"ok": True, "accounts": accs}

    @app.post("/v1/accounts/connect")
    async def api_accounts_connect(
        body: AccountConnectBody, _auth: None = Depends(require_auth)
    ) -> dict[str, Any]:
        import os
        import re
        import shutil
        import subprocess
        import yaml
        from omnirouter.core.cli_monitor import (
            _resolve_real_home,
            invalidate_cli_monitor_cache,
        )

        try:
            prov_enum = normalize_provider_type(body.provider_type)
        except ValueError as exc:
            raise HTTPException(
                status_code=400,
                detail=f"Provedor invalido: '{body.provider_type}'.",
            ) from exc

        c: AppConfig = state["cfg"]
        home = _resolve_real_home()
        qpath = c.project_root / "config" / "quotas.yaml"
        qdata = yaml.safe_load(qpath.read_text(encoding="utf-8")) if qpath.exists() else {}
        existing_accs = list(qdata.get("accounts") or [])

        import threading
        from omnirouter.core.process_utils import hidden_subprocess_kwargs

        raw_name = body.account_name.strip()
        raw_profile = body.profile_name.strip()
        slug = ""
        profile_name = raw_profile
        label = raw_name
        cli_profile_dir = ""
        launched_login = False
        message = ""

        def _spawn_silent_oauth(cmd_args: list[str], extra_env: dict[str, str] | None = None) -> bool:
            """Executa login OAuth 100% em background (abre so o navegador, ZERO tela azul PowerShell)."""
            if not body.launch_login or os.environ.get("TOKENPULSE_NO_LAUNCH_LOGIN") == "1":
                return False
            env = os.environ.copy()
            if extra_env:
                env.update(extra_env)
            try:
                proc = subprocess.Popen(
                    cmd_args,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    **hidden_subprocess_kwargs(),
                )
            except Exception:
                return False

            def _watch() -> None:
                try:
                    proc.wait(timeout=300)
                except Exception:
                    pass
                invalidate_cli_monitor_cache()
                try:
                    from omnirouter.core.cli_monitor import collect_cli_monitor_snapshot
                    collect_cli_monitor_snapshot(force_refresh=True)
                except Exception:
                    pass
                state["hub"].publish({"type": "account_connected", "provider_type": prov_enum.value})

            threading.Thread(target=_watch, daemon=True).start()
            return True

        def _spawn_modern_tui(cmd_args: list[str]) -> bool:
            """Para CLIs interativos de menu (TUI), usa Windows Terminal escuro (nunca tela azul PowerShell)."""
            if not body.launch_login or os.environ.get("TOKENPULSE_NO_LAUNCH_LOGIN") == "1":
                return False
            if os.name == "nt":
                wt = shutil.which("wt") or shutil.which("wt.exe")
                if wt:
                    subprocess.Popen([wt, "new-tab", "--title", "TokenPulse - Conectar Conta", *cmd_args])
                    return True
                creationflags = getattr(subprocess, "CREATE_NEW_CONSOLE", 0x00000010)
                subprocess.Popen(["cmd.exe", "/c", *cmd_args], creationflags=creationflags)
                return True
            return False

        if prov_enum.value == "gemini_api":
            agy_env: dict[str, str] = {}
            if raw_profile.lower() == "default":
                slug = "account_a"
                profile_name = "default"
                label = raw_name or "Antigravity (Conta Principal)"
                cli_profile_dir = ".profiles/account_a"
                agy_env["USERPROFILE"] = str(home)
            else:
                if raw_profile:
                    prof_slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", raw_profile.lower()).strip("_") or "conta"
                    profile_name = raw_profile
                elif raw_name:
                    base_from_email = raw_name.split("@")[0] if "@" in raw_name else raw_name
                    prof_slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", base_from_email.lower()).strip("_") or "conta"
                    profile_name = prof_slug
                else:
                    profiles_root = home / ".agy-profiles"
                    idx = 2
                    while (profiles_root / f"conta_{idx}").exists():
                        idx += 1
                    prof_slug = f"conta_{idx}"
                    profile_name = prof_slug

                profile_dir = home / ".agy-profiles" / profile_name
                profile_dir.mkdir(parents=True, exist_ok=True)
                slug = f"agy_{prof_slug}" if not prof_slug.startswith("agy_") else prof_slug
                label = raw_name or f"Antigravity — {profile_name}"
                cli_profile_dir = str(profile_dir)
                agy_env["USERPROFILE"] = str(profile_dir)
                agy_env["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] = "1"

            agy_exe = Path(os.environ.get("LOCALAPPDATA", "")) / "agy" / "bin" / "agy.exe"
            if agy_exe.exists():
                launched_login = _spawn_silent_oauth([str(agy_exe), "login"], extra_env=agy_env)
                message = (
                    "Abrindo login oficial Google no seu navegador (sem janela de terminal). "
                    "Apos autenticar, o TokenPulse detecta seu e-mail e monitora automaticamente!"
                )
            else:
                message = (
                    "Conta preparada, mas agy.exe nao foi encontrado em %LOCALAPPDATA%\\agy\\bin. "
                    "Instale o Antigravity CLI para login automatico."
                )

        elif prov_enum.value == "claude_code":
            slug = "account_claude"
            label = raw_name or "Claude Code (Anthropic)"
            cli_profile_dir = str(home / ".claude")
            claude_bin = shutil.which("claude") or str(home / ".local" / "bin" / "claude.exe")
            launched_login = _spawn_silent_oauth([str(claude_bin), "auth", "login"])
            message = "Abrindo login oficial do Claude no navegador (sem janela de terminal). Apos autenticar, o monitoramento inicia automaticamente!"

        elif prov_enum.value == "openai_codex":
            slug = "account_codex"
            label = raw_name or "OpenAI Codex (ChatGPT)"
            cli_profile_dir = str(home / ".codex")
            codex_cmd = shutil.which("codex.cmd") or shutil.which("codex") or "codex"
            if str(codex_cmd).lower().endswith(".ps1"):
                codex_cmd = str(Path(codex_cmd).with_suffix(".cmd"))
            launched_login = _spawn_silent_oauth([str(codex_cmd), "login"])
            message = "Abrindo login oficial do ChatGPT / Codex no navegador (sem janela de terminal). Apos autenticar, a cota oficial sera lida automaticamente!"

        elif prov_enum.value == "opencode_cli":
            slug = "account_opencode"
            label = raw_name or "OpenCode CLI"
            cli_profile_dir = str(home / ".local" / "share" / "opencode")
            oc_cmd = shutil.which("opencode.cmd") or shutil.which("opencode") or "opencode"
            if str(oc_cmd).lower().endswith(".ps1"):
                oc_cmd = str(Path(oc_cmd).with_suffix(".cmd"))
            launched_login = _spawn_modern_tui([str(oc_cmd), "auth", "login"])
            message = "Assistente do OpenCode aberto no terminal! Apos conectar seu provedor, o consumo sera monitorado automaticamente."

        elif prov_enum.value == "deepseek_api":
            slug = "account_deepseek"
            label = raw_name or "DeepSeek API"
            cli_profile_dir = ".profiles/account_deepseek"
            api_key = body.api_key.strip()
            if not api_key:
                raise HTTPException(status_code=400, detail="Informe a chave API do DeepSeek para conectar.")
            env_path = c.project_root / ".env"
            lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.exists() else []
            updated = False
            new_lines = []
            for ln in lines:
                if ln.strip().startswith("DEEPSEEK_API_KEY="):
                    new_lines.append(f"DEEPSEEK_API_KEY={api_key}")
                    updated = True
                else:
                    new_lines.append(ln)
            if not updated:
                new_lines.append(f"DEEPSEEK_API_KEY={api_key}")
            env_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
            os.environ["DEEPSEEK_API_KEY"] = api_key
            message = "Chave DeepSeek API conectada com sucesso! Monitoramento ativo."

        elif prov_enum.value == "ollama":
            slug = "account_ollama"
            label = raw_name or "Ollama Local (Gratis)"
            cli_profile_dir = ".profiles/account_ollama"
            ollama_bin = shutil.which("ollama")
            if ollama_bin and body.launch_login and os.environ.get("TOKENPULSE_NO_LAUNCH_LOGIN") != "1":
                from omnirouter.core.process_utils import hidden_subprocess_kwargs
                try:
                    subprocess.Popen(
                        [ollama_bin, "serve"],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        **hidden_subprocess_kwargs(),
                    )
                except Exception:
                    pass
            message = "Ollama Local conectado! Sem login necessario — monitorando GPU/CPU local."

        # Upsert automatico em quotas.yaml sem exigir limite manual
        accs = [a for a in existing_accs if a.get("account_id") != slug]
        accs.append({
            "account_id": slug,
            "label": label,
            "enabled": True,
            "provider_type": prov_enum.value,
            "api_key_env": f"{slug.upper()}_API_KEY" if prov_enum.value != "deepseek_api" else "DEEPSEEK_API_KEY",
            "cli_profile_dir": cli_profile_dir or f".profiles/{slug}",
            "daily_token_limit": 1000000,
            "weekly_token_limit": 5000000,
            "daily_request_limit": 500,
            "weekly_request_limit": 2500,
            "rpm_limit": 15,
            "tpm_limit": 250000,
        })
        qdata["accounts"] = accs
        qpath.write_text(yaml.safe_dump(qdata, sort_keys=False, allow_unicode=True), encoding="utf-8")

        new_cfg, new_secrets = load_config(c.project_root)
        state["cfg"] = new_cfg
        state["secrets"] = new_secrets
        state["engine"].config = new_cfg
        state["engine"].secrets = new_secrets
        await state["repo"].upsert_accounts(new_cfg.accounts)
        invalidate_cli_monitor_cache()
        state["hub"].publish({"type": "account_connected", "account_id": slug, "provider_type": prov_enum.value})

        return {
            "ok": True,
            "account_id": slug,
            "label": label,
            "provider_type": prov_enum.value,
            "profile_name": profile_name,
            "launched_login": launched_login,
            "message": message,
        }

    @app.get("/v1/arsenal")
    async def api_arsenal(_auth: None = Depends(require_auth)) -> dict[str, Any]:
        cat_path = state["cfg"].project_root / "config" / "arsenal_catalog.json"
        if not cat_path.exists():
            return {"version": "2.5.0", "categories": []}
        return json.loads(cat_path.read_text(encoding="utf-8"))

    @app.post("/v1/mode")
    async def api_set_mode(
        body: ModeChangeBody, _auth: None = Depends(require_auth)
    ) -> dict[str, str]:
        await state["engine"].set_mode(body.mode)
        return {"mode": body.mode.value}

    @app.post("/v1/batch/pause")
    async def api_batch_pause(
        body: BatchPauseBody, _auth: None = Depends(require_auth)
    ) -> dict[str, bool]:
        state["engine"].queue_worker.set_batch_paused(body.paused)
        state["hub"].publish({"type": "batch_paused", "paused": body.paused})
        return {"paused": body.paused}

    @app.get("/v1/pipelines")
    async def api_list_pipelines(_auth: None = Depends(require_auth)) -> list[dict[str, Any]]:
        runs = await state["repo"].list_pipeline_runs(limit=20)
        return [r.model_dump(mode="json") for r in runs]

    @app.get("/v1/pipelines/{run_id}")
    async def api_get_pipeline(
        run_id: str, _auth: None = Depends(require_auth)
    ) -> dict[str, Any]:
        run = await state["repo"].get_pipeline_run(run_id)
        if not run:
            raise HTTPException(status_code=404, detail="Pipeline nao encontrado.")
        return run.model_dump(mode="json")

    @app.post("/v1/pipelines/{run_id}/resume")
    async def api_resume_pipeline(
        run_id: str, _auth: None = Depends(require_auth)
    ) -> dict[str, Any]:
        plan = await state["engine"].checkpoint_manager.get_resume_plan(run_id)
        if not plan:
            raise HTTPException(status_code=404, detail="Pipeline nao encontrado.")
        return plan

    @app.get("/v1/events/stream")
    async def api_events_stream(token: str | None = None, authorization: str | None = Header(default=None)):
        valid_token = state["cfg"].auth_token
        token_ok = token is not None and hmac.compare_digest(token, valid_token)
        auth_ok = authorization is not None and hmac.compare_digest(authorization, f"Bearer {valid_token}")
        if not token_ok and not auth_ok:
            raise HTTPException(status_code=401, detail="Nao autorizado.")

        async def _gen() -> AsyncIterator[str]:
            q = state["hub"].subscribe()
            try:
                yield f"data: {json.dumps({'type': 'connected'})}\n\n"
                while True:
                    try:
                        evt = await asyncio.wait_for(q.get(), timeout=20.0)
                        yield f"data: {json.dumps(evt, ensure_ascii=False)}\n\n"
                    except asyncio.TimeoutError:
                        yield ": keep-alive\n\n"
            finally:
                state["hub"].unsubscribe(q)

        return StreamingResponse(_gen(), media_type="text/event-stream")

    return app
