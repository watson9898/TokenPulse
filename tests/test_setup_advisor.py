from __future__ import annotations

from omnirouter.domain.models import HardwareProfile
from omnirouter.setup.consent_plan import build_consent_plan
from omnirouter.setup.hardware_advisor import recommend_local_models


def test_hardware_advisor_tiers() -> None:
    gpu_high = HardwareProfile(os_name="Windows", os_version="11", cpu_cores=16, ram_gb=32.0, gpu_name="RTX 4070", vram_gb=12.0)
    rec_high = recommend_local_models(gpu_high)
    assert rec_high.enable_ollama is True
    assert rec_high.tier1_model == "qwen2.5:7b"

    mid = HardwareProfile(os_name="Windows", os_version="11", cpu_cores=8, ram_gb=16.0, gpu_name=None, vram_gb=0.0)
    rec_mid = recommend_local_models(mid)
    assert rec_mid.enable_ollama is True
    assert rec_mid.tier1_model == "qwen2.5:3b"

    low = HardwareProfile(os_name="Windows", os_version="10", cpu_cores=4, ram_gb=8.0, gpu_name=None, vram_gb=0.0)
    rec_low = recommend_local_models(low)
    assert rec_low.enable_ollama is False

    plan = build_consent_plan(gpu_high)
    assert len(plan["actions"]) >= 5
