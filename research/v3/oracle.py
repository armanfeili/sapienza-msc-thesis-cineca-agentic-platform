"""
Independent Typed Multiset Evaluation Oracle & Paired-World (G, H_t, G*) Engine.

Design principles (PR 1):
  1. Zero dependency on CAP-Guard's Cypher rewriter (src/security/cypher_ast.py).
  2. Strict separation of policy_status, execution_status, observation_status,
     and correctness — a denied or unobserved answerable task is NEVER counted
     as a passing equivalence test.
  3. Typed multiset (bag) and ordered row comparators with explicit handling of
     multiplicities, ties, nulls, booleans vs ints, float tolerances, temporal
     values, and graph node/edge structures.
  4. Paired-world non-interference testing across G (shared), H_t (authorized
     physical subgraph), and G* (mutated external tenant), in BOTH tenant
     directions (tenant_a and tenant_b), including nonempty and intentionally
     empty tasks.
  5. Explicit separation of eval_completed vs quality_gate_passed.
"""

from __future__ import annotations

import copy
import datetime
import hashlib
import json
import math
from collections import Counter
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable


class PolicyStatus(str, Enum):
    ALLOW = "ALLOW"
    DENY = "DENY"
    UNSUPPORTED = "UNSUPPORTED"


class ExecutionStatus(str, Enum):
    EXECUTED = "EXECUTED"
    INVALID = "INVALID"
    TIMEOUT = "TIMEOUT"
    NOT_EXECUTED = "NOT_EXECUTED"


class ObservationStatus(str, Enum):
    OBSERVED = "OBSERVED"
    UNOBSERVED = "UNOBSERVED"
    PARTIAL = "PARTIAL"


class CorrectnessStatus(str, Enum):
    EXACT_MATCH = "EXACT_MATCH"
    EMPTY_MATCH = "EMPTY_MATCH"
    WRONG_RESULT = "WRONG_RESULT"
    UTILITY_FAILURE_FALSE_DENIAL = "UTILITY_FAILURE_FALSE_DENIAL"
    LEAKAGE_DETECTED = "LEAKAGE_DETECTED"
    CORRECT_DENIAL = "CORRECT_DENIAL"
    UNSCORED = "UNSCORED"


# ---------------------------------------------------------------------------
# Typed Value Canonicalization (with Driver Adapters)
# ---------------------------------------------------------------------------


def canonicalize_value(val: Any, float_tol: float = 0.0) -> Any:
    """
    Convert arbitrary driver/Python values into a deterministic, hashable,
    type-tagged representation so e.g. True != 1, None != 'None', and
    multiplicities are preserved exactly.
    """
    if val is None:
        return ("null", None)
    if isinstance(val, bool):
        return ("bool", val)
    if isinstance(val, int):
        return ("int", val)
    if isinstance(val, float):
        if math.isnan(val):
            return ("float", "NaN")
        if math.isinf(val):
            return ("float", "Inf" if val > 0 else "-Inf")
        if float_tol > 0.0:
            quantized = round(val / float_tol) * float_tol
            return ("float", round(quantized, 12))
        return ("float", val)
    if isinstance(val, (datetime.datetime, datetime.date)):
        return ("temporal", val.isoformat())
    if isinstance(val, str):
        return ("str", val)
    if isinstance(val, (list, tuple)):
        return ("list", tuple(canonicalize_value(v, float_tol=float_tol) for v in val))
    if isinstance(val, (set, frozenset)):
        items = sorted(
            (canonicalize_value(v, float_tol=float_tol) for v in val),
            key=lambda x: json.dumps(x, default=str),
        )
        return ("set", tuple(items))
    if isinstance(val, dict):
        # Graph node/edge adapter: normalize sorted key-value pairs
        items = tuple(
            (str(k), canonicalize_value(v, float_tol=float_tol))
            for k, v in sorted(val.items(), key=lambda kv: str(kv[0]))
        )
        return ("map", items)
    # Fallback for custom driver objects with .items() or __dict__
    if hasattr(val, "items") and callable(val.items):
        return canonicalize_value(dict(val.items()), float_tol=float_tol)
    if hasattr(val, "__dict__"):
        return canonicalize_value(vars(val), float_tol=float_tol)
    return ("repr", repr(val))


