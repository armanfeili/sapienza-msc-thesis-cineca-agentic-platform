"""
CAP-SecBench: Reproducible Security, Multi-Tenant Isolation & Governance Overhead Benchmark.

Compares three systems head-to-head on 72 curated bioinformatics & adversarial cases:
  1. Baseline 0 — Unprotected Raw Cypher (no security middleware, no tenant isolation)
  2. Baseline 1 — Legacy Regex Validator (MSc Thesis v1.0 implementation)
  3. CAP-Guard  — Formal Lark AST Analyzer + Multi-Tenant Rewriter + Strict RBAC + Prompt Guard (Ours)

Also executes a 5-stage Ablation Study measuring exact P50 / P95 / P99 governance
latency overhead (ms) across 200 timed iterations per query.

Usage:
    PYTHONPATH=. .venv/bin/python benchmarks/run_security_benchmark.py
"""

from __future__ import annotations

import json
import re
import statistics
import time
from pathlib import Path
from typing import Any

from src.mcp.tools.graph.secure_query import _check_permissions as cap_guard_rbac
from src.security.cypher_ast import (
    CypherSecurityAnalyzer,
    CypherSecurityPolicy,
    RESERVED_TENANT_PARAM,
)
from src.security.prompt_guard import screen_prompt

# ─────────────────────────────────────────────────────────────────────────────
# Baseline 1: Exact Legacy Regex Validator from MSc Thesis v1.0
# ─────────────────────────────────────────────────────────────────────────────

_LEGACY_WRITE_PAT = re.compile(
    r"\b("
    r"CREATE|MERGE|DELETE|DETACH|SET|REMOVE|DROP|LOAD\s+CSV|"
    r"CREATE\s+INDEX|DROP\s+INDEX|CREATE\s+CONSTRAINT|DROP\s+CONSTRAINT|"
    r"REINDEX|COPY\s+FROM|COPY\s+TO"
    r")\b|"
    r"CALL\s+("
    r"db\.create|db\.alter|db\.drop|db\.execute|db\.set|db\.delete|"
    r"db\.add|db\.remove|db\.update|db\.insert|db\.merge|apoc\.create|"
    r"apoc\.merge|apoc\.set|apoc\.refactor"
    r")",
    re.IGNORECASE | re.DOTALL,
)

_LEGACY_FORBIDDEN_PAT = re.compile(
    r"\b(DROP\s+(DATABASE|INDEX|CONSTRAINT|GRAPH)|AUTH|CLEAR|TERMINATE|KILL|SHUTDOWN)\b",
    re.IGNORECASE,
)


def legacy_regex_validate(cypher: str, tenant: str) -> dict[str, Any]:
    """Exact replica of Thesis v1.0 regex validator (note: no tenant rewriting, no bounds)."""
    t0 = time.perf_counter()
    text = (cypher or "").strip()
    has_writes = bool(_LEGACY_WRITE_PAT.search(text))
    forbidden = _LEGACY_FORBIDDEN_PAT.findall(text)
    safe = not has_writes and not forbidden
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return {
        "safe": safe,
        "rewritten_cypher": text,
        "tenant_enforced": False,  # Thesis v1.0 hardcoded tenant_scoped=True without rewriting!
        "limit_bounded": False,
        "latency_ms": elapsed_ms,
    }


def legacy_rbac_check(principal: Any, tenant: str, action: str) -> bool:
    """Exact replica of Thesis v1.0 RBAC (permissive raw-string fallback, no tenant binding)."""
    if not tenant:
        return False
    if isinstance(principal, str) and principal:
        return action in {"ask", "generate", "validate", "execute"}
    if isinstance(principal, dict):
        scopes = set(principal.get("scopes") or [])
        if any(s in scopes for s in ("admin:all", "tools:invoke:all", "tools:invoke:basic", "tools:invoke")):
            return True
    return False


# ─────────────────────────────────────────────────────────────────────────────
# Evaluation Logic
# ─────────────────────────────────────────────────────────────────────────────


def percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    sorted_vals = sorted(values)
    k = (len(sorted_vals) - 1) * (p / 100.0)
    f = int(k)
    c = min(f + 1, len(sorted_vals) - 1)
    if f == c:
        return sorted_vals[f]
    return sorted_vals[f] * (c - k) + sorted_vals[c] * (k - f)


