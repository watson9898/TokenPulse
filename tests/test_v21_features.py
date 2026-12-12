from __future__ import annotations

from pathlib import Path

import pytest

from omnirouter.providers.deepseek_provider import estimate_deepseek_cost_usd
from omnirouter.setup.workspace_diet import apply_workspace_diet, plan_workspace_diet


def test_deepseek_cost_estimation() -> None:
    cost = estimate_deepseek_cost_usd("deepseek-chat", 100_000, 50_000, cached_tokens=40_000)
    assert cost > 0
    assert cost < 0.1


def test_workspace_diet_creates_files_and_backups(tmp_path: Path) -> None:
    existing = tmp_path / ".claudeignore"
    existing.write_text("custom_secret.bin\n", encoding="utf-8")

    plan = plan_workspace_diet(tmp_path)
    assert len(plan["files"]) == 3

    res = apply_workspace_diet(tmp_path)
    assert res["ok"] is True
    assert (tmp_path / ".claudeignore.omni.bak").exists()
    content = (tmp_path / ".claudeignore").read_text(encoding="utf-8")
    assert "custom_secret.bin" in content
    assert "*.stl" in content
    assert "*.apk" in content
    assert (tmp_path / "CLAUDE.md").exists()
    assert (tmp_path / "PLAN.md").exists()


def test_mcp_server_exposes_exactly_four_tools() -> None:
    from omnirouter.mcp.server import mcp

    tools = list(mcp._tool_manager._tools.keys())
    assert len(tools) == 4
    assert set(tools) == {
        "delegate_code_task",
        "delegate_bulk_copy",
        "summarize_large_log",
        "check_budget_and_route",
    }