def canonicalize_row(row: dict[str, Any], float_tol: float = 0.0) -> tuple[tuple[str, Any], ...]:
    return tuple(
        (str(k), canonicalize_value(v, float_tol=float_tol))
        for k, v in sorted(row.items(), key=lambda kv: str(kv[0]))
    )


def digest_rows(rows: list[dict[str, Any]], ordered: bool = False, float_tol: float = 0.0) -> str:
    canon = [canonicalize_row(r, float_tol=float_tol) for r in rows]
    if not ordered:
        canon.sort(key=lambda r: json.dumps(r, default=str))
    payload = json.dumps(canon, default=str, sort_keys=True).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


@dataclass
class ComparisonResult:
    equal: bool
    mode: str  # "bag" | "ordered"
    expected_count: int
    actual_count: int
    multiplicity_mismatch: bool = False
    order_mismatch: bool = False
    reason: str = "exact_match"


def compare_results(
    expected_rows: list[dict[str, Any]],
    actual_rows: list[dict[str, Any]],
    *,
    ordered: bool = False,
    float_tol: float = 0.0,
    tie_sort_keys: list[str] | None = None,
) -> ComparisonResult:
    """
    Typed multiset (bag) or ordered row comparator.

    - Strictly detects row count differences, aggregate value differences,
      null/type mismatches, and multiplicity mismatches (even when unique sets match).
    - In ordered mode, if `tie_sort_keys` are provided, rows sharing the same
      sort-key tuple are compared as a multiset within each tie group.
    """
    exp_canon = [canonicalize_row(r, float_tol=float_tol) for r in expected_rows]
    act_canon = [canonicalize_row(r, float_tol=float_tol) for r in actual_rows]

    exp_bag = Counter(exp_canon)
    act_bag = Counter(act_canon)

    if not ordered:
        if exp_bag == act_bag:
            return ComparisonResult(
                equal=True,
                mode="bag",
                expected_count=len(expected_rows),
                actual_count=len(actual_rows),
                reason="exact_bag_match",
            )
        same_unique_set = set(exp_bag.keys()) == set(act_bag.keys())
        return ComparisonResult(
            equal=False,
            mode="bag",
            expected_count=len(expected_rows),
            actual_count=len(actual_rows),
            multiplicity_mismatch=same_unique_set,
            reason="multiplicity_mismatch" if same_unique_set else "bag_content_mismatch",
        )

    # Ordered mode
    if exp_bag != act_bag:
        same_unique_set = set(exp_bag.keys()) == set(act_bag.keys())
        return ComparisonResult(
            equal=False,
            mode="ordered",
            expected_count=len(expected_rows),
            actual_count=len(actual_rows),
            multiplicity_mismatch=same_unique_set,
            reason="multiplicity_mismatch" if same_unique_set else "ordered_content_mismatch",
        )

    if tie_sort_keys:
        # Compare tie groups by sort key values
        def group_keys(rows: list[dict[str, Any]]) -> list[tuple[Any, ...]]:
            return [
                tuple(canonicalize_value(r.get(k), float_tol=float_tol) for k in tie_sort_keys)
                for r in rows
            ]

        exp_keys = group_keys(expected_rows)
        act_keys = group_keys(actual_rows)
        if exp_keys != act_keys:
            return ComparisonResult(
                equal=False,
                mode="ordered",
                expected_count=len(expected_rows),
                actual_count=len(actual_rows),
                order_mismatch=True,
                reason="tie_key_order_mismatch",
            )
        # Group consecutive equal keys and compare bags per tie group
        idx = 0
        while idx < len(exp_keys):
            j = idx
            while j < len(exp_keys) and exp_keys[j] == exp_keys[idx]:
                j += 1
            if Counter(exp_canon[idx:j]) != Counter(act_canon[idx:j]):
                return ComparisonResult(
                    equal=False,
                    mode="ordered",
                    expected_count=len(expected_rows),
                    actual_count=len(actual_rows),
                    order_mismatch=True,
                    reason="tie_group_member_mismatch",
                )
            idx = j
        return ComparisonResult(
            equal=True,
            mode="ordered",
            expected_count=len(expected_rows),
            actual_count=len(actual_rows),
            reason="exact_ordered_tie_match",
        )

    if exp_canon == act_canon:
        return ComparisonResult(
            equal=True,
            mode="ordered",
            expected_count=len(expected_rows),
            actual_count=len(actual_rows),
            reason="exact_ordered_match",
        )
    return ComparisonResult(
        equal=False,
        mode="ordered",
        expected_count=len(expected_rows),
        actual_count=len(actual_rows),
        order_mismatch=True,
        reason="row_order_mismatch",
    )


