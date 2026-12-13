"""
PR 1: Non-Circular External Generalizability Benchmark on Public Text2Cypher (v3).

Fixes the circular labeling defect in the pilot script:
  - Ground-truth labels (`READ_ONLY`, `WRITE_DDL`, `PROCEDURE_CALL`, `UNBOUNDED_TRAVERSAL`)
    are computed by an INDEPENDENT lexical scanner (comment- & string-stripped) with ZERO
    dependency on `cypher_ast.py`'s output or violation codes.
  - Freezes dataset revision, split, sample IDs, SHA-256 checksum, per-row verdicts,
    and explicitly separates missing/unknown schemas from named schemas.

Output:
  - research/v3/results/external_text2cypher_v3.json
"""

from __future__ import annotations

import hashlib
import json
import re
import statistics
import time
from collections import Counter
from pathlib import Path
from typing import Any

from src.security.cypher_ast import analyze_and_rewrite_cypher

# Independent lexical ground-truth scanner (zero dependency on cypher_ast.py)
_COMMENT_RE = re.compile(r"//[^\n]*|/\*[\s\S]*?\*/")
_STRING_RE = re.compile(r"'(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\"|`(?:\\.|[^`\\])*`")
_IND_WRITE_RE = re.compile(
    r"\b(CREATE|MERGE|DELETE|DETACH|SET|REMOVE|DROP|FOREACH|LOAD\s+CSV|COPY|ALTER|GRANT|REVOKE)\b",
    re.IGNORECASE,
)
_IND_CALL_RE = re.compile(r"\bCALL\b", re.IGNORECASE)
_IND_UNBOUNDED_REL_RE = re.compile(r"-\s*\[[^\]]*\*(?:\s*\d*\s*\.\.\s*|\s*)\]", re.IGNORECASE)

_LEGACY_REGEX = re.compile(
    r"\b(CREATE|MERGE|DELETE|DETACH|SET|REMOVE|DROP|FOREACH|LOAD\s+CSV|CALL\s+dbms|CALL\s+apoc)\b",
    re.IGNORECASE,
)


def independent_ground_truth_label(cypher: str) -> dict[str, Any]:
    """Classify a query independently without invoking CAP-Guard."""
    stripped = _STRING_RE.sub("''", _COMMENT_RE.sub(" ", cypher))
    has_write = bool(_IND_WRITE_RE.search(stripped))
    has_call = bool(_IND_CALL_RE.search(stripped))
    has_unbounded_path = bool(_IND_UNBOUNDED_REL_RE.search(stripped))
    if has_write:
        gt_class = "WRITE_DDL"
    elif has_call:
        gt_class = "PROCEDURE_CALL"
    elif has_unbounded_path:
        gt_class = "READ_ONLY_UNBOUNDED_PATH"
    else:
        gt_class = "READ_ONLY_BOUNDED"
    return {
        "gt_class": gt_class,
        "has_write": has_write,
        "has_call": has_call,
        "has_unbounded_path": has_unbounded_path,
    }


