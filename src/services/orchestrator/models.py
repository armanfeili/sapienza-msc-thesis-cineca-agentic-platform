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

# ──────────────────────────────────────────────────────────────────────────────
# Data types
# ──────────────────────────────────────────────────────────────────────────────
ToolFunc = Callable[..., Awaitable[Mapping[str, Any]] | Mapping[str, Any]]


@dataclass(slots=True)
class Step:
    """A single orchestration step produced by a planner."""

    id: str
    action: str
    input: dict[str, Any] = field(default_factory=dict)
    meta: dict[str, Any] = field(default_factory=dict)
    started_at: str | None = None  # ISO timestamp when step execution started
    finished_at: str | None = None  # ISO timestamp when step execution finished
    latency_ms: int | None = None  # Execution time in milliseconds


@dataclass(slots=True)
class OrchestrationContext:
    """Mutable 'blackboard' context passed between steps."""

    goal: str
    user_id: str | None = None
    session_id: str | None = None
    tenant_id: str | None = None
    run_id: str | None = None
    principal: dict[str, Any] | None = None  # User identity and scopes for RBAC
    force_full_agentic: bool = False  # Disable trivial fast paths when true
    vars: dict[str, Any] = field(default_factory=dict)


@dataclass
class OrchestrationResult:
    goal: str
    manager: str | None = None  # manager LLM name that produced the plan (if any)
    steps: list[Step] = field(default_factory=list)
    outputs: list[dict[str, Any]] = field(default_factory=list)
    todos: list[dict[str, str]] = field(default_factory=list)  # Add todos field for agent TODO list
    errors: list[str] = field(default_factory=list)  # Fatal errors during execution
    warnings: list[str] = field(default_factory=list)  # Non-fatal warnings during execution
    metadata: dict[str, Any] = field(default_factory=dict)
    started_at: str = field(default_factory=lambda: utc_now().isoformat())
    finished_at: str | None = None
    overall_ms: int | None = None  # Total run time in ms (mirrors metrics["overall_ms"])
    error: str | None = None  # Primary error message (for backwards compatibility)
    # Metrics tracking
    llm_metrics: list[dict[str, Any]] = field(default_factory=list)  # Track LLM calls
    tool_metrics: list[dict[str, Any]] = field(default_factory=list)  # Track tool calls
    # Metrics rollups (computed fields)
    total_llm_calls: int = 0  # Total number of LLM calls
    llm_call_count: int = 0  # LLM call count for this orchestration run (set at end of run)
    llm_attempted_calls: int = 0  # Number of LLM calls attempted (including failures)
    llm_successful_calls: int = 0  # Number of LLM calls that succeeded
    tool_calls: int = 0  # Total number of tool calls
    tool_errors: int = 0  # Number of failed tool calls
    model_warmup_ms: int | None = None  # Back-compat: historical warmup metric (see first_llm_call_ms)
    first_llm_call_ms: int | None = None  # Latency of first LLM call in this run
    # Execution stage tracking (for timeout diagnostics)
    current_stage: str | None = None  # Current execution stage (planning, executing_step, waiting_for_llm, etc.)
    timeout_stage: str | None = None  # Stage where timeout occurred (if applicable)
    # Additional metrics dictionary for flexible data (timeout info, etc.)
    metrics: dict[str, Any] = field(default_factory=dict)  # Flexible metrics storage
    # Degraded/fallback flags for observability
    degraded: bool = False  # True if run succeeded but with degraded quality (e.g., LLM fallback)
    used_fallback: bool = False  # True if deterministic fallback was used instead of LLM

    def to_dict(self) -> dict[str, Any]:
        # Aggregate outputs into a single text output for display
        output_texts = []
        final_output_text = None
        for out in self.outputs:
            if isinstance(out, dict):
                # out structure: {"step_id": ..., "action": ..., "output": {<actual_result>}}
                actual_output = out.get("output")
                if isinstance(actual_output, dict):
                    # Extract text from the actual output dict
                    text = actual_output.get("text") or actual_output.get("result") or actual_output.get("response")
                    if text:
                        if out.get("step_id") == "final-output" or out.get("action") == "finalize":
                            final_output_text = str(text)
                        else:
                            output_texts.append(str(text))
                elif actual_output:
                    # If output is not a dict, convert it to string directly
                    output_texts.append(str(actual_output))

        aggregated_output = final_output_text or ("\n\n".join(output_texts) if output_texts else "")

        # Compute LLM call counts from metrics or use stored values
        total_llm_calls = len(self.llm_metrics) or self.total_llm_calls
        llm_call_count = self.llm_call_count or total_llm_calls
        llm_attempted = self.llm_attempted_calls if self.llm_attempted_calls is not None else total_llm_calls
        llm_successful = self.llm_successful_calls if self.llm_successful_calls is not None else total_llm_calls
        
        # Compute tool counts
        total_tool_calls = len(self.tool_metrics) or self.tool_calls
        tool_errors = self.tool_errors
        
        # Get overall_ms from dedicated field or metrics if available
        overall_ms = self.overall_ms
        if overall_ms is None and self.metrics:
            overall_ms = self.metrics.get("overall_ms")
        if overall_ms is None:
            overall_ms = 0
        
        result_dict = {
            "goal": self.goal,
            # Use dataclasses.asdict to support dataclasses with slots
            "steps": [asdict(s) for s in self.steps],
            "outputs": self.outputs,
            "todos": self.todos,  # Include todos in response
            "errors": self.errors,  # Include errors list in response
            "warnings": self.warnings,  # Include warnings in response
            "metadata": self.metadata,
            "output": aggregated_output,  # Add aggregated output
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "error": self.error,  # Primary error (for backwards compatibility)
            "manager": self.manager,
            # Degraded/fallback flags for observability
            "degraded": self.degraded or None,  # Only include if True
            "used_fallback": self.used_fallback or None,  # Only include if True
            
            # Section B.2: Comprehensive metrics dict for API
            "metrics": {
                "overall_ms": overall_ms,
                "llm": self.llm_metrics,
                "tools": self.tool_metrics,
                "model_warmup_ms": self.model_warmup_ms,
                "first_llm_call_ms": self.first_llm_call_ms,
                
                # Explicit counters (never None)
                "total_llm_calls": total_llm_calls,
                "llm_call_count": llm_call_count,
                "llm_attempted_calls": llm_attempted,
                "llm_successful_calls": llm_successful,
                
                "tool_calls": total_tool_calls,
                "tool_errors": tool_errors,
                
                # Timeout stage tracking
                "timeout_stage": self.timeout_stage or self.metrics.get("timeout_stage"),
                
                # Merge any additional metrics from flexible dict
                **({k: v for k, v in self.metrics.items() if k not in [
                    "overall_ms", "llm", "tools", "model_warmup_ms",
                    "total_llm_calls", "llm_call_count", "llm_attempted_calls",
                    "llm_successful_calls", "tool_calls", "tool_errors", "timeout_stage"
                ]} if self.metrics else {})
            }
        }
        
        return result_dict


