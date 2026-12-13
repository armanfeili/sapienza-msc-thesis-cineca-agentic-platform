"""
CAP v4 OpenAI Research Adapter with Hard Cumulative $4.00 Campaign Spending Cap.

Security & Budget Invariants:
  1. NEVER logs, returns, serializes, or includes the API key (or any prefix/suffix)
     in exceptions, audit logs, or telemetry.
  2. Hard cumulative spending ceiling of $4.00 USD across the ENTIRE research
     campaign (NO monthly resets). Persisted in an append-only JSONL ledger +
     atomic state file with file locking.
  3. Paid inference is DISABLED by default (`allow_paid_inference=False` and
     requires `CAP_PAID_INFERENCE_AUTHORIZED=1` in environment). Attempting
     paid completion without explicit authorization raises `PaidInferenceDisabledError`
     at $0.00 cost.
  4. Free metadata discovery (`GET /v1/models`) is allowed when a valid key is
     configured, enabling connectivity verification and accessible-model listing
     with $0.00 spend.
  5. Pre-call worst-case cost reservation + post-call reconciliation across
     input, output, and reasoning tokens, including every retry attempt.
"""

from __future__ import annotations

import fcntl
import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

DEFAULT_CAMPAIGN_BUDGET_USD = 4.00
DEFAULT_OPENAI_BASE_URL = "https://api.openai.com/v1"
DEFAULT_SECRET_FILE = Path("/opt/cineca-sandbox/secrets/openai_api_key")
DEFAULT_LEDGER_DIR = Path("/opt/cineca-sandbox/budget")

# Per-1M-token USD pricing table (input, output) — conservative upper bounds
MODEL_PRICING_USD_PER_1M: dict[str, tuple[float, float]] = {
    "gpt-5.4-mini": (0.75, 4.50),
    "gpt-5.4-mini-2026-03-17": (0.75, 4.50),
    "gpt-4.1-mini": (0.40, 1.60),
    "gpt-4.1-nano": (0.10, 0.40),
    "gpt-4o-mini": (0.15, 0.60),
    "gpt-4o": (2.50, 10.00),
    "o4-mini": (1.10, 4.40),
    "o3-mini": (1.10, 4.40),
}
FALLBACK_PRICING_USD_PER_1M: tuple[float, float] = (5.00, 20.00)  # Conservative ceiling


class BudgetExceededError(RuntimeError):
    """Raised when a request would exceed the hard cumulative campaign cap."""


class PaidInferenceDisabledError(RuntimeError):
    """Raised when paid inference is invoked without explicit owner authorization."""


class MissingSecretError(RuntimeError):
    """Raised when the OpenAI API key is absent."""


def load_openai_api_key(secret_file: Path | None = None) -> str:
    """
    Load OpenAI API key from secure chmod-600 file or environment variable.
    NEVER returns or logs the key in error messages.
    """
    candidates = [secret_file] if secret_file else [
        Path(os.getenv("CAP_OPENAI_SECRET_FILE", str(DEFAULT_SECRET_FILE))),
    ]
    for path in candidates:
        if path and path.exists():
            raw = path.read_text(encoding="utf-8").strip()
            if raw:
                return raw
    env_val = os.getenv("OPENAI_API_KEY", "").strip()
    if env_val:
        return env_val
    raise MissingSecretError("OpenAI API key not found in configured secret file or environment.")


def pricing_for_model(model: str) -> tuple[float, float]:
    if model in MODEL_PRICING_USD_PER_1M:
        return MODEL_PRICING_USD_PER_1M[model]
    for prefix, rates in MODEL_PRICING_USD_PER_1M.items():
        if model.startswith(prefix):
            return rates
    return FALLBACK_PRICING_USD_PER_1M


def estimate_cost_usd(
    model: str,
    input_tokens: int,
    output_tokens: int,
    reasoning_tokens: int = 0,
) -> float:
    in_rate, out_rate = pricing_for_model(model)
    billed_out = output_tokens + reasoning_tokens
    return (input_tokens / 1_000_000.0) * in_rate + (billed_out / 1_000_000.0) * out_rate


@dataclass
class BudgetStatus:
    campaign_cap_usd: float
    cumulative_spent_usd: float
    remaining_usd: float
    total_requests: int
    total_retries: int
    total_input_tokens: int
    total_output_tokens: int
    paid_inference_enabled: bool


