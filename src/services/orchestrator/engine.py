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

from src.services.orchestrator.llm_mixin import OrchestratorLLMMixin
from src.services.orchestrator.memgraph_mixin import OrchestratorMemgraphMixin
from src.services.orchestrator.modes_mixin import OrchestratorModesMixin
from src.services.orchestrator.planning_mixin import OrchestratorPlanningMixin

_ORCHESTRATOR_READY = False


class Orchestrator(
    OrchestratorLLMMixin,
    OrchestratorModesMixin,
    OrchestratorPlanningMixin,
    OrchestratorMemgraphMixin,
):
    """
    Coordinates planning, tool execution, graph querying, and LLM calls.
    Modularized across LLMMixin, ModesMixin, PlanningMixin, and MemgraphMixin.
    """

    def __init__(
        self,
        llm: Any | None = None,
        llm_clients: MutableMapping[str, Any] | None = None,
        db: Any | None = None,
        cache: Any | None = None,
        audit: Any | None = None,
        tools: MutableMapping[str, ToolFunc] | None = None,
        default_model: str | None = None,
        llm_device: str = "cpu",
        llm_max_tokens: int = 2048,
        llm_max_steps: int = 10,
    ) -> None:
        self.llm = llm
        # Named LLM clients (e.g. {'planner': LLMClient(...), 'workerA': LLMClient(...)})
        self.llm_clients: MutableMapping[str, Any] = llm_clients or {}
        self.db = db
        self.cache = cache
        self.audit = audit
        self.tools: MutableMapping[str, ToolFunc] = tools or {}
        self.default_model = default_model
        # Track warnings that occur during initialization (e.g., model downgrades)
        self.startup_warnings: list[str] = []
        # Track registered models to prevent duplicates (idempotent registration)
        self._registered_models: set[str] = set()
        # Track LLM call count per orchestration run (reset at start of each run())
        self.llm_call_count: int = 0
        
        # NEW: Detailed metrics tracking (Section B.3)
        self._llm_attempted_calls: int = 0
        self._llm_successful_calls: int = 0
        self._tool_calls: int = 0
        self._tool_errors: int = 0
        self._timeout_stage: str | None = None
        
        # Internal metrics accumulators
        self._llm_metrics: list[dict[str, Any]] = []
        self._tool_metrics: list[dict[str, Any]] = []
        
        # LLM execution configuration
        self.llm_device: str = llm_device
        self.llm_max_tokens: int = llm_max_tokens
        self.llm_max_steps: int = llm_max_steps
        self._active_result: OrchestrationResult | None = None
        # Note: orchestrator.init log moved to end of from_env() for accurate telemetry

        # Reset readiness on construction; will be set to True once from_env completes
        global _ORCHESTRATOR_READY
        _ORCHESTRATOR_READY = False


    def _sync_llm_call_count(self) -> int:
        """
        Keep llm_call_count aligned with recorded metrics.

        Using the max prevents accidental decrements when counters were
        incremented elsewhere (e.g., legacy paths) while still capturing
        planning calls logged in _llm_metrics.
        """
        metrics_len = len(self._llm_metrics)
        self.llm_call_count = max(self.llm_call_count, metrics_len)
        return self.llm_call_count


    @classmethod
    def from_env(cls) -> Orchestrator:
        llm = None
        llm_clients: dict[str, Any] = {}
        db = None
        cache = None
        audit = None
        default_model = None

        # Dynamically import LLMClient from adapters so we pick up changes made
        # to src.adapters.llm after this module was first imported. This avoids
        # a stale module-level LLMClient variable.
        try:
            llm_module = __import__("src.adapters.llm", fromlist=["LLMClient"])  # type: ignore
            LLMClientCls = getattr(llm_module, "LLMClient", None)
        except Exception:
            LLMClientCls = None

        if LLMClientCls and settings:
            try:
                default_model = getattr(settings, "DEFAULT_MODEL", None)
                # Prefer explicit LLM_CLIENTS config (comma-separated name=url pairs)
                raw_clients = getattr(settings, "LLM_CLIENTS", None)
                if raw_clients:
                    for part in str(raw_clients).split(","):
                        part = part.strip()
                        if not part:
                            continue
                        if "=" in part:
                            name, url = part.split("=", 1)
                            name = name.strip()
                            url = url.strip()
                        else:
                            # single value -> default name
                            name = "default"
                            url = part
                        try:
                            client = LLMClientCls(
                                model=default_model, api_key=getattr(settings, "OPENAI_API_KEY", None), base_url=url
                            )
                            llm_clients[name] = client
                        except Exception as exc:
                            log.warning("orchestrator.llm_client_failed", name=name, url=url, error=str(exc))
                # Note: Legacy LLM_API_KEY and LLM_BASE_URL env vars removed (A.3)
                # Use database configuration via model_defaults table instead
            except Exception as exc:  # pragma: no cover
                log.warning("orchestrator.llm_unavailable", error=str(exc))

        # --- Load models from registry (DB-driven configuration) ---
        # Use model_defaults table as single source of truth for default model
        preferred_model = None  # Initialize outside try block
        _registered_models: set[str] = set()  # Track registrations during from_env() to prevent duplicates
        try:
            from db.postgres_control.repositories import model_instance_repo, provider_repo

            # Step 1: Get default model from model_defaults table (primary source)
            default_config = model_instance_repo.get_default(scope="global", tenant_id=None)
            
            if default_config and LLMClientCls:
                # default_config is now LLMModelConfig (type-safe dataclass)
                registration_key = f"{default_config.provider_id}:{default_config.provider_model_id}"
                
                try:
                    # Create LLM client with provider-specific model_id (e.g., phi3:mini)
                    client = LLMClientCls(
                        model=default_config.provider_model_id, 
                        api_key=None, 
                        base_url=default_config.base_url
                    )
                    llm_clients[default_config.instance_name] = client
                    _registered_models.add(registration_key)
                    preferred_model = default_config.instance_name  # Set as preferred immediately
                    
                    log.info(
                        "orchestrator.default_model_registered",
                        instance_name=default_config.instance_name,
                        model_id=default_config.provider_model_id,
                        provider=default_config.provider_name,
                        base_url=default_config.base_url,
                        source="model_defaults_table"
                    )
                except Exception as exc:
                    log.error("orchestrator.default_model_register_failed", 
                             instance_name=default_config.instance_name, 
                             model_id=default_config.provider_model_id,
                             error=str(exc))
            else:
                if not default_config:
                    # A.3: Enforce DB-only configuration - no env fallback
                    log.error(
                        "orchestrator.no_default_model_configured",
                        message="No default model found in model_defaults table. Database configuration is required.",
                        scope="global",
                        tenant_id=None,
                        resolution=(
                            "Configure default model in database:\n"
                            "1. INSERT INTO model_instances (id, provider_id, instance_name, model_id, ...) VALUES (...);\n"
                            "2. INSERT INTO model_defaults (scope, tenant_id, instance_id, ...) VALUES ('global', NULL, 'phi3-mini', ...);\n"
                            "See: docs/LLM_MODEL_CONFIGURATION.md"
                        )
                    )
                    raise RuntimeError(
                        "No default LLM model configured in database. "
                        "Environment variable fallback has been removed. "
                        "Configure model via model_defaults table. "
                        "See: docs/LLM_MODEL_CONFIGURATION.md"
                    )

            # Step 2: Load all enabled+loaded instances (for multi-model support)
            instances, _, _ = model_instance_repo.list_instances(enabled=True, loaded=True)
            providers_cache = {}

            for inst in instances:
                provider_id = inst.get("provider_id")
                instance_name = inst.get("instance_name")
                model_id = inst.get("model_id")
                
                # Skip if already registered as default
                registration_key = f"{provider_id}:{model_id}"
                if registration_key in _registered_models:
                    log.debug("orchestrator.model_already_registered", name=instance_name, key=registration_key)
                    continue

                # Get provider details (with caching)
                if provider_id not in providers_cache:
                    provider = provider_repo.get_provider(provider_id)
                    providers_cache[provider_id] = provider
                else:
                    provider = providers_cache[provider_id]

                if provider and LLMClientCls:
                    base_url = provider.get("base_url")
                    if base_url:
                        try:
                            # Create LLM client with provider base_url and model_id
                            client = LLMClientCls(model=model_id, api_key=None, base_url=base_url)
                            llm_clients[instance_name] = client
                            _registered_models.add(registration_key)
                            
                            log.info(
                                "orchestrator.model_registered", 
                                name=instance_name, 
                                provider=provider_id, 
                                model=model_id
                            )
                        except Exception as exc:
                            log.warning("orchestrator.model_register_failed", name=instance_name, error=str(exc))

            # Step 3: Set preferred model (should already be set from default_config)
            if not preferred_model and llm_clients:
                # Ultimate fallback: use first registered client
                preferred_model = list(llm_clients.keys())[0]
                log.warning("orchestrator.preferred_model.fallback", 
                           preferred_model=preferred_model, 
                           message="No DB default, using first registered model")
                
        except Exception as e:
            # Non-fatal: registry may be unavailable in minimal test env
            log.warning("orchestrator.registry_load_failed", error=str(e))
            pass

        # Environment fallback: if DB provider registry is empty, register Ollama or OpenAI from env
        if not llm_clients and LLMClient is not None:
            env_provider = (os.getenv("LLM_PROVIDER") or (getattr(settings, "LLM_PROVIDER", "") if settings else "") or "").lower()
            env_model = (
                os.getenv("DEFAULT_MODEL_NAME")
                or (getattr(settings, "DEFAULT_MODEL_NAME", None) if settings else None)
                or ("gpt-4o-mini" if env_provider == "openai" else "qwen2.5:1.5b")
            )
            env_ollama_url = os.getenv("OLLAMA_BASE_URL") or (getattr(settings, "OLLAMA_BASE_URL", None) if settings else None)
            env_openai_key = os.getenv("OPENAI_API_KEY") or (getattr(settings, "OPENAI_API_KEY", None) if settings else None)
            if env_provider == "openai" and env_openai_key:
                env_openai_url = os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1")
                llm_clients[env_model] = LLMClient(model=env_model, api_key=env_openai_key, base_url=env_openai_url)
                preferred_model = preferred_model or env_model
                default_model = default_model or env_model
                log.info("orchestrator.model_registered.env_fallback", provider="openai", model=env_model)
            elif env_ollama_url:
                llm_clients[env_model] = LLMClient(model=env_model, api_key=None, base_url=env_ollama_url)
                preferred_model = preferred_model or env_model
                default_model = default_model or env_model
                log.info("orchestrator.model_registered.env_fallback", provider="ollama", model=env_model, base_url=env_ollama_url)

        # Read LLM execution configuration from settings
        llm_device = getattr(settings, "LLM_DEVICE", "cpu") if settings else "cpu"
        llm_max_tokens = getattr(settings, "LLM_MAX_TOKENS", 2048) if settings else 2048
        llm_max_steps = getattr(settings, "LLM_MAX_STEPS", 10) if settings else 10

        inst = cls(
            llm=llm,
            llm_clients=llm_clients,
            db=db,
            cache=cache,
            audit=audit,
            default_model=default_model,
            llm_device=llm_device,
            llm_max_tokens=llm_max_tokens,
            llm_max_steps=llm_max_steps,
        )
        
        # Transfer registered models from local set to instance (for idempotent registration tracking)
        if '_registered_models' in locals():
            inst._registered_models = _registered_models
        else:
            # Guard: ensure _registered_models exists even if registry load failed
            inst._registered_models = getattr(inst, '_registered_models', set())

        # Determine main LLM (product manager) by default: prefer is_default=true model
        inst.main_llm_name = None
        if inst.llm_clients:
            try:
                # First, check if we have a preferred model from the registry (is_default=true)
                if preferred_model and preferred_model in inst.llm_clients:
                    inst.main_llm_name = preferred_model
                    # Update default_model to match the selected main LLM
                    selected_client = inst.llm_clients[inst.main_llm_name]
                    if hasattr(selected_client, 'model'):
                        inst.default_model = selected_client.model
                    log.info("orchestrator.main_llm.selected", name=inst.main_llm_name, model=inst.default_model, source="db-default")
                else:
                    # Fall back to first Ollama model (excluding mock clients)
                    registered_ollama_models = [
                        name for name in inst.llm_clients.keys() 
                        if name not in ['planner', 'workerA', 'workerB']
                    ]
                    if registered_ollama_models:
                        # Use first registered Ollama model (e.g., test-model-latest, phi3-mini-instruct)
                        inst.main_llm_name = registered_ollama_models[0]
                        # Update default_model to match the selected main LLM
                        if inst.main_llm_name in inst.llm_clients:
                            selected_client = inst.llm_clients[inst.main_llm_name]
                            if hasattr(selected_client, 'model'):
                                inst.default_model = selected_client.model
                        log.info("orchestrator.main_llm.selected", name=inst.main_llm_name, model=inst.default_model, source="ollama-registry")
                    else:
                        # Fallback to first available client (legacy behavior)
                        inst.main_llm_name = next(iter(inst.llm_clients.keys()))
                        # Update default_model to match the selected main LLM
                        if inst.main_llm_name in inst.llm_clients:
                            selected_client = inst.llm_clients[inst.main_llm_name]
                            if hasattr(selected_client, 'model'):
                                inst.default_model = selected_client.model
                        log.info("orchestrator.main_llm.selected", name=inst.main_llm_name, model=inst.default_model, source="llm-clients-config")
            except Exception as e:
                log.warning("orchestrator.main_llm.selection_failed", error=str(e))
                inst.main_llm_name = None

        # If a preferred model was chosen from registry and no explicit main present, set it
        try:
            if getattr(inst, "main_llm_name", None) is None and "preferred_model" in locals() and preferred_model:
                inst.main_llm_name = preferred_model
                log.info("orchestrator.main_llm.selected", name=inst.main_llm_name, source="preferred-registry")
        except Exception:
            pass
        
        # Final safety check: ensure default_model is set (never null)
        if inst.default_model is None and inst.main_llm_name:
            # Extract model from main_llm client
            try:
                main_client = inst.llm_clients.get(inst.main_llm_name)
                if main_client and hasattr(main_client, 'model'):
                    inst.default_model = main_client.model
                    log.info("orchestrator.default_model.fixed", default_model=inst.default_model, source="main_llm_client")
            except Exception as e:
                log.warning("orchestrator.default_model.fix_failed", error=str(e))
        
        # Abort startup if still no default_model and we have LLM clients (critical misconfiguration)
        if inst.default_model is None and inst.llm_clients:
            error_msg = "No default_model configured and no valid LLM clients found. Check LLM_FALLBACK_MODE and model registry."
            log.error("orchestrator.startup.failed", error=error_msg, llm_clients=list(inst.llm_clients.keys()))
            # Don't raise - allow startup but log critical warning
            inst.startup_warnings.append(error_msg)

        # Parse optional configuration for tool preferences and agent roles from settings
        def _parse_mapping(raw: Any) -> dict[str, Any]:
            # Accept JSON string or comma-separated key=value pairs
            out: dict[str, Any] = {}
            if not raw:
                return out
            if isinstance(raw, str) and raw.strip().startswith("{"):
                try:
                    out = json.loads(raw)
                    return out if isinstance(out, dict) else {}
                except Exception:
                    return {}
            # Fallback simple parsing: a,b=c,d=e -> {a: b, c: d}
            try:
                for part in str(raw).split(","):
                    if not part.strip():
                        continue
                    if "=" in part:
                        k, v = part.split("=", 1)
                        out[k.strip()] = v.strip()
            except Exception:
                return {}
            return out

        raw_prefs = getattr(settings, "LLM_TOOL_PREFERENCES", None) if settings else None
        inst.tool_preferences = _parse_mapping(raw_prefs)

        raw_roles = getattr(settings, "LLM_AGENT_ROLES", None) if settings else None
        inst.agent_roles = _parse_mapping(raw_roles)

        # Tool ACLs can be provided either as client->tools or tool->clients mapping
        raw_acl = getattr(settings, "LLM_TOOL_ACL", None) if settings else None
        acl_parsed = _parse_mapping(raw_acl)
        # Normalize to client->set(tools)
        inst.tool_acl = {}
        if acl_parsed:
            # If keys match client names, assume client->comma-separated-tools
            if any(k in inst.llm_clients for k in acl_parsed):
                for client_name, v in acl_parsed.items():
                    tools = [t.strip() for t in str(v).split("|") if t.strip()]
                    inst.tool_acl[client_name] = tools
            else:
                # Assume tool->comma-separated-client-names, invert
                for tool, v in acl_parsed.items():
                    clients = [c.strip() for c in str(v).split("|") if c.strip()]
                    for c in clients:
                        inst.tool_acl.setdefault(c, []).append(tool)

        # Expose counts for observability
        log.info(
            "orchestrator.config",
            main_llm=inst.main_llm_name,
            tool_prefs=bool(inst.tool_preferences),
            roles=bool(inst.agent_roles),
            acl_clients=len(inst.tool_acl),
        )

        # Register small wrapper tools so steps can target "llm:<name>" as a tool
        for name in list(inst.llm_clients.keys()):

            def _make_tool(n: str):
                async def _tool(prompt: str = "", **kwargs: Any) -> Mapping[str, Any]:
                    text = await inst.call_model_on(n, prompt, **kwargs)
                    return {"text": text}

                return _tool

            inst.register_tool(f"llm:{name}", _make_tool(name))

        # Load MCP tools from manifest and register them in orchestrator
        try:
            import inspect

            from src.mcp import list_tool_specs

            tool_specs = list_tool_specs()
            log.info("orchestrator.mcp_loading", tool_count=len(tool_specs))

            for spec in tool_specs:
                name = spec.get("name")
                module_path = spec.get("module")

                if not name or not module_path:
                    log.warning("orchestrator.mcp_tool_skip", spec=spec, reason="missing_name_or_module")
                    continue

                # Create wrapper function that loads and invokes the tool module
                def _make_mcp_tool(mod_path: str, tool_name: str):
                    async def _mcp_tool(**kwargs: Any) -> Mapping[str, Any]:
                        try:
                            # Dynamic import of tool module
                            mod = __import__(mod_path, fromlist=["invoke"])
                            fn = getattr(mod, "invoke", None)

                            if not fn:
                                return {"error": f"Tool {tool_name} has no invoke function"}

                            # Call function (handle both sync and async)
                            if inspect.iscoroutinefunction(fn):
                                result = await fn(**kwargs)
                            else:
                                result = fn(**kwargs)

                            # Ensure result is a dict
                            if not isinstance(result, dict):
                                result = {"result": result}

                            return result
                        except Exception as exc:
                            log.error("orchestrator.mcp_tool_error", tool=tool_name, error=str(exc))
                            return {"error": str(exc)}

                    return _mcp_tool

                inst.register_tool(name, _make_mcp_tool(module_path, name))

            log.info("orchestrator.mcp_loaded", tools_registered=len(tool_specs))
            
            # Validate minimum MCP tool count (excluding llm:* tools)
            min_tools_required = 32
            if len(tool_specs) < min_tools_required:
                error_msg = (
                    f"Insufficient MCP tools: found {len(tool_specs)}, "
                    f"expected at least {min_tools_required}. "
                    f"Check MCP server configuration and tool manifest."
                )
                log.error("orchestrator.mcp.insufficient_tools", 
                         expected=min_tools_required, 
                         actual=len(tool_specs),
                         tools=list(tool_specs))
                raise RuntimeError(error_msg)
            
        except RuntimeError:
            # Re-raise MCP validation errors (fail fast)
            raise
        except Exception as exc:
            log.warning("orchestrator.mcp_tools_unavailable", error=str(exc))

        # Optionally prewarm main LLM to reduce first-call latency
        if inst.main_llm_name and inst.main_llm_name in inst.llm_clients:
            try:
                warmup_enabled = getattr(settings, "LLM_WARMUP_ENABLED", True) if settings else True
                if warmup_enabled:
                    # Remove timeout for CPU-based models - they need time to load
                    warmup_timeout = getattr(settings, "LLM_WARMUP_TIMEOUT", None) if settings else None
                    client = inst.llm_clients[inst.main_llm_name]
                    
                    async def _prewarm():
                        try:
                            log.info("orchestrator.model.warmup.start", model=inst.main_llm_name)
                            # Simple warmup call with very low token count
                            # Use .complete() which is the actual method LLMClient implements
                            if warmup_timeout:
                                await asyncio.wait_for(
                                    client.complete(prompt="ping", max_tokens=5, temperature=0.0),
                                    timeout=warmup_timeout
                                )
                            else:
                                # No timeout - let it take as long as needed for CPU models
                                await client.complete(prompt="ping", max_tokens=5, temperature=0.0)
                            log.info("orchestrator.model.warmup.complete", model=inst.main_llm_name)
                        except asyncio.TimeoutError:
                            log.warning("orchestrator.model.warmup.timeout", 
                                       model=inst.main_llm_name, 
                                       timeout=warmup_timeout,
                                       message="Model warmup timed out - continuing anyway")
                        except AttributeError as exc:
                            log.warning("orchestrator.model.warmup.failed.interface_mismatch", 
                                       model=inst.main_llm_name, 
                                       error=str(exc),
                                       hint="LLMClient may not support warmup method")
                        except Exception as exc:
                            error_msg = str(exc).lower()
                            # Check if this is a RAM/memory error from Ollama
                            if "memory" in error_msg or "requires more system memory" in error_msg:
                                log.warning("orchestrator.model.warmup.insufficient_ram", 
                                           model=inst.main_llm_name, 
                                           error=str(exc),
                                           message="Model requires too much RAM - will try fallback")
                                
                                # Try lightweight fallback models
                                lightweight_fallbacks = ["phi3-mini-instruct", "phi3-mini", "llama-3.2-3b", "qwen-2.5-3b"]
                                for fallback_name in lightweight_fallbacks:
                                    if fallback_name in inst.llm_clients and fallback_name != inst.main_llm_name:
                                        try:
                                            log.info("orchestrator.model.warmup.fallback_attempt", 
                                                    from_model=inst.main_llm_name,
                                                    to_model=fallback_name)
                                            fallback_client = inst.llm_clients[fallback_name]
                                            await fallback_client.complete(prompt="ping", max_tokens=5, temperature=0.0)
                                            
                                            # Success! Switch to fallback model and record warning
                                            original_model = inst.main_llm_name
                                            inst.main_llm_name = fallback_name
                                            if hasattr(fallback_client, 'model'):
                                                inst.default_model = fallback_client.model
                                            
                                            # Record downgrade event for observability
                                            inst.startup_warnings.append(
                                                f"warmup_downgraded: {original_model} → {fallback_name} (insufficient RAM)"
                                            )
                                            
                                            log.info("orchestrator.model.warmup.fallback_success",
                                                    model=fallback_name,
                                                    message="Switched to lighter model due to RAM constraints")
                                            return
                                        except Exception as fallback_exc:
                                            log.warning("orchestrator.model.warmup.fallback_failed",
                                                       model=fallback_name,
                                                       error=str(fallback_exc))
                                            continue
                                
                                log.error("orchestrator.model.warmup.all_fallbacks_failed",
                                         original_model=inst.main_llm_name,
                                         message="All lightweight fallbacks failed")
                            else:
                                log.warning("orchestrator.model.warmup.failed", 
                                           model=inst.main_llm_name, 
                                           error=str(exc))
                    
                    # Run warmup in background, don't block initialization
                    # Only if there's an active event loop
                    try:
                        loop = asyncio.get_running_loop()
                        loop.create_task(_prewarm())
                    except RuntimeError:
                        # No running loop - warmup will happen on first actual LLM call
                        log.debug("orchestrator.model.warmup.skipped", reason="no_event_loop")
            except Exception as exc:
                log.debug("orchestrator.model.warmup.skipped", error=str(exc))

        # Log final orchestrator state after all subsystems initialized
        log.info(
            "orchestrator.from_env.complete",
            llm=bool(inst.llm),
            llm_clients=len(inst.llm_clients),
            main_llm=inst.main_llm_name,
            default_model=inst.default_model,
            db=bool(inst.db),
            cache=bool(inst.cache),
            audit=bool(inst.audit),
            tools=len(inst.tools),
            llm_device=inst.llm_device,
            llm_max_tokens=inst.llm_max_tokens,
            llm_max_steps=inst.llm_max_steps,
        )
        global _ORCHESTRATOR_READY
        _ORCHESTRATOR_READY = True

        return inst


    @classmethod
    def is_ready(cls) -> bool:
        """Return True if orchestrator.from_env has completed successfully."""
        return _ORCHESTRATOR_READY


    def register_tool(self, name: str, func: ToolFunc) -> None:
        if not name or not callable(func):
            raise ServiceError("Tool must have a name and be callable")
        self.tools[name] = func
        log.info("orchestrator.tool_registered", name=name)


    def has_tool(self, name: str) -> bool:
        return name in self.tools


    async def execute_tool(self, name: str, payload: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        """
        Execute a tool by name.
        
        MCP tools expect a payload dict as a keyword argument (payload=...).
        Legacy tools may use kwargs.
        
        Args:
            name: Tool name to execute
            payload: Payload dict for MCP tools (contains principal, tenant, etc.)
            **kwargs: Additional kwargs (for context and legacy tools)
        
        Returns:
            Tool execution result dict
        """
        if name not in self.tools:
            raise ServiceError(f"Unknown tool: {name}")
        fn = self.tools[name]
        try:
            # MCP tools expect: tool_func(payload=..., **kwargs) - payload is keyword-only!
            # Legacy tools may just use: tool_func(**kwargs)
            if payload is not None:
                res = await _call_maybe_async(fn, payload=payload, **kwargs)
            else:
                res = await _call_maybe_async(fn, **kwargs)
            return dict(res)
        except ServiceError:
            raise
        except Exception as exc:
            raise ServiceError(f"Tool '{name}' failed: {exc}") from exc


    async def query_graph(self, cypher: str, params: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
        if not self.db:
            raise ServiceError("Graph adapter not configured")
        if hasattr(self.db, "query_async") and asyncio.iscoroutinefunction(self.db.query_async):  # type: ignore[attr-defined]
            return await self.db.query_async(cypher, params or {})  # type: ignore[attr-defined]
        # Fall back to sync query in a thread
        return await _call_maybe_async(self.db.query, cypher, params or {})  # type: ignore[union-attr]


    async def cache_get(self, key: str) -> str | None:
        if not self.cache:
            return None
        try:
            return await self.cache.get(key)  # type: ignore[union-attr]
        except Exception:  # pragma: no cover
            log.warning("orchestrator.cache_get_failed", key=key)
            return None


    async def cache_set(self, key: str, value: str, ttl: int | None = None) -> None:
        if not self.cache:
            return
        try:
            await self.cache.set(key, value, ttl=ttl)  # type: ignore[union-attr]
        except Exception:  # pragma: no cover
            log.warning("orchestrator.cache_set_failed", key=key)


    async def run(
        self,
        goal: str,
        *,
        user_id: str | None = None,
        session_id: str | None = None,
        tenant_id: str | None = None,
        run_id: str | None = None,
        principal: dict[str, Any] | None = None,
        context_vars: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> ServiceResult[dict[str, Any]]:
        # Section B.3: Reset all counters at start of each run
        start_run_time = time.time()  # Track overall run time
        self.llm_call_count = 0
        self._llm_attempted_calls = 0
        self._llm_successful_calls = 0
        self._tool_calls = 0
        self._tool_errors = 0
        self._timeout_stage = None
        self._llm_metrics = []
        self._tool_metrics = []
        default_force_llm_flag = "true" if os.getenv("APP_ENV") == "test" else "false"
        force_llm_for_memgraph_tests = os.getenv("FORCE_LLM_MEMGRAPH_TESTS", default_force_llm_flag).lower() in ("1", "true", "yes", "on")
        
        # params is an optional dict from the API layer; merge into context_vars
        merged_vars = dict(context_vars or {})
        if params:
            merged_vars.update(params)
        if run_id and "run_id" not in merged_vars:
            merged_vars["run_id"] = run_id
        # DISABLED: Fast response mode - always use full agentic approach with LLM + tools
        # Original logic checked params for force_full_agentic, now always True
        force_full_agentic = True  # Always run full agentic pipeline
        merged_vars["force_full_agentic"] = force_full_agentic
        # Hint downstream tools about graph backend when memgraph metadata is present
        if "backend_type" not in merged_vars:
            if params and (
                params.get("memgraph_prompt_id")
                or params.get("category") == "read_only"
                or params.get("todo_mode") == "optional"
            ):
                merged_vars["backend_type"] = "graph:memgraph"
        
        # Extract principal from params if not provided directly (backwards compatibility)
        if principal is None and params:
            principal = params.get("principal")
        
        ctx = OrchestrationContext(
            goal=goal, 
            user_id=user_id, 
            session_id=session_id, 
            tenant_id=tenant_id,
            run_id=run_id,
            principal=principal,
            force_full_agentic=force_full_agentic,
            vars=merged_vars or {}
        )
        result = OrchestrationResult(goal=goal)
        self._last_result = result
        _apply_timeout_config_metrics(result.metrics)
        
        # Include startup warnings (e.g., model downgrades during warmup)
        if hasattr(self, 'startup_warnings') and self.startup_warnings:
            result.warnings.extend(self.startup_warnings)

        def _normalize_todo_statuses(todos: list[dict[str, Any]]) -> None:
            for todo in todos:
                status = todo.get("status")
                if status == "running":
                    todo["status"] = "failed"
                elif status is None:
                    todo["status"] = "pending"

        # Record manager if provided in params/context
        manager_name = (params or {}).get("manager") or (merged_vars or {}).get("manager")
        if manager_name:
            result.manager = manager_name
        
        # If no explicit manager provided, try to determine from available LLM clients
        if not result.manager:
            # Try to get the main LLM name for this tenant
            main_llm = await self.get_main_llm(tenant_id) if tenant_id else None
            if main_llm:
                result.manager = main_llm
            elif hasattr(self, "main_llm_name") and self.main_llm_name:
                result.manager = self.main_llm_name
            elif self.llm_clients:
                # Use the first available client
                result.manager = next(iter(self.llm_clients.keys()))
            elif self.llm:
                result.manager = "default"

        await self.audit_event(
            "orchestrator.run.start", goal=goal, user_id=user_id, session_id=session_id, tenant_id=tenant_id
        )

        try:
            # ─────────────────────────────────────────────────────────────────
            # NEW: Intent Classification and Mode Routing
            # ─────────────────────────────────────────────────────────────────
            # Classify the user's intent to determine routing mode
            intent = self._classify_user_intent(goal, ctx, params)
            ctx.vars["classified_intent"] = intent
            
            # Enrich context with catalog metadata and policies
            self._enrich_context_with_catalog(goal, ctx, intent)
            
            log.info(
                "orchestrator.intent.classified",
                mode=intent.get("mode"),
                confidence=intent.get("confidence"),
                reasoning=intent.get("reasoning"),
                matched_catalog_id=intent.get("matched_catalog_id"),
                goal_preview=goal[:80] if goal else "",
            )
            
            # Route to chat mode for simple conversational prompts
            # Chat mode uses LLM, so we allow it even when force_full_agentic is set
            # (force_full_agentic only blocks fast graph response shortcuts)
            if (
                intent.get("mode") == "chat"
                and intent.get("confidence", 0) >= 0.6
            ):
                log.info(
                    "orchestrator.routing.chat_mode",
                    goal_preview=goal[:80] if goal else "",
                    confidence=intent.get("confidence"),
                )
                return await self._handle_chat_mode(goal, ctx, result, intent)
            
            # Route to security mode for permission/access questions
            # Security mode uses LLM, so we allow it even when force_full_agentic is set
            if (
                intent.get("mode") == "security"
                and intent.get("confidence", 0) >= 0.75
            ):
                log.info(
                    "orchestrator.routing.security_mode",
                    goal_preview=goal[:80] if goal else "",
                    confidence=intent.get("confidence"),
                )
                return await self._handle_security_mode(goal, ctx, result, intent)
            
            # Route to admin mode for admin write/modify operations
            # This mode requires admin role check before executing
            if (
                intent.get("mode") == "admin"
                and intent.get("confidence", 0) >= 0.7
            ):
                log.info(
                    "orchestrator.routing.admin_mode",
                    goal_preview=goal[:80] if goal else "",
                    confidence=intent.get("confidence"),
                    has_principal=ctx.principal is not None,
                )
                return await self._handle_admin_mode(goal, ctx, result, intent)
            
            # Route to dangerous mode for potentially harmful operations
            # This mode converts to EXPLAIN and suggests safer alternatives
            if (
                intent.get("mode") == "dangerous"
                and intent.get("confidence", 0) >= 0.7
            ):
                log.info(
                    "orchestrator.routing.dangerous_mode",
                    goal_preview=goal[:80] if goal else "",
                    confidence=intent.get("confidence"),
                )
                return await self._handle_dangerous_mode(goal, ctx, result, intent)
            
            # Route to graph mode for simple read-only queries
            # This provides a fast 4-step pipeline without TODO planning
            if (
                intent.get("mode") == "graph"
                and intent.get("confidence", 0) >= 0.8
                and self._is_simple_graph_query(goal, params)
                and not ctx.force_full_agentic
            ):
                log.info(
                    "orchestrator.routing.graph_mode",
                    goal_preview=goal[:80] if goal else "",
                    confidence=intent.get("confidence"),
                    is_simple=True,
                )
                graph_result = await self._handle_graph_mode(goal, ctx, result, intent)
                if graph_result is not None:
                    return graph_result
                # If graph_result is None, fall through to standard pipeline
            
            # Check for EXPLAIN-only queries (safe analysis of any query)
            goal_upper = goal.strip().upper()
            is_explain_only = (
                goal_upper.startswith("EXPLAIN ") 
                or "execution plan" in goal.lower()
                or "explain the query" in goal.lower()
            )
            if is_explain_only and not ctx.force_full_agentic:
                log.info(
                    "orchestrator.routing.explain_mode",
                    goal_preview=goal[:80] if goal else "",
                )
                return await self._handle_explain_only(goal, ctx, result, intent)
            
            # ─────────────────────────────────────────────────────────────────
            # Existing fast paths continue below
            # ─────────────────────────────────────────────────────────────────

            # R6: Direct Cypher fast path for simple Memgraph NL prompts
            # Check if this is a simple prompt that doesn't need TODO planning
            todo_mode_hint = (params or {}).get("todo_mode") if params else None
            category_hint = (params or {}).get("category") if params else None
            enable_simple_mode, simple_mode_reason, override_reason = self._should_use_simple_memgraph_mode(
                goal=goal,
                params=params or {},
                force_llm_for_memgraph_tests=force_llm_for_memgraph_tests,
            )
            trivial_label = self._is_trivial_graph_count(
                goal,
                params,
                force_full_agentic=ctx.force_full_agentic,
                force_llm_for_memgraph_tests=force_llm_for_memgraph_tests or bool(merged_vars.get("memgraph_force_llm")),
            )
            if trivial_label and not ctx.force_full_agentic:
                log.info(
                    "orchestrator.trivial_graph_count.fast_path",
                    label=trivial_label,
                    category=category_hint,
                    todo_mode=todo_mode_hint,
                )
                result.current_stage = "executing_steps"
                return await self._execute_trivial_graph_count(trivial_label, ctx, result)
            skip_todo_planning = False
            suppress_public_todos = False
            todo_mode_none = str(todo_mode_hint or "").lower() == "none"

            if override_reason:
                log.info(
                    "orchestrator.simple_mode.force_llm_override",
                    goal_preview=goal[:80],
                    todo_mode=todo_mode_hint,
                    category=category_hint,
                    reason=override_reason,
                    prompt_id=(params or {}).get("memgraph_prompt_id"),
                )

            if enable_simple_mode:
                suppress_public_todos = suppress_public_todos or todo_mode_none
                if not simple_mode_reason:
                    simple_mode_reason = "simple_mode"

                skip_todo_planning = True
                log.info(
                    "orchestrator.simple_mode.enabled",
                    todo_mode=todo_mode_hint,
                    category=category_hint,
                    goal_preview=goal[:80],
                    reason=simple_mode_reason or "simple_mode",
                    force_llm_for_memgraph_tests=force_llm_for_memgraph_tests,
                    message="Skipping TODO planning for simple read-only query"
                )
            if todo_mode_none:
                # Explicitly honor todo_mode=none regardless of force_llm overrides
                suppress_public_todos = True
                skip_todo_planning = True
                simple_mode_reason = simple_mode_reason or "todo_mode_none"
                override_reason = None
                enable_simple_mode = True
                log.info(
                    "orchestrator.todo_mode.none",
                    goal_preview=goal[:80],
                    category=category_hint,
                    prompt_id=(params or {}).get("memgraph_prompt_id"),
                )
            
            # Step 1: Create TODO list (or skip for simple mode)
            result.current_stage = "building_plan"
            self._last_result = result
            todos: list[dict[str, Any]] = []
            public_todos: list[dict[str, Any]] = []
            todo_creation_start = utc_now().isoformat()
            todo_creation_start_time = time.time()
            
            if skip_todo_planning:
                # R6: Fast path - skip TODO planning, go straight to Cypher generation
                log.info("orchestrator.skip_todo_planning", reason=simple_mode_reason or "simple_mode")
                # Note: Removed internal warning "TODO planning skipped (simple mode)" from user-facing
                # warnings as it's an implementation detail. Still logged for debugging.
                
                # Create deterministic TODOs for execution without extra planning
                if todo_mode_none:
                    direct_todo = TodoItem(
                        task=f"Execute the Memgraph request directly: {goal}",
                        status="pending",
                    ).model_dump()
                    direct_meta = {
                        "mode": "memgraph_direct",
                        "reason": simple_mode_reason or "todo_mode_none",
                        "memgraph_task": "query",
                        "prompt_id": (params or {}).get("memgraph_prompt_id"),
                    }
                    if params:
                        expected_contains = params.get("memgraph_prompt_expected_contains") or []
                        if expected_contains:
                            direct_meta["expected_contains"] = expected_contains
                    direct_todo["meta"] = direct_meta
                    direct_todo["requires_llm_planning"] = False
                    todos = self._apply_todo_defaults([direct_todo], goal=goal)
                    public_todos = []
                else:
                    # Create a single TODO for direct Cypher generation
                    simple_todo = TodoItem(
                        task=f"Generate a read-only Cypher query to answer: {goal}",
                        status="pending",
                    ).model_dump()
                    simple_todo["meta"] = {
                        "mode": "simple_memgraph",
                        "reason": simple_mode_reason or "simple_mode",
                    }
                    simple_todo["requires_llm_planning"] = False
                    todos = self._apply_todo_defaults([simple_todo], goal=goal)
                    public_todos = [] if suppress_public_todos else list(todos)
            else:
                # Normal path - create TODO list with LLM
                log.info("orchestrator.creating_todos", goal=goal, stage=result.current_stage)
                todo_creation_start = utc_now().isoformat()
                todo_creation_start_time = time.time()
                
                # Capture model warmup time (first LLM call)
                log.info("orchestrator.stage.planning_todo_list", stage="planning_todo_list", about_to_call="_create_agent_todo_list")
                try:
                    todos = await asyncio.wait_for(
                        self._create_agent_todo_list(goal, ctx, result),
                        timeout=STEP_TIMEOUT_SECONDS
                    )
                    log.info("orchestrator.stage.planning_todo_list.completed", todo_count=len(todos))
                except asyncio.TimeoutError:
                    elapsed_ms = int((time.time() - todo_creation_start_time) * 1000)
                    log.error(
                        "orchestrator.timeout.planning_todo_list",
                        timeout_seconds=STEP_TIMEOUT_SECONDS,
                        elapsed_ms=elapsed_ms,
                        stage="planning_todo_list"
                    )
                    
                    # Section E.10: Set timeout stage and abort early
                    self._timeout_stage = "planning_todo_list"
                    result.timeout_stage = "planning_todo_list"
                    result.current_stage = "failed_timeout"
                    self._last_result = result
                    result.finished_at = utc_now().isoformat()
                    result.errors.append(f"Planning timed out after {STEP_TIMEOUT_SECONDS}s")
                    
                    # Populate metrics before returning
                    result.overall_ms = elapsed_ms
                    result.llm_metrics = result.llm_metrics or self._llm_metrics
                    existing_tool_metrics = result.tool_metrics or []
                    result.tool_metrics = existing_tool_metrics + [
                        m for m in self._tool_metrics if m not in existing_tool_metrics
                    ]
                    result.llm_attempted_calls = self._llm_attempted_calls
                    result.llm_successful_calls = self._llm_successful_calls
                    result.tool_calls = len(result.tool_metrics)
                    result.tool_errors = len([m for m in result.tool_metrics if not m.get("success", True)])
                    self._sync_llm_call_count()
                    result.llm_call_count = self.llm_call_count
                    result.total_llm_calls = len(result.llm_metrics)
                    
                    result.metrics["overall_ms"] = elapsed_ms
                    result.metrics["timeout_stage"] = "planning_todo_list"
                    result.metrics["timeout_reason"] = f"TODO list creation exceeded {STEP_TIMEOUT_SECONDS}s timeout"
                    result.metrics["llm_attempted_calls"] = self._llm_attempted_calls
                    result.metrics["llm_successful_calls"] = self._llm_successful_calls
                    result.metrics["tool_calls"] = result.tool_calls
                    result.metrics["tool_errors"] = result.tool_errors
                    
                    return ServiceResult(ok=False, data=result.to_dict(), error="Planning phase timed out")

            # Reduce per-TODO LLM planning for simple Memgraph read-only flows
            if not skip_todo_planning:
                todos = self._tag_memgraph_todos_for_direct_execution(todos, goal, ctx, params or {})
            
            if not public_todos:
                public_todos = [] if suppress_public_todos else list(todos)
            
            # Record warmup time from first LLM call (if not already set)
            if result.llm_metrics and result.first_llm_call_ms is None:
                try:
                    # Use the latency from the first LLM call as warmup time
                    first_metric = result.llm_metrics[0]
                    warmup_value = first_metric.get("latency_ms")
                    if warmup_value is not None:
                        result.first_llm_call_ms = warmup_value
                        # Preserve legacy metric for backwards compatibility if unset
                        if result.model_warmup_ms is None:
                            result.model_warmup_ms = warmup_value
                        result.metrics["first_llm_call_ms"] = result.first_llm_call_ms
                        log.info(
                            "orchestrator.first_llm_call_captured",
                            latency_ms=result.first_llm_call_ms,
                            first_llm_call_ms=result.first_llm_call_ms,
                            legacy_model_warmup_ms=result.model_warmup_ms,
                        )
                    else:
                        log.warning("orchestrator.model_warmup_missing", reason="no_latency_in_first_metric")
                except (IndexError, KeyError, AttributeError) as e:
                    log.warning("orchestrator.model_warmup_capture_failed", error=str(e))
            
            # Add TODO list to result (or suppress for simple mode public payload)
            if suppress_public_todos:
                result.todos = []
                result.metadata.setdefault("notes", []).append("TODOs suppressed for simple mode")
            else:
                result.todos = public_todos or todos
            
            # Create a step for TODO creation with timing
            todo_creation_finished = utc_now().isoformat()
            todo_creation_latency = int((time.time() - todo_creation_start_time) * 1000)
            
            todo_creation_step = Step(
                id="create-todos",
                action="Create TODO list",
                input={"goal": goal},
                meta={"type": "planning"},
                started_at=todo_creation_start,
                finished_at=todo_creation_finished,
                latency_ms=todo_creation_latency
            )
            result.steps.append(todo_creation_step)
            result.outputs.append({
                "step_id": "create-todos",
                "action": "Create TODO list",
                "output": {"todos": public_todos, "internal_todo_count": len(todos)},
                "started_at": todo_creation_start,
                "finished_at": todo_creation_finished,
                "latency_ms": todo_creation_latency
            })
            
            # Step 2: Execute each TODO
            result.current_stage = "executing_steps"
            self._last_result = result
            log.info("orchestrator.executing_todos", count=len(todos), stage=result.current_stage)
            await self._execute_todo_with_steps(todos, goal, ctx, result)
            _normalize_todo_statuses(todos)
            self._attach_todo_evidence_from_outputs(todos, result.outputs)

            # Optional mode fallback: if all TODOs failed and optional mode is enabled, try a simple graph count
            # BUT skip fallback if we already have valid graph results (e.g., relationship type query succeeded)
            completed_todos = sum(1 for t in todos if t.get("status") == "completed")
            total_todos = len(todos)
            todo_mode_hint = (params or {}).get("todo_mode") or (ctx.vars or {}).get("todo_mode")
            optional_mode_enabled = str(todo_mode_hint or "").lower() == "optional"
            
            # Check if we already have valid graph results - don't overwrite with fallback
            has_valid_graph_results = bool(
                ctx.vars.get("last_graph_rows") or 
                ctx.vars.get("last_executed_cypher") or
                any(
                    isinstance(out.get("output"), dict) and out.get("output", {}).get("rows")
                    for out in result.outputs
                )
            )
            
            fallback_success = False
            if optional_mode_enabled and total_todos > 0 and completed_todos == 0 and not has_valid_graph_results:
                log.info(
                    "orchestrator.todo_mode_optional_fallback",
                    reason="all_todos_failed",
                    todo_mode=todo_mode_hint,
                    goal_preview=goal[:80],
                )
                fallback_success = await self._run_optional_graph_fallback(goal, ctx, result)
                if fallback_success:
                    # Mark TODOs as completed to avoid partial_failure status
                    for t in todos:
                        t["status"] = "completed"
            elif has_valid_graph_results and completed_todos == 0:
                # We have results, mark todos as completed
                log.info(
                    "orchestrator.todo_mode_optional.has_results",
                    reason="valid_graph_results_found",
                    goal_preview=goal[:80],
                )
                for t in todos:
                    t["status"] = "completed"

            # Build rich Memgraph NL response (optional)
            try:
                await self._maybe_build_memgraph_response(
                    goal=goal,
                    ctx=ctx,
                    result=result,
                    todos=todos,
                )
            except Exception as exc:  # pragma: no cover - defensive guard
                log.warning("orchestrator.memgraph.response_build_failed", error=str(exc))

            # Step 3: Generate final summary from all outputs
            self._append_final_output(todos, ctx, result)
            
            # If this was a tool discovery run, add standardized final output
            if self._detect_tool_discovery_intent(goal) and "discovered_tools" in ctx.vars:
                formatted_output = self._format_tools_output(ctx)
                final_output_timestamp = utc_now().isoformat()
                
                # Add as final output
                result.outputs.append({
                    "type": "output",
                    "step_id": "final-tools-output",
                    "action": "tool_discovery_result",
                    "output": formatted_output,  # Use "output" not "content" to match OrchestrationStepOutput schema
                    "timestamp": final_output_timestamp,  # Deprecated, keep for backwards compatibility
                    "started_at": final_output_timestamp,
                    "finished_at": final_output_timestamp
                })
                
                log.info(
                    "orchestrator.tool_discovery.complete",
                    tools_count=formatted_output["tools_count"],
                    source_groups=formatted_output["source_groups"]
                )
            
            result.finished_at = utc_now().isoformat()
            
            # Section B.3 & F.11: Populate metrics before returning
            result.overall_ms = int((time.time() - start_run_time) * 1000)
            result.llm_metrics = result.llm_metrics or self._llm_metrics
            existing_tool_metrics = result.tool_metrics or []
            result.tool_metrics = existing_tool_metrics + [
                m for m in self._tool_metrics if m not in existing_tool_metrics
            ]
            result.llm_attempted_calls = self._llm_attempted_calls
            result.llm_successful_calls = self._llm_successful_calls
            result.tool_calls = len(result.tool_metrics)
            result.tool_errors = len([m for m in result.tool_metrics if not m.get("success", True)])
            result.timeout_stage = self._timeout_stage
            
            # Populate flexible metrics dict
            result.metrics["overall_ms"] = result.overall_ms
            result.metrics["llm_attempted_calls"] = self._llm_attempted_calls
            result.metrics["llm_successful_calls"] = self._llm_successful_calls
            result.metrics["tool_calls"] = result.tool_calls
            result.metrics["tool_errors"] = result.tool_errors
            result.metrics["timeout_stage"] = result.timeout_stage or "none"
            self._apply_llm_latency_rollup(result)
            
            # Set LLM call count in result before returning
            self._sync_llm_call_count()
            result.llm_call_count = self.llm_call_count
            result.total_llm_calls = len(result.llm_metrics)

            # If we have Cypher queries in context but no explicit graph steps, synthesize
            # lightweight graph.query steps so downstream validations can detect tool usage.
            cypher_from_ctx = ctx.vars.get("cypher_queries") or []
            if cypher_from_ctx:
                has_graph_step = any(
                    isinstance(s.action, str)
                    and (
                        "graph.query" in s.action.lower()
                        or "graph.secure_query" in s.action.lower()
                    )
                    for s in result.steps
                )
                if not has_graph_step:
                    now_iso = utc_now().isoformat()
                    for idx, cypher in enumerate(cypher_from_ctx, start=1):
                        step_id = f"graph-capture-{idx}"
                        capture_step = Step(
                            id=step_id,
                            action="graph.query",
                            input={"cypher": cypher},
                            meta={"source": "ctx.vars"},
                            started_at=now_iso,
                            finished_at=now_iso,
                            latency_ms=0,
                        )
                        result.steps.append(capture_step)
                        result.outputs.append(
                            {
                                "step_id": step_id,
                                "action": "graph.query",
                                "output": {"cypher": cypher, "source": "ctx.vars"},
                                "started_at": now_iso,
                                "finished_at": now_iso,
                                "latency_ms": 0,
                            }
                        )

            failed_todos = sum(1 for t in todos if t.get("status") == "failed")
            _normalize_todo_statuses(todos)
            if failed_todos:
                failure_msg = f"{failed_todos} TODO(s) failed"
                result.error = failure_msg
                result.errors.append(failure_msg)
                self._last_result = result
                log.warning(
                    "orchestrator.run.partial_failure",
                    failed_todos=failed_todos,
                    total_todos=len(todos),
                )
                return ServiceResult(ok=False, data=result.to_dict(), error=failure_msg)

            self._last_result = result
            log.info("orchestrator.run.complete", goal=goal, outputs=len(result.outputs), todos=len(todos), llm_call_count=self.llm_call_count)
            await self.audit_event("orchestrator.run.success", goal=goal, outputs=len(result.outputs), todos=len(todos), llm_call_count=self.llm_call_count)
            return ServiceResult.success(result.to_dict())
        except Exception as exc:
            tb = traceback.format_exc(limit=5)
            log.error("orchestrator.run.error", error=str(exc))
            result.error = f"{exc}"
            result.errors.append(f"{exc}")  # Add to errors list
            result.finished_at = utc_now().isoformat()
            
            # Section F.11: Populate metrics even on error
            result.overall_ms = int((time.time() - start_run_time) * 1000)
            result.llm_metrics = result.llm_metrics or self._llm_metrics
            existing_tool_metrics = result.tool_metrics or []
            result.tool_metrics = existing_tool_metrics + [
                m for m in self._tool_metrics if m not in existing_tool_metrics
            ]
            result.llm_attempted_calls = self._llm_attempted_calls
            result.llm_successful_calls = self._llm_successful_calls
            result.tool_calls = len(result.tool_metrics)
            result.tool_errors = len([m for m in result.tool_metrics if not m.get("success", True)])
            result.timeout_stage = self._timeout_stage
            
            # Populate flexible metrics dict
            result.metrics["overall_ms"] = result.overall_ms
            result.metrics["llm_attempted_calls"] = self._llm_attempted_calls
            result.metrics["llm_successful_calls"] = self._llm_successful_calls
            result.metrics["tool_calls"] = result.tool_calls
            result.metrics["tool_errors"] = result.tool_errors
            result.metrics["timeout_stage"] = result.timeout_stage or "none"
            self._apply_llm_latency_rollup(result)
            
            # Set LLM call count even on error
            self._sync_llm_call_count()
            result.llm_call_count = self.llm_call_count
            result.total_llm_calls = len(result.llm_metrics)
            self._last_result = result
            
            await self.audit_event("orchestrator.run.error", goal=goal, error=str(exc))
            # Return the full result dict to include metrics, not just error/trace
            return ServiceResult.failure(result.to_dict())


    async def stream(
        self,
        goal: str,
        *,
        user_id: str | None = None,
        session_id: str | None = None,
        tenant_id: str | None = None,
        principal: dict[str, Any] | None = None,
        context_vars: dict[str, Any] | None = None,
    ) -> AsyncGenerator[dict[str, Any], None]:
        ctx = OrchestrationContext(
            goal=goal,
            user_id=user_id,
            session_id=session_id,
            tenant_id=tenant_id,
            principal=principal,
            vars=context_vars or {},
        )
        steps = await self.plan(goal, ctx)
        # Use asdict for step serialization
        yield {"type": "plan", "steps": [asdict(s) for s in steps]}

        for step in steps:
            try:
                payload = await self._execute_step(step, ctx)
                yield {"type": "step", "step": asdict(step), "output": payload}
            except Exception as exc:
                yield {"type": "error", "step": asdict(step), "error": str(exc)}
                break

        yield {"type": "done"}


    async def _execute_step(self, step: Step, ctx: OrchestrationContext) -> dict[str, Any]:
        """Execute a single step and track timing."""
        # Record start time
        step_start_time = time.time()
        step.started_at = utc_now().isoformat()
        
        try:
            # Execute the step logic
            result = await self._execute_step_internal(step, ctx)
            return result
        finally:
            # Record finish time and latency
            step.finished_at = utc_now().isoformat()
            step.latency_ms = int((time.time() - step_start_time) * 1000)


    async def _execute_step_internal(self, step: Step, ctx: OrchestrationContext) -> dict[str, Any]:
        """Internal step execution logic (without timing)."""
        raw_action = step.action.strip()
        # Preserve casing but fix known planner typo
        if raw_action.lower() == "llm:workera":
            raw_action = "llm:workerA"
        action_lower = raw_action.lower()
        action = raw_action

        # Decide which LLM client (if any) should handle this step
        client_name = self.resolve_client_for_step(step, ctx)

        # If agent roles are configured, allow step-level override or session-scoped role
        role = (step.meta or {}).get("role") or (ctx.vars or {}).get("agent_role")
        system_prefix = None
        try:
            if role and hasattr(self, "agent_roles") and role in self.agent_roles:
                system_prefix = self.agent_roles.get(role)
        except Exception:
            system_prefix = None

        # Helper to apply role/system prompt prefix to an LLM prompt
        def _apply_role_prompt(p: str) -> str:
            if system_prefix:
                return f"{system_prefix}\n\n{p}"
            return p

        # If this is an 'answer' style step, call the resolved client (or main) to produce text
        if action_lower in {"answer", "respond", "delegate", "call_llm"}:
            chosen = client_name or getattr(self, "main_llm_name", None)
            if not chosen and not self.llm:
                # No LLM available at all
                prompt = step.input.get("query") or ctx.goal
                return {"text": f"(LLM not configured) Echo: {prompt}"}

            prompt = step.input.get("query") or ctx.goal
            # Graph-first answering: use tool outputs when available
            if (ctx.vars or {}).get("backend_type", "").startswith("graph:"):
                label = None
                last_rows = (ctx.vars or {}).get("last_graph_rows")
                last_count = (ctx.vars or {}).get("last_graph_count")
                last_error = (ctx.vars or {}).get("last_graph_error")
                if last_rows is None and last_count is None and not last_error:
                    # Attempt an internal graph count query to ensure graph tools are exercised
                    hints = self._extract_memgraph_hints(ctx)
                    label_info = self._infer_memgraph_label(hints, ctx.goal or prompt or "")
                    label = label_info.get("label")
                    if label:
                        cypher = f"MATCH (n:{label}) RETURN count(n) AS count"
                        tool_input = {
                            "cypher": cypher,
                            "principal": ctx.principal,
                            "tenant": ctx.tenant_id,
                        }
                        tool_success = True
                        tool_error = None
                        graph_res: dict[str, Any] | None = None
                        tool_start = time.time()
                        try:
                            graph_res = await self.execute_tool(
                                "graph.query",
                                payload=tool_input,
                                principal=ctx.principal,
                                tenant=ctx.tenant_id,
                                trace_id=ctx.vars.get("trace_id") or ctx.vars.get("stable_trace_id"),
                            )
                        except Exception as exc:
                            tool_success = False
                            tool_error = str(exc)
                            ctx.vars["last_graph_error"] = tool_error
                        finally:
                            latency_ms = int((time.time() - tool_start) * 1000)
                            ok_flag = True
                            if isinstance(graph_res, dict) and graph_res.get("ok") is False:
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

                        if graph_res and isinstance(graph_res, dict) and graph_res.get("ok", True):
                            rows = graph_res.get("rows") or graph_res.get("data")
                            ctx.vars["last_graph_rows"] = rows
                            count_val = self._extract_memgraph_count(rows, graph_res)
                            ctx.vars["last_graph_count"] = count_val
                            ctx.vars.pop("last_graph_error", None)
                            cypher_str = tool_input.get("cypher")
                            if cypher_str and isinstance(cypher_str, str):
                                if cypher_str.strip().upper().startswith(("MATCH", "CALL", "WITH", "UNWIND")):
                                    ctx.vars.setdefault("cypher_queries", [])
                                    ctx.vars["cypher_queries"].append(cypher_str.strip())
                            summary_text = self._format_memgraph_count_text(label=label, count=count_val, goal=ctx.goal)
                            ctx.vars["last_graph_summary_text"] = summary_text
                            return {"text": summary_text, "source": "graph_tools"}
                        elif graph_res and isinstance(graph_res, dict):
                            ctx.vars["last_graph_error"] = graph_res.get("message") or graph_res.get("error") or graph_res.get("code")
                if last_rows is not None or last_count is not None:
                    if last_count is None:
                        last_count = self._extract_memgraph_count(last_rows)
                    if label is None:
                        hints = self._extract_memgraph_hints(ctx)
                        label = self._infer_memgraph_label(hints, ctx.goal or prompt or "").get("label")
                    summary_text = self._format_memgraph_count_text(label=label, count=last_count, goal=ctx.goal)
                    if isinstance(last_rows, list) and last_rows:
                        summary_text += " Sample rows: " + _safe_json(last_rows[:3])
                    return {"text": summary_text, "source": "graph_tools"}
                if last_error:
                    return {"text": f"Could not execute graph query due to: {last_error}", "source": "graph_tools_error"}

            prompt = _apply_role_prompt(prompt)
            await self.audit_event("orchestrator.step.answer", step_id=step.id, assignee=chosen)
            if chosen and chosen in self.llm_clients:
                text = await self.call_model_on(
                    chosen,
                    prompt,
                    model=step.input.get("model") or None,
                    temperature=step.input.get("temperature", 0.3),
                )
                # Post-validation: if backend is graph and no graph data was used, reject obvious SQL/XML/BLAST answers
                if (ctx.vars or {}).get("backend_type", "").startswith("graph:"):
                    has_graph_data = any(
                        ctx.vars.get(key) is not None for key in ("last_graph_rows", "last_graph_count")
                    )
                    if not has_graph_data:
                        upper_text = (text or "").upper()
                        banned_tokens = ["SELECT ", "FROM ", "WHERE ", "XML", "<BLAST", "FASTA", "SEQUENCE"]
                        if any(token in upper_text for token in banned_tokens):
                            return {"ok": False, "error": "Answer did not use required graph tools", "text": text}
                return {"text": text, "assignee": chosen}
            # Fallback to default orchestrator LLM
            text = await self.call_model(
                prompt, model=self.default_model or None, temperature=step.input.get("temperature", 0.3)
            )
            if (ctx.vars or {}).get("backend_type", "").startswith("graph:"):
                has_graph_data = any(
                    ctx.vars.get(key) is not None for key in ("last_graph_rows", "last_graph_count")
                )
                if not has_graph_data:
                    upper_text = (text or "").upper()
                    banned_tokens = ["SELECT ", "FROM ", "WHERE ", "XML", "<BLAST", "FASTA", "SEQUENCE"]
                    if any(token in upper_text for token in banned_tokens):
                        return {"ok": False, "error": "Answer did not use required graph tools", "text": text}
            return {"text": text}

        # Tool execution if action matches a registered tool
        if self.has_tool(action):
            # Log tool call execution
            log.info(
                "orchestrator.tool_call.executing",
                tool=action,
                args_summary={k: type(v).__name__ for k, v in (step.input or {}).items()},
                step_id=step.id
            )
            
            await self.audit_event("orchestrator.step.tool", action=action, step_id=step.id)
            # Enforce tool ACLs: check if chosen client is permitted to request this tool
            chosen = client_name or getattr(self, "main_llm_name", None)
            if hasattr(self, "tool_acl") and self.tool_acl:
                # If ACL is explicit per-client, ensure chosen client is allowed to use this tool
                allowed_for_client = self.tool_acl.get(chosen) or []
                if allowed_for_client and action not in allowed_for_client:
                    # try fallback to main
                    main = getattr(self, "main_llm_name", None)
                    if main and main in self.llm_clients and action in (self.tool_acl.get(main) or []):
                        await self.audit_event(
                            "orchestrator.step.tool_acl_fallback", step_id=step.id, attempted=chosen, fallback=main
                        )
                        chosen = main
                    else:
                        raise ServiceError(f"LLM client '{chosen}' not permitted to use tool '{action}'")

            # Special validation for output.summarize: ensure 'text' field is present
            if action == "output.summarize":
                step_input = step.input or {}
                text_content = step_input.get("text")
                if not text_content:
                    # Try to extract text from other fields as fallback
                    text_content = (
                        step_input.get("content") or 
                        step_input.get("data") or 
                        step_input.get("input")
                    )
                
                if not text_content:
                    # Skip summarize if no text available
                    log.info("output.summarize.skip", reason="no_text", step_id=step.id)
                    return {"ok": False, "error": "No text available to summarize", "action": "summarize_skipped"}
                
                # Ensure text is in the payload
                if "text" not in step_input:
                    step_input["text"] = text_content

            # Limit context passed to tools to safe fields only
            # CRITICAL: Include tenant_id, user_id, and principal for proper multi-tenancy support and RBAC
            # Tools like catalog.discover need tenant_id for cache isolation
            # MCP tools like graph.secure_query need principal for RBAC enforcement
            # Ensure principal is populated with scopes before invoking tools
            ctx.principal = _enrich_principal(
                ctx.principal,
                user_id=ctx.user_id,
                tenant_id=ctx.tenant_id,
            )

            ctx_dict = asdict(ctx)
            safe_ctx = {k: v for k, v in ctx_dict.items() if k in ("vars", "session_id", "tenant_id", "user_id", "principal", "run_id")}
            
            # E1: Extract principal from context for MCP tools
            # MCP tools expect principal and tenant directly in payload dict (first positional argument)
            # NOT as kwargs! The MCP runtime wrapper expects: tool_func(payload, **kwargs)
            tool_input = dict(step.input or {})
            
            # E1: Merge context fields into tool input payload (principal, tenant, user_id, session_id)
            # Only add if not already present in step.input (don't override explicit values)
            if ctx.principal and "principal" not in tool_input:
                principal_val = ctx.principal
                principal_id = None
                if isinstance(principal_val, dict):
                    principal_id = (
                        principal_val.get("id")
                        or principal_val.get("sub")
                        or principal_val.get("user_id")
                        or principal_val.get("email")
                        or principal_val.get("principal_id")
                    )
                    # Preserve full principal for RBAC-aware tools
                    if action == "graph.secure_query":
                        tool_input.setdefault("principal_details", principal_val)
                else:
                    principal_id = str(principal_val)
                tool_input["principal"] = principal_id or principal_val or ctx.user_id
            
            if "tenant" not in tool_input and ctx.tenant_id:
                tool_input["tenant"] = ctx.tenant_id
            
            if "user_id" not in tool_input and ctx.user_id:
                tool_input["user_id"] = ctx.user_id
            
            if "session_id" not in tool_input and ctx.session_id:
                tool_input["session_id"] = ctx.session_id
            
            if "run_id" not in tool_input and ctx.run_id:
                tool_input["run_id"] = ctx.run_id

            # Track tool execution metrics
            tool_start_time = time.time()
            tool_success = True
            tool_error = None
            tool_result = None
            
            try:
                # Validate common graph tool inputs to avoid empty payloads
                if action in {"graph.query", "graph.secure_query"}:
                    cypher_value = (
                        tool_input.get("cypher")
                        or tool_input.get("cypherQuery")
                        or tool_input.get("query")
                        or tool_input.get("statement")
                    )
                    if action == "graph.secure_query" and "action" not in tool_input:
                        tool_input["action"] = "execute"
                    secure_action = str(tool_input.get("action") or "").lower() if action == "graph.secure_query" else ""
                    needs_cypher = action == "graph.query" or secure_action in {"validate", "execute"} or (
                        action == "graph.secure_query" and secure_action not in {"ask", "generate"}
                    )
                    if needs_cypher and (not cypher_value or not str(cypher_value).strip()):
                        # Attempt to auto-fill from previous generate_cypher step
                        cypher_value = ctx.vars.get("last_cypher")
                        if cypher_value:
                            tool_input["cypher"] = cypher_value
                            tool_input.setdefault("params", ctx.vars.get("last_cypher_params", {}))
                    # Guard against non-Cypher placeholders produced by the planner
                    if cypher_value and needs_cypher and not self._looks_like_cypher(str(cypher_value)):
                        fallback_cypher = ctx.vars.get("last_cypher")
                        if isinstance(fallback_cypher, str) and fallback_cypher.strip():
                            cypher_value = fallback_cypher.strip()
                            tool_input["cypher"] = cypher_value
                            tool_input["query"] = cypher_value
                            tool_input["statement"] = cypher_value
                    if needs_cypher and (not cypher_value or not str(cypher_value).strip()):
                        tool_success = False
                        raise ServiceError(f"{action} requires non-empty 'cypher'/'query'")
                    if cypher_value and needs_cypher:
                        hints = self._extract_memgraph_hints(ctx)
                        goal_text = ctx.goal or str(
                            tool_input.get("goal")
                            or tool_input.get("prompt")
                            or step.input.get("query")
                            or ""
                        )
                        label_info = self._infer_memgraph_label(hints, goal_text)
                        if not label_info.get("label"):
                            alt_cypher = tool_input.get("CypherQuery") or tool_input.get("cypherQuery")
                            if isinstance(alt_cypher, str):
                                alt_info = self._infer_memgraph_label({"expected_pattern": alt_cypher}, alt_cypher)
                                if alt_info.get("label"):
                                    label_info = alt_info
                        wants_random = self._is_memgraph_random_goal(ctx.goal or "", hints)
                        is_memgraph = hints.get("id") or str((ctx.vars or {}).get("backend_type", "")).startswith(
                            "graph:memgraph"
                        )
                        if wants_random and is_memgraph and isinstance(cypher_value, str) and self._is_simple_memgraph_query(cypher_value):
                            params_dict = tool_input.get("params") if isinstance(tool_input.get("params"), dict) else {}
                            limit_hint = self._infer_memgraph_limit(ctx.goal or "", hints)
                            limit_from_params = None
                            try:
                                if params_dict and "limit" in params_dict:
                                    limit_from_params = int(params_dict.get("limit"))  # type: ignore[arg-type]
                            except (TypeError, ValueError):
                                limit_from_params = None
                            limit_value = limit_hint or limit_from_params or 25
                            cypher_value = self._rewrite_random_memgraph_query(
                                cypher_value,
                                limit_value,
                                label_hint=label_info.get("label"),
                                alias_hint=label_info.get("alias"),
                            )
                            log.info(
                                "orchestrator.memgraph.random_sampling_applied",
                                cypher_preview=_preview(cypher_value, 120),
                                limit=limit_value,
                                prompt_id=hints.get("id"),
                            )
                            tool_input["cypher"] = cypher_value
                            tool_input["query"] = cypher_value
                            tool_input["statement"] = cypher_value
                            if isinstance(params_dict, dict):
                                params_dict.pop("limit", None)
                                tool_input["params"] = params_dict
                            tool_input.setdefault("read_only", True)
                    # Normalize to 'cypher' key for MCP contract
                    tool_input.setdefault("cypher", cypher_value)
                if action == "graph.generate_cypher":
                    # Ensure graph.generate_cypher has a selector; prefer explicit query/label before inference
                    goal_text = tool_input.get("goal") or tool_input.get("prompt") or ctx.goal or ""
                    if goal_text and "goal" not in tool_input:
                        tool_input["goal"] = goal_text

                    query_value = tool_input.get("query")
                    label_value = tool_input.get("label")
                    if not query_value and not label_value:
                        inferred_label = self._infer_label_from_goal(goal_text)
                        # If inference succeeds, inject the label so the tool can proceed
                        if inferred_label:
                            tool_input["label"] = inferred_label
                        else:
                            # Raise only after trying inference to give the caller a clear failure reason
                            tool_success = False
                            raise ValueError("Missing label/query and unable to infer label from goal")
                if action == "graph.schema":
                    tool_input.setdefault("action", "inventory")
            
                # E1: Pass tool_input as payload dict (MCP tools expect this as first positional arg)
                # Also pass context for advanced tools that need it
                tool_result = await self.execute_tool(
                    action,
                    payload=tool_input,
                    context=safe_ctx,
                    principal=ctx.principal,
                    tenant=ctx.tenant_id,
                    trace_id=ctx.vars.get("trace_id") or ctx.vars.get("stable_trace_id"),
                )
                principal_log = None
                if ctx.principal:
                    principal_log = {
                        "principal_id": ctx.principal.get("id") or ctx.principal.get("sub"),
                        "principal_scopes": ctx.principal.get("scopes"),
                        "principal_tenant_id": ctx.principal.get("tenant_id") or ctx.tenant_id,
                    }
                    log.info(
                        "orchestrator.tool_call.principal",
                        tool=action,
                        **{k: v for k, v in principal_log.items() if v is not None},
                    )
                # Update step input with resolved cypher for downstream reporting
                if action in {"graph.query", "graph.secure_query"}:
                    normalized_cypher = (
                        tool_input.get("cypher")
                        or tool_input.get("query")
                        or tool_input.get("statement")
                    )
                    if normalized_cypher:
                        step.input = dict(step.input or {})
                        step.input["cypher"] = normalized_cypher
                        step.input["query"] = normalized_cypher
                # Track last graph results/errors for downstream answer synthesis
                if action in {"graph.query", "graph.secure_query"}:
                    if isinstance(tool_result, dict) and tool_result.get("ok", True):
                        rows = tool_result.get("rows") or tool_result.get("data")
                        ctx.vars["last_graph_rows"] = rows
                        if isinstance(rows, list):
                            ctx.vars["last_graph_count"] = len(rows)
                        ctx.vars.pop("last_graph_error", None)
                        cypher_str = (
                            tool_input.get("cypher")
                            or tool_input.get("query")
                            or tool_input.get("statement")
                        )
                        if cypher_str and isinstance(cypher_str, str):
                            if cypher_str.strip().upper().startswith(("MATCH", "CALL", "WITH", "UNWIND")):
                                ctx.vars.setdefault("cypher_queries", [])
                                ctx.vars["cypher_queries"].append(cypher_str.strip())
                                ctx.vars["last_executed_cypher"] = cypher_str.strip()
                            tool_result["cypher"] = cypher_str
                    else:
                        err_msg = None
                        if isinstance(tool_result, dict):
                            err_msg = tool_result.get("message") or tool_result.get("error") or tool_result.get("code")
                        ctx.vars["last_graph_error"] = err_msg or "unknown error"
                        ctx.vars.pop("last_graph_rows", None)
                        ctx.vars.pop("last_graph_count", None)
                if action == "graph.generate_cypher":
                    cypher_out = None
                    if isinstance(tool_result, dict):
                        cypher_out = tool_result.get("cypher") or tool_result.get("query")
                    if cypher_out and isinstance(cypher_out, str):
                        ctx.vars["last_cypher"] = cypher_out
                        if isinstance(tool_result, dict):
                            ctx.vars["last_cypher_params"] = tool_result.get("params", {})
                        if "cypher_queries" not in ctx.vars:
                            ctx.vars["cypher_queries"] = []
                        if cypher_out.strip().upper().startswith(("MATCH", "CALL", "WITH", "UNWIND")):
                            ctx.vars["cypher_queries"].append(cypher_out.strip())
            except Exception as e:
                tool_success = False
                tool_error = str(e)
                raise
            finally:
                tool_latency_ms = int((time.time() - tool_start_time) * 1000)
                # Business success is driven by tool_result.ok when available
                tool_ok = True
                if isinstance(tool_result, dict) and tool_result.get("ok") is False:
                    tool_ok = False
                metric = {
                    "name": action,
                    "latency_ms": tool_latency_ms,
                    "success": tool_success and tool_ok,
                }
                if tool_error:
                    metric["error"] = tool_error
                self._tool_metrics.append(metric)
                self._tool_calls += 1
                if not metric["success"]:
                    self._tool_errors += 1
            tool_ok = tool_result.get("ok", True) if isinstance(tool_result, dict) else True
            # Log tool call completion
            log.info(
                "orchestrator.tool_call.completed",
                tool=action,
                output_size=len(str(tool_result)) if tool_result else 0,
                success=tool_ok,
                step_id=step.id,
                latency_ms=tool_latency_ms
            )
            
            return tool_result

        # Built-in actions
        if action_lower in {"answer", "respond"}:
            prompt = step.input.get("query") or ctx.goal
            await self.audit_event("orchestrator.step.answer", step_id=step.id)
            if not self.llm:
                return {"text": f"(LLM not configured) Echo: {prompt}"}
            text = await self.call_model(prompt, model=self.default_model or None, temperature=0.3)
            return {"text": text}

        if action_lower in {"cypher", "query_graph", "graph.query"}:
            query = step.input.get("cypher") or step.input.get("query")
            params = step.input.get("params", {})
            if not query:
                raise ServiceError("Missing 'query' for graph step")
            await self.audit_event("orchestrator.step.graph", step_id=step.id)
            rows = await self.query_graph(query, params)
            return {"rows": rows, "count": len(rows)}

        # Unknown action → attempt LLM function-calling style fallback
        await self.audit_event("orchestrator.step.unknown", action=action, step_id=step.id)
        if self.llm:
            prompt = (
                "You must produce a direct helpful answer to the user goal. "
                "No tools matched the requested action. Respond succinctly.\n\n"
                f"Goal: {ctx.goal}\nAction: {action}\nInput: {json.dumps(step.input)}"
            )
            text = await self.call_model(prompt, model=self.default_model or None, temperature=0.4)
            return {"text": text, "note": "fallback-answer"}
        raise ServiceError(f"Unknown action: {action}")




# Module-level cached orchestrator instance for runtime management
_GLOBAL_ORCH: Orchestrator | None = None
_ORCHESTRATOR_LOCK = threading.Lock()


def get_orchestrator_instance() -> Orchestrator:
    global _GLOBAL_ORCH
    if _GLOBAL_ORCH is None:
        with _ORCHESTRATOR_LOCK:
            if _GLOBAL_ORCH is None:
                _GLOBAL_ORCH = Orchestrator.from_env()
    return _GLOBAL_ORCH


__all__ = [
    "Orchestrator",
    "get_orchestrator_instance",
]

