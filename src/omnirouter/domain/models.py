from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field

from omnirouter.domain.enums import (
    ApprovalStatus,
    CircuitState,
    ComplexityTier,
    ExecutionMode,
    PriorityLevel,
    ProviderType,
    StepStatus,
)


class AccountConfig(BaseModel):
    account_id: str
    label: str
    enabled: bool = True
    provider_type: ProviderType = ProviderType.GEMINI_API
    api_key_env: str = ""
    cli_profile_dir: str = ""
    daily_token_limit: int = Field(default=1_000_000, ge=1)
    weekly_token_limit: int = Field(default=5_000_000, ge=1)
    daily_request_limit: int = Field(default=500, ge=1)
    weekly_request_limit: int = Field(default=2500, ge=1)
    rpm_limit: int = Field(default=15, ge=1)
    tpm_limit: int = Field(default=250_000, ge=1)


class ClassificationResult(BaseModel):
    tier: ComplexityTier
    confidence: float = Field(ge=0.0, le=1.0)
    stage_used: str
    reason: str
    recommended_model: str
    estimated_input_tokens: int = Field(default=0, ge=0)
    estimated_output_tokens: int = Field(default=0, ge=0)
    script_key: str | None = None


class RouteRequest(BaseModel):
    prompt: str = Field(min_length=1)
    system_prompt: str | None = None
    pipeline_tag: str | None = None
    response_schema: dict[str, Any] | None = None
    priority: PriorityLevel = PriorityLevel.NORMAL
    force_tier: ComplexityTier | None = None
    force_account_id: str | None = None
    context_cache_key: str | None = None
    run_id: str | None = None
    step_name: str | None = None
    step_index: int = 0
    dry_run: bool = False
    use_cache: bool = True
    metadata: dict[str, Any] = Field(default_factory=dict)


class RouteMetadata(BaseModel):
    correlation_id: str
    decision_id: str | None = None
    tier: ComplexityTier
    model: str
    provider: ProviderType
    account_id: str | None = None
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_tokens: int = 0
    estimated_pro_tokens_saved: int = 0
    cache_hit: bool = False
    latency_ms: int = 0
    mode: ExecutionMode = ExecutionMode.AUTO
    reason: str = ""
    json_repaired: bool = False
    cost_usd: float = 0.0
    semantic_cache_hit: bool = False
    semantic_similarity: float | None = None
    diet_tokens_saved: int = 0
    verifier_gate: str | None = None
    verifier_passed: bool | None = None
    speculative_escalated: bool = False
    bandit_used: bool = False
    secrets_redacted: int = 0


class RouteResponse(BaseModel):
    status: str = "completed"
    response: str | None = None
    parsed_json: dict[str, Any] | list[Any] | None = None
    classification: ClassificationResult | None = None
    metadata: RouteMetadata


class AccountTelemetry(BaseModel):
    account_id: str
    label: str
    enabled: bool
    provider_type: ProviderType
    daily_tokens_used: int = 0
    daily_token_limit: int = 1
    weekly_tokens_used: int = 0
    weekly_token_limit: int = 1
    daily_requests_used: int = 0
    weekly_requests_used: int = 0
    rpm_current: int = 0
    rpm_limit: int = 1
    load_index: float = 0.0
    daily_ratio: float = 0.0
    weekly_ratio: float = 0.0
    circuit_state: CircuitState = CircuitState.CLOSED
    cooldown_until: datetime | None = None


class QuotaOverview(BaseModel):
    mode: ExecutionMode
    batch_paused: bool
    health_color: str
    accounts: list[AccountTelemetry]
    ollama_online: bool
    ollama_model: str
    deepseek_online: bool = False
    deepseek_mode: str = "deepseek_api"
    deepseek_tokens_used: int = 0
    deepseek_cost_usd: float = 0.0
    total_tokens_saved: int = 0
    cache_hits: int = 0
    mcp_delegations: int = 0


class PipelineStepRecord(BaseModel):
    id: int | None = None
    run_id: str
    step_index: int
    step_name: str
    status: StepStatus
    input_payload: str | None = None
    output_payload: str | None = None
    artifact_path: str | None = None
    tokens_used: int = 0
    error_trace: str | None = None
    updated_at: str | None = None


class PipelineRunRecord(BaseModel):
    run_id: str
    pipeline_name: str
    status: StepStatus
    created_at: str | None = None
    updated_at: str | None = None
    steps: list[PipelineStepRecord] = Field(default_factory=list)


class ApprovalRequest(BaseModel):
    action: ApprovalStatus
    override_tier: ComplexityTier | None = None
    override_account_id: str | None = None


class HardwareProfile(BaseModel):
    os_name: str
    os_version: str
    cpu_cores: int
    ram_gb: float
    gpu_name: str | None = None
    vram_gb: float = 0.0
    ollama_installed: bool = False
    ollama_running: bool = False
    ollama_models: list[str] = Field(default_factory=list)
    gemini_cli_installed: bool = False
    gemini_cli_path: str | None = None
    opencode_cli_installed: bool = False
    opencode_cli_path: str | None = None
    claude_cli_installed: bool = False
    claude_cli_path: str | None = None
    recommended_port: int = 8765
    timezone: str = "America/Sao_Paulo"


class ConsentSetupPayload(BaseModel):
    consent_granted: bool
    account_a_mode: ProviderType = ProviderType.GEMINI_API
    account_a_api_key: str | None = None
    account_b_mode: ProviderType = ProviderType.GEMINI_API
    account_b_api_key: str | None = None
    deepseek_mode: ProviderType = ProviderType.DEEPSEEK_API
    deepseek_api_key: str | None = None
    install_ollama: bool = True
    pull_recommended_model: bool = True
    enable_windows_startup: bool = True
    register_mcp: bool = True
    initial_mode: ExecutionMode = ExecutionMode.SUGGEST
    daily_token_limit: int = Field(default=1_000_000, ge=1000)
    weekly_token_limit: int = Field(default=5_000_000, ge=5000)
