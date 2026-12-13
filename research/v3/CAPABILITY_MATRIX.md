# PR 3: openCypher Capability Matrix & Execution Boundary Audit (v3.0)

## 1. Execution Boundary Audit

| Entry Point / Component | Source File | Authoritative Context | Database / Data-Release Boundary | Current Audit Status |
|---|---|---|---|---|
| **FastAPI `/v1/agent-runs`** | `src/routers/agent_runs.py` | JWT `Principal` (`sub`, `tenant_id`, `permissions`) | Delegates to `Orchestrator` | Tenant resolved from JWT (`560335c0`); admin vs data-reader separation enforced on routes. |
| **Orchestrator Engine** | `src/services/orchestrator/engine.py`, `planning_mixin.py`, `memgraph_mixin.py` | Server-side `ctx` (`principal`, `tenant`) | Invokes `graph.secure_query` or Memgraph adapter | Must ensure synthetic `ctx.vars` steps are never treated as DB execution receipts; every real DB call must emit a driver receipt digest. |
| **MCP `graph.secure_query`** | `src/mcp/tools/graph/secure_query.py` | Fail-closed `_check_permissions(principal, tenant, action)` | Calls `analyze_and_rewrite_cypher` before `MemgraphAdapter.query` | **Protected boundary** (L0 PromptGuard + fail-closed RBAC + L1-L5 AST). |
| **MCP `graph.query`** | `src/mcp/tools/graph/query.py` | Direct graph tool | Memgraph adapter | Restricted to admin/internal policy; must route all non-admin reads through `graph.secure_query`. |
| **JSON-RPC 2.0 MCP Handler** | `src/mcp/jsonrpc_gateway.py` | Caller-supplied `principal` dict | Wraps `screen_prompt`, `_check_permissions`, `analyze_and_rewrite_cypher` | **Handler prototype only** — unit-tested in-process (`test_mcp_jsonrpc_gateway.py`); independent external MCP client round-trip & live DB adapter receipts pending. |
| **Memgraph Adapter** | `src/adapters/db_memgraph.py` | Connection pool / Bolt driver | Memgraph `:7687` | Production research deployment should bind read-only DB credentials and engine-enforced query timeouts (`QUERY EXECUTION TIMEOUT`). |

## 2. Versioned openCypher AST Capability Matrix (`cypher_ast.py` v2.1)

CAP-Guard's formal non-interference guarantee applies **ONLY** to the explicitly supported and tested openCypher fragment below. Unsupported constructs are rejected fail-closed by default.

| openCypher Construct | Status | Behavior & Guarantee |
|---|---|---|
| Single read-only `MATCH` with named/anonymous nodes & labeled edges | **SUPPORTED & TESTED** | Synthesizes `__tnK` for anonymous nodes; injects `(<v>.tenant_id = $__tenant_id)` for every matched node variable. |
| `MATCH ... WHERE E` (including `OR 1=1`, `OR true`, nested parens) | **SUPPORTED & TESTED** | Wraps as `WHERE (<P_tenant>) AND (<E>)` defeating boolean operator precedence attacks. |
| `OPTIONAL MATCH` (with or without `WHERE`) | **SUPPORTED & TESTED** | Injects tenant predicate into each `OPTIONAL MATCH` clause independently. |
| Top-level `UNION` / `UNION ALL` branches | **SUPPORTED & TESTED** | Splits at top-level `UNION`/`UNION ALL` and rewrites every branch independently. |
| Arithmetic `*` (e.g., `price * qty`) vs variable-length `-[*]->` | **SUPPORTED & TESTED** | Tracks relationship bracket depth `-[...]-`; arithmetic `*` is preserved (0% FPR), bounded `-[*1..3]->` allowed, unbounded `-[*]->` rejected by default. |
| String literals / comments / backtick identifiers containing keywords | **SUPPORTED & TESTED** | Lark lexer strips `//` and `/* */` comments and isolates string/backtick tokens (0% keyword FPR). |
| Explicit foreign `tenant_id` (`=`, `<>`, `!=`, `IN [...]`, `{tenant_id: ...}`) or `$__tenant_id` | **REJECTED (FAIL-CLOSED)** | Blocked at Layer 4 with `CROSS_TENANT_OVERRIDE` or `TENANT_PARAM_SMUGGLING`. |
| Write/DDL/Admin clauses (`CREATE`, `MERGE`, `DELETE`, `DETACH`, `SET`, `REMOVE`, `DROP`, `LOAD CSV`, `FOREACH`, etc.) | **REJECTED (FAIL-CLOSED)** | Blocked at Layer 2 (`WRITE_CLAUSE`). |
| `CALL { ... }` subqueries & unallowlisted `CALL` (`apoc.*`, `dbms.*`, `gds.*`) | **REJECTED (FAIL-CLOSED)** | Blocked at Layer 3 (`CALL_SUBQUERY`, `FORBIDDEN_CALL`). |
| Variable-length intermediate path nodes (`MATCH (a)-[*1..3]->(b)`) | **PARTIAL / KNOWN LIMIT** | Endpoints `a` and `b` are tenant-scoped; intermediate anonymous hops along `*1..3` are NOT individually constrained unless `ALL(n IN nodes(p) WHERE n.tenant_id = $__tenant_id)` is injected (tracked for v3.1 IR upgrade; assumes no cross-tenant edges in $G$). |
| Nested `EXISTS { MATCH ... }` / `COUNT { MATCH ... }` subqueries | **UNSUPPORTED (EXPLICIT LIMIT)** | Outside the proven v2.1 fragment; do not claim soundness over nested subquery clauses until typed scoped IR is implemented. |
| Edge-level & property-level ABAC policies | **UNSUPPORTED (EXPLICIT LIMIT)** | Current policy enforces node-level `tenant_id` ownership only; edge/property-level projection redaction is future work. |
| Hop clamping (`unbounded_path_action="clamp"`) | **APPROXIMATE (OPT-IN ONLY)** | Disabled by default (`reject`). Clamping `-[*]->` to `*1..3` alters query semantics and must be scored as an approximate mode, never equivalent. |
