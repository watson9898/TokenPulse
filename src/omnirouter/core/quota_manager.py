from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any

from omnirouter.config import AppConfig
from omnirouter.domain.enums import CircuitState, ComplexityTier, ProviderType, normalize_provider_type
from omnirouter.domain.models import AccountTelemetry
from omnirouter.storage.repositories import Repository

try:
    from zoneinfo import ZoneInfo
except ImportError:
    ZoneInfo = None  # type: ignore


def compute_window_bounds(
    tz_name: str, weekly_reset_weekday: int = 0, now_utc: datetime | None = None
) -> tuple[str, str, str]:
    """Calcula timestamps ISO UTC de inicio das janelas de 60s, dia local e semana local."""
    now = now_utc or datetime.now(timezone.utc)
    minute_since = now - timedelta(seconds=60)

    tz = timezone.utc
    if ZoneInfo is not None:
        try:
            tz = ZoneInfo(tz_name)
        except Exception:
            # Fallback fixo BRT (-03:00) se tzdata nao estiver instalado no Windows
            if "Sao_Paulo" in tz_name or "Brazil" in tz_name:
                tz = timezone(timedelta(hours=-3))
            else:
                tz = timezone.utc

    local_now = now.astimezone(tz)
    local_day_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0)

    days_since_reset = (local_now.weekday() - weekly_reset_weekday) % 7
    local_week_start = (local_day_start - timedelta(days=days_since_reset))

    fmt = "%Y-%m-%dT%H:%M:%S.%fZ"
    return (
        minute_since.astimezone(timezone.utc).strftime(fmt),
        local_day_start.astimezone(timezone.utc).strftime(fmt),
        local_week_start.astimezone(timezone.utc).strftime(fmt),
    )


def compute_load_index(
    weekly_used: int,
    weekly_limit: int,
    daily_used: int,
    daily_limit: int,
    rpm_used: int,
    rpm_limit: int,
) -> float:
    """Formula Weighted Least-Used (Li) para manter desgaste diario e semanal uniforme."""
    w_ratio = weekly_used / max(1, weekly_limit)
    d_ratio = daily_used / max(1, daily_limit)
    r_ratio = rpm_used / max(1, rpm_limit)
    return round(0.50 * w_ratio + 0.35 * d_ratio + 0.15 * r_ratio, 6)


class QuotaExhaustedError(Exception):
    """Nenhuma conta disponivel dentro dos limites seguros no momento."""


