"""
P0 Offline Acceptance Tests for CAP v4.1 Transactional OpenAI Budget Ledger & Adapter.

All 14 mandatory offline tests execute against mocked transports and local temporary
SQLite ledgers ($0.00 real OpenAI spend, zero network calls).
"""

from __future__ import annotations

import concurrent.futures
import json
import multiprocessing
from pathlib import Path

import httpx
import pytest

from research.v3.openai_budget_adapter import (
    DEFAULT_CAMPAIGN_CAP_MICROUSD,
    BudgetExceededError,
    BudgetLedgerCorruptionError,
    GovernedOpenAIResearchClient,
    PaidInferenceDisabledError,
    TransactionalBudgetLedger,
    UnknownModelPricingError,
    conservative_input_tokens_upper_bound,
    estimate_cost_microusd,
)


def _multiprocess_reserve_worker(ledger_dir_str: str, reserve_microusd: int) -> str:
    """Top-level picklable worker for true multi-process SQLite concurrency test."""
    ledger = TransactionalBudgetLedger(ledger_dir=Path(ledger_dir_str), campaign_cap_usd=4.00)
    try:
        res_id, _att_id = ledger.reserve(
            model="gpt-5.4-mini",
            endpoint="/v1/chat/completions",
            worst_case_microusd=reserve_microusd,
        )
        return f"OK:{res_id}"
    except BudgetExceededError:
        return "REJECTED"


def _seed_spent(ledger: TransactionalBudgetLedger, exact_microusd: int) -> None:
    """Seed exact settled spend using gpt-4o (2.50 microusd/in_tok, 10.00 microusd/out_tok) or gpt-4.1-nano (0.10/0.40)."""
    # Using gpt-4o: 2.50 microusd/token => exact_microusd must be divisible by 5/2; using gpt-4.1-nano: 0.10 => 10 tokens = 1 microusd!
    res_id, _ = ledger.reserve(
        model="gpt-4.1-nano",
        endpoint="/v1/chat/completions",
        worst_case_microusd=exact_microusd,
    )
    rec = ledger.settle(
        res_id,
        model="gpt-4.1-nano",
        input_tokens=exact_microusd * 10,
        completion_tokens=0,
        http_status=200,
    )
    assert rec["settled_microusd"] == exact_microusd


def test_01_concurrent_threads_never_exceed_4_usd_cap(tmp_path: Path) -> None:
    """
    Reproduces Astra's exact race condition:
      Cap = $4.000000 (4,000,000 microusd)
      Previously spent = $3.998500 (3,998,500 microusd) -> Remaining = $0.001500 (1,500)
      Simultaneous requests of $0.001344 (1,344 microusd) each:
      EXACTLY ONE must succeed and the rest must fail with BudgetExceededError.
      Committed spend MUST remain <= 4,000,000 microusd ($4.00).
    """
    ledger = TransactionalBudgetLedger(ledger_dir=tmp_path, campaign_cap_usd=4.00)
    _seed_spent(ledger, 3_998_500)

    def _try_reserve(_: int) -> str:
        try:
            ledger.reserve(model="gpt-5.4-mini", endpoint="/v1/chat/completions", worst_case_microusd=1_344)
            return "OK"
        except BudgetExceededError:
            return "REJECTED"

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(_try_reserve, range(4)))

    assert results.count("OK") == 1
    assert results.count("REJECTED") == 3
    status = ledger.status()
    assert status.committed_microusd == 3_998_500 + 1_344
    assert status.committed_microusd <= DEFAULT_CAMPAIGN_CAP_MICROUSD


def test_02_concurrent_multiprocess_never_exceeds_4_usd_cap(tmp_path: Path) -> None:
    """True OS multi-process contention against the same SQLite WAL ledger."""
    ledger = TransactionalBudgetLedger(ledger_dir=tmp_path, campaign_cap_usd=4.00)
    _seed_spent(ledger, 3_998_500)

    ctx = multiprocessing.get_context("spawn")
    with ctx.Pool(processes=3) as pool:
        results = pool.starmap(_multiprocess_reserve_worker, [(str(tmp_path), 1_344) for _ in range(3)])

    ok_count = sum(1 for r in results if r.startswith("OK:"))
    rej_count = sum(1 for r in results if r == "REJECTED")
    assert ok_count == 1
    assert rej_count == 2
    assert ledger.status().committed_microusd <= DEFAULT_CAMPAIGN_CAP_MICROUSD


