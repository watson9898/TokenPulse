from __future__ import annotations

import json
from typing import Any

from omnirouter.domain.enums import StepStatus
from omnirouter.domain.models import PipelineRunRecord, PipelineStepRecord
from omnirouter.storage.repositories import Repository


class CheckpointManager:
    """Maquina de estados idempotente para retomada de pipelines sem regerar etapas concluidas."""

    def __init__(self, repo: Repository):
        self.repo = repo

    async def get_completed_step(self, run_id: str, step_name: str) -> PipelineStepRecord | None:
        step = await self.repo.get_pipeline_step(run_id, step_name)
        if step and step.status == StepStatus.COMPLETED:
            return step
        return None

    async def start_step(
        self,
        run_id: str,
        pipeline_name: str,
        step_index: int,
        step_name: str,
        input_payload: dict[str, Any] | str,
    ) -> None:
        await self.repo.ensure_pipeline_run(run_id, pipeline_name)
        serialized = (
            json.dumps(input_payload, ensure_ascii=False)
            if not isinstance(input_payload, str)
            else input_payload
        )
        await self.repo.upsert_pipeline_step(
            run_id=run_id,
            step_index=step_index,
            step_name=step_name,
            status=StepStatus.IN_PROGRESS,
            input_payload=serialized,
        )

    async def complete_step(
        self,
        run_id: str,
        step_index: int,
        step_name: str,
        output_payload: str,
        tokens_used: int = 0,
        artifact_path: str | None = None,
    ) -> None:
        await self.repo.upsert_pipeline_step(
            run_id=run_id,
            step_index=step_index,
            step_name=step_name,
            status=StepStatus.COMPLETED,
            output_payload=output_payload,
            artifact_path=artifact_path,
            tokens_used=tokens_used,
            error_trace=None,
        )

    async def fail_step(
        self,
        run_id: str,
        step_index: int,
        step_name: str,
        error_trace: str,
    ) -> None:
        await self.repo.upsert_pipeline_step(
            run_id=run_id,
            step_index=step_index,
            step_name=step_name,
            status=StepStatus.FAILED,
            error_trace=error_trace[:2000],
        )

    async def get_resume_plan(self, run_id: str) -> dict[str, Any] | None:
        run: PipelineRunRecord | None = await self.repo.get_pipeline_run(run_id)
        if not run:
            return None
        completed = [s.step_name for s in run.steps if s.status == StepStatus.COMPLETED]
        pending_or_failed = [
            s for s in run.steps if s.status in (StepStatus.FAILED, StepStatus.PENDING, StepStatus.IN_PROGRESS)
        ]
        return {
            "run_id": run.run_id,
            "pipeline_name": run.pipeline_name,
            "status": run.status.value,
            "completed_steps": completed,
            "next_step": pending_or_failed[0].model_dump() if pending_or_failed else None,
            "remaining_count": len(pending_or_failed),
        }