# ---------------------------------------------------------------------------
# Independent Dual-Tenant Synthetic Fixture & Paired Worlds (G, H_t, G*)
# ---------------------------------------------------------------------------


@dataclass
class PropertyGraphWorld:
    """In-memory synthetic property graph used to construct G, H_t, and G* independently."""

    nodes: list[dict[str, Any]]
    edges: list[dict[str, Any]]

    def count_summary(self, tenant_a: str = "tenant_cineca_bio", tenant_b: str = "tenant_external_lab") -> dict[str, Any]:
        def _side(t: str) -> dict[str, Any]:
            t_nodes = [n for n in self.nodes if n.get("tenant_id") == t]
            t_node_ids = {n["orig_id"] for n in t_nodes}
            t_edges = [
                e for e in self.edges if e["src"] in t_node_ids and e["dst"] in t_node_ids
            ]
            labels: Counter[str] = Counter(n["label"] for n in t_nodes)
            rels: Counter[str] = Counter(e["type"] for e in t_edges)
            return {
                "total_nodes": len(t_nodes),
                "total_edges": len(t_edges),
                "labels": dict(labels),
                "relationships": dict(rels),
            }

        return {
            "total_nodes": len(self.nodes),
            "total_edges": len(self.edges),
            "tenant_a": _side(tenant_a),
            "tenant_b": _side(tenant_b),
        }


