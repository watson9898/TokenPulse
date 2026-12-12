from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.panel import Panel
from rich.prompt import Confirm, Prompt
from rich.table import Table

from omnirouter.config import load_config
from omnirouter.domain.enums import ComplexityTier, ExecutionMode, ProviderType
from omnirouter.domain.models import ConsentSetupPayload
from omnirouter.setup.auto_configurator import run_autonomous_configuration
from omnirouter.setup.auto_discover import discover_environment
from omnirouter.setup.consent_plan import build_consent_plan
from omnirouter.setup.project_integrator import (
    apply_helper_integration,
    scan_project_for_gemini_calls,
)
from omnirouter.setup.self_check import run_self_check
from omnirouter.setup.workspace_diet import (
    apply_workspace_diet,
    plan_workspace_diet,
    register_mcp_in_hosts,
)

app = typer.Typer(help="OmniRouter AI v2.1 - Gateway Local Inteligente, MCP Enxuto & Balanceador 2x Gemini Pro.")
console = Console()


@app.command()
def start(
    open_browser: bool = typer.Option(True, "--open-browser/--no-browser", help="Abrir interface web automaticamente."),
    no_tray: bool = typer.Option(False, "--no-tray", help="Desativar icone na bandeja do Windows."),
) -> None:
    """Inicia o servidor local, worker de fila e icone na bandeja do Windows."""
    from omnirouter.main import run_server

    run_server(open_browser=open_browser, enable_tray=not no_tray)


@app.command()
def setup(
    cli: bool = typer.Option(False, "--cli", help="Executar assistente de consentimento no terminal."),
) -> None:
    """Executa diagnostico do PC, explica o plano e configura tudo apos seu 'Concordo'."""
    if not cli:
        from omnirouter.main import run_server

        run_server(open_browser=True, force_setup_page=True, enable_tray=True)
        return

    async def _run_cli_setup() -> None:
        cfg, _ = load_config()
        console.print(Panel("[bold cyan]OmniRouter AI v2.0 — Diagnostico do Computador[/bold cyan]"))
        profile = await discover_environment(cfg.ollama_base_url, cfg.port)
        plan = build_consent_plan(profile)

        hw_table = Table(title="Hardware & Ferramentas Detectadas")
        hw_table.add_column("Item", style="cyan")
        hw_table.add_column("Detectado", style="green")
        hw_table.add_row("Sistema", f"{profile.os_name}")
        hw_table.add_row("CPU / RAM", f"{profile.cpu_cores} nucleos / {profile.ram_gb} GB RAM")
        hw_table.add_row("GPU / VRAM", f"{profile.gpu_name or 'Nenhuma NVIDIA'} ({profile.vram_gb} GB)")
        hw_table.add_row("Ollama", "Online" if profile.ollama_running else ("Instalado" if profile.ollama_installed else "Ausente"))
        hw_table.add_row("Gemini CLI", "Detectada" if profile.gemini_cli_installed else "Nao encontrada")
        hw_table.add_row("Porta / Fuso", f"{profile.recommended_port} / {profile.timezone}")
        console.print(hw_table)

        console.print("\n[bold yellow]Plano de Acao (o que sera configurado automaticamente):[/bold yellow]")
        for idx, act in enumerate(plan["actions"], 1):
            console.print(f"  {idx}. [bold]{act['title']}[/bold] — {act['detail']}")

        if not Confirm.ask("\nVoce CONCORDA com este plano e autoriza a configuracao automatica?", default=True):
            console.print("[red]Configuracao cancelada. Nenhuma alteracao foi feita.[/red]")
            return

        key_a = Prompt.ask("Chave API da Conta Gemini Pro A (deixe vazio para usar perfil CLI)", default="", password=True)
        key_b = Prompt.ask("Chave API da Conta Gemini Pro B (deixe vazio para usar perfil CLI)", default="", password=True)
        mode_choice = Prompt.ask("Modo inicial", choices=["SUGGEST", "AUTO", "SHADOW"], default="SUGGEST")

        payload = ConsentSetupPayload(
            consent_granted=True,
            account_a_mode=ProviderType.GEMINI_API if key_a else ProviderType.GEMINI_CLI,
            account_a_api_key=key_a or None,
            account_b_mode=ProviderType.GEMINI_API if key_b else ProviderType.GEMINI_CLI,
            account_b_api_key=key_b or None,
            initial_mode=ExecutionMode(mode_choice),
        )

        async def _progress(_step: str, pct: int, msg: str) -> None:
            console.print(f"[cyan][{pct:3d}%][/cyan] {msg}")

        await run_autonomous_configuration(cfg.project_root, profile, payload, on_progress=_progress)
        new_cfg, new_secrets = load_config(cfg.project_root)
        check = await run_self_check(new_cfg, new_secrets)
        console.print(Panel(json.dumps(check, indent=2, ensure_ascii=False), title="Self-Check"))

    asyncio.run(_run_cli_setup())


