from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

from omnirouter.providers.base import (
    BaseLLMProvider,
    ProviderError,
    ProviderResult,
    RateLimitError,
    estimate_tokens,
)


class GeminiCLIProvider(BaseLLMProvider):
    """Adapter para multiplos perfis isolados da Gemini CLI (HOME / GEMINI_CONFIG_DIR por conta)."""

    def __init__(self, profile_dir: Path, cli_binary: str | None = None):
        self.profile_dir = profile_dir
        self.cli_binary = cli_binary or shutil.which("gemini") or "gemini"

    async def generate(
        self,
        prompt: str,
        model_name: str,
        system_prompt: str | None = None,
        response_schema: dict[str, Any] | None = None,
        remote_cache_id: str | None = None,
    ) -> ProviderResult:
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        full_prompt = prompt
        if system_prompt:
            full_prompt = f"[INSTRUCOES DO SISTEMA]\n{system_prompt}\n\n[PEDIDO]\n{prompt}"
        if response_schema is not None:
            full_prompt += (
                f"\n\nResponda APENAS com JSON valido seguindo este esquema:\n"
                f"{json.dumps(response_schema, ensure_ascii=False)}"
            )

        env = os.environ.copy()
        env["HOME"] = str(self.profile_dir)
        env["USERPROFILE"] = str(self.profile_dir)
        env["GEMINI_CONFIG_DIR"] = str(self.profile_dir / ".gemini")

        cmd = [self.cli_binary, "-m", model_name, "-p", full_prompt]
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=180.0)
        except FileNotFoundError as exc:
            raise ProviderError(
                f"Executavel '{self.cli_binary}' nao encontrado no PATH."
            ) from exc
        except asyncio.TimeoutError as exc:
            raise ProviderError("Timeout ao aguardar resposta da Gemini CLI.") from exc

        out_text = stdout.decode("utf-8", errors="replace").strip()
        err_text = stderr.decode("utf-8", errors="replace").strip()

        if proc.returncode != 0:
            upper_err = err_text.upper()
            if any(k in upper_err for k in ("429", "QUOTA", "RATE LIMIT", "RESOURCE_EXHAUSTED")):
                raise RateLimitError(f"Gemini CLI Rate Limit: {err_text[:300]}")
            raise ProviderError(f"Gemini CLI falhou (exit={proc.returncode}): {err_text[:300]}")

        return ProviderResult(
            text=out_text,
            prompt_tokens=estimate_tokens(full_prompt),
            completion_tokens=estimate_tokens(out_text),
            cached_tokens=0,
            model_name=model_name,
        )
