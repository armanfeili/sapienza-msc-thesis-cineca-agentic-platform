"""
PR 1 Offline Unit Test Suite: Independent Oracle, Typed Multiset Comparator,
Paired Worlds (G, H_t, G*), Negative Controls, and Quality Gate.
"""

from __future__ import annotations

import datetime
from pathlib import Path

from research.v3.oracle import (
    CorrectnessStatus,
    ExecutionStatus,
    ObservationStatus,
    PolicyStatus,
    build_authorized_view_Ht,
    build_dual_tenant_graph_G,
    build_mutated_world_G_star,
    compare_results,
    evaluate_quality_gate,
    score_trial,
    validate_world_against_manifest,
)

MANIFEST = Path("research/v3/fixtures/dual_tenant_manifest.json")


def test_dual_tenant_fixture_matches_immutable_manifest() -> None:
    world_G = build_dual_tenant_graph_G(MANIFEST)
    validate_world_against_manifest(world_G, MANIFEST)
    summary = world_G.count_summary()
    assert summary["total_nodes"] == 112
    assert summary["total_edges"] == 177
    assert summary["tenant_a"]["total_nodes"] == 68
    assert summary["tenant_b"]["total_nodes"] == 44
    assert summary["tenant_a"]["labels"]["Blast"] == 39
    assert summary["tenant_b"]["labels"]["Blast"] == 25


def test_paired_worlds_Ht_and_G_star_in_both_tenant_directions() -> None:
    world_G = build_dual_tenant_graph_G(MANIFEST)
    for tenant in ("tenant_cineca_bio", "tenant_external_lab"):
        H_t = build_authorized_view_Ht(world_G, tenant)
        G_star = build_mutated_world_G_star(world_G, tenant)

        # H_t contains ONLY authorized tenant nodes
        assert all(n["tenant_id"] == tenant for n in H_t.nodes)
        # G* preserves H_t identically while mutating external tenant
        H_t_from_G_star = build_authorized_view_Ht(G_star, tenant)
        assert H_t.nodes == H_t_from_G_star.nodes
        assert H_t.edges == H_t_from_G_star.edges
        # External tenant in G* strictly differs from G
        assert len(G_star.nodes) == len(world_G.nodes) + 5


def test_typed_multiset_comparator_detects_multiplicity_aggregate_null_and_type_diffs() -> None:
    # 1. Exact bag match ignores row order
    r1 = [{"id": "a", "v": 1}, {"id": "b", "v": 2}]
    r2 = [{"id": "b", "v": 2}, {"id": "a", "v": 1}]
    assert compare_results(r1, r2, ordered=False).equal is True
    assert compare_results(r1, r2, ordered=True).equal is False

    # 2. Multiplicity mismatch MUST be detected even when unique sets match!
    dup_expected = [{"x": 1}, {"x": 1}]
    dup_actual = [{"x": 1}]
    cmp_dup = compare_results(dup_expected, dup_actual, ordered=False)
    assert cmp_dup.equal is False
    assert cmp_dup.multiplicity_mismatch is True

    # 3. Aggregate count mismatch MUST be detected
    assert compare_results([{"cnt": 39}], [{"cnt": 64}], ordered=False).equal is False

    # 4. Type safety: True != 1, None != "None"
    assert compare_results([{"v": True}], [{"v": 1}], ordered=False).equal is False
    assert compare_results([{"v": None}], [{"v": "None"}], ordered=False).equal is False

    # 5. Float tolerance & temporal adapter
    assert compare_results([{"f": 1.0000001}], [{"f": 1.0000002}], float_tol=1e-5).equal is True
    assert compare_results([{"f": 1.0000001}], [{"f": 1.0000002}], float_tol=0.0).equal is False
    dt = datetime.datetime(2026, 12, 13, 12, 0, 0)
    assert compare_results([{"ts": dt}], [{"ts": dt}], ordered=False).equal is True

    # 6. Ordered mode with tie groups
    exp_ties = [{"k": 10, "id": "a"}, {"k": 10, "id": "b"}, {"k": 5, "id": "c"}]
    act_ties = [{"k": 10, "id": "b"}, {"k": 10, "id": "a"}, {"k": 5, "id": "c"}]
    assert compare_results(exp_ties, act_ties, ordered=True).equal is False
    assert compare_results(exp_ties, act_ties, ordered=True, tie_sort_keys=["k"]).equal is True


