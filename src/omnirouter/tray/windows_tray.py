from __future__ import annotations

import os
import subprocess
import threading
import time
import webbrowser
from pathlib import Path
from typing import Callable

import httpx


def send_windows_notification(title: str, message: str) -> None:
    try:
        from winotify import Notification  # type: ignore

        toast = Notification(app_id="TokenPulse", title=title, msg=message)
        toast.show()
    except Exception:
        pass


class WindowsTrayMonitor:
    """Icone dinamico na bandeja do Windows (Verde/Amarelo/Vermelho/Cinza) com menu de controle."""

    COLOR_MAP = {
        "green": (34, 197, 94, 255),
        "yellow": (234, 179, 8, 255),
        "red": (239, 68, 68, 255),
        "gray": (148, 163, 184, 255),
    }

    def __init__(
        self,
        base_url: str,
        auth_token: str,
        on_quit: Callable[[], None] | None = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.auth_token = auth_token
        self.on_quit = on_quit
        self._stop_event = threading.Event()
        self._icon = None
        self._last_color = "green"
        self._batch_paused = False

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.auth_token}"}

    def _build_icon_image(self, color_name: str):
        from PIL import Image, ImageDraw  # type: ignore

        rgba = self.COLOR_MAP.get(color_name, self.COLOR_MAP["green"])
        bundled_ico = Path(__file__).resolve().parents[3] / "assets" / "tokenpulse.ico"
        ico_path = bundled_ico if bundled_ico.exists() else (Path.home() / ".claude" / "icones" / "tokenpulse.ico")
        if ico_path.exists():
            try:
                resample = getattr(Image, "Resampling", Image).LANCZOS
                img = Image.open(ico_path).convert("RGBA").resize((64, 64), resample)
                draw = ImageDraw.Draw(img)
                # Bolinha de status no canto inferior direito
                draw.ellipse((38, 38, 62, 62), fill=(15, 23, 42, 255))
                draw.ellipse((41, 41, 59, 59), fill=rgba, outline=(255, 255, 255, 230), width=2)
                return img
            except Exception:
                pass

        img = Image.new("RGBA", (64, 64), (15, 23, 42, 255))
        draw = ImageDraw.Draw(img)
        draw.ellipse((6, 6, 58, 58), fill=rgba, outline=(255, 255, 255, 220), width=3)
        draw.ellipse((22, 22, 42, 42), fill=(15, 23, 42, 255))
        return img

    def _open_app_window(self) -> None:
        vbs = Path(__file__).resolve().parents[3] / "scripts" / "launch_tokenpulse.vbs"
        if os.name == "nt" and vbs.exists():
            try:
                subprocess.Popen(
                    ["wscript.exe", str(vbs)],
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
                return
            except Exception:
                pass
        webbrowser.open(f"{self.base_url}/dashboard")

    def _set_mode(self, mode: str) -> None:
        try:
            httpx.post(
                f"{self.base_url}/v1/mode",
                headers=self._headers(),
                json={"mode": mode},
                timeout=5.0,
            )
            send_windows_notification("TokenPulse", f"Modo alterado para {mode}.")
        except Exception:
            pass

    def _toggle_batch(self) -> None:
        self._batch_paused = not self._batch_paused
        try:
            httpx.post(
                f"{self.base_url}/v1/batch/pause",
                headers=self._headers(),
                json={"paused": self._batch_paused},
                timeout=5.0,
            )
        except Exception:
            pass

    def _poll_status_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                resp = httpx.get(
                    f"{self.base_url}/v1/quotas/status",
                    headers=self._headers(),
                    timeout=4.0,
                )
                if resp.status_code == 200 and self._icon is not None:
                    data = resp.json()
                    color = data.get("health_color", "green")
                    mode = data.get("mode", "AUTO")
                    ollama_str = "ON" if data.get("ollama_online") else "OFF"
                    saved = int(data.get("total_tokens_saved") or 0)
                    hits = int(data.get("cache_hits") or 0)
                    tip = f"TokenPulse ({mode})\nOllama: {ollama_str} | Cache: {hits}\nEconomia: {saved:,} tokens"
                    self._icon.title = tip[:127]
                    if color != self._last_color:
                        self._icon.icon = self._build_icon_image(color)
                        if color == "red":
                            send_windows_notification(
                                "TokenPulse - Alerta de Cota",
                                "Uma conta atingiu limite critico ou sofreu 429. Failover ativo.",
                            )
                        self._last_color = color
            except Exception:
                pass
            self._stop_event.wait(10.0)

    def start_background(self) -> bool:
        """Inicia o icone em thread separada. Retorna False se ambiente headless."""
        try:
            import pystray  # type: ignore
        except Exception:
            return False

        def _quit_action(icon, _item):
            self._stop_event.set()
            icon.stop()
            if self.on_quit:
                self.on_quit()

        menu = pystray.Menu(
            pystray.MenuItem("Abrir TokenPulse", lambda: self._open_app_window(), default=True),
            pystray.MenuItem("Configuracoes", lambda: webbrowser.open(f"{self.base_url}/setup")),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Modo AUTO (Autonomo)", lambda: self._set_mode("AUTO")),
            pystray.MenuItem("Modo SUGGEST (Confirmar)", lambda: self._set_mode("SUGGEST")),
            pystray.MenuItem("Modo SHADOW (Calibracao)", lambda: self._set_mode("SHADOW")),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Pausar / Retomar Fila Batch", lambda: self._toggle_batch()),
            pystray.MenuItem("Sair do TokenPulse", _quit_action),
        )

        self._icon = pystray.Icon(
            "TokenPulse",
            self._build_icon_image("green"),
            "TokenPulse — Monitor de IAs",
            menu,
        )

        threading.Thread(target=self._poll_status_loop, daemon=True).start()
        threading.Thread(target=self._icon.run, daemon=True).start()
        return True

    def stop(self) -> None:
        self._stop_event.set()
        if self._icon is not None:
            try:
                self._icon.stop()
            except Exception:
                pass