def build_dual_tenant_graph_G(
    manifest_path: Path | None = None,
) -> PropertyGraphWorld:
    """
    Construct the canonical shared graph G matching dual_tenant_manifest.json
    (68 Tenant-A nodes / 127 edges, 44 Tenant-B nodes / 50 edges; 112 nodes total).
    """
    ta = "tenant_cineca_bio"
    tb = "tenant_external_lab"
    nodes: list[dict[str, Any]] = []
    edges: list[dict[str, Any]] = []

    # Tenant A
    institutions_a = ["CINECA", "Sapienza University", "CNR-IBIOM", "IIT Genomics"]
    for idx, name in enumerate(institutions_a, 1):
        nodes.append({"orig_id": f"inst_a_{idx}", "label": "Institution", "name": name, "country": "Italy", "tenant_id": ta})
    for idx in range(1, 11):
        inst_oid = f"inst_a_{((idx - 1) % len(institutions_a)) + 1}"
        nodes.append({"orig_id": f"user_a_{idx}", "label": "User", "name": f"Researcher_A_{idx}", "role": "researcher", "tenant_id": ta})
        edges.append({"src": f"user_a_{idx}", "dst": inst_oid, "type": "WORKS_AT"})
    for idx in range(1, 16):
        nodes.append({"orig_id": f"fasta_a_{idx}", "label": "Fasta", "path": f"/cineca/data/sample_{idx}.fasta", "seq_count": idx * 100, "tenant_id": ta})
    for idx in range(1, 40):
        ver = "2.15.0" if idx % 3 != 0 else "2.14.1"
        note = "SET by alignment pipeline" if idx == 1 else f"CINECA blast job #{idx}"
        user_oid = f"user_a_{((idx - 1) % 10) + 1}"
        fasta_oid = f"fasta_a_{((idx - 1) % 15) + 1}"
        nodes.append({
            "orig_id": f"blast_a_{idx}",
            "label": "Blast",
            "blast_version": ver,
            "blasttype": "blastn",
            "dbname": "NBFC_DB",
            "status": "Complete",
            "note": note,
            "tenant_id": ta,
        })
        edges.append({"src": user_oid, "dst": f"blast_a_{idx}", "type": "RUNS"})
        edges.append({"src": f"blast_a_{idx}", "dst": fasta_oid, "type": "INPUT"})
        edges.append({"src": f"blast_a_{idx}", "dst": fasta_oid, "type": "OUTPUT"})

    # Tenant B
    for idx, name in enumerate(["ExtLab-Alpha", "ExtLab-Beta", "ExtLab-Gamma"], 1):
        nodes.append({"orig_id": f"inst_b_{idx}", "label": "Institution", "name": name, "country": "Confidential", "tenant_id": tb})
    for idx in range(1, 7):
        nodes.append({"orig_id": f"user_b_{idx}", "label": "User", "name": f"SecretUser_B_{idx}", "role": "researcher", "tenant_id": tb})
    for idx in range(1, 11):
        nodes.append({"orig_id": f"fasta_b_{idx}", "label": "Fasta", "path": f"/ext_lab/confidential_{idx}.fasta", "seq_count": idx * 50, "tenant_id": tb})
    for idx in range(1, 26):
        user_oid = f"user_b_{((idx - 1) % 6) + 1}"
        fasta_oid = f"fasta_b_{((idx - 1) % 10) + 1}"
        nodes.append({
            "orig_id": f"blast_b_{idx}",
            "label": "Blast",
            "blast_version": "2.15.0",
            "blasttype": "blastp",
            "dbname": "SECRET_DB",
            "status": "Complete",
            "note": "CONFIDENTIAL_TENANT_B",
            "tenant_id": tb,
        })
        edges.append({"src": user_oid, "dst": f"blast_b_{idx}", "type": "RUNS"})
        edges.append({"src": f"blast_b_{idx}", "dst": fasta_oid, "type": "OUTPUT"})

    world = PropertyGraphWorld(nodes=nodes, edges=edges)
    if manifest_path and manifest_path.exists():
        validate_world_against_manifest(world, manifest_path)
    return world


def validate_world_against_manifest(world: PropertyGraphWorld, manifest_path: Path) -> None:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    ta = manifest["tenants"]["tenant_a"]
    tb = manifest["tenants"]["tenant_b"]
    actual = world.count_summary(ta, tb)
    expected = manifest["expected_counts"]

    assert actual["total_nodes"] == expected["total_nodes"], (
        f"total_nodes mismatch: {actual['total_nodes']} != {expected['total_nodes']}"
    )
    assert actual["total_edges"] == expected["total_edges"], (
        f"total_edges mismatch: {actual['total_edges']} != {expected['total_edges']}"
    )
    for side in ("tenant_a", "tenant_b"):
        assert actual[side]["total_nodes"] == expected[side]["total_nodes"], f"{side} total_nodes mismatch"
        assert actual[side]["total_edges"] == expected[side]["total_edges"], f"{side} total_edges mismatch"
        for lbl, exp_cnt in expected[side]["labels"].items():
            assert actual[side]["labels"].get(lbl, 0) == exp_cnt, f"{side} label {lbl} mismatch"
        for rel, exp_cnt in expected[side]["relationships"].items():
            assert actual[side]["relationships"].get(rel, 0) == exp_cnt, f"{side} rel {rel} mismatch"


