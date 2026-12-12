from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Any

IGNORE_ENTRIES = [
    "# TokenPulse v2.2 - Dieta de Contexto (evita queimar tokens em binarios/midia)",
    "*.mp4",
    "*.mov",
    "*.mkv",
    "*.avi",
    "*.wav",
    "*.mp3",
    "*.stl",
    "*.obj",
    "*.fbx",
    "*.blend",
    "*.blend1",
    "*.3mf",
    "*.apk",
    "*.aab",
    "build/",
    "dist/",
    ".venv/",
    "node_modules/",
    "logs/",
    "*.log",
    "*.omni.bak",
]

COMPACT_CLAUDE_MD = """# Fluxo Arquiteto -> Operario -> Cirurgiao (TokenPulse)

Regras para economizar tokens no Antigravity (2x Gemini Pro) e Claude Code:
1. **Planeje curto (`PLAN.md`):** Liste apenas arquivos, assinaturas e passos antes de codar.
2. **Delegue trabalho rotineiro via MCP (`tokenpulse-mcp`):**
   - Boilerplate, testes unitarios, telas web/iOS, variacoes STL e lint -> `delegate_code_task` (DeepSeek/OpenCode).
   - Descricoes/SEO em lote (Mercado Livre, Hotmart, Cults3D, YouTube) -> `delegate_bulk_copy` (Ollama Local).
   - Logs grandes (Gradle, FFmpeg, Blender, pytest) -> `summarize_large_log` antes de ler no host.
   - Duvida de qual modelo usar -> `check_budget_and_route` (0 tokens).
3. **Revisao cirurgica:** Ao revisar codigo gerado, leia apenas `git diff` e a mensagem de erro exata.
4. **Sessoes limpas:** Uma tarefa por sessao; nunca arraste historico de tarefas antigas.
"""

PLAN_MD_TEMPLATE = """# PLAN.md — Plano Curto de Execucao

## Objetivo
- Descreva em 1-2 linhas o entregavel desta tarefa.

## Arquivos a Criar / Alterar
- `caminho/arquivo.py`: resumo curto da mudanca.

## Divisao de Execucao (Economia de Tokens)
- **Arquiteto (Gemini Pro / Antigravity):** Validacao do plano e decisoes criticas.
- **Operario (DeepSeek / OpenCode via `delegate_code_task`):** Implementacao e testes.
- **Local (Ollama via `delegate_bulk_copy` / `summarize_large_log`):** Copy, SEO e logs.
"""


def _backup_if_exists(path: Path) -> Path | None:
    if not path.exists():
        return None
    bak = path.with_name(path.name + ".omni.bak")
    shutil.copy2(path, bak)
    return bak


def plan_workspace_diet(project_dir: Path) -> dict[str, Any]:
    target = project_dir.resolve()
    return {
        "project_dir": str(target),
        "files": [
            {
                "path": str(target / ".claudeignore"),
                "action": "merge_with_backup" if (target / ".claudeignore").exists() else "create",
                "detail": "Bloqueia videos, audios, STLs, APKs, .venv, node_modules e logs da janela de contexto.",
            },
            {
                "path": str(target / "CLAUDE.md"),
                "action": "keep_existing" if (target / "CLAUDE.md").exists() else "create",
                "detail": "Cria guia ultracompacto (< 20 linhas) do fluxo Arquiteto -> Operario -> Cirurgiao.",
            },
            {
                "path": str(target / "PLAN.md"),
                "action": "keep_existing" if (target / "PLAN.md").exists() else "create",
                "detail": "Cria template curto de plano para delegar implementacao ao DeepSeek/OpenCode.",
            },
        ],
    }


