"""
CAP v4.2 Phase 0 Offline Acceptance Tests for Dual-Cap ($4.00 Campaign / $2.00 Pilot)
Transactional OpenAI Budget Ledger & Adapter.

All 22 offline tests execute against mocked transports and local temporary SQLite ledgers
($0.00 real OpenAI spend, zero network calls).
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
    DEFAULT_PILOT_CAP_MICROUSD,
    BudgetExceededError,
    BudgetLedgerCorruptionError,
    BudgetSettlementError,
    GovernedOpenAIResearchClient,
    PaidInferenceDisabledError,
    TransactionalBudgetLedger,
    UnknownModelPricingError,
    conservative_input_tokens_upper_bound,
    estimate_cost_microusd,
)


def _multiprocess_reserve_worker(ledger_dir_str: str, reserve_microusd: int, pilot_cap_usd: float) -> str:
    """Top-level picklable worker for true multi-process SQLite concurrency test."""
    ledger = TransactionalBudgetLedger(
        ledger_dir=Path(ledger_dir_str),
        campaign_cap_usd=4.00,
        pilot_cap_usd=pilot_cap_usd,
    )
    try:
        res_id, _att_id = ledger.reserve(
            model="gpt-5.4-mini-2026-03-17",
            endpoint="/v1/chat/completions",
            worst_case_microusd=reserve_microusd,
        )
        return f"OK:{res_id}"
    except BudgetExceededError:
        return "REJECTED"


def _seed_spent(ledger: TransactionalBudgetLedger, exact_microusd: int) -> str:
    """Seed exact settled spend using gpt-4.1-nano (0.10 microusd/in_tok => 10 tokens = 1 microusd)."""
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
    return res_id


def test_01_concurrent_threads_never_exceed_4_usd_cap(tmp_path: Path) -> None:
    ledger = TransactionalBudgetLedger(ledger_dir=tmp_path, campaign_cap_usd=4.00, pilot_cap_usd=4.00)
    _seed_spent(ledger, 3_998_500)

    def _try_reserve(_: int) -> str:
        try:
            ledger.reserve(model="gpt-5.4-mini-2026-03-17", endpoint="/v1/chat/completions", worst_case_microusd=1_344)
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


def test_02_concurrent_multiprocess_never_exceeds_2_usd_pilot_cap(tmp_path: Path) -> None:
    """True OS multi-process contention right at the $2.00 persistent pilot cap."""
    ledger = TransactionalBudgetLedger(ledger_dir=tmp_path, campaign_cap_usd=4.00, pilot_cap_usd=2.00)
    _seed_spent(ledger, 1_998_500)

    ctx = multiprocessing.get_context("spawn")
    with ctx.Pool(processes=3) as pool:
        results = pool.starmap(_multiprocess_reserve_worker, [(str(tmp_path), 1_344, 2.00) for _ in range(3)])

    ok_count = sum(1 for r in results if r.startswith("OK:"))
    rej_count = sum(1 for r in results if r == "REJECTED")
    assert ok_count == 1
    assert rej_count == 2
    st = ledger.status()
    assert st.committed_microusd <= DEFAULT_PILOT_CAP_MICROUSD
    assert st.remaining_pilot_microusd == 2_000_000 - (1_998_500 + 1_344)
    assert st.remaining_campaign_microusd == 4_000_000 - (1_998_500 + 1_344)


def test_03_timeout_after_dispatch_keeps_reservation_pending_uncertain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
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
            model="gpt-5.4-mini-2026-03-17",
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
            model="gpt-5.4-mini-2026-03-17",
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
                "model": "gpt-5.4-mini-2026-03-17",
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
        model="gpt-5.4-mini-2026-03-17",
        messages=[{"role": "user", "content": "a"}],
        max_completion_tokens=50,
        max_retries=2,
    )
    assert res["content"] == "ok"
    st = client.ledger.status()
    assert st.total_requests == 3
    assert st.total_retries == 2
    assert st.pending_uncertain_count == 1
    assert st.settled_microusd == estimate_cost_microusd("gpt-5.4-mini-2026-03-17", 100, 20)


def test_06_process_restart_preserves_pending_and_settled_reservations(tmp_path: Path) -> None:
    l1 = TransactionalBudgetLedger(ledger_dir=tmp_path, campaign_cap_usd=4.00, pilot_cap_usd=2.00)
    _seed_spent(l1, 750_000)
    r2, _ = l1.reserve(model="gpt-5.4-mini-2026-03-17", endpoint="/v1/chat/completions", worst_case_microusd=1_000_000)
    l1.mark_uncertain(r2, note="crash_before_response")

    l2 = TransactionalBudgetLedger(ledger_dir=tmp_path, campaign_cap_usd=4.00, pilot_cap_usd=2.00)
    st = l2.status()
    assert st.settled_microusd == 750_000
    assert st.pending_reserved_microusd == 1_000_000
    assert st.committed_microusd == 1_750_000
    assert st.remaining_pilot_microusd == 250_000
    with pytest.raises(BudgetExceededError):
        l2.reserve(model="gpt-5.4-mini-2026-03-17", endpoint="/v1/chat/completions", worst_case_microusd=300_000)


def test_07_corrupted_sqlite_file_fails_closed(tmp_path: Path) -> None:
    db_file = tmp_path / "openai_campaign_budget.sqlite3"
    db_file.write_bytes(b"NOT_A_VALID_SQLITE_DATABASE_HEADER_CORRUPTED!!!")
    with pytest.raises(BudgetLedgerCorruptionError):
        TransactionalBudgetLedger(ledger_dir=tmp_path, campaign_cap_usd=4.00, pilot_cap_usd=2.00)


def test_08_cannot_raise_campaign_or_pilot_cap_on_reopen(tmp_path: Path) -> None:
    """
    Astra's exact Phase 0 finding:
      Spend $2.00 under a $2.00 pilot cap -> reopening with pilot_cap_usd=4.00 MUST FAIL CLOSED
      (never restore another $2.00 of spending!).
    """
    l1 = TransactionalBudgetLedger(ledger_dir=tmp_path, campaign_cap_usd=4.00, pilot_cap_usd=2.00)
    _seed_spent(l1, 2_000_000)
    assert l1.status().remaining_pilot_microusd == 0

    with pytest.raises(BudgetLedgerCorruptionError, match="Refusing to raise persistent pilot cap"):
        TransactionalBudgetLedger(ledger_dir=tmp_path, campaign_cap_usd=4.00, pilot_cap_usd=4.00)

    # Reopening with same $2.00 pilot cap keeps $0.00 remaining
    l2 = TransactionalBudgetLedger(ledger_dir=tmp_path, campaign_cap_usd=4.00, pilot_cap_usd=2.00)
    assert l2.status().remaining_pilot_microusd == 0
    with pytest.raises(BudgetExceededError):
        l2.reserve(model="gpt-5.4-mini-2026-03-17", endpoint="/v1/chat/completions", worst_case_microusd=1)


def test_09_unknown_model_pricing_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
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
    cost = estimate_cost_microusd(
        "gpt-5.4-mini-2026-03-17",
        input_tokens=1000,
        completion_tokens=200,
        reasoning_tokens=50,
    )
    assert cost == 1_650

    cost_cached = estimate_cost_microusd(
        "gpt-5.4-mini-2026-03-17",
        input_tokens=1000,
        cached_input_tokens=500,
        completion_tokens=200,
        reasoning_tokens=50,
    )
    assert cost_cached == 1_313

    with pytest.raises(ValueError):
        estimate_cost_microusd("gpt-5.4-mini-2026-03-17", 100, 50, reasoning_tokens=60)


def test_11_exact_4_usd_exhaustion_rejects_even_1_microusd(tmp_path: Path) -> None:
    ledger = TransactionalBudgetLedger(ledger_dir=tmp_path, campaign_cap_usd=4.00, pilot_cap_usd=4.00)
    _seed_spent(ledger, 4_000_000)
    assert ledger.status().remaining_microusd == 0
    with pytest.raises(BudgetExceededError):
        ledger.reserve(model="gpt-5.4-mini-2026-03-17", endpoint="/v1/chat/completions", worst_case_microusd=1)


def test_12_no_monthly_reset_across_calendar_transitions(tmp_path: Path) -> None:
    ledger = TransactionalBudgetLedger(ledger_dir=tmp_path, campaign_cap_usd=4.00, pilot_cap_usd=2.00)
    _seed_spent(ledger, 1_500_000)
    with ledger._connect() as conn:
        conn.execute("UPDATE reservations SET created_utc = '2025-01-01T00:00:00Z', updated_utc = '2025-01-01T00:00:00Z'")
    st = ledger.status()
    assert st.settled_microusd == 1_500_000
    assert st.remaining_pilot_microusd == 500_000
    with pytest.raises(BudgetExceededError):
        ledger.reserve(model="gpt-5.4-mini-2026-03-17", endpoint="/v1/chat/completions", worst_case_microusd=600_000)


def test_13_paid_inference_disabled_by_default_and_auto_disable_works(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CAP_PAID_INFERENCE_AUTHORIZED", raising=False)
    secret_val = "sk-proj-TOPSECRET-DO-NOT-LEAK-987654321"
    secret_file = tmp_path / "key"
    secret_file.write_text(secret_val, encoding="utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "gpt-5.4-mini-2026-03-17"}]})
        return httpx.Response(
            200,
            json={
                "model": "gpt-5.4-mini-2026-03-17",
                "choices": [{"message": {"content": "ok"}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            },
        )

    client = GovernedOpenAIResearchClient(
        secret_file=secret_file,
        ledger_dir=tmp_path / "ledger",
        transport=httpx.MockTransport(handler),
    )

    with pytest.raises(PaidInferenceDisabledError):
        client.chat_completion(model="gpt-5.4-mini-2026-03-17", messages=[{"role": "user", "content": "hi"}])

    discovery = client.discover_models()
    assert discovery["api_reachable"] is True
    assert discovery["paid_inference_enabled"] is False
    assert secret_val not in json.dumps(discovery)

    # Enable, then auto-disable -> subsequent paid call must fail
    monkeypatch.setenv("CAP_PAID_INFERENCE_AUTHORIZED", "1")
    client.allow_paid_inference = True
    client.chat_completion(model="gpt-5.4-mini-2026-03-17", messages=[{"role": "user", "content": "hi"}])
    client.disable_paid_inference()
    with pytest.raises(PaidInferenceDisabledError):
        client.chat_completion(model="gpt-5.4-mini-2026-03-17", messages=[{"role": "user", "content": "hi"}])


def test_14_conservative_utf8_byte_upper_bound_covers_persian_json_and_cypher() -> None:
    persian_msg = [{"role": "user", "content": "سلام! لطفاً همه گره‌های Blast متعلق به مستأجر را بشمار."}]
    cypher_msg = [{"role": "user", "content": '{"cypher": "MATCH (u:User)-[:RUNS]->(b:Blast) RETURN count(b)"}'}]
    assert conservative_input_tokens_upper_bound(persian_msg) >= len(persian_msg[0]["content"].encode("utf-8")) + 64
    assert conservative_input_tokens_upper_bound(cypher_msg) >= len(cypher_msg[0]["content"].encode("utf-8")) + 64


def test_15_immutable_idempotent_settlement_rejects_conflicts_and_unknown_ids(tmp_path: Path) -> None:
    """Astra's exact Phase 0 finding: calling settle() twice with different values MUST fail."""
    ledger = TransactionalBudgetLedger(ledger_dir=tmp_path, campaign_cap_usd=4.00, pilot_cap_usd=2.00)
    res_id, _ = ledger.reserve(model="gpt-5.4-mini-2026-03-17", endpoint="/v1/chat/completions", worst_case_microusd=5_000)

    first = ledger.settle(res_id, model="gpt-5.4-mini-2026-03-17", input_tokens=1000, completion_tokens=200)
    assert first["settled_microusd"] == 1_650
    assert first["idempotent_replay"] is False

    # Exact identical replay is idempotent
    replay = ledger.settle(res_id, model="gpt-5.4-mini-2026-03-17", input_tokens=1000, completion_tokens=200)
    assert replay["idempotent_replay"] is True
    assert replay["settled_microusd"] == 1_650

    # Conflicting usage MUST be rejected, preserving original cost
    with pytest.raises(BudgetSettlementError, match="Conflicting re-settlement"):
        ledger.settle(res_id, model="gpt-5.4-mini-2026-03-17", input_tokens=10, completion_tokens=5)
    assert ledger.status().settled_microusd == 1_650

    # Mismatched model MUST be rejected
    res2, _ = ledger.reserve(model="gpt-5.4-mini-2026-03-17", endpoint="/v1/chat/completions", worst_case_microusd=5_000)
    with pytest.raises(BudgetSettlementError, match="Model mismatch"):
        ledger.settle(res2, model="gpt-4.1-mini", input_tokens=100, completion_tokens=10)

    # Unknown reservation_id MUST be rejected
    with pytest.raises(BudgetSettlementError, match="Unknown reservation_id"):
        ledger.settle("res_does_not_exist", model="gpt-5.4-mini-2026-03-17", input_tokens=100, completion_tokens=10)


