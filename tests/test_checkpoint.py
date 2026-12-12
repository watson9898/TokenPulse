from __future__ import annotations

from pathlib import Path

import pytest

from omnirouter.core.checkpoint import CheckpointManager
from omnirouter.storage.database import Database
from omnirouter.storage.repositories import Repository


@pytest.mark.asyncio
async def test_idempotent_checkpoint_resume(tmp_path: Path) -> None:
    db = Database(tmp_path / "cp.db")
    await db.initialize()
    repo = Repository(db)
    cp = CheckpointManager(repo)

    await cp.start_step("run_yt_01", "youtube_weekly", 0, "roteiro_dia_1", {"tema": "IA"})
    await cp.complete_step("run_yt_01", 0, "roteiro_dia_1", "Roteiro pronto!", tokens_used=1200)
    await cp.start_step("run_yt_01", "youtube_weekly", 1, "upload_dia_1", {"video": "v1.mp4"})
    await cp.fail_step("run_yt_01", 1, "upload_dia_1", "Timeout YouTube API")

    done = await cp.get_completed_step("run_yt_01", "roteiro_dia_1")
    assert done is not None
    assert done.output_payload == "Roteiro pronto!"

    plan = await cp.get_resume_plan("run_yt_01")
    assert plan is not None
    assert plan["completed_steps"] == ["roteiro_dia_1"]
    assert plan["next_step"]["step_name"] == "upload_dia_1"
