from __future__ import annotations

import re
from dataclasses import dataclass

# Padroes deterministicos de segredos/credenciais (< 1ms, zero dependencias externas)
_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("PEM_PRIVATE_KEY", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]+?-----END [A-Z0-9 ]*PRIVATE KEY-----")),
    ("NVIDIA_API_KEY", re.compile(r"\bnvapi-[A-Za-z0-9_-]{20,}\b")),
    ("OPENAI_OR_DEEPSEEK_KEY", re.compile(r"\bsk-(?:proj-|live-|test-)?[A-Za-z0-9_-]{20,}\b")),
    ("GROQ_API_KEY", re.compile(r"\bgsk_[A-Za-z0-9]{20,}\b")),
    ("GOOGLE_API_KEY", re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b")),
    ("GITHUB_TOKEN", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b|\bgithub_pat_[A-Za-z0-9_]{30,}\b")),
    ("AWS_ACCESS_KEY", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("JWT_TOKEN", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")),
    ("BEARER_CREDENTIAL", re.compile(r"(?i)(Authorization\s*[:=]\s*['\"]?Bearer\s+)([A-Za-z0-9._-]{16,})")),
    ("ENV_SECRET_ASSIGN", re.compile(r"(?im)^([A-Z0-9_]*(?:API_KEY|SECRET|PASSWORD|TOKEN|PRIVATE_KEY)[A-Z0-9_]*\s*=\s*['\"]?)([^\s'\"#]{12,})")),
)


@dataclass
class ScrubReport:
    scrubbed_text: str
    found_count: int
    secret_types: list[str]


def detect_secrets(text: str | None) -> list[str]:
    """Retorna os tipos de segredos detectados no texto em < 1ms."""
    if not text:
        return []
    found: list[str] = []
    for label, pat in _SECRET_PATTERNS:
        if pat.search(text):
            found.append(label)
    return found


def scrub_secrets(text: str | None) -> ScrubReport:
    """Mascara chaves de API, JWTs, PEMs e senhas .env antes de enviar para nuvem gratuita."""
    if not text:
        return ScrubReport(scrubbed_text=text or "", found_count=0, secret_types=[])

    result = text
    total = 0
    types_seen: list[str] = []

    for label, pat in _SECRET_PATTERNS:
        if label in ("BEARER_CREDENTIAL", "ENV_SECRET_ASSIGN"):
            def _repl_group(m: re.Match[str], lbl: str = label) -> str:
                nonlocal total
                total += 1
                if lbl not in types_seen:
                    types_seen.append(lbl)
                return f"{m.group(1)}<REDACTED_{lbl}_{total}>"

            result = pat.sub(_repl_group, result)
        else:
            def _repl_full(_m: re.Match[str], lbl: str = label) -> str:
                nonlocal total
                total += 1
                if lbl not in types_seen:
                    types_seen.append(lbl)
                return f"<REDACTED_{lbl}_{total}>"

            result = pat.sub(_repl_full, result)

    return ScrubReport(
        scrubbed_text=result,
        found_count=total,
        secret_types=types_seen,
    )
