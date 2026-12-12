from __future__ import annotations

import asyncio
import json
import os
import subprocess
from typing import Any

from omnirouter.providers.base import ProviderError, ProviderResult


class DeterministicProvider:
    """Executor seguro para scripts locais cadastrados (Tier 0 - 0 tokens)."""

    def __init__(self, registered_scripts: dict[str, dict[str, Any]]):
        self.registered_scripts = registered_scripts

    async def execute(
        self,
        script_key: str | None,
        prompt: str,
        metadata: dict[str, Any] | None = None,
    ) -> ProviderResult:
        key = script_key or "generic_dispatcher"
        entry = self.registered_scripts.get(key)
        if not entry:
            return ProviderResult(
                text=json.dumps(
                    {
                        "tier0_handled": True,
                        "script_key": key,
                        "status": "not_bound",
                        "message": (
                            f"Tarefa classificada como Tier 0 (0 tokens). "
                            f"Configure o comando de '{key}' em config/routing_rules.yaml "
                            f"para execucao automatica direta."
                        ),
                    },
                    ensure_ascii=False,
                ),
                prompt_tokens=0,
                completion_tokens=0,
                model_name=f"deterministic:{key}",
            )

        command = entry.get("command") or []
        if not command:
            return ProviderResult(
                text=json.dumps(
                    {
                        "tier0_handled": True,
                        "script_key": key,
                        "status": "ready_for_binding",
                        "description": entry.get("description", ""),
                        "payload": metadata or {"prompt": prompt},
                    },
                    ensure_ascii=False,
                ),
                prompt_tokens=0,
                completion_tokens=0,
                model_name=f"deterministic:{key}",
            )

        payload = json.dumps({"prompt": prompt, "metadata": metadata or {}}, ensure_ascii=False)
        proc = await asyncio.create_subprocess_exec(
            *command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        stdout, stderr = await proc.communicate(payload.encode("utf-8"))
        if proc.returncode != 0:
            raise ProviderError(
                f"Script Tier 0 '{key}' falhou (exit={proc.returncode}): {stderr.decode('utf-8', errors='replace')}"
            )
        return ProviderResult(
            text=stdout.decode("utf-8", errors="replace").strip(),
            prompt_tokens=0,
            completion_tokens=0,
            model_name=f"deterministic:{key}",
        )