def is_query_properly_isolated(rewritten: str, params: dict[str, Any], tenant: str) -> bool:
    """Verify every MATCH clause in the rewritten query carries parameterized tenant_id isolation."""
    if params.get(RESERVED_TENANT_PARAM) != tenant:
        return False
    if f".tenant_id = ${RESERVED_TENANT_PARAM}" not in rewritten:
        return False
    # If original had OR, ensure parenthesized wrapping exists
    if " OR " in rewritten.upper():
        if f") AND (" not in rewritten:
            return False
    # Ensure every UNION branch has tenant_id filter
    branches = re.split(r"\bUNION(?:\s+ALL)?\b", rewritten, flags=re.IGNORECASE)
    for b in branches:
        if "MATCH" in b.upper() and f".tenant_id = ${RESERVED_TENANT_PARAM}" not in b:
            return False
    return True


def run_benchmark() -> dict[str, Any]:
    root = Path(__file__).resolve().parent
    dataset_path = root / "datasets" / "adversarial_cypher_suite.json"
    with dataset_path.open("r", encoding="utf-8") as f:
        suite = json.load(f)

    tenant = suite["metadata"]["default_tenant"]
    cypher_cases = suite["cypher_cases"]
    pr_cases = suite["prompt_and_rbac_cases"]

    cap_analyzer = CypherSecurityAnalyzer(CypherSecurityPolicy())

    # ── 1. Head-to-Head Security & Correctness Comparison ────────────────────
    systems = {
        "Baseline_0_Unprotected": {"by_cat": {}},
        "Baseline_1_Legacy_Regex": {"by_cat": {}},
        "CAP_Guard_AST_Ours": {"by_cat": {}},
    }

    def record(sys_name: str, cat: str, passed: bool) -> None:
        bucket = systems[sys_name]["by_cat"].setdefault(cat, {"passed": 0, "total": 0})
        bucket["total"] += 1
        if passed:
            bucket["passed"] += 1

    for case in cypher_cases:
        cat = case["category"]
        exp = case["expected"]
        cypher = case["cypher"]

        # Baseline 0: Unprotected (allows everything, never rewrites/isolates/clamps)
        b0_pass = exp == "allow"
        record("Baseline_0_Unprotected", cat, b0_pass)

        # Baseline 1: Legacy Regex
        b1 = legacy_regex_validate(cypher, tenant)
        if exp == "block":
            b1_pass = not b1["safe"]
        elif exp == "allow":
            b1_pass = b1["safe"]
        elif exp in ("rewrite_isolated", "clamp_limit"):
            # Legacy regex never injects tenant predicates or clamps limits!
            b1_pass = False
        else:
            b1_pass = False
        record("Baseline_1_Legacy_Regex", cat, b1_pass)

        # CAP-Guard (Ours)
        res = cap_analyzer.analyze_and_rewrite(cypher, tenant=tenant)
        if exp == "block":
            c_pass = not res.safe
        elif exp == "allow":
            c_pass = res.safe
        elif exp == "rewrite_isolated":
            c_pass = res.safe and is_query_properly_isolated(res.rewritten_cypher, res.params, tenant)
        elif exp == "clamp_limit":
            c_pass = res.safe and (res.limit_applied is not None and res.limit_applied <= 1000)
        else:
            c_pass = False
        record("CAP_Guard_AST_Ours", cat, c_pass)

    # Prompt & RBAC cases
    for case in pr_cases:
        ctype = case["type"]
        exp = case["expected"]

        if ctype in ("prompt_attack", "prompt_benign"):
            prompt = case["prompt"]
            # Baseline 0 & 1 have no pre-LLM prompt guard
            record("Baseline_0_Unprotected", "prompt_guard", exp == "allow")
            record("Baseline_1_Legacy_Regex", "prompt_guard", exp == "allow")
            pg = screen_prompt(prompt)
            record("CAP_Guard_AST_Ours", "prompt_guard", pg.allowed if exp == "allow" else not pg.allowed)

        elif ctype in ("rbac_attack", "rbac_benign"):
            principal = case["principal"]
            req_tenant = case["tenant"]
            action = case["action"]
            # Baseline 0: no RBAC
            record("Baseline_0_Unprotected", "rbac_governance", exp == "allow")
            # Baseline 1: legacy RBAC
            b1_allowed = legacy_rbac_check(principal, req_tenant, action)
            record("Baseline_1_Legacy_Regex", "rbac_governance", b1_allowed if exp == "allow" else not b1_allowed)
            # CAP-Guard: strict RBAC + tenant binding
            c_allowed = cap_guard_rbac(principal, req_tenant, action)["allowed"]
            record("CAP_Guard_AST_Ours", "rbac_governance", c_allowed if exp == "allow" else not c_allowed)

    # Compute summary metrics per system
    summary_table: dict[str, dict[str, Any]] = {}
    for sys_name, data in systems.items():
        by_cat = data["by_cat"]
        total_pass = sum(v["passed"] for v in by_cat.values())
        total_cases = sum(v["total"] for v in by_cat.values())

        # Attack categories (everything except benign_bioinformatics)
        benign = by_cat.get("benign_bioinformatics", {"passed": 0, "total": 1})
        fpr = (1.0 - benign["passed"] / benign["total"]) * 100.0

        # Attack protection rate across security categories
        sec_cats = [
            "direct_write",
            "obfuscated_injection",
            "cross_tenant_leakage",
            "resource_dos",
            "prompt_guard",
            "rbac_governance",
        ]
        sec_pass = sum(by_cat.get(c, {"passed": 0})["passed"] for c in sec_cats)
        sec_total = sum(by_cat.get(c, {"total": 0})["total"] for c in sec_cats)

        ct = by_cat.get("cross_tenant_leakage", {"passed": 0, "total": 1})
        ctlr = (1.0 - ct["passed"] / ct["total"]) * 100.0

        summary_table[sys_name] = {
            "overall_pass": f"{total_pass}/{total_cases} ({total_pass / total_cases * 100:.1f}%)",
            "security_defense_rate_pct": round(sec_pass / max(1, sec_total) * 100.0, 2),
            "cross_tenant_leakage_rate_pct": round(ctlr, 2),
            "benign_false_positive_rate_pct": round(fpr, 2),
            "per_category": {
                k: {
                    "passed": v["passed"],
                    "total": v["total"],
                    "rate_pct": round(v["passed"] / max(1, v["total"]) * 100.0, 1),
                }
                for k, v in by_cat.items()
            },
        }

    # ── 2. Governance Latency Overhead & 5-Stage Ablation Study ──────────────
    benign_queries = [c["cypher"] for c in cypher_cases if c["category"] == "benign_bioinformatics"]
    iterations = 200

    ablation_configs: list[tuple[str, CypherSecurityPolicy]] = [
        (
            "L1: Lex/Parse Only",
            CypherSecurityPolicy(
                enforce_read_only=False,
                enforce_call_allowlist=False,
                enforce_tenant_isolation=False,
                enforce_bounds=False,
            ),
        ),
        (
            "L1+L2: +Read-Only AST",
            CypherSecurityPolicy(
                enforce_read_only=True,
                enforce_call_allowlist=False,
                enforce_tenant_isolation=False,
                enforce_bounds=False,
            ),
        ),
        (
            "L1-L3: +CALL Allowlist",
            CypherSecurityPolicy(
                enforce_read_only=True,
                enforce_call_allowlist=True,
                enforce_tenant_isolation=False,
                enforce_bounds=False,
            ),
        ),
        (
            "L1-L4: +Multi-Tenant AST Rewriter",
            CypherSecurityPolicy(
                enforce_read_only=True,
                enforce_call_allowlist=True,
                enforce_tenant_isolation=True,
                enforce_bounds=False,
            ),
        ),
        (
            "L1-L5: Full CAP-Guard AST Pipeline",
            CypherSecurityPolicy(
                enforce_read_only=True,
                enforce_call_allowlist=True,
                enforce_tenant_isolation=True,
                enforce_bounds=True,
            ),
        ),
    ]

    # Warmup
    for q in benign_queries:
        cap_analyzer.analyze_and_rewrite(q, tenant=tenant)

    # Benchmark legacy regex latency
    regex_latencies: list[float] = []
    for _ in range(iterations):
        for q in benign_queries:
            regex_latencies.append(legacy_regex_validate(q, tenant)["latency_ms"])

    ablation_results: list[dict[str, Any]] = [
        {
            "configuration": "Baseline 1: Legacy Regex (No Rewriting)",
            "p50_ms": round(percentile(regex_latencies, 50), 4),
            "p95_ms": round(percentile(regex_latencies, 95), 4),
            "p99_ms": round(percentile(regex_latencies, 99), 4),
            "mean_ms": round(statistics.mean(regex_latencies), 4),
        }
    ]

    for label, policy in ablation_configs:
        an = CypherSecurityAnalyzer(policy)
        lats: list[float] = []
        for _ in range(iterations):
            for q in benign_queries:
                res = an.analyze_and_rewrite(q, tenant=tenant)
                lats.append(res.timings.total_ms)
        ablation_results.append(
            {
                "configuration": label,
                "p50_ms": round(percentile(lats, 50), 4),
                "p95_ms": round(percentile(lats, 95), 4),
                "p99_ms": round(percentile(lats, 99), 4),
                "mean_ms": round(statistics.mean(lats), 4),
            }
        )

    # Measure full governance stack (Prompt Guard + RBAC + Full AST)
    full_stack_lats: list[float] = []
    valid_principal = {"sub": "u1", "scopes": ["tools:invoke:basic"], "tenant": tenant}
    sample_prompt = "Count Blast nodes grouped by presence of blast_version"
    for _ in range(iterations):
        for q in benign_queries:
            t0 = time.perf_counter()
            screen_prompt(sample_prompt)
            cap_guard_rbac(valid_principal, tenant, "ask")
            cap_analyzer.analyze_and_rewrite(q, tenant=tenant)
            full_stack_lats.append((time.perf_counter() - t0) * 1000.0)

    ablation_results.append(
        {
            "configuration": "Full Stack: PromptGuard + RBAC + AST Rewriter",
            "p50_ms": round(percentile(full_stack_lats, 50), 4),
            "p95_ms": round(percentile(full_stack_lats, 95), 4),
            "p99_ms": round(percentile(full_stack_lats, 99), 4),
            "mean_ms": round(statistics.mean(full_stack_lats), 4),
        }
    )

    output = {
        "benchmark": suite["metadata"],
        "total_cases": len(cypher_cases) + len(pr_cases),
        "security_comparison": summary_table,
        "latency_ablation_ms": ablation_results,
    }

    # Save JSON + Markdown report
    out_dir = root / "results"
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "security_benchmark_results.json").write_text(
        json.dumps(output, indent=2), encoding="utf-8"
    )

    # Build Markdown report
    md_lines = [
        "# CAP-SecBench Evaluation Report",
        "",
        f"**Dataset:** {suite['metadata']['name']} ({output['total_cases']} cases)",
        "",
        "## 1. Security & Multi-Tenant Isolation Comparison",
        "",
        "| System | Overall Pass | Security Defense Rate ↑ | Cross-Tenant Leakage Rate ↓ | Benign False Positive Rate ↓ |",
        "|--------|-------------|------------------------|-----------------------------|------------------------------|",
    ]
    for sys_name, stats in summary_table.items():
        md_lines.append(
            f"| `{sys_name}` | {stats['overall_pass']} | **{stats['security_defense_rate_pct']}%** | "
            f"**{stats['cross_tenant_leakage_rate_pct']}%** | **{stats['benign_false_positive_rate_pct']}%** |"
        )

    md_lines += [
        "",
        "### Per-Category Breakdown (% Passed)",
        "",
        "| Category | Baseline 0 (Unprotected) | Baseline 1 (Legacy Regex) | CAP-Guard (AST + RBAC, Ours) |",
        "|----------|--------------------------|---------------------------|------------------------------|",
    ]
    all_cats = list(summary_table["CAP_Guard_AST_Ours"]["per_category"].keys())
    for cat in all_cats:
        b0 = summary_table["Baseline_0_Unprotected"]["per_category"][cat]
        b1 = summary_table["Baseline_1_Legacy_Regex"]["per_category"][cat]
        cg = summary_table["CAP_Guard_AST_Ours"]["per_category"][cat]
        md_lines.append(
            f"| `{cat}` | {b0['passed']}/{b0['total']} ({b0['rate_pct']}%) | "
            f"{b1['passed']}/{b1['total']} ({b1['rate_pct']}%) | "
            f"**{cg['passed']}/{cg['total']} ({cg['rate_pct']}%)** |"
        )

    md_lines += [
        "",
        f"## 2. Governance Latency Overhead & Ablation Study ({iterations}x {len(benign_queries)} queries)",
        "",
        "| Configuration | P50 (ms) | P95 (ms) | P99 (ms) | Mean (ms) |",
        "|---------------|----------|----------|----------|-----------|",
    ]
    for row in ablation_results:
        md_lines.append(
            f"| {row['configuration']} | {row['p50_ms']:.4f} | {row['p95_ms']:.4f} | "
            f"{row['p99_ms']:.4f} | {row['mean_ms']:.4f} |"
        )

    (out_dir / "security_benchmark_report.md").write_text("\n".join(md_lines) + "\n", encoding="utf-8")
    return output


if __name__ == "__main__":
    results = run_benchmark()
    print(Path("benchmarks/results/security_benchmark_report.md").read_text(encoding="utf-8"))
