from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

from omnirouter.domain.enums import (
    ApprovalStatus,
    CircuitState,
    ComplexityTier,
    ExecutionMode,
    StepStatus,
    UsageStatus,
)
from omnirouter.domain.models import AccountConfig, PipelineRunRecord, PipelineStepRecord
from omnirouter.storage.database import Database


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


class Repository:
    """Camada de persistencia atomica para contas, ledger, cache, checkpoints e aprovacoes."""

    def __init__(self, db: Database):
        self.db = db

    async def get_system_config(self, key: str, default: str | None = None) -> str | None:
        async with self.db.read_connection() as conn:
            cur = await conn.execute(
                "SELECT value FROM system_config WHERE key = ?", (key,)
            )
            row = await cur.fetchone()
            return str(row["value"]) if row else default

    async def set_system_config(self, key: str, value: str) -> None:
        now = utc_now_iso()
        async with self.db.write_connection() as conn:
            await conn.execute("BEGIN IMMEDIATE;")
            await conn.execute(
                """
                INSERT INTO system_config (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                """,
                (key, value, now),
            )
            await conn.execute("COMMIT;")

    async def upsert_accounts(self, accounts: list[AccountConfig]) -> None:
        now = utc_now_iso()
        async with self.db.write_connection() as conn:
            await conn.execute("BEGIN IMMEDIATE;")
            for acc in accounts:
                await conn.execute(
                    """
                    INSERT INTO accounts (
                        account_id, label, enabled, provider_type,
                        daily_token_limit, weekly_token_limit,
                        daily_request_limit, weekly_request_limit,
                        rpm_limit, tpm_limit, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(account_id) DO UPDATE SET
                        label = excluded.label,
                        enabled = excluded.enabled,
                        provider_type = excluded.provider_type,
                        daily_token_limit = excluded.daily_token_limit,
                        weekly_token_limit = excluded.weekly_token_limit,
                        daily_request_limit = excluded.daily_request_limit,
                        weekly_request_limit = excluded.weekly_request_limit,
                        rpm_limit = excluded.rpm_limit,
                        tpm_limit = excluded.tpm_limit,
                        updated_at = excluded.updated_at
                    """,
                    (
                        acc.account_id,
                        acc.label,
                        1 if acc.enabled else 0,
                        acc.provider_type.value,
                        acc.daily_token_limit,
                        acc.weekly_token_limit,
                        acc.daily_request_limit,
                        acc.weekly_request_limit,
                        acc.rpm_limit,
                        acc.tpm_limit,
                        now,
                    ),
                )
            await conn.execute("COMMIT;")

    async def list_accounts(self) -> list[dict[str, Any]]:
        async with self.db.read_connection() as conn:
            cur = await conn.execute("SELECT * FROM accounts ORDER BY account_id ASC")
            rows = await cur.fetchall()
            return [dict(r) for r in rows]

    async def delete_account(self, account_id: str) -> None:
        async with self.db.write_connection() as conn:
            await conn.execute("BEGIN IMMEDIATE;")
            await conn.execute("DELETE FROM accounts WHERE account_id = ?", (account_id,))
            await conn.execute("COMMIT;")

    async def set_circuit_state(
        self,
        account_id: str,
        state: CircuitState,
        cooldown_until: str | None = None,
        consecutive_failures: int | None = None,
    ) -> None:
        now = utc_now_iso()
        async with self.db.write_connection() as conn:
            await conn.execute("BEGIN IMMEDIATE;")
            if consecutive_failures is not None:
                await conn.execute(
                    """
                    UPDATE accounts
                    SET circuit_state = ?, cooldown_until = ?, consecutive_failures = ?, updated_at = ?
                    WHERE account_id = ?
                    """,
                    (state.value, cooldown_until, consecutive_failures, now, account_id),
                )
            else:
                await conn.execute(
                    """
                    UPDATE accounts
                    SET circuit_state = ?, cooldown_until = ?, updated_at = ?
                    WHERE account_id = ?
                    """,
                    (state.value, cooldown_until, now, account_id),
                )
            await conn.execute("COMMIT;")

    async def get_account_window_usage(
        self,
        account_id: str,
        minute_since_iso: str,
        day_since_iso: str,
        week_since_iso: str,
    ) -> dict[str, int]:
        async with self.db.read_connection() as conn:
            cur = await conn.execute(
                """
                SELECT
                    COALESCE(SUM(CASE WHEN created_at >= ? THEN prompt_tokens + completion_tokens ELSE 0 END), 0) AS week_tokens,
                    COALESCE(SUM(CASE WHEN created_at >= ? THEN 1 ELSE 0 END), 0) AS week_requests,
                    COALESCE(SUM(CASE WHEN created_at >= ? THEN prompt_tokens + completion_tokens ELSE 0 END), 0) AS day_tokens,
                    COALESCE(SUM(CASE WHEN created_at >= ? THEN 1 ELSE 0 END), 0) AS day_requests,
                    COALESCE(SUM(CASE WHEN created_at >= ? THEN 1 ELSE 0 END), 0) AS minute_requests,
                    COALESCE(SUM(CASE WHEN created_at >= ? THEN prompt_tokens + completion_tokens ELSE 0 END), 0) AS minute_tokens
                FROM usage_ledger
                WHERE account_id = ?
                  AND status IN ('RESERVED', 'COMMITTED')
                  AND created_at >= ?
                """,
                (
                    week_since_iso,
                    week_since_iso,
                    day_since_iso,
                    day_since_iso,
                    minute_since_iso,
                    minute_since_iso,
                    account_id,
                    week_since_iso,
                ),
            )
            row = await cur.fetchone()
            return dict(row) if row else {
                "week_tokens": 0,
                "week_requests": 0,
                "day_tokens": 0,
                "day_requests": 0,
                "minute_requests": 0,
                "minute_tokens": 0,
            }

    async def reserve_usage(
        self,
        correlation_id: str,
        account_id: str | None,
        tier: ComplexityTier,
        model_name: str,
        estimated_prompt_tokens: int,
        estimated_completion_tokens: int,
    ) -> int:
        now = utc_now_iso()
        async with self.db.write_connection() as conn:
            await conn.execute("BEGIN IMMEDIATE;")
            cur = await conn.execute(
                """
                INSERT INTO usage_ledger (
                    correlation_id, account_id, tier, model_name, status,
                    prompt_tokens, completion_tokens, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    correlation_id,
                    account_id,
                    int(tier),
                    model_name,
                    UsageStatus.RESERVED.value,
                    estimated_prompt_tokens,
                    estimated_completion_tokens,
                    now,
                ),
            )
            ledger_id = int(cur.lastrowid)
            await conn.execute("COMMIT;")
            return ledger_id

    async def commit_usage(
        self,
        ledger_id: int,
        prompt_tokens: int,
        completion_tokens: int,
        cached_tokens: int,
        estimated_pro_tokens_saved: int,
        latency_ms: int,
        cost_usd: float = 0.0,
        diet_tokens_saved: int = 0,
        verifier_passed: bool | None = None,
        model_name: str | None = None,
    ) -> None:
        v_flag = None if verifier_passed is None else (1 if verifier_passed else 0)
        async with self.db.write_connection() as conn:
            await conn.execute("BEGIN IMMEDIATE;")
            if model_name:
                await conn.execute(
                    """
                    UPDATE usage_ledger
                    SET status = ?,
                        model_name = ?,
                        prompt_tokens = ?,
                        completion_tokens = ?,
                        cached_tokens = ?,
                        estimated_pro_tokens_saved = ?,
                        cost_usd = ?,
                        latency_ms = ?,
                        diet_tokens_saved = ?,
                        verifier_passed = ?
                    WHERE id = ?
                    """,
                    (
                        UsageStatus.COMMITTED.value,
                        model_name,
                        prompt_tokens,
                        completion_tokens,
                        cached_tokens,
                        estimated_pro_tokens_saved,
                        cost_usd,
                        latency_ms,
                        diet_tokens_saved,
                        v_flag,
                        ledger_id,
                    ),
                )
            else:
                await conn.execute(
                    """
                    UPDATE usage_ledger
                    SET status = ?,
                        prompt_tokens = ?,
                        completion_tokens = ?,
                        cached_tokens = ?,
                        estimated_pro_tokens_saved = ?,
                        cost_usd = ?,
                        latency_ms = ?,
                        diet_tokens_saved = ?,
                        verifier_passed = ?
                    WHERE id = ?
                    """,
                    (
                        UsageStatus.COMMITTED.value,
                        prompt_tokens,
                        completion_tokens,
                        cached_tokens,
                        estimated_pro_tokens_saved,
                        cost_usd,
                        latency_ms,
                        diet_tokens_saved,
                        v_flag,
                        ledger_id,
                    ),
                )
            await conn.execute("COMMIT;")

    async def release_usage(
        self,
        ledger_id: int,
        error_code: str | None = None,
        error_message: str | None = None,
    ) -> None:
        err_msg = error_message[:500] if error_message else None
        async with self.db.write_connection() as conn:
            await conn.execute("BEGIN IMMEDIATE;")
            await conn.execute(
                """
                UPDATE usage_ledger
                SET status = ?, error_code = ?, error_message = ?
                WHERE id = ?
                """,
                (UsageStatus.RELEASED.value, error_code, err_msg, ledger_id),
            )
            await conn.execute("COMMIT;")

    async def reap_stale_reservations(self, max_age_seconds: int = 300) -> int:
        """Libera reservas RESERVED orfas (ex.: crash ou cancelamento abrupto)."""
        cutoff = (
            datetime.now(timezone.utc) - timedelta(seconds=max_age_seconds)
        ).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        async with self.db.write_connection() as conn:
            await conn.execute("BEGIN IMMEDIATE;")
            cur = await conn.execute(
                """
                UPDATE usage_ledger
                SET status = ?,
                    error_code = 'ORPHAN_REAPED',
                    error_message = 'Reserva expirada sem commit/release (reaper automatico).'
                WHERE status = 'RESERVED' AND created_at < ?
                """,
                (UsageStatus.RELEASED.value, cutoff),
            )
            count = int(cur.rowcount or 0)
            await conn.execute("COMMIT;")
            return count

    async def get_finops_summary(self) -> dict[str, Any]:
        async with self.db.read_connection() as conn:
            cur = await conn.execute(
                """
                SELECT
                    COALESCE(SUM(estimated_pro_tokens_saved), 0) AS total_saved,
                    COALESCE(SUM(prompt_tokens + completion_tokens), 0) AS total_consumed,
                    COUNT(*) AS total_calls,
                    COALESCE(SUM(CASE WHEN tier = 2 THEN prompt_tokens + completion_tokens ELSE 0 END), 0) AS deepseek_tokens,
                    COALESCE(SUM(CASE WHEN tier = 2 THEN cost_usd ELSE 0.0 END), 0.0) AS deepseek_cost_usd,
                    COALESCE(SUM(CASE WHEN correlation_id LIKE 'mcp_%' THEN 1 ELSE 0 END), 0) AS mcp_delegations
                FROM usage_ledger
                WHERE status = 'COMMITTED'
                """
            )
            row = await cur.fetchone()
            cache_cur = await conn.execute(
                "SELECT COALESCE(SUM(hit_count), 0) AS cache_hits FROM response_cache"
            )
            cache_row = await cache_cur.fetchone()
            sem_hits = 0
            try:
                sem_cur = await conn.execute(
                    "SELECT COALESCE(SUM(hit_count), 0) AS sem_hits FROM semantic_cache"
                )
                sem_row = await sem_cur.fetchone()
                sem_hits = int(sem_row["sem_hits"]) if sem_row else 0
            except Exception:
                sem_hits = 0
            return {
                "total_tokens_saved": int(row["total_saved"]) if row else 0,
                "total_tokens_consumed": int(row["total_consumed"]) if row else 0,
                "total_calls": int(row["total_calls"]) if row else 0,
                "cache_hits": (int(cache_row["cache_hits"]) if cache_row else 0) + sem_hits,
                "semantic_cache_hits": sem_hits,
                "deepseek_tokens_used": int(row["deepseek_tokens"]) if row else 0,
                "deepseek_cost_usd": round(float(row["deepseek_cost_usd"]), 6) if row else 0.0,
                "mcp_delegations": int(row["mcp_delegations"]) if row else 0,
            }

    async def get_savings_history(self, period: str = "day") -> dict[str, Any]:
        """Historico de economia de tokens agrupado por hora (day=24h) ou dia (week=7d, month=30d)."""
        now_local = datetime.now().astimezone()
        if period == "month":
            num_buckets = 30
            start_local = (now_local - timedelta(days=num_buckets - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
            keys = [(start_local + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(num_buckets)]
            labels = [(start_local + timedelta(days=i)).strftime("%d/%m") for i in range(num_buckets)]
            full_labels = [(start_local + timedelta(days=i)).strftime("%d/%m/%Y") for i in range(num_buckets)]
        elif period == "week":
            num_buckets = 7
            start_local = (now_local - timedelta(days=num_buckets - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
            keys = [(start_local + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(num_buckets)]
            labels = [(start_local + timedelta(days=i)).strftime("%d/%m") for i in range(num_buckets)]
            full_labels = [(start_local + timedelta(days=i)).strftime("%d/%m/%Y") for i in range(num_buckets)]
        else:
            period = "day"
            num_buckets = 24
            start_local = (now_local - timedelta(hours=num_buckets - 1)).replace(minute=0, second=0, microsecond=0)
            keys = [(start_local + timedelta(hours=i)).strftime("%Y-%m-%d %H") for i in range(num_buckets)]
            labels = [(start_local + timedelta(hours=i)).strftime("%Hh") for i in range(num_buckets)]
            full_labels = [(start_local + timedelta(hours=i)).strftime("%d/%m %H:00") for i in range(num_buckets)]

        start_utc_iso = start_local.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
        buckets: dict[str, dict[str, int]] = {k: {"saved": 0, "calls": 0} for k in keys}

        async with self.db.read_connection() as conn:
            cur = await conn.execute(
                """
                SELECT created_at, estimated_pro_tokens_saved
                FROM usage_ledger
                WHERE status = 'COMMITTED' AND created_at >= ?
                """,
                (start_utc_iso,),
            )
            rows = await cur.fetchall()

        for r in rows:
            raw_ts = str(r["created_at"] or "")
            try:
                dt = datetime.fromisoformat(raw_ts.replace("Z", "+00:00")).astimezone()
                bkey = dt.strftime("%Y-%m-%d %H") if period == "day" else dt.strftime("%Y-%m-%d")
                if bkey in buckets:
                    buckets[bkey]["saved"] += int(r["estimated_pro_tokens_saved"] or 0)
                    buckets[bkey]["calls"] += 1
            except Exception:
                continue

        points = []
        total_saved = 0
        total_calls = 0
        peak_val = 0
        peak_label = "—"
        for k, lbl, flbl in zip(keys, labels, full_labels):
            sv = buckets[k]["saved"]
            cl = buckets[k]["calls"]
            total_saved += sv
            total_calls += cl
            if sv > peak_val:
                peak_val = sv
                peak_label = flbl
            points.append({"label": lbl, "full_label": flbl, "saved": sv, "calls": cl})

        return {
            "period": period,
            "total_saved": total_saved,
            "total_calls": total_calls,
            "peak_value": peak_val,
            "peak_label": peak_label,
            "avg_value": round(total_saved / max(1, len(points))),
            "points": points,
        }

    async def get_cached_response(self, cache_key: str) -> dict[str, Any] | None:
        now = utc_now_iso()
        async with self.db.write_connection() as conn:
            await conn.execute("BEGIN IMMEDIATE;")
            cur = await conn.execute(
                "SELECT * FROM response_cache WHERE cache_key = ? AND expires_at > ?",
                (cache_key, now),
            )
            row = await cur.fetchone()
            if not row:
                await conn.execute("COMMIT;")
                return None
            await conn.execute(
                "UPDATE response_cache SET hit_count = hit_count + 1 WHERE cache_key = ?",
                (cache_key,),
            )
            await conn.execute("COMMIT;")
            return dict(row)

    async def put_cached_response(
        self,
        cache_key: str,
        tier: ComplexityTier,
        model_name: str,
        response_body: str,
        parsed_json: Any | None,
        estimated_tokens: int,
        ttl_seconds: int = 86400,
    ) -> None:
        now_dt = datetime.now(timezone.utc)
        expires_at = (now_dt + timedelta(seconds=ttl_seconds)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        parsed_str = json.dumps(parsed_json, ensure_ascii=False) if parsed_json is not None else None
        async with self.db.write_connection() as conn:
            await conn.execute("BEGIN IMMEDIATE;")
            await conn.execute(
                """
                INSERT INTO response_cache (
                    cache_key, tier, model_name, response_body, parsed_json,
                    estimated_tokens, hit_count, created_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    response_body = excluded.response_body,
                    parsed_json = excluded.parsed_json,
                    expires_at = excluded.expires_at
                """,
                (
                    cache_key,
                    int(tier),
                    model_name,
                    response_body,
                    parsed_str,
                    estimated_tokens,
                    now_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                    expires_at,
                ),
            )
            await conn.execute("COMMIT;")

    async def get_context_cache(
        self, content_hash: str, account_id: str, model_name: str
    ) -> dict[str, Any] | None:
        now = utc_now_iso()
        async with self.db.read_connection() as conn:
            cur = await conn.execute(
                """
                SELECT * FROM context_caches
                WHERE content_hash = ? AND account_id = ? AND model_name = ? AND expires_at > ?
                """,
                (content_hash, account_id, model_name, now),
            )
            row = await cur.fetchone()
            return dict(row) if row else None

    async def save_context_cache(
        self,
        content_hash: str,
        account_id: str,
        model_name: str,
        remote_cache_id: str,
        token_count: int,
        ttl_seconds: int = 3600,
    ) -> None:
        now_dt = datetime.now(timezone.utc)
        expires_at = (now_dt + timedelta(seconds=ttl_seconds)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        async with self.db.write_connection() as conn:
            await conn.execute("BEGIN IMMEDIATE;")
            await conn.execute(
                """
                INSERT INTO context_caches (
                    content_hash, account_id, model_name, remote_cache_id,
                    token_count, created_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(content_hash, account_id, model_name) DO UPDATE SET
                    remote_cache_id = excluded.remote_cache_id,
                    token_count = excluded.token_count,
                    expires_at = excluded.expires_at
                """,
                (
                    content_hash,
                    account_id,
                    model_name,
                    remote_cache_id,
                    token_count,
                    now_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                    expires_at,
                ),
            )
            await conn.execute("COMMIT;")

    async def ensure_pipeline_run(self, run_id: str, pipeline_name: str) -> None:
        now = utc_now_iso()
        async with self.db.write_connection() as conn:
            await conn.execute("BEGIN IMMEDIATE;")
            await conn.execute(
                """
                INSERT INTO pipeline_runs (run_id, pipeline_name, status, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(run_id) DO UPDATE SET updated_at = excluded.updated_at
                """,
                (run_id, pipeline_name, StepStatus.IN_PROGRESS.value, now, now),
            )
            await conn.execute("COMMIT;")

    async def upsert_pipeline_step(
        self,
        run_id: str,
        step_index: int,
        step_name: str,
        status: StepStatus,
        input_payload: str | None = None,
        output_payload: str | None = None,
        artifact_path: str | None = None,
        tokens_used: int = 0,
        error_trace: str | None = None,
    ) -> None:
        now = utc_now_iso()
        async with self.db.write_connection() as conn:
            await conn.execute("BEGIN IMMEDIATE;")
            await conn.execute(
                """
                INSERT INTO pipeline_steps (
                    run_id, step_index, step_name, status,
                    input_payload, output_payload, artifact_path,
                    tokens_used, error_trace, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(run_id, step_name) DO UPDATE SET
                    status = excluded.status,
                    input_payload = COALESCE(excluded.input_payload, pipeline_steps.input_payload),
                    output_payload = COALESCE(excluded.output_payload, pipeline_steps.output_payload),
                    artifact_path = COALESCE(excluded.artifact_path, pipeline_steps.artifact_path),
                    tokens_used = excluded.tokens_used,
                    error_trace = excluded.error_trace,
                    updated_at = excluded.updated_at
                """,
                (
                    run_id,
                    step_index,
                    step_name,
                    status.value,
                    input_payload,
                    output_payload,
                    artifact_path,
                    tokens_used,
                    error_trace,
                    now,
                    now,
                ),
            )
            if status == StepStatus.FAILED:
                await conn.execute(
                    "UPDATE pipeline_runs SET status = ?, updated_at = ? WHERE run_id = ?",
                    (StepStatus.FAILED.value, now, run_id),
                )
            await conn.execute("COMMIT;")

    async def get_pipeline_step(self, run_id: str, step_name: str) -> PipelineStepRecord | None:
        async with self.db.read_connection() as conn:
            cur = await conn.execute(
                "SELECT * FROM pipeline_steps WHERE run_id = ? AND step_name = ?",
                (run_id, step_name),
            )
            row = await cur.fetchone()
            if not row:
                return None
            return PipelineStepRecord(
                id=row["id"],
                run_id=row["run_id"],
                step_index=row["step_index"],
                step_name=row["step_name"],
                status=StepStatus(row["status"]),
                input_payload=row["input_payload"],
                output_payload=row["output_payload"],
                artifact_path=row["artifact_path"],
                tokens_used=row["tokens_used"],
                error_trace=row["error_trace"],
                updated_at=row["updated_at"],
            )

    async def get_pipeline_run(self, run_id: str) -> PipelineRunRecord | None:
        async with self.db.read_connection() as conn:
            cur = await conn.execute(
                "SELECT * FROM pipeline_runs WHERE run_id = ?", (run_id,)
            )
            run_row = await cur.fetchone()
            if not run_row:
                return None
            step_cur = await conn.execute(
                "SELECT * FROM pipeline_steps WHERE run_id = ? ORDER BY step_index ASC, id ASC",
                (run_id,),
            )
            step_rows = await step_cur.fetchall()
            steps = [
                PipelineStepRecord(
                    id=r["id"],
                    run_id=r["run_id"],
                    step_index=r["step_index"],
                    step_name=r["step_name"],
                    status=StepStatus(r["status"]),
                    input_payload=r["input_payload"],
                    output_payload=r["output_payload"],
                    artifact_path=r["artifact_path"],
                    tokens_used=r["tokens_used"],
                    error_trace=r["error_trace"],
                    updated_at=r["updated_at"],
                )
                for r in step_rows
            ]
            return PipelineRunRecord(
                run_id=run_row["run_id"],
                pipeline_name=run_row["pipeline_name"],
                status=StepStatus(run_row["status"]),
                created_at=run_row["created_at"],
                updated_at=run_row["updated_at"],
                steps=steps,
            )

    async def list_pipeline_runs(self, limit: int = 25) -> list[PipelineRunRecord]:
        async with self.db.read_connection() as conn:
            cur = await conn.execute(
                "SELECT run_id FROM pipeline_runs ORDER BY updated_at DESC LIMIT ?",
                (limit,),
            )
            ids = [r["run_id"] for r in await cur.fetchall()]
        results: list[PipelineRunRecord] = []
        for rid in ids:
            rec = await self.get_pipeline_run(rid)
            if rec:
                results.append(rec)
        return results

    async def mark_pipeline_status(self, run_id: str, status: StepStatus) -> None:
        now = utc_now_iso()
        async with self.db.write_connection() as conn:
            await conn.execute("BEGIN IMMEDIATE;")
            await conn.execute(
                "UPDATE pipeline_runs SET status = ?, updated_at = ? WHERE run_id = ?",
                (status.value, now, run_id),
            )
            await conn.execute("COMMIT;")

    async def save_routing_decision(
        self,
        decision_id: str,
        correlation_id: str,
        prompt_preview: str,
        request_payload: str | None,
        stage_used: str,
        detected_tier: ComplexityTier,
        confidence: float,
        recommended_model: str,
        mode: ExecutionMode,
        approval_status: ApprovalStatus,
        reason: str,
    ) -> None:
        now = utc_now_iso()
        async with self.db.write_connection() as conn:
            await conn.execute("BEGIN IMMEDIATE;")
            await conn.execute(
                """
                INSERT INTO routing_decisions (
                    decision_id, correlation_id, prompt_preview, request_payload,
                    stage_used, detected_tier, confidence, recommended_model,
                    mode, approval_status, reason, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    decision_id,
                    correlation_id,
                    prompt_preview[:240],
                    request_payload,
                    stage_used,
                    int(detected_tier),
                    confidence,
                    recommended_model,
                    mode.value,
                    approval_status.value,
                    reason,
                    now,
                ),
            )
            await conn.execute("COMMIT;")

    async def get_routing_decision(self, decision_id: str) -> dict[str, Any] | None:
        async with self.db.read_connection() as conn:
            cur = await conn.execute(
                "SELECT * FROM routing_decisions WHERE decision_id = ?", (decision_id,)
            )
            row = await cur.fetchone()
            return dict(row) if row else None

    async def update_approval(
        self,
        decision_id: str,
        status: ApprovalStatus,
        override_tier: ComplexityTier | None = None,
    ) -> None:
        async with self.db.write_connection() as conn:
            await conn.execute("BEGIN IMMEDIATE;")
            await conn.execute(
                """
                UPDATE routing_decisions
                SET approval_status = ?, user_override_tier = ?
                WHERE decision_id = ?
                """,
                (
                    status.value,
                    int(override_tier) if override_tier is not None else None,
                    decision_id,
                ),
            )
            await conn.execute("COMMIT;")

    async def list_pending_approvals(self) -> list[dict[str, Any]]:
        async with self.db.read_connection() as conn:
            cur = await conn.execute(
                """
                SELECT * FROM routing_decisions
                WHERE approval_status = 'PENDING'
                ORDER BY created_at DESC
                LIMIT 50
                """
            )
            return [dict(r) for r in await cur.fetchall()]

    async def list_recent_decisions(self, limit: int = 30) -> list[dict[str, Any]]:
        async with self.db.read_connection() as conn:
            cur = await conn.execute(
                "SELECT * FROM routing_decisions ORDER BY created_at DESC LIMIT ?",
                (limit,),
            )
            return [dict(r) for r in await cur.fetchall()]

    # ------------------------------------------------------------------
    # Semantic Cache (P1)
    # ------------------------------------------------------------------
    async def list_semantic_cache_candidates(
        self, tier: ComplexityTier, scope_hash: str, limit: int = 150
    ) -> list[dict[str, Any]]:
        now = utc_now_iso()
        async with self.db.read_connection() as conn:
            cur = await conn.execute(
                """
                SELECT * FROM semantic_cache
                WHERE tier = ? AND scope_hash = ? AND expires_at > ?
                ORDER BY hit_count DESC, id DESC
                LIMIT ?
                """,
                (int(tier), scope_hash, now, limit),
            )
            return [dict(r) for r in await cur.fetchall()]

    async def increment_semantic_cache_hit(self, entry_id: int) -> None:
        async with self.db.write_connection() as conn:
            await conn.execute("BEGIN IMMEDIATE;")
            await conn.execute(
                "UPDATE semantic_cache SET hit_count = hit_count + 1 WHERE id = ?",
                (entry_id,),
            )
            await conn.execute("COMMIT;")

    async def put_semantic_cache_entry(
        self,
        *,
        prompt_hash: str,
        scope_hash: str,
        tier: ComplexityTier,
        model_name: str,
        prompt_preview: str,
        embedding_json: str,
        invariants_json: str,
        response_body: str,
        parsed_json: Any | None,
        estimated_tokens: int,
        ttl_seconds: int = 86400,
    ) -> None:
        now_dt = datetime.now(timezone.utc)
        expires_at = (now_dt + timedelta(seconds=ttl_seconds)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        parsed_str = json.dumps(parsed_json, ensure_ascii=False) if parsed_json is not None else None
        async with self.db.write_connection() as conn:
            await conn.execute("BEGIN IMMEDIATE;")
            await conn.execute(
                """
                INSERT INTO semantic_cache (
                    prompt_hash, scope_hash, tier, model_name, prompt_preview,
                    embedding_json, invariants_json, response_body, parsed_json,
                    estimated_tokens, hit_count, created_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                ON CONFLICT(prompt_hash) DO UPDATE SET
                    response_body = excluded.response_body,
                    parsed_json = excluded.parsed_json,
                    expires_at = excluded.expires_at
                """,
                (
                    prompt_hash,
                    scope_hash,
                    int(tier),
                    model_name,
                    prompt_preview,
                    embedding_json,
                    invariants_json,
                    response_body,
                    parsed_str,
                    estimated_tokens,
                    now_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                    expires_at,
                ),
            )
            await conn.execute("COMMIT;")

    # ------------------------------------------------------------------
    # Contextual Bandit LinUCB (P1)
    # ------------------------------------------------------------------
    async def list_bandit_arms(self) -> list[dict[str, Any]]:
        async with self.db.read_connection() as conn:
            cur = await conn.execute("SELECT * FROM bandit_arms ORDER BY tier ASC")
            return [dict(r) for r in await cur.fetchall()]

    async def upsert_bandit_arm(
        self,
        *,
        arm_id: str,
        tier: int,
        pulls: int,
        total_reward: float,
        a_inv_json: str,
        b_vec_json: str,
    ) -> None:
        now = utc_now_iso()
        async with self.db.write_connection() as conn:
            await conn.execute("BEGIN IMMEDIATE;")
            await conn.execute(
                """
                INSERT INTO bandit_arms (arm_id, tier, pulls, total_reward, a_inv_json, b_vec_json, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(arm_id) DO UPDATE SET
                    pulls = excluded.pulls,
                    total_reward = excluded.total_reward,
                    a_inv_json = excluded.a_inv_json,
                    b_vec_json = excluded.b_vec_json,
                    updated_at = excluded.updated_at
                """,
                (arm_id, tier, pulls, total_reward, a_inv_json, b_vec_json, now),
            )
            await conn.execute("COMMIT;")

    async def log_bandit_observation(
        self,
        *,
        correlation_id: str,
        tier: int,
        features_json: str,
        reward: float,
        source: str = "auto_telemetry",
    ) -> None:
        now = utc_now_iso()
        async with self.db.write_connection() as conn:
            await conn.execute("BEGIN IMMEDIATE;")
            await conn.execute(
                """
                INSERT INTO bandit_observations (correlation_id, tier, features_json, reward, source, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (correlation_id, tier, features_json, reward, source, now),
            )
            await conn.execute("COMMIT;")

    async def get_bandit_observation_by_corr(self, correlation_id: str) -> dict[str, Any] | None:
        async with self.db.read_connection() as conn:
            cur = await conn.execute(
                "SELECT * FROM bandit_observations WHERE correlation_id = ? ORDER BY id DESC LIMIT 1",
                (correlation_id,),
            )
            row = await cur.fetchone()
            return dict(row) if row else None

    # ------------------------------------------------------------------
    # FinOps Honesto (ROI real + Failure Tax + P50/P95 + AST Diet)
    # ------------------------------------------------------------------
    async def get_honest_finops_roi(self, window: str = "all") -> dict[str, Any]:
        win = (window or "all").strip().lower()
        cutoff_iso: str | None = None
        if win == "24h":
            cutoff_iso = (datetime.now(timezone.utc) - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        elif win == "7d":
            cutoff_iso = (datetime.now(timezone.utc) - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        else:
            win = "all"

        async with self.db.read_connection() as conn:
            if cutoff_iso is not None:
                cur = await conn.execute(
                    """
                    SELECT tier, status, prompt_tokens, completion_tokens,
                           estimated_pro_tokens_saved, cost_usd, latency_ms,
                           diet_tokens_saved, verifier_passed, error_code
                    FROM usage_ledger
                    WHERE created_at >= ?
                    """,
                    (cutoff_iso,),
                )
            else:
                cur = await conn.execute(
                    """
                    SELECT tier, status, prompt_tokens, completion_tokens,
                           estimated_pro_tokens_saved, cost_usd, latency_ms,
                           diet_tokens_saved, verifier_passed, error_code
                    FROM usage_ledger
                    """
                )
            rows = [dict(r) for r in await cur.fetchall()]
            exact_cache = dict(
                await (
                    await conn.execute(
                        "SELECT COUNT(*) AS entries, COALESCE(SUM(hit_count), 0) AS hits FROM response_cache"
                    )
                ).fetchone()
            )
            sem_cache = dict(
                await (
                    await conn.execute(
                        "SELECT COUNT(*) AS entries, COALESCE(SUM(hit_count), 0) AS hits FROM semantic_cache"
                    )
                ).fetchone()
            )

        by_tier: dict[int, dict[str, Any]] = {}
        error_counts: dict[str, int] = {}
        total_diet_saved = 0
        verifier_total = 0
        verifier_pass = 0

        for r in rows:
            t = int(r["tier"])
            bucket = by_tier.setdefault(
                t,
                {
                    "tier": t,
                    "committed": 0,
                    "released": 0,
                    "reserved": 0,
                    "tokens_committed": 0,
                    "tokens_wasted_released": 0,
                    "cost_usd": 0.0,
                    "latencies": [],
                },
            )
            st = str(r["status"])
            tok = int(r["prompt_tokens"] or 0) + int(r["completion_tokens"] or 0)
            if st == "COMMITTED":
                bucket["committed"] += 1
                bucket["tokens_committed"] += tok
                bucket["cost_usd"] += float(r["cost_usd"] or 0.0)
                if int(r["latency_ms"] or 0) > 0:
                    bucket["latencies"].append(int(r["latency_ms"]))
                total_diet_saved += int(r["diet_tokens_saved"] or 0)
                if r["verifier_passed"] is not None:
                    verifier_total += 1
                    if int(r["verifier_passed"]) == 1:
                        verifier_pass += 1
            elif st == "RELEASED":
                bucket["released"] += 1
                bucket["tokens_wasted_released"] += tok
                ec = str(r["error_code"] or "UNLOGGED_LEGACY_ERROR")
                error_counts[ec] = error_counts.get(ec, 0) + 1
            else:
                bucket["reserved"] += 1

        def _pct(vals: list[int], q: float) -> int:
            if not vals:
                return 0
            s = sorted(vals)
            idx = min(len(s) - 1, max(0, int(round((len(s) - 1) * q))))
            return s[idx]

        tier_report = []
        total_attempts = 0
        total_committed = 0
        for t in sorted(by_tier):
            b = by_tier[t]
            attempts = b["committed"] + b["released"]
            total_attempts += attempts
            total_committed += b["committed"]
            success_rate = round((b["committed"] / attempts) * 100.0, 1) if attempts > 0 else 0.0
            retry_tax_ratio = round(b["released"] / max(1, b["committed"]), 2) if b["committed"] > 0 else float(b["released"])
            tier_report.append(
                {
                    "tier": t,
                    "committed": b["committed"],
                    "released": b["released"],
                    "reserved_active": b["reserved"],
                    "success_rate_pct": success_rate,
                    "retry_tax_ratio": retry_tax_ratio,
                    "tokens_committed": b["tokens_committed"],
                    "cost_usd_total": round(b["cost_usd"], 6),
                    "effective_cost_per_success_usd": round(b["cost_usd"] / max(1, b["committed"]), 6),
                    "latency_p50_ms": _pct(b["latencies"], 0.50),
                    "latency_p95_ms": _pct(b["latencies"], 0.95),
                }
            )

        exact_hits = int(exact_cache.get("hits") or 0)
        sem_hits = int(sem_cache.get("hits") or 0)
        total_served = total_committed + exact_hits + sem_hits
        cache_hit_rate = round(((exact_hits + sem_hits) / total_served) * 100.0, 2) if total_served > 0 else 0.0
        top_errors = sorted(
            [{"error_code": k, "count": v} for k, v in error_counts.items()],
            key=lambda x: x["count"],
            reverse=True,
        )[:10]

        return {
            "window": win,
            "overall_success_rate_pct": round((total_committed / total_attempts) * 100.0, 1) if total_attempts > 0 else 0.0,
            "total_committed_calls": total_committed,
            "total_failed_released": total_attempts - total_committed,
            "exact_cache": {"entries": int(exact_cache.get("entries") or 0), "hits": exact_hits},
            "semantic_cache": {"entries": int(sem_cache.get("entries") or 0), "hits": sem_hits},
            "combined_cache_hit_rate_pct": cache_hit_rate,
            "context_diet_tokens_saved": total_diet_saved,
            "deterministic_verifier": {
                "checked": verifier_total,
                "passed": verifier_pass,
                "pass_rate_pct": round((verifier_pass / verifier_total) * 100.0, 1) if verifier_total > 0 else 0.0,
            },
            "by_tier": tier_report,
            "top_errors": top_errors,
        }
