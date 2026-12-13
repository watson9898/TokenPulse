from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

# Cache stale-while-revalidate (retorna em <1ms e atualiza em background)
_QUOTA_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_QUOTA_REFRESHING: set[str] = set()
_QUOTA_CACHE_TTL_SECONDS = 45.0
_WINDOWS_CACHE: tuple[float, list[dict[str, Any]]] = (0.0, [])
_WINDOWS_CACHE_TTL_SECONDS = 12.0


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
        env["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] = "1"

    _no_win = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    try:
        out = subprocess.check_output(
            [str(agy_exe), "usage", "--json"],
            env=env,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=15,
            creationflags=_no_win,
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
        return {"ok": False, "error": str(exc), "buckets": {}}


def scan_active_cli_windows() -> list[dict[str, Any]]:
    """Detecta janelas e processos CLI/IDE de IA abertos agora no Windows (com cache de 12s)."""
    global _WINDOWS_CACHE
    if os.name != "nt":
        return []
    now_mono = time.monotonic()
    if (now_mono - _WINDOWS_CACHE[0]) < _WINDOWS_CACHE_TTL_SECONDS:
        return _WINDOWS_CACHE[1]

    ps_script = (
        "Get-CimInstance Win32_Process | "
        "Where-Object { $_.Name -match '^(WindowsTerminal|agy|Antigravity IDE|opencode|claude|gemini|ollama|node)\\.exe$' } | "
        "Select-Object ProcessId, Name, CommandLine | ConvertTo-Json -Compress"
    )
    try:
        out = subprocess.check_output(
            ["powershell", "-NoProfile", "-Command", ps_script],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=6,
            creationflags=subprocess.CREATE_NO_WINDOW,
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
        cmd_low = cmd.lower()

        tool = None
        account = None

        if "account_a" in cmd_low:
            tool = "Antigravity IDE" if "antigravity ide" in cmd_low else "Antigravity CLI"
            account = "Account A (Primary)"
        elif "secondary" in cmd_low:
            tool = "Antigravity IDE" if "antigravity ide" in cmd_low else "Antigravity CLI"
            account = "Account B (Secondary)"
        elif name.lower() == "agy.exe":
            tool = "Antigravity Agent (agy.exe)"
            account = "Account B (Secondary)" if "secondary" in cmd_low else "Account A (Primary)"
        elif "terminais\\opencode" in cmd_low or name.lower() == "opencode.exe" or ("opencode" in cmd_low and name.lower() == "node.exe"):
            tool = "OpenCode CLI (DeepSeek)"
            account = "opencode-free"
        elif "terminais\\claude" in cmd_low or name.lower() == "claude.exe":
            tool = "Claude Code CLI"
            account = "claude-code"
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
        "label": label,
        "total_conversations": total_convs,
        "day_conversations": day_convs,
        "week_conversations": week_convs,
        "day_turns": day_turns,
        "week_turns": week_turns,
        "estimated_day_tokens": day_bytes // 4,
        "estimated_week_tokens": week_bytes // 4,
        "quota_ok": bool(official_quota.get("ok")),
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


def collect_cli_monitor_snapshot(force_refresh: bool = False) -> dict[str, Any]:
    """Coleta cotas oficiais (5h + semanal + horarios de renovacao) e janelas CLI/IDE abertas."""
    home = Path(os.environ.get("USERPROFILE") or Path.home())
    day_ts, week_ts = _window_start_epochs()

    active_windows = scan_active_cli_windows()

    quota_a = fetch_official_agy_usage(profile_dir=None, force=force_refresh)
    quota_b = fetch_official_agy_usage(
        profile_dir=home / ".agy-profiles" / "secondary",
        force=force_refresh,
    )

    conta_a = _scan_antigravity_brain(
        label="Antigravity Pro — Account A (Primary)",
        account_id="account_a",
        brain_dirs=[
            home / ".gemini" / "antigravity-cli" / "brain",
            home / ".gemini" / "antigravity-ide" / "brain",
            home / ".gemini" / "antigravity" / "brain",
        ],
        day_ts=day_ts,
        week_ts=week_ts,
        official_quota=quota_a,
    )
    conta_b = _scan_antigravity_brain(
        label="Antigravity Pro — Account B (Secondary)",
        account_id="account_b",
        brain_dirs=[
            home / ".agy-profiles" / "secondary" / ".gemini" / "antigravity-cli" / "brain",
            home / ".agy-profiles" / "secondary" / ".gemini" / "antigravity-ide" / "brain",
            home / ".agy-profiles" / "secondary" / ".gemini" / "antigravity" / "brain",
        ],
        day_ts=day_ts,
        week_ts=week_ts,
        official_quota=quota_b,
    )

    # Recomendacao baseada na cota REAL disponivel (Semanal efetiva * 5h)
    a_w = float((conta_a["gemini_weekly"] or {}).get("remaining_pct", 0.0))
    a_5 = float((conta_a["gemini_5h"] or {}).get("remaining_pct", 0.0))
    b_w = float((conta_b["gemini_weekly"] or {}).get("remaining_pct", 0.0))
    b_5 = float((conta_b["gemini_5h"] or {}).get("remaining_pct", 0.0))

    avail_a = min(a_w, a_5) if a_w > 0 else 0.0
    avail_b = min(b_w, b_5) if b_w > 0 else 0.0

    if avail_a >= avail_b and avail_a > 0:
        recommended_account = conta_a["label"]
        b_reset = (conta_b["gemini_weekly"] or {}).get("local_time", "em breve")
        b_cd = (conta_b["gemini_weekly"] or {}).get("countdown", "")
        recommendation_reason = (
            f"Conta A tem {a_w:.0f}% semanal e {a_5:.0f}% na janela de 5h. "
            f"Conta B esta com {b_w:.0f}% semanal (renova {b_reset} — {b_cd})."
        )
    elif avail_b > 0:
        recommended_account = conta_b["label"]
        a_reset = (conta_a["gemini_weekly"] or {}).get("local_time", "em breve")
        a_cd = (conta_a["gemini_weekly"] or {}).get("countdown", "")
        recommendation_reason = (
            f"Conta B tem {b_w:.0f}% semanal e {b_5:.0f}% na janela de 5h. "
            f"Conta A esta com {a_w:.0f}% semanal (renova {a_reset} — {a_cd})."
        )
    else:
        recommended_account = "Ollama CLI (Local Gratis) / OpenCode"
        recommendation_reason = (
            "Ambas as contas Antigravity estao sem cota Gemini disponivel agora. "
            "Use o Ollama CLI local ate a proxima renovacao."
        )

    opencode_stats = _scan_opencode_db(
        home / ".local" / "share" / "opencode" / "opencode.db",
        day_ts=day_ts,
        week_ts=week_ts,
    )

    return {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "active_windows": active_windows,
        "antigravity_accounts": [conta_a, conta_b],
        "recommended_antigravity_account": recommended_account,
        "recommendation_reason": recommendation_reason,
        "opencode": opencode_stats,
        "claude_code": {
            "active": any("Claude" in w["tool"] for w in active_windows),
            "paid": False,
            "note": "Sem assinatura paga ativa no momento.",
        },
    }
