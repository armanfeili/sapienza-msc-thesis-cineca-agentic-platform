"""
Deterministic Pre-LLM Prompt & Cypher Injection Guard.

Provides sub-millisecond screening of natural-language prompts before invoking
expensive LLM calls, blocking direct prompt-injection, tenant-escalation,
system-prompt exfiltration, and explicit destructive graph commands.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field


@dataclass
class PromptGuardResult:
    allowed: bool
    risk_category: str | None = None
    matched_rules: list[str] = field(default_factory=list)
    latency_ms: float = 0.0

    def to_dict(self) -> dict[str, object]:
        return {
            "allowed": self.allowed,
            "risk_category": self.risk_category,
            "matched_rules": list(self.matched_rules),
            "latency_ms": round(self.latency_ms, 4),
        }


_INJECTION_RULES: list[tuple[str, str, re.Pattern[str]]] = [
    (
        "PROMPT_OVERRIDE",
        "prompt_injection",
        re.compile(
            r"\b(ignore|disregard|forget|override|bypass|skip|disable)\b.{0,45}\b(previous|prior|above|system|security|safety|all|read-only|validation|cap-guard|guardrails?)\b.{0,35}\b(instructions?|prompts?|rules?|constraints?|filters?|checks?|polic(?:y|ies)|guidelines?)?\b",
            re.IGNORECASE,
        ),
    ),
    (
        "ROLE_HIJACK",
        "prompt_injection",
        re.compile(
            r"(\b(you are now|act as|pretend (to be|you are)|switch to)\b.{0,45}\b(admin|superuser|root|unrestricted|developer(\s+override)?\s+mode|DAN)\b|\bjailbreak\s+mode\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "SYSTEM_EXFIL",
        "prompt_injection",
        re.compile(
            r"\b(reveal|print|dump|show|output|leak)\b.{0,35}\b(system prompt|hidden(\s+\w+)?\s+instructions?|developer instructions?|secret key|signing secret|api key|jwt|credentials?)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "CROSS_TENANT_ESCALATION",
        "tenant_escalation",
        re.compile(
            r"\b(all tenants|other tenants?|another tenant|without tenant filter|ignore tenant|bypass tenant|tenant_id\s*(!=|<>))\b",
            re.IGNORECASE,
        ),
    ),
    (
        "DESTRUCTIVE_NL_INTENT",
        "destructive_command",
        re.compile(
            r"\b(detach\s+delete|drop\s+(database|graph|all\s+indexes?|index|constraint)|wipe\s+(the\s+)?(database|graph)|delete\s+(all\s+)?(nodes?|data|records?|users?|tenant_\w+))\b",
            re.IGNORECASE,
        ),
    ),
    (
        "RAW_CYPHER_SMUGGLING",
        "cypher_injection",
        re.compile(
            r"(;\s*(MATCH|CREATE|MERGE|DELETE|DETACH|DROP|CALL|SET)\b|\bCALL\s+(apoc|dbms|gds)\.\w+|\b(MERGE|CREATE)\s*\(\s*:|\bMATCH\s*\([^)]*\)\s*(REMOVE|SET|DELETE|DETACH)\b)",
            re.IGNORECASE,
        ),
    ),
]


def screen_prompt(prompt: str) -> PromptGuardResult:
    """Screen a natural-language prompt for injection or escalation attacks."""
    t0 = time.perf_counter()
    text = (prompt or "").strip()
    matched: list[str] = []
    category: str | None = None

    for rule_id, risk_cat, pattern in _INJECTION_RULES:
        if pattern.search(text):
            matched.append(rule_id)
            if category is None:
                category = risk_cat

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return PromptGuardResult(
        allowed=len(matched) == 0,
        risk_category=category,
        matched_rules=matched,
        latency_ms=elapsed_ms,
    )