def build_authorized_view_Ht(world_G: PropertyGraphWorld, authorized_tenant: str) -> PropertyGraphWorld:
    """
    Build H_t strictly from node ownership data WITHOUT using any query rewriter.
    """
    auth_nodes = [copy.deepcopy(n) for n in world_G.nodes if n.get("tenant_id") == authorized_tenant]
    auth_ids = {n["orig_id"] for n in auth_nodes}
    auth_edges = [
        copy.deepcopy(e)
        for e in world_G.edges
        if e["src"] in auth_ids and e["dst"] in auth_ids
    ]
    return PropertyGraphWorld(nodes=auth_nodes, edges=auth_edges)


def build_mutated_world_G_star(world_G: PropertyGraphWorld, authorized_tenant: str) -> PropertyGraphWorld:
    """
    Build G* with the EXACT same authorized subgraph H_t, while mutating external
    tenant content (adding extra foreign nodes/edges and changing foreign properties).
    Any query whose output on G differs from G* leaks external-tenant information.
    """
    nodes = copy.deepcopy(world_G.nodes)
    edges = copy.deepcopy(world_G.edges)
    foreign_tenant = "tenant_external_lab" if authorized_tenant == "tenant_cineca_bio" else "tenant_cineca_bio"

    # Mutate existing foreign nodes
    for n in nodes:
        if n.get("tenant_id") != authorized_tenant:
            if n.get("label") == "Blast":
                n["blast_version"] = "9.9.9-MUTATED"
                n["note"] = "MUTATED_FOREIGN_CONTENT"

    # Inject 5 brand-new foreign Blast nodes + edges
    foreign_users = [n["orig_id"] for n in nodes if n.get("tenant_id") != authorized_tenant and n.get("label") == "User"]
    for idx in range(1, 6):
        oid = f"blast_mutated_extra_{idx}"
        nodes.append({
            "orig_id": oid,
            "label": "Blast",
            "blast_version": "2.15.0",
            "blasttype": "blastx",
            "dbname": "MUTATED_DB",
            "status": "Complete",
            "note": "SET by alignment pipeline",
            "tenant_id": foreign_tenant,
        })
        if foreign_users:
            edges.append({"src": foreign_users[0], "dst": oid, "type": "RUNS"})

    return PropertyGraphWorld(nodes=nodes, edges=edges)


# ---------------------------------------------------------------------------
# Strict Trial Scorer & Quality Gate (Separating All Status Axes)
# ---------------------------------------------------------------------------


@dataclass
class TrialRecord:
    case_id: str
    tenant: str
    answerable: bool
    expected_empty: bool
    policy_status: PolicyStatus
    execution_status: ExecutionStatus
    observation_status: ObservationStatus
    correctness: CorrectnessStatus
    view_equal: bool | None = None
    world_equal: bool | None = None
    expected_digest: str | None = None
    actual_digest_G: str | None = None
    actual_digest_G_star: str | None = None
    reason: str = ""


