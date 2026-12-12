from __future__ import annotations

import re
import shutil
from dataclasses import dataclass
from pathlib import Path

GEMINI_IMPORT_PATTERNS = [
    re.compile(r"^\s*from\s+google\s+import\s+genai\b", re.MULTILINE),
    re.compile(r"^\s*import\s+google\.generativeai\b", re.MULTILINE),
    re.compile(r"generate_content\s*\(", re.MULTILINE),
]


@dataclass
class IntegrationCandidate:
    file_path: Path
    matches: list[str]
    snippet_preview: str


def scan_project_for_gemini_calls(target_dir: Path) -> list[IntegrationCandidate]:
    """Escaneia scripts Python existentes para sugerir integracao segura com o OmniRouter."""
    candidates: list[IntegrationCandidate] = []
    if not target_dir.exists():
        return candidates

    for py_file in target_dir.rglob("*.py"):
        if any(part in {".venv", "venv", "__pycache__", ".git", "node_modules"} for part in py_file.parts):
            continue
        try:
            content = py_file.read_text(encoding="utf-8")
        except Exception:
            continue
        if "OmniClient" in content or "omnirouter.sdk" in content:
            continue
        matched: list[str] = []
        for pat in GEMINI_IMPORT_PATTERNS:
            if pat.search(content):
                matched.append(pat.pattern)
        if matched:
            first_lines = "\n".join(content.splitlines()[:8])
            candidates.append(
                IntegrationCandidate(
                    file_path=py_file,
                    matches=matched,
                    snippet_preview=first_lines,
                )
            )
    return candidates


def apply_helper_integration(
    target_dir: Path,
    port: int = 8765,
    candidates: list[IntegrationCandidate] | None = None,
) -> dict[str, object]:
    """Cria backup .omni.bak e adiciona helper pronto omni_bridge.py na pasta do projeto."""
    found = candidates if candidates is not None else scan_project_for_gemini_calls(target_dir)
    bridge_path = target_dir / "omni_bridge.py"
    bridge_code = (
        '"""Ponte automatica gerada pelo OmniRouter AI — uso em 1 linha."""\n'
        "from omnirouter.sdk.client import OmniClient\n\n"
        f'_client = OmniClient(base_url="http://127.0.0.1:{port}")\n\n'
        "def ask_ai(prompt: str, pipeline_tag: str | None = None, system_prompt: str | None = None) -> str:\n"
        "    res = _client.route(prompt=prompt, pipeline_tag=pipeline_tag, system_prompt=system_prompt)\n"
        '    return str(res.get("response") or "")\n'
    )
    bridge_path.write_text(bridge_code, encoding="utf-8")

    backed_up: list[str] = []
    for cand in found:
        bak = cand.file_path.with_suffix(cand.file_path.suffix + ".omni.bak")
        if not bak.exists():
            shutil.copy2(cand.file_path, bak)
            backed_up.append(str(bak))

    return {
        "bridge_created": str(bridge_path),
        "candidates_found": len(found),
        "backups_created": backed_up,
    }