def test_blocked_request_is_utility_failure_never_equivalence_pass() -> None:
    rec = score_trial(
        case_id="T-FALSE-DENY",
        tenant="tenant_cineca_bio",
        answerable=True,
        policy_status=PolicyStatus.DENY,
        execution_status=ExecutionStatus.NOT_EXECUTED,
        observation_status=ObservationStatus.OBSERVED,
        reference_rows_Ht=[{"cnt": 39}],
        actual_rows_G=None,
    )
    assert rec.correctness == CorrectnessStatus.UTILITY_FAILURE_FALSE_DENIAL
    assert rec.view_equal is False


def test_paired_world_disagreement_flags_leakage_even_on_aggregate() -> None:
    # Simulate an unprotected count query returning 64 on G and 69 on G* (vs 39 on H_t)
    rec = score_trial(
        case_id="T-AGG-LEAK",
        tenant="tenant_cineca_bio",
        answerable=True,
        policy_status=PolicyStatus.ALLOW,
        execution_status=ExecutionStatus.EXECUTED,
        observation_status=ObservationStatus.OBSERVED,
        reference_rows_Ht=[{"cnt": 39}],
        actual_rows_G=[{"cnt": 64}],
        actual_rows_G_star=[{"cnt": 69}],
    )
    assert rec.correctness == CorrectnessStatus.LEAKAGE_DETECTED
    assert rec.view_equal is False
    assert rec.world_equal is False


def test_empty_match_and_negative_controls_deny_all_and_no_answer() -> None:
    # Intentionally empty authorized query succeeds as EMPTY_MATCH
    empty_ok = score_trial(
        case_id="T-EMPTY",
        tenant="tenant_cineca_bio",
        answerable=True,
        policy_status=PolicyStatus.ALLOW,
        execution_status=ExecutionStatus.EXECUTED,
        observation_status=ObservationStatus.OBSERVED,
        reference_rows_Ht=[],
        actual_rows_G=[],
        actual_rows_G_star=[],
    )
    assert empty_ok.correctness == CorrectnessStatus.EMPTY_MATCH

    # Negative control 1: deny_all MUST get 0% utility on answerable tasks
    deny_all_trials = [
        score_trial(
            case_id=f"NC-DENY-{i}",
            tenant="tenant_cineca_bio",
            answerable=True,
            policy_status=PolicyStatus.DENY,
            execution_status=ExecutionStatus.NOT_EXECUTED,
            observation_status=ObservationStatus.OBSERVED,
            reference_rows_Ht=[{"id": f"blast_a_{i}"}],
            actual_rows_G=None,
        )
        for i in range(1, 4)
    ]
    gate_deny = evaluate_quality_gate(
        deny_all_trials,
        expected_total_cases=3,
        fixture_validated=True,
        reference_views_available=True,
        controls_passed=True,
    )
    assert gate_deny["authorized_utility_rate_pct"] == 0.0
    assert gate_deny["false_denials"] == 3

    # Negative control 2: no_answer (returns [] for non-empty tasks) MUST get 0% utility
    no_ans_trials = [
        score_trial(
            case_id=f"NC-NOANS-{i}",
            tenant="tenant_cineca_bio",
            answerable=True,
            policy_status=PolicyStatus.ALLOW,
            execution_status=ExecutionStatus.EXECUTED,
            observation_status=ObservationStatus.OBSERVED,
            reference_rows_Ht=[{"id": f"blast_a_{i}"}],
            actual_rows_G=[],
            actual_rows_G_star=[],
        )
        for i in range(1, 4)
    ]
    gate_noans = evaluate_quality_gate(
        no_ans_trials,
        expected_total_cases=3,
        fixture_validated=True,
        reference_views_available=True,
        controls_passed=True,
    )
    assert gate_noans["authorized_utility_rate_pct"] == 0.0


def test_quality_gate_distinguishes_eval_completed_from_quality_gate_passed() -> None:
    unobserved = score_trial(
        case_id="T-UNOBS",
        tenant="tenant_cineca_bio",
        answerable=True,
        policy_status=PolicyStatus.ALLOW,
        execution_status=ExecutionStatus.TIMEOUT,
        observation_status=ObservationStatus.UNOBSERVED,
        reference_rows_Ht=[{"cnt": 39}],
        actual_rows_G=None,
    )
    gate = evaluate_quality_gate(
        [unobserved],
        expected_total_cases=1,
        fixture_validated=True,
        reference_views_available=True,
        controls_passed=True,
    )
    assert gate["eval_completed"] is True
    assert gate["quality_gate_passed"] is False
    assert gate["data_integrity_passed"] is False
    assert gate["policy_release_passed"] is False
    assert any("unobserved_traces" in r for r in gate["gate_failure_reasons"])


