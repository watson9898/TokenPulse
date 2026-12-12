from __future__ import annotations

from typing import Any

import httpx

from omnirouter.config import load_config


class OmniClient:
    """Cliente Python drop-in para conectar seus scripts de YouTube, 3D/STL, APK e lojas ao OmniRouter."""

    def __init__(self, base_url: str | None = None, auth_token: str | None = None, timeout: float = 180.0):
        if not base_url or not auth_token:
            cfg, _ = load_config()
            self.base_url = (base_url or f"http://{cfg.host}:{cfg.port}").rstrip("/")
            self.auth_token = auth_token or cfg.auth_token
        else:
            self.base_url = base_url.rstrip("/")
            self.auth_token = auth_token
        self.timeout = timeout

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.auth_token}", "Content-Type": "application/json"}

    def route(
        self,
        prompt: str,
        *,
        system_prompt: str | None = None,
        pipeline_tag: str | None = None,
        response_schema: dict[str, Any] | None = None,
        run_id: str | None = None,
        step_name: str | None = None,
        step_index: int = 0,
        priority: int = 2,
        force_tier: int | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "prompt": prompt,
            "system_prompt": system_prompt,
            "pipeline_tag": pipeline_tag,
            "response_schema": response_schema,
            "run_id": run_id,
            "step_name": step_name,
            "step_index": step_index,
            "priority": priority,
            "force_tier": force_tier,
            "dry_run": dry_run,
        }
        with httpx.Client(timeout=self.timeout) as client:
            resp = client.post(f"{self.base_url}/v1/route", headers=self._headers(), json=payload)
            resp.raise_for_status()
            return dict(resp.json())

    def suggest(self, prompt: str, pipeline_tag: str | None = None) -> dict[str, Any]:
        with httpx.Client(timeout=30.0) as client:
            resp = client.post(
                f"{self.base_url}/v1/suggest",
                headers=self._headers(),
                json={"prompt": prompt, "pipeline_tag": pipeline_tag},
            )
            resp.raise_for_status()
            return dict(resp.json())

    def quotas_status(self) -> dict[str, Any]:
        with httpx.Client(timeout=15.0) as client:
            resp = client.get(f"{self.base_url}/v1/quotas/status", headers=self._headers())
            resp.raise_for_status()
            return dict(resp.json())
