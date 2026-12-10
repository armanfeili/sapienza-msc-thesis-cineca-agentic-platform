"""Part of the modularized Orchestrator package (`src.services.orchestrator`)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
import os
import re
import threading
import time
import traceback
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping, MutableMapping
from dataclasses import asdict, dataclass, field
from typing import Any

import httpx
import structlog
from tenacity import RetryError, retry, retry_if_exception_type, stop_after_attempt, wait_exponential

from src.config_modules.compute import get_compute_config
from src.models.failure_types import FailureType, get_failure_message
from src.schemas.agents import TodoItem
from src.security.perm import infer_role_from_principal
from src.services import ServiceError, ServiceResult, utc_now

try:
    from src.services.intent_classifier import IntentClassification, IntentMode, classify_intent, is_simple_chat
except Exception:  # pragma: no cover
    classify_intent = None  # type: ignore[misc,assignment]
    is_simple_chat = None  # type: ignore[misc,assignment]
    IntentClassification = None  # type: ignore[misc,assignment]
    IntentMode = None  # type: ignore[misc,assignment]

try:
    from src.services.prompt_catalog import get_execution_hints, match_prompt_by_text
except Exception:  # pragma: no cover
    match_prompt_by_text = None  # type: ignore[misc,assignment]
    get_execution_hints = None  # type: ignore[misc,assignment]

try:
    from db.redis_cache.client import RedisCache
except Exception:  # pragma: no cover
    RedisCache = None  # type: ignore[misc,assignment]

try:
    from src.adapters.db_memgraph import MemgraphAdapter
except Exception:  # pragma: no cover
    MemgraphAdapter = None  # type: ignore[misc,assignment]

try:
    from src.adapters.llm import LLMClient
except Exception:  # pragma: no cover
    LLMClient = None  # type: ignore[misc,assignment]

try:
    from src.security.audit import AuditLogger
except Exception:  # pragma: no cover
    AuditLogger = None  # type: ignore[misc,assignment]

try:
    from src.config import settings
except Exception:  # pragma: no cover
    settings = None  # type: ignore[misc,assignment]

log = structlog.get_logger(__name__)

from src.services.orchestrator.models import (
    GraphResultEnvelope,
    GraphResultItem,
    OrchestrationContext,
    OrchestrationResult,
    Step,
    ToolFunc,
)

# ──────────────────────────────────────────────────────────────────────────────
async def _maybe_await(value: Any) -> Any:
    if asyncio.iscoroutine(value):
        return await value
    return value


async def _call_maybe_async(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    if asyncio.iscoroutinefunction(fn):
        return await fn(*args, **kwargs)
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, lambda: fn(*args, **kwargs))


def _safe_json(obj: Any) -> str:
    try:
        return json.dumps(obj, ensure_ascii=False, default=str)
    except Exception:
        return repr(obj)


def _preview(text: str | None, limit: int = 120) -> str:
    """Return a shortened, single-line preview for logging."""
    if not text:
        return ""
    t = str(text).replace("\n", " ").strip()
    return t if len(t) <= limit else t[: limit - 3] + "..."


def _enrich_principal(
    principal: dict[str, Any] | None,
    *,
    user_id: str | None,
    tenant_id: str | None,
) -> dict[str, Any]:
    """
    Ensure a principal payload is present and carries minimum scopes for MCP tools.

    - Injects id/sub/user/tenant if missing
    - Grants basic read scopes for admins (detected via permissions/roles)
    - Ensures scopes is a list
    """
    principal = dict(principal or {})

    pid = principal.get("id") or principal.get("sub") or user_id or "anonymous"
    principal["id"] = pid
    principal["sub"] = pid
    if user_id and not principal.get("user_id"):
        principal["user_id"] = user_id
    if tenant_id:
        principal.setdefault("tenant_id", tenant_id)

    scopes = principal.get("scopes") or []
    if isinstance(scopes, str):
        scopes = [scopes]
    scopes = list({str(s) for s in scopes})

    permissions = principal.get("permissions") or []
    roles = principal.get("roles") or []
    if isinstance(permissions, str):
        permissions = [permissions]
    if isinstance(roles, str):
        roles = [roles]

    # Default to enforcing RBAC unless explicitly disabled
    rbac_enforced = principal.get("rbac_enforced")
    if rbac_enforced is None:
        rbac_enforced = True
    principal["rbac_enforced"] = rbac_enforced

    inferred_role = infer_role_from_principal(principal)
    if inferred_role and inferred_role not in roles:
        roles.append(inferred_role)

    is_admin = "admin:all" in permissions or any(str(r).lower() == "admin" for r in roles)
    if not rbac_enforced:
        # Relaxed mode: treat as admin to avoid accidental denials in tests
        is_admin = True
    if is_admin:
        scopes = list(set(scopes + ["tools:read", "tools:basic"]))
        if "admin:all" not in permissions:
            permissions.append("admin:all")
    principal["scopes"] = scopes
    principal["permissions"] = permissions
    principal["roles"] = roles or ([inferred_role] if inferred_role else [])
    return principal


def _normalize_error_to_string(error: Any) -> str | None:
    """
    Normalize error field to string format for Pydantic validation.
    
    Handles:
    - None → None
    - str → str (unchanged)
    - dict → JSON string
    - other → str() conversion
    
    This ensures OrchestrationStepOutput.error field is always a string or None.
    """
    if error is None:
        return None
    if isinstance(error, str):
        return error
    if isinstance(error, dict):
        return _safe_json(error)
    return str(error)


# ──────────────────────────────────────────────────────────────────────────────
# Timeout Configuration
# ──────────────────────────────────────────────────────────────────────────────
# Get compute configuration for device-aware defaults
_compute_config = get_compute_config()

# Per-step timeout for LLM calls and tool execution (in seconds)
# Uses device-appropriate defaults from compute config
STEP_TIMEOUT_SECONDS = _compute_config.step_timeout_seconds
RUN_TIMEOUT_SECONDS = _compute_config.run_timeout_seconds
RUN_TIMEOUT_BUDGET_MS = RUN_TIMEOUT_SECONDS * 1000
try:
    LLM_SOFT_LATENCY_BUDGET_MS = int(
        os.getenv("LLM_SOFT_LATENCY_BUDGET_MS", str(STEP_TIMEOUT_SECONDS * 1000))
    )
except ValueError:
    LLM_SOFT_LATENCY_BUDGET_MS = STEP_TIMEOUT_SECONDS * 1000
# Latency buckets for metrics - scale with step timeout for meaningful bucket boundaries
# For CPU (1200s): buckets at 300s (5min) and 600s (10min)
# For GPU (30s): buckets at 7.5s and 15s
LLM_LATENCY_BUCKETS_MS = (STEP_TIMEOUT_SECONDS * 250, STEP_TIMEOUT_SECONDS * 500)

# Log configuration at module load for observability
log.info(
    "orchestrator.config.loaded",
    device=_compute_config.device,
    max_concurrent_calls=_compute_config.max_concurrent_llm_calls,
    run_timeout=RUN_TIMEOUT_SECONDS,
    step_timeout=STEP_TIMEOUT_SECONDS,
    model_name=_compute_config.execute_model_name or _compute_config.plan_model_name or "default",
)


def _apply_timeout_config_metrics(metrics: dict[str, Any] | None) -> None:
    """Ensure timeout configuration shows up in every metrics payload."""
    if metrics is None:
        return

    metrics.setdefault("configured_run_timeout_seconds", RUN_TIMEOUT_SECONDS)
    metrics.setdefault("configured_step_timeout_seconds", STEP_TIMEOUT_SECONDS)
    metrics.setdefault("run_timeout_budget_ms", RUN_TIMEOUT_BUDGET_MS)


