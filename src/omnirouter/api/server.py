from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from omnirouter.config import AppConfig, SecretStore, load_config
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


class WorkspaceDietBody(BaseModel):
    folder: str


class ApplyOllamaBody(BaseModel):
    tier1_model: str
    classifier_model: str
    num_ctx: int = 2048


class AccountManageBody(BaseModel):
    account_id: str
    label: str
    provider_type: str = "gemini_api"
    daily_token_limit: int = 1000000
    weekly_token_limit: int = 5000000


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
        await state["db"].initialize()
        await state["engine"].initialize()
        yield
        await state["engine"].shutdown()

    app = FastAPI(
        title="TokenPulse v2.9",
        version="2.9.0",
        description="Central Windows 11 + Claude Code de Cotas, Roteamento Inteligente & FinOps Local.",
        lifespan=lifespan,
    )

    templates_dir = Path(__file__).parent / "templates"
    templates = Jinja2Templates(directory=str(templates_dir))

    def require_auth(authorization: str | None = Header(default=None)) -> None:
        expected = f"Bearer {state['cfg'].auth_token}"
        if authorization != expected:
            raise HTTPException(status_code=401, detail="Token de autorizacao local invalido.")

    # ------------------------------------------------------------------
    # Web UI: Setup Wizard & Dashboard
    # ------------------------------------------------------------------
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
        req: RouteRequest, _auth: None = Depends(require_auth)
    ) -> JSONResponse:
        try:
            res = await state["engine"].route(req)
            return JSONResponse(content=res.model_dump(mode="json"))
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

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
        return await state["repo"].get_savings_history(period=period)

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
        accs = [a for a in (qdata.get("accounts") or []) if a.get("account_id") != slug]
        accs.append({
            "account_id": slug,
            "label": body.label.strip() or slug,
            "enabled": True,
            "provider_type": prov_enum.value,
            "api_key_env": f"{slug.upper()}_API_KEY",
            "cli_profile_dir": f".profiles/{slug}",
            "daily_token_limit": max(1, int(body.daily_token_limit)),
            "weekly_token_limit": max(1, int(body.weekly_token_limit)),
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
        if token != valid_token and authorization != f"Bearer {valid_token}":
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
