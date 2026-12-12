from __future__ import annotations

import os
import sys
import threading
import time
import webbrowser

import uvicorn

from omnirouter.config import load_config
from omnirouter.tray.windows_tray import WindowsTrayMonitor


def _ensure_stdio_for_pythonw(log_dir) -> None:
    """Evita crash do uvicorn sob pythonw.exe no Windows quando stdout/stderr sao None."""
    if sys.stdout is None or sys.stderr is None:
        log_dir.mkdir(parents=True, exist_ok=True)
        fh = open(log_dir / "omnirouter_server.log", "a", encoding="utf-8", buffering=1)
        if sys.stdout is None:
            sys.stdout = fh  # type: ignore[assignment]
        if sys.stderr is None:
            sys.stderr = fh  # type: ignore[assignment]


def run_server(
    open_browser: bool = False,
    force_setup_page: bool = False,
    enable_tray: bool = True,
) -> None:
    cfg, _ = load_config()
    _ensure_stdio_for_pythonw(cfg.log_dir)
    base_url = f"http://{cfg.host}:{cfg.port}"
    target_path = "/setup" if (force_setup_page or not cfg.setup_completed) else "/dashboard"

    tray: WindowsTrayMonitor | None = None
    if enable_tray:
        tray = WindowsTrayMonitor(
            base_url=base_url,
            auth_token=cfg.auth_token,
            on_quit=lambda: os._exit(0),
        )
        tray.start_background()

    if open_browser:
        def _open_when_ready() -> None:
            time.sleep(1.5)
            webbrowser.open(f"{base_url}{target_path}")

        threading.Thread(target=_open_when_ready, daemon=True).start()

    uvicorn.run(
        "omnirouter.api.server:create_app",
        factory=True,
        host=cfg.host,
        port=cfg.port,
        log_level="info",
    )


if __name__ == "__main__":
    run_server(open_browser=False, enable_tray=True)
