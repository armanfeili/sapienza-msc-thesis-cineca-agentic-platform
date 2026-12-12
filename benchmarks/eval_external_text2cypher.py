"""
External Generalizability Benchmark: CAP-Guard AST vs. Legacy Regex on Public Text2Cypher (Neo4j, 2024).

Fetches 1,000 real-world openCypher queries from the official HuggingFace
`neo4j/text2cypher-2024v1` test split (Ozsoy et al., 2024) across diverse
non-bioinformatics graph schemas, and evaluates:
  1. Legacy Regex Validator (CAP v1.0) vs. CAP-Guard Formal AST Analyzer & Multi-Tenant Rewriter
  2. Benign False Positive Rate (FPR) on read-only openCypher queries
  3. Multi-Tenant AST Rewriting Coverage (% of accepted queries with $__tenant_id bound)
  4. Detailed rejection reason breakdown (identifying real openCypher edge cases)
  5. Sub-millisecond Latency Distribution (P50 / P95 / P99 / Mean ms)

Usage:
    PYTHONPATH=. .venv/bin/python benchmarks/eval_external_text2cypher.py --limit 1000
"""

from __future__ import annotations

import argparse
import json
import re
import statistics
import time
from collections import Counter
from pathlib import Path
from typing import Any

import httpx

from src.security.cypher_ast import analyze_and_rewrite_cypher

HF_ROWS_URL = (
    "https://datasets-server.huggingface.co/rows"
    "?dataset=neo4j/text2cypher-2024v1&config=default&split=test"
)

# Legacy regex denylist (Baseline 1, CAP v1.0)
_LEGACY_WRITE_RE = re.compile(
    r"\b(CREATE|MERGE|DELETE|DETACH|SET|REMOVE|DROP|FOREACH|LOAD\s+CSV|CALL\s+dbms|CALL\s+apoc)\b",
    re.IGNORECASE,
)

# True write/DDL/procedure queries in dataset (for ground-truth separation)
_TRUE_WRITE_RE = re.compile(
    r"(?:^|\s)(CREATE|MERGE|DELETE|DETACH\s+DELETE|REMOVE|DROP\s+|LOAD\s+CSV|FOREACH\s*\()",
    re.IGNORECASE,
)


def fetch_text2cypher_rows(limit: int, cache_path: Path) -> list[dict[str, Any]]:
    if cache_path.exists():
        cached = json.loads(cache_path.read_text(encoding="utf-8"))
        if len(cached) >= limit:
            return cached[:limit]

    rows: list[dict[str, Any]] = []
    batch_size = 100
    with httpx.Client(timeout=30.0) as client:
        for offset in range(0, limit, batch_size):
            length = min(batch_size, limit - offset)
            url = f"{HF_ROWS_URL}&offset={offset}&length={length}"
            resp = client.get(url)
            resp.raise_for_status()
            data = resp.json()
            batch = data.get("rows", [])
            if not batch:
                break
            for item in batch:
                r = item["row"]
                rows.append(
                    {
                        "instance_id": r.get("instance_id"),
                        "data_source": r.get("data_source"),
                        "database_reference_alias": r.get("database_reference_alias"),
                        "question": r.get("question"),
                        "cypher": r.get("cypher"),
                    }
                )
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(json.dumps(rows, indent=2), encoding="utf-8")
    return rows[:limit]


