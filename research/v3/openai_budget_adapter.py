"""
CAP v4.2 Governed OpenAI Research Adapter with Dual Persistent Hard Caps ($4.00 Campaign / $2.00 Pilot).

Hard Financial & Security Invariants:
  1. Integer microdollar arithmetic (`1 USD = 1_000_000 microusd`). Zero float drift.
  2. Dual persistent SQLite WAL caps (`BEGIN IMMEDIATE` transactions) enforced atomically
     across concurrent threads, processes, crashes, deployments, and reboots:
       - Permanent lifetime campaign ceiling: `campaign_cap_microusd <= 4_000_000` ($4.00)
       - Persistent pilot authorization ceiling: `pilot_cap_microusd <= 2_000_000` ($2.00)
     Every reservation satisfies BOTH limits atomically across settled + pending + uncertain rows.
     Reopening an existing ledger with a higher cap or default config FAILS CLOSED.
  3. Immutable, idempotent settlement (`BudgetSettlementError` on conflicting usage,
     mismatched model, unknown reservation_id, or invalid state transitions).
  4. Campaign identity binding (`campaign_identity.json` + SQLite `campaign_meta`):
     missing, relocated, or corrupted production ledger fails closed.
  5. Exact reasoning-token accounting: in OpenAI Chat Completions, `completion_tokens`
     already includes `reasoning_tokens`; never double-counted (`billed_output = completion_tokens`).
  6. Unknown model pricing fails closed (`UnknownModelPricingError`).
  7. Production requests strictly restricted to `https://api.openai.com/v1`.
  8. Paid inference DISABLED by default (`PaidInferenceDisabledError`). Free `/v1/models` allowed.
  9. NEVER logs, returns, or includes the API key in errors, ledgers, or telemetry.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
import uuid
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx

MICROUSD_PER_USD = 1_000_000
DEFAULT_CAMPAIGN_CAP_MICROUSD = 4_000_000  # Exactly $4.00 USD permanent lifetime cap
DEFAULT_PILOT_CAP_MICROUSD = 2_000_000     # Exactly $2.00 USD authorized pilot cap
DEFAULT_CAMPAIGN_ID = "cap-v4-campaign-2026"
DEFAULT_PILOT_AUTH_ID = "cap-v4.2-pilot-2026-12-14"
OFFICIAL_OPENAI_BASE_URL = "https://api.openai.com/v1"
DEFAULT_SECRET_FILE = Path("/opt/cineca-sandbox/secrets/openai_api_key")
DEFAULT_LEDGER_DIR = Path("/opt/cineca-sandbox/budget")

PRICING_MANIFEST_VERSION = "2026-12-14-v4.2"

# Immutable versioned pricing manifest: (input_per_1M_usd, cached_input_per_1M_usd, output_per_1M_usd)
# Models not listed here are REJECTED for paid execution (fail-closed).
# Note: gpt-5.4-nano is marked deprecated in official OpenAI docs and excluded by default.
MODEL_PRICING_MANIFEST: dict[str, tuple[Decimal, Decimal, Decimal]] = {
    "gpt-5.4-mini-2026-03-17": (Decimal("0.75"), Decimal("0.075"), Decimal("4.50")),
    "gpt-5.4-mini": (Decimal("0.75"), Decimal("0.075"), Decimal("4.50")),
    "gpt-4.1-mini-2025-04-14": (Decimal("0.40"), Decimal("0.10"), Decimal("1.60")),
    "gpt-4.1-mini": (Decimal("0.40"), Decimal("0.10"), Decimal("1.60")),
    "gpt-4.1-nano": (Decimal("0.10"), Decimal("0.025"), Decimal("0.40")),
    "gpt-4o-mini-2024-07-18": (Decimal("0.15"), Decimal("0.075"), Decimal("0.60")),
    "gpt-4o-mini": (Decimal("0.15"), Decimal("0.075"), Decimal("0.60")),
    "gpt-4o": (Decimal("2.50"), Decimal("1.25"), Decimal("10.00")),
    "o4-mini": (Decimal("1.10"), Decimal("0.275"), Decimal("4.40")),
    "o3-mini": (Decimal("1.10"), Decimal("0.55"), Decimal("4.40")),
}

# Model-specific generation parameter compatibility (do not assume temperature is universally supported)
MODEL_SUPPORTS_TEMPERATURE: dict[str, bool] = {
    "gpt-5.4-mini-2026-03-17": False,
    "gpt-5.4-mini": False,
    "gpt-4.1-mini-2025-04-14": True,
    "gpt-4.1-mini": True,
    "gpt-4.1-nano": True,
    "gpt-4o-mini-2024-07-18": True,
    "gpt-4o-mini": True,
    "gpt-4o": True,
    "o4-mini": False,
    "o3-mini": False,
}


class BudgetExceededError(RuntimeError):
    """Raised when settled + pending + new reservation would exceed campaign or pilot cap."""


class BudgetLedgerCorruptionError(RuntimeError):
    """Raised fail-closed when the ledger database is missing, corrupted, relocated, or tampered with."""


class BudgetSettlementError(RuntimeError):
    """Raised when a settlement conflicts with an existing settlement, model, or state transition."""


class UnknownModelPricingError(RuntimeError):
    """Raised fail-closed when paid inference is requested for an unpriced model."""


class PaidInferenceDisabledError(RuntimeError):
    """Raised when paid inference is invoked without explicit owner authorization."""


class MissingSecretError(RuntimeError):
    """Raised when the OpenAI API key is absent."""


def load_openai_api_key(secret_file: Path | None = None) -> str:
    """Load OpenAI API key from chmod-600 secret file or env. Never exposes key."""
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


def pricing_for_model(model: str) -> tuple[Decimal, Decimal, Decimal]:
    """Return exact (input, cached_input, output) USD/1M pricing or fail closed."""
    if model in MODEL_PRICING_MANIFEST:
        return MODEL_PRICING_MANIFEST[model]
    raise UnknownModelPricingError(
        f"Model '{model}' is not in verified pricing manifest ({PRICING_MANIFEST_VERSION}); paid execution disabled."
    )


def estimate_cost_microusd(
    model: str,
    input_tokens: int,
    completion_tokens: int,
    *,
    cached_input_tokens: int = 0,
    reasoning_tokens: int = 0,
) -> int:
    """
    Compute exact integer microdollar cost using Decimal arithmetic (round up).

    IMPORTANT: In OpenAI Chat Completions, `completion_tokens` ALREADY includes
    `reasoning_tokens`. We validate `reasoning_tokens <= completion_tokens` and
    do NOT double-count reasoning tokens.
    """
    if input_tokens < 0 or completion_tokens < 0 or cached_input_tokens < 0 or reasoning_tokens < 0:
        raise ValueError("Token counts must be non-negative")
    if cached_input_tokens > input_tokens:
        raise ValueError("cached_input_tokens cannot exceed input_tokens")
    if reasoning_tokens > completion_tokens:
        raise ValueError("reasoning_tokens cannot exceed total completion_tokens")

    in_rate, cached_rate, out_rate = pricing_for_model(model)
    uncached_in = input_tokens - cached_input_tokens

    exact_micro = (
        Decimal(uncached_in) * in_rate
        + Decimal(cached_input_tokens) * cached_rate
        + Decimal(completion_tokens) * out_rate
    )
    return int(exact_micro.to_integral_value(rounding="ROUND_CEILING"))


def conservative_input_tokens_upper_bound(messages: list[dict[str, str]]) -> int:
    """
    Mathematically guaranteed conservative upper bound on BPE input tokens:
    every BPE token consumes >= 1 UTF-8 byte, so total UTF-8 byte length plus
    fixed chat-framing overhead is strictly >= true prompt tokens for English,
    Italian, Persian, JSON, Cypher, and code.
    """
    total_bytes = sum(len((m.get("content") or "").encode("utf-8")) + 16 for m in messages)
    return total_bytes + 64


@dataclass
class BudgetStatus:
    campaign_id: str
    pilot_authorization_id: str
    campaign_cap_usd: float
    campaign_cap_microusd: int
    pilot_cap_usd: float
    pilot_cap_microusd: int
    settled_microusd: int
    pending_reserved_microusd: int
    committed_microusd: int
    remaining_campaign_microusd: int
    remaining_pilot_microusd: int
    remaining_microusd: int
    cumulative_spent_usd: float
    remaining_campaign_usd: float
    remaining_pilot_usd: float
    remaining_usd: float
    total_requests: int
    pending_uncertain_count: int
    total_retries: int
    total_input_tokens: int
    total_output_tokens: int
    total_reasoning_tokens: int
    paid_inference_enabled: bool
    pricing_manifest_version: str


class TransactionalBudgetLedger:
    """
    Durable, multi-process-safe SQLite WAL cumulative campaign + pilot budget ledger.
    Enforces atomically:
      1. settled_microusd + pending_reserved_microusd <= campaign_cap_microusd ($4.00)
      2. pilot_settled_microusd + pilot_pending_reserved_microusd <= pilot_cap_microusd ($2.00)
    """

    def __init__(
        self,
        ledger_dir: Path | None = None,
        *,
        campaign_cap_usd: float = 4.00,
        pilot_cap_usd: float = 2.00,
        campaign_id: str = DEFAULT_CAMPAIGN_ID,
        pilot_authorization_id: str = DEFAULT_PILOT_AUTH_ID,
        production_mode: bool = False,
        allow_create: bool = True,
    ) -> None:
        self.ledger_dir = ledger_dir or Path(os.getenv("CAP_BUDGET_DIR", str(DEFAULT_LEDGER_DIR)))
        self.db_path = self.ledger_dir / "openai_campaign_budget.sqlite3"
        self.identity_path = self.ledger_dir / "campaign_identity.json"
        self.campaign_id = campaign_id
        self.pilot_authorization_id = pilot_authorization_id
        self.production_mode = bool(production_mode)

        self.requested_campaign_cap_microusd = int(
            (Decimal(str(campaign_cap_usd)) * Decimal(MICROUSD_PER_USD)).to_integral_value(rounding="ROUND_FLOOR")
        )
        self.requested_pilot_cap_microusd = int(
            (Decimal(str(pilot_cap_usd)) * Decimal(MICROUSD_PER_USD)).to_integral_value(rounding="ROUND_FLOOR")
        )
        if (
            self.requested_campaign_cap_microusd <= 0
            or self.requested_campaign_cap_microusd > DEFAULT_CAMPAIGN_CAP_MICROUSD
        ):
            raise BudgetLedgerCorruptionError(
                f"Campaign cap must be in (0, $4.00]; got {campaign_cap_usd}"
            )
        if (
            self.requested_pilot_cap_microusd <= 0
            or self.requested_pilot_cap_microusd > self.requested_campaign_cap_microusd
        ):
            raise BudgetLedgerCorruptionError(
                f"Pilot cap must be in (0, campaign_cap]; got pilot={pilot_cap_usd}, campaign={campaign_cap_usd}"
            )

        # Production identity protection: prevent silent fresh DB initialization when missing/relocated
        if self.production_mode and not allow_create:
            if not self.db_path.exists() or not self.identity_path.exists():
                raise BudgetLedgerCorruptionError(
                    f"Production budget ledger or identity file missing at {self.ledger_dir}; refusing to create fresh ledger."
                )
        if self.identity_path.exists() and not self.db_path.exists():
            raise BudgetLedgerCorruptionError(
                f"Campaign identity file exists at {self.identity_path} but SQLite ledger is missing; refusing fresh init."
            )

        self._allow_create = bool(allow_create)
        self.ledger_dir.mkdir(parents=True, exist_ok=True)
        self._init_and_verify_db()

    @classmethod
    def initialize_production_ledger(
        cls,
        ledger_dir: Path | None = None,
        *,
        campaign_cap_usd: float = 4.00,
        pilot_cap_usd: float = 2.00,
        campaign_id: str = DEFAULT_CAMPAIGN_ID,
        pilot_authorization_id: str = DEFAULT_PILOT_AUTH_ID,
    ) -> "TransactionalBudgetLedger":
        """Explicitly initialize (or open existing) bound production ledger."""
        return cls(
            ledger_dir=ledger_dir,
            campaign_cap_usd=campaign_cap_usd,
            pilot_cap_usd=pilot_cap_usd,
            campaign_id=campaign_id,
            pilot_authorization_id=pilot_authorization_id,
            production_mode=True,
            allow_create=True,
        )

    def _connect(self) -> sqlite3.Connection:
        try:
            conn = sqlite3.connect(str(self.db_path), timeout=30.0, isolation_level=None)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=FULL")
            return conn
        except sqlite3.DatabaseError as exc:
            raise BudgetLedgerCorruptionError(f"Budget ledger corrupted or unreadable: {exc}") from exc

    def _init_and_verify_db(self) -> None:
        try:
            with self._connect() as conn:
                check = conn.execute("PRAGMA quick_check").fetchone()
                if not check or check[0] != "ok":
                    raise BudgetLedgerCorruptionError(f"SQLite integrity check failed: {check}")
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS campaign_meta (
                        id INTEGER PRIMARY KEY CHECK (id = 1),
                        campaign_id TEXT NOT NULL,
                        campaign_cap_microusd INTEGER NOT NULL,
                        pilot_authorization_id TEXT NOT NULL,
                        pilot_cap_microusd INTEGER NOT NULL,
                        created_utc TEXT NOT NULL,
                        pricing_manifest_version TEXT NOT NULL
                    )
                    """
                )
                # Backward-compatible schema upgrade if an older v4.1 table exists
                cols = {r[1] for r in conn.execute("PRAGMA table_info(campaign_meta)").fetchall()}
                if "campaign_id" not in cols:
                    conn.execute(f"ALTER TABLE campaign_meta ADD COLUMN campaign_id TEXT NOT NULL DEFAULT '{DEFAULT_CAMPAIGN_ID}'")
                if "pilot_authorization_id" not in cols:
                    conn.execute(
                        f"ALTER TABLE campaign_meta ADD COLUMN pilot_authorization_id TEXT NOT NULL DEFAULT '{DEFAULT_PILOT_AUTH_ID}'"
                    )
                if "pilot_cap_microusd" not in cols:
                    conn.execute(
                        f"ALTER TABLE campaign_meta ADD COLUMN pilot_cap_microusd INTEGER NOT NULL DEFAULT {DEFAULT_PILOT_CAP_MICROUSD}"
                    )

                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS reservations (
                        reservation_id TEXT PRIMARY KEY,
                        attempt_id TEXT NOT NULL UNIQUE,
                        pilot_authorization_id TEXT NOT NULL DEFAULT '',
                        model TEXT NOT NULL,
                        endpoint TEXT NOT NULL,
                        retry_attempt INTEGER NOT NULL,
                        reserved_microusd INTEGER NOT NULL,
                        settled_microusd INTEGER,
                        input_tokens INTEGER DEFAULT 0,
                        cached_input_tokens INTEGER DEFAULT 0,
                        completion_tokens INTEGER DEFAULT 0,
                        reasoning_tokens INTEGER DEFAULT 0,
                        status TEXT NOT NULL,
                        http_status INTEGER,
                        request_id TEXT DEFAULT '',
                        note TEXT DEFAULT '',
                        created_utc TEXT NOT NULL,
                        updated_utc TEXT NOT NULL
                    )
                    """
                )
                rcols = {r[1] for r in conn.execute("PRAGMA table_info(reservations)").fetchall()}
                if "pilot_authorization_id" not in rcols:
                    conn.execute(
                        f"ALTER TABLE reservations ADD COLUMN pilot_authorization_id TEXT NOT NULL DEFAULT '{DEFAULT_PILOT_AUTH_ID}'"
                    )

                row = conn.execute(
                    "SELECT campaign_id, campaign_cap_microusd, pilot_authorization_id, pilot_cap_microusd "
                    "FROM campaign_meta WHERE id = 1"
                ).fetchone()
                if row is None:
                    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                    conn.execute(
                        """
                        INSERT INTO campaign_meta (
                            id, campaign_id, campaign_cap_microusd,
                            pilot_authorization_id, pilot_cap_microusd,
                            created_utc, pricing_manifest_version
                        ) VALUES (1, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            self.campaign_id,
                            self.requested_campaign_cap_microusd,
                            self.pilot_authorization_id,
                            self.requested_pilot_cap_microusd,
                            now,
                            PRICING_MANIFEST_VERSION,
                        ),
                    )
                    self.campaign_cap_microusd = self.requested_campaign_cap_microusd
                    self.pilot_cap_microusd = self.requested_pilot_cap_microusd
                    # Persist bound campaign identity sentinel
                    self.identity_path.write_text(
                        json.dumps(
                            {
                                "campaign_id": self.campaign_id,
                                "campaign_cap_microusd": self.campaign_cap_microusd,
                                "pilot_authorization_id": self.pilot_authorization_id,
                                "pilot_cap_microusd": self.pilot_cap_microusd,
                                "created_utc": now,
                            },
                            indent=2,
                        ),
                        encoding="utf-8",
                    )
                else:
                    stored_cid, stored_ccap, stored_pid, stored_pcap = (
                        str(row[0]),
                        int(row[1]),
                        str(row[2]),
                        int(row[3]),
                    )
                    if stored_ccap > DEFAULT_CAMPAIGN_CAP_MICROUSD or stored_ccap <= 0:
                        conn.execute("ROLLBACK")
                        raise BudgetLedgerCorruptionError(f"Tampered campaign_cap_microusd={stored_ccap}")
                    if stored_pcap > stored_ccap or stored_pcap <= 0:
                        conn.execute("ROLLBACK")
                        raise BudgetLedgerCorruptionError(f"Tampered pilot_cap_microusd={stored_pcap}")
                    if stored_cid != self.campaign_id:
                        conn.execute("ROLLBACK")
                        raise BudgetLedgerCorruptionError(
                            f"Campaign identity mismatch: ledger={stored_cid!r} != requested={self.campaign_id!r}"
                        )
                    if self.requested_campaign_cap_microusd > stored_ccap:
                        conn.execute("ROLLBACK")
                        raise BudgetLedgerCorruptionError(
                            f"Refusing to raise immutable campaign cap from {stored_ccap} to {self.requested_campaign_cap_microusd}"
                        )
                    if self.requested_pilot_cap_microusd > stored_pcap:
                        conn.execute("ROLLBACK")
                        raise BudgetLedgerCorruptionError(
                            f"Refusing to raise persistent pilot cap from {stored_pcap} to {self.requested_pilot_cap_microusd}"
                        )
                    if self.identity_path.exists():
                        ident = json.loads(self.identity_path.read_text(encoding="utf-8"))
                        if ident.get("campaign_id") != stored_cid:
                            conn.execute("ROLLBACK")
                            raise BudgetLedgerCorruptionError("campaign_identity.json mismatch with SQLite ledger")
                    elif self._allow_create:
                        # One-time migration from v4.1 SQLite ledger (already verified intact above)
                        self.identity_path.write_text(
                            json.dumps(
                                {
                                    "campaign_id": stored_cid,
                                    "campaign_cap_microusd": stored_ccap,
                                    "pilot_authorization_id": stored_pid,
                                    "pilot_cap_microusd": stored_pcap,
                                    "migrated_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                                },
                                indent=2,
                            ),
                            encoding="utf-8",
                        )
                    self.campaign_cap_microusd = min(stored_ccap, self.requested_campaign_cap_microusd)
                    self.pilot_cap_microusd = min(stored_pcap, self.requested_pilot_cap_microusd)
                    self.pilot_authorization_id = stored_pid
                conn.execute("COMMIT")
        except BudgetLedgerCorruptionError:
            raise
        except sqlite3.DatabaseError as exc:
            raise BudgetLedgerCorruptionError(f"Budget ledger initialization failed: {exc}") from exc

    def _totals_in_tx(self, conn: sqlite3.Connection) -> tuple[int, int]:
        row = conn.execute(
            """
            SELECT
                COALESCE(SUM(CASE WHEN status = 'SETTLED' THEN settled_microusd ELSE 0 END), 0),
                COALESCE(SUM(CASE WHEN status IN ('PENDING', 'PENDING_UNCERTAIN') THEN reserved_microusd ELSE 0 END), 0)
            FROM reservations
            """
        ).fetchone()
        return int(row[0]), int(row[1])

    def _pilot_totals_in_tx(self, conn: sqlite3.Connection) -> tuple[int, int]:
        row = conn.execute(
            """
            SELECT
                COALESCE(SUM(CASE WHEN status = 'SETTLED' THEN settled_microusd ELSE 0 END), 0),
                COALESCE(SUM(CASE WHEN status IN ('PENDING', 'PENDING_UNCERTAIN') THEN reserved_microusd ELSE 0 END), 0)
            FROM reservations
            WHERE pilot_authorization_id = ?
            """,
            (self.pilot_authorization_id,),
        ).fetchone()
        return int(row[0]), int(row[1])

    def reserve(
        self,
        *,
        model: str,
        endpoint: str,
        worst_case_microusd: int,
        retry_attempt: int = 0,
    ) -> tuple[str, str]:
        """Atomically reserve worst-case microdollars against BOTH campaign and pilot caps."""
        if worst_case_microusd <= 0:
            raise ValueError("worst_case_microusd must be positive")
        res_id = f"res_{uuid.uuid4().hex}"
        att_id = f"att_{uuid.uuid4().hex}"
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        try:
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                settled, pending = self._totals_in_tx(conn)
                if settled + pending + worst_case_microusd > self.campaign_cap_microusd:
                    conn.execute("ROLLBACK")
                    raise BudgetExceededError(
                        f"Permanent campaign cap (${self.campaign_cap_microusd / MICROUSD_PER_USD:.2f}) exceeded: "
                        f"settled=${settled / MICROUSD_PER_USD:.6f}, "
                        f"pending=${pending / MICROUSD_PER_USD:.6f}, "
                        f"requested=${worst_case_microusd / MICROUSD_PER_USD:.6f}."
                    )
                p_settled, p_pending = self._pilot_totals_in_tx(conn)
                if p_settled + p_pending + worst_case_microusd > self.pilot_cap_microusd:
                    conn.execute("ROLLBACK")
                    raise BudgetExceededError(
                        f"Persistent pilot cap (${self.pilot_cap_microusd / MICROUSD_PER_USD:.2f}) exceeded: "
                        f"pilot_settled=${p_settled / MICROUSD_PER_USD:.6f}, "
                        f"pilot_pending=${p_pending / MICROUSD_PER_USD:.6f}, "
                        f"requested=${worst_case_microusd / MICROUSD_PER_USD:.6f}."
                    )
                conn.execute(
                    """
                    INSERT INTO reservations (
                        reservation_id, attempt_id, pilot_authorization_id,
                        model, endpoint, retry_attempt,
                        reserved_microusd, status, created_utc, updated_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 'PENDING', ?, ?)
                    """,
                    (
                        res_id,
                        att_id,
                        self.pilot_authorization_id,
                        model,
                        endpoint,
                        retry_attempt,
                        worst_case_microusd,
                        now,
                        now,
                    ),
                )
                conn.execute("COMMIT")
            return res_id, att_id
        except (BudgetExceededError, BudgetLedgerCorruptionError):
            raise
        except sqlite3.DatabaseError as exc:
            raise BudgetLedgerCorruptionError(f"Atomic reservation failed: {exc}") from exc

    def settle(
        self,
        reservation_id: str,
        *,
        input_tokens: int,
        completion_tokens: int,
        cached_input_tokens: int = 0,
        reasoning_tokens: int = 0,
        http_status: int = 200,
        request_id: str = "",
        model: str,
    ) -> dict[str, Any]:
        """Immutable, idempotent settlement. Never silently overwrites prior cost evidence."""
        actual_micro = estimate_cost_microusd(
            model,
            input_tokens,
            completion_tokens,
            cached_input_tokens=cached_input_tokens,
            reasoning_tokens=reasoning_tokens,
        )
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                """
                SELECT model, status, reserved_microusd, settled_microusd,
                       input_tokens, cached_input_tokens, completion_tokens, reasoning_tokens,
                       http_status, request_id
                FROM reservations WHERE reservation_id = ?
                """,
                (reservation_id,),
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                raise BudgetSettlementError(f"Unknown reservation_id: {reservation_id!r}")

            r_model, r_status, r_reserved, r_settled, r_in, r_cached, r_comp, r_reason, r_http, r_reqid = row
            if r_model != model:
                conn.execute("ROLLBACK")
                raise BudgetSettlementError(
                    f"Model mismatch on settlement for {reservation_id}: reserved={r_model!r} != settled={model!r}"
                )
            if r_status == "SETTLED":
                # Idempotent only if every settled field matches identically
                if (
                    r_settled == actual_micro
                    and r_in == input_tokens
                    and r_cached == cached_input_tokens
                    and r_comp == completion_tokens
                    and r_reason == reasoning_tokens
                    and r_http == http_status
                ):
                    conn.execute("COMMIT")
                    return {
                        "reservation_id": reservation_id,
                        "model": model,
                        "input_tokens": input_tokens,
                        "cached_input_tokens": cached_input_tokens,
                        "completion_tokens": completion_tokens,
                        "reasoning_tokens": reasoning_tokens,
                        "settled_microusd": actual_micro,
                        "cost_usd": round(actual_micro / MICROUSD_PER_USD, 6),
                        "http_status": http_status,
                        "request_id": r_reqid,
                        "idempotent_replay": True,
                    }
                conn.execute("ROLLBACK")
                raise BudgetSettlementError(
                    f"Conflicting re-settlement rejected for already-settled reservation {reservation_id}: "
                    f"existing={r_settled} microusd vs new={actual_micro} microusd"
                )
            if r_status not in ("PENDING", "PENDING_UNCERTAIN"):
                conn.execute("ROLLBACK")
                raise BudgetSettlementError(f"Invalid reservation state transition from {r_status!r} to SETTLED")

            note = ""
            if actual_micro > int(r_reserved):
                note = f"actual_exceeded_reservation:{actual_micro}>{r_reserved}"

            conn.execute(
                """
                UPDATE reservations
                SET status = 'SETTLED',
                    settled_microusd = ?,
                    input_tokens = ?,
                    cached_input_tokens = ?,
                    completion_tokens = ?,
                    reasoning_tokens = ?,
                    http_status = ?,
                    request_id = ?,
                    note = CASE WHEN ? != '' THEN ? ELSE note END,
                    updated_utc = ?
                WHERE reservation_id = ?
                """,
                (
                    actual_micro,
                    input_tokens,
                    cached_input_tokens,
                    completion_tokens,
                    reasoning_tokens,
                    http_status,
                    request_id,
                    note,
                    note,
                    now,
                    reservation_id,
                ),
            )
            conn.execute("COMMIT")
        return {
            "reservation_id": reservation_id,
            "model": model,
            "input_tokens": input_tokens,
            "cached_input_tokens": cached_input_tokens,
            "completion_tokens": completion_tokens,
            "reasoning_tokens": reasoning_tokens,
            "settled_microusd": actual_micro,
            "cost_usd": round(actual_micro / MICROUSD_PER_USD, 6),
            "http_status": http_status,
            "request_id": request_id,
            "idempotent_replay": False,
        }

    def mark_uncertain(self, reservation_id: str, *, note: str, http_status: int | None = None) -> None:
        """Keep worst-case reservation locked as PENDING_UNCERTAIN (never auto-release on timeout/error!)."""
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT status FROM reservations WHERE reservation_id = ?", (reservation_id,)).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                raise BudgetSettlementError(f"Unknown reservation_id: {reservation_id!r}")
            if row[0] == "SETTLED":
                conn.execute("ROLLBACK")
                raise BudgetSettlementError(f"Cannot mark already-settled reservation {reservation_id} uncertain")
            conn.execute(
                """
                UPDATE reservations
                SET status = 'PENDING_UNCERTAIN',
                    http_status = COALESCE(?, http_status),
                    note = ?,
                    updated_utc = ?
                WHERE reservation_id = ?
                """,
                (http_status, note[:240], now, reservation_id),
            )
            conn.execute("COMMIT")

    def settle_zero_confirmed_client_reject(self, reservation_id: str, *, http_status: int, note: str) -> None:
        """Only release reservation to $0 when provider explicitly rejected pre-execution (e.g., HTTP 400/401/429)."""
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT status FROM reservations WHERE reservation_id = ?", (reservation_id,)).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                raise BudgetSettlementError(f"Unknown reservation_id: {reservation_id!r}")
            if row[0] == "SETTLED":
                conn.execute("ROLLBACK")
                raise BudgetSettlementError(f"Cannot overwrite already-settled reservation {reservation_id}")
            conn.execute(
                """
                UPDATE reservations
                SET status = 'SETTLED',
                    settled_microusd = 0,
                    http_status = ?,
                    note = ?,
                    updated_utc = ?
                WHERE reservation_id = ?
                """,
                (http_status, note[:240], now, reservation_id),
            )
            conn.execute("COMMIT")

    def status(self, paid_inference_enabled: bool = False) -> BudgetStatus:
        with self._connect() as conn:
            settled, pending = self._totals_in_tx(conn)
            p_settled, p_pending = self._pilot_totals_in_tx(conn)
            row = conn.execute(
                """
                SELECT
                    COUNT(*),
                    COALESCE(SUM(CASE WHEN status IN ('PENDING', 'PENDING_UNCERTAIN') THEN 1 ELSE 0 END), 0),
                    COALESCE(SUM(CASE WHEN retry_attempt > 0 THEN 1 ELSE 0 END), 0),
                    COALESCE(SUM(input_tokens), 0),
                    COALESCE(SUM(completion_tokens), 0),
                    COALESCE(SUM(reasoning_tokens), 0)
                FROM reservations
                """
            ).fetchone()
        committed = settled + pending
        p_committed = p_settled + p_pending
        rem_campaign = max(0, self.campaign_cap_microusd - committed)
        rem_pilot = max(0, self.pilot_cap_microusd - p_committed)
        rem_effective = min(rem_campaign, rem_pilot)
        return BudgetStatus(
            campaign_id=self.campaign_id,
            pilot_authorization_id=self.pilot_authorization_id,
            campaign_cap_usd=round(self.campaign_cap_microusd / MICROUSD_PER_USD, 6),
            campaign_cap_microusd=self.campaign_cap_microusd,
            pilot_cap_usd=round(self.pilot_cap_microusd / MICROUSD_PER_USD, 6),
            pilot_cap_microusd=self.pilot_cap_microusd,
            settled_microusd=settled,
            pending_reserved_microusd=pending,
            committed_microusd=committed,
            remaining_campaign_microusd=rem_campaign,
            remaining_pilot_microusd=rem_pilot,
            remaining_microusd=rem_effective,
            cumulative_spent_usd=round(committed / MICROUSD_PER_USD, 6),
            remaining_campaign_usd=round(rem_campaign / MICROUSD_PER_USD, 6),
            remaining_pilot_usd=round(rem_pilot / MICROUSD_PER_USD, 6),
            remaining_usd=round(rem_effective / MICROUSD_PER_USD, 6),
            total_requests=int(row[0]),
            pending_uncertain_count=int(row[1]),
            total_retries=int(row[2]),
            total_input_tokens=int(row[3]),
            total_output_tokens=int(row[4]),
            total_reasoning_tokens=int(row[5]),
            paid_inference_enabled=paid_inference_enabled,
            pricing_manifest_version=PRICING_MANIFEST_VERSION,
        )


class GovernedOpenAIResearchClient:
    """
    Governed OpenAI research client strictly bound to https://api.openai.com/v1 with:
      - Paid inference OFF by default (free /v1/models discovery allowed)
      - Dual persistent SQLite hard caps ($4.00 campaign / $2.00 pilot, no monthly resets)
      - Immutable settlement, exact reasoning-token accounting & fail-closed timeout reservations
    """

    def __init__(
        self,
        *,
        secret_file: Path | None = None,
        ledger_dir: Path | None = None,
        campaign_cap_usd: float = 4.00,
        pilot_cap_usd: float = 2.00,
        allow_paid_inference: bool = False,
        base_url: str = OFFICIAL_OPENAI_BASE_URL,
        transport: httpx.BaseTransport | None = None,
        production_mode: bool = False,
        allow_create: bool = True,
    ) -> None:
        normalized_url = base_url.rstrip("/")
        if transport is None and normalized_url != OFFICIAL_OPENAI_BASE_URL:
            raise ValueError(
                f"Production OpenAI client is restricted to {OFFICIAL_OPENAI_BASE_URL}; got {normalized_url!r}"
            )
        self.secret_file = secret_file
        self.ledger = TransactionalBudgetLedger(
            ledger_dir=ledger_dir,
            campaign_cap_usd=campaign_cap_usd,
            pilot_cap_usd=pilot_cap_usd,
            production_mode=production_mode,
            allow_create=allow_create,
        )
        self.allow_paid_inference = bool(allow_paid_inference)
        self.base_url = normalized_url
        self._transport = transport

    def disable_paid_inference(self) -> None:
        """Explicitly disable paid inference (e.g., at the end of a pilot run)."""
        self.allow_paid_inference = False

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
            "gpt_candidates": [
                m for m in model_ids if any(k in m for k in ("gpt-5", "gpt-4.1", "gpt-4o", "o3", "o4"))
            ],
            "paid_inference_enabled": self._is_paid_authorized(),
            "budget": self.ledger.status(self._is_paid_authorized()).__dict__,
        }

    def chat_completion(
        self,
        *,
        model: str,
        messages: list[dict[str, str]],
        max_completion_tokens: int = 256,
        temperature: float | None = None,
        max_retries: int = 1,
        timeout_s: float = 60.0,
    ) -> dict[str, Any]:
        """Paid inference — strictly disabled until explicit owner authorization."""
        if not self._is_paid_authorized():
            raise PaidInferenceDisabledError(
                "Paid OpenAI inference is disabled. Require both allow_paid_inference=True "
                "and CAP_PAID_INFERENCE_AUTHORIZED=1 after explicit owner authorization."
            )

        # Fail closed on unknown model pricing before reserving or calling
        pricing_for_model(model)

        est_in_tokens = conservative_input_tokens_upper_bound(messages)
        worst_case_micro = estimate_cost_microusd(model, est_in_tokens, max_completion_tokens)
        api_key = load_openai_api_key(self.secret_file)
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "max_completion_tokens": max_completion_tokens,
        }
        if temperature is not None and MODEL_SUPPORTS_TEMPERATURE.get(model, False):
            payload["temperature"] = temperature

        last_err: Exception | None = None
        for attempt in range(max_retries + 1):
            res_id, _att_id = self.ledger.reserve(
                model=model,
                endpoint="/v1/chat/completions",
                worst_case_microusd=worst_case_micro,
                retry_attempt=attempt,
            )
            t0 = time.perf_counter()
            try:
                with httpx.Client(timeout=timeout_s, transport=self._transport) as client:
                    resp = client.post(f"{self.base_url}/chat/completions", headers=headers, json=payload)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                self.ledger.mark_uncertain(res_id, note=f"transport_or_timeout:{type(exc).__name__}")
                last_err = exc
                continue

            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            req_id = resp.headers.get("x-request-id", "")

            if resp.status_code == 200:
                try:
                    body = resp.json()
                    usage = body.get("usage")
                    if not isinstance(usage, dict) or "prompt_tokens" not in usage or "completion_tokens" not in usage:
                        self.ledger.mark_uncertain(res_id, note="missing_usage_in_200_response", http_status=200)
                        raise RuntimeError("Missing usage metadata in HTTP 200 response; reservation kept pending.")
                    in_tok = int(usage["prompt_tokens"])
                    comp_tok = int(usage["completion_tokens"])
                    cached_tok = int((usage.get("prompt_tokens_details") or {}).get("cached_tokens", 0))
                    reason_tok = int((usage.get("completion_tokens_details") or {}).get("reasoning_tokens", 0))
                    content = body["choices"][0]["message"]["content"]
                    returned_model = str(body.get("model") or model)
                except Exception as exc:
                    if not isinstance(exc, RuntimeError):
                        self.ledger.mark_uncertain(res_id, note=f"malformed_200_body:{type(exc).__name__}", http_status=200)
                    raise

                rec = self.ledger.settle(
                    res_id,
                    model=model,
                    input_tokens=in_tok,
                    cached_input_tokens=cached_tok,
                    completion_tokens=comp_tok,
                    reasoning_tokens=reason_tok,
                    http_status=200,
                    request_id=req_id,
                )
                return {
                    "content": content,
                    "returned_model": returned_model,
                    "latency_ms": elapsed_ms,
                    "usage_record": rec,
                    "budget": self.ledger.status(self._is_paid_authorized()).__dict__,
                }

            if resp.status_code in (400, 401, 403, 404, 422, 429):
                self.ledger.settle_zero_confirmed_client_reject(
                    res_id, http_status=resp.status_code, note=f"http_{resp.status_code}_rejected"
                )
            else:
                self.ledger.mark_uncertain(res_id, note=f"http_{resp.status_code}_ambiguous", http_status=resp.status_code)
            last_err = RuntimeError(f"OpenAI HTTP {resp.status_code} on attempt {attempt}")

        raise last_err or RuntimeError("OpenAI request failed")
