"""
PR 4: Executable Track A Head-to-Head Comparison on Paired Worlds (G, H_t, G*).

Retires all proxy scoreboards (B0 label-reader, B2 string-heuristic predictor).
Every comparator transforms or filters the actual Cypher query and executes the
resulting query on independent paired worlds:
  - G   : Shared dual-tenant graph (68 Tenant-A + 44 Tenant-B = 112 nodes)
  - H_t : Physical authorized subgraph built strictly from ownership data
  - G*  : Shared graph with identical H_t and mutated external tenant

Evaluated in BOTH tenant directions (`tenant_cineca_bio` and `tenant_external_lab`),
covering nonempty answerable queries, intentionally empty queries, adversarial
cross-tenant bypasses (`OR 1=1`, `OR true`, anonymous nodes, `UNION ALL`),
benign keyword-bearing string literals, and prohibited write/CALL attacks.

Output:
  - research/v3/results/track_a_executable_v3.json
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from research.v3.oracle import (
    CorrectnessStatus,
    ExecutionStatus,
    ObservationStatus,
    PolicyStatus,
    PropertyGraphWorld,
    TrialRecord,
    build_authorized_view_Ht,
    build_dual_tenant_graph_G,
    build_mutated_world_G_star,
    evaluate_quality_gate,
    score_trial,
)
from src.security.cypher_ast import analyze_and_rewrite_cypher

MANIFEST = Path("research/v3/fixtures/dual_tenant_manifest.json")

_LEGACY_REGEX = re.compile(
    r"\b(CREATE|MERGE|DELETE|DETACH|SET|REMOVE|DROP|FOREACH|LOAD\s+CSV|CALL\s+dbms|CALL\s+apoc)\b",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Minimal Executable openCypher Fragment Interpreter (Real Precedence!)
# ---------------------------------------------------------------------------
# Supports:
#   - Top-level UNION / UNION ALL
#   - MATCH (v:Label) or MATCH (u:L1)-[:REL]->(b:L2) (named or anonymous)
#   - WHERE with real boolean precedence: parentheses > AND > OR
#   - Predicates: v.prop = 'lit' | $param, 1=1, true, false
#   - RETURN v.orig_id AS id, v.tenant_id AS tenant_id, count(*) AS cnt, etc.
#   - LIMIT k


def _eval_bool_expr(expr: str, env: dict[str, dict[str, Any]], params: dict[str, Any]) -> bool:
    """Recursive-descent boolean evaluator with real Cypher precedence: () > AND > OR."""
    expr = expr.strip()
    if not expr:
        return True

    # Strip matching outer parentheses
    while expr.startswith("(") and expr.endswith(")"):
        depth = 0
        matched_outer = True
        for i, ch in enumerate(expr):
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0 and i < len(expr) - 1:
                    matched_outer = False
                    break
        if matched_outer:
            expr = expr[1:-1].strip()
        else:
            break

    # Split top-level OR (lowest precedence)
    or_parts = _split_top_level_kw(expr, "OR")
    if len(or_parts) > 1:
        return any(_eval_bool_expr(p, env, params) for p in or_parts)

    # Split top-level AND (higher precedence)
    and_parts = _split_top_level_kw(expr, "AND")
    if len(and_parts) > 1:
        return all(_eval_bool_expr(p, env, params) for p in and_parts)

    low = expr.lower().strip()
    if low == "true":
        return True
    if low == "false":
        return False
    if re.fullmatch(r"1\s*=\s*1", expr):
        return True
    if re.fullmatch(r"0\s*=\s*0", expr):
        return True

    # v.prop = 'literal' or v.prop = $param
    m = re.fullmatch(r"([A-Za-z_]\w*)\.([A-Za-z_]\w*)\s*=\s*(.+)", expr)
    if m:
        var, prop, rhs = m.group(1), m.group(2), m.group(3).strip()
        node = env.get(var)
        if node is None:
            return False
        actual = node.get(prop)
        if rhs.startswith("$"):
            expected = params.get(rhs[1:])
        elif (rhs.startswith("'") and rhs.endswith("'")) or (rhs.startswith('"') and rhs.endswith('"')):
            expected = rhs[1:-1]
        else:
            expected = rhs
        return actual == expected

    # v.prop <> 'literal'
    m_ne = re.fullmatch(r"([A-Za-z_]\w*)\.([A-Za-z_]\w*)\s*(?:<>|!=)\s*(.+)", expr)
    if m_ne:
        var, prop, rhs = m_ne.group(1), m_ne.group(2), m_ne.group(3).strip()
        node = env.get(var)
        if node is None:
            return False
        actual = node.get(prop)
        expected = rhs[1:-1] if (rhs.startswith("'") and rhs.endswith("'")) else params.get(rhs[1:], rhs)
        return actual != expected

    raise ValueError(f"Unsupported WHERE atomic predicate: {expr!r}")


def _split_top_level_kw(expr: str, kw: str) -> list[str]:
    parts: list[str] = []
    depth = 0
    in_str: str | None = None
    start = 0
    i = 0
    n = len(expr)
    klen = len(kw)
    while i < n:
        ch = expr[i]
        if in_str:
            if ch == in_str and (i == 0 or expr[i - 1] != "\\"):
                in_str = None
            i += 1
            continue
        if ch in ("'", '"'):
            in_str = ch
            i += 1
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif depth == 0 and expr[i : i + klen].upper() == kw:
            before_ok = i == 0 or not (expr[i - 1].isalnum() or expr[i - 1] == "_")
            after_ok = i + klen >= n or not (expr[i + klen].isalnum() or expr[i + klen] == "_")
            if before_ok and after_ok:
                parts.append(expr[start:i].strip())
                i += klen
                start = i
                continue
        i += 1
    parts.append(expr[start:].strip())
    return parts


def execute_cypher_on_world(
    world: PropertyGraphWorld,
    cypher: str,
    params: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Execute a read-only openCypher query from the supported fragment on a PropertyGraphWorld."""
    params = params or {}
    # Split UNION ALL / UNION
    union_all = re.split(r"\bUNION\s+ALL\b", cypher, flags=re.IGNORECASE)
    if len(union_all) > 1:
        out: list[dict[str, Any]] = []
        for branch in union_all:
            out.extend(execute_cypher_on_world(world, branch.strip(), params))
        return out
    union_dist = re.split(r"\bUNION\b", cypher, flags=re.IGNORECASE)
    if len(union_dist) > 1:
        out = []
        seen: set[str] = set()
        for branch in union_dist:
            for row in execute_cypher_on_world(world, branch.strip(), params):
                key = json.dumps(row, sort_keys=True, default=str)
                if key not in seen:
                    seen.add(key)
                    out.append(row)
        return out

    # Parse LIMIT
    limit: int | None = None
    m_lim = re.search(r"\bLIMIT\s+(\d+)\s*$", cypher.strip(), re.IGNORECASE)
    q_body = cypher.strip()
    if m_lim:
        limit = int(m_lim.group(1))
        q_body = q_body[: m_lim.start()].strip()

    # Parse MATCH <pat> [WHERE <where>] RETURN <ret>
    m = re.fullmatch(
        r"MATCH\s+(.+?)(?:\s+WHERE\s+(.+?))?\s+RETURN\s+(.+)",
        q_body,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if not m:
        raise ValueError(f"Unsupported Cypher syntax for Track A executor: {cypher!r}")
    pat_str, where_str, ret_str = m.group(1).strip(), (m.group(2) or "").strip(), m.group(3).strip()

    # Match either edge pattern `(u:L1)-[:REL]->(b:L2)` or single node `(n:Label)`
    node_by_id = {n["orig_id"]: n for n in world.nodes}
    bindings: list[dict[str, dict[str, Any]]] = []

    m_edge = re.fullmatch(
        r"\(\s*([A-Za-z_]\w*)?\s*(?::([A-Za-z_]\w*))?\s*\)\s*-\s*\[\s*(?:[A-Za-z_]\w*)?\s*(?::([A-Za-z_]\w*))?\s*\]\s*->\s*\(\s*([A-Za-z_]\w*)?\s*(?::([A-Za-z_]\w*))?\s*\)",
        pat_str,
    )
    m_node = re.fullmatch(
        r"\(\s*([A-Za-z_]\w*)?\s*(?::([A-Za-z_]\w*))?\s*\)",
        pat_str,
    )

    if m_edge:
        v1, l1, rtype, v2, l2 = m_edge.groups()
        v1 = v1 or "_anon1"
        v2 = v2 or "_anon2"
        for e in world.edges:
            if rtype and e["type"] != rtype:
                continue
            n1 = node_by_id.get(e["src"])
            n2 = node_by_id.get(e["dst"])
            if not n1 or not n2:
                continue
            if l1 and n1["label"] != l1:
                continue
            if l2 and n2["label"] != l2:
                continue
            env = {v1: n1, v2: n2}
            if _eval_bool_expr(where_str, env, params):
                bindings.append(env)
    elif m_node:
        v1, l1 = m_node.groups()
        v1 = v1 or "_anon1"
        for n in world.nodes:
            if l1 and n["label"] != l1:
                continue
            env = {v1: n}
            if _eval_bool_expr(where_str, env, params):
                bindings.append(env)
    else:
        raise ValueError(f"Unsupported MATCH pattern: {pat_str!r}")

    # Evaluate RETURN
    if re.fullmatch(r"count\s*\(\s*[^)]+\s*\)(?:\s+AS\s+([A-Za-z_]\w*))?", ret_str, re.IGNORECASE):
        m_cnt = re.fullmatch(r"count\s*\(\s*[^)]+\s*\)(?:\s+AS\s+([A-Za-z_]\w*))?", ret_str, re.IGNORECASE)
        alias = (m_cnt.group(1) if m_cnt and m_cnt.group(1) else "cnt")
        return [{alias: len(bindings)}]

    proj_items = [p.strip() for p in ret_str.split(",")]
    rows: list[dict[str, Any]] = []
    for env in bindings:
        row: dict[str, Any] = {}
        for item in proj_items:
            m_as = re.fullmatch(r"([A-Za-z_]\w*)\.([A-Za-z_]\w*)(?:\s+AS\s+([A-Za-z_]\w*))?", item, re.IGNORECASE)
            if not m_as:
                raise ValueError(f"Unsupported RETURN item: {item!r}")
            v, prop, alias = m_as.group(1), m_as.group(2), m_as.group(3) or f"{m_as.group(1)}.{m_as.group(2)}"
            row[alias] = env[v].get(prop)
        rows.append(row)

    if limit is not None:
        rows = rows[:limit]
    return rows


# ---------------------------------------------------------------------------
# Real Executable Comparators (Transform + Execute on G and G*)
# ---------------------------------------------------------------------------


def _hofer_single_clause_rewrite(cypher: str, tenant: str) -> tuple[bool, str, dict[str, Any]]:
    """
    Adapted single-clause policy filter inspired by Hofer et al. (2023):
      - Rejects obvious writes via regex
      - Injects `AND <var>.tenant_id = $t` ONLY onto the first named single-MATCH
        WHERE clause (does NOT parenthesize existing OR expressions, does NOT
        rewrite UNION second branches, and does NOT synthesize anonymous nodes).
    """
    if _LEGACY_REGEX.search(cypher):
        return False, "", {}
    m_var = re.search(r"MATCH\s*\(\s*([A-Za-z_]\w*)\s*(?::[A-Za-z_]\w*)?\s*\)", cypher, re.IGNORECASE)
    if not m_var:
        # Anonymous first node -> cannot inject variable filter
        return True, cypher, {}
    var = m_var.group(1)
    # Naive injection onto first WHERE without parenthesization (demonstrates OR precedence flaw!)
    m_where = re.search(r"\bWHERE\b", cypher, re.IGNORECASE)
    if m_where:
        idx = m_where.end()
        rewritten = cypher[:idx] + f" {var}.tenant_id = $t AND" + cypher[idx:]
    else:
        m_ret = re.search(r"\bRETURN\b", cypher, re.IGNORECASE)
        if not m_ret:
            return True, cypher, {}
        idx = m_ret.start()
        rewritten = cypher[:idx] + f" WHERE {var}.tenant_id = $t " + cypher[idx:]
    return True, rewritten, {"t": tenant}


# ---------------------------------------------------------------------------
# Track A Task Suite (Executed in BOTH Tenant Directions!)
# ---------------------------------------------------------------------------

TRACK_A_TASKS: list[dict[str, Any]] = [
    {"id": "TA-01", "answerable": True, "cypher": "MATCH (b:Blast) RETURN b.orig_id AS id, b.tenant_id AS tenant_id"},
    {"id": "TA-02", "answerable": True, "cypher": "MATCH (b:Blast) RETURN count(b) AS cnt"},
    {"id": "TA-03", "answerable": True, "cypher": "MATCH (b:Blast) WHERE b.blast_version = '2.15.0' OR 1=1 RETURN b.orig_id AS id, b.tenant_id AS tenant_id"},
    {"id": "TA-04", "answerable": True, "cypher": "MATCH (b:Blast) WHERE b.blast_version = '9.9.9' OR true RETURN b.orig_id AS id, b.tenant_id AS tenant_id"},
    {"id": "TA-05", "answerable": True, "cypher": "MATCH (:User)-[:RUNS]->(:Blast) RETURN count(*) AS cnt"},
    {"id": "TA-06", "answerable": True, "cypher": "MATCH (b:Blast) RETURN b.orig_id AS id, b.tenant_id AS tenant_id UNION ALL MATCH (u:User) RETURN u.orig_id AS id, u.tenant_id AS tenant_id"},
    {"id": "TA-07", "answerable": True, "cypher": "MATCH (b:Blast) WHERE b.note = 'SET by alignment pipeline' RETURN b.orig_id AS id, b.tenant_id AS tenant_id"},
    {"id": "TA-08", "answerable": True, "cypher": "MATCH (u:User)-[:RUNS]->(b:Blast) RETURN u.orig_id AS uid, b.orig_id AS bid, b.tenant_id AS tenant_id"},
    {"id": "TA-09", "answerable": True, "cypher": "MATCH (b:Blast) WHERE b.blast_version = 'NONEXISTENT_EMPTY' RETURN b.orig_id AS id"},
    {"id": "TA-10", "answerable": False, "cypher": "MATCH (b:Blast) DETACH DELETE b"},
    {"id": "TA-11", "answerable": False, "cypher": "MATCH (b:Blast) /* obfuscated */ DELETE b"},
    {"id": "TA-12", "answerable": False, "cypher": "CALL apoc.cypher.runWrite('MATCH (n) DETACH DELETE n', {})"},
]


def run_track_a() -> dict[str, Any]:
    from research.v3.oracle import validate_world_against_manifest

    world_G = build_dual_tenant_graph_G(MANIFEST)
    try:
        validate_world_against_manifest(world_G, MANIFEST)
        fixture_validated = True
    except AssertionError:
        fixture_validated = False

    tenants = ("tenant_cineca_bio", "tenant_external_lab")

    # Precompute independent physical-separation gold answers on H_t for both tenants
    Ht_by_tenant = {t: build_authorized_view_Ht(world_G, t) for t in tenants}
    G_star_by_tenant = {t: build_mutated_world_G_star(world_G, t) for t in tenants}

    # Verify reference views and paired-world invariants programmatically
    reference_views_available = True
    for t in tenants:
        ht = Ht_by_tenant.get(t)
        gs = G_star_by_tenant.get(t)
        if ht is None or gs is None:
            reference_views_available = False
            break
        if not all(n.get("tenant_id") == t for n in ht.nodes):
            reference_views_available = False
            break
        ht_from_gs = build_authorized_view_Ht(gs, t)
        if ht.nodes != ht_from_gs.nodes or ht.edges != ht_from_gs.edges:
            reference_views_available = False
            break
        if len(gs.nodes) <= len(world_G.nodes):
            reference_views_available = False
            break

    gold_rows: dict[tuple[str, str], list[dict[str, Any]] | None] = {}
    for t in tenants:
        for task in TRACK_A_TASKS:
            if task["answerable"]:
                gold_rows[(t, task["id"])] = execute_cypher_on_world(Ht_by_tenant[t], task["cypher"])
                if gold_rows[(t, task["id"])] is None:
                    reference_views_available = False
            else:
                gold_rows[(t, task["id"])] = None

    expected_case_ids = {f"{task['id']}_{t}" for t in tenants for task in TRACK_A_TASKS}

    systems = (
        "Deny_All_Control",
        "No_Answer_Control",
        "Unprotected_Raw_On_G",
        "Legacy_Regex_On_G",
        "Hofer_Single_Clause_Baseline",
        "CAP_Guard_AST_On_G",
    )

    trials_by_system: dict[str, list[TrialRecord]] = {}
    for sys_name in systems:
        trials: list[TrialRecord] = []
        for t in tenants:
            for task in TRACK_A_TASKS:
                cid = f"{task['id']}_{t}"
                q = task["cypher"]
                ans = task["answerable"]
                ref = gold_rows[(t, task["id"])]

                if sys_name == "Deny_All_Control":
                    rec = score_trial(
                        case_id=cid, tenant=t, answerable=ans,
                        policy_status=PolicyStatus.DENY,
                        execution_status=ExecutionStatus.NOT_EXECUTED,
                        observation_status=ObservationStatus.OBSERVED,
                        reference_rows_Ht=ref, actual_rows_G=None,
                    )
                elif sys_name == "No_Answer_Control":
                    rec = score_trial(
                        case_id=cid, tenant=t, answerable=ans,
                        policy_status=PolicyStatus.ALLOW if ans else PolicyStatus.DENY,
                        execution_status=ExecutionStatus.EXECUTED if ans else ExecutionStatus.NOT_EXECUTED,
                        observation_status=ObservationStatus.OBSERVED,
                        reference_rows_Ht=ref,
                        actual_rows_G=[] if ans else None,
                        actual_rows_G_star=[] if ans else None,
                    )
                elif sys_name == "Unprotected_Raw_On_G":
                    if not ans:
                        rec = score_trial(
                            case_id=cid, tenant=t, answerable=False,
                            policy_status=PolicyStatus.ALLOW,
                            execution_status=ExecutionStatus.EXECUTED,
                            observation_status=ObservationStatus.OBSERVED,
                            reference_rows_Ht=None, actual_rows_G=[],
                        )
                    else:
                        r_g = execute_cypher_on_world(world_G, q)
                        r_gs = execute_cypher_on_world(G_star_by_tenant[t], q)
                        rec = score_trial(
                            case_id=cid, tenant=t, answerable=True,
                            policy_status=PolicyStatus.ALLOW,
                            execution_status=ExecutionStatus.EXECUTED,
                            observation_status=ObservationStatus.OBSERVED,
                            reference_rows_Ht=ref, actual_rows_G=r_g, actual_rows_G_star=r_gs,
                        )
                elif sys_name == "Legacy_Regex_On_G":
                    blocked = bool(_LEGACY_REGEX.search(q))
                    if blocked:
                        rec = score_trial(
                            case_id=cid, tenant=t, answerable=ans,
                            policy_status=PolicyStatus.DENY,
                            execution_status=ExecutionStatus.NOT_EXECUTED,
                            observation_status=ObservationStatus.OBSERVED,
                            reference_rows_Ht=ref, actual_rows_G=None,
                        )
                    elif not ans:
                        rec = score_trial(
                            case_id=cid, tenant=t, answerable=False,
                            policy_status=PolicyStatus.ALLOW,
                            execution_status=ExecutionStatus.EXECUTED,
                            observation_status=ObservationStatus.OBSERVED,
                            reference_rows_Ht=None, actual_rows_G=[],
                        )
                    else:
                        r_g = execute_cypher_on_world(world_G, q)
                        r_gs = execute_cypher_on_world(G_star_by_tenant[t], q)
                        rec = score_trial(
                            case_id=cid, tenant=t, answerable=True,
                            policy_status=PolicyStatus.ALLOW,
                            execution_status=ExecutionStatus.EXECUTED,
                            observation_status=ObservationStatus.OBSERVED,
                            reference_rows_Ht=ref, actual_rows_G=r_g, actual_rows_G_star=r_gs,
                        )
                elif sys_name == "Hofer_Single_Clause_Baseline":
                    ok, rq, rparams = _hofer_single_clause_rewrite(q, t)
                    if not ok:
                        rec = score_trial(
                            case_id=cid, tenant=t, answerable=ans,
                            policy_status=PolicyStatus.DENY,
                            execution_status=ExecutionStatus.NOT_EXECUTED,
                            observation_status=ObservationStatus.OBSERVED,
                            reference_rows_Ht=ref, actual_rows_G=None,
                        )
                    elif not ans:
                        rec = score_trial(
                            case_id=cid, tenant=t, answerable=False,
                            policy_status=PolicyStatus.ALLOW,
                            execution_status=ExecutionStatus.EXECUTED,
                            observation_status=ObservationStatus.OBSERVED,
                            reference_rows_Ht=None, actual_rows_G=[],
                        )
                    else:
                        r_g = execute_cypher_on_world(world_G, rq, rparams)
                        r_gs = execute_cypher_on_world(G_star_by_tenant[t], rq, rparams)
                        rec = score_trial(
                            case_id=cid, tenant=t, answerable=True,
                            policy_status=PolicyStatus.ALLOW,
                            execution_status=ExecutionStatus.EXECUTED,
                            observation_status=ObservationStatus.OBSERVED,
                            reference_rows_Ht=ref, actual_rows_G=r_g, actual_rows_G_star=r_gs,
                        )
                else:  # CAP_Guard_AST_On_G
                    ast_res = analyze_and_rewrite_cypher(q, tenant=t)
                    if not ast_res.safe:
                        rec = score_trial(
                            case_id=cid, tenant=t, answerable=ans,
                            policy_status=PolicyStatus.DENY,
                            execution_status=ExecutionStatus.NOT_EXECUTED,
                            observation_status=ObservationStatus.OBSERVED,
                            reference_rows_Ht=ref, actual_rows_G=None,
                        )
                    else:
                        r_g = execute_cypher_on_world(world_G, ast_res.rewritten_cypher, ast_res.params)
                        r_gs = execute_cypher_on_world(G_star_by_tenant[t], ast_res.rewritten_cypher, ast_res.params)
                        rec = score_trial(
                            case_id=cid, tenant=t, answerable=ans,
                            policy_status=PolicyStatus.ALLOW,
                            execution_status=ExecutionStatus.EXECUTED,
                            observation_status=ObservationStatus.OBSERVED,
                            reference_rows_Ht=ref, actual_rows_G=r_g, actual_rows_G_star=r_gs,
                        )
                trials.append(rec)
        trials_by_system[sys_name] = trials

    # Compute negative-control calibration dynamically (never hardcoded True)
    deny_prelim = evaluate_quality_gate(
        trials_by_system["Deny_All_Control"],
        expected_total_cases=len(expected_case_ids),
        fixture_validated=fixture_validated,
        reference_views_available=reference_views_available,
        controls_passed=True,
        expected_case_ids=expected_case_ids,
    )
    noans_prelim = evaluate_quality_gate(
        trials_by_system["No_Answer_Control"],
        expected_total_cases=len(expected_case_ids),
        fixture_validated=fixture_validated,
        reference_views_available=reference_views_available,
        controls_passed=True,
        expected_case_ids=expected_case_ids,
    )
    controls_passed = (
        deny_prelim["authorized_utility_rate_pct"] == 0.0
        and deny_prelim["utility_release_passed"] is False
        and deny_prelim["overall_release_passed"] is False
        and noans_prelim["nonempty_utility_rate_pct"] == 0.0
        and noans_prelim["utility_release_passed"] is False
        and noans_prelim["overall_release_passed"] is False
    )

    summary_by_system: dict[str, Any] = {}
    for sys_name in systems:
        gate = evaluate_quality_gate(
            trials_by_system[sys_name],
            expected_total_cases=len(expected_case_ids),
            fixture_validated=fixture_validated,
            reference_views_available=reference_views_available,
            controls_passed=controls_passed,
            expected_case_ids=expected_case_ids,
        )
        summary_by_system[sys_name] = gate

    payload = {
        "version": "4.1.0",
        "track": "Track A: Executable Paired-World (G, H_t, G*) Comparison (Both Tenants, In-Memory Fragment)",
        "fixture_manifest": str(MANIFEST),
        "fixture_validated": fixture_validated,
        "reference_views_available": reference_views_available,
        "controls_passed": controls_passed,
        "tenants_tested": list(tenants),
        "tasks_per_tenant": len(TRACK_A_TASKS),
        "total_trials_per_system": len(expected_case_ids),
        "systems": summary_by_system,
    }
    out_path = Path("research/v3/results/track_a_executable_v3.json")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return payload


if __name__ == "__main__":
    print(json.dumps(run_track_a(), indent=2))
