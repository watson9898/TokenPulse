from __future__ import annotations

import ctypes
import os
import socket
import subprocess
import time
import urllib.request
import webbrowser
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
URL = "http://127.0.0.1:8765/dashboard"
HEALTH_URL = "http://127.0.0.1:8765/health"


def _hidden_kwargs() -> dict:
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = 0
    return {
        "creationflags": subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS,
        "startupinfo": si,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }


def _port_open() -> bool:
    try:
        with socket.create_connection(("127.0.0.1", 8765), timeout=0.12):
            return True
    except OSError:
        return False


def _server_up() -> bool:
    if not _port_open():
        return False
    try:
        with urllib.request.urlopen(HEALTH_URL, timeout=0.5) as resp:
            return resp.status == 200
    except Exception:
        return False


def _get_work_area() -> tuple[int, int, int, int]:
    class RECT(ctypes.Structure):
        _fields_ = [
            ("left", ctypes.c_long),
            ("top", ctypes.c_long),
            ("right", ctypes.c_long),
            ("bottom", ctypes.c_long),
        ]

    rect = RECT()
    SPI_GETWORKAREA = 0x0030
    if ctypes.windll.user32.SystemParametersInfoW(SPI_GETWORKAREA, 0, ctypes.byref(rect), 0):
        return rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top
    return 0, 0, 1920, 1040


def main() -> None:
    if not _server_up():
        pyw = PROJECT_ROOT / ".venv" / "Scripts" / "pythonw.exe"
        if pyw.exists():
            clean_env = os.environ.copy()
            clean_env.pop("AGY_CLI_FORCE_FILE_TOKEN_STORAGE", None)
            subprocess.Popen(
                [str(pyw), "-m", "omnirouter.main"],
                cwd=str(PROJECT_ROOT),
                env=clean_env,
                **_hidden_kwargs(),
            )
            for _ in range(90):
                time.sleep(0.08)
                if _server_up():
                    break

    left, top, width, height = _get_work_area()
    win_w = min(1360, int(width * 0.86))
    win_h = min(880, int(height * 0.88))
    pos_x = left + (width - win_w) // 2
    pos_y = top + (height - win_h) // 2

    pf86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    pf = os.environ.get("ProgramFiles", r"C:\Program Files")
    local_app = os.environ.get("LOCALAPPDATA", "")

    browsers = [
        Path(pf86) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        Path(pf) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        Path(pf) / "Google" / "Chrome" / "Application" / "chrome.exe",
        Path(local_app) / "Google" / "Chrome" / "Application" / "chrome.exe",
    ]
    app_exe = next((b for b in browsers if b.exists()), None)

    if app_exe:
        profile_dir = PROJECT_ROOT / "data" / "app_window_profile"
        profile_dir.mkdir(parents=True, exist_ok=True)
        subprocess.Popen(
            [
                str(app_exe),
                f"--app={URL}",
                f"--user-data-dir={profile_dir}",
                f"--window-size={win_w},{win_h}",
                f"--window-position={pos_x},{pos_y}",
            ],
            cwd=str(PROJECT_ROOT),
        )
    else:
        webbrowser.open(URL)


if __name__ == "__main__":
    main()