@dataclass(slots=True)
class GraphResultItem:
    """A single result item from a graph query (primary or auxiliary)."""
    
    type: str  # "rows", "count", "schema", "plan", "types", "properties"
    data: Any  # The actual data (rows, count value, schema info, etc.)
    label: str | None = None  # Optional label for display (e.g., "Relationship types")
    query: str | None = None  # The Cypher query that produced this result


@dataclass(slots=True)
class GraphResultEnvelope:
    """
    Standard result envelope for graph query responses.
    
    Separates primary results (what the user asked for) from auxiliary results
    (supporting information gathered during query execution).
    
    This enables response builders to focus the natural language answer on
    the primary result while optionally mentioning auxiliary information.
    
    Example:
        For "How many :Blast nodes are there?":
        - primary: {"type": "count", "data": 12345}
        - aux: [] (no auxiliary results)
        
        For "What distinct relationship types exist from :Blast?":
        - primary: {"type": "types", "data": ["OUTPUT", "PRODUCED_BY", ...]}
        - aux: [{"type": "count", "data": 42, "label": "Total relationships checked"}]
    """
    
    primary: GraphResultItem | None = None
    aux: list[GraphResultItem] = field(default_factory=list)
    goal: str | None = None  # Original user goal
    cypher: str | None = None  # Main Cypher query executed
    
    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary for JSON serialization."""
        return {
            "primary": asdict(self.primary) if self.primary else None,
            "aux": [asdict(a) for a in self.aux],
            "goal": self.goal,
            "cypher": self.cypher,
        }
    
    @classmethod
    def from_count_query(cls, count: int, goal: str, cypher: str) -> "GraphResultEnvelope":
        """Create envelope for a count query result."""
        return cls(
            primary=GraphResultItem(type="count", data=count, query=cypher),
            goal=goal,
            cypher=cypher,
        )
    
    @classmethod
    def from_rows_query(cls, rows: list[Any], goal: str, cypher: str) -> "GraphResultEnvelope":
        """Create envelope for a rows query result."""
        return cls(
            primary=GraphResultItem(type="rows", data=rows, query=cypher),
            goal=goal,
            cypher=cypher,
        )
    
    @classmethod
    def from_types_query(cls, types: list[str], goal: str, cypher: str) -> "GraphResultEnvelope":
        """Create envelope for a relationship/label types query result."""
        return cls(
            primary=GraphResultItem(type="types", data=types, label="Types", query=cypher),
            goal=goal,
            cypher=cypher,
        )
    
    @classmethod
    def from_schema_query(cls, schema: dict[str, Any], goal: str, cypher: str) -> "GraphResultEnvelope":
        """Create envelope for a schema introspection result."""
        return cls(
            primary=GraphResultItem(type="schema", data=schema, query=cypher),
            goal=goal,
            cypher=cypher,
        )
    
    @classmethod
    def from_plan_query(cls, plan: Any, goal: str, cypher: str) -> "GraphResultEnvelope":
        """Create envelope for an EXPLAIN plan result."""
        return cls(
            primary=GraphResultItem(type="plan", data=plan, query=cypher),
            goal=goal,
            cypher=cypher,
        )
    
    def add_auxiliary(self, type: str, data: Any, label: str | None = None, query: str | None = None) -> None:
        """Add an auxiliary result to the envelope."""
        self.aux.append(GraphResultItem(type=type, data=data, label=label, query=query))


# ──────────────────────────────────────────────────────────────────────────────
# Utilities