class QuotaManager:
    """Balanceador uniforme de 2 contas com reserva atomica e Circuit Breaker."""

    def __init__(self, config: AppConfig, repo: Repository):
        self.config = config
        self.repo = repo
        self._select_lock = asyncio.Lock()

    async def get_telemetry(self) -> list[AccountTelemetry]:
        minute_iso, day_iso, week_iso = compute_window_bounds(
            self.config.timezone, self.config.weekly_reset_weekday
        )
        rows = await self.repo.list_accounts()
        now = datetime.now(timezone.utc)
        telemetry: list[AccountTelemetry] = []

        for row in rows:
            acc_id = row["account_id"]
            usage = await self.repo.get_account_window_usage(
                acc_id, minute_iso, day_iso, week_iso
            )
            state = CircuitState(row["circuit_state"])
            cooldown_dt: datetime | None = None
            if row["cooldown_until"]:
                try:
                    cooldown_dt = datetime.fromisoformat(
                        str(row["cooldown_until"]).replace("Z", "+00:00")
                    )
                except ValueError:
                    cooldown_dt = None

            if state == CircuitState.OPEN and cooldown_dt and now >= cooldown_dt:
                await self.repo.set_circuit_state(acc_id, CircuitState.CLOSED, None)
                state = CircuitState.CLOSED
                cooldown_dt = None

            d_lim = max(1, int(row["daily_token_limit"]))
            w_lim = max(1, int(row["weekly_token_limit"]))
            r_lim = max(1, int(row["rpm_limit"]))

            d_used = int(usage["day_tokens"])
            w_used = int(usage["week_tokens"])
            r_used = int(usage["minute_requests"])

            li = compute_load_index(w_used, w_lim, d_used, d_lim, r_used, r_lim)
            try:
                prov_type = normalize_provider_type(row["provider_type"])
            except ValueError:
                prov_type = ProviderType.GEMINI_API

            telemetry.append(
                AccountTelemetry(
                    account_id=acc_id,
                    label=row["label"],
                    enabled=bool(row["enabled"]),
                    provider_type=prov_type,
                    daily_tokens_used=d_used,
                    daily_token_limit=d_lim,
                    weekly_tokens_used=w_used,
                    weekly_token_limit=w_lim,
                    daily_requests_used=int(usage["day_requests"]),
                    weekly_requests_used=int(usage["week_requests"]),
                    rpm_current=r_used,
                    rpm_limit=r_lim,
                    load_index=li,
                    daily_ratio=round(d_used / d_lim, 4),
                    weekly_ratio=round(w_used / w_lim, 4),
                    circuit_state=state,
                    cooldown_until=cooldown_dt,
                )
            )
        return telemetry

    async def select_and_reserve(
        self,
        correlation_id: str,
        tier: ComplexityTier,
        model_name: str,
        estimated_prompt_tokens: int,
        estimated_completion_tokens: int,
        exclude_accounts: set[str] | None = None,
        force_account_id: str | None = None,
        allowed_providers: set[ProviderType] | None = None,
    ) -> tuple[AccountTelemetry, int]:
        """Seleciona a conta com menor indice de carga Li e reserva tokens atomicamente."""
        excluded = exclude_accounts or set()
        async with self._select_lock:
            telemetry = await self.get_telemetry()
            candidates: list[AccountTelemetry] = []

            for acc in telemetry:
                if not acc.enabled:
                    continue
                if allowed_providers and acc.provider_type not in allowed_providers:
                    continue
                if acc.account_id in excluded:
                    continue
                if force_account_id and acc.account_id != force_account_id:
                    continue
                if acc.circuit_state == CircuitState.OPEN:
                    continue
                if acc.daily_ratio >= self.config.hard_limit_ratio:
                    continue
                if acc.weekly_ratio >= self.config.hard_limit_ratio:
                    continue
                if acc.rpm_current >= acc.rpm_limit:
                    continue
                candidates.append(acc)

            if not candidates:
                raise QuotaExhaustedError(
                    "Todas as contas Gemini estao em cooldown, limite RPM ou acima do hard-limit."
                )

            # Penaliza levemente contas acima do soft-limit (85%) para priorizar a outra
            def sort_key(acc: AccountTelemetry) -> tuple[int, float, str]:
                above_soft = 1 if (
                    acc.daily_ratio >= self.config.soft_limit_ratio
                    or acc.weekly_ratio >= self.config.soft_limit_ratio
                ) else 0
                return (above_soft, acc.load_index, acc.account_id)

            candidates.sort(key=sort_key)
            chosen = candidates[0]

            ledger_id = await self.repo.reserve_usage(
                correlation_id=correlation_id,
                account_id=chosen.account_id,
                tier=tier,
                model_name=model_name,
                estimated_prompt_tokens=estimated_prompt_tokens,
                estimated_completion_tokens=estimated_completion_tokens,
            )
            return chosen, ledger_id

    async def trip_circuit_breaker(self, account_id: str) -> str:
        cooldown_dt = datetime.now(timezone.utc) + timedelta(
            seconds=self.config.circuit_breaker_cooldown_seconds
        )
        cooldown_iso = cooldown_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        await self.repo.set_circuit_state(account_id, CircuitState.OPEN, cooldown_iso)
        return cooldown_iso

    async def health_color(self, batch_paused: bool = False) -> str:
        if batch_paused:
            return "gray"
        telemetry = await self.get_telemetry()
        enabled = [a for a in telemetry if a.enabled]
        if not enabled:
            return "gray"
        if any(a.circuit_state == CircuitState.OPEN for a in enabled):
            return "red"
        max_ratio = max(max(a.daily_ratio, a.weekly_ratio) for a in enabled)
        if max_ratio >= self.config.soft_limit_ratio:
            return "red" if max_ratio >= self.config.hard_limit_ratio else "yellow"
        if max_ratio >= 0.60:
            return "yellow"
        return "green"