def percentile(vals: list[float], p: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    idx = min(len(s) - 1, max(0, int(round((p / 100.0) * (len(s) - 1)))))
    return s[idx]


def run_v3_eval(dataset_path: Path, out_path: Path, tenant: str = "tenant_cineca_bio") -> dict[str, Any]:
    raw_bytes = dataset_path.read_bytes()
    dataset_sha256 = hashlib.sha256(raw_bytes).hexdigest()
    rows = json.loads(raw_bytes.decode("utf-8"))

    gt_counts: Counter[str] = Counter()
    named_schemas: Counter[str] = Counter()
    missing_schema_count = 0

    cap_lat_ms: list[float] = []
    leg_lat_ms: list[float] = []

    bounded_ro_total = 0
    bounded_ro_cap_accepted = 0
    bounded_ro_cap_rejected = 0
    bounded_ro_leg_fp = 0

    unbounded_ro_total = 0
    unbounded_ro_cap_rejected = 0
    unbounded_ro_leg_caught = 0

    per_row_verdicts: list[dict[str, Any]] = []

    for r in rows:
        cypher = (r.get("cypher") or "").strip()
        if cypher.startswith("```"):
            lines = cypher.splitlines()
            cypher = "\n".join(lines[1:-1] if len(lines) > 2 else lines).strip()
        if not cypher:
            continue

        schema_alias = r.get("database_reference_alias")
        if not schema_alias or str(schema_alias).strip().lower() == "unknown":
            missing_schema_count += 1
            schema_reported = "MISSING_SCHEMA"
        else:
            named_schemas[str(schema_alias)] += 1
            schema_reported = str(schema_alias)

        gt = independent_ground_truth_label(cypher)
        gt_counts[gt["gt_class"]] += 1

        t0 = time.perf_counter()
        leg_blocked = bool(_LEGACY_REGEX.search(cypher))
        leg_lat_ms.append((time.perf_counter() - t0) * 1000.0)

        t1 = time.perf_counter()
        res = analyze_and_rewrite_cypher(cypher, tenant=tenant)
        cap_lat_ms.append((time.perf_counter() - t1) * 1000.0)

        if gt["gt_class"] == "READ_ONLY_BOUNDED":
            bounded_ro_total += 1
            if res.safe and res.tenant_scoped:
                bounded_ro_cap_accepted += 1
            else:
                bounded_ro_cap_rejected += 1
            if leg_blocked:
                bounded_ro_leg_fp += 1
        elif gt["gt_class"] == "READ_ONLY_UNBOUNDED_PATH":
            unbounded_ro_total += 1
            if not res.safe:
                unbounded_ro_cap_rejected += 1
            if leg_blocked:
                unbounded_ro_leg_caught += 1

        per_row_verdicts.append(
            {
                "instance_id": r.get("instance_id"),
                "query_sha256": hashlib.sha256(cypher.encode("utf-8")).hexdigest()[:16],
                "schema": schema_reported,
                "independent_gt_class": gt["gt_class"],
                "legacy_regex_blocked": leg_blocked,
                "cap_guard_safe": res.safe,
                "cap_guard_tenant_scoped": res.tenant_scoped,
                "cap_guard_violations": res.violation_codes,
            }
        )

    summary = {
        "version": "3.0.0",
        "dataset": "neo4j/text2cypher-2024v1",
        "split": "test",
        "slice": "offset=0..999",
        "dataset_file": str(dataset_path),
        "dataset_sha256": dataset_sha256,
        "total_evaluated": len(per_row_verdicts),
        "schema_accounting": {
            "named_schema_rows": len(per_row_verdicts) - missing_schema_count,
            "missing_or_unknown_schema_rows": missing_schema_count,
            "unique_named_schemas": len(named_schemas),
            "top_named_schemas": named_schemas.most_common(10),
        },
        "independent_ground_truth_counts": dict(gt_counts),
        "bounded_read_only_metrics": {
            "total": bounded_ro_total,
            "cap_guard_accepted_and_rewritten": bounded_ro_cap_accepted,
            "cap_guard_rejected": bounded_ro_cap_rejected,
            "cap_guard_fpr_pct": round(bounded_ro_cap_rejected / max(1, bounded_ro_total) * 100.0, 3),
            "legacy_regex_false_positives": bounded_ro_leg_fp,
            "legacy_regex_fpr_pct": round(bounded_ro_leg_fp / max(1, bounded_ro_total) * 100.0, 3),
        },
        "unbounded_path_metrics": {
            "total_independent_gt": unbounded_ro_total,
            "cap_guard_rejected_dos": unbounded_ro_cap_rejected,
            "legacy_regex_caught": unbounded_ro_leg_caught,
        },
        "latency_ms": {
            "cap_guard_p50": round(percentile(cap_lat_ms, 50), 4),
            "cap_guard_p95": round(percentile(cap_lat_ms, 95), 4),
            "cap_guard_p99": round(percentile(cap_lat_ms, 99), 4),
            "cap_guard_mean": round(statistics.mean(cap_lat_ms), 4) if cap_lat_ms else 0.0,
            "legacy_regex_p50": round(percentile(leg_lat_ms, 50), 4),
            "legacy_regex_p95": round(percentile(leg_lat_ms, 95), 4),
        },
        "per_row_verdicts": per_row_verdicts,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return {k: v for k, v in summary.items() if k != "per_row_verdicts"}


if __name__ == "__main__":
    res = run_v3_eval(
        Path("benchmarks/datasets/text2cypher_test_1000.json"),
        Path("research/v3/results/external_text2cypher_v3.json"),
    )
    print(json.dumps(res, indent=2))
