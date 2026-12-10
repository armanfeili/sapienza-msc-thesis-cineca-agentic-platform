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


class OrchestratorLLMMixin:
    def resolve_client_for_step(self, step: Step, ctx: OrchestrationContext) -> str | None:
        """Resolution priority (highest->lowest):
        - explicit step.meta.assignee
        - session/tenant overrides in ctx.vars (llm_preferences mapping)
        - global tool preference from settings (tool_preferences)
        - main_llm_name (first connected client)
        Returns client name or None.
        """
        # 1. explicit assignee
        try:
            assignee = (step.meta or {}).get("assignee") or (step.input or {}).get("assignee")
            if assignee:
                return str(assignee)
        except Exception:
            pass

        # 2. tenant-scoped main (cache -> memgraph)
        try:
            tenant_id = getattr(ctx, "tenant_id", None) or (ctx.vars or {}).get("tenant_id")
            if tenant_id:
                try:
                    from db.redis_cache.client import cache_get

                    cached = cache_get(f"tenant:{tenant_id}:main_llm")
                    if cached:
                        return str(cached)
                except Exception:
                    pass
                # Fallback to Memgraph stored TenantLLM marked as main
                try:
                    from src.adapters.db_memgraph import query

                    rows = query(
                        "MATCH (t:TenantLLM {tenant_id:$tid}) WHERE t.is_main = true RETURN t.name AS name LIMIT 1",
                        {"tid": tenant_id},
                    )
                    if rows:
                        r = rows[0]
                        if r and r.get("name"):
                            # Cache the result for faster future lookup
                            try:
                                from db.redis_cache.client import cache_set

                                cache_set(f"tenant:{tenant_id}:main_llm", r.get("name"), ex=86400)
                            except Exception:
                                pass
                            return str(r.get("name"))
                except Exception:
                    pass

        except Exception:
            pass

        # 3. session/tenant overrides
        try:
            prefs = (ctx.vars or {}).get("llm_preferences") or {}
            if isinstance(prefs, dict):
                # prefer mapping keyed by tool/action
                pref = prefs.get(step.action) or prefs.get(step.id)
                if pref:
                    return str(pref)
        except Exception:
            pass

        # 3. global tool preference from settings
        try:
            if hasattr(self, "tool_preferences") and self.tool_preferences:
                pref = self.tool_preferences.get(step.action) or self.tool_preferences.get(step.id)
                if pref:
                    return str(pref)
        except Exception:
            pass

        # 4. default main
        return getattr(self, "main_llm_name", None)


    async def call_model_on(self, client_name: str, prompt: str, **kwargs: Any) -> str:
        # Increment LLM call counter (unless explicitly disabled for planning/warmup)
        count_call = kwargs.pop("count_call", True)
        if count_call:
            self.llm_call_count += 1
        
        # Apply default max_tokens if not provided
        if "max_tokens" not in kwargs:
            kwargs["max_tokens"] = self.llm_max_tokens
        
        if client_name not in self.llm_clients:
            # Fallback to main
            main = getattr(self, "main_llm_name", None)
            if main and main in self.llm_clients:
                log.warning("orchestrator.llm_client_missing_fallback", missing=client_name, fallback=main)
                client_name = main
            else:
                raise ServiceError(f"LLM client not configured: {client_name}")
        client = self.llm_clients[client_name]
        try:
            # Preserve previous behavior for async/sync
            if hasattr(client, "complete") and asyncio.iscoroutinefunction(client.complete):  # type: ignore[attr-defined]
                text = await client.complete(prompt=prompt, **kwargs)  # type: ignore[arg-type]
            elif hasattr(client, "complete"):
                text = await _call_maybe_async(client.complete, prompt=prompt, **kwargs)  # type: ignore[attr-defined]
            elif hasattr(client, "generate"):
                text = await _call_maybe_async(client.generate, prompt=prompt, **kwargs)
            else:
                raise ServiceError("LLM client does not expose 'complete' or 'generate'")
            return str(text)
        except Exception as exc:
            log.error(
                "orchestrator.llm_call_failed",
                client=client_name,
                error=str(exc),
                error_type=type(exc).__name__,
                prompt_length=len(prompt) if prompt else 0,
                model=getattr(client, "model", "unknown"),
            )
            # Attempt fallback to main (if different)
            main = getattr(self, "main_llm_name", None)
            if main and main != client_name and main in self.llm_clients:
                try:
                    log.info("orchestrator.llm_fallback_to_main", failed=client_name, fallback=main)
                    return await self.call_model_on(main, prompt, **kwargs)
                except Exception as fallback_exc:
                    log.error("orchestrator.llm_fallback_failed", fallback=main, error=str(fallback_exc))
                    pass
            raise


    @retry(
        wait=wait_exponential(multiplier=0.5, min=1, max=8),
        stop=stop_after_attempt(3),
        retry=retry_if_exception_type((ConnectionError, httpx.ConnectError, httpx.ReadError)),
        reraise=True,
    )
    async def call_model(self, prompt: str, **kwargs: Any) -> str | dict[str, Any]:
        """
        Call LLM and optionally return usage data.
        
        Args:
            prompt: The prompt text
            count_call: Whether to increment llm_call_count (default: True)
                       Set to False for planning/warmup calls that shouldn't count toward execution
            timeout: Optional timeout in seconds for this specific LLM call (overrides default)
            **kwargs: Additional LLM parameters
        
        Returns:
            str: The completion text (for backward compatibility)
            dict: Full response including text and usage (when return_usage=True in kwargs)
        """
        # Increment LLM call counter (unless explicitly disabled for planning/warmup)
        count_call = kwargs.pop("count_call", True)
        if count_call:
            self.llm_call_count += 1
        
        # Apply default max_tokens if not provided
        if "max_tokens" not in kwargs:
            kwargs["max_tokens"] = self.llm_max_tokens
        
        # Extract timeout override (allow per-call timeout configuration)
        call_timeout = kwargs.pop("timeout_seconds", None)
        legacy_timeout = kwargs.pop("timeout", None)
        if call_timeout is None:
            call_timeout = legacy_timeout
        if call_timeout is None:
            # Use compute config step timeout as default
            call_timeout = _compute_config.step_timeout_seconds
        
        # Try to find an LLM client to use
        llm_client = None
        if self.llm:
            llm_client = self.llm
        elif hasattr(self, "main_llm_name") and self.main_llm_name in self.llm_clients:
            llm_client = self.llm_clients[self.main_llm_name]
        elif self.llm_clients:
            # Fallback to first available client
            llm_client = next(iter(self.llm_clients.values()))
        
        if not llm_client:
            raise ServiceError("LLM client not configured")
        
        # Extract return_usage flag (internal use only)
        return_usage = kwargs.pop("return_usage", False)
        
        # Wrap LLM call in timeout to prevent infinite hangs
        try:
            result = await asyncio.wait_for(
                self._execute_llm_call(llm_client, prompt, kwargs),
                timeout=call_timeout
            )
        except asyncio.TimeoutError:
            raise ServiceError(
                f"LLM call exceeded timeout of {call_timeout}s. "
                f"Consider increasing LLM_STEP_TIMEOUT_SECONDS or enabling GPU acceleration."
            )
        
        # Handle both dict and string responses
        if isinstance(result, dict):
            text = str(result.get("text") or result.get("output") or "")
            if return_usage:
                return {"text": text, "usage": result.get("usage", {})}
            return text
        else:
            if return_usage:
                return {"text": str(result), "usage": {}}
            return str(result)


    async def _execute_llm_call(self, llm_client: Any, prompt: str, kwargs: dict[str, Any]) -> Any:
        """
        Execute the actual LLM call with proper async/sync handling.
        
        Separated from call_model to allow timeout wrapping.
        """
        # Support both async and sync adapters
        if hasattr(llm_client, "complete") and asyncio.iscoroutinefunction(llm_client.complete):  # type: ignore[attr-defined]
            return await llm_client.complete(prompt=prompt, **kwargs)  # type: ignore[arg-type]
        elif hasattr(llm_client, "complete"):
            return await _call_maybe_async(llm_client.complete, prompt=prompt, **kwargs)  # type: ignore[attr-defined]
        # Fallback to a generic attribute (e.g., generate)
        elif hasattr(llm_client, "generate"):
            return await _call_maybe_async(llm_client.generate, prompt=prompt, **kwargs)
        else:
            raise ServiceError("LLM client does not expose 'complete' or 'generate'")


    async def call_model_with_metrics(
        self,
        prompt: str,
        result: OrchestrationResult,
        model: str | None = None,
        *,
        client_name: str | None = None,
        purpose: str | None = None,
        budget_ms: int | None = None,
        **kwargs: Any,
    ) -> str:
        """
        Call LLM and track metrics including token usage.
        
        Args:
            prompt: The prompt to send to the LLM
            result: OrchestrationResult to append metrics to
            model: Optional model name override
            client_name: Optional explicit LLM client to target (uses call_model_on)
            **kwargs: Additional arguments for the LLM call
            
        Returns:
            The LLM response text
        """
        start_time = time.time()
        llm_error = None
        llm_error_type = None
        usage_data: dict[str, Any] = {}
        text: str = ""
        budget_ms = budget_ms or LLM_SOFT_LATENCY_BUDGET_MS
        timeout_seconds = max(1.0, budget_ms / 1000.0)
        
        # Section C.5: Increment attempted calls counters
        if result is not None:
            result.llm_attempted_calls += 1
        self._llm_attempted_calls += 1
        
        # Section C.5: Log LLM call start
        stage_name = result.current_stage if result else "unknown"
        log.info(
            "orchestrator.llm_call.start",
            stage=stage_name,
            attempt=self._llm_attempted_calls,
            model=model or self.default_model,
            prompt_length=len(prompt) if prompt else 0,
            purpose=purpose or "unspecified",
        )
        
        try:
            # Request usage data from LLM call
            if client_name:
                # When a specific client is requested, use call_model_on so tenant/manager
                # affinities are honored. call_model_on does not expose usage metadata, so
                # token counts will be estimated later.
                text_response = await self.call_model_on(
                    client_name,
                    prompt,
                    model=model,
                    timeout_seconds=timeout_seconds,
                    **kwargs,
                )
                text = str(text_response)
            else:
                response = await self.call_model(
                    prompt,
                    model=model,
                    return_usage=True,
                    timeout_seconds=timeout_seconds,
                    **kwargs,
                )
                if isinstance(response, dict):
                    text = response.get("text", "") or ""
                    usage_data = response.get("usage", {}) or {}
                else:
                    text = str(response)
            
            # Section C.5: Increment successful calls counters
            if result is not None:
                result.llm_successful_calls += 1
            self._llm_successful_calls += 1
            
            # Section C.5: Log completion
            log.info(
                "orchestrator.llm_call.completed",
                stage=stage_name,
                latency_ms=int((time.time() - start_time) * 1000),
                response_length=len(text) if text else 0,
                success=True,
                purpose=purpose or "unspecified",
            )
            
            return text
        except (asyncio.TimeoutError, httpx.TimeoutException) as e:
            llm_error = f"LLM call timed out after {budget_ms}ms"
            llm_error_type = "timeout"
            if result is not None:
                result.timeout_stage = result.timeout_stage or result.current_stage or "llm_call"
                self._timeout_stage = self._timeout_stage or result.timeout_stage
                result.metrics["timeout_stage"] = result.timeout_stage
                result.metrics["timeout_reason"] = llm_error
            log.error(
                "orchestrator.llm_call.timeout",
                stage=stage_name,
                timeout_ms=budget_ms,
                purpose=purpose or "unspecified",
            )
            raise ServiceError(llm_error) from e
        except ServiceError:
            # Re-raise ServiceError without wrapping (includes timeout errors from call_model)
            raise
        except RetryError as e:
            # Extract underlying error from RetryError
            llm_error = str(e.last_attempt.exception()) if e.last_attempt else str(e)
            llm_error_type = "RetryError"
            log.error(
                "orchestrator.llm_call.retry_exhausted",
                stage=stage_name,
                error=llm_error,
                elapsed_ms=int((time.time() - start_time) * 1000),
                purpose=purpose or "unspecified",
            )
            raise ServiceError(f"LLM call failed after retries: {llm_error}") from e
        except Exception as e:
            llm_error = str(e)
            llm_error_type = type(e).__name__
            
            # Section C.5: Log failure
            log.error(
                "orchestrator.llm_call.failed",
                stage=stage_name,
                error=str(e),
                elapsed_ms=int((time.time() - start_time) * 1000),
                purpose=purpose or "unspecified",
            )
            
            raise
        finally:
            latency_ms = int((time.time() - start_time) * 1000)
            
            # Extract token counts (with fallback to estimation)
            prompt_tokens = int(usage_data.get("prompt_tokens") or 0)
            completion_tokens = int(usage_data.get("completion_tokens") or 0)
            
            # If tokens not available, estimate them
            if prompt_tokens == 0 and completion_tokens == 0 and not llm_error:
                # Estimate: ~4 chars per token
                prompt_tokens = max(1, len(prompt) // 4)
                completion_tokens = max(1, len(text) // 4)
            
            # Track the metric with token counts
            metric = {
                "model": model or self.default_model or "unknown",
                "latency_ms": latency_ms,
                "success": llm_error is None,
                "input_tokens": prompt_tokens,
                "output_tokens": completion_tokens,
                "total_tokens": prompt_tokens + completion_tokens,
                "purpose": purpose or "unspecified",
                "stage": result.current_stage if result else "unknown",
                "budget_ms": budget_ms,
            }
            
            if llm_error:
                metric["error"] = llm_error
                if llm_error_type:
                    metric["error_type"] = llm_error_type
            
            if result is not None:
                result.llm_metrics.append(metric)
                if llm_error_type:
                    result.metrics["llm_error_type"] = llm_error_type
                    result.metrics["llm_error_message"] = llm_error
                    result.metrics["timeout_reason"] = result.metrics.get("timeout_reason") or llm_error
            self._llm_metrics.append(metric)  # Also track in internal list
            self._sync_llm_call_count()
            
            # Update rollup counts
            if result is not None:
                result.total_llm_calls = len(result.llm_metrics)
                result.llm_call_count = self.llm_call_count

            # Alert on slow calls relative to soft budget
            if latency_ms > LLM_SOFT_LATENCY_BUDGET_MS:
                log.warning(
                    "orchestrator.llm_call.slow",
                    latency_ms=latency_ms,
                    budget_ms=LLM_SOFT_LATENCY_BUDGET_MS,
                    purpose=purpose or "unspecified",
                    model=model or self.default_model,
                )


    @staticmethod
    def _aggregate_llm_latency_metrics(metrics_list: list[dict[str, Any]]) -> dict[str, Any]:
        """Compute per-purpose latency stats and slow-call counters."""
        if not metrics_list:
            return {}

        per_purpose: dict[str, dict[str, Any]] = {}
        slow_counts = {f"gt_{int(bucket/1000)}s": 0 for bucket in LLM_LATENCY_BUCKETS_MS}

        for metric in metrics_list:
            latency = metric.get("latency_ms")
            purpose = metric.get("purpose") or "unspecified"
            if latency is None:
                continue
            purpose_bucket = per_purpose.setdefault(purpose, {"latencies": []})
            purpose_bucket["latencies"].append(int(latency))
            for bucket in LLM_LATENCY_BUCKETS_MS:
                if latency > bucket:
                    slow_counts[f"gt_{int(bucket/1000)}s"] += 1

        for purpose, data in per_purpose.items():
            latencies = sorted(data["latencies"])
            avg = sum(latencies) / len(latencies)
            idx = max(0, math.ceil(0.95 * len(latencies)) - 1)
            p95 = latencies[idx]
            per_purpose[purpose] = {
                "avg_ms": int(avg),
                "p95_ms": int(p95),
                "count": len(latencies),
            }

        return {"per_purpose": per_purpose, "slow_calls": slow_counts}


    def _apply_llm_latency_rollup(self, result: OrchestrationResult) -> None:
        """Attach aggregated latency rollups to result metrics."""
        summary = self._aggregate_llm_latency_metrics(result.llm_metrics)
        if summary:
            result.metrics["llm_latency"] = summary


    async def get_main_llm(self, tenant_id: str | None = None) -> str | None:
        """
        Resolve main LLM for a tenant (or global):
          1) Redis cache: tenant:{tenant_id}:main_llm (or global:main_llm if no tenant)
          2) Memgraph TenantLLM {tenant_id, is_main:true}
          3) models_repo defaults (via repository layer)
          4) Fallback: self.main_llm_name (ONLY if no stored default exists)
        """
        # 1) Redis cache (tenant-scoped or global)
        if self.cache:
            try:
                cache_key = f"tenant:{tenant_id}:main_llm" if tenant_id else "global:main_llm"
                name = await self.cache.get(cache_key)  # type: ignore[union-attr]
                if name:
                    return name
            except Exception:
                pass

        # 2) Memgraph lookup (only for tenant-scoped)
        if tenant_id and self.db:
            try:
                rows = await self.query_graph(
                    "MATCH (t:TenantLLM {tenant_id:$tid, is_main:true}) RETURN t.name AS name LIMIT 1",
                    {"tid": tenant_id},
                )
                if rows:
                    name = rows[0].get("name")
                    if name and self.cache:
                        await self.cache.set(f"tenant:{tenant_id}:main_llm", name, ttl=86400)  # 24h
                    if name:
                        return name
            except Exception:
                pass

        # 3) Check models_repo for stored defaults (don't use fallback if no defaults exist)
        try:
            from src.repositories import models_repo

            defaults = models_repo._DEFAULTS
            scope_key = f"chat:{tenant_id or 'global'}"
            if scope_key in defaults:
                stored_default = defaults[scope_key]
                if stored_default and stored_default.provider_id:
                    # Update cache for future lookups
                    if self.cache:
                        cache_key = f"tenant:{tenant_id}:main_llm" if tenant_id else "global:main_llm"
                        await self.cache.set(cache_key, stored_default.provider_id, ttl=86400)
                    return stored_default.provider_id
        except Exception:
            pass

        # 4) Last resort fallback: self.main_llm_name (from initial orchestrator config)
        # This should ONLY be used if no defaults have been explicitly set
        return getattr(self, "main_llm_name", None)


    async def audit_event(self, event: str, **fields: Any) -> None:
        if not self.audit:
            return
        try:
            await _call_maybe_async(self.audit.log_event, event=event, **fields)
        except Exception:  # pragma: no cover
            log.warning("orchestrator.audit_failed", event=event)


    def list_llms(self) -> dict[str, Any]:
        """Return a mapping of configured LLM clients and basic info."""
        out: dict[str, Any] = {}
        for name, client in self.llm_clients.items():
            info: dict[str, Any] = {}
            info["model"] = getattr(client, "model", None)
            info["base_url"] = getattr(client, "base_url", None)
            out[name] = info
        return out


    def register_llm(
        self,
        name: str,
        base_url: str,
        model: str | None = None,
        api_key: str | None = None,
        tenant_id: str | None = None,
    ) -> None:
        """Register a new LLM client at runtime and expose llm:<name> tool.

        If `tenant_id` is provided, record the registration in Memgraph so
        tenant-scoped defaults can be persisted. This does not automatically
        make the client the tenant main unless set_main_llm is called.
        """
        try:
            llm_module = __import__("src.adapters.llm", fromlist=["LLMClient"])  # type: ignore
            LLMClientCls = getattr(llm_module, "LLMClient", None)
        except Exception:
            LLMClientCls = None
        if not LLMClientCls:
            raise ServiceError("LLM client class unavailable")
        client = LLMClientCls(
            model=model or self.default_model, api_key=api_key or getattr(self, "api_key", None), base_url=base_url
        )
        self.llm_clients[name] = client

        # Register wrapper tool
        def _make_tool(n: str):
            async def _tool(prompt: str = "", **kwargs: Any) -> Mapping[str, Any]:
                text = await self.call_model_on(n, prompt, **kwargs)
                return {"text": text}

            return _tool

        self.register_tool(f"llm:{name}", _make_tool(name))
        if not getattr(self, "main_llm_name", None):
            self.main_llm_name = name
        # Persist registration if a store is available
        try:
            # Persist a simple record in Memgraph for audit / management UI
            try:
                from src.adapters.db_memgraph import execute

                if tenant_id:
                    # create or update a TenantLLM node for this tenant+name
                    execute(
                        "MERGE (t:TenantLLM {tenant_id:$tid, name:$name}) SET t.base_url=$base_url, t.model=$model, t.api_key=$api_key, t.is_main=coalesce(t.is_main, false)",
                        {"tid": tenant_id, "name": name, "base_url": base_url, "model": model, "api_key": api_key},
                    )
                else:
                    # global registration: record as TenantLLM with tenant_id = null-like value
                    execute(
                        "MERGE (t:TenantLLM {tenant_id:$tid, name:$name}) SET t.base_url=$base_url, t.model=$model, t.api_key=$api_key, t.is_main=coalesce(t.is_main, false)",
                        {"tid": None, "name": name, "base_url": base_url, "model": model, "api_key": api_key},
                    )
            except Exception:
                log.warning("orchestrator.store_register_failed", name=name)
        except Exception:
            pass
        log.info("orchestrator.register_llm", name=name, base_url=base_url)


    def set_main_llm(self, name: str, tenant_id: str) -> None:
        """Set the per-tenant main LLM (persist in Memgraph and cache in Redis)."""
        if name not in self.llm_clients:
            raise ServiceError(f"Unknown client: {name}")
        try:
            from src.adapters.db_memgraph import execute

            # Set the chosen tenant LLM as main and unset others for the same tenant
            execute(
                "MERGE (t:TenantLLM {tenant_id:$tid, name:$name}) SET t.is_main = true RETURN t",
                {"tid": tenant_id, "name": name},
            )
            execute(
                "MATCH (t:TenantLLM) WHERE t.tenant_id = $tid AND t.name <> $name SET t.is_main = false",
                {"tid": tenant_id, "name": name},
            )
        except Exception:
            log.warning("orchestrator.set_main_persist_failed", tenant_id=tenant_id, name=name)
        try:
            from db.redis_cache.client import cache_set

            cache_set(f"tenant:{tenant_id}:main_llm", name, ex=86400)
        except Exception:
            log.debug("orchestrator.set_main_cache_failed", tenant_id=tenant_id, name=name)


    def unregister_llm(self, name: str) -> None:
        if name not in self.llm_clients:
            return
        # Remove tool wrapper if present
        tool_name = f"llm:{name}"
        if tool_name in self.tools:
            with contextlib.suppress(Exception):
                del self.tools[tool_name]
        with contextlib.suppress(Exception):
            del self.llm_clients[name]
        # Persist removal
        try:
            if getattr(self, "store", None) is not None:
                self.store.unregister_llm(name=name, tenant_id=None)
        except Exception:
            pass
        # If main was removed, pick another or None
        if getattr(self, "main_llm_name", None) == name:
            self.main_llm_name = next(iter(self.llm_clients.keys()), None)  # type: ignore[arg-type]
        log.info("orchestrator.unregister_llm", name=name)


    def set_tool_preferences(self, prefs: dict[str, Any]) -> None:
        self.tool_preferences = prefs or {}


    def set_agent_roles(self, roles: dict[str, Any]) -> None:
        self.agent_roles = roles or {}


    def set_tool_acl(self, acl: dict[str, Any]) -> None:
        # normalize to client->list(tools)
        parsed: dict[str, list[str]] = {}
        for k, v in (acl or {}).items():
            if isinstance(v, (list, tuple)):
                parsed[k] = list(v)
            else:
                parsed[k] = [t.strip() for t in str(v).split("|") if t.strip()]
        self.tool_acl = parsed