@app.command()
def status() -> None:
    """Mostra o status em tempo real das 2 contas, cotas e economia de tokens."""
    from omnirouter.sdk.client import OmniClient

    client = OmniClient()
    data = client.quotas_status()
    table = Table(title=f"OmniRouter AI — Modo: {data['mode']} | Economia: {data['total_tokens_saved']} tokens")
    table.add_column("Conta")
    table.add_column("Diario")
    table.add_column("Semanal")
    table.add_column("RPM")
    table.add_column("Carga (Li)")
    table.add_column("Circuit")
    for acc in data["accounts"]:
        table.add_row(
            acc["label"],
            f"{acc['daily_tokens_used']}/{acc['daily_token_limit']} ({acc['daily_ratio']*100:.1f}%)",
            f"{acc['weekly_tokens_used']}/{acc['weekly_token_limit']} ({acc['weekly_ratio']*100:.1f}%)",
            f"{acc['rpm_current']}/{acc['rpm_limit']}",
            f"{acc['load_index']:.3f}",
            acc["circuit_state"],
        )
    console.print(table)


@app.command()
def route(
    prompt: str = typer.Argument(..., help="Pedido para classificar e rotear."),
    pipeline_tag: Optional[str] = typer.Option(None, "--tag", help="Tag do pipeline (ex: youtube_weekly_script)."),
    dry_run: bool = typer.Option(False, "--suggest", help="Apenas sugerir modelo sem executar."),
    tier: Optional[int] = typer.Option(None, "--tier", help="Forcar tier 0, 1, 2 ou 3."),
) -> None:
    """Envia um pedido ao OmniRouter local."""
    from omnirouter.sdk.client import OmniClient

    client = OmniClient()
    res = client.route(prompt=prompt, pipeline_tag=pipeline_tag, force_tier=tier, dry_run=dry_run)
    console.print_json(data=res)


@app.command()
def mode(new_mode: str = typer.Argument(..., help="AUTO, SUGGEST ou SHADOW")) -> None:
    """Alterna o modo de operacao em tempo real."""
    import httpx

    cfg, _ = load_config()
    chosen = ExecutionMode(new_mode.upper())
    resp = httpx.post(
        f"http://{cfg.host}:{cfg.port}/v1/mode",
        headers={"Authorization": f"Bearer {cfg.auth_token}"},
        json={"mode": chosen.value},
        timeout=5.0,
    )
    resp.raise_for_status()
    console.print(f"[green]Modo alterado para {chosen.value}.[/green]")


@app.command()
def integrate(
    folder: Path = typer.Argument(..., help="Pasta com seus scripts existentes (YouTube, 3D, APK ou lojas)."),
) -> None:
    """Escaneia scripts existentes, explica a integracao e aplica com backup apos consentimento."""
    cfg, _ = load_config()
    target = folder.resolve()
    candidates = scan_project_for_gemini_calls(target)
    console.print(f"[cyan]Pasta analisada:[/cyan] {target}")
    console.print(f"[yellow]Scripts com chamadas diretas ao Gemini detectados:[/yellow] {len(candidates)}")
    for c in candidates:
        console.print(f"  - {c.file_path}")

    console.print(
        "\nPlano: sera criado um arquivo auxiliar 'omni_bridge.py' na pasta e backups '.omni.bak' "
        "dos arquivos detectados (nenhum codigo original sera perdido)."
    )
    if not Confirm.ask("Voce CONCORDA em aplicar esta integracao?", default=True):
        console.print("[red]Cancelado.[/red]")
        return

    res = apply_helper_integration(target, port=cfg.port, candidates=candidates)
    console.print(f"[green]Integracao pronta![/green] Arquivo criado: {res['bridge_created']}")
    console.print("Use nos seus scripts: [bold]from omni_bridge import ask_ai[/bold]")


