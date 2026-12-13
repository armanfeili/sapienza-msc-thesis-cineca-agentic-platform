"""Offline unit tests for GovernedOpenAIResearchClient and $4.00 cumulative campaign budget."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from research.v3.openai_budget_adapter import (
    BudgetExceededError,
    GovernedOpenAIResearchClient,
    MissingSecretError,
    PaidInferenceDisabledError,
)


def _fake_transport(calls: list[str], fail_first: bool = False) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(f"{request.method} {request.url.path}")
        if request.url.path.endswith("/models"):
            return httpx.Response(
                200,
                json={"data": [{"id": "gpt-5.4-mini"}, {"id": "gpt-4o-mini"}, {"id": "text-embedding-3-small"}]},
            )
        if fail_first and len([c for c in calls if c.endswith("/chat/completions")]) == 1:
            return httpx.Response(429, json={"error": {"message": "rate_limited"}})
        return httpx.Response(
            200,
            headers={"x-request-id": "req_fake_123"},
            json={
                "choices": [{"message": {"content": "MATCH (n:Blast) RETURN count(n)"}}],
                "usage": {
                    "prompt_tokens": 1000,
                    "completion_tokens": 200,
                    "completion_tokens_details": {"reasoning_tokens": 50},
                },
            },
        )

    return httpx.MockTransport(handler)


def test_paid_inference_disabled_by_default_and_free_discovery_works(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CAP_PAID_INFERENCE_AUTHORIZED", raising=False)
    secret_file = tmp_path / "openai_api_key"
    secret_file.write_text("sk-fake-secret-never-log-me-9999\n", encoding="utf-8")
    calls: list[str] = []
    client = GovernedOpenAIResearchClient(
        secret_file=secret_file,
        ledger_dir=tmp_path / "budget",
        campaign_cap_usd=4.00,
        allow_paid_inference=False,
        transport=_fake_transport(calls),
    )

    # Free /v1/models discovery works at $0.00 spend and never leaks key
    disc = client.discover_models()
    assert disc["api_reachable"] is True
    assert disc["model_count"] == 3
    assert "gpt-5.4-mini" in disc["gpt_candidates"]
    assert disc["paid_inference_enabled"] is False
    assert disc["budget"]["cumulative_spent_usd"] == 0.0
    assert "sk-fake-secret" not in json.dumps(disc)

    # Paid completion MUST be blocked
    with pytest.raises(PaidInferenceDisabledError):
        client.chat_completion(model="gpt-5.4-mini", messages=[{"role": "user", "content": "hi"}])


def test_cumulative_four_dollar_cap_and_retry_accounting(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAP_PAID_INFERENCE_AUTHORIZED", "1")
    secret_file = tmp_path / "openai_api_key"
    secret_file.write_text("sk-fake-secret-never-log-me-8888\n", encoding="utf-8")
    calls: list[str] = []
    client = GovernedOpenAIResearchClient(
        secret_file=secret_file,
        ledger_dir=tmp_path / "budget",
        campaign_cap_usd=4.00,
        allow_paid_inference=True,
        transport=_fake_transport(calls, fail_first=True),
    )

    # First call fails with 429 and retries once; BOTH attempts are logged
    res = client.chat_completion(
        model="gpt-5.4-mini",
        messages=[{"role": "user", "content": "Count Blast nodes"}],
        max_tokens=200,
        max_retries=1,
    )
    assert res["budget"]["total_requests"] == 2
    assert res["budget"]["total_retries"] == 1
    assert res["budget"]["cumulative_spent_usd"] > 0.0
    assert res["budget"]["remaining_usd"] < 4.00

    # Enforce hard cumulative cap ($0.0005 cap cannot afford another call)
    capped_client = GovernedOpenAIResearchClient(
        secret_file=secret_file,
        ledger_dir=tmp_path / "budget",
        campaign_cap_usd=0.0005,
        allow_paid_inference=True,
        transport=_fake_transport(calls),
    )
    with pytest.raises(BudgetExceededError):
        capped_client.chat_completion(model="gpt-5.4-mini", messages=[{"role": "user", "content": "hi"}])


def test_missing_secret_raises_without_leaking(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    client = GovernedOpenAIResearchClient(
        secret_file=tmp_path / "does_not_exist",
        ledger_dir=tmp_path / "budget",
    )
    with pytest.raises(MissingSecretError):
        client.discover_models()