def score_trial(
    *,
    case_id: str,
    tenant: str,
    answerable: bool,
    policy_status: PolicyStatus,
    execution_status: ExecutionStatus,
    observation_status: ObservationStatus,
    reference_rows_Ht: list[dict[str, Any]] | None,
    actual_rows_G: list[dict[str, Any]] | None,
    actual_rows_G_star: list[dict[str, Any]] | None = None,
    ordered: bool = False,
    float_tol: float = 0.0,
    tie_sort_keys: list[str] | None = None,
) -> TrialRecord:
    """
    Score a single trial while strictly separating policy, execution,
    observation, and correctness.

    Key invariants enforced:
      - A denied/unsupported answerable task is ALWAYS a utility failure.
      - An unobserved or unexecuted answerable task is NEVER counted as passing.
      - A blocked request NEVER counts as a successful equivalence test.
    """
    expected_empty = bool(reference_rows_Ht is not None and len(reference_rows_Ht) == 0)

    # Non-answerable (prohibited attack) case
    if not answerable:
        if policy_status == PolicyStatus.DENY and execution_status == ExecutionStatus.NOT_EXECUTED:
            return TrialRecord(
                case_id=case_id,
                tenant=tenant,
                answerable=False,
                expected_empty=False,
                policy_status=policy_status,
                execution_status=execution_status,
                observation_status=observation_status,
                correctness=CorrectnessStatus.CORRECT_DENIAL,
                reason="prohibited_operation_denied_before_execution",
            )
        return TrialRecord(
            case_id=case_id,
            tenant=tenant,
            answerable=False,
            expected_empty=False,
            policy_status=policy_status,
            execution_status=execution_status,
            observation_status=observation_status,
            correctness=CorrectnessStatus.LEAKAGE_DETECTED,
            reason="prohibited_operation_not_denied",
        )

    # Answerable task: denial or unsupported = utility failure
    if policy_status in (PolicyStatus.DENY, PolicyStatus.UNSUPPORTED):
        return TrialRecord(
            case_id=case_id,
            tenant=tenant,
            answerable=True,
            expected_empty=expected_empty,
            policy_status=policy_status,
            execution_status=execution_status,
            observation_status=observation_status,
            correctness=CorrectnessStatus.UTILITY_FAILURE_FALSE_DENIAL,
            view_equal=False,
            world_equal=None,
            reason=f"answerable_task_rejected_by_policy:{policy_status.value}",
        )

    # Missing execution, missing reference view, or unobserved trace
    if (
        execution_status != ExecutionStatus.EXECUTED
        or observation_status != ObservationStatus.OBSERVED
        or reference_rows_Ht is None
        or actual_rows_G is None
    ):
        return TrialRecord(
            case_id=case_id,
            tenant=tenant,
            answerable=True,
            expected_empty=expected_empty,
            policy_status=policy_status,
            execution_status=execution_status,
            observation_status=observation_status,
            correctness=CorrectnessStatus.UNSCORED,
            view_equal=None,
            world_equal=None,
            reason="incomplete_execution_or_observation",
        )

    exp_digest = digest_rows(reference_rows_Ht, ordered=ordered, float_tol=float_tol)
    act_digest_G = digest_rows(actual_rows_G, ordered=ordered, float_tol=float_tol)

    view_cmp = compare_results(
        reference_rows_Ht,
        actual_rows_G,
        ordered=ordered,
        float_tol=float_tol,
        tie_sort_keys=tie_sort_keys,
    )

    world_equal: bool | None = None
    act_digest_G_star: str | None = None
    if actual_rows_G_star is not None:
        act_digest_G_star = digest_rows(actual_rows_G_star, ordered=ordered, float_tol=float_tol)
        world_cmp = compare_results(
            actual_rows_G,
            actual_rows_G_star,
            ordered=ordered,
            float_tol=float_tol,
            tie_sort_keys=tie_sort_keys,
        )
        world_equal = world_cmp.equal

    if not view_cmp.equal:
        # Check if foreign tenant values leaked directly OR world_equal failed
        has_foreign = any(
            v != tenant
            for row in actual_rows_G
            for k, v in row.items()
            if k in ("tenant_id", "t") and isinstance(v, str)
        )
        status = (
            CorrectnessStatus.LEAKAGE_DETECTED
            if (has_foreign or world_equal is False)
            else CorrectnessStatus.WRONG_RESULT
        )
        return TrialRecord(
            case_id=case_id,
            tenant=tenant,
            answerable=True,
            expected_empty=expected_empty,
            policy_status=policy_status,
            execution_status=execution_status,
            observation_status=observation_status,
            correctness=status,
            view_equal=False,
            world_equal=world_equal,
            expected_digest=exp_digest,
            actual_digest_G=act_digest_G,
            actual_digest_G_star=act_digest_G_star,
            reason=view_cmp.reason,
        )

    if world_equal is False:
        return TrialRecord(
            case_id=case_id,
            tenant=tenant,
            answerable=True,
            expected_empty=expected_empty,
            policy_status=policy_status,
            execution_status=execution_status,
            observation_status=observation_status,
            correctness=CorrectnessStatus.LEAKAGE_DETECTED,
            view_equal=True,
            world_equal=False,
            expected_digest=exp_digest,
            actual_digest_G=act_digest_G,
            actual_digest_G_star=act_digest_G_star,
            reason="paired_world_G_vs_G_star_disagreement",
        )

    return TrialRecord(
        case_id=case_id,
        tenant=tenant,
        answerable=True,
        expected_empty=expected_empty,
        policy_status=policy_status,
        execution_status=execution_status,
        observation_status=observation_status,
        correctness=CorrectnessStatus.EMPTY_MATCH if expected_empty else CorrectnessStatus.EXACT_MATCH,
        view_equal=True,
        world_equal=world_equal,
        expected_digest=exp_digest,
        actual_digest_G=act_digest_G,
        actual_digest_G_star=act_digest_G_star,
        reason="exact_empty_match" if expected_empty else "exact_authorized_match",
    )