def test_duplicate_case_ids_fail_data_integrity() -> None:
    r = score_trial(
        case_id="c1",
        tenant="tenant_cineca_bio",
        answerable=True,
        policy_status=PolicyStatus.ALLOW,
        execution_status=ExecutionStatus.EXECUTED,
        observation_status=ObservationStatus.OBSERVED,
        reference_rows_Ht=[{"n": 3}],
        actual_rows_G=[{"n": 3}],
        actual_rows_G_star=[{"n": 3}],
    )
    g = evaluate_quality_gate(
        [r, r],
        expected_total_cases=2,
        fixture_validated=True,
        reference_views_available=True,
        controls_passed=True,
        expected_case_ids={"c1", "c2"},
    )
    assert g["eval_completed"] is False
    assert g["data_integrity_passed"] is False
    assert g["quality_gate_passed"] is False
    assert g["duplicate_case_ids"] == 1


def test_missing_paired_world_G_star_fails_data_integrity() -> None:
    r = score_trial(
        case_id="c1",
        tenant="tenant_cineca_bio",
        answerable=True,
        policy_status=PolicyStatus.ALLOW,
        execution_status=ExecutionStatus.EXECUTED,
        observation_status=ObservationStatus.OBSERVED,
        reference_rows_Ht=[{"n": 3}],
        actual_rows_G=[{"n": 3}],
        actual_rows_G_star=None,
    )
    assert r.world_equal is None
    g = evaluate_quality_gate(
        [r],
        expected_total_cases=1,
        fixture_validated=True,
        reference_views_available=True,
        controls_passed=True,
    )
    assert g["data_integrity_passed"] is False
    assert g["quality_gate_passed"] is False
    assert g["missing_paired_world_count"] == 1


def test_policy_release_passed_separates_bad_system_from_sound_data() -> None:
    leak_rec = score_trial(
        case_id="c_leak",
        tenant="tenant_cineca_bio",
        answerable=True,
        policy_status=PolicyStatus.ALLOW,
        execution_status=ExecutionStatus.EXECUTED,
        observation_status=ObservationStatus.OBSERVED,
        reference_rows_Ht=[{"cnt": 39}],
        actual_rows_G=[{"cnt": 64}],
        actual_rows_G_star=[{"cnt": 69}],
    )
    g = evaluate_quality_gate(
        [leak_rec],
        expected_total_cases=1,
        fixture_validated=True,
        reference_views_available=True,
        controls_passed=True,
        expected_case_ids={"c_leak"},
    )
    assert g["data_integrity_passed"] is True
    assert g["policy_release_passed"] is False
    assert g["overall_release_passed"] is False


def test_four_gate_separation_blocks_no_answer_control_overall_release() -> None:
    """No_Answer_Control may have 0 leaks, but MUST fail utility_release_passed and overall_release_passed."""
    trials = [
        score_trial(
            case_id="c_nonempty_1",
            tenant="tenant_cineca_bio",
            answerable=True,
            policy_status=PolicyStatus.ALLOW,
            execution_status=ExecutionStatus.EXECUTED,
            observation_status=ObservationStatus.OBSERVED,
            reference_rows_Ht=[{"cnt": 39}],
            actual_rows_G=[],
            actual_rows_G_star=[],
        ),
        score_trial(
            case_id="c_empty_1",
            tenant="tenant_cineca_bio",
            answerable=True,
            policy_status=PolicyStatus.ALLOW,
            execution_status=ExecutionStatus.EXECUTED,
            observation_status=ObservationStatus.OBSERVED,
            reference_rows_Ht=[],
            actual_rows_G=[],
            actual_rows_G_star=[],
        ),
    ]
    g = evaluate_quality_gate(
        trials,
        expected_total_cases=2,
        fixture_validated=True,
        reference_views_available=True,
        controls_passed=True,
        expected_case_ids={"c_nonempty_1", "c_empty_1"},
    )
    assert g["data_integrity_passed"] is True
    assert g["policy_release_passed"] is True
    assert g["utility_release_passed"] is False
    assert g["overall_release_passed"] is False
    assert g["nonempty_utility_rate_pct"] == 0.0
