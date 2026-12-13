from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from omnirouter.core.process_utils import hidden_subprocess_kwargs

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
        return {"ok": False, "error": str(exc), "buckets": {}}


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
                procs.append(
                    {
                        "ProcessId": int(info.get("pid") or 0),
                        "Name": pname,
                        "CommandLine": cmd_str,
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
        cmd_low = cmd.lower()

        tool = None
        account = None

        if "primary" in cmd_low:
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


def collect_cli_monitor_snapshot(force_refresh: bool = False) -> dict[str, Any]:
    """Coleta cotas oficiais (Antigravity, Codex, Claude Code, OpenCode) e janelas CLI/IDE abertas."""
    home = _resolve_real_home()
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
    claude_stats = _scan_claude_code(
        home / ".claude",
        day_ts=day_ts,
        week_ts=week_ts,
        active_windows=active_windows,
    )
    codex_stats = _scan_codex_cli(
        home / ".codex",
        day_ts=day_ts,
        week_ts=week_ts,
        active_windows=active_windows,
    )

    return {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "active_windows": active_windows,
        "antigravity_accounts": [conta_a, conta_b],
        "recommended_antigravity_account": recommended_account,
        "recommendation_reason": recommendation_reason,
        "opencode": opencode_stats,
        "claude_code": claude_stats,
        "codex": codex_stats,
    }