def test_03_timeout_after_dispatch_keeps_reservation_pending_uncertain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Network timeout after dispatch MUST NOT drop to $0.00; stays PENDING_UNCERTAIN."""
    monkeypatch.setenv("CAP_PAID_INFERENCE_AUTHORIZED", "1")
    secret_file = tmp_path / "key"
    secret_file.write_text("sk-test-never-expose-9999", encoding="utf-8")

    def timeout_transport(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("simulated network timeout after dispatch", request=request)

    client = GovernedOpenAIResearchClient(
        secret_file=secret_file,
        ledger_dir=tmp_path / "ledger",
        allow_paid_inference=True,
        transport=httpx.MockTransport(timeout_transport),
    )

    with pytest.raises(httpx.ReadTimeout):
        client.chat_completion(
            model="gpt-5.4-mini",
            messages=[{"role": "user", "content": "MATCH (b:Blast) RETURN count(b)"}],
            max_completion_tokens=200,
            max_retries=0,
        )

    st = client.ledger.status()
    assert st.total_requests == 1
    assert st.pending_uncertain_count == 1
    assert st.pending_reserved_microusd > 0
    assert st.committed_microusd == st.pending_reserved_microusd


def test_04_missing_usage_in_200_response_stays_pending_uncertain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """HTTP 200 without usage field MUST keep worst-case reservation locked as PENDING_UNCERTAIN."""
    monkeypatch.setenv("CAP_PAID_INFERENCE_AUTHORIZED", "1")
    secret_file = tmp_path / "key"
    secret_file.write_text("sk-test-missing-usage", encoding="utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"id": "chatcmpl-nousage", "choices": [{"message": {"content": "MATCH (n) RETURN n"}}]},
        )

    client = GovernedOpenAIResearchClient(
        secret_file=secret_file,
        ledger_dir=tmp_path / "ledger",
        allow_paid_inference=True,
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(RuntimeError, match="Missing usage metadata"):
        client.chat_completion(
            model="gpt-5.4-mini",
            messages=[{"role": "user", "content": "Count nodes"}],
            max_completion_tokens=100,
            max_retries=0,
        )
    st = client.ledger.status()
    assert st.pending_uncertain_count == 1
    assert st.pending_reserved_microusd > 0


def test_05_http_429_and_500_retries_each_require_independent_reservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    HTTP 429 (confirmed rejected before billing) releases its reservation, while HTTP 500
    (ambiguous) stays PENDING_UNCERTAIN. Every retry attempt creates a distinct attempt row.
    """
    monkeypatch.setenv("CAP_PAID_INFERENCE_AUTHORIZED", "1")
    secret_file = tmp_path / "key"
    secret_file.write_text("sk-test-retries", encoding="utf-8")
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, json={"error": {"message": "rate_limited"}})
        if calls["n"] == 2:
            return httpx.Response(500, json={"error": {"message": "internal_server_error"}})
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-ok",
                "choices": [{"message": {"content": "ok"}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 20},
            },
        )

    client = GovernedOpenAIResearchClient(
        secret_file=secret_file,
        ledger_dir=tmp_path / "ledger",
        allow_paid_inference=True,
        transport=httpx.MockTransport(handler),
    )

    res = client.chat_completion(
        model="gpt-5.4-mini",
        messages=[{"role": "user", "content": "a"}],
        max_completion_tokens=50,
        max_retries=2,
    )
    assert res["content"] == "ok"
    st = client.ledger.status()
    assert st.total_requests == 3
    assert st.total_retries == 2
    assert st.pending_uncertain_count == 1  # HTTP 500 remains locked!
    assert st.settled_microusd == estimate_cost_microusd("gpt-5.4-mini", 100, 20)