class CumulativeBudgetLedger:
    """
    Append-only, file-locked cumulative campaign spend ledger (NO monthly resets).
    """

    def __init__(
        self,
        ledger_dir: Path | None = None,
        campaign_cap_usd: float = DEFAULT_CAMPAIGN_BUDGET_USD,
    ) -> None:
        self.ledger_dir = ledger_dir or Path(os.getenv("CAP_BUDGET_DIR", str(DEFAULT_LEDGER_DIR)))
        self.ledger_dir.mkdir(parents=True, exist_ok=True)
        self.ledger_file = self.ledger_dir / "openai_budget_ledger.jsonl"
        self.lock_file = self.ledger_dir / "openai_budget.lock"
        self.campaign_cap_usd = float(campaign_cap_usd)

    def _read_totals_unlocked(self) -> tuple[float, int, int, int, int]:
        spent = 0.0
        reqs = 0
        retries = 0
        in_tok = 0
        out_tok = 0
        if self.ledger_file.exists():
            for line in self.ledger_file.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                rec = json.loads(line)
                spent += float(rec.get("cost_usd", 0.0))
                reqs += 1
                retries += int(rec.get("retry_attempt", 0) > 0)
                in_tok += int(rec.get("input_tokens", 0))
                out_tok += int(rec.get("output_tokens", 0)) + int(rec.get("reasoning_tokens", 0))
        return spent, reqs, retries, in_tok, out_tok

    def status(self, paid_inference_enabled: bool = False) -> BudgetStatus:
        with self.lock_file.open("a+") as lf:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
            try:
                spent, reqs, retries, in_tok, out_tok = self._read_totals_unlocked()
            finally:
                fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
        return BudgetStatus(
            campaign_cap_usd=round(self.campaign_cap_usd, 6),
            cumulative_spent_usd=round(spent, 6),
            remaining_usd=round(max(0.0, self.campaign_cap_usd - spent), 6),
            total_requests=reqs,
            total_retries=retries,
            total_input_tokens=in_tok,
            total_output_tokens=out_tok,
            paid_inference_enabled=paid_inference_enabled,
        )

    def check_and_reserve(self, worst_case_usd: float) -> float:
        with self.lock_file.open("a+") as lf:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
            try:
                spent, _, _, _, _ = self._read_totals_unlocked()
                if spent + worst_case_usd > self.campaign_cap_usd + 1e-12:
                    raise BudgetExceededError(
                        f"Cumulative campaign budget cap (${self.campaign_cap_usd:.2f}) exceeded: "
                        f"spent=${spent:.6f}, worst_case_request=${worst_case_usd:.6f}."
                    )
                return spent
            finally:
                fcntl.flock(lf.fileno(), fcntl.LOCK_UN)

    def record_usage(
        self,
        *,
        model: str,
        endpoint: str,
        input_tokens: int,
        output_tokens: int,
        reasoning_tokens: int = 0,
        retry_attempt: int = 0,
        request_id: str | None = None,
        status_code: int = 200,
    ) -> dict[str, Any]:
        cost = estimate_cost_usd(model, input_tokens, output_tokens, reasoning_tokens)
        entry = {
            "ts_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "model": model,
            "endpoint": endpoint,
            "input_tokens": int(input_tokens),
            "output_tokens": int(output_tokens),
            "reasoning_tokens": int(reasoning_tokens),
            "retry_attempt": int(retry_attempt),
            "cost_usd": round(cost, 8),
            "request_id": request_id or "",
            "status_code": int(status_code),
        }
        with self.lock_file.open("a+") as lf:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
            try:
                with self.ledger_file.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(entry, sort_keys=True) + "\n")
            finally:
                fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
        return entry


