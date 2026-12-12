from __future__ import annotations

import ctypes
import os
import platform
import shutil
import socket
import subprocess
from datetime import datetime

import httpx

from omnirouter.domain.models import HardwareProfile


def _detect_ram_gb() -> float:
    if platform.system() == "Windows":
        try:
            class MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            stat = MEMORYSTATUSEX()
            stat.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat))  # type: ignore[attr-defined]
            return round(stat.ullTotalPhys / (1024 ** 3), 1)
        except Exception:
            pass
    try:
        with open("/proc/meminfo", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("MemTotal:"):
                    kb = int(line.split()[1])
                    return round(kb / (1024 ** 2), 1)
    except Exception:
        pass
    return 8.0


def _detect_nvidia_gpu() -> tuple[str | None, float]:
    smi = shutil.which("nvidia-smi")
    if not smi:
        return None, 0.0
    try:
        out = subprocess.check_output(
            [smi, "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=5,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        ).strip()
        if not out:
            return None, 0.0
        first = out.splitlines()[0]
        parts = [p.strip() for p in first.split(",")]
        name = parts[0]
        vram_gb = round(float(parts[1]) / 1024.0, 1) if len(parts) > 1 else 0.0
        return name, vram_gb
    except Exception:
        return None, 0.0


def _find_free_port(preferred: int = 8765) -> int:
    for port in range(preferred, preferred + 20):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    return preferred


def _detect_timezone() -> str:
    try:
        tzinfo = datetime.now().astimezone().tzinfo
        name = str(tzinfo)
        if "Brasil" in name or "BRT" in name or "-03" in name or "Sao_Paulo" in name:
            return "America/Sao_Paulo"
        if "/" in name:
            return name
    except Exception:
        pass
    return "America/Sao_Paulo"


def _find_ollama_exe() -> str | None:
    found = shutil.which("ollama")
    if found:
        return found
    if platform.system() == "Windows":
        local_app = os.environ.get("LOCALAPPDATA", "")
        if local_app:
            candidate = os.path.join(local_app, "Programs", "Ollama", "ollama.exe")
            if os.path.exists(candidate):
                return candidate
    return None


async def discover_environment(
    ollama_base_url: str = "http://127.0.0.1:11434",
    preferred_port: int = 8765,
) -> HardwareProfile:
    """Auditoria somente-leitura do PC antes de qualquer instalacao ou configuracao."""
    gpu_name, vram_gb = _detect_nvidia_gpu()
    ollama_path = _find_ollama_exe()
    gemini_path = shutil.which("gemini")
    opencode_path = shutil.which("opencode")
    claude_path = shutil.which("claude")

    ollama_running = False
    ollama_models: list[str] = []
    try:
        async with httpx.AsyncClient(timeout=2.5) as client:
            resp = await client.get(f"{ollama_base_url.rstrip('/')}/api/tags")
            if resp.status_code == 200:
                ollama_running = True
                data = resp.json()
                ollama_models = [m.get("name", "") for m in data.get("models", []) if m.get("name")]
    except Exception:
        pass

    return HardwareProfile(
        os_name=platform.system(),
        os_version=platform.version(),
        cpu_cores=os.cpu_count() or 4,
        ram_gb=_detect_ram_gb(),
        gpu_name=gpu_name,
        vram_gb=vram_gb,
        ollama_installed=bool(ollama_path) or ollama_running,
        ollama_running=ollama_running,
        ollama_models=ollama_models,
        gemini_cli_installed=bool(gemini_path),
        gemini_cli_path=gemini_path,
        opencode_cli_installed=bool(opencode_path),
        opencode_cli_path=opencode_path,
        claude_cli_installed=bool(claude_path),
        claude_cli_path=claude_path,
        recommended_port=preferred_port,
        timezone=_detect_timezone(),
    )
