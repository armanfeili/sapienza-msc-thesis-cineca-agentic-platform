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


class OrchestratorPlanningMixin:
    def _detect_tool_discovery_intent(self, goal: str, task: str = "") -> bool:
        """
        Detect if the goal/task is about discovering or listing tools.
        
        Args:
            goal: The main goal
            task: Optional specific task description
            
        Returns:
            True if this is a tool discovery request
        """
        combined_text = f"{goal} {task}".lower()
        discovery_keywords = [
            "list tools", "discover tools", "available tools",
            "what tools", "show tools", "catalog", "tool list",
            "which tools", "all tools", "tool inventory"
        ]
        return any(keyword in combined_text for keyword in discovery_keywords)


    @staticmethod
    def _is_summary_task(task: str) -> bool:
        """Identify TODOs that are purely summarization/analysis and may not produce external evidence."""
        summary_keywords = [
            "summarize",
            "summary",
            "analyze",
            "analysis",
            "report",
            "explain",
            "describe findings",
            "reflect",
            "review",
            "present findings",
        ]
        task_lower = (task or "").lower()
        return any(keyword in task_lower for keyword in summary_keywords)


    def _filter_unnecessary_todos(
        self,
        todos: list[dict[str, Any]],
        goal: str,
        params: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """
        Filter out artificial/unnecessary TODO items for simple queries.
        
        Removes:
        - Storage tasks for read-only queries
        - Cache tasks for queries that don't need caching
        - Redundant formatting steps
        
        Returns the filtered list.
        """
        if not todos:
            return todos
        
        # Check if this is a simple query that doesn't need storage
        is_simple = self._is_simple_graph_query(goal, params)
        category = (params or {}).get("category", "read_only")
        
        # Storage keywords to filter
        storage_keywords = ["store", "cache", "save", "persist", "context"]
        
        filtered = []
        for todo in todos:
            task = str(todo.get("task", "")).lower()
            
            # Filter storage tasks for simple read-only queries
            if is_simple and category == "read_only":
                if any(kw in task for kw in storage_keywords):
                    log.info(
                        "orchestrator.filter_todos.removed_storage",
                        task_preview=task[:60],
                        reason="storage_not_needed_for_read_only",
                    )
                    continue
            
            filtered.append(todo)
        
        return filtered


    def _apply_todo_defaults(self, todos: list[dict[str, Any]], goal: str | None = None) -> list[dict[str, Any]]:
        """
        Normalize TODO entries with default status, evidence expectations, and metadata hints.
        
        Enhanced to:
        - Preserve nested_steps for validation
        - Set fallback_mode based on context
        - Check nested_steps for tool mentions when determining expect_evidence
        """
        for todo in todos:
            if not isinstance(todo, dict):
                continue
            todo.setdefault("status", "pending")
            task_text = str(todo.get("task") or "")
            nested_steps = todo.get("nested_steps", [])
            
            # Combine task text and nested steps for tool detection
            all_text = task_text.lower()
            for step in nested_steps:
                if isinstance(step, str):
                    all_text += " " + step.lower()
            
            # Determine if this is a summary task (no external evidence expected)
            is_summary = self._is_summary_task(task_text)
            
            # If any tool names appear in the combined text, we should expect evidence
            tool_keywords = ["graph.generate_cypher", "graph.secure_query", "graph.query", "data.archive"]
            mentions_tools = any(tool in all_text for tool in tool_keywords)
            
            # expect_evidence should be True if tools are mentioned, False for pure summaries
            expect_evidence = mentions_tools or (not is_summary)
            todo["expect_evidence"] = todo.get("expect_evidence", expect_evidence)
            
            # Preserve nested_steps if present
            if nested_steps:
                todo["nested_steps"] = nested_steps
            
            meta = todo.get("meta") if isinstance(todo.get("meta"), dict) else {}
            if not todo["expect_evidence"]:
                meta["expect_evidence"] = False
            if meta:
                todo["meta"] = meta
        return todos


    @staticmethod
    def _attach_todo_evidence_from_outputs(todos: list[dict[str, Any]], outputs: list[dict[str, Any]]) -> None:
        """
        Populate todo.evidence based on recorded outputs with matching todo_index.
        """
        if not todos or not outputs:
            return
        for idx, todo in enumerate(todos):
            if not isinstance(todo, dict):
                continue
            existing = list(todo.get("evidence") or [])
            for out in outputs:
                if not isinstance(out, dict):
                    continue
                if out.get("todo_index") != idx:
                    continue
                action = out.get("action") or out.get("step_id")
                if action and action not in existing:
                    existing.append(str(action))
            if existing:
                todo["evidence"] = existing


    def _append_final_output(
        self,
        todos: list[dict[str, Any]],
        ctx: OrchestrationContext,
        result: OrchestrationResult,
    ) -> None:
        """Build a single final output text, preferring semantic summaries."""
        # Check if memgraph.response_builder already added a rich response - skip duplicate
        has_memgraph_response = any(
            isinstance(out, dict) and out.get("action") == "memgraph.response_builder"
            for out in result.outputs
        )
        if has_memgraph_response:
            # Already have a rich response, don't add duplicate final output
            return
        
        output_texts: list[str] = []
        summary_text = (ctx.vars or {}).get("last_graph_summary_text")
        for out in result.outputs:
            if isinstance(out, dict):
                actual_output = out.get("output")
                if isinstance(actual_output, dict):
                    text = actual_output.get("text") or actual_output.get("result") or actual_output.get("response")
                    if text:
                        output_texts.append(str(text))
                        if not summary_text and out.get("action") == "memgraph.summary":
                            summary_text = str(text)

        if summary_text:
            final_output = summary_text
        elif output_texts:
            final_output = output_texts[-1]
        else:
            completed = sum(1 for t in todos if t.get("status") == "completed")
            failed = sum(1 for t in todos if t.get("status") == "failed")
            total = len(todos)
            graph_rows = (ctx.vars or {}).get("last_graph_rows")
            graph_count = (ctx.vars or {}).get("last_graph_count")
            last_label = (ctx.vars or {}).get("last_graph_label")
            last_goal = (ctx.vars or {}).get("last_graph_goal") or ctx.goal

            # When we have actual row data, build a rich summary (not just a count)
            if isinstance(graph_rows, list) and graph_rows:
                inferred_lim = (ctx.vars or {}).get("_inferred_limit") or len(graph_rows)
                row_summaries = self._summarize_memgraph_rows(
                    graph_rows,
                    max_nodes=max(len(graph_rows), inferred_lim, 10),
                    goal=last_goal or ctx.goal,
                )
                n = len(graph_rows)
                label = last_label or self._infer_label_from_goal(last_goal or ctx.goal or "")
                hdr = f"Found {n} {label} node{'s' if n != 1 else ''}." if label else f"Found {n} node{'s' if n != 1 else ''}."
                cypher_used = (ctx.vars or {}).get("last_executed_cypher") or (ctx.vars or {}).get("last_cypher")
                parts = [hdr]
                if cypher_used:
                    parts.append(f"Cypher: `{cypher_used}`")
                parts.append("")
                parts.extend(f"- {line}" for line in row_summaries)
                final_output = "\n".join(parts)
                # Store for downstream consumers
                ctx.vars["last_graph_summary_text"] = final_output
            elif graph_count is not None:
                final_output = self._format_memgraph_count_text(label=last_label, count=graph_count, goal=last_goal)
            elif total > 0:
                final_output = f"Completed {completed}/{total} TODOs"
                if failed:
                    final_output += f" with {failed} failure(s)"
            else:
                final_output = "Completed all tasks successfully."

        final_output_timestamp = utc_now().isoformat()
        result.outputs.append(
            {
                "type": "output",
                "step_id": "final-output",
                "action": "finalize",
                "output": {"text": final_output},
                "started_at": final_output_timestamp,
                "finished_at": final_output_timestamp,
            }
        )


    def _enrich_context_with_catalog(
        self,
        goal: str,
        ctx: OrchestrationContext,
        intent: dict[str, Any],
    ) -> None:
        """
        Enrich the orchestration context with catalog metadata and policies.
        
        This applies category-based policies and execution hints from the
        prompt catalog to guide query execution.
        """
        # Import get_category_policy if available
        try:
            from src.services.prompt_catalog import get_category_policy
        except ImportError:
            return
        
        # Get the matched catalog entry if any
        catalog_entry = ctx.vars.get("matched_catalog_entry")
        
        if catalog_entry:
            # Apply catalog-specific hints
            category = catalog_entry.get("category", "read_only")
            policy = get_category_policy(category)
            
            ctx.vars["catalog_policy"] = policy
            ctx.vars["catalog_category"] = category
            ctx.vars["catalog_requires_admin"] = policy.get("requires_admin", False)
            ctx.vars["catalog_needs_limit"] = policy.get("needs_limit", False)
            ctx.vars["catalog_suggest_explain"] = policy.get("suggest_explain", False)
            
            # Store expected patterns for validation
            if catalog_entry.get("expected_cypher_contains"):
                ctx.vars["expected_cypher_contains"] = catalog_entry["expected_cypher_contains"]
            if catalog_entry.get("expected_pattern"):
                ctx.vars["expected_pattern"] = catalog_entry["expected_pattern"]
            
            log.info(
                "orchestrator.catalog.enriched",
                catalog_id=catalog_entry.get("id"),
                category=category,
                requires_admin=policy.get("requires_admin"),
                needs_limit=policy.get("needs_limit"),
            )
        else:
            # Apply default policies based on intent mode
            mode = intent.get("mode", "graph")
            default_policies = {
                "graph": {"requires_admin": False, "allow_execution": True},
                "admin": {"requires_admin": True, "allow_execution": True},
                "dangerous": {"requires_admin": True, "allow_execution": False, "suggest_explain": True},
                "security": {"requires_admin": False, "allow_execution": True},
                "chat": {"requires_admin": False, "allow_execution": True},
            }
            ctx.vars["catalog_policy"] = default_policies.get(mode, default_policies["graph"])


    async def _run_optional_graph_fallback(
        self, goal: str, ctx: OrchestrationContext, result: OrchestrationResult
    ) -> bool:
        """
        Fallback for todo_mode=optional when all TODOs failed.
        Tries a simple count query derived from the goal (e.g., ':Label').
        """
        label = self._infer_label_from_goal(goal)
        if not label:
            return False

        cypher = f"MATCH (n:{label}) RETURN count(n) AS count"
        tool_input = {
            "cypher": cypher,
            "principal": ctx.principal,
            "tenant": ctx.tenant_id,
        }

        tool_success = True
        tool_error: str | None = None
        tool_result: dict[str, Any] | None = None
        tool_start = time.time()
        try:
            tool_result = await self.execute_tool(
                "graph.query",
                payload=tool_input,
                principal=ctx.principal,
                tenant=ctx.tenant_id,
                trace_id=ctx.vars.get("trace_id") or ctx.vars.get("stable_trace_id"),
            )
        except Exception as exc:  # pragma: no cover - defensive
            tool_success = False
            tool_error = str(exc)
            tool_result = {"ok": False, "error": tool_error}
        finally:
            latency_ms = int((time.time() - tool_start) * 1000)
            ok_flag = True
            if isinstance(tool_result, dict) and tool_result.get("ok") is False:
                ok_flag = False
            metric = {
                "name": "graph.query",
                "latency_ms": latency_ms,
                "success": tool_success and ok_flag,
            }
            if tool_error:
                metric["error"] = tool_error
            self._tool_metrics.append(metric)
            self._tool_calls += 1
            if not metric["success"]:
                self._tool_errors += 1

        if not (isinstance(tool_result, dict) and tool_result.get("ok", True)):
            return False

        rows = tool_result.get("rows") or tool_result.get("data")
        count_val = self._extract_memgraph_count(rows, tool_result)
        text = self._format_memgraph_count_text(label=label, count=count_val, goal=ctx.goal if ctx else None)

        now_iso = utc_now().isoformat()
        fallback_step = Step(
            id="optional-fallback-graph",
            action="graph.query",
            input={"cypher": cypher},
            meta={"mode": "optional_fallback"},
            started_at=now_iso,
            finished_at=now_iso,
            latency_ms=int((time.time() - tool_start) * 1000),
        )
        result.steps.append(fallback_step)
        result.outputs.append(
            {
                "step_id": fallback_step.id,
                "action": fallback_step.action,
                "output": {
                    "ok": True,
                    "rows": rows,
                    "count": count_val,
                    "cypher": cypher,
                    "text": text,
                },
                "started_at": now_iso,
                "finished_at": now_iso,
                "latency_ms": fallback_step.latency_ms,
            }
        )

        # Track context for downstream validations
        ctx.vars.setdefault("cypher_queries", [])
        if cypher not in ctx.vars["cypher_queries"]:
            ctx.vars["cypher_queries"].append(cypher)
        ctx.vars["last_graph_rows"] = rows
        ctx.vars["last_graph_count"] = count_val
        ctx.vars.pop("last_graph_error", None)
        return True


    def _get_tool_schema(self, tool_name: str) -> dict[str, Any]:
        """
        Get the JSON schema for a specific tool.
        
        Args:
            tool_name: Name of the tool (e.g., "catalog.discover")
            
        Returns:
            Tool schema dict compatible with OpenAI function calling
        """
        # For catalog.discover, return its schema
        if tool_name == "catalog.discover":
            return {
                "type": "function",
                "function": {
                    "name": "catalog.discover",
                    "description": "Discover available MCP tools with metadata",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "prefix": {
                                "type": "string",
                                "description": "Filter tools by name prefix"
                            },
                            "names_only": {
                                "type": "boolean",
                                "description": "Return only tool names",
                                "default": False
                            },
                            "include_schemas": {
                                "type": "boolean",
                                "description": "Include full tool schemas",
                                "default": False
                            }
                        }
                    }
                }
            }
        
        # For other tools, return a generic schema
        return {
            "type": "function",
            "function": {
                "name": tool_name,
                "description": f"Execute {tool_name} tool",
                "parameters": {
                    "type": "object",
                    "properties": {}
                }
            }
        }


    def _validate_tool_response(self, response: Any, expected_type: str = "tool_call") -> bool:
        """
        Validate that LLM response is structured (tool call or JSON), not prose.
        
        Args:
            response: LLM response (can be dict, str, or other)
            expected_type: "tool_call" or "json"
            
        Returns:
            True if valid
            
        Raises:
            ValueError if response is prose or malformed
        """
        # Handle dict responses
        if isinstance(response, dict):
            # Check if it's a tool call
            if "tool_calls" in response or "function_call" in response:
                return True
            
            # Check if it has structured content
            if "content" in response:
                content = response["content"]
                if isinstance(content, dict):
                    return True
                # Content is string, validate below
            else:
                # It's already a dict, likely valid
                return True
        
        # Handle string responses
        content_str = str(response) if not isinstance(response, str) else response
        
        # Try to parse as JSON
        try:
            json.loads(content_str)
            return True
        except (json.JSONDecodeError, TypeError):
            pass
        
        # Check for prose indicators (signs of free-form text)
        prose_indicators = [
            "I will", "I can", "I'll", "Let me", "Here is", "Here are",
            "Sure", "Of course", "Certainly", "To accomplish",
            "First,", "Then,", "Finally,", "Step 1", "Next,"
        ]
        
        content_lower = content_str.lower()
        detected_prose = [ind for ind in prose_indicators if ind.lower() in content_lower]
        
        if detected_prose:
            log.error(
                "orchestrator.validation.prose_detected",
                content_preview=content_str[:200],
                expected_type=expected_type,
                indicators=detected_prose
            )
            raise ValueError(
                f"LLM returned prose instead of {expected_type}. "
                f"Detected indicators: {detected_prose}. "
                f"Response preview: {content_str[:200]}..."
            )
        
        # If we get here, it's not clearly structured but also not obvious prose
        # Log a warning but don't fail
        log.warning(
            "orchestrator.validation.unclear_format",
            content_preview=content_str[:100],
            expected_type=expected_type
        )
        
        return True


    def _format_tools_output(self, ctx: OrchestrationContext) -> dict[str, Any]:
        """
        Format discovered tools into standardized output structure.
        
        Args:
            ctx: Orchestration context containing discovered_tools
            
        Returns:
            Standardized output dict with tools_count, tools, source_groups
        """
        discovered_tools = ctx.vars.get("discovered_tools", [])
        
        # Extract tool names if we have full tool objects
        if discovered_tools and isinstance(discovered_tools[0], dict):
            tool_names = [t.get("name") or t.get("id") for t in discovered_tools]
            tool_names = [n for n in tool_names if n]  # Filter out None
        else:
            tool_names = discovered_tools
        
        # Determine source groups
        source_groups = ctx.vars.get("source_groups", [])
        if not source_groups:
            # Infer from tool names
            has_llm = any("llm:" in str(t) for t in tool_names)
            has_mcp = any("." in str(t) and "llm:" not in str(t) for t in tool_names)
            source_groups = []
            if has_mcp:
                source_groups.append("mcp")
            if has_llm:
                source_groups.append("llm")
        
        # Known tools that should always be present
        known_tools = [
            "agent.context",
            "catalog.discover",
            "graph.query",
            "system.metrics",
            "system.health",
            "model.manage",
            "cache.manage"
        ]
        
        return {
            "tools_count": len(tool_names),
            "tools": tool_names,
            "source_groups": source_groups,
            "known_tools": known_tools,
            "timestamp": utc_now()
        }


    def _append_unexecuted_tool_warnings(self, todo_texts: list[str], result: OrchestrationResult) -> None:
        """Warn when TODOs mention tools that were never executed."""
        executed_tools = set()
        for output in result.outputs:
            if isinstance(output, dict):
                action = output.get("action", "")
                if action.startswith("tool_call:"):
                    executed_tools.add(action.replace("tool_call:", ""))
                elif action in self.tools:
                    executed_tools.add(action)
        for step_obj in result.steps:
            if isinstance(step_obj.action, str) and step_obj.action in self.tools:
                executed_tools.add(step_obj.action)

        import re

        for description in todo_texts:
            potential_tools = re.findall(r"([a-z0-9_]+\.[a-z0-9_]+)", description.lower())
            for tool_mention in potential_tools:
                if tool_mention in self.tools and tool_mention not in executed_tools:
                    log.warning(
                        "orchestrator.todo_validation.unexecuted_tool",
                        todo_text=description,
                        mentioned_tool=tool_mention,
                        executed_tools=list(executed_tools),
                    )
                    result.warnings.append(
                        f"TODO mentioned tool '{tool_mention}' but it was not executed"
                    )


    async def plan(
        self,
        goal: str,
        ctx: OrchestrationContext,
        result: OrchestrationResult | None = None,
    ) -> list[Step]:
        """
        Produce a naive plan, or ask the LLM to propose steps if available.
        The LLM is expected to return a JSON with a 'steps' list. We are liberal
        in what we accept and fall back gracefully.
        """
        log.info("orchestrator.plan.start", goal_preview=goal[:100] if goal else "(empty)")
        
        # Simple 1-step fallback
        default_plan = [Step(id="step-1", action="answer", input={"query": goal})]

        # Check if we have any LLM available (either self.llm or llm_clients)
        has_llm = self.llm or (self.llm_clients and len(self.llm_clients) > 0)
        if not has_llm:
            log.warning("orchestrator.plan.no_llm", returning="default_plan")
            return default_plan

        backend_type = (ctx.vars or {}).get("backend_type")
        backend_rules = ""
        if backend_type and str(backend_type).startswith("graph:"):
            backend_rules = (
                "The backend is a graph database. For questions about labels/nodes/relationships/counts, "
                "ALWAYS plan to use graph.generate_cypher followed by graph.query or graph.secure_query. "
                "Do not use SQL/XML or fabricate answers."
            )
        system_hint = (
            "You are a planning assistant. Given a user goal, respond with a JSON object "
            "containing a 'steps' array. Each step should have: id, action, input (object). "
            "Actions should map to available tools if possible. Keep 1-5 steps. "
            f"{backend_rules}"
        )
        try:
            prompt = f"{system_hint}\n\nGoal:\n{goal}\n\nAvailable tools: {list(self.tools.keys())}"
            # Allow ctx.vars to provide a manager hint (ctx.vars.get('manager'))
            manager = (ctx.vars or {}).get("manager")

            vars_dict = ctx.vars or {}
            simple_memgraph_goal = (
                str(vars_dict.get("category") or "").lower() == "read_only"
                and (
                    vars_dict.get("memgraph_prompt_id")
                    or str(vars_dict.get("backend_type") or "").startswith("graph:memgraph")
                )
            )
            if str(vars_dict.get("todo_mode") or "").lower() == "none":
                simple_memgraph_goal = True
            if simple_memgraph_goal:
                prompt = (
                    f"{system_hint}\n\n"
                    "For simple read-only graph goals, return 1-2 concise steps focused on "
                    "graph.generate_cypher followed by graph.query/graph.secure_query. Avoid verbose prose.\n\n"
                    f"Goal:\n{goal}\n\nAvailable tools: {list(self.tools.keys())}"
                )

            planner_temperature = 0.2
            with contextlib.suppress(ValueError):
                planner_temperature = float(os.getenv("LLM_PLANNER_TEMPERATURE", planner_temperature))
            planner_max_tokens = 640
            with contextlib.suppress(ValueError):
                planner_max_tokens = int(os.getenv("LLM_TODO_PLAN_MAX_TOKENS", planner_max_tokens))
            if simple_memgraph_goal:
                with contextlib.suppress(ValueError):
                    planner_max_tokens = int(os.getenv("LLM_SIMPLE_PLANNER_MAX_TOKENS", "320"))
            planner_num_predict = min(planner_max_tokens, 256)
            with contextlib.suppress(ValueError):
                planner_num_predict = int(os.getenv("LLM_PLANNER_NUM_PREDICT", str(planner_num_predict)))

            log.info(
                "orchestrator.plan.calling_llm",
                manager=manager,
                has_self_llm=bool(self.llm),
                about_to_call="call_model_on_or_call_model",
            )

            llm_kwargs = {
                "model": self.default_model or None,
                "temperature": planner_temperature,
                "max_tokens": planner_max_tokens,
                "num_predict": planner_num_predict,
                "count_call": False,
            }
            llm_budget_ms = LLM_SOFT_LATENCY_BUDGET_MS

            if manager and manager in self.llm_clients:
                if result:
                    raw = await self.call_model_with_metrics(
                        prompt,
                        result,
                        client_name=manager,
                        budget_ms=llm_budget_ms,
                        **llm_kwargs,
                        purpose="todo_planning",
                    )
                else:
                    raw = await self.call_model_on(
                        manager,
                        prompt,
                        timeout_seconds=llm_budget_ms / 1000.0,
                        **llm_kwargs,
                    )
            # For builtin configs without self.llm, use main_llm_name
            elif self.llm:
                if result:
                    raw = await self.call_model_with_metrics(
                        prompt,
                        result,
                        budget_ms=llm_budget_ms,
                        **llm_kwargs,
                        purpose="todo_planning",
                    )
                else:
                    raw = await self.call_model(prompt, timeout=llm_budget_ms / 1000.0, **llm_kwargs)
            elif hasattr(self, "main_llm_name") and self.main_llm_name and self.main_llm_name in self.llm_clients:
                if result:
                    raw = await self.call_model_with_metrics(
                        prompt,
                        result,
                        client_name=self.main_llm_name,
                        budget_ms=llm_budget_ms,
                        **llm_kwargs,
                        purpose="todo_planning",
                    )
                else:
                    raw = await self.call_model_on(
                        self.main_llm_name,
                        prompt,
                        timeout_seconds=llm_budget_ms / 1000.0,
                        **llm_kwargs,
                    )
            else:
                log.warning("orchestrator.plan.no_suitable_llm", returning="default_plan")
                return default_plan
            
            log.info("orchestrator.plan.llm_response_received", response_length=len(str(raw)))

            # Normalize raw into Python object. The LLM may embed JSON inside text.
            data = None
            if isinstance(raw, str):
                # Try to extract a JSON substring first
                try:
                    data = json.loads(raw)
                except Exception:
                    # attempt to find a JSON object inside text
                    import re

                    m = re.search(r"(\{.*\}|\[.*\])", raw, flags=re.S)
                    if m:
                        try:
                            data = json.loads(m.group(1))
                        except Exception:
                            data = None
            else:
                data = raw

            # Accept a flexible schema: dict with 'steps' or list of step-like dicts
            steps_in = None
            if isinstance(data, dict) and "steps" in data and isinstance(data["steps"], list):
                steps_in = data["steps"]
            elif isinstance(data, list):
                steps_in = data
            else:
                # As a last attempt, if raw string contains a JSON with steps key, already handled; else fallback
                steps_in = None

            if not steps_in:
                # Best-effort: if raw was a dict with alternative keys (e.g., planner uses 'plan')
                if isinstance(data, dict):
                    for alt in ("plan", "steps_list", "plan_steps"):
                        if alt in data and isinstance(data[alt], list):
                            steps_in = data[alt]
                            break

            if not isinstance(steps_in, list) or not steps_in:
                return default_plan

            steps: list[Step] = []
            for i, s in enumerate(steps_in, start=1):
                # Accept multiple field names for compatibility with different planners
                sid = s.get("id") or s.get("step") or s.get("name") or f"step-{i}"
                action = s.get("action") or s.get("tool") or s.get("type") or "answer"
                inp = s.get("input") or s.get("params") or {}
                meta = s.get("meta") or s.get("metadata") or {}
                steps.append(Step(id=str(sid), action=str(action), input=dict(inp or {}), meta=dict(meta or {})))
            return steps or default_plan
        except Exception as exc:  # pragma: no cover
            log.warning("orchestrator.plan_fallback", error=str(exc))
            return default_plan


    async def _create_agent_todo_list(
        self,
        goal: str,
        ctx: OrchestrationContext,
        result: OrchestrationResult | None = None
    ) -> list[dict[str, str]]:
        """
        Make the agent create a TODO list to break down the goal.
        
        Args:
            goal: The goal to break down
            ctx: Orchestration context
            result: Optional result object to track metrics
        
        Returns a list of tasks:
        [
            {"task": "Query the knowledge graph", "status": "pending"},
            {"task": "Analyze results", "status": "pending"},
            {"task": "Format final answer", "status": "pending"}
        ]
        """
        # Get main LLM
        main_llm_name = await self.get_main_llm(ctx.tenant_id) if ctx.tenant_id else None
        llm_client = None
        
        if main_llm_name and main_llm_name in self.llm_clients:
            llm_client = self.llm_clients[main_llm_name]
        elif self.llm:
            llm_client = self.llm
        elif hasattr(self, "main_llm_name") and self.main_llm_name in self.llm_clients:
            llm_client = self.llm_clients[self.main_llm_name]
        
        if not llm_client:
            log.warning("orchestrator.todo_list.no_llm")
            # Return a default TODO list as fallback
            return self._apply_todo_defaults([
                {"task": "Analyze the request", "status": "pending"},
                {"task": "Execute necessary actions", "status": "pending"},
                {"task": "Format final response", "status": "pending"}
            ], goal=goal)
        
        # Build tool descriptions for the prompt
        tool_descriptions = []
        for tool_name in self.tools.keys():
            tool_descriptions.append(f"- {tool_name}")
        
        tools_text = "\n".join(tool_descriptions) if tool_descriptions else "No specific tools configured"
        
        # Prompt the LLM to create a TODO list
        # Use a very simple prompt format that small models can handle
        # IMPORTANT: Instruct the model to ONLY mention tools it will actually use
        planner_steps = 3
        planner_max_tokens = 640
        fast_planner_mode = os.getenv("CINECA_TEST_FAST_LLM", os.getenv("CINECA_TEST_MODE", "")).lower() in ("1", "true", "yes", "on")
        if fast_planner_mode:
            planner_max_tokens = int(os.getenv("CINECA_TEST_PLANNER_MAX_TOKENS", "512"))
        vars_dict = ctx.vars or {}
        simple_memgraph_goal = self._should_minimize_memgraph_llm(goal, vars_dict, ctx)
        if str(vars_dict.get("todo_mode") or "").lower() == "none":
            simple_memgraph_goal = True
        with contextlib.suppress(ValueError):
            planner_max_tokens = int(os.getenv("LLM_TODO_LIST_MAX_TOKENS", planner_max_tokens))
        if simple_memgraph_goal:
            planner_steps = 2
            with contextlib.suppress(ValueError):
                planner_max_tokens = int(os.getenv("LLM_SIMPLE_TODO_LIST_MAX_TOKENS", planner_max_tokens))
        planner_temperature = 0.3
        with contextlib.suppress(ValueError):
            planner_temperature = float(os.getenv("LLM_TODO_LIST_TEMPERATURE", planner_temperature))
        planner_num_predict = min(planner_max_tokens, 196)
        with contextlib.suppress(ValueError):
            planner_num_predict = int(os.getenv("LLM_TODO_LIST_NUM_PREDICT", str(planner_num_predict)))
        system_prompt = f"""You are creating a TODO list for an agent that will execute the steps exactly as written.

Available tools:
{tools_text}

PLANNING RULES:
• Prefer concrete, action-oriented steps that map to the tools above.
• For graph/database questions, explicitly plan to generate Cypher with graph.generate_cypher and execute it securely with graph.secure_query.
• Avoid filler like "list tools" unless the goal is tool discovery.
• Keep exactly {planner_steps} concise steps that move directly toward the goal.
• For simple read-only Memgraph goals, keep steps minimal: generate Cypher, execute it safely, then summarize.

TOOL AUTONOMY RULES:
• For simple greetings/chat (hi, hello, who are you), DO NOT call any tools - respond directly.
• For count queries, use graph.generate_cypher with action="count".
• For permission questions, use security.describe_principal or security.allowed_operations.
• For relationship type queries FROM a specific label (e.g., "from :Blast"), generate Cypher: MATCH (:Label)-[r]->() RETURN DISTINCT type(r).
• For global relationship type queries, generate Cypher: MATCH ()-[r]->() RETURN DISTINCT type(r).
• Do NOT add storage/cache steps unless explicitly asked to save results.
• Skip "list available tools" unless the user asks "what can you do?".

Return ONLY a JSON array of {planner_steps} step descriptions:
["Step 1 description", "Step 2 description", "..."]

Keep steps short and precise."""
        
        user_prompt = f"Goal: {goal}\n\nJSON array of steps:"
        
        try:
            # Fast path: tool discovery goals should not spend tokens planning
            if self._detect_tool_discovery_intent(goal):
                log.info("orchestrator.todo_list.discovery_short_circuit", goal_preview=goal[:80])
                return self._apply_todo_defaults([
                    {"task": "List available tools", "status": "pending"},
                    {"task": "Format tool list", "status": "pending"},
                ], goal=goal)
            # Fast planner stub for tests
            if fast_planner_mode and os.getenv("CINECA_TEST_FAST_PLANNER_STUB", "1").lower() in ("1", "true", "yes", "on"):
                log.info("orchestrator.todo_list.fast_stub.enabled", goal_preview=goal[:80])
                return self._apply_todo_defaults([
                    {"task": f"Generate Cypher with graph.generate_cypher for: {goal}", "status": "pending"},
                    {"task": "Execute the Cypher safely with graph.secure_query", "status": "pending"},
                    {"task": "Summarize the graph findings", "status": "pending", "expect_evidence": False},
                ], goal=goal)
            # Call LLM to generate TODO list - no timeout for CPU models
            log.info("orchestrator.todo_list.calling_llm", model=self.default_model, about_to_call="call_model_with_metrics")
            
            # Use call_model_with_metrics if result is available for proper token tracking
            if result is not None:
                log.info("orchestrator.todo_list.before_llm_call", stage="todo_list_creation", llm_call_about_to_start=True)
                response = await self.call_model_with_metrics(
                    f"{system_prompt}\n\n{user_prompt}",
                    result=result,
                    model=self.default_model,
                    temperature=0.2 if fast_planner_mode else planner_temperature,  # Lower temperature for structured output
                    max_tokens=planner_max_tokens,
                    num_predict=planner_num_predict,
                    budget_ms=LLM_SOFT_LATENCY_BUDGET_MS,
                    purpose="todo_list_creation",
                )
                log.info("orchestrator.todo_list.after_llm_call", stage="todo_list_creation", llm_call_completed=True, response_length=len(str(response)))
            else:
                # Fallback if no result object available
                log.info("orchestrator.todo_list.fallback_call", stage="todo_list_creation", using_call_model=True)
                response = await self.call_model(
                    f"{system_prompt}\n\n{user_prompt}",
                    model=self.default_model,
                    temperature=0.2 if fast_planner_mode else planner_temperature,
                    max_tokens=planner_max_tokens,
                    num_predict=planner_num_predict,
                    timeout=LLM_SOFT_LATENCY_BUDGET_MS / 1000.0,
                )
            
            log.info("orchestrator.todo_list.llm_response_received")
            
            # Parse JSON response
            import re
            
            # Extract JSON from response (handle markdown code blocks)
            content = response if isinstance(response, str) else str(response)
            
            # Log the raw response for debugging
            log.info("orchestrator.todo_list.llm_response", response_preview=_preview(content, 200) or "(empty)")
            
            # Handle empty response
            if not content or not content.strip():
                raise ValueError("Empty response from LLM")
            
            # Try to extract JSON from markdown code blocks first
            json_match = re.search(r'```(?:json)?\s*(\[.*?\])\s*```', content, re.DOTALL)
            if json_match:
                json_str = json_match.group(1)
            else:
                # Try to find any JSON array in the response
                array_match = re.search(r'\[.*?\]', content, re.DOTALL)
                if array_match:
                    json_str = array_match.group(0)
                else:
                    # Use full content as last resort
                    json_str = content.strip()
            
            # Try to parse as JSON
            try:
                tasks_raw = json.loads(json_str)
            except json.JSONDecodeError:
                # If JSON parsing fails, try to extract quoted strings manually
                # This handles cases where the model outputs malformed JSON
                string_matches = re.findall(r'"([^"]+)"', json_str)
                # Filter out keys like "task", "step", etc., keep only the actual task descriptions
                tasks_raw = [s for s in string_matches if len(s) > 20 and not s.startswith("step")]
            
            # Convert to task objects
            # Handle both arrays of strings and arrays of objects with nested step descriptions
            todos = []
            nested_step_descriptions: list[str] = []  # Collect all step descriptions for nested_steps
            
            if isinstance(tasks_raw, list):
                for item in tasks_raw:
                    if isinstance(item, str):
                        todos.append({"task": item, "status": "pending"})
                        nested_step_descriptions.append(item)
                    elif isinstance(item, dict):
                        # Handle structured JSON with step_description or similar fields
                        step_desc = (
                            item.get("step_description") 
                            or item.get("description") 
                            or item.get("step") 
                            or item.get("task")
                            or ""
                        )
                        if step_desc:
                            nested_step_descriptions.append(step_desc)
                        if "task" in item:
                            todos.append({"task": item["task"], "status": "pending"})
            
            # If we have nested step descriptions but no explicit todos,
            # create a single todo with an informative label from the first step
            if not todos and nested_step_descriptions:
                # Derive meaningful task label from first step description
                first_step = nested_step_descriptions[0]
                # Truncate to reasonable length
                task_label = first_step[:100] + ("..." if len(first_step) > 100 else "")
                todos.append({
                    "task": task_label,
                    "status": "pending",
                    "nested_steps": nested_step_descriptions,  # Preserve all steps for validation
                })
            elif todos and nested_step_descriptions and len(todos) == 1:
                # Single collapsed todo - ensure it has nested_steps for validation
                todos[0]["nested_steps"] = nested_step_descriptions
            
            # Ensure we have at least one task
            if not todos:
                todos = [
                    {"task": "Complete the requested goal", "status": "pending"}
                ]
            
            log.info("orchestrator.todo_list.created", count=len(todos))
            return self._apply_todo_defaults(todos, goal=goal)
            
        except Exception as exc:
            log.error("orchestrator.todo_list.failed", error=str(exc))
            # Return a default TODO list as fallback
            return self._apply_todo_defaults([
                {"task": "Analyze the request", "status": "pending"},
                {"task": "Execute necessary actions", "status": "pending"},
                {"task": "Format final response", "status": "pending"}
            ], goal=goal)


    async def _execute_todo_with_steps(
        self,
        todos: list[dict[str, str]],
        goal: str,
        ctx: OrchestrationContext,
        result: OrchestrationResult
    ) -> None:
        """Execute each TODO item and record steps."""
        log.info("orchestrator.execute_todos.start", todos_count=len(todos), goal_preview=_preview(goal, 120))
        if len(todos) > self.llm_max_steps:
            log.warning(
                "orchestrator.todos.truncated",
                original_count=len(todos),
                max_steps=self.llm_max_steps,
                reason="LLM_MAX_STEPS_limit"
            )
            result.warnings.append(
                f"TODO list truncated from {len(todos)} to {self.llm_max_steps} steps (LLM_MAX_STEPS limit)"
            )
            todos = todos[:self.llm_max_steps]
        
        main_llm_name = await self.get_main_llm(ctx.tenant_id) if ctx.tenant_id else None
        llm_client = None
        
        if main_llm_name and main_llm_name in self.llm_clients:
            llm_client = self.llm_clients[main_llm_name]
        elif self.llm:
            llm_client = self.llm
        elif hasattr(self, "main_llm_name") and self.main_llm_name in self.llm_clients:
            llm_client = self.llm_clients[self.main_llm_name]
        
        # Build tool descriptions
        tool_descriptions = []
        for tool_name in self.tools.keys():
            tool_descriptions.append(f"- {tool_name}")
        
        tools_text = "\n".join(tool_descriptions) if tool_descriptions else "No specific tools configured"
        
        # Build conversation history
        conversation_history = [
            {"role": "system", "content": f"""You are a helpful AI agent working on this goal: {goal}

Available tools:
{tools_text}

Your TODO list:
{chr(10).join(f"{i+1}. {todo['task']}" for i, todo in enumerate(todos))}

Work through each task one by one. For each task:
1. Explain what you're going to do
2. Use the plan method to determine if tools are needed
3. Summarize the result

Be thorough and show your reasoning."""}
        ]
        
        # Track last_result to pass data between TODOs
        last_result_data = None
        original_todo_texts = [t.get("task", "") for t in todos]
        todo_timings: list[dict[str, Any]] = []
        
        for todo_idx, todo in enumerate(todos):
            # Update TODO status
            todo["status"] = "running"
            log.info("orchestrator.todo.executing", index=todo_idx, task_preview=_preview(todo["task"], 120))
            todo_failed = False
            handled_direct = False
            requires_llm_planning = bool(todo.get("requires_llm_planning", True))
            pre_steps_len = len(result.steps)
            planning_ms = 0
            
            # Create a step for this TODO
            step = Step(
                id=f"todo-{todo_idx}",
                action=todo["task"],
                input={"query": f"Work on: {todo['task']}"}
            )
            
            # Execute the step using existing plan and execution logic
            try:
                if not requires_llm_planning:
                    handled_direct = await self._execute_direct_todo(
                        todo_idx=todo_idx,
                        todo=todo,
                        goal=goal,
                        ctx=ctx,
                        result=result,
                    )
                    todo_failed = not handled_direct

                # Check if this is a tool discovery task
                is_tool_discovery = self._detect_tool_discovery_intent(goal, todo["task"])

                # Check if this is a storage/context operation (no LLM needed)
                task_lower = todo["task"].lower()
                is_storage_task = any(keyword in task_lower for keyword in [
                    "store", "save", "cache", "context", "persist", "write to"
                ])
                is_format_task = self._detect_tool_discovery_intent(goal) and any(
                    kw in task_lower for kw in ["format", "finalize", "output", "return", "present"]
                )

                if handled_direct:
                    log.info(
                        "orchestrator.todo.direct_completed",
                        index=todo_idx,
                        task_preview=_preview(todo["task"], 120),
                    )
                elif is_tool_discovery and not is_format_task and not is_storage_task:
                    todo_failed = False
                    # OPTIMIZATION: Check if tools already discovered this run (in-memory reuse)
                    # This avoids redundant catalog.discover calls even though Redis caching works
                    if ctx.vars.get("discovered_tools") and ctx.vars.get("tools_count", 0) > 0:
                        log.info(
                            "orchestrator.tool_discovery.reused_in_memory",
                            index=todo_idx,
                            task=todo["task"],
                            tools_count=ctx.vars.get("tools_count", 0),
                            reason="already_discovered_in_this_run",
                            optimization="skipped_redundant_catalog_call"
                        )
                        
                        # Mark TODO as complete without making catalog.discover call
                        todo["status"] = "completed"
                        
                        # Record as a step with zero-duration timing (Issue TODO #3)
                        now = utc_now().isoformat()
                        reuse_step = Step(
                            id=f"todo-{todo_idx}-discover-reused",
                            action="catalog.discover",
                            input={"reused": True, "from_context": True},
                            meta={"optimization": "in_memory_reuse"},
                            started_at=now,  # Same timestamp for zero duration
                            finished_at=now,  # Same timestamp for zero duration
                            latency_ms=0  # Zero latency for reused call (not null)
                        )
                        result.steps.append(reuse_step)
                        result.outputs.append({
                            "step_id": reuse_step.id,
                            "action": "catalog.discover",
                            "output": {"reused": True, "tools_count": ctx.vars.get("tools_count", 0)},
                            "todo_index": todo_idx,
                            "started_at": now,
                            "finished_at": now
                        })
                        
                        continue  # Skip to next TODO
                    
                    # Force tool discovery via catalog.discover (only if not already discovered)
                    log.info("orchestrator.tool_discovery.detected", 
                             index=todo_idx, task_preview=_preview(todo["task"], 120))
                    
                    # Capture start time for metrics
                    discover_step_start = utc_now().isoformat()
                    tool_start_time = time.time()
                    
                    # Create a step to call catalog.discover
                    discover_step = Step(
                        id=f"todo-{todo_idx}-discover",
                        action="catalog.discover",
                        input={
                            "names_only": False,
                            "include_schemas": False,
                            "include_scopes": True
                        }
                    )
                    
                    # Execute catalog.discover
                    todo_ctx = OrchestrationContext(
                        goal=todo["task"],
                        user_id=ctx.user_id,
                        session_id=ctx.session_id,
                        tenant_id=ctx.tenant_id,
                        run_id=ctx.run_id,
                        principal=ctx.principal,
                        vars=ctx.vars
                    )
                    
                    tool_success = True
                    try:
                        output = await self._execute_step(discover_step, todo_ctx)
                    except Exception as e:
                        tool_success = False
                        raise
                    finally:
                        # Track tool metrics
                        tool_latency_ms = int((time.time() - tool_start_time) * 1000)
                        metric = {
                            "name": "catalog.discover",
                            "latency_ms": tool_latency_ms,
                            "success": tool_success
                        }
                        result.tool_metrics.append(metric)
                        self._tool_metrics.append(metric)
                        self._tool_calls += 1
                        if not tool_success:
                            self._tool_errors += 1
                        
                        # Update rollup counts
                        result.tool_calls = len(result.tool_metrics)
                        result.tool_errors = len([m for m in result.tool_metrics if not m.get("success", True)])
                    
                    # Store discovered tools in context
                    if output and isinstance(output, dict):
                        # catalog.discover returns tools in "items" key, not "tools"
                        tools_list = output.get("items") or output.get("tools", [])
                        if tools_list:
                            ctx.vars["discovered_tools"] = tools_list
                            ctx.vars["tools_count"] = len(tools_list)
                            
                            # Determine source groups
                            source_groups = []
                            has_mcp = any("." in str(t.get("name", t)) for t in tools_list if isinstance(t, dict))
                            has_llm = any("llm:" in str(t.get("name", t)) for t in tools_list if isinstance(t, dict))
                            if has_mcp:
                                source_groups.append("mcp")
                            if has_llm:
                                source_groups.append("llm")
                            ctx.vars["source_groups"] = source_groups
                            
                            log.info(
                                "orchestrator.tools_discovered",
                                tools_count=len(tools_list),
                                source_groups=source_groups,
                                todo_index=todo_idx
                            )
                            
                            # Store last_result for next TODO
                            last_result_data = tools_list
                    
                    # Record the step with timestamps
                    result.steps.append(discover_step)
                    result.outputs.append({
                        "step_id": discover_step.id,
                        "action": "catalog.discover",
                        "output": output,
                        "todo_index": todo_idx,
                        "started_at": discover_step_start,
                        "finished_at": utc_now().isoformat()
                    })
                
                elif is_storage_task:
                    todo_failed = False
                    # Handle storage operations directly without LLM calls
                    log.info("orchestrator.todo.storage_operation_detected", 
                             index=todo_idx, task_preview=_preview(todo["task"], 120))
                    
                    # Capture start time
                    storage_step_start = utc_now().isoformat()
                    
                    # For tool discovery storage, REQUIRE discovered_tools in context
                    if self._detect_tool_discovery_intent(goal):
                        if "discovered_tools" not in ctx.vars:
                            log.error(
                                "orchestrator.storage.no_data",
                                todo=todo["task"],
                                context_vars=list(ctx.vars.keys()),
                                todo_index=todo_idx
                            )
                            raise ValueError(
                                f"Storage step '{todo['task']}' requires discovered_tools in context. "
                                f"Available keys: {list(ctx.vars.keys())}. "
                                f"Tool discovery must run before storage."
                            )
                        tools_data = ctx.vars["discovered_tools"]
                    else:
                        # Non-discovery storage: use last_result_data or search outputs
                        tools_data = last_result_data
                        
                        if not tools_data:
                            # Fall back to searching previous outputs
                            for output_item in result.outputs:
                                if output_item.get("output") and isinstance(output_item["output"], dict):
                                    if "tools" in output_item["output"]:
                                        tools_data = output_item["output"]["tools"]
                                        break
                                    elif "data" in output_item["output"]:
                                        tools_data = output_item["output"]["data"]
                                        break
                    
                    # Perform storage operation
                    if tools_data:
                        # Store in context
                        if "context" in task_lower:
                            if self.cache:
                                cache_key = f"session:{ctx.session_id}:discovered_tools"
                                await self.cache_set(cache_key, str(tools_data), ttl=3600)
                                log.info("orchestrator.store_context.saved", 
                                       key=cache_key, count=len(tools_data) if isinstance(tools_data, list) else 1)
                        
                        # Store in cache
                        if "cache" in task_lower:
                            if self.cache:
                                cache_key = f"global:discovered_tools"
                                await self.cache_set(cache_key, str(tools_data), ttl=3600)
                                log.info("orchestrator.store_cache.saved", 
                                       key=cache_key, count=len(tools_data) if isinstance(tools_data, list) else 1)
                        
                        # Record the storage step
                        storage_step = Step(
                            id=f"todo-{todo_idx}-storage",
                            action="store_tools",
                            input={"data": tools_data}
                        )
                        result.steps.append(storage_step)
                        result.outputs.append({
                            "step_id": storage_step.id,
                            "action": "store_tools",
                            "output": {"ok": True, "stored_count": len(tools_data) if isinstance(tools_data, list) else 1},
                            "todo_index": todo_idx,
                            "started_at": storage_step_start,
                            "finished_at": utc_now().isoformat()
                        })
                    else:
                        # No data to store - gracefully skip instead of failing
                        # This is expected for simple queries that don't produce data to store
                        log.info("orchestrator.store.skipped_no_data", 
                                 index=todo_idx,
                                 task=todo["task"],
                                 reason="No data available to store - skipping gracefully")
                        result.outputs.append({
                            "step_id": f"todo-{todo_idx}-storage",
                            "action": "store_tools",
                            "output": {
                                "ok": True,  # Mark as success since this is expected
                                "skipped": True,
                                "reason": "No data to store - this is normal for queries without output",
                            },
                            "todo_index": todo_idx,
                            "started_at": storage_step_start,
                            "finished_at": utc_now().isoformat()
                        })
                        # Update todo status to completed (skipped gracefully)
                        todo["status"] = "completed"
                        todos_processed += 1
                elif is_format_task:
                    # Format discovered tools as structured JSON
                    log.info("orchestrator.format.detected", 
                            index=todo_idx, task_preview=_preview(todo["task"], 120))
                    
                    # Capture start time
                    format_step_start = utc_now().isoformat()
                    
                    if "discovered_tools" not in ctx.vars:
                        log.error(
                            "orchestrator.format.no_tools",
                            task_preview=_preview(todo["task"], 120),
                            available_vars=list(ctx.vars.keys()),
                        )
                        raise ValueError("Cannot format tools: no discovered_tools in context")
                    
                    # Create standardized output
                    formatted_output = self._format_tools_output(ctx)
                    
                    # Validate it's a proper structure
                    assert isinstance(formatted_output, dict), "Output must be dict"
                    assert "tools" in formatted_output, "Output must have 'tools' field"
                    assert isinstance(formatted_output["tools"], list), "tools must be list"
                    
                    log.info("orchestrator.format.success",
                            tools_count=formatted_output["tools_count"],
                            source_groups=formatted_output["source_groups"])
                    
                    # Create format step
                    format_step = Step(
                        id=f"todo-{todo_idx}-format",
                        action="format_tools_output",
                        input={"discovered_tools": ctx.vars["discovered_tools"]}
                    )
                    
                    result.steps.append(format_step)
                    result.outputs.append({
                        "step_id": format_step.id,
                        "action": "format_tools_output",
                        "output": formatted_output,
                        "todo_index": todo_idx,
                        "started_at": format_step_start,
                        "finished_at": utc_now().isoformat()
                    })
                    
                    # Store for next TODO
                    last_result_data = formatted_output
                    
                else:
                    # ──────────────────────────────────────────────────────
                    # Non-storage, non-discovery, non-format task.
                    # Execution priority:
                    #   1. Direct MCP tool execution (extracted from TODO text)
                    #   2. Simple Memgraph fast path (meta.mode == simple_memgraph)
                    #   3. LLM planning + step execution (general fallback)
                    # ──────────────────────────────────────────────────────
                    handled_this_todo = False

                    # ── Priority 1: Direct tool execution from TODO text ──
                    # If the TODO explicitly names a registered MCP tool,
                    # call it directly without an extra LLM planning round-trip.
                    task_text = todo.get("task", "")
                    is_summary_task = any(
                        kw in task_text.lower()
                        for kw in ("summarize", "summary", "format final", "present result")
                    )
                    if not is_summary_task:
                        handled_this_todo = await self._execute_todo_via_extracted_tool(
                            todo_idx=todo_idx,
                            todo=todo,
                            goal=goal,
                            ctx=ctx,
                            result=result,
                        )
                        if handled_this_todo:
                            log.info(
                                "orchestrator.todo.direct_tool.handled",
                                index=todo_idx,
                                task_preview=_preview(task_text, 120),
                            )

                    # ── Priority 2: Simple Memgraph fast path ─────────────
                    if not handled_this_todo:
                        is_simple_memgraph = (todo.get("meta") or {}).get("mode") == "simple_memgraph"
                        if is_simple_memgraph:
                            handled_this_todo = await self._handle_simple_memgraph_todo(
                                todo_idx=todo_idx,
                                todo=todo,
                                goal=ctx.goal,
                                ctx=ctx,
                                result=result,
                            )
                            if handled_this_todo:
                                log.info(
                                    "orchestrator.todo.simple_memgraph.processed",
                                    index=todo_idx,
                                    task_preview=_preview(task_text, 120),
                                )
                            else:
                                log.info(
                                    "orchestrator.todo.simple_memgraph.fallback",
                                    index=todo_idx,
                                    task_preview=_preview(task_text, 120),
                                )

                    # ── Priority 3: Summary / final-answer TODOs ──────────
                    # For "Summarize…" tasks, build a response from accumulated
                    # graph data instead of calling a tool or the planner.
                    if not handled_this_todo and is_summary_task:
                        # Use accumulated graph data to produce a summary
                        graph_rows = ctx.vars.get("last_graph_rows")
                        graph_count = ctx.vars.get("last_graph_count")
                        graph_cypher = ctx.vars.get("last_executed_cypher") or ctx.vars.get("last_cypher")
                        if graph_rows is not None or graph_count is not None:
                            # Use row count (or inferred limit) so we don't
                            # artificially truncate the summary to 10 rows.
                            n_rows = len(graph_rows) if isinstance(graph_rows, list) else 0
                            summary_cap = max(n_rows, ctx.vars.get("_inferred_limit") or 0, 10)
                            summary_lines = self._summarize_memgraph_rows(
                                graph_rows or [],
                                max_nodes=summary_cap,
                                goal=goal,
                            )
                            summary_text = "\n".join(summary_lines) if summary_lines else ""
                            if not summary_text and graph_count is not None:
                                summary_text = f"Query returned {graph_count} result(s)."
                            if graph_cypher:
                                summary_text = f"Cypher: {graph_cypher}\n\n{summary_text}"

                            summary_step = Step(
                                id=f"todo-{todo_idx}-summary",
                                action="summarize",
                                input={"goal": goal},
                                started_at=utc_now().isoformat(),
                                finished_at=utc_now().isoformat(),
                                latency_ms=0,
                            )
                            result.steps.append(summary_step)
                            result.outputs.append({
                                "step_id": summary_step.id,
                                "action": "summarize",
                                "output": {"text": summary_text, "ok": True},
                                "todo_index": todo_idx,
                                "started_at": summary_step.started_at,
                                "finished_at": summary_step.finished_at,
                            })
                            handled_this_todo = True
                            log.info(
                                "orchestrator.todo.summary_from_context",
                                index=todo_idx,
                                rows_count=len(graph_rows) if isinstance(graph_rows, list) else 0,
                            )

                    # ── Priority 4: LLM planning fallback ─────────────────
                    # FIXED: This path is now reachable for ALL non-handled
                    # TODOs, not only simple_memgraph ones.
                    if not handled_this_todo:
                        log.info(
                            "orchestrator.todo.llm_planning_fallback",
                            index=todo_idx,
                            task_preview=_preview(task_text, 120),
                        )
                        try:
                            todo_failed_inner, planning_ms = await self._execute_todo_with_llm_planning(
                                todo_idx=todo_idx,
                                todo=todo,
                                goal=goal,
                                ctx=ctx,
                                result=result,
                            )
                            # Propagate last_result_data from ctx.vars
                            if ctx.vars.get("_last_result_data"):
                                last_result_data = ctx.vars.pop("_last_result_data")
                            if todo_failed_inner:
                                todo_failed = True
                        except Exception as llm_plan_exc:
                            log.error(
                                "orchestrator.todo.llm_planning_fallback.failed",
                                index=todo_idx,
                                error=str(llm_plan_exc),
                                task_preview=_preview(task_text, 120),
                            )
                            # Record the error but don't crash the run
                            result.errors.append(
                                f"TODO #{todo_idx + 1} LLM planning failed: {llm_plan_exc}"
                            )
                            todo_failed = True

                    # Break out of outer TODO loop on failure
                    if todo_failed:
                        break
        
                # Mark TODO as completed/failed based on step outcomes
                todo["status"] = "failed" if todo_failed else "completed"
                if todo_failed:
                    log.error(
                        "orchestrator.todo.failed_steps",
                        index=todo_idx,
                        task_preview=_preview(todo["task"], 120),
                    )
                else:
                    log.info(
                        "orchestrator.todo.completed",
                        index=todo_idx,
                        task_preview=_preview(todo["task"], 120),
                    )
                
                # Log progress
                completed_count = sum(1 for t in todos if t["status"] == "completed")
                log.info(
                    "orchestrator.todo.progress",
                    completed=completed_count,
                    total=len(todos),
                    progress_pct=round(100 * completed_count / len(todos), 1),
                )
                
                new_steps = result.steps[pre_steps_len:]
                execution_ms = sum(int(s.latency_ms or 0) for s in new_steps if hasattr(s, "latency_ms"))
                todo_timings.append(
                    {
                        "todo_index": todo_idx,
                        "task": todo.get("task"),
                        "planning_ms": planning_ms,
                        "execution_ms": execution_ms,
                    }
                )
                
            except Exception as exc:
                log.error("orchestrator.todo.failed", todo_preview=_preview(todo["task"], 120), error=str(exc))
                todo["status"] = "failed"
                error_timestamp = utc_now().isoformat()
                result.outputs.append({
                    "step_id": f"todo-{todo_idx}-error",
                    "action": todo["task"],
                    "output": {"error": str(exc)},
                    "todo_index": todo_idx,
                    "started_at": error_timestamp,
                    "finished_at": error_timestamp
                })
                # Clear last_result on error to prevent bad data propagation
                last_result_data = None

        # Validate that mentioned tools actually executed
        self._append_unexecuted_tool_warnings(original_todo_texts, result)

        # Log completion summary
        completed_count = sum(1 for t in todos if t["status"] == "completed")
        failed_count = sum(1 for t in todos if t["status"] == "failed")
        if todo_timings:
            result.metrics["todo_timings"] = todo_timings
            result.metrics["planning_ms"] = sum(t.get("planning_ms", 0) for t in todo_timings)
            result.metrics["execution_ms"] = sum(t.get("execution_ms", 0) for t in todo_timings)
        log.info("orchestrator.execute_todos.complete",
                 total=len(todos),
                 completed=completed_count,
                 failed=failed_count,
                 success_rate=round(100 * completed_count / len(todos), 1) if todos else 0,
                 total_steps=len(result.steps),
                 total_outputs=len(result.outputs))


    # ── Keyword → tool mapping for TODO text without exact tool names ──
    _TOOL_KEYWORD_MAP: list[tuple[list[str], str]] = [
        # graph.generate_cypher — Cypher generation
        (["generate cypher", "create cypher", "cypher query", "build cypher",
          "write cypher", "construct cypher", "produce cypher",
          "generate_cypher", "cypher generation"],
         "graph.generate_cypher"),
        # graph.secure_query — secure query execution
        (["secure_query", "secure query", "securely execute",
          "execute the cypher", "execute cypher", "execute the query",
          "execute query", "run the query", "run cypher", "run query",
          "execute the securely", "execute the generated",
          "execute generated", "query memgraph", "query the database",
          "query database", "run the generated"],
         "graph.secure_query"),
        # graph.query — plain query
        (["graph query", "plain query"],
         "graph.query"),
        # graph.schema
        (["graph schema", "schema inventory", "database schema"],
         "graph.schema"),
        # output.summarize
        (["summarize", "summary", "summarise", "present result",
          "format final", "compile result", "aggregate result"],
         "output.summarize"),
        # catalog.discover
        (["catalog discover", "discover catalog"],
         "catalog.discover"),
    ]

    def _extract_tool_from_todo_text(self, task_text: str) -> str | None:
        """
        Extract a registered MCP tool name from a TODO task description.

        Uses two strategies:
        1. **Exact match** — checks if a registered tool name (e.g.
           ``graph.generate_cypher``) appears literally in the text.
        2. **Keyword match** — maps common natural-language phrases
           (e.g. "generate cypher", "execute the query") to tool names.
        """
        if not task_text:
            return None
        task_lower = task_text.lower()

        # Strategy 1: exact registered tool name substring (longest first)
        sorted_tools = sorted(self.tools.keys(), key=len, reverse=True)
        for tool_name in sorted_tools:
            if tool_name.lower() in task_lower:
                return tool_name

        # Strategy 2: keyword phrases → tool name
        for keywords, tool_name in self._TOOL_KEYWORD_MAP:
            if tool_name not in self.tools:
                continue  # skip tools not actually registered
            for kw in keywords:
                if kw in task_lower:
                    log.info(
                        "orchestrator.todo.tool_inferred_from_keyword",
                        keyword=kw,
                        tool=tool_name,
                        task_preview=_preview(task_text, 100),
                    )
                    return tool_name

        return None


    def _infer_tool_params_from_todo(
        self,
        tool_name: str,
        task_text: str,
        goal: str,
        ctx: OrchestrationContext,
    ) -> dict[str, Any]:
        """
        Build sensible default parameters for *tool_name* based on the TODO
        text, the overall user goal, and any results accumulated in *ctx.vars*.
        """
        params: dict[str, Any] = {}
        tool_lower = tool_name.lower()

        if tool_lower == "graph.generate_cypher":
            # The tool needs a goal / prompt describing what Cypher to generate
            params["goal"] = goal
            params["prompt"] = goal
            # Try to infer a label from the goal
            inferred_label = self._infer_label_from_goal(goal)
            if inferred_label:
                params["label"] = inferred_label

            # ── Infer LIMIT from the user goal ───────────────────────
            # e.g. "all 39 :Blast nodes" → limit=39
            #      "all :Blast nodes"     → limit=10000 (no cap)
            #      "first 5 …"            → limit=5
            import re as _re
            goal_lower = goal.lower()
            inferred_limit: int | None = None
            # "all <N>" or "<N> :Label nodes"
            m_all_n = _re.search(r'\ball\s+(\d+)\b', goal_lower)
            m_first_n = _re.search(r'\b(?:first|top|last)\s+(\d+)\b', goal_lower)
            m_n_label = _re.search(r'\b(\d+)\s+:?\w+\s*nodes?\b', goal_lower)
            if m_all_n:
                inferred_limit = int(m_all_n.group(1))
            elif m_first_n:
                inferred_limit = int(m_first_n.group(1))
            elif m_n_label:
                inferred_limit = int(m_n_label.group(1))
            elif 'all' in goal_lower:
                # User said "all" without a number → remove the cap
                inferred_limit = 10000
            if inferred_limit is not None:
                params["limit"] = min(inferred_limit, 10000)
                ctx.vars["_inferred_limit"] = params["limit"]

            # Detect action hint — map to valid GraphGenerateCypherAction values:
            #   select | insert_node | update_node | delete_node |
            #   upsert_rel | match_rel | count_by_label | schema_inventory
            task_lower = task_text.lower() if task_text else ""
            combined = f"{goal_lower} {task_lower}"
            if any(w in combined for w in ("count", "how many", "count_by_label")):
                params["action"] = "count_by_label"
            elif any(w in combined for w in ("schema", "inventory", "schema_inventory")):
                params["action"] = "schema_inventory"
            elif any(w in combined for w in ("relationship", "edge", "match_rel", "type(r)")):
                params["action"] = "match_rel"
            elif any(w in combined for w in ("insert", "create node", "insert_node")):
                params["action"] = "insert_node"
            elif any(w in combined for w in ("update", "set ", "update_node")):
                params["action"] = "update_node"
            elif any(w in combined for w in ("delete", "remove node", "delete_node")):
                params["action"] = "delete_node"
            elif any(w in combined for w in ("upsert_rel",)):
                params["action"] = "upsert_rel"
            else:
                # Default: 'select' is the correct enum value for reading/matching nodes
                params["action"] = "select"

        elif tool_lower in ("graph.secure_query", "graph.query"):
            # Use the Cypher generated in a previous TODO step
            cypher = ctx.vars.get("last_cypher") or ctx.vars.get("last_executed_cypher")
            if cypher:
                params["cypher"] = cypher
                params["query"] = cypher
                cypher_params = dict(ctx.vars.get("last_cypher_params") or {})
                # Ensure the inferred limit propagates to the query params
                inferred_lim = ctx.vars.get("_inferred_limit")
                if inferred_lim and "limit" in cypher_params:
                    cypher_params["limit"] = inferred_lim
                params["params"] = cypher_params
            params["action"] = "execute"
            params["read_only"] = True

        elif tool_lower == "graph.schema":
            params["action"] = "inventory"

        # Inject identity / RBAC fields
        if ctx.principal:
            principal_val = ctx.principal
            if isinstance(principal_val, dict):
                pid = (
                    principal_val.get("id")
                    or principal_val.get("sub")
                    or principal_val.get("user_id")
                    or ctx.user_id
                )
                params.setdefault("principal", pid)
                if tool_lower == "graph.secure_query":
                    params.setdefault("principal_details", principal_val)
            else:
                params.setdefault("principal", str(principal_val))
        if ctx.tenant_id:
            params.setdefault("tenant", ctx.tenant_id)
        if ctx.user_id:
            params.setdefault("user_id", ctx.user_id)
        if ctx.session_id:
            params.setdefault("session_id", ctx.session_id)
        if ctx.run_id:
            params.setdefault("run_id", ctx.run_id)

        return params


    async def _execute_todo_via_extracted_tool(
        self,
        *,
        todo_idx: int,
        todo: dict[str, Any],
        goal: str,
        ctx: OrchestrationContext,
        result: OrchestrationResult,
    ) -> bool:
        """
        Attempt to directly execute MCP tool(s) referenced in the TODO's task
        text and nested_steps.  Returns ``True`` if at least one tool was
        found and executed **successfully**, ``False`` if no tool could be
        identified or all tools failed (so the caller should fall back to
        LLM planning).

        When the TODO contains ``nested_steps``, each step is executed in
        sequence so that outputs (e.g. generated Cypher) propagate to the
        next step automatically.
        """
        task_text = todo.get("task", "")

        # ── Collect the ordered list of sub-tasks to execute ──────────
        nested_steps: list[str] = todo.get("nested_steps") or []
        sub_tasks: list[str] = []
        if nested_steps:
            sub_tasks = list(nested_steps)
        else:
            # Single-tool TODO – just use the main task text
            sub_tasks = [task_text]

        any_tool_found = False
        any_tool_succeeded = False
        all_outputs_ok = True

        for sub_idx, sub_task in enumerate(sub_tasks):
            tool_name = self._extract_tool_from_todo_text(sub_task)
            if not tool_name:
                # Skip sub-tasks that don't reference a registered tool (e.g.
                # "Summarise the results" – handled by Priority 3 in caller).
                continue

            any_tool_found = True
            step_success = await self._execute_single_tool_step(
                todo_idx=todo_idx,
                sub_idx=sub_idx,
                tool_name=tool_name,
                task_text=sub_task,
                goal=goal,
                ctx=ctx,
                result=result,
            )
            if step_success:
                any_tool_succeeded = True
            else:
                all_outputs_ok = False
                # Don't keep executing subsequent steps when an earlier one
                # failed — e.g. if Cypher generation failed there's nothing
                # to execute in the next query step.
                log.warning(
                    "orchestrator.todo.direct_tool.sub_step_failed",
                    index=todo_idx,
                    sub_index=sub_idx,
                    tool=tool_name,
                )
                break

        if not any_tool_found:
            return False

        # Return True only if at least one tool executed successfully.
        # Returning False on failure lets the caller fall through to
        # LLM planning as a recovery path.
        return any_tool_succeeded


    async def _execute_single_tool_step(
        self,
        *,
        todo_idx: int,
        sub_idx: int,
        tool_name: str,
        task_text: str,
        goal: str,
        ctx: OrchestrationContext,
        result: OrchestrationResult,
    ) -> bool:
        """
        Execute a single MCP tool step within a TODO.
        Returns ``True`` if the tool executed successfully, ``False`` on error.
        """
        log.info(
            "orchestrator.todo.direct_tool.detected",
            index=todo_idx,
            sub_index=sub_idx,
            tool=tool_name,
            task_preview=_preview(task_text, 120),
        )

        # Build params
        params = self._infer_tool_params_from_todo(tool_name, task_text, goal, ctx)

        # For graph.secure_query / graph.query without Cypher, skip — we can't
        # execute a query tool without a query.
        if tool_name.lower() in ("graph.secure_query", "graph.query"):
            cypher = params.get("cypher")
            if not cypher:
                log.info(
                    "orchestrator.todo.direct_tool.no_cypher",
                    index=todo_idx,
                    sub_index=sub_idx,
                    tool=tool_name,
                    reason="No generated Cypher available yet — deferring to LLM planning",
                )
                return False

        # ── Special handling: output.summarize with graph data ───────
        # The MCP output.summarize tool expects NL text, NOT tabular rows.
        # When we have graph rows in ctx.vars, build the summary here in
        # the orchestrator (deterministic, instant) and skip the MCP call.
        if tool_name.lower() == "output.summarize":
            graph_rows = ctx.vars.get("last_graph_rows")
            if isinstance(graph_rows, list) and graph_rows:
                inferred_lim = ctx.vars.get("_inferred_limit") or len(graph_rows)
                summary_lines = self._summarize_memgraph_rows(
                    graph_rows,
                    max_nodes=max(len(graph_rows), inferred_lim, 10),
                    goal=goal,
                )
                label = self._infer_label_from_goal(goal)
                n = len(graph_rows)
                cypher_used = ctx.vars.get("last_executed_cypher") or ctx.vars.get("last_cypher")
                header = f"Found {n} {label} node{'s' if n != 1 else ''}." if label else f"Found {n} node{'s' if n != 1 else ''}."
                parts = [header]
                if cypher_used:
                    parts.append(f"Cypher: `{cypher_used}`")
                parts.append("")  # blank line
                parts.extend(f"- {line}" for line in summary_lines)
                summary_text = "\n".join(parts)

                ctx.vars["last_graph_summary_text"] = summary_text

                # Build synthetic successful output
                step_start = utc_now().isoformat()
                step = Step(
                    id=f"todo-{todo_idx}-sub{sub_idx}-{tool_name}",
                    action=tool_name,
                    input=params,
                    started_at=step_start,
                    finished_at=step_start,
                    latency_ms=0,
                )
                output = {
                    "ok": True,
                    "text": summary_text,
                    "action": "summarize",
                    "row_count": n,
                }
                result.steps.append(step)
                result.outputs.append({
                    "step_id": step.id,
                    "action": tool_name,
                    "output": output,
                    "todo_index": todo_idx,
                    "started_at": step_start,
                    "finished_at": step_start,
                })
                self._tool_metrics.append({"name": tool_name, "latency_ms": 0, "success": True})
                self._tool_calls += 1
                log.info(
                    "orchestrator.todo.direct_tool.summarize_from_rows",
                    index=todo_idx,
                    sub_index=sub_idx,
                    row_count=n,
                    summary_lines=len(summary_lines),
                )
                return True

        # Build a Step
        step = Step(
            id=f"todo-{todo_idx}-sub{sub_idx}-{tool_name}",
            action=tool_name,
            input=params,
        )

        # Execute
        tool_start = time.time()
        tool_success = True
        tool_error: str | None = None
        output: dict[str, Any] = {}
        step.started_at = utc_now().isoformat()
        try:
            output = await asyncio.wait_for(
                self._execute_step(step, ctx),
                timeout=STEP_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            tool_success = False
            tool_error = f"{tool_name} timed out after {STEP_TIMEOUT_SECONDS}s"
            log.error("orchestrator.todo.direct_tool.timeout", tool=tool_name, index=todo_idx, sub_index=sub_idx)
            output = {"ok": False, "error": tool_error}
        except Exception as exc:
            tool_success = False
            tool_error = str(exc)
            log.error("orchestrator.todo.direct_tool.error", tool=tool_name, error=tool_error, index=todo_idx, sub_index=sub_idx)
            output = {"ok": False, "error": tool_error}
        finally:
            step.finished_at = utc_now().isoformat()
            step.latency_ms = int((time.time() - tool_start) * 1000)

        # Record metrics
        tool_ok = True
        if isinstance(output, dict) and output.get("ok") is False:
            tool_ok = False
        metric = {
            "name": tool_name,
            "latency_ms": step.latency_ms,
            "success": tool_success and tool_ok,
        }
        if tool_error:
            metric["error"] = tool_error
        self._tool_metrics.append(metric)
        self._tool_calls += 1
        if not metric["success"]:
            self._tool_errors += 1
        result.tool_calls = len([m for m in self._tool_metrics if True])
        result.tool_errors = len([m for m in self._tool_metrics if not m.get("success", True)])

        # Record step + output
        result.steps.append(step)
        result.outputs.append({
            "step_id": step.id,
            "action": tool_name,
            "output": output,
            "todo_index": todo_idx,
            "started_at": step.started_at,
            "finished_at": step.finished_at,
        })

        # Propagate important results into ctx.vars for downstream sub-steps
        if isinstance(output, dict):
            # graph.generate_cypher → store generated cypher
            if tool_name.lower() == "graph.generate_cypher":
                cypher_out = output.get("cypher") or output.get("query")
                if cypher_out:
                    ctx.vars["last_cypher"] = cypher_out
                    ctx.vars["last_cypher_params"] = output.get("params", {})
                    ctx.vars.setdefault("cypher_queries", []).append(cypher_out)
                    log.info(
                        "orchestrator.todo.direct_tool.cypher_stored",
                        cypher_preview=_preview(cypher_out, 120),
                    )

            # graph.query / graph.secure_query → store result rows
            if tool_name.lower() in ("graph.query", "graph.secure_query"):
                if output.get("ok", True):
                    rows = output.get("rows") or output.get("data")
                    ctx.vars["last_graph_rows"] = rows
                    if isinstance(rows, list):
                        ctx.vars["last_graph_count"] = len(rows)
                    cypher_used = params.get("cypher")
                    if cypher_used:
                        ctx.vars["last_executed_cypher"] = cypher_used
                        ctx.vars.setdefault("cypher_queries", []).append(cypher_used)
                    ctx.vars.pop("last_graph_error", None)
                else:
                    ctx.vars["last_graph_error"] = output.get("error") or output.get("message") or "unknown"

        step_ok = tool_success and tool_ok
        log.info(
            "orchestrator.todo.direct_tool.completed",
            index=todo_idx,
            sub_index=sub_idx,
            tool=tool_name,
            success=step_ok,
            latency_ms=step.latency_ms,
        )
        return step_ok


    async def _execute_todo_with_llm_planning(
        self,
        *,
        todo_idx: int,
        todo: dict[str, Any],
        goal: str,
        ctx: OrchestrationContext,
        result: OrchestrationResult,
    ) -> tuple[bool, int]:
        """
        Plan and execute a single TODO using the LLM planner.

        Returns ``(todo_failed, planning_ms)``.
        """
        todo_prompt = f"Let's work on TODO #{todo_idx + 1}: {todo['task']}\n\nGoal: {goal}"

        log.info(
            "orchestrator.todo.executing_with_plan",
            index=todo_idx,
            task_preview=_preview(todo["task"], 120),
            stage=f"execute_todo[{todo_idx}]",
            about_to_call="plan",
        )

        todo_exec_start = utc_now().isoformat()
        todo_exec_start_time = time.time()
        planning_start_time = time.time()
        planning_ms = 0

        todo_ctx = OrchestrationContext(
            goal=todo_prompt,
            user_id=ctx.user_id,
            session_id=ctx.session_id,
            tenant_id=ctx.tenant_id,
            run_id=ctx.run_id,
            principal=ctx.principal,
            vars=ctx.vars,
        )

        # ── Plan ──────────────────────────────────────────────────────
        try:
            log.info("orchestrator.todo.before_plan", index=todo_idx, timeout_seconds=STEP_TIMEOUT_SECONDS)
            todo_steps = await asyncio.wait_for(
                self.plan(todo_prompt, todo_ctx, result=result),
                timeout=STEP_TIMEOUT_SECONDS,
            )
            log.info("orchestrator.todo.after_plan", index=todo_idx, steps_count=len(todo_steps))
            planning_ms = int((time.time() - planning_start_time) * 1000)
        except asyncio.TimeoutError:
            elapsed_ms = int((time.time() - todo_exec_start_time) * 1000)
            error_msg = f"TODO #{todo_idx + 1} planning exceeded {STEP_TIMEOUT_SECONDS}s timeout"
            log.error(
                "orchestrator.timeout.todo_planning",
                index=todo_idx,
                task_preview=_preview(todo["task"], 120),
                timeout_seconds=STEP_TIMEOUT_SECONDS,
                elapsed_ms=elapsed_ms,
                stage=f"execute_todo[{todo_idx}]_planning",
            )
            timeout_stage = f"execute_todo[{todo_idx}]_planning"
            self._timeout_stage = self._timeout_stage or timeout_stage
            result.timeout_stage = timeout_stage
            result.metrics["timeout_stage"] = timeout_stage
            result.metrics["timeout_reason"] = error_msg
            result.metrics["overall_ms"] = elapsed_ms
            result.overall_ms = elapsed_ms
            result.errors.append(error_msg)
            # Return failure instead of raising — let the caller decide
            return (True, int((time.time() - planning_start_time) * 1000))
        except Exception as e:
            error_msg = f"Failed to generate plan for TODO #{todo_idx + 1}: {e}"
            log.error("orchestrator.todo.plan_failed", index=todo_idx, task=todo["task"], error=str(e))
            result.errors.append(error_msg)
            # Return failure instead of raising
            return (True, int((time.time() - planning_start_time) * 1000))

        # ── Execute steps ─────────────────────────────────────────────
        log.info("orchestrator.todo.executing_steps", index=todo_idx, steps_count=len(todo_steps))
        todo_failed = False
        for step_idx, step in enumerate(todo_steps):
            step.id = f"todo-{todo_idx}-{step.id}"
            log.info(
                "orchestrator.todo.step.executing",
                todo_index=todo_idx,
                step_index=step_idx,
                step_id=step.id,
                step_action=step.action,
            )
            try:
                step_start_time = time.time()
                output = await asyncio.wait_for(
                    self._execute_step(step, todo_ctx),
                    timeout=STEP_TIMEOUT_SECONDS,
                )
                step_latency_ms = int((time.time() - step_start_time) * 1000)
                log.info(
                    "orchestrator.todo.step.completed",
                    todo_index=todo_idx,
                    step_index=step_idx,
                    step_id=step.id,
                    latency_ms=step_latency_ms,
                )
            except asyncio.TimeoutError:
                elapsed_ms = int((time.time() - step_start_time) * 1000)
                error_msg = get_failure_message(
                    FailureType.TODO_STEP_TIMEOUT,
                    step_action=step.action,
                    timeout_seconds=STEP_TIMEOUT_SECONDS,
                )
                log.error(
                    "orchestrator.step.execution_timeout",
                    todo_index=todo_idx,
                    step_index=step_idx,
                    step_id=step.id,
                    action=step.action,
                    timeout_seconds=STEP_TIMEOUT_SECONDS,
                    elapsed_ms=elapsed_ms,
                    failure_type=FailureType.TODO_STEP_TIMEOUT.value,
                    stage=f"execute_todo[{todo_idx}]_step[{step_idx}]",
                )
                timeout_stage = f"execute_todo[{todo_idx}]_step[{step_idx}]"
                self._timeout_stage = self._timeout_stage or timeout_stage
                result.timeout_stage = timeout_stage
                result.metrics["timeout_stage"] = timeout_stage
                result.metrics["timeout_reason"] = error_msg
                calculated_ms = int((time.time() - todo_exec_start_time) * 1000)
                result.metrics["overall_ms"] = calculated_ms
                result.overall_ms = calculated_ms
                result.errors.append(error_msg)
                raise ServiceError(error_msg)

            result.steps.append(step)
            result.outputs.append({
                "step_id": step.id,
                "action": step.action,
                "output": output,
                "todo_index": todo_idx,
                "started_at": todo_exec_start,
                "finished_at": utc_now().isoformat(),
            })

            # Capture data from this step for subsequent TODOs
            if output and isinstance(output, dict):
                if "tools" in output or "data" in output:
                    ctx.vars["_last_result_data"] = output.get("tools") or output.get("data")
            ok_flag = output.get("ok", True)
            if step.action.lower() == "output.summarize" and output.get("action") == "summarize_skipped":
                ok_flag = True
            if not ok_flag:
                todo_failed = True
                log.warning(
                    "orchestrator.todo.step.failed",
                    todo_index=todo_idx,
                    step_index=step_idx,
                    step_id=step.id,
                    action=step.action,
                )
                break

        return (todo_failed, planning_ms)


    async def _handle_simple_memgraph_todo(
        self,
        *,
        todo_idx: int,
        todo: dict[str, Any],
        goal: str,
        ctx: OrchestrationContext,
        result: OrchestrationResult,
    ) -> bool:
        """Directly invoke graph.generate_cypher + graph.query for simple Memgraph prompts."""
        if not self.has_tool("graph.generate_cypher") and not self.has_tool("graph.query"):
            log.info("orchestrator.simple_memgraph.no_tools")
            return False
        hints = self._extract_memgraph_hints(ctx)
        label_info = self._infer_memgraph_label(hints, goal)
        label = label_info.get("label")
        if not label:
            log.info("orchestrator.simple_memgraph.no_label", hints=hints)
            return False

        limit_hint = self._infer_memgraph_limit(goal, hints)
        needs_random = self._is_memgraph_random_goal(goal, hints)
        
        # First, try to build query directly from goal patterns (no LLM needed for known patterns)
        # This avoids calling graph.generate_cypher for queries we can handle deterministically
        direct_query = self._build_simple_memgraph_query(
            base_cypher=None,
            base_params=None,
            label=label,
            alias=label_info.get("alias"),
            goal=goal,
            limit_hint=limit_hint,
            expected_contains=hints.get("expected_contains", []),
            expected_pattern=hints.get("expected_pattern"),
            needs_random=needs_random,
        )
        
        base_cypher = None
        base_params: dict[str, Any] | None = None
        
        # Only call graph.generate_cypher if we couldn't build the query directly
        if direct_query is None and self.has_tool("graph.generate_cypher"):
            generate_payload: dict[str, Any] = {
                "action": "select",
                "label": label,
                "limit": limit_hint or 25,
            }

            generate_step = Step(
                id=f"todo-{todo_idx}-generate-cypher",
                action="graph.generate_cypher",
                input=generate_payload,
                meta={"mode": "simple_memgraph", "prompt_id": hints.get("id")},
            )
            try:
                generate_output = await self._execute_step(generate_step, ctx)
            except Exception as exc:
                log.warning("orchestrator.simple_memgraph.generate_failed", error=str(exc))
                return False

            result.steps.append(generate_step)
            result.outputs.append({
                "step_id": generate_step.id,
                "action": generate_step.action,
                "output": generate_output,
                "todo_index": todo_idx,
                "started_at": generate_step.started_at,
                "finished_at": generate_step.finished_at,
            })

            if isinstance(generate_output, dict):
                base_cypher = generate_output.get("cypher")
                params_candidate = generate_output.get("params")
                if isinstance(params_candidate, dict):
                    base_params = params_candidate

        # Use the direct query if available, otherwise build from LLM output
        custom_query = direct_query or self._build_simple_memgraph_query(
            base_cypher=base_cypher,
            base_params=base_params,
            label=label,
            alias=label_info.get("alias"),
            goal=goal,
            limit_hint=limit_hint,
            expected_contains=hints.get("expected_contains", []),
            expected_pattern=hints.get("expected_pattern"),
            needs_random=needs_random,
        )
        if not custom_query:
            log.info("orchestrator.simple_memgraph.no_query_generated", output=generate_output)
            return False

        if not self.has_tool("graph.query"):
            log.info("orchestrator.simple_memgraph.no_query_tool")
            return False

        query_step = Step(
            id=f"todo-{todo_idx}-graph-query",
            action="graph.query",
            input={
                # Provide both legacy "query" and canonical "cypher" keys for compatibility
                "query": custom_query["query"],
                "cypher": custom_query["query"],
                "params": custom_query.get("params", {}),
                "read_only": True,
            },
            meta={"mode": "simple_memgraph", "prompt_id": hints.get("id")},
        )

        try:
            query_output = await self._execute_step(query_step, ctx)
        except Exception as exc:
            log.warning("orchestrator.simple_memgraph.query_failed", error=str(exc))
            return False

        result.steps.append(query_step)
        result.outputs.append({
            "step_id": query_step.id,
            "action": query_step.action,
            "output": query_output,
            "todo_index": todo_idx,
            "started_at": query_step.started_at,
            "finished_at": query_step.finished_at,
        })
        return True


    async def _execute_direct_todo(
        self,
        *,
        todo_idx: int,
        todo: dict[str, Any],
        goal: str,
        ctx: OrchestrationContext,
        result: OrchestrationResult,
    ) -> bool:
        """Handle TODOs marked as requires_llm_planning=False."""
        meta = todo.get("meta") or {}
        mode = meta.get("mode")

        if mode == "memgraph_direct":
            return await self._execute_memgraph_direct_todo(
                todo_idx=todo_idx,
                todo=todo,
                goal=goal,
                ctx=ctx,
                result=result,
            )

        return False

