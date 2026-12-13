from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from omnirouter.core.process_utils import hidden_subprocess_kwargs

# Cache stale-while-revalidate (retorna em <1ms e atualiza em background)
_QUOTA_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_QUOTA_REFRESHING: set[str] = set()
_QUOTA_CACHE_TTL_SECONDS = 45.0
_EMAIL_CACHE: dict[str, tuple[float, str | None]] = {}
_EMAIL_CACHE_TTL_SECONDS = 300.0
_WINDOWS_CACHE: tuple[float, list[dict[str, Any]]] = (0.0, [])
_WINDOWS_CACHE_TTL_SECONDS = 12.0
_SNAPSHOT_CACHE: tuple[float, dict[str, Any]] | None = None
_SNAPSHOT_CACHE_TTL_SECONDS = 15.0
_SNAPSHOT_REFRESHING = False
_SNAPSHOT_LOCK = threading.Lock()


def invalidate_cli_monitor_cache() -> None:
    """Limpa caches de cota e autenticacao apos login/conexao de nova conta."""
    global _SNAPSHOT_CACHE
    _QUOTA_CACHE.clear()
    _EMAIL_CACHE.clear()
    with _SNAPSHOT_LOCK:
        _SNAPSHOT_CACHE = None


def fetch_agy_account_email(profile_dir: Path | None = None, force: bool = False) -> str | None:
    """Detecta o e-mail Google autenticado em um perfil Antigravity via 'agy login --status'."""
    cache_key = str(profile_dir) if profile_dir else "default"
    now_mono = time.monotonic()
    if not force and cache_key in _EMAIL_CACHE:
        ts, cached_email = _EMAIL_CACHE[cache_key]
        if (now_mono - ts) < _EMAIL_CACHE_TTL_SECONDS:
            return cached_email

    local_app = os.environ.get("LOCALAPPDATA", "")
    agy_exe = Path(local_app) / "agy" / "bin" / "agy.exe"
    if not agy_exe.exists():
        return None

    env = os.environ.copy()
    if profile_dir is not None:
        env["USERPROFILE"] = str(profile_dir)
        env["HOME"] = str(profile_dir)
        env["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] = "1"
    else:
        real_home = str(_resolve_real_home())
        env["USERPROFILE"] = real_home
        env["HOME"] = real_home
        env.pop("AGY_CLI_FORCE_FILE_TOKEN_STORAGE", None)

    email: str | None = None
    try:
        out = subprocess.check_output(
            [str(agy_exe), "login", "--status"],
            env=env,
            stdin=subprocess.DEVNULL,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=10,
            **hidden_subprocess_kwargs(),
        ).strip()
        m = re.search(r"Signed in as\s+([^\s()]+@[^\s()]+)", out, flags=re.IGNORECASE)
        if m:
            email = m.group(1).strip()
    except Exception:
        email = None

    _EMAIL_CACHE[cache_key] = (now_mono, email)
    return email


def _window_start_epochs() -> tuple[float, float]:
    local_now = datetime.now().astimezone()
    day_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    week_start = day_start - timedelta(days=local_now.weekday())
    return day_start.timestamp(), week_start.timestamp()


def _format_reset_countdown(reset_iso: str | None) -> dict[str, str]:
    if not reset_iso:
        return {"countdown": "—", "local_time": "—"}
    try:
        dt_utc = datetime.fromisoformat(reset_iso.replace("Z", "+00:00"))
        dt_local = dt_utc.astimezone()
        now_local = datetime.now().astimezone()
        delta = dt_local - now_local
        total_sec = max(0, int(delta.total_seconds()))
        days, rem = divmod(total_sec, 86400)
        hours, rem = divmod(rem, 3600)
        mins = rem // 60

        if total_sec == 0:
            countdown = "Renovando agora"
        elif days > 0:
            countdown = f"em {days}d {hours}h"
        elif hours > 0:
            countdown = f"em {hours}h {mins:02d}m"
        else:
            countdown = f"em {mins}m"

        if dt_local.date() == now_local.date():
            local_str = f"hoje as {dt_local.strftime('%H:%M')}"
        else:
            local_str = dt_local.strftime("%d/%m as %H:%M")

        return {"countdown": countdown, "local_time": local_str}
    except Exception:
        return {"countdown": "—", "local_time": reset_iso}


def fetch_official_agy_usage(profile_dir: Path | None = None, force: bool = False) -> dict[str, Any]:
    """Consulta a cota oficial em tempo real via 'agy usage --json' com stale-while-revalidate."""
    cache_key = str(profile_dir) if profile_dir else "default"
    now_mono = time.monotonic()
    if not force and cache_key in _QUOTA_CACHE:
        ts, cached = _QUOTA_CACHE[cache_key]
        if (now_mono - ts) < _QUOTA_CACHE_TTL_SECONDS:
            return cached
        # Stale-while-revalidate: devolve imediatamente e atualiza em background
        if cache_key not in _QUOTA_REFRESHING:
            _QUOTA_REFRESHING.add(cache_key)
            def _bg() -> None:
                try:
                    fetch_official_agy_usage(profile_dir=profile_dir, force=True)
                finally:
                    _QUOTA_REFRESHING.discard(cache_key)
            threading.Thread(target=_bg, daemon=True).start()
        return cached

    local_app = os.environ.get("LOCALAPPDATA", "")
    agy_exe = Path(local_app) / "agy" / "bin" / "agy.exe"
    if not agy_exe.exists():
        return {"ok": False, "error": "agy.exe nao encontrado", "buckets": {}}

    env = os.environ.copy()
    if profile_dir is not None:
        env["USERPROFILE"] = str(profile_dir)
        env["HOME"] = str(profile_dir)
        env["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] = "1"
    else:
        real_home = str(_resolve_real_home())
        env["USERPROFILE"] = real_home
        env["HOME"] = real_home
        env.pop("AGY_CLI_FORCE_FILE_TOKEN_STORAGE", None)

    try:
        out = subprocess.check_output(
            [str(agy_exe), "usage", "--json"],
            env=env,
            stdin=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=15,
            **hidden_subprocess_kwargs(),
        ).strip()
        raw = json.loads(out)
        groups = (raw.get("command") or {}).get("data", {}).get("groups", [])
        buckets: dict[str, Any] = {}
        for g in groups:
            g_name = g.get("name", "")
            for b in g.get("buckets", []):
                bid = b.get("id", "")
                rem_frac = float(b.get("remaining_fraction") or 0.0)
                rem_pct = round(rem_frac * 100.0, 1)
                used_pct = round(max(0.0, 100.0 - rem_pct), 1)
                reset_iso = b.get("reset_time")
                fmt = _format_reset_countdown(reset_iso)
                buckets[bid] = {
                    "id": bid,
                    "group": g_name,
                    "name": b.get("name", bid),
                    "window": b.get("window", ""),
                    "disabled": bool(b.get("disabled", False)),
                    "remaining_pct": rem_pct,
                    "used_pct": used_pct,
                    "reset_time": reset_iso,
                    "countdown": fmt["countdown"],
                    "local_time": fmt["local_time"],
                }
        parsed = {"ok": True, "buckets": buckets}
        _QUOTA_CACHE[cache_key] = (now_mono, parsed)
        return parsed
    except Exception as exc:
        err_res = {"ok": False, "error": str(exc), "buckets": {}}
        _QUOTA_CACHE[cache_key] = (now_mono, err_res)
        return err_res


def scan_active_cli_windows() -> list[dict[str, Any]]:
    """Detecta janelas e processos CLI/IDE de IA abertos agora no Windows (com cache de 12s)."""
    global _WINDOWS_CACHE
    if os.name != "nt":
        return []
    now_mono = time.monotonic()
    if (now_mono - _WINDOWS_CACHE[0]) < _WINDOWS_CACHE_TTL_SECONDS:
        return _WINDOWS_CACHE[1]

    target_names = {
        "windowsterminal.exe",
        "agy.exe",
        "antigravity ide.exe",
        "opencode.exe",
        "claude.exe",
        "codex.exe",
        "gemini.exe",
        "ollama.exe",
        "notebooklm-mcp.exe",
        "nlm.exe",
        "node.exe",
    }
    procs: list[dict[str, Any]] = []
    try:
        import psutil  # type: ignore

        for proc in psutil.process_iter(["pid", "name", "cmdline"]):
            try:
                info = proc.info
                pname = str(info.get("name") or "")
                if pname.lower() not in target_names:
                    continue
                raw_cmd = info.get("cmdline") or []
                cmd_str = " ".join(str(x) for x in raw_cmd) if isinstance(raw_cmd, list) else str(raw_cmd)
                env_profile = ""
                if pname.lower() in ("agy.exe", "antigravity ide.exe"):
                    try:
                        env_profile = str((proc.environ() or {}).get("USERPROFILE", ""))
                    except Exception:
                        env_profile = ""
                procs.append(
                    {
                        "ProcessId": int(info.get("pid") or 0),
                        "Name": pname,
                        "CommandLine": cmd_str,
                        "UserProfile": env_profile,
                    }
                )
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                continue
    except Exception:
        ps_script = (
            "Get-CimInstance Win32_Process | "
            "Where-Object { $_.Name -match '^(WindowsTerminal|agy|Antigravity IDE|opencode|claude|gemini|ollama|node)\\.exe$' } | "
            "Select-Object ProcessId, Name, CommandLine | ConvertTo-Json -Compress"
        )
        try:
            out = subprocess.check_output(
                ["powershell", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", ps_script],
                stdin=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=6,
                **hidden_subprocess_kwargs(),
            ).strip()
            if not out:
                return []
            raw = json.loads(out)
            procs = raw if isinstance(raw, list) else [raw]
        except Exception:
            return []

    windows: list[dict[str, Any]] = []
    for p in procs:
        name = str(p.get("Name") or "")
        cmd = str(p.get("CommandLine") or "")
        pid = int(p.get("ProcessId") or 0)
        uprof = str(p.get("UserProfile") or "").lower()
        cmd_low = cmd.lower()
        probe = f"{cmd_low} {uprof}"

        tool = None
        account = None

        if "watsonlopes98" in probe:
            tool = "Antigravity IDE" if "antigravity ide" in cmd_low else "Antigravity CLI"
            account = "watsonlopes98@gmail.com (Conta A)"
        elif "watsonvitor98" in probe:
            tool = "Antigravity IDE" if "antigravity ide" in cmd_low else "Antigravity CLI"
            account = "watsonvitor98@gmail.com (Conta B)"
        elif "agy-conta2" in probe:
            tool = "Antigravity CLI (Conta 2)"
            account = "agy-conta2"
        elif name.lower() == "agy.exe":
            tool = "Antigravity Agent (agy.exe)"
            account = "watsonvitor98@gmail.com (Conta B)" if "watsonvitor98" in probe else "watsonlopes98@gmail.com (Conta A)"
        elif name.lower() in ("notebooklm-mcp.exe", "nlm.exe"):
            tool = "NotebookLM MCP Server" if name.lower() == "notebooklm-mcp.exe" else "NotebookLM CLI (nlm)"
            account = "google-notebooklm"
        elif "terminais\\opencode" in cmd_low or name.lower() == "opencode.exe" or ("opencode" in cmd_low and name.lower() == "node.exe"):
            tool = "OpenCode CLI (DeepSeek)"
            account = "opencode-free"
        elif "terminais\\claude" in cmd_low or name.lower() == "claude.exe":
            tool = "Claude Code CLI"
            account = "claude-code"
        elif name.lower() == "codex.exe" or ("codex" in cmd_low and name.lower() in ("node.exe", "windowsterminal.exe")):
            tool = "OpenAI Codex CLI"
            account = "openai-codex"
        elif "ollama_cli.ps1" in cmd_low:
            tool = "Ollama CLI (Terminal)"
            account = "local-cpu"
        elif name.lower() == "ollama.exe" and "serve" in cmd_low:
            tool = "Ollama Local Server"
            account = "local-cpu"

        if tool:
            windows.append(
                {
                    "pid": pid,
                    "process": name,
                    "tool": tool,
                    "account": account,
                    "status": "ATIVO",
                    "command_preview": cmd[:140],
                }
            )
    _WINDOWS_CACHE = (time.monotonic(), windows)
    return windows


def _scan_antigravity_brain(
    label: str,
    account_id: str,
    brain_dirs: list[Path],
    day_ts: float,
    week_ts: float,
    official_quota: dict[str, Any],
    profile_name: str = "default",
    email: str | None = None,
) -> dict[str, Any]:
    total_convs = 0
    day_convs = 0
    week_convs = 0
    day_bytes = 0
    week_bytes = 0
    day_turns = 0
    week_turns = 0
    last_active_ts = 0.0

    for bdir in brain_dirs:
        if not bdir.exists():
            continue
        for conv_dir in bdir.iterdir():
            if not conv_dir.is_dir():
                continue
            total_convs += 1
            transcript = conv_dir / ".system_generated" / "logs" / "transcript.jsonl"
            if not transcript.exists():
                continue
            try:
                st = transcript.stat()
                mtime = st.st_mtime
                if mtime > last_active_ts:
                    last_active_ts = mtime
                if mtime >= week_ts:
                    week_convs += 1
                    week_bytes += st.st_size
                    turns = sum(1 for _ in transcript.open("rb"))
                    week_turns += turns
                    if mtime >= day_ts:
                        day_convs += 1
                        day_bytes += st.st_size
                        day_turns += turns
            except Exception:
                continue

    buckets = official_quota.get("buckets") or {}
    g_week = buckets.get("gemini-weekly") or {}
    g_5h = buckets.get("gemini-5h") or {}
    c_week = buckets.get("3p-weekly") or {}

    return {
        "account_id": account_id,
        "profile_name": profile_name,
        "email": email,
        "label": label,
        "total_conversations": total_convs,
        "day_conversations": day_convs,
        "week_conversations": week_convs,
        "day_turns": day_turns,
        "week_turns": week_turns,
        "estimated_day_tokens": day_bytes // 4,
        "estimated_week_tokens": week_bytes // 4,
        "quota_ok": bool(official_quota.get("ok")),
        "logged_in": bool(email or official_quota.get("ok")),
        "gemini_weekly": g_week,
        "gemini_5h": g_5h,
        "claude_weekly": c_week,
        "last_active": (
            datetime.fromtimestamp(last_active_ts, tz=timezone.utc).isoformat()
            if last_active_ts > 0
            else None
        ),
    }


def _scan_opencode_db(db_path: Path, day_ts: float, week_ts: float) -> dict[str, Any]:
    result: dict[str, Any] = {
        "installed": db_path.exists(),
        "db_path": str(db_path),
        "total_sessions": 0,
        "day_messages": 0,
        "week_messages": 0,
        "day_tokens": 0,
        "week_tokens": 0,
        "total_tokens": 0,
        "last_model": "deepseek-v4.1-flash-free",
        "cost_usd": 0.0,
        "recent_sessions": [],
    }
    if not db_path.exists():
        return result

    day_ms = int(day_ts * 1000)
    week_ms = int(week_ts * 1000)

    try:
        conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, timeout=3.0)
        cur = conn.execute("SELECT COUNT(*) FROM session")
        result["total_sessions"] = int(cur.fetchone()[0])

        msg_rows = conn.execute(
            "SELECT time_created, data FROM message WHERE time_created >= ? ORDER BY time_created DESC",
            (week_ms,),
        ).fetchall()

        for tc, raw in msg_rows:
            try:
                obj = json.loads(raw)
            except Exception:
                continue
            if obj.get("role") != "assistant":
                continue
            model_id = obj.get("modelID")
            if model_id and result["last_model"] == "deepseek-v4.1-flash-free":
                result["last_model"] = str(model_id)
            toks = obj.get("tokens") or {}
            used = int(toks.get("input") or 0) + int(toks.get("output") or 0) + int(toks.get("reasoning") or 0)
            if used == 0:
                used = int(toks.get("total") or 0)
            result["week_messages"] += 1
            result["week_tokens"] += used
            result["cost_usd"] += float(obj.get("cost") or 0.0)
            if tc >= day_ms:
                result["day_messages"] += 1
                result["day_tokens"] += used

        tot_row = conn.execute(
            "SELECT COALESCE(SUM(tokens_input + tokens_output), 0) FROM session"
        ).fetchone()
        result["total_tokens"] = int(tot_row[0] or 0)
        result["cost_usd"] = round(result["cost_usd"], 6)
        conn.close()
    except Exception as exc:
        result["error"] = str(exc)

    return result


def _resolve_real_home() -> Path:
    home = Path(os.environ.get("USERPROFILE") or Path.home())
    if home.parent.name.lower() == ".agy-profiles":
        return home.parent.parent
    return home


def _format_window_label(window_minutes: int | None) -> str:
    if not window_minutes or window_minutes <= 0:
        return "Janela"
    if window_minutes < 60:
        return f"{window_minutes}m"
    if window_minutes <= 1440:
        hrs = round(window_minutes / 60)
        return f"{hrs}h"
    days = round(window_minutes / 1440)
    if days == 7:
        return "Semanal (7d)"
    return f"{days}d"


def _format_epoch_reset(epoch_sec: int | float | None) -> dict[str, str]:
    if not epoch_sec:
        return {"countdown": "—", "local_time": "—"}
    try:
        iso = datetime.fromtimestamp(float(epoch_sec), tz=timezone.utc).isoformat()
        return _format_reset_countdown(iso)
    except Exception:
        return {"countdown": "—", "local_time": "—"}


def _parse_iso_ts(raw: str | None) -> float | None:
    if not raw:
        return None
    try:
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def _scan_claude_code(
    claude_dir: Path,
    day_ts: float,
    week_ts: float,
    active_windows: list[dict[str, Any]],
) -> dict[str, Any]:
    now_ts = time.time()
    five_h_ts = now_ts - 5 * 3600
    real_home = claude_dir.parent
    installed = bool(
        shutil.which("claude")
        or (real_home / ".local" / "bin" / "claude.exe").exists()
        or claude_dir.exists()
    )

    sub_type = ""
    rate_tier = ""
    cred_path = claude_dir / ".credentials.json"
    if cred_path.exists():
        try:
            cred = json.loads(cred_path.read_text(encoding="utf-8"))
            oa = cred.get("claudeAiOauth") or {}
            sub_type = str(oa.get("subscriptionType") or "").strip().lower()
            rate_tier = str(oa.get("rateLimitTier") or "").strip()
        except Exception:
            pass

    paid = sub_type in ("pro", "max", "team", "enterprise")
    window_5h_msg_cap = 200 if sub_type == "max" else (45 if paid else 15)

    result: dict[str, Any] = {
        "installed": installed,
        "active": any("Claude" in w.get("tool", "") for w in active_windows),
        "paid": paid,
        "subscription_type": sub_type or ("free" if installed else "nao_instalado"),
        "rate_limit_tier": rate_tier,
        "last_model": "claude-sonnet",
        "total_sessions": 0,
        "day_sessions": 0,
        "week_sessions": 0,
        "window_5h_messages": 0,
        "window_5h_tokens": 0,
        "window_5h_est_used_pct": 0.0,
        "window_5h_est_remaining_pct": 100.0,
        "day_messages": 0,
        "day_tokens": 0,
        "week_messages": 0,
        "week_tokens": 0,
        "last_active": None,
        "note": (
            f"Assinatura Claude {sub_type.upper()} ativa (leitura real de sessoes locais)."
            if paid
            else "Claude Code detectado (sem assinatura paga detectada)."
        ),
    }

    projects_dir = claude_dir / "projects"
    if not projects_dir.exists():
        return result

    last_active_ts = 0.0
    last_model_ts = 0.0
    try:
        jsonl_files = list(projects_dir.rglob("*.jsonl"))
        result["total_sessions"] = len(jsonl_files)
        for jf in jsonl_files:
            try:
                st = jf.stat()
                mtime = st.st_mtime
                if mtime > last_active_ts:
                    last_active_ts = mtime
                if mtime < week_ts:
                    continue
                result["week_sessions"] += 1
                if mtime >= day_ts:
                    result["day_sessions"] += 1

                with jf.open("r", encoding="utf-8", errors="replace") as fh:
                    for line in fh:
                        if '"usage"' not in line:
                            continue
                        try:
                            obj = json.loads(line)
                        except Exception:
                            continue
                        msg = obj.get("message")
                        if not isinstance(msg, dict):
                            continue
                        model = str(msg.get("model") or "")
                        if not model or model == "<synthetic>":
                            continue
                        usage = msg.get("usage")
                        if not isinstance(usage, dict):
                            continue
                        toks = (
                            int(usage.get("input_tokens") or 0)
                            + int(usage.get("output_tokens") or 0)
                            + int(usage.get("cache_creation_input_tokens") or 0)
                            + int(usage.get("cache_read_input_tokens") or 0)
                        )
                        if toks <= 0:
                            continue
                        ets = _parse_iso_ts(obj.get("timestamp")) or mtime
                        if ets >= last_model_ts:
                            last_model_ts = ets
                            result["last_model"] = model
                        if ets >= week_ts:
                            result["week_messages"] += 1
                            result["week_tokens"] += toks
                        if ets >= day_ts:
                            result["day_messages"] += 1
                            result["day_tokens"] += toks
                        if ets >= five_h_ts:
                            result["window_5h_messages"] += 1
                            result["window_5h_tokens"] += toks
            except Exception:
                continue
    except Exception as exc:
        result["error"] = str(exc)

    used_pct = min(100.0, round((result["window_5h_messages"] / max(1, window_5h_msg_cap)) * 100.0, 1))
    result["window_5h_est_used_pct"] = used_pct
    result["window_5h_est_remaining_pct"] = round(max(0.0, 100.0 - used_pct), 1)
    if last_active_ts > 0:
        result["last_active"] = datetime.fromtimestamp(last_active_ts, tz=timezone.utc).isoformat()
    return result


def _parse_codex_bucket(raw_bucket: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(raw_bucket, dict):
        return {}
    used_pct = round(max(0.0, min(100.0, float(raw_bucket.get("used_percent") or 0.0))), 1)
    rem_pct = round(max(0.0, 100.0 - used_pct), 1)
    win_min = int(raw_bucket.get("window_minutes") or 0)
    fmt = _format_epoch_reset(raw_bucket.get("resets_at"))
    return {
        "used_pct": used_pct,
        "remaining_pct": rem_pct,
        "window_minutes": win_min,
        "window_label": _format_window_label(win_min),
        "countdown": fmt["countdown"],
        "local_time": fmt["local_time"],
    }


def _scan_codex_cli(
    codex_dir: Path,
    day_ts: float,
    week_ts: float,
    active_windows: list[dict[str, Any]],
) -> dict[str, Any]:
    real_home = codex_dir.parent
    installed = bool(
        shutil.which("codex")
        or (real_home / "AppData" / "Roaming" / "npm" / "codex.ps1").exists()
        or codex_dir.exists()
    )
    result: dict[str, Any] = {
        "installed": installed,
        "active": any("Codex" in w.get("tool", "") for w in active_windows),
        "quota_ok": False,
        "plan_type": "desconhecido",
        "last_model": "gpt-codex",
        "primary": {},
        "secondary": {},
        "total_sessions": 0,
        "day_sessions": 0,
        "week_sessions": 0,
        "day_tokens": 0,
        "week_tokens": 0,
        "last_active": None,
    }

    sessions_dir = codex_dir / "sessions"
    if not sessions_dir.exists():
        return result

    try:
        files = sorted(
            sessions_dir.rglob("*.jsonl"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        result["total_sessions"] = len(files)
        if files:
            result["last_active"] = datetime.fromtimestamp(
                files[0].stat().st_mtime, tz=timezone.utc
            ).isoformat()

        latest_rl_ts = 0.0
        for idx, sf in enumerate(files):
            try:
                mtime = sf.stat().st_mtime
                if mtime >= week_ts:
                    result["week_sessions"] += 1
                if mtime >= day_ts:
                    result["day_sessions"] += 1
                # Para sessoes mais antigas que a semana e ja tendo rate_limits, pula leitura
                if mtime < week_ts and result["quota_ok"] and idx >= 5:
                    continue

                sess_max_tokens = 0
                with sf.open("r", encoding="utf-8", errors="replace") as fh:
                    for line in fh:
                        if '"token_count"' not in line and '"model"' not in line:
                            continue
                        try:
                            obj = json.loads(line)
                        except Exception:
                            continue
                        payload = obj.get("payload")
                        if not isinstance(payload, dict):
                            continue
                        if payload.get("model") and result["last_model"] == "gpt-codex":
                            result["last_model"] = str(payload["model"])
                        if payload.get("type") != "token_count":
                            continue

                        info = payload.get("info")
                        if isinstance(info, dict):
                            tot_u = info.get("total_token_usage") or {}
                            t_val = int(tot_u.get("total_tokens") or 0)
                            if t_val > sess_max_tokens:
                                sess_max_tokens = t_val

                        rl = payload.get("rate_limits")
                        if isinstance(rl, dict) and (rl.get("primary") or rl.get("secondary")):
                            ets = _parse_iso_ts(obj.get("timestamp")) or mtime
                            if ets >= latest_rl_ts:
                                latest_rl_ts = ets
                                result["quota_ok"] = True
                                result["plan_type"] = str(rl.get("plan_type") or "free")
                                result["primary"] = _parse_codex_bucket(rl.get("primary"))
                                result["secondary"] = _parse_codex_bucket(rl.get("secondary"))

                if mtime >= week_ts:
                    result["week_tokens"] += sess_max_tokens
                if mtime >= day_ts:
                    result["day_tokens"] += sess_max_tokens
            except Exception:
                continue
    except Exception as exc:
        result["error"] = str(exc)

    return result


def _discover_antigravity_profiles(home: Path) -> list[tuple[str, str, Path | None]]:
    """Descobre o perfil padrao e todos os perfis isolados em ~/.agy-profiles/*."""
    discovered: list[tuple[str, str, Path | None]] = [("account_a", "default", None)]
    profiles_root = home / ".agy-profiles"
    if profiles_root.exists() and profiles_root.is_dir():
        extra_dirs = sorted(
            [p for p in profiles_root.iterdir() if p.is_dir() and not p.name.startswith(".")],
            key=lambda p: p.name.lower(),
        )
        for idx, pdir in enumerate(extra_dirs):
            slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", pdir.name.lower()).strip("_") or f"profile_{idx + 1}"
            acc_id = "account_b" if idx == 0 else f"agy_{slug}"
            discovered.append((acc_id, pdir.name, pdir))
    return discovered


def _build_cli_monitor_snapshot(force_refresh: bool = False) -> dict[str, Any]:
    """Executa a coleta real em paralelo (ThreadPoolExecutor) para maxima velocidade."""
    home = _resolve_real_home()
    day_ts, week_ts = _window_start_epochs()
    profiles = _discover_antigravity_profiles(home)

    with ThreadPoolExecutor(max_workers=8) as pool:
        f_windows = pool.submit(scan_active_cli_windows)
        f_opencode = pool.submit(
            _scan_opencode_db,
            home / ".local" / "share" / "opencode" / "opencode.db",
            day_ts,
            week_ts,
        )
        f_quotas = {
            acc_id: pool.submit(fetch_official_agy_usage, prof_dir, force_refresh)
            for acc_id, _prof_name, prof_dir in profiles
        }
        f_emails = {
            acc_id: pool.submit(fetch_agy_account_email, prof_dir, force_refresh)
            for acc_id, _prof_name, prof_dir in profiles
        }

        active_windows = f_windows.result()
        f_claude = pool.submit(_scan_claude_code, home / ".claude", day_ts, week_ts, active_windows)
        f_codex = pool.submit(_scan_codex_cli, home / ".codex", day_ts, week_ts, active_windows)

        def _scan_one_agy(acc_id: str, prof_name: str, prof_dir: Path | None) -> dict[str, Any]:
            quota_data = f_quotas[acc_id].result()
            email = f_emails[acc_id].result()
            if email:
                label = f"Antigravity — {email}"
            elif prof_dir is None:
                label = "Antigravity (Conta Principal)"
            else:
                label = f"Antigravity — {prof_name}"

            base_gemini = (prof_dir / ".gemini") if prof_dir is not None else (home / ".gemini")
            return _scan_antigravity_brain(
                label=label,
                account_id=acc_id,
                profile_name=prof_name,
                email=email,
                brain_dirs=[
                    base_gemini / "antigravity-cli" / "brain",
                    base_gemini / "antigravity-ide" / "brain",
                    base_gemini / "antigravity" / "brain",
                ],
                day_ts=day_ts,
                week_ts=week_ts,
                official_quota=quota_data,
            )

        f_agy_cards = [
            pool.submit(_scan_one_agy, acc_id, prof_name, prof_dir)
            for acc_id, prof_name, prof_dir in profiles
        ]
        raw_agy_accounts = [f.result() for f in f_agy_cards]
        seen_emails: set[str] = set()
        antigravity_accounts = []
        for acct in raw_agy_accounts:
            em = (acct.get("email") or "").strip().lower()
            if em and em in seen_emails:
                continue
            if em:
                seen_emails.add(em)
            antigravity_accounts.append(acct)
        opencode_stats = f_opencode.result()
        claude_stats = f_claude.result()
        codex_stats = f_codex.result()

    # Recomendacao baseada na cota REAL disponivel entre todas as contas conectadas
    ranked: list[tuple[float, float, float, dict[str, Any]]] = []
    for acct in antigravity_accounts:
        w_pct = float((acct["gemini_weekly"] or {}).get("remaining_pct", 0.0))
        h5_pct = float((acct["gemini_5h"] or {}).get("remaining_pct", 0.0))
        avail = min(w_pct, h5_pct) if w_pct > 0 else 0.0
        ranked.append((avail, w_pct, h5_pct, acct))

    ranked.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
    if ranked and ranked[0][0] > 0:
        best_avail, best_w, best_5, best_acct = ranked[0]
        recommended_account = best_acct["label"]
        if len(ranked) > 1:
            other_w, _, _, other_acct = ranked[1][1], ranked[1][2], ranked[1][0], ranked[1][3]
            o_reset = (other_acct["gemini_weekly"] or {}).get("local_time", "em breve")
            o_cd = (other_acct["gemini_weekly"] or {}).get("countdown", "")
            recommendation_reason = (
                f"{best_acct['label']} tem {best_w:.0f}% semanal e {best_5:.0f}% na janela de 5h. "
                f"{other_acct['label']} esta com {other_w:.0f}% semanal (renova {o_reset} — {o_cd})."
            )
        else:
            recommendation_reason = (
                f"{best_acct['label']} tem {best_w:.0f}% semanal e {best_5:.0f}% na janela de 5h disponivel."
            )
    else:
        recommended_account = "Ollama CLI (Local Gratis) / OpenCode"
        recommendation_reason = (
            "Nenhuma conta Antigravity com cota Gemini disponivel agora (ou conecte uma conta). "
            "Use o Ollama CLI local ate a proxima renovacao."
        )

    def _scan_notebooklm(home_dir: Path, wins: list[dict[str, Any]]) -> dict[str, Any]:
        candidates = [
            home_dir / ".local" / "bin" / "notebooklm-mcp.exe",
            home_dir / ".local" / "bin" / "nlm.exe",
        ]
        agy_profs = home_dir / ".agy-profiles"
        if agy_profs.exists():
            for child in agy_profs.iterdir():
                if child.is_dir():
                    candidates.append(child / ".local" / "bin" / "notebooklm-mcp.exe")
                    candidates.append(child / ".local" / "bin" / "nlm.exe")
        mcp_found = next((str(p) for p in candidates if p.name == "notebooklm-mcp.exe" and p.exists()), "")
        nlm_found = next((str(p) for p in candidates if p.name == "nlm.exe" and p.exists()), "")
        if not nlm_found:
            nlm_found = shutil.which("nlm") or ""
        if not mcp_found:
            mcp_found = shutil.which("notebooklm-mcp") or ""

        profile_dirs = [
            home_dir / ".notebooklm-mcp-cli" / "profiles",
            Path(os.environ.get("USERPROFILE", str(home_dir))) / ".notebooklm-mcp-cli" / "profiles",
        ]
        authenticated = False
        for pd in profile_dirs:
            if pd.exists() and any(pd.iterdir()):
                authenticated = True
                break

        return {
            "installed": bool(mcp_found or nlm_found),
            "active": any("NotebookLM" in w.get("tool", "") for w in wins),
            "authenticated": authenticated,
            "mcp_path": mcp_found,
            "nlm_path": nlm_found,
        }

    return {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "active_windows": active_windows,
        "antigravity_accounts": antigravity_accounts,
        "recommended_antigravity_account": recommended_account,
        "recommendation_reason": recommendation_reason,
        "opencode": opencode_stats,
        "claude_code": claude_stats,
        "codex": codex_stats,
        "notebooklm": _scan_notebooklm(home, active_windows),
    }


def collect_cli_monitor_snapshot(force_refresh: bool = False) -> dict[str, Any]:
    """Coleta cotas oficiais com cache stale-while-revalidate (<5ms warm, paralelo no refresh)."""
    global _SNAPSHOT_CACHE, _SNAPSHOT_REFRESHING
    now_mono = time.monotonic()
    if not force_refresh:
        with _SNAPSHOT_LOCK:
            cached = _SNAPSHOT_CACHE
        if cached is not None:
            ts, data = cached
            if (now_mono - ts) < _SNAPSHOT_CACHE_TTL_SECONDS:
                return data
            with _SNAPSHOT_LOCK:
                should_bg = not _SNAPSHOT_REFRESHING
                if should_bg:
                    _SNAPSHOT_REFRESHING = True
            if should_bg:
                def _bg_refresh() -> None:
                    global _SNAPSHOT_CACHE, _SNAPSHOT_REFRESHING
                    try:
                        fresh = _build_cli_monitor_snapshot(force_refresh=False)
                        with _SNAPSHOT_LOCK:
                            _SNAPSHOT_CACHE = (time.monotonic(), fresh)
                    finally:
                        with _SNAPSHOT_LOCK:
                            _SNAPSHOT_REFRESHING = False
                threading.Thread(target=_bg_refresh, daemon=True).start()
            return data

    fresh = _build_cli_monitor_snapshot(force_refresh=force_refresh)
    with _SNAPSHOT_LOCK:
        _SNAPSHOT_CACHE = (time.monotonic(), fresh)
    return fresh


def collect_multi_ai_activity_history(period: str = "day") -> dict[str, Any]:
    """Coleta historico real por hora (day=24h) ou dia (week=7d, month=30d) para cada IA instalada."""
    now_local = datetime.now().astimezone()
    if period == "month":
        num_buckets = 30
        start_local = (now_local - timedelta(days=num_buckets - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
        keys = [(start_local + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(num_buckets)]
        key_fmt = "%Y-%m-%d"
    elif period == "week":
        num_buckets = 7
        start_local = (now_local - timedelta(days=num_buckets - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
        keys = [(start_local + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(num_buckets)]
        key_fmt = "%Y-%m-%d"
    else:
        period = "day"
        num_buckets = 24
        start_local = (now_local - timedelta(hours=num_buckets - 1)).replace(minute=0, second=0, microsecond=0)
        keys = [(start_local + timedelta(hours=i)).strftime("%Y-%m-%d %H") for i in range(num_buckets)]
        key_fmt = "%Y-%m-%d %H"

    start_ts = start_local.timestamp()
    key_set = set(keys)
    ai_ids = ("antigravity", "claude_code", "codex", "opencode")
    tok_buckets: dict[str, dict[str, int]] = {ai: {k: 0 for k in keys} for ai in ai_ids}
    evt_buckets: dict[str, dict[str, int]] = {ai: {k: 0 for k in keys} for ai in ai_ids}

    def _add(ai: str, ts_sec: float, tokens: int) -> None:
        if ts_sec < start_ts:
            return
        try:
            bkey = datetime.fromtimestamp(ts_sec).astimezone().strftime(key_fmt)
        except Exception:
            return
        if bkey in key_set:
            tok_buckets[ai][bkey] += max(0, int(tokens))
            evt_buckets[ai][bkey] += 1

    home = _resolve_real_home()

    # 1. Antigravity (all discovered profiles)
    brain_dirs: list[Path] = [home / ".gemini" / "antigravity-cli" / "brain"]
    agy_profs = home / ".agy-profiles"
    if agy_profs.exists():
        for child in agy_profs.iterdir():
            if child.is_dir():
                brain_dirs.append(child / ".gemini" / "antigravity-cli" / "brain")
    for extra in (home / "agy-conta2" / ".gemini" / "antigravity-cli" / "brain",):
        if extra.exists():
            brain_dirs.append(extra)

    seen_files: set[str] = set()
    for bdir in brain_dirs:
        if not bdir.exists():
            continue
        for conv in bdir.iterdir():
            if not conv.is_dir():
                continue
            tfile = conv / ".system_generated" / "logs" / "transcript.jsonl"
            if not tfile.exists():
                continue
            rpath = str(tfile.resolve()).lower()
            if rpath in seen_files:
                continue
            seen_files.add(rpath)
            try:
                if tfile.stat().st_mtime < start_ts:
                    continue
                with tfile.open("r", encoding="utf-8", errors="ignore") as fh:
                    for line in fh:
                        if not line.strip():
                            continue
                        try:
                            obj = json.loads(line)
                        except Exception:
                            continue
                        ts = _parse_iso_ts(obj.get("timestamp") or obj.get("created_at") or obj.get("time"))
                        if ts is None:
                            continue
                        est_tok = max(80, len(line) // 4)
                        _add("antigravity", ts, est_tok)
            except Exception:
                continue

    # 2. Claude Code (~/.claude/projects/**/*.jsonl)
    claude_proj = home / ".claude" / "projects"
    if claude_proj.exists():
        for jf in claude_proj.rglob("*.jsonl"):
            try:
                if jf.stat().st_mtime < start_ts:
                    continue
                with jf.open("r", encoding="utf-8", errors="ignore") as fh:
                    for line in fh:
                        if not line.strip():
                            continue
                        try:
                            obj = json.loads(line)
                        except Exception:
                            continue
                        ts = _parse_iso_ts(obj.get("timestamp"))
                        if ts is None:
                            continue
                        usage = (obj.get("message") or {}).get("usage") if isinstance(obj.get("message"), dict) else None
                        if isinstance(usage, dict):
                            tok = int(usage.get("input_tokens") or 0) + int(usage.get("output_tokens") or 0)
                        else:
                            tok = max(60, len(line) // 4)
                        _add("claude_code", ts, tok)
            except Exception:
                continue

    # 3. OpenAI Codex (~/.codex/sessions/**/*.jsonl)
    codex_sess = home / ".codex" / "sessions"
    if codex_sess.exists():
        for jf in codex_sess.rglob("*.jsonl"):
            try:
                if jf.stat().st_mtime < start_ts:
                    continue
                with jf.open("r", encoding="utf-8", errors="ignore") as fh:
                    for line in fh:
                        if not line.strip():
                            continue
                        try:
                            obj = json.loads(line)
                        except Exception:
                            continue
                        ts = _parse_iso_ts(obj.get("timestamp"))
                        if ts is None:
                            continue
                        payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
                        info = payload.get("info") if isinstance(payload.get("info"), dict) else {}
                        last_u = info.get("last_token_usage") if isinstance(info.get("last_token_usage"), dict) else {}
                        tok = int(last_u.get("total_tokens") or 0)
                        if tok <= 0 and obj.get("type") in ("response_item", "event_msg"):
                            tok = max(60, len(line) // 4)
                        if tok > 0:
                            _add("codex", ts, tok)
            except Exception:
                continue

    # 4. OpenCode / DeepSeek (opencode.db)
    oc_db = home / ".local" / "share" / "opencode" / "opencode.db"
    if oc_db.exists():
        try:
            conn = sqlite3.connect(f"file:{oc_db}?mode=ro", uri=True, timeout=2.0)
            try:
                cur = conn.execute(
                    "SELECT time_created, data FROM message WHERE time_created >= ?",
                    (int(start_ts * 1000),),
                )
                for tc, raw_data in cur.fetchall():
                    ts_sec = float(tc) / 1000.0 if tc and tc > 1e11 else float(tc or 0)
                    tok = 150
                    if raw_data:
                        try:
                            d = json.loads(raw_data)
                            t_obj = d.get("tokens") or {}
                            if isinstance(t_obj, dict):
                                tok = int(t_obj.get("input") or 0) + int(t_obj.get("output") or 0) or 150
                        except Exception:
                            pass
                    _add("opencode", ts_sec, tok)
            finally:
                conn.close()
        except Exception:
            pass

    return {
        "keys": keys,
        "tokens": tok_buckets,
        "events": evt_buckets,
    }