def test_06_process_restart_preserves_pending_and_settled_reservations(tmp_path: Path) -> None:
    """Re-instantiating TransactionalBudgetLedger from disk preserves all state."""
    l1 = TransactionalBudgetLedger(ledger_dir=tmp_path, campaign_cap_usd=4.00)
    _seed_spent(l1, 750_000)
    r2, _ = l1.reserve(model="gpt-5.4-mini", endpoint="/v1/chat/completions", worst_case_microusd=2_500_000)
    l1.mark_uncertain(r2, note="crash_before_response")

    # Fresh instance simulating process restart / container reboot
    l2 = TransactionalBudgetLedger(ledger_dir=tmp_path, campaign_cap_usd=4.00)
    st = l2.status()
    assert st.settled_microusd == 750_000
    assert st.pending_reserved_microusd == 2_500_000
    assert st.committed_microusd == 3_250_000
    assert st.remaining_microusd == 750_000
    with pytest.raises(BudgetExceededError):
        l2.reserve(model="gpt-5.4-mini", endpoint="/v1/chat/completions", worst_case_microusd=800_000)


def test_07_corrupted_sqlite_file_fails_closed(tmp_path: Path) -> None:
    """Corrupting the SQLite database file MUST raise BudgetLedgerCorruptionError."""
    db_file = tmp_path / "openai_campaign_budget.sqlite3"
    db_file.write_bytes(b"NOT_A_VALID_SQLITE_DATABASE_HEADER_CORRUPTED!!!")
    with pytest.raises(BudgetLedgerCorruptionError):
        TransactionalBudgetLedger(ledger_dir=tmp_path, campaign_cap_usd=4.00)


def test_08_cannot_raise_campaign_cap_above_4_usd_or_persisted_cap(tmp_path: Path) -> None:
    """Prevent raising cap above $4.00 or tampering with an existing lower cap."""
    with pytest.raises(BudgetLedgerCorruptionError):
        TransactionalBudgetLedger(ledger_dir=tmp_path / "over", campaign_cap_usd=5.00)

    TransactionalBudgetLedger(ledger_dir=tmp_path / "lower", campaign_cap_usd=2.00)
    with pytest.raises(BudgetLedgerCorruptionError):
        TransactionalBudgetLedger(ledger_dir=tmp_path / "lower", campaign_cap_usd=4.00)


