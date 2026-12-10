"""
Modularized Orchestrator Package (`src.services.orchestrator`).

Decomposes the agent orchestration engine into focused, maintainable modules:
  - `models.py`         : Step, OrchestrationContext, OrchestrationResult, GraphResultEnvelope
  - `helpers.py`        : Async/JSON utilities, principal enrichment, timeout budgets
  - `llm_mixin.py`      : LLM provider routing, retries, latency metrics, registry
  - `modes_mixin.py`    : Intent routing & mode handlers (chat, graph, security, admin, dangerous, explain)
  - `planning_mixin.py` : TODO list planning, step execution, tool schema validation
  - `memgraph_mixin.py` : Memgraph NL-to-Cypher fast-path, query builders & response templates
  - `engine.py`         : Core `Orchestrator` coordinator & singleton lifecycle
"""

import threading

from src.services.orchestrator.engine import (
    Orchestrator,
    _ORCHESTRATOR_READY,
)
from src.services.orchestrator.helpers import (
    LLM_LATENCY_BUCKETS_MS,
    LLM_SOFT_LATENCY_BUDGET_MS,
    RUN_TIMEOUT_BUDGET_MS,
    RUN_TIMEOUT_SECONDS,
    STEP_TIMEOUT_SECONDS,
    _apply_timeout_config_metrics,
    _call_maybe_async,
    _enrich_principal,
    _maybe_await,
    _normalize_error_to_string,
    _preview,
    _safe_json,
)
from src.services.orchestrator.models import (
    GraphResultEnvelope,
    GraphResultItem,
    OrchestrationContext,
    OrchestrationResult,
    Step,
    ToolFunc,
)

_GLOBAL_ORCH: Orchestrator | None = None
_ORCHESTRATOR_LOCK = threading.Lock()


def get_orchestrator_instance() -> Orchestrator:
    """Return process-wide Orchestrator singleton, constructing via from_env() on first call."""
    global _GLOBAL_ORCH
    if _GLOBAL_ORCH is None:
        with _ORCHESTRATOR_LOCK:
            if _GLOBAL_ORCH is None:
                _GLOBAL_ORCH = Orchestrator.from_env()
    return _GLOBAL_ORCH


__all__ = [
    "GraphResultEnvelope",
    "GraphResultItem",
    "LLM_LATENCY_BUCKETS_MS",
    "LLM_SOFT_LATENCY_BUDGET_MS",
    "OrchestrationContext",
    "OrchestrationResult",
    "Orchestrator",
    "RUN_TIMEOUT_BUDGET_MS",
    "RUN_TIMEOUT_SECONDS",
    "STEP_TIMEOUT_SECONDS",
    "Step",
    "ToolFunc",
    "_GLOBAL_ORCH",
    "_ORCHESTRATOR_LOCK",
    "_ORCHESTRATOR_READY",
    "_apply_timeout_config_metrics",
    "_call_maybe_async",
    "_enrich_principal",
    "_maybe_await",
    "_normalize_error_to_string",
    "_preview",
    "_safe_json",
    "get_orchestrator_instance",
]