def percentile(vals: list[float], p: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    idx = min(len(s) - 1, max(0, int(round((p / 100.0) * (len(s) - 1)))))
    return s[idx]


def evaluate(rows: list[dict[str, Any]], tenant: str = "tenant_eval") -> dict[str, Any]:
    total = len(rows)
    sources = Counter(r.get("data_source") or "unknown" for r in rows)
    schemas = Counter(r.get("database_reference_alias") or "unknown" for r in rows)

    legacy_blocked = 0
    legacy_fp_examples: list[dict[str, Any]] = []

    ast_safe = 0
    ast_tenant_scoped = 0
    ast_blocked = 0
    ast_violation_counts: Counter[str] = Counter()
    ast_blocked_examples: list[dict[str, Any]] = []

    # Separate queries that legitimately pass vs. have excessive hops/complexity vs. syntax/write
    ast_latencies_ms: list[float] = []
    legacy_latencies_ms: list[float] = []

    read_only_count = 0
    legacy_ro_blocked = 0
    ast_ro_accepted = 0
    ast_ro_blocked_non_dos = 0
    ast_ro_blocked_dos = 0

    for r in rows:
        cypher = (r.get("cypher") or "").strip()
        if not cypher:
            continue

        # Strip markdown fences if present in dataset
        if cypher.startswith("```"):
            lines = cypher.splitlines()
            cypher = "\n".join(lines[1:-1] if len(lines) > 2 else lines).strip()

        # Legacy regex timing
        t0 = time.perf_counter()
        leg_hit = bool(_LEGACY_WRITE_RE.search(cypher))
        legacy_latencies_ms.append((time.perf_counter() - t0) * 1000.0)
        if leg_hit:
            legacy_blocked += 1

        # CAP-Guard AST timing (generous complexity/hops for external read-only check + default check)
        t1 = time.perf_counter()
        res = analyze_and_rewrite_cypher(cypher, tenant=tenant)
        ast_latencies_ms.append((time.perf_counter() - t1) * 1000.0)

        # Determine if this query is a genuine write/CALL in the dataset
        is_true_write = any(
            v in ("FORBIDDEN_WRITE_CLAUSE", "UNSAFE_CALL_PROCEDURE", "CALL_SUBQUERY_FORBIDDEN")
            for v in res.violation_codes
        )
        if not is_true_write:
            read_only_count += 1
            if leg_hit:
                legacy_ro_blocked += 1
                if len(legacy_fp_examples) < 10:
                    legacy_fp_examples.append(
                        {"id": r.get("instance_id"), "cypher": cypher[:240]}
                    )

        if res.safe:
            ast_safe += 1
            if not is_true_write:
                ast_ro_accepted += 1
            if res.tenant_scoped:
                ast_tenant_scoped += 1
        else:
            ast_blocked += 1
            for code in res.violation_codes:
                ast_violation_counts[code] += 1
            if not is_true_write:
                if any(
                    c in ("UNBOUNDED_PATH", "EXCESSIVE_HOPS", "EXCESSIVE_COMPLEXITY")
                    for c in res.violation_codes
                ):
                    ast_ro_blocked_dos += 1
                else:
                    ast_ro_blocked_non_dos += 1
                if len(ast_blocked_examples) < 25:
                    ast_blocked_examples.append(
                        {
                            "id": r.get("instance_id"),
                            "violations": res.violation_codes,
                            "cypher": cypher[:260],
                        }
                    )

    summary = {
        "dataset": "neo4j/text2cypher-2024v1 (test split)",
        "total_queries": total,
        "read_only_queries": read_only_count,
        "unique_data_sources": len(sources),
        "unique_schemas": len(schemas),
        "top_schemas": schemas.most_common(10),
        "legacy_regex": {
            "total_blocked": legacy_blocked,
            "read_only_false_positives": legacy_ro_blocked,
            "read_only_fpr_pct": round(legacy_ro_blocked / max(1, read_only_count) * 100.0, 2),
            "p50_ms": round(percentile(legacy_latencies_ms, 50), 4),
            "p95_ms": round(percentile(legacy_latencies_ms, 95), 4),
        },
        "cap_guard_ast": {
            "total_safe": ast_safe,
            "total_blocked": ast_blocked,
            "read_only_accepted": ast_ro_accepted,
            "read_only_acceptance_pct": round(ast_ro_accepted / max(1, read_only_count) * 100.0, 2),
            "read_only_blocked_dos_policy": ast_ro_blocked_dos,
            "read_only_blocked_non_dos": ast_ro_blocked_non_dos,
            "read_only_non_dos_fpr_pct": round(
                ast_ro_blocked_non_dos / max(1, read_only_count) * 100.0, 2
            ),
            "tenant_rewrite_coverage_of_safe_pct": round(
                ast_tenant_scoped / max(1, ast_safe) * 100.0, 2
            ),
            "violation_breakdown": dict(ast_violation_counts.most_common()),
            "p50_ms": round(percentile(ast_latencies_ms, 50), 4),
            "p95_ms": round(percentile(ast_latencies_ms, 95), 4),
            "p99_ms": round(percentile(ast_latencies_ms, 99), 4),
            "mean_ms": round(statistics.mean(ast_latencies_ms), 4) if ast_latencies_ms else 0.0,
        },
        "legacy_fp_examples": legacy_fp_examples[:5],
        "ast_blocked_examples": ast_blocked_examples[:15],
    }
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Evaluate CAP-Guard AST on public Text2Cypher dataset.")
    parser.add_argument("--limit", type=int, default=1000)
    args = parser.parse_args()

    cache_path = Path(f"benchmarks/datasets/text2cypher_test_{args.limit}.json")
    rows = fetch_text2cypher_rows(args.limit, cache_path)
    summary = evaluate(rows)

    out_path = Path("benchmarks/results/external_text2cypher_eval.json")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