def apply_workspace_diet(project_dir: Path) -> dict[str, Any]:
    target = project_dir.resolve()
    target.mkdir(parents=True, exist_ok=True)
    backups: list[str] = []
    created_or_updated: list[str] = []

    # 1. .claudeignore (mescla preservando linhas existentes)
    ignore_path = target / ".claudeignore"
    existing_lines: list[str] = []
    if ignore_path.exists():
        bak = _backup_if_exists(ignore_path)
        if bak:
            backups.append(str(bak))
        existing_lines = ignore_path.read_text(encoding="utf-8").splitlines()

    existing_set = {line.strip() for line in existing_lines}
    merged = list(existing_lines)
    for entry in IGNORE_ENTRIES:
        if entry.strip() not in existing_set:
            merged.append(entry)
    ignore_path.write_text("\n".join(merged).strip() + "\n", encoding="utf-8")
    created_or_updated.append(str(ignore_path))

    # 2. CLAUDE.md (nao sobrescreve se o usuario ja tiver um customizado)
    claude_md = target / "CLAUDE.md"
    if not claude_md.exists():
        claude_md.write_text(COMPACT_CLAUDE_MD.strip() + "\n", encoding="utf-8")
        created_or_updated.append(str(claude_md))

    # 3. PLAN.md
    plan_md = target / "PLAN.md"
    if not plan_md.exists():
        plan_md.write_text(PLAN_MD_TEMPLATE.strip() + "\n", encoding="utf-8")
        created_or_updated.append(str(plan_md))

    return {
        "ok": True,
        "project_dir": str(target),
        "files_touched": created_or_updated,
        "backups": backups,
    }


def build_mcp_server_entry(project_root: Path) -> dict[str, Any]:
    root = project_root.resolve()
    venv_omni = root / ".venv" / "Scripts" / "omni.exe"
    if venv_omni.exists():
        return {
            "command": str(venv_omni),
            "args": ["mcp-serve"],
            "env": {"OMNIROUTER_ROOT": str(root)},
        }
    venv_python = root / ".venv" / "Scripts" / "python.exe"
    return {
        "command": str(venv_python if venv_python.exists() else "python"),
        "args": ["-m", "omnirouter.cli.app", "mcp-serve"],
        "env": {"OMNIROUTER_ROOT": str(root)},
    }


def detect_host_mcp_configs() -> list[dict[str, Any]]:
    home = Path(os.environ.get("USERPROFILE") or Path.home())
    candidates = [
        ("Antigravity CLI (global)", home / ".gemini" / "config" / "mcp_config.json"),
        ("Antigravity CLI (Primary)", home / ".gemini" / "antigravity-cli" / "mcp_config.json"),
        ("Antigravity IDE (Primary)", home / ".gemini" / "antigravity" / "mcp_config.json"),
        ("Claude Code", home / ".claude.json"),
    ]
    found: list[dict[str, Any]] = []
    for label, path in candidates:
        if path.exists() or path.parent.exists():
            found.append({"host": label, "path": str(path), "exists": path.exists()})
    return found


def register_mcp_in_hosts(project_root: Path, dry_run: bool = False) -> dict[str, Any]:
    entry = build_mcp_server_entry(project_root)
    targets = detect_host_mcp_configs()
    results: list[dict[str, Any]] = []

    for item in targets:
        cfg_path = Path(item["path"])
        if not cfg_path.exists():
            results.append({"host": item["host"], "path": str(cfg_path), "status": "skipped_missing"})
            continue

        try:
            raw = cfg_path.read_text(encoding="utf-8")
            data = json.loads(raw) if raw.strip() else {}
            if not isinstance(data, dict):
                results.append({"host": item["host"], "path": str(cfg_path), "status": "skipped_invalid_json"})
                continue

            if dry_run:
                results.append({"host": item["host"], "path": str(cfg_path), "status": "ready"})
                continue

            bak = _backup_if_exists(cfg_path)
            servers = data.setdefault("mcpServers", {})
            if isinstance(servers, dict):
                servers.pop("omnirouter-mcp", None)
                servers["tokenpulse-mcp"] = entry
                cfg_path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
                results.append(
                    {
                        "host": item["host"],
                        "path": str(cfg_path),
                        "status": "registered",
                        "backup": str(bak) if bak else None,
                    }
                )
        except Exception as exc:
            results.append({"host": item["host"], "path": str(cfg_path), "status": f"error: {exc}"})

    return {"server_name": "tokenpulse-mcp", "entry": entry, "hosts": results}
