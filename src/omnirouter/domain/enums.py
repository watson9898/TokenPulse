from __future__ import annotations

from enum import Enum, IntEnum


class ComplexityTier(IntEnum):
    TIER_0_DETERMINISTIC = 0
    TIER_1_LOCAL = 1
    TIER_2_DEEPSEEK = 2
    TIER_3_FLASH = 3
    TIER_4_PRO = 4


class ExecutionMode(str, Enum):
    AUTO = "AUTO"
    SUGGEST = "SUGGEST"
    SHADOW = "SHADOW"


class ProviderType(str, Enum):
    DETERMINISTIC = "deterministic"
    OLLAMA = "ollama"
    DEEPSEEK_API = "deepseek_api"
    OPENCODE_CLI = "opencode_cli"
    GEMINI_API = "gemini_api"
    GEMINI_CLI = "gemini_cli"
    CLAUDE_CODE = "claude_code"
    OPENAI_CODEX = "openai_codex"


PROVIDER_TYPE_ALIASES: dict[str, ProviderType] = {
    "openai_gpt": ProviderType.OPENAI_CODEX,
    "openai": ProviderType.OPENAI_CODEX,
    "codex": ProviderType.OPENAI_CODEX,
    "claude": ProviderType.CLAUDE_CODE,
    "anthropic": ProviderType.CLAUDE_CODE,
    "deepseek": ProviderType.DEEPSEEK_API,
}


def normalize_provider_type(raw: str | ProviderType) -> ProviderType:
    if isinstance(raw, ProviderType):
        return raw
    key = str(raw or "").strip().lower()
    if key in PROVIDER_TYPE_ALIASES:
        return PROVIDER_TYPE_ALIASES[key]
    return ProviderType(key)


class UsageStatus(str, Enum):
    RESERVED = "RESERVED"
    COMMITTED = "COMMITTED"
    RELEASED = "RELEASED"


class StepStatus(str, Enum):
    PENDING = "PENDING"
    IN_PROGRESS = "IN_PROGRESS"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


class CircuitState(str, Enum):
    CLOSED = "CLOSED"
    OPEN = "OPEN"
    HALF_OPEN = "HALF_OPEN"


class PriorityLevel(IntEnum):
    HIGH = 1
    NORMAL = 2
    BATCH = 3


class ApprovalStatus(str, Enum):
    PENDING = "PENDING"
    APPROVED = "APPROVED"
    OVERRIDDEN = "OVERRIDDEN"
    REJECTED = "REJECTED"
