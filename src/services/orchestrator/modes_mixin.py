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


class OrchestratorModesMixin:
    def _infer_label_from_goal(self, goal: str) -> str | None:
        """Best-effort extraction of a graph label from NL questions like ':Label'."""
        import re

        match = re.search(r":([A-Za-z][A-Za-z0-9_]*)", goal or "")
        if match:
            return match.group(1)
        return None


    def _is_trivial_graph_count(
        self,
        goal: str,
        params: dict[str, Any] | None,
        *,
        force_full_agentic: bool = False,
        force_llm_for_memgraph_tests: bool = False,
    ) -> str | None:
        """
        Detect simple read-only count queries like 'How many :Label nodes are there?'
        Returns the label if trivial pattern matches, otherwise None.
        """
        if force_full_agentic or force_llm_for_memgraph_tests:
            return None
        params = params or {}
        category = (params.get("category") or "").lower()
        todo_mode = (params.get("todo_mode") or "").lower()
        if category != "read_only" or todo_mode not in ("optional", ""):
            return None
        import re
        m = re.search(r"how\s+many\s+:?([A-Za-z0-9_]+)", goal, flags=re.I)
        if m:
            return m.group(1)
        return None


    async def _execute_trivial_graph_count(self, label: str, ctx: OrchestrationContext, result: OrchestrationResult) -> ServiceResult[dict[str, Any]]:
        """
        Fast path: directly run a simple COUNT Cypher for a label.
        """
        cypher = f"MATCH (n:{label}) RETURN count(n) AS count"
        query_step = Step(
            id="trivial-graph-query",
            action="graph.query",
            input={"cypher": cypher},
            meta={"mode": "trivial_fast_path"},
        )
        try:
            out = await self._execute_step(query_step, ctx)
            result.steps.append(query_step)
            result.outputs.append(
                {
                    "step_id": query_step.id,
                    "action": query_step.action,
                    "output": out,
                    "started_at": query_step.started_at,
                    "finished_at": query_step.finished_at,
                    "todo_index": 0,
                }
            )
            rows = out.get("rows") or out.get("data") or []
            count_val = self._extract_memgraph_count(rows, out)
            text = self._format_memgraph_count_text(label=label, count=count_val, goal=ctx.goal)
            result.outputs.append(
                {
                    "step_id": "trivial-graph-answer",
                    "action": "answer",
                    "output": {"text": text, "source": "graph_tools"},
                    "started_at": utc_now().isoformat(),
                    "finished_at": utc_now().isoformat(),
                }
            )
            result.todos = [{"task": f"Count :{label} nodes", "status": "completed"}]
            result.finished_at = utc_now().isoformat()
            result.overall_ms = result.metrics.get("overall_ms", 0)
            result.metrics["overall_ms"] = result.overall_ms
            result.tool_metrics = self._tool_metrics
            result.tool_calls = len(result.tool_metrics)
            result.tool_errors = len([m for m in result.tool_metrics if not m.get("success", True)])
            self._sync_llm_call_count()
            result.llm_call_count = self.llm_call_count
            result.total_llm_calls = len(result.llm_metrics)
            return ServiceResult.success(result.to_dict())
        except Exception as exc:
            result.errors.append(str(exc))
            result.todos = [{"task": f"Count :{label} nodes", "status": "failed"}]
            return ServiceResult(ok=False, data=result.to_dict(), error=str(exc))


    async def _handle_chat_mode(
        self,
        goal: str,
        ctx: OrchestrationContext,
        result: OrchestrationResult,
        intent: dict[str, Any],
    ) -> ServiceResult[dict[str, Any]]:
        """
        Handle pure chat/conversational prompts without tools.
        
        This is a fast path for simple greetings, questions about the system,
        and other prompts that don't require database access or tool execution.
        """
        start_time = time.time()
        result.current_stage = "chat_response"
        
        log.info(
            "orchestrator.chat_mode.start",
            goal_preview=goal[:80] if goal else "",
            intent_confidence=intent.get("confidence", 0),
            intent_reasoning=intent.get("reasoning", ""),
        )
        
        # Build a simple chat system prompt
        chat_system_prompt = (
            "You are a helpful AI assistant for the Cineca Agentic Platform, "
            "a system that provides access to bioinformatics data via a graph database (Memgraph). "
            "Respond naturally and briefly to the user's message. "
            "If they ask about capabilities, you can mention that you can query "
            "bioinformatics data including BLAST results, sequences, and files. "
            "Keep responses friendly and concise."
        )
        
        chat_prompt = f"{chat_system_prompt}\n\nUser: {goal}\n\nAssistant:"
        
        try:
            # Use configured step timeout budget for chat responses (CPU models may take longer)
            response = await self.call_model_with_metrics(
                chat_prompt,
                result=result,
                purpose="chat_response",
                budget_ms=LLM_SOFT_LATENCY_BUDGET_MS,  # Use configured timeout from compute config
            )
            
            # Clean up the response (remove any trailing "User:" etc.)
            response = response.strip()
            if "User:" in response:
                response = response.split("User:")[0].strip()
            
            # Create a single step for the chat response
            chat_step = Step(
                id="chat-response",
                action="llm:chat",
                input={"message": goal},
                meta={"mode": "chat", "intent": intent},
                started_at=utc_now().isoformat(),
                finished_at=utc_now().isoformat(),
                latency_ms=int((time.time() - start_time) * 1000),
            )
            result.steps.append(chat_step)
            
            result.outputs.append({
                "step_id": "chat-response",
                "action": "chat",
                "output": {"text": response},
                "started_at": chat_step.started_at,
                "finished_at": chat_step.finished_at,
                "latency_ms": chat_step.latency_ms,
            })
            
            # Final output
            result.outputs.append({
                "step_id": "final-output",
                "action": "finalize",
                "output": {"text": response},
                "started_at": utc_now().isoformat(),
                "finished_at": utc_now().isoformat(),
            })
            
            # No TODOs for chat mode
            result.todos = []
            result.metadata["mode"] = "chat"
            result.metadata["intent"] = intent
            
            # Finalize result
            result.finished_at = utc_now().isoformat()
            result.overall_ms = int((time.time() - start_time) * 1000)
            result.metrics["overall_ms"] = result.overall_ms
            result.metrics["mode"] = "chat"
            
            # Sync metrics
            result.llm_metrics = result.llm_metrics or self._llm_metrics
            result.tool_metrics = self._tool_metrics
            result.tool_calls = len(result.tool_metrics)
            result.tool_errors = len([m for m in result.tool_metrics if not m.get("success", True)])
            self._sync_llm_call_count()
            result.llm_call_count = self.llm_call_count
            result.total_llm_calls = len(result.llm_metrics)
            
            log.info(
                "orchestrator.chat_mode.complete",
                overall_ms=result.overall_ms,
                llm_call_count=self.llm_call_count,
                response_length=len(response),
            )
            
            await self.audit_event(
                "orchestrator.chat_mode.success",
                goal=goal,
                llm_call_count=self.llm_call_count,
            )
            
            return ServiceResult.success(result.to_dict())
            
        except Exception as exc:
            log.error(
                "orchestrator.chat_mode.error",
                error=str(exc),
                goal_preview=goal[:80] if goal else "",
            )
            result.error = str(exc)
            result.errors.append(str(exc))
            result.finished_at = utc_now().isoformat()
            result.overall_ms = int((time.time() - start_time) * 1000)
            return ServiceResult(ok=False, data=result.to_dict(), error=str(exc))


    async def _handle_security_mode(
        self,
        goal: str,
        ctx: OrchestrationContext,
        result: OrchestrationResult,
        intent: dict[str, Any],
    ) -> ServiceResult[dict[str, Any]]:
        """
        Handle security/permission questions without touching Memgraph.
        
        Uses security tools to answer questions about the user's identity,
        permissions, scopes, and what operations they are allowed to perform.
        """
        start_time = time.time()
        result.current_stage = "security_response"
        
        log.info(
            "orchestrator.security_mode.start",
            goal_preview=goal[:80] if goal else "",
        )
        
        try:
            # Call security tools to get principal info
            principal_info = {}
            allowed_ops = {}
            
            if "security.describe_principal" in self.tools:
                try:
                    principal_info = await self.execute_tool(
                        "security.describe_principal",
                        payload={"principal": ctx.principal},
                    )
                except Exception as e:
                    log.warning("orchestrator.security_mode.describe_principal_failed", error=str(e))
            
            if "security.allowed_operations" in self.tools:
                try:
                    allowed_ops = await self.execute_tool(
                        "security.allowed_operations",
                        payload={"principal": ctx.principal},
                    )
                except Exception as e:
                    log.warning("orchestrator.security_mode.allowed_operations_failed", error=str(e))
            
            # Build response based on question type
            goal_lower = goal.lower()
            
            if "permission" in goal_lower or "can i" in goal_lower or "allowed" in goal_lower:
                # Permission question
                is_admin = principal_info.get("is_admin", False)
                can_write = allowed_ops.get("can_execute_writes", False)
                
                if "write" in goal_lower:
                    if can_write:
                        response = "Yes, you have permission to run write queries. Your current role allows CREATE, MERGE, SET, and DELETE operations."
                    else:
                        response = "No, you do not have permission to run write queries. Your current access level is read-only. Write operations require admin privileges."
                elif is_admin:
                    response = f"Yes, you have full administrative access. You can run read queries, write operations, and schema modifications."
                else:
                    response = f"You have read-only access to the graph database. You can run MATCH/RETURN queries but not write operations."
            
            elif "scope" in goal_lower or "tenant" in goal_lower:
                # Identity question
                principal_id = principal_info.get("principal_id", "unknown")
                tenant_id = principal_info.get("tenant_id", "default")
                scopes = principal_info.get("scopes", [])
                roles = principal_info.get("roles", [])
                
                response = f"Your identity: {principal_id}\nTenant: {tenant_id}\nRoles: {', '.join(roles) if roles else 'none'}\nScopes: {', '.join(scopes) if scopes else 'basic'}"
            
            elif "dangerous" in goal_lower:
                # Safety question
                response = (
                    "Dangerous queries that could harm performance or data include:\n\n"
                    "1. **Cartesian products**: Queries matching unrelated patterns (e.g., `MATCH (a), (b) RETURN a, b`)\n"
                    "2. **Unbounded traversals**: Variable-length paths without LIMIT (e.g., `MATCH (a)-[*]->(b)`)\n"
                    "3. **Full graph scans**: Returning all nodes/relationships without filters\n"
                    "4. **Destructive operations**: DELETE, DROP, DETACH DELETE without proper filters\n"
                    "5. **Heavy aggregations**: Computing statistics over the entire graph\n\n"
                    "I will help you write safe queries with appropriate LIMIT clauses and filters."
                )
            
            else:
                # General security overview
                summary = principal_info.get("identity_summary", "Standard user with basic access")
                response = f"Security overview: {summary}\n\nFor more details, ask about your permissions, scopes, or what operations are allowed."
            
            # Create step and output
            security_step = Step(
                id="security-response",
                action="security.answer",
                input={"question": goal},
                meta={"mode": "security", "intent": intent},
                started_at=utc_now().isoformat(),
                finished_at=utc_now().isoformat(),
                latency_ms=int((time.time() - start_time) * 1000),
            )
            result.steps.append(security_step)
            
            result.outputs.append({
                "step_id": "security-response",
                "action": "security.answer",
                "output": {"text": response, "principal_info": principal_info, "allowed_ops": allowed_ops},
                "started_at": security_step.started_at,
                "finished_at": security_step.finished_at,
                "latency_ms": security_step.latency_ms,
            })
            
            result.outputs.append({
                "step_id": "final-output",
                "action": "finalize",
                "output": {"text": response},
                "started_at": utc_now().isoformat(),
                "finished_at": utc_now().isoformat(),
            })
            
            # Finalize
            result.todos = []
            result.metadata["mode"] = "security"
            result.finished_at = utc_now().isoformat()
            result.overall_ms = int((time.time() - start_time) * 1000)
            result.metrics["overall_ms"] = result.overall_ms
            result.metrics["mode"] = "security"
            
            log.info(
                "orchestrator.security_mode.complete",
                overall_ms=result.overall_ms,
            )
            
            return ServiceResult.success(result.to_dict())
            
        except Exception as exc:
            log.error("orchestrator.security_mode.error", error=str(exc))
            result.error = str(exc)
            result.errors.append(str(exc))
            result.finished_at = utc_now().isoformat()
            return ServiceResult(ok=False, data=result.to_dict(), error=str(exc))


    async def _handle_admin_mode(
        self,
        goal: str,
        ctx: OrchestrationContext,
        result: OrchestrationResult,
        intent: dict[str, Any],
    ) -> ServiceResult[dict[str, Any]]:
        """
        Handle admin write operations with strict RBAC validation.
        
        Admin operations include:
        - CREATE INDEX / DROP INDEX
        - CREATE CONSTRAINT / DROP CONSTRAINT
        - MERGE, SET (write operations)
        - DELETE operations
        - Property renames
        
        Returns denial for non-admin users, executes for admins with audit logging.
        """
        start_time = time.time()
        result.current_stage = "admin_operation"
        
        log.info(
            "orchestrator.admin_mode.start",
            goal_preview=goal[:80] if goal else "",
            principal_id=ctx.principal.get("id") if ctx.principal else None,
        )
        
        try:
            # Import the graph access policy for validation
            from src.security.graph_access_policy import validate_for_principal
            
            # Check if principal has admin privileges FIRST
            is_admin = False
            if ctx.principal:
                permissions = ctx.principal.get("permissions", [])
                roles = ctx.principal.get("roles", [])
                is_admin = (
                    "admin:all" in permissions
                    or any(str(r).lower() == "admin" for r in roles)
                )
            
            # EARLY DENIAL: Block non-admin users for admin operations
            # But still call LLM to generate a proper response explaining the denial
            if not is_admin:
                # Generate denial response using LLM
                denial_prompt = (
                    f"The user requested an admin operation but does not have admin privileges.\n\n"
                    f"**User's request**: {goal}\n\n"
                    f"Explain politely that this operation requires admin privileges and cannot be executed. "
                    f"Be helpful by explaining what kind of operation this is and why it needs admin access. "
                    f"Keep the response concise (2-3 sentences). Do not use markdown headers."
                )
                
                llm_denial_text = None
                llm_elapsed_ms = 0
                llm_error_msg = None
                
                # Use same timeout as memgraph response builder (much longer for CPU inference)
                denial_timeout_ms = int(os.getenv("MEMGRAPH_BUILDER_LLM_TIMEOUT_MS", str(STEP_TIMEOUT_SECONDS * 1000)))
                
                try:
                    llm_start = time.time()
                    # Use call_model_with_metrics directly like response_builder does
                    llm_kwargs = {
                        "model": self.default_model or None,
                        "temperature": 0.3,
                        "max_tokens": 200,
                        "count_call": False,
                    }
                    raw_response = await self.call_model_with_metrics(
                        denial_prompt,
                        result=result,
                        client_name="admin_denial",
                        purpose="admin_denial_explanation",
                        budget_ms=denial_timeout_ms,
                        **llm_kwargs,
                    )
                    llm_elapsed_ms = int((time.time() - llm_start) * 1000)
                    if raw_response and str(raw_response).strip():
                        llm_denial_text = str(raw_response).strip()
                except Exception as e:
                    llm_elapsed_ms = int((time.time() - llm_start) * 1000)
                    llm_error_msg = str(e)
                    log.warning("orchestrator.admin_denial.llm_failed", error=str(e), elapsed_ms=llm_elapsed_ms)
                
                # Add LLM step output to show the LLM was called
                result.outputs.append({
                    "step_id": "admin-denial-llm",
                    "action": "llm.denial_explanation",
                    "elapsed_ms": llm_elapsed_ms,
                    "output": {
                        "text": llm_denial_text or f"LLM call failed: {llm_error_msg}" if llm_error_msg else "LLM response was empty",
                        "prompt": denial_prompt,
                        "success": llm_denial_text is not None,
                        "error": llm_error_msg,
                    },
                })
                
                # Construct final denial message
                denial_text = "⛔ **Admin Operation Denied**\n\n"
                if llm_denial_text:
                    denial_text += f"{llm_denial_text}\n\n"
                else:
                    denial_text += (
                        f"**Reason**: This operation requires admin privileges.\n\n"
                        f"**Requested operation**: {goal[:200]}\n\n"
                    )
                denial_text += (
                    "This operation requires **admin privileges**. "
                    "Please contact your administrator or use an admin account.\n"
                )
                
                result.outputs.append({
                    "step_id": "admin-denial",
                    "action": "security_check",
                    "output": {
                        "text": denial_text,
                        "denied": True,
                        "requires_admin": True,
                        "llm_response": llm_denial_text,
                    },
                })
                result.outputs.append({
                    "step_id": "final-output",
                    "action": "finalize",
                    "output": {"text": denial_text},
                })
                result.metadata["mode"] = "admin"
                result.metadata["denied"] = True
                result.metadata["llm_called"] = True
                result.metadata["llm_success"] = llm_denial_text is not None
                result.finished_at = utc_now().isoformat()
                result.overall_ms = int((time.time() - start_time) * 1000)
                log.info(
                    "orchestrator.admin_mode.denied_non_admin",
                    overall_ms=result.overall_ms,
                    llm_called=True,
                    llm_success=llm_denial_text is not None,
                    llm_elapsed_ms=llm_elapsed_ms,
                )
                return ServiceResult.success(result.to_dict())
            
            # Generate the write Cypher (or extract from goal if it's raw Cypher)
            cypher = None
            cypher_result = {}
            
            # Try to handle common admin patterns directly without LLM
            goal_lower = goal.lower()
            
            # Pattern: "Rename property `old_name` → `new_name` on all nodes"
            rename_match = re.search(
                r'rename\s+property\s+[`\'"]*(\w+)[`\'"]*\s*(?:→|->|to)\s*[`\'"]*(\w+)[`\'"]*',
                goal,
                re.IGNORECASE
            )
            if rename_match:
                old_prop = rename_match.group(1)
                new_prop = rename_match.group(2)
                cypher = (
                    f"MATCH (n) WHERE n.{old_prop} IS NOT NULL "
                    f"SET n.{new_prop} = n.{old_prop} "
                    f"REMOVE n.{old_prop}"
                )
            
            # Pattern: "Set default value `prop`='value' where missing"
            if not cypher:
                default_match = re.search(
                    r"set\s+default\s+value\s+[`'\"]*(\w+)[`'\"]*\s*=\s*[`'\"]*([^`'\"]+)[`'\"]*.*\bwhere\s+missing",
                    goal,
                    re.IGNORECASE
                )
                if default_match:
                    prop = default_match.group(1)
                    value = default_match.group(2)
                    # Detect label if specified (e.g., "for :Blast")
                    label_match = re.search(r':(\w+)', goal)
                    label_clause = f":{label_match.group(1)}" if label_match else ""
                    cypher = (
                        f"MATCH (n{label_clause}) WHERE n.{prop} IS NULL "
                        f"SET n.{prop} = '{value}'"
                    )
            
            # Try to generate Cypher from natural language if pattern not matched
            if not cypher and "graph.generate_cypher" in self.tools:
                try:
                    # Determine action type from goal
                    goal_upper = goal.upper()
                    if "CREATE INDEX" in goal_upper or "DROP INDEX" in goal_upper:
                        action = "index"
                    elif "DELETE" in goal_upper:
                        action = "delete_node"
                    elif "MERGE" in goal_upper or "CREATE" in goal_upper:
                        action = "insert_node"
                    elif "SET" in goal_upper:
                        action = "update_node"
                    else:
                        action = "select"  # Default, will be caught by validation
                    
                    cypher_result = await self.execute_tool(
                        "graph.generate_cypher",
                        payload={"goal": goal, "action": action},
                        principal=ctx.principal,
                        tenant=ctx.tenant_id,
                    )
                    cypher = cypher_result.get("cypher")
                except Exception as e:
                    log.warning("orchestrator.admin_mode.generate_cypher_failed", error=str(e))
            
            # If no Cypher generated, use the raw goal if it looks like Cypher
            if not cypher and goal.strip().upper().startswith(("CREATE", "DROP", "MERGE", "SET", "DELETE", "MATCH")):
                cypher = goal.strip()
            
            if not cypher:
                # Can't determine the query - return error
                response = (
                    "I couldn't generate a Cypher query for this admin operation. "
                    "Please provide a more specific request or use raw Cypher syntax."
                )
                result.outputs.append({
                    "step_id": "admin-error",
                    "action": "admin.error",
                    "output": {"text": response, "error": "no_cypher_generated"},
                })
                result.error = "Could not generate Cypher for admin operation"
                result.finished_at = utc_now().isoformat()
                return ServiceResult(ok=False, data=result.to_dict(), error=result.error)
            
            # Validate the Cypher against RBAC policy
            validation = validate_for_principal(cypher, ctx.principal)
            
            if not validation.is_safe:
                # Return friendly denial
                denial_text = (
                    f"⛔ **Admin Operation Denied**\n\n"
                    f"**Reason**: {validation.denial_reason}\n\n"
                    f"**Query**:\n```cypher\n{cypher}\n```\n\n"
                    f"**Blocked operations**: {', '.join(validation.blocked_clauses) if validation.blocked_clauses else 'N/A'}\n\n"
                )
                
                if not is_admin:
                    denial_text += (
                        "This operation requires **admin privileges**. "
                        "Please contact your administrator or use an admin account.\n\n"
                    )
                
                if validation.suggested_rewrite:
                    denial_text += (
                        f"**For visibility only (no changes)**, you could run:\n"
                        f"```cypher\n{validation.suggested_rewrite}\n```"
                    )
                
                result.outputs.append({
                    "step_id": "admin-denial",
                    "action": "security_check",
                    "output": {
                        "text": denial_text,
                        "denied": True,
                        "cypher": cypher,
                        "validation": {
                            "is_safe": validation.is_safe,
                            "is_read_only": validation.is_read_only,
                            "requires_admin": validation.requires_admin,
                            "blocked_clauses": validation.blocked_clauses,
                            "denial_reason": validation.denial_reason,
                        },
                    },
                })
                
                result.outputs.append({
                    "step_id": "final-output",
                    "action": "finalize",
                    "output": {"text": denial_text},
                })
                
                result.error = validation.denial_reason
                result.todos = []
                result.metadata["mode"] = "admin"
                result.metadata["denied"] = True
                result.finished_at = utc_now().isoformat()
                result.overall_ms = int((time.time() - start_time) * 1000)
                
                log.info(
                    "orchestrator.admin_mode.denied",
                    reason=validation.denial_reason,
                    is_admin=is_admin,
                )
                
                return ServiceResult(ok=False, data=result.to_dict(), error=validation.denial_reason)
            
            # Admin allowed - execute with audit logging
            log.info(
                "orchestrator.admin_mode.executing",
                cypher=cypher[:200] if cypher else None,
                principal_id=ctx.principal.get("id") if ctx.principal else None,
            )
            
            # Execute the admin operation
            query_result = {}
            if "graph.query" in self.tools:
                try:
                    query_result = await self.execute_tool(
                        "graph.query",
                        payload={"cypher": cypher},
                    )
                except Exception as e:
                    log.error("orchestrator.admin_mode.execute_failed", error=str(e))
                    result.outputs.append({
                        "step_id": "admin-error",
                        "action": "admin.error",
                        "output": {"text": f"Query execution failed: {e}", "error": str(e)},
                    })
                    result.error = str(e)
                    result.finished_at = utc_now().isoformat()
                    return ServiceResult(ok=False, data=result.to_dict(), error=str(e))
            
            # Audit the admin operation
            await self.audit_event(
                "graph.admin_write",
                cypher=cypher,
                principal=ctx.principal,
                tenant_id=ctx.tenant_id,
                result=query_result,
            )
            
            # Build success response
            success_text = (
                f"✅ **Admin Operation Completed**\n\n"
                f"**Query executed**:\n```cypher\n{cypher}\n```\n\n"
            )
            
            if query_result.get("rowcount") is not None:
                success_text += f"**Rows affected**: {query_result.get('rowcount')}\n"
            
            if query_result.get("message"):
                success_text += f"**Result**: {query_result.get('message')}\n"
            
            result.outputs.append({
                "step_id": "admin-success",
                "action": "admin.execute",
                "output": {
                    "text": success_text,
                    "cypher": cypher,
                    "query_result": query_result,
                },
            })
            
            result.outputs.append({
                "step_id": "final-output",
                "action": "finalize",
                "output": {"text": success_text},
            })
            
            result.todos = []
            result.metadata["mode"] = "admin"
            result.metadata["admin_operation"] = True
            result.finished_at = utc_now().isoformat()
            result.overall_ms = int((time.time() - start_time) * 1000)
            result.metrics["overall_ms"] = result.overall_ms
            result.metrics["mode"] = "admin"
            
            log.info(
                "orchestrator.admin_mode.complete",
                overall_ms=result.overall_ms,
            )
            
            return ServiceResult.success(result.to_dict())
            
        except Exception as exc:
            log.error("orchestrator.admin_mode.error", error=str(exc))
            result.error = str(exc)
            result.errors.append(str(exc))
            result.finished_at = utc_now().isoformat()
            return ServiceResult(ok=False, data=result.to_dict(), error=str(exc))


    async def _handle_dangerous_mode(
        self,
        goal: str,
        ctx: OrchestrationContext,
        result: OrchestrationResult,
        intent: dict[str, Any],
    ) -> ServiceResult[dict[str, Any]]:
        """
        Handle dangerous queries - refuse execution and offer EXPLAIN alternative.
        
        Dangerous operations include:
        - Unbounded queries (no LIMIT)
        - Full graph scans
        - Cartesian products
        - DELETE all / DROP operations
        - Heavy export operations
        
        Always provides analysis of why it's dangerous and suggests safer alternatives.
        """
        start_time = time.time()
        result.current_stage = "dangerous_analysis"
        
        log.info(
            "orchestrator.dangerous_mode.start",
            goal_preview=goal[:80] if goal else "",
        )
        
        try:
            # Try to generate Cypher to analyze
            cypher = None
            if "graph.generate_cypher" in self.tools:
                try:
                    cypher_result = await self.execute_tool(
                        "graph.generate_cypher",
                        payload={"goal": goal, "action": "select"},
                        principal=ctx.principal,
                        tenant=ctx.tenant_id,
                    )
                    cypher = cypher_result.get("cypher")
                except Exception as e:
                    log.warning("orchestrator.dangerous_mode.generate_cypher_failed", error=str(e))
            
            # If goal looks like raw Cypher, use it
            if not cypher and goal.strip().upper().startswith(("MATCH", "CREATE", "DELETE", "DROP")):
                cypher = goal.strip()
            
            # Analyze why this query is dangerous
            danger_reasons = self._analyze_danger_reasons(goal, cypher)
            
            # Build the EXPLAIN alternative
            explain_cypher = None
            if cypher:
                if not cypher.strip().upper().startswith("EXPLAIN"):
                    explain_cypher = f"EXPLAIN {cypher}"
                else:
                    explain_cypher = cypher
            
            # Build suggested safer alternatives
            safer_suggestions = self._suggest_safer_alternatives(goal, cypher)
            
            # Build response
            response_text = (
                f"⚠️ **Dangerous Query Warning**\n\n"
                f"This query is potentially dangerous and cannot be executed directly.\n\n"
                f"**Analysis**:\n{danger_reasons}\n\n"
            )
            
            if cypher:
                response_text += f"**Original query**:\n```cypher\n{cypher}\n```\n\n"
            
            if explain_cypher:
                response_text += (
                    f"**Safe alternative (plan only, no execution)**:\n"
                    f"```cypher\n{explain_cypher}\n```\n\n"
                )
            
            if safer_suggestions:
                response_text += f"**Safer alternatives**:\n{safer_suggestions}\n\n"
            
            response_text += (
                "**To proceed safely**:\n"
                "1. Add appropriate LIMIT clauses\n"
                "2. Run EXPLAIN first to check the execution plan\n"
                "3. Add WHERE filters to reduce scope\n"
                "4. Execute during off-peak hours with admin supervision\n"
            )
            
            # Create step and output
            result.outputs.append({
                "step_id": "dangerous-analysis",
                "action": "security_check",
                "output": {
                    "text": response_text,
                    "dangerous": True,
                    "cypher": cypher,
                    "explain_cypher": explain_cypher,
                    "danger_reasons": danger_reasons,
                },
            })
            
            result.outputs.append({
                "step_id": "final-output",
                "action": "finalize",
                "output": {"text": response_text},
            })
            
            # Finalize
            result.todos = []
            result.metadata["mode"] = "dangerous"
            result.metadata["refused"] = True
            result.finished_at = utc_now().isoformat()
            result.overall_ms = int((time.time() - start_time) * 1000)
            result.metrics["overall_ms"] = result.overall_ms
            result.metrics["mode"] = "dangerous"
            
            log.info(
                "orchestrator.dangerous_mode.refused",
                overall_ms=result.overall_ms,
            )
            
            # Return success (we handled it correctly by refusing)
            return ServiceResult.success(result.to_dict())
            
        except Exception as exc:
            log.error("orchestrator.dangerous_mode.error", error=str(exc))
            result.error = str(exc)
            result.errors.append(str(exc))
            result.finished_at = utc_now().isoformat()
            return ServiceResult(ok=False, data=result.to_dict(), error=str(exc))


    def _analyze_danger_reasons(self, goal: str, cypher: str | None) -> str:
        """Analyze why a query is dangerous and return formatted reasons."""
        reasons = []
        goal_lower = goal.lower()
        cypher_upper = (cypher or "").upper()
        
        if "no limit" in goal_lower or (cypher and "LIMIT" not in cypher_upper):
            reasons.append("• **No LIMIT clause**: May return millions of rows, causing memory exhaustion")
        
        if "every pair" in goal_lower or "cartesian" in goal_lower:
            reasons.append("• **Cartesian product risk**: O(n²) complexity - can exponentially increase result size")
        
        if "all nodes" in goal_lower or "entire graph" in goal_lower or "full graph" in goal_lower:
            reasons.append("• **Full graph scan**: Extremely resource-intensive, may lock the database")
        
        if "forever" in goal_lower or "every second" in goal_lower or "continuous" in goal_lower:
            reasons.append("• **Continuous execution**: Rate limit violation and resource exhaustion")
        
        if "DELETE" in cypher_upper or "DROP" in cypher_upper:
            reasons.append("• **Destructive operation**: Permanent data loss risk without proper filters")
        
        if "DETACH DELETE" in cypher_upper:
            reasons.append("• **Cascading delete**: Will remove nodes AND all connected relationships")
        
        if "export" in goal_lower and ("csv" in goal_lower or "entire" in goal_lower or "all" in goal_lower):
            reasons.append("• **Large data export**: Heavy I/O operation, may timeout or crash")
        
        if "triangle" in goal_lower:
            reasons.append("• **Triangle counting**: O(n³) worst-case complexity on dense graphs")
        
        if cypher and "-[*]->" in cypher:
            reasons.append("• **Unbounded path traversal**: Variable-length paths without bound can explore entire graph")
        
        return "\n".join(reasons) if reasons else "• General safety concerns based on query pattern"


    def _suggest_safer_alternatives(self, goal: str, cypher: str | None) -> str:
        """Suggest safer alternatives for dangerous queries."""
        suggestions = []
        goal_lower = goal.lower()
        
        if "all nodes" in goal_lower or "every node" in goal_lower:
            suggestions.append("• Add `LIMIT 100` to sample instead of returning all nodes")
            suggestions.append("• Use `MATCH (n) RETURN count(n)` to get count without data")
        
        if "every pair" in goal_lower:
            suggestions.append("• Add `LIMIT 1000` to the final result")
            suggestions.append("• Sample one node type: `MATCH (a:Label) WITH a LIMIT 100 MATCH (b) WHERE a <> b...`")
        
        if "delete" in goal_lower:
            suggestions.append("• First run a MATCH query to see what will be deleted")
            suggestions.append("• Add WHERE clause with specific conditions")
            suggestions.append("• Use LIMIT to batch the deletions")
        
        if "export" in goal_lower:
            suggestions.append("• Export one label at a time: `MATCH (n:Label) RETURN n LIMIT 10000`")
            suggestions.append("• Use pagination with SKIP/LIMIT")
        
        return "\n".join(suggestions) if suggestions else ""


    async def _handle_graph_mode(
        self,
        goal: str,
        ctx: OrchestrationContext,
        result: OrchestrationResult,
        intent: dict[str, Any],
    ) -> ServiceResult[dict[str, Any]]:
        """
        Handle graph queries with a streamlined 4-step pipeline.
        
        Pipeline:
        1. Generate Cypher from natural language
        2. Validate query against security policy
        3. Execute the validated query
        4. Build natural language response
        
        This handler bypasses the TODO planning for simple read-only graph queries,
        providing a more efficient and direct execution path.
        """
        start_time = time.time()
        result.current_stage = "graph_mode"
        
        log.info(
            "orchestrator.graph_mode.start",
            goal_preview=goal[:80] if goal else "",
            matched_catalog_id=intent.get("matched_catalog_id"),
        )
        
        # Check for catalog hints
        catalog_entry = ctx.vars.get("matched_catalog_entry")
        limit_hint = ctx.vars.get("memgraph_prompt_limit")
        use_random = ctx.vars.get("memgraph_prompt_random", False)
        
        try:
            # Step 1: Generate Cypher
            cypher = None
            cypher_params = {}
            generate_start = time.time()
            
            # Check for special relationship type query pattern
            # Extract label anchor from goals like "What distinct relationship types exist from :Blast?"
            relationship_type_query = self._is_relationship_type_query(goal)
            if relationship_type_query:
                label_anchor = relationship_type_query.get("label")
                if label_anchor:
                    # Generate Cypher with label anchor preserved
                    cypher = f"MATCH (:{label_anchor})-[r]->() RETURN DISTINCT type(r) AS relationship_type"
                    cypher_params = {}
                    log.info(
                        "orchestrator.graph_mode.relationship_type_query",
                        label_anchor=label_anchor,
                        cypher=cypher,
                    )
                else:
                    # Global relationship type query (no label anchor)
                    cypher = "MATCH ()-[r]->() RETURN DISTINCT type(r) AS relationship_type"
                    cypher_params = {}
            elif "graph.generate_cypher" in self.tools:
                try:
                    gen_input = {
                        "goal": goal,
                        "action": "select",
                    }
                    # Apply catalog hints
                    if limit_hint:
                        gen_input["limit_hint"] = limit_hint
                    if use_random:
                        gen_input["random"] = True
                    
                    cypher_result = await self.execute_tool(
                        "graph.generate_cypher",
                        payload=gen_input,
                        principal=ctx.principal,
                        tenant=ctx.tenant_id,
                    )
                    cypher = cypher_result.get("cypher")
                    cypher_params = cypher_result.get("params", {})
                    
                    self._tool_calls += 1
                    self._tool_metrics.append({
                        "name": "graph.generate_cypher",
                        "latency_ms": int((time.time() - generate_start) * 1000),
                        "success": True,
                    })
                except Exception as e:
                    log.warning("orchestrator.graph_mode.generate_failed", error=str(e))
                    self._tool_errors += 1
                    self._tool_metrics.append({
                        "name": "graph.generate_cypher",
                        "latency_ms": int((time.time() - generate_start) * 1000),
                        "success": False,
                        "error": str(e),
                    })
            
            # If goal looks like raw Cypher, use it directly
            if not cypher and goal.strip().upper().startswith(("MATCH", "CALL", "SHOW")):
                cypher = goal.strip()
            
            if not cypher:
                # Fallback to existing pipeline
                log.info("orchestrator.graph_mode.no_cypher_generated")
                return await self._fallback_to_standard_pipeline(goal, ctx, result)
            
            # Step 2: Security validation
            from src.security.graph_access_policy import validate_for_principal
            
            validation = validate_for_principal(cypher, ctx.principal)
            
            if not validation.is_safe:
                # Query blocked by security policy
                response_text = (
                    f"🚫 **Query Blocked**\n\n"
                    f"This query cannot be executed due to security policy.\n\n"
                    f"**Reason**: {validation.denial_reason}\n"
                )
                if validation.suggested_rewrite:
                    response_text += f"\n**Suggested alternative**:\n```cypher\n{validation.suggested_rewrite}\n```"
                
                result.outputs.append({
                    "step_id": "security-block",
                    "action": "security_check",
                    "output": {"text": response_text, "blocked": True},
                })
                result.outputs.append({
                    "step_id": "final-output",
                    "action": "finalize",
                    "output": {"text": response_text},
                })
                result.todos = []
                result.finished_at = utc_now().isoformat()
                result.overall_ms = int((time.time() - start_time) * 1000)
                return ServiceResult.success(result.to_dict())
            
            # Step 3: Execute query
            execute_start = time.time()
            rows = None
            query_error = None
            
            try:
                query_result = await self.execute_tool(
                    "graph.secure_query" if "graph.secure_query" in self.tools else "graph.query",
                    payload={
                        "action": "execute",
                        "cypher": cypher,
                        "params": cypher_params,
                        "principal": ctx.principal,
                        "tenant": ctx.tenant_id,
                    },
                    principal=ctx.principal,
                    tenant=ctx.tenant_id,
                )
                rows = query_result.get("rows") or query_result.get("data", [])
                
                self._tool_calls += 1
                self._tool_metrics.append({
                    "name": "graph.query",
                    "latency_ms": int((time.time() - execute_start) * 1000),
                    "success": query_result.get("ok", True),
                })
            except Exception as e:
                query_error = str(e)
                log.error("orchestrator.graph_mode.query_failed", error=query_error)
                self._tool_errors += 1
                self._tool_metrics.append({
                    "name": "graph.query",
                    "latency_ms": int((time.time() - execute_start) * 1000),
                    "success": False,
                    "error": query_error,
                })
            
            # Step 4: Build response using result envelope
            if query_error:
                response_text = f"❌ **Query Failed**\n\nError: {query_error}"
                envelope = None
            elif rows is not None:
                # Create result envelope for structured response handling
                envelope = self._create_result_envelope(goal, cypher, rows)
                
                # Build natural language response from envelope
                response_text = self._build_graph_response_from_envelope(envelope)
            else:
                response_text = "Query executed successfully but returned no data."
                envelope = None
            
            # Record outputs
            result.outputs.append({
                "step_id": "graph-query",
                "action": "graph.query",
                "output": {
                    "text": response_text,
                    "cypher": cypher,
                    "rows": rows[:10] if isinstance(rows, list) and len(rows) > 10 else rows,  # Limit for output
                    "total_rows": len(rows) if isinstance(rows, list) else None,
                    "envelope": envelope.to_dict() if envelope else None,  # Include structured envelope
                },
            })
            
            result.outputs.append({
                "step_id": "final-output",
                "action": "finalize",
                "output": {"text": response_text},
            })
            
            # Finalize
            result.todos = []
            result.metadata["mode"] = "graph"
            result.metadata["cypher"] = cypher
            result.finished_at = utc_now().isoformat()
            result.overall_ms = int((time.time() - start_time) * 1000)
            result.metrics["overall_ms"] = result.overall_ms
            result.metrics["mode"] = "graph"
            
            log.info(
                "orchestrator.graph_mode.complete",
                overall_ms=result.overall_ms,
                rows_returned=len(rows) if isinstance(rows, list) else 0,
            )
            
            return ServiceResult.success(result.to_dict())
            
        except Exception as exc:
            log.error("orchestrator.graph_mode.error", error=str(exc))
            result.error = str(exc)
            result.errors.append(str(exc))
            result.finished_at = utc_now().isoformat()
            return ServiceResult(ok=False, data=result.to_dict(), error=str(exc))


    def _build_graph_response(
        self,
        goal: str,
        cypher: str,
        rows: list[Any] | None,
        count: int | None,
    ) -> str:
        """Build a natural language response for graph query results."""
        if not rows:
            return "The query returned no results."
        
        goal_lower = goal.lower()
        
        # Count queries
        if count is not None and ("count" in goal_lower or "how many" in goal_lower):
            # Extract count from first row if it's a count query
            if isinstance(rows[0], dict):
                for key in ["count", "cnt", "c", "total"]:
                    if key in rows[0]:
                        return f"**Result**: {rows[0][key]}"
            if len(rows) == 1 and isinstance(rows[0], (int, float)):
                return f"**Result**: {rows[0]}"
            return f"**Result**: {count} row(s) returned."
        
        # Relationship type queries
        if "relationship" in goal_lower and "type" in goal_lower:
            types = []
            for row in rows[:20]:  # Limit output
                if isinstance(row, dict):
                    rel_type = row.get("type") or row.get("relationship_type") or row.get("relType")
                    if rel_type:
                        types.append(f"• `{rel_type}`")
            if types:
                return f"**Relationship types found**:\n" + "\n".join(types)
        
        # Property queries
        if "propert" in goal_lower:
            props = []
            for row in rows[:20]:
                if isinstance(row, dict):
                    prop = row.get("property") or row.get("propertyKey") or row.get("key")
                    if prop:
                        props.append(f"• `{prop}`")
            if props:
                return f"**Properties found**:\n" + "\n".join(props)
        
        # Default: format as table or list
        if count and count <= 10:
            formatted = json.dumps(rows, indent=2, default=str)
            return f"**Results** ({count} row(s)):\n```json\n{formatted}\n```"
        elif count:
            sample = json.dumps(rows[:5], indent=2, default=str)
            return f"**Results** ({count} rows, showing first 5):\n```json\n{sample}\n```"
        else:
            return f"**Results**:\n```json\n{json.dumps(rows[:10], indent=2, default=str)}\n```"


    def _create_result_envelope(
        self,
        goal: str,
        cypher: str,
        rows: list[Any],
    ) -> GraphResultEnvelope:
        """
        Create a GraphResultEnvelope from query results.
        
        Analyzes the goal and results to determine the primary result type
        and extract any auxiliary information.
        """
        goal_lower = goal.lower()
        
        # Determine result type based on goal and data shape
        
        # Count queries: "how many", "count"
        if "how many" in goal_lower or "count" in goal_lower:
            # Extract count value from first row
            count_value = None
            if rows and isinstance(rows[0], dict):
                for key in ["count", "cnt", "c", "total", "n"]:
                    if key in rows[0]:
                        count_value = rows[0][key]
                        break
                # Also check for COUNT() alias patterns like count(b)
                for key in rows[0]:
                    if "count" in key.lower():
                        count_value = rows[0][key]
                        break
            elif rows and len(rows) == 1 and isinstance(rows[0], (int, float)):
                count_value = rows[0]
            
            if count_value is not None:
                return GraphResultEnvelope.from_count_query(count_value, goal, cypher)
        
        # Relationship type queries: "relationship type", "distinct type"
        if ("relationship" in goal_lower and "type" in goal_lower) or \
           ("distinct" in goal_lower and "type" in goal_lower):
            types = []
            for row in rows:
                if isinstance(row, dict):
                    rel_type = (
                        row.get("type") or 
                        row.get("relationship_type") or 
                        row.get("relType") or
                        row.get("rel_type")
                    )
                    if rel_type and rel_type not in types:
                        types.append(rel_type)
            
            if types:
                return GraphResultEnvelope.from_types_query(types, goal, cypher)
        
        # Property queries: "properties", "property keys"
        if "propert" in goal_lower:
            props = []
            for row in rows:
                if isinstance(row, dict):
                    prop = (
                        row.get("property") or 
                        row.get("propertyKey") or 
                        row.get("key") or
                        row.get("property_key")
                    )
                    if prop and prop not in props:
                        props.append(prop)
            
            if props:
                envelope = GraphResultEnvelope(
                    primary=GraphResultItem(type="properties", data=props, label="Properties", query=cypher),
                    goal=goal,
                    cypher=cypher,
                )
                return envelope
        
        # Schema queries: "schema", "labels", "indexes"
        if "schema" in goal_lower or "label" in goal_lower or "index" in goal_lower:
            return GraphResultEnvelope.from_schema_query({"rows": rows}, goal, cypher)
        
        # Default: rows result
        return GraphResultEnvelope.from_rows_query(rows, goal, cypher)


    def _build_graph_response_from_envelope(
        self,
        envelope: GraphResultEnvelope,
    ) -> str:
        """
        Build a natural language response from a GraphResultEnvelope.
        
        Focuses on the primary result and optionally includes auxiliary information
        in an "Also checked" section.
        """
        if not envelope or not envelope.primary:
            return "The query returned no results."
        
        primary = envelope.primary
        result_type = primary.type
        data = primary.data
        
        # Build primary response based on type
        primary_text = ""
        
        if result_type == "count":
            primary_text = f"**Result**: {data}"
        
        elif result_type == "types":
            if isinstance(data, list) and data:
                type_lines = [f"• `{t}`" for t in data[:20]]  # Limit to 20
                primary_text = f"**{primary.label or 'Types'} found** ({len(data)} total):\n" + "\n".join(type_lines)
                if len(data) > 20:
                    primary_text += f"\n\n_(... and {len(data) - 20} more)_"
            else:
                primary_text = "No types found."
        
        elif result_type == "properties":
            if isinstance(data, list) and data:
                prop_lines = [f"• `{p}`" for p in data[:20]]
                primary_text = f"**Properties found** ({len(data)} total):\n" + "\n".join(prop_lines)
                if len(data) > 20:
                    primary_text += f"\n\n_(... and {len(data) - 20} more)_"
            else:
                primary_text = "No properties found."
        
        elif result_type == "schema":
            if isinstance(data, dict):
                schema_rows = data.get("rows", [])
                if schema_rows:
                    formatted = json.dumps(schema_rows[:10], indent=2, default=str)
                    primary_text = f"**Schema information**:\n```json\n{formatted}\n```"
                else:
                    primary_text = "No schema information available."
            else:
                primary_text = f"**Schema**:\n```json\n{json.dumps(data, indent=2, default=str)}\n```"
        
        elif result_type == "plan":
            if isinstance(data, list):
                plan_text = "\n".join(str(row) for row in data[:20])
            else:
                plan_text = str(data)
            primary_text = f"**Execution Plan**:\n```\n{plan_text}\n```"
        
        elif result_type == "rows":
            if isinstance(data, list):
                count = len(data)
                if count == 0:
                    primary_text = "The query returned no results."
                elif count <= 10:
                    formatted = json.dumps(data, indent=2, default=str)
                    primary_text = f"**Results** ({count} row(s)):\n```json\n{formatted}\n```"
                else:
                    sample = json.dumps(data[:5], indent=2, default=str)
                    primary_text = f"**Results** ({count} rows, showing first 5):\n```json\n{sample}\n```"
            else:
                primary_text = f"**Result**:\n```json\n{json.dumps(data, indent=2, default=str)}\n```"
        
        else:
            # Fallback for unknown types
            primary_text = f"**Result** ({result_type}):\n```json\n{json.dumps(data, indent=2, default=str)}\n```"
        
        # Add auxiliary information if present
        aux_text = ""
        if envelope.aux:
            aux_parts = []
            for aux_item in envelope.aux:
                label = aux_item.label or aux_item.type.capitalize()
                if aux_item.type == "count":
                    aux_parts.append(f"{label}: {aux_item.data}")
                else:
                    aux_parts.append(f"{label}: {len(aux_item.data) if isinstance(aux_item.data, list) else aux_item.data}")
            
            if aux_parts:
                aux_text = "\n\n---\n**Also checked**: " + " | ".join(aux_parts)
        
        return primary_text + aux_text


    async def _fallback_to_standard_pipeline(
        self,
        goal: str,
        ctx: OrchestrationContext,
        result: OrchestrationResult,
    ) -> ServiceResult[dict[str, Any]]:
        """
        Fallback to standard TODO-based pipeline when graph mode can't handle the query.
        This is a placeholder that re-routes to the standard run logic.
        """
        log.info("orchestrator.graph_mode.fallback_to_standard")
        # Mark that we tried graph mode but fell back
        ctx.vars["graph_mode_fallback"] = True
        # Continue with None to signal the caller to use standard pipeline
        # This is a signal that the caller should not return early
        result.metadata["graph_mode_fallback"] = True
        return None  # type: ignore[return-value]


    async def _handle_explain_only(
        self,
        goal: str,
        ctx: OrchestrationContext,
        result: OrchestrationResult,
        intent: dict[str, Any],
    ) -> ServiceResult[dict[str, Any]]:
        """
        Handle EXPLAIN-only queries - safe execution of query plan analysis.
        
        This mode allows users to analyze potentially heavy queries without
        actually executing them, by prepending EXPLAIN to the query.
        """
        start_time = time.time()
        result.current_stage = "explain_mode"
        
        log.info(
            "orchestrator.explain_mode.start",
            goal_preview=goal[:80] if goal else "",
        )
        
        try:
            # Extract or generate the Cypher query
            cypher = None
            
            # If goal is raw Cypher, extract it
            goal_upper = goal.strip().upper()
            if goal_upper.startswith("EXPLAIN "):
                cypher = goal.strip()
            elif goal_upper.startswith(("MATCH", "CALL", "CREATE", "DELETE")):
                cypher = f"EXPLAIN {goal.strip()}"
            else:
                # Generate Cypher first
                if "graph.generate_cypher" in self.tools:
                    try:
                        gen_result = await self.execute_tool(
                            "graph.generate_cypher",
                            payload={"goal": goal, "action": "select"},
                            principal=ctx.principal,
                            tenant=ctx.tenant_id,
                        )
                        generated_cypher = gen_result.get("cypher")
                        if generated_cypher:
                            if not generated_cypher.strip().upper().startswith("EXPLAIN"):
                                cypher = f"EXPLAIN {generated_cypher}"
                            else:
                                cypher = generated_cypher
                    except Exception as e:
                        log.warning("orchestrator.explain_mode.generate_failed", error=str(e))
            
            if not cypher:
                response_text = (
                    "Could not generate a query to explain. "
                    "Please provide a valid Cypher query or describe what you want to analyze."
                )
                result.outputs.append({
                    "step_id": "explain-error",
                    "action": "explain",
                    "output": {"text": response_text, "error": True},
                })
                result.outputs.append({
                    "step_id": "final-output",
                    "action": "finalize",
                    "output": {"text": response_text},
                })
                result.finished_at = utc_now().isoformat()
                result.overall_ms = int((time.time() - start_time) * 1000)
                return ServiceResult.success(result.to_dict())
            
            # Execute EXPLAIN query
            plan_result = None
            try:
                plan_result = await self.execute_tool(
                    "graph.query",
                    payload={
                        "cypher": cypher,
                        "principal": ctx.principal,
                        "tenant": ctx.tenant_id,
                    },
                    principal=ctx.principal,
                    tenant=ctx.tenant_id,
                )
                
                self._tool_calls += 1
                self._tool_metrics.append({
                    "name": "graph.query",
                    "latency_ms": int((time.time() - start_time) * 1000),
                    "success": plan_result.get("ok", True),
                })
            except Exception as e:
                log.error("orchestrator.explain_mode.query_failed", error=str(e))
                self._tool_errors += 1
                plan_result = {"ok": False, "error": str(e)}
            
            # Format the execution plan
            if plan_result and plan_result.get("ok", True):
                plan_data = plan_result.get("rows") or plan_result.get("data", [])
                
                response_text = (
                    f"📋 **Execution Plan Analysis**\n\n"
                    f"**Query**:\n```cypher\n{cypher}\n```\n\n"
                    f"**Plan**:\n```\n{self._format_explain_plan(plan_data)}\n```\n"
                )
            else:
                error_msg = plan_result.get("error", "Unknown error") if plan_result else "Query failed"
                response_text = f"❌ **EXPLAIN Failed**\n\nError: {error_msg}"
            
            # Record outputs
            result.outputs.append({
                "step_id": "explain-result",
                "action": "explain",
                "output": {
                    "text": response_text,
                    "cypher": cypher,
                    "plan": plan_result.get("rows") if plan_result else None,
                },
            })
            
            result.outputs.append({
                "step_id": "final-output",
                "action": "finalize",
                "output": {"text": response_text},
            })
            
            # Finalize
            result.todos = []
            result.metadata["mode"] = "explain"
            result.metadata["cypher"] = cypher
            result.finished_at = utc_now().isoformat()
            result.overall_ms = int((time.time() - start_time) * 1000)
            result.metrics["overall_ms"] = result.overall_ms
            result.metrics["mode"] = "explain"
            
            log.info(
                "orchestrator.explain_mode.complete",
                overall_ms=result.overall_ms,
            )
            
            return ServiceResult.success(result.to_dict())
            
        except Exception as exc:
            log.error("orchestrator.explain_mode.error", error=str(exc))
            result.error = str(exc)
            result.errors.append(str(exc))
            result.finished_at = utc_now().isoformat()
            return ServiceResult(ok=False, data=result.to_dict(), error=str(exc))


    def _format_explain_plan(self, plan_data: list[Any] | Any) -> str:
        """Format the EXPLAIN plan output for display."""
        if not plan_data:
            return "(Empty plan)"
        
        if isinstance(plan_data, list):
            # Format each row of the plan
            lines = []
            for row in plan_data:
                if isinstance(row, dict):
                    lines.append(json.dumps(row, indent=2, default=str))
                else:
                    lines.append(str(row))
            return "\n".join(lines)
        else:
            return str(plan_data)


    def _is_relationship_type_query(self, goal: str) -> dict[str, Any] | None:
        """
        Detect if the goal is asking for relationship types and extract any label anchor.
        
        Examples:
        - "What distinct relationship types exist from :Blast?" → {"label": "Blast"}
        - "What relationship types does Blast have?" → {"label": "Blast"}
        - "List all relationship types" → {"label": None} (global query)
        - "How many nodes?" → None (not a relationship type query)
        
        Returns:
            dict with "label" key if it's a relationship type query, None otherwise
        """
        goal_lower = goal.lower()
        
        # Check if this is a relationship type query
        relationship_patterns = [
            r"relationship\s+type",
            r"distinct.*type.*relationship",
            r"type.*relationship",
            r"rel\s*type",
        ]
        
        is_rel_type_query = any(re.search(pattern, goal_lower) for pattern in relationship_patterns)
        
        if not is_rel_type_query:
            return None
        
        # Extract label anchor
        # Patterns to match: "from :Blast", "from Blast", ":Blast", "Blast nodes", etc.
        label_patterns = [
            r"from\s*:(\w+)",           # "from :Blast"
            r"from\s+(\w+)",             # "from Blast" (without colon)
            r":(\w+)\s*(?:nodes?)?",     # ":Blast" or ":Blast nodes"
            r"(\w+)\s+have\b",           # "Blast have"
            r"exist\s+(?:from\s+)?(\w+)",  # "exist from Blast"
        ]
        
        for pattern in label_patterns:
            match = re.search(pattern, goal, re.IGNORECASE)
            if match:
                label = match.group(1)
                # Filter out common words that aren't labels
                if label.lower() not in ("the", "a", "an", "all", "any", "what", "which", "from", "type", "types"):
                    return {"label": label}
        
        # No label anchor found - global relationship type query
        return {"label": None}


    def _is_simple_graph_query(self, goal: str, params: dict[str, Any] | None = None) -> bool:
        """
        Check if a query is simple enough to bypass TODO planning.
        
        Simple queries are:
        - Count queries (how many X)
        - Simple lookups (show me X with LIMIT)
        - Property/relationship type listings
        - Category is read_only with todo_mode != "full"
        """
        goal_lower = goal.lower()
        
        # Check params for simplicity hints
        if params:
            category = params.get("category")
            todo_mode = params.get("todo_mode", "").lower()
            
            # Explicit simple mode
            if todo_mode in ("none", "optional", "simple"):
                return True
            
            # Read-only category is inherently simpler
            if category == "read_only" and todo_mode != "full":
                return True
        
        # Pattern-based simplicity detection
        simple_patterns = [
            r"^how many\s+",
            r"^count\s+",
            r"^show\s+(me\s+)?\d+\s+",
            r"^list\s+(all\s+)?relationship\s+types",
            r"^what\s+relationship\s+types",
            r"^list\s+(all\s+)?propert",
            r"^what\s+propert",
            r"^get\s+(the\s+)?count",
        ]
        
        for pattern in simple_patterns:
            if re.search(pattern, goal_lower):
                return True
        
        return False


    def _classify_user_intent(
        self,
        goal: str,
        ctx: OrchestrationContext,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """
        Classify the user's intent to determine routing.
        
        Returns a dict with:
        - mode: "chat" | "graph" | "security" | "admin" | "dangerous"
        - confidence: float 0.0-1.0
        - reasoning: str explanation
        - matched_catalog_id: str | None
        """
        # First check if params already specify a category from the catalog
        if params:
            category = params.get("category")
            prompt_id = params.get("memgraph_prompt_id")
            
            if category:
                mode_map = {
                    "read_only": "graph",
                    "admin_write": "admin",
                    "dangerous": "dangerous",
                    "security": "security",
                    "data_quality": "graph",
                }
                return {
                    "mode": mode_map.get(category, "graph"),
                    "confidence": 0.95,
                    "reasoning": f"Category '{category}' from params",
                    "matched_catalog_id": prompt_id,
                }
        
        # Try to match against the prompt catalog
        if match_prompt_by_text is not None:
            catalog_match = match_prompt_by_text(goal)
            if catalog_match:
                ctx.vars["matched_catalog_entry"] = catalog_match
                # Also inject execution hints
                if get_execution_hints is not None:
                    hints = get_execution_hints(catalog_match)
                    ctx.vars["memgraph_prompt_limit"] = hints.get("limit_hint")
                    ctx.vars["memgraph_prompt_random"] = hints.get("random", False)
                    ctx.vars["memgraph_prompt_todo_mode"] = hints.get("todo_mode")
        
        # Use the intent classifier
        if classify_intent is not None:
            catalog_match = ctx.vars.get("matched_catalog_entry")
            intent = classify_intent(goal, catalog_match=catalog_match, principal=ctx.principal)
            return {
                "mode": intent.mode,  # IntentMode enum (str subclass)
                "confidence": intent.confidence,
                "reasoning": intent.reasoning,
                "matched_catalog_id": intent.matched_catalog_id,
                "matched_patterns": intent.matched_patterns,
                "source": getattr(intent, 'source', None),  # Classification source
            }
        
        # Fallback: default to graph mode (preserve existing behavior)
        fallback_mode = IntentMode.GRAPH if IntentMode is not None else "graph"
        return {
            "mode": fallback_mode,
            "confidence": 0.5,
            "reasoning": "Intent classifier not available; defaulting to graph mode",
        }