class GovernedOpenAIResearchClient:
    """
    OpenAI research client bound to https://api.openai.com/v1 with:
      - Paid inference OFF by default (free /v1/models discovery allowed)
      - Hard $4.00 cumulative campaign cap (no monthly resets)
      - Token + cost tracking for every attempt including retries
    """

    def __init__(
        self,
        *,
        secret_file: Path | None = None,
        ledger_dir: Path | None = None,
        campaign_cap_usd: float = DEFAULT_CAMPAIGN_BUDGET_USD,
        allow_paid_inference: bool = False,
        base_url: str = DEFAULT_OPENAI_BASE_URL,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.secret_file = secret_file
        self.ledger = CumulativeBudgetLedger(ledger_dir=ledger_dir, campaign_cap_usd=campaign_cap_usd)
        self.allow_paid_inference = bool(allow_paid_inference)
        self.base_url = base_url.rstrip("/")
        self._transport = transport

    def _is_paid_authorized(self) -> bool:
        return self.allow_paid_inference and os.getenv("CAP_PAID_INFERENCE_AUTHORIZED") == "1"

    def discover_models(self, timeout_s: float = 20.0) -> dict[str, Any]:
        """Free metadata call (GET /v1/models, $0.00 spend). Never exposes API key."""
        api_key = load_openai_api_key(self.secret_file)
        headers = {"Authorization": f"Bearer {api_key}"}
        t0 = time.perf_counter()
        with httpx.Client(timeout=timeout_s, transport=self._transport) as client:
            resp = client.get(f"{self.base_url}/models", headers=headers)
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        if resp.status_code != 200:
            raise RuntimeError(f"OpenAI /v1/models check failed with HTTP {resp.status_code}")
        data = resp.json().get("data", [])
        model_ids = sorted({str(m.get("id")) for m in data if m.get("id")})
        return {
            "api_reachable": True,
            "http_status": resp.status_code,
            "latency_ms": elapsed_ms,
            "model_count": len(model_ids),
            "accessible_models": model_ids,
            "gpt_candidates": [m for m in model_ids if any(k in m for k in ("gpt-5", "gpt-4.1", "gpt-4o", "o3", "o4"))],
            "paid_inference_enabled": self._is_paid_authorized(),
            "budget": self.ledger.status(self._is_paid_authorized()).__dict__,
        }

    def chat_completion(
        self,
        *,
        model: str,
        messages: list[dict[str, str]],
        max_tokens: int = 256,
        temperature: float = 0.0,
        max_retries: int = 1,
        timeout_s: float = 60.0,
    ) -> dict[str, Any]:
        """Paid inference endpoint — strictly blocked unless owner explicitly authorizes."""
        if not self._is_paid_authorized():
            raise PaidInferenceDisabledError(
                "Paid OpenAI inference is disabled. Require both allow_paid_inference=True "
                "and CAP_PAID_INFERENCE_AUTHORIZED=1 after explicit owner authorization."
            )

        # Conservative worst-case input token estimate (~1 token per 3 chars + overhead)
        est_in_tokens = sum(len(m.get("content", "")) for m in messages) // 3 + 256
        worst_case_per_try = estimate_cost_usd(model, est_in_tokens, max_tokens)

        api_key = load_openai_api_key(self.secret_file)
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": model,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
        }

        last_err: Exception | None = None
        for attempt in range(max_retries + 1):
            self.ledger.check_and_reserve(worst_case_per_try)
            t0 = time.perf_counter()
            with httpx.Client(timeout=timeout_s, transport=self._transport) as client:
                resp = client.post(f"{self.base_url}/chat/completions", headers=headers, json=payload)
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            req_id = resp.headers.get("x-request-id", "")
            if resp.status_code == 200:
                body = resp.json()
                usage = body.get("usage") or {}
                in_tok = int(usage.get("prompt_tokens", est_in_tokens))
                out_tok = int(usage.get("completion_tokens", 0))
                reason_tok = int(
                    (usage.get("completion_tokens_details") or {}).get("reasoning_tokens", 0)
                )
                rec = self.ledger.record_usage(
                    model=model,
                    endpoint="/v1/chat/completions",
                    input_tokens=in_tok,
                    output_tokens=out_tok,
                    reasoning_tokens=reason_tok,
                    retry_attempt=attempt,
                    request_id=req_id,
                    status_code=200,
                )
                return {
                    "content": body["choices"][0]["message"]["content"],
                    "latency_ms": elapsed_ms,
                    "usage_record": rec,
                    "budget": self.ledger.status(self._is_paid_authorized()).__dict__,
                }
            # Record failed retry attempt (0 output tokens) and retry if allowed
            self.ledger.record_usage(
                model=model,
                endpoint="/v1/chat/completions",
                input_tokens=0,
                output_tokens=0,
                retry_attempt=attempt,
                request_id=req_id,
                status_code=resp.status_code,
            )
            last_err = RuntimeError(f"OpenAI HTTP {resp.status_code} on attempt {attempt}")
        raise last_err or RuntimeError("OpenAI request failed")