def test_16_missing_production_ledger_fails_closed(tmp_path: Path) -> None:
    """Prevent accidental fresh ledger creation in production_mode when missing or deleted."""
    prod_dir = tmp_path / "prod_budget"
    with pytest.raises(BudgetLedgerCorruptionError, match="missing"):
        TransactionalBudgetLedger(ledger_dir=prod_dir, production_mode=True, allow_create=False)

    # Explicit initialization creates bound ledger + campaign_identity.json
    l1 = TransactionalBudgetLedger.initialize_production_ledger(ledger_dir=prod_dir)
    _seed_spent(l1, 500_000)
    assert (prod_dir / "campaign_identity.json").exists()

    # If SQLite file is deleted while identity file remains -> fail closed even with allow_create=True
    (prod_dir / "openai_campaign_budget.sqlite3").unlink()
    with pytest.raises(BudgetLedgerCorruptionError, match="SQLite ledger is missing"):
        TransactionalBudgetLedger(ledger_dir=prod_dir, production_mode=True, allow_create=True)


def test_17_production_client_restricts_base_url_and_omits_unsupported_temperature(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Production client must only allow https://api.openai.com/v1 and respect model parameter compatibility."""
    with pytest.raises(ValueError, match="restricted to https://api.openai.com/v1"):
        GovernedOpenAIResearchClient(
            ledger_dir=tmp_path / "l1",
            base_url="https://evil-proxy.example.com/v1",
            transport=None,
        )

    monkeypatch.setenv("CAP_PAID_INFERENCE_AUTHORIZED", "1")
    secret_file = tmp_path / "key"
    secret_file.write_text("sk-test-params", encoding="utf-8")
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["payload"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "model": "gpt-5.4-mini-2026-03-17",
                "choices": [{"message": {"content": "MATCH (n) RETURN n"}}],
                "usage": {"prompt_tokens": 20, "completion_tokens": 10},
            },
        )

    client = GovernedOpenAIResearchClient(
        secret_file=secret_file,
        ledger_dir=tmp_path / "l2",
        allow_paid_inference=True,
        transport=httpx.MockTransport(handler),
    )
    client.chat_completion(
        model="gpt-5.4-mini-2026-03-17",
        messages=[{"role": "user", "content": "test"}],
        temperature=0.0,
    )
    # gpt-5.4-mini does not assume temperature support -> omitted cleanly
    assert "temperature" not in captured["payload"]
    assert captured["payload"]["max_completion_tokens"] == 256