def test_09_unknown_model_pricing_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Unpriced models MUST be rejected for paid inference."""
    monkeypatch.setenv("CAP_PAID_INFERENCE_AUTHORIZED", "1")
    with pytest.raises(UnknownModelPricingError):
        estimate_cost_microusd("gpt-99-unknown-model", 100, 50)

    secret_file = tmp_path / "key"
    secret_file.write_text("sk-test-unknown", encoding="utf-8")
    client = GovernedOpenAIResearchClient(
        secret_file=secret_file,
        ledger_dir=tmp_path / "ledger",
        allow_paid_inference=True,
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json={})),
    )
    with pytest.raises(UnknownModelPricingError):
        client.chat_completion(
            model="gpt-99-unknown-model",
            messages=[{"role": "user", "content": "hi"}],
            max_completion_tokens=10,
        )


def test_10_exact_reasoning_token_and_cached_input_accounting() -> None:
    """
    Astra's exact verification case for gpt-5.4-mini:
      input_tokens = 1000 ($0.75/1M -> 750 microusd)
      completion_tokens = 200 ($4.50/1M -> 900 microusd), with 50 reasoning_tokens INCLUDED
      Total MUST be EXACTLY 1,650 microusd ($0.001650), NOT 1,875 microusd!
    """
    cost = estimate_cost_microusd(
        "gpt-5.4-mini",
        input_tokens=1000,
        completion_tokens=200,
        reasoning_tokens=50,
    )
    assert cost == 1_650

    # With 500 cached input tokens: 500*0.75 + 500*0.075 + 200*4.50 = 375 + 37.5 + 900 = 1312.5 -> ceil = 1313
    cost_cached = estimate_cost_microusd(
        "gpt-5.4-mini",
        input_tokens=1000,
        cached_input_tokens=500,
        completion_tokens=200,
        reasoning_tokens=50,
    )
    assert cost_cached == 1_313

    with pytest.raises(ValueError):
        estimate_cost_microusd("gpt-5.4-mini", 100, 50, reasoning_tokens=60)


def test_11_exact_4_usd_exhaustion_rejects_even_1_microusd(tmp_path: Path) -> None:
    """Once $4.000000 is committed, even 1 microdollar more is rejected."""
    ledger = TransactionalBudgetLedger(ledger_dir=tmp_path, campaign_cap_usd=4.00)
    _seed_spent(ledger, 4_000_000)
    assert ledger.status().remaining_microusd == 0
    with pytest.raises(BudgetExceededError):
        ledger.reserve(model="gpt-5.4-mini", endpoint="/v1/chat/completions", worst_case_microusd=1)


def test_12_no_monthly_reset_across_calendar_transitions(tmp_path: Path) -> None:
    """Permanent cumulative spend does NOT reset when calendar month/year changes."""
    ledger = TransactionalBudgetLedger(ledger_dir=tmp_path, campaign_cap_usd=4.00)
    _seed_spent(ledger, 3_500_000)
    with ledger._connect() as conn:
        conn.execute("UPDATE reservations SET created_utc = '2025-01-01T00:00:00Z', updated_utc = '2025-01-01T00:00:00Z'")
    st = ledger.status()
    assert st.settled_microusd == 3_500_000
    assert st.remaining_microusd == 500_000
    with pytest.raises(BudgetExceededError):
        ledger.reserve(model="gpt-5.4-mini", endpoint="/v1/chat/completions", worst_case_microusd=600_000)


def test_13_paid_inference_disabled_by_default_and_free_models_discovery_works(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Paid inference is strictly OFF by default; /v1/models discovery works at $0.00 and never leaks key."""
    monkeypatch.delenv("CAP_PAID_INFERENCE_AUTHORIZED", raising=False)
    secret_val = "sk-proj-TOPSECRET-DO-NOT-LEAK-987654321"
    secret_file = tmp_path / "key"
    secret_file.write_text(secret_val, encoding="utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("Authorization") == f"Bearer {secret_val}"
        if request.url.path.endswith("/models"):
            return httpx.Response(
                200,
                json={"data": [{"id": "gpt-5.4-mini"}, {"id": "gpt-4.1-mini"}, {"id": "gpt-4o-mini"}]},
            )
        return httpx.Response(500, json={"error": "should not be called"})

    client = GovernedOpenAIResearchClient(
        secret_file=secret_file,
        ledger_dir=tmp_path / "ledger",
        transport=httpx.MockTransport(handler),
    )

    with pytest.raises(PaidInferenceDisabledError):
        client.chat_completion(
            model="gpt-5.4-mini",
            messages=[{"role": "user", "content": "hi"}],
            max_completion_tokens=16,
        )

    discovery = client.discover_models()
    assert discovery["api_reachable"] is True
    assert discovery["paid_inference_enabled"] is False
    assert discovery["model_count"] == 3
    assert "gpt-5.4-mini" in discovery["gpt_candidates"]
    assert discovery["budget"]["committed_microusd"] == 0
    assert secret_val not in json.dumps(discovery)


def test_14_conservative_utf8_byte_upper_bound_covers_persian_json_and_cypher() -> None:
    """UTF-8 byte upper bound is always >= true token count for Persian, JSON, and Cypher."""
    persian_msg = [{"role": "user", "content": "سلام! لطفاً همه گره‌های Blast متعلق به مستأجر را بشمار."}]
    cypher_msg = [{"role": "user", "content": '{"cypher": "MATCH (u:User)-[:RUNS]->(b:Blast) RETURN count(b)"}'}]
    bound_fa = conservative_input_tokens_upper_bound(persian_msg)
    bound_cy = conservative_input_tokens_upper_bound(cypher_msg)
    assert bound_fa >= len(persian_msg[0]["content"].encode("utf-8")) + 64
    assert bound_cy >= len(cypher_msg[0]["content"].encode("utf-8")) + 64