@app.command(name="mcp-serve")
def mcp_serve() -> None:
    """Inicia o servidor MCP enxuto (stdio, 4 tools) para Antigravity e Claude Code."""
    from omnirouter.mcp.server import run_mcp_stdio

    run_mcp_stdio()


@app.command()
def diet(
    folder: Path = typer.Argument(..., help="Pasta do projeto para aplicar dieta de tokens (.claudeignore, CLAUDE.md, PLAN.md)."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Aplicar sem pedir confirmacao interativa."),
) -> None:
    """Aplica dieta de contexto em um projeto (Explicar -> Concordar -> Backup .omni.bak -> Aplicar)."""
    plan = plan_workspace_diet(folder)
    console.print(Panel(f"[bold cyan]Dieta de Tokens — {plan['project_dir']}[/bold cyan]"))
    for item in plan["files"]:
        console.print(f"  - [{item['action']}] [bold]{item['path']}[/bold]: {item['detail']}")

    if not yes and not Confirm.ask("\nVoce CONCORDA em aplicar esta dieta (com backup .omni.bak)?", default=True):
        console.print("[red]Cancelado.[/red]")
        return

    res = apply_workspace_diet(folder)
    console.print(f"[green]Dieta aplicada![/green] Arquivos: {', '.join(res['files_touched'])}")


@app.command(name="register-mcp")
def register_mcp(
    yes: bool = typer.Option(False, "--yes", "-y", help="Registrar sem confirmacao interativa."),
) -> None:
    """Registra o servidor omnirouter-mcp no Antigravity e Claude Code com backup automatico."""
    cfg, _ = load_config()
    preview = register_mcp_in_hosts(cfg.project_root, dry_run=True)
    console.print_json(data=preview)
    if not yes and not Confirm.ask("Registrar omnirouter-mcp nos hosts acima (com backup .omni.bak)?", default=True):
        console.print("[red]Cancelado.[/red]")
        return
    res = register_mcp_in_hosts(cfg.project_root, dry_run=False)
    console.print_json(data=res)


@app.command()
def monitor() -> None:
    """Mostra em tempo real janelas CLI abertas, uso real das 2 contas Antigravity e OpenCode."""
    from omnirouter.core.cli_monitor import collect_cli_monitor_snapshot

    snap = collect_cli_monitor_snapshot()
    console.print(
        Panel(
            f"[bold green]Conta Recomendada Agora:[/bold green] {snap['recommended_antigravity_account']}\n"
            f"[dim]{snap['recommendation_reason']}[/dim]",
            title="OmniRouter AI v2.1 — Monitor de Janelas CLI",
        )
    )

    win_table = Table(title="Janelas / Processos CLI Abertos Agora")
    win_table.add_column("PID", style="cyan")
    win_table.add_column("Ferramenta", style="bold")
    win_table.add_column("Conta / Perfil")
    win_table.add_column("Status", style="green")
    for w in snap["active_windows"]:
        win_table.add_row(str(w["pid"]), f"{w['tool']} ({w['process']})", str(w["account"]), w["status"])
    if not snap["active_windows"]:
        win_table.add_row("-", "Nenhuma janela CLI aberta", "-", "-")
    console.print(win_table)

    acc_table = Table(title="Consumo Real das Sessoes CLI (Antigravity & OpenCode)")
    acc_table.add_column("Conta / Ferramenta")
    acc_table.add_column("Hoje")
    acc_table.add_column("Esta Semana")
    acc_table.add_column("Total")
    for a in snap["antigravity_accounts"]:
        acc_table.add_row(
            a["label"],
            f"{a['day_conversations']} convs / ~{a['estimated_day_tokens']:,} tok",
            f"{a['week_conversations']} convs / ~{a['estimated_week_tokens']:,} tok",
            f"{a['total_conversations']} convs",
        )
    oc = snap["opencode"]
    acc_table.add_row(
        f"OpenCode ({oc['last_model']})",
        f"{oc['day_messages']} msgs / {oc['day_tokens']:,} tok",
        f"{oc['week_messages']} msgs / {oc['week_tokens']:,} tok",
        f"{oc['total_sessions']} sessoes ($0.00)",
    )
    console.print(acc_table)
