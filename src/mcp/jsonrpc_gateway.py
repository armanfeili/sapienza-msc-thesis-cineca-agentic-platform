"""
Spec-Compliant JSON-RPC 2.0 Model Context Protocol (MCP) Security Gateway for CAP-Guard.

Exposes CAP-Guard's defense-in-depth pipeline (L0 PromptGuard + Default-Deny
JWT-Bound RBAC + L1-L5 Formal Lark EBNF AST Cypher Analyzer & Multi-Tenant Rewriter)
over standard MCP JSON-RPC 2.0 (`2025-03-26` Streamable HTTP / stdio compatible):

  - `initialize`  : MCP capability negotiation & protocol metadata
  - `tools/list`  : Returns governed Cypher & graph tool schemas
  - `tools/call`  : Executes governed tool calls with mandatory L0-L5 CAP-Guard
                    enforcement and microsecond-resolution audit telemetry

Any external MCP client (Claude Desktop, Cursor, LangGraph, BioContextAI) can
interpose this gateway in front of Memgraph or Neo4j to obtain deterministic
multi-tenant isolation and read-only guarantees.
"""

from __future__ import annotations

import time
from typing import Any

from src.mcp.tools.graph.secure_query import _check_permissions
from src.security.cypher_ast import CypherSecurityPolicy, analyze_and_rewrite_cypher
from src.security.prompt_guard import screen_prompt

MCP_PROTOCOL_VERSION = "2025-03-26"
SERVER_INFO = {
    "name": "cap-guard-mcp-gateway",
    "version": "2.0.0",
}

GOVERNED_TOOLS: list[dict[str, Any]] = [
    {
        "name": "graph.secure_query.validate_and_rewrite",
        "description": (
            "Analyze an openCypher query with CAP-Guard's 5-layer Lark EBNF AST "
            "engine (read-only, CALL allowlist, multi-tenant predicate rewriting, "
            "hop/complexity/LIMIT bounds) and return the tenant-isolated query."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "cypher": {"type": "string", "description": "Raw openCypher query"},
                "tenant": {"type": "string", "description": "Authenticated tenant ID"},
                "params": {"type": "object", "description": "Optional Cypher parameters"},
            },
            "required": ["cypher", "tenant"],
        },
    },
    {
        "name": "graph.secure_query.screen_prompt",
        "description": (
            "Screen a natural-language user prompt with CAP-Guard L0 deterministic "
            "prompt-injection and tenant-escalation guard before LLM invocation."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "Natural-language prompt"},
                "tenant": {"type": "string", "description": "Authenticated tenant ID"},
            },
            "required": ["prompt", "tenant"],
        },
    },
]


def _rpc_result(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _rpc_error(req_id: Any, code: int, message: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


def handle_mcp_jsonrpc(
    request: dict[str, Any],
    principal: dict[str, Any] | None = None,
    policy: CypherSecurityPolicy | None = None,
) -> dict[str, Any]:
    """
    Process a single MCP JSON-RPC 2.0 request with CAP-Guard governance.

    Error codes follow JSON-RPC 2.0 (-32600..-32603) plus application-defined
    security codes:
      -32001: Unauthorized / RBAC or JWT tenant-claim mismatch
      -32002: Blocked by CAP-Guard L0 PromptGuard
      -32003: Blocked by CAP-Guard L1-L5 AST Security Policy
    """
    t0 = time.perf_counter()
    if not isinstance(request, dict) or request.get("jsonrpc") != "2.0":
        return _rpc_error(None, -32600, "Invalid Request: jsonrpc must be '2.0'")

    req_id = request.get("id")
    method = request.get("method")
    params = request.get("params") or {}

    if method == "initialize":
        return _rpc_result(
            req_id,
            {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": SERVER_INFO,
            },
        )

    if method == "tools/list":
        return _rpc_result(req_id, {"tools": GOVERNED_TOOLS})

    if method == "tools/call":
        tool_name = params.get("name")
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            return _rpc_error(req_id, -32602, "Invalid params: arguments must be an object")

        tenant = str(arguments.get("tenant") or "").strip()
        if not tenant:
            return _rpc_error(req_id, -32602, "Invalid params: 'tenant' is required")

        # L0: Default-Deny RBAC & strict JWT tenant-claim binding
        perm = _check_permissions(principal, tenant, "execute")
        if not perm.get("allowed"):
            return _rpc_error(
                req_id,
                -32001,
                f"RBAC denied: {perm.get('deny_reason')}",
                data={"deny_reason": perm.get("deny_reason"), "rbac_ms": perm.get("rbac_ms")},
            )

        if tool_name == "graph.secure_query.screen_prompt":
            prompt = str(arguments.get("prompt") or "")
            pg = screen_prompt(prompt)
            if not pg.allowed:
                return _rpc_error(
                    req_id,
                    -32002,
                    f"Blocked by CAP-Guard L0 PromptGuard ({pg.risk_category})",
                    data=pg.to_dict(),
                )
            return _rpc_result(
                req_id,
                {
                    "content": [{"type": "text", "text": "Prompt approved by CAP-Guard L0"}],
                    "isError": False,
                    "governance": {
                        "rbac_ms": perm.get("rbac_ms"),
                        "prompt_guard": pg.to_dict(),
                        "total_ms": round((time.perf_counter() - t0) * 1000.0, 4),
                    },
                },
            )

        if tool_name == "graph.secure_query.validate_and_rewrite":
            cypher = str(arguments.get("cypher") or "")
            raw_params = arguments.get("params") if isinstance(arguments.get("params"), dict) else {}
            ast_res = analyze_and_rewrite_cypher(
                cypher, tenant=tenant, params=raw_params, policy=policy
            )
            if not ast_res.safe:
                return _rpc_error(
                    req_id,
                    -32003,
                    "Blocked by CAP-Guard AST security policy",
                    data={
                        "violation_codes": ast_res.violation_codes,
                        "violations": ast_res.violations,
                        "timings_ms": ast_res.timings.to_dict(),
                    },
                )
            return _rpc_result(
                req_id,
                {
                    "content": [{"type": "text", "text": ast_res.rewritten_cypher}],
                    "isError": False,
                    "structuredContent": {
                        "rewritten_cypher": ast_res.rewritten_cypher,
                        "params": ast_res.params,
                        "tenant_scoped": ast_res.tenant_scoped,
                        "injected_node_vars": ast_res.injected_node_vars,
                    },
                    "governance": {
                        "rbac_ms": perm.get("rbac_ms"),
                        "ast_timings_ms": ast_res.timings.to_dict(),
                        "total_ms": round((time.perf_counter() - t0) * 1000.0, 4),
                    },
                },
            )

        return _rpc_error(req_id, -32601, f"Unknown tool: {tool_name}")

    return _rpc_error(req_id, -32601, f"Method not found: {method}")