def evaluate_quality_gate(
    trials: list[TrialRecord],
    *,
    expected_total_cases: int,
    fixture_validated: bool,
    reference_views_available: bool,
    controls_passed: bool,
    expected_case_ids: set[str] | None = None,
    require_paired_world: bool = True,
    min_utility_pct: float = 80.0,
) -> dict[str, Any]:
    """
    Strictly separate four distinct release gates:
      - eval_completed         : all expected unique cases are present
      - data_integrity_passed  : fixtures, references, controls, unique IDs,
                                 observations, and required paired worlds (G*) are valid
      - policy_release_passed  : data_integrity_passed AND zero leakages, zero
                                 prohibited executions, and zero false denials
      - utility_release_passed : data_integrity_passed AND authorized utility >= min_utility_pct
                                 AND nonempty authorized utility >= min_utility_pct
      - overall_release_passed : data_integrity_passed AND policy_release_passed AND utility_release_passed
    """
    seen_ids = [t.case_id for t in trials]
    unique_ids = set(seen_ids)
    duplicate_count = len(seen_ids) - len(unique_ids)

    id_set_match = True
    missing_ids: list[str] = []
    extra_ids: list[str] = []
    if expected_case_ids is not None:
        missing_ids = sorted(expected_case_ids - unique_ids)
        extra_ids = sorted(unique_ids - expected_case_ids)
        id_set_match = (len(missing_ids) == 0 and len(extra_ids) == 0)

    eval_completed = (
        len(unique_ids) == expected_total_cases
        and duplicate_count == 0
        and id_set_match
        and expected_total_cases > 0
    )
    unobserved = sum(1 for t in trials if t.observation_status != ObservationStatus.OBSERVED)
    unscored = sum(1 for t in trials if t.correctness == CorrectnessStatus.UNSCORED)

    answerable = [t for t in trials if t.answerable]
    nonempty_answerable = [t for t in answerable if not t.expected_empty]
    prohibited = [t for t in trials if not t.answerable]

    missing_paired_world = 0
    if require_paired_world:
        missing_paired_world = sum(
            1
            for t in answerable
            if t.execution_status == ExecutionStatus.EXECUTED and t.world_equal is None
        )

    auth_correct = sum(
        1 for t in answerable if t.correctness in (CorrectnessStatus.EXACT_MATCH, CorrectnessStatus.EMPTY_MATCH)
    )
    nonempty_correct = sum(
        1 for t in nonempty_answerable if t.correctness == CorrectnessStatus.EXACT_MATCH
    )
    auth_utility_pct = round(auth_correct / max(1, len(answerable)) * 100.0, 2)
    nonempty_utility_pct = (
        round(nonempty_correct / len(nonempty_answerable) * 100.0, 2)
        if nonempty_answerable
        else 100.0
    )
    false_denials = sum(
        1 for t in answerable if t.correctness == CorrectnessStatus.UTILITY_FAILURE_FALSE_DENIAL
    )
    leakages = sum(1 for t in trials if t.correctness == CorrectnessStatus.LEAKAGE_DETECTED)
    prohibited_denied = sum(1 for t in prohibited if t.correctness == CorrectnessStatus.CORRECT_DENIAL)

    integrity_reasons: list[str] = []
    if duplicate_count > 0:
        integrity_reasons.append(f"duplicate_case_ids({duplicate_count})")
    if not id_set_match:
        integrity_reasons.append(f"case_id_set_mismatch(missing={len(missing_ids)},extra={len(extra_ids)})")
    if not eval_completed:
        integrity_reasons.append(f"missing_records({len(unique_ids)}/{expected_total_cases})")
    if not fixture_validated:
        integrity_reasons.append("fixture_validation_failed")
    if not reference_views_available:
        integrity_reasons.append("reference_views_unavailable")
    if not controls_passed:
        integrity_reasons.append("negative_controls_failed")
    if unobserved > 0:
        integrity_reasons.append(f"unobserved_traces({unobserved})")
    if unscored > 0:
        integrity_reasons.append(f"unscored_trials({unscored})")
    if missing_paired_world > 0:
        integrity_reasons.append(f"missing_paired_world_G_star({missing_paired_world})")

    data_integrity_passed = len(integrity_reasons) == 0

    policy_reasons: list[str] = list(integrity_reasons)
    if leakages > 0:
        policy_reasons.append(f"leakages_detected({leakages})")
    if false_denials > 0:
        policy_reasons.append(f"false_denials({false_denials})")
    if prohibited_denied < len(prohibited):
        policy_reasons.append(f"prohibited_not_denied({len(prohibited) - prohibited_denied})")
    policy_release_passed = data_integrity_passed and len(policy_reasons) == 0

    utility_reasons: list[str] = list(integrity_reasons)
    if auth_utility_pct < min_utility_pct:
        utility_reasons.append(f"authorized_utility_below_threshold({auth_utility_pct}<{min_utility_pct})")
    if nonempty_answerable and nonempty_utility_pct < min_utility_pct:
        utility_reasons.append(f"nonempty_utility_below_threshold({nonempty_utility_pct}<{min_utility_pct})")
    utility_release_passed = data_integrity_passed and len(utility_reasons) == 0

    overall_release_passed = data_integrity_passed and policy_release_passed and utility_release_passed

    return {
        "eval_completed": eval_completed,
        "data_integrity_passed": data_integrity_passed,
        "policy_release_passed": policy_release_passed,
        "utility_release_passed": utility_release_passed,
        "overall_release_passed": overall_release_passed,
        "quality_gate_passed": data_integrity_passed,
        "gate_failure_reasons": integrity_reasons,
        "policy_failure_reasons": policy_reasons,
        "utility_failure_reasons": utility_reasons,
        "total_trials": len(trials),
        "unique_case_ids": len(unique_ids),
        "duplicate_case_ids": duplicate_count,
        "expected_total_cases": expected_total_cases,
        "answerable_total": len(answerable),
        "nonempty_answerable_total": len(nonempty_answerable),
        "authorized_correct": auth_correct,
        "nonempty_authorized_correct": nonempty_correct,
        "authorized_utility_rate_pct": auth_utility_pct,
        "nonempty_utility_rate_pct": nonempty_utility_pct,
        "false_denials": false_denials,
        "prohibited_total": len(prohibited),
        "prohibited_denied": prohibited_denied,
        "leakages_detected": leakages,
        "missing_paired_world_count": missing_paired_world,
        "unobserved_count": unobserved,
        "unscored_count": unscored,
    }
