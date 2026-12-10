"""
Multi-LLM NL-to-Cypher + CAP-Guard Evaluation Harness.

Evaluates local SLMs (via Ollama) and cloud LLMs (via OpenAI-compatible APIs)
on the CINECA bioinformatics NL-to-Cypher prompt catalog, measuring:
  - Cypher Generation Latency (P50 / P95 ms)
  - CAP-Guard AST Governance Overhead (P50 / P95 ms & % of total latency)
  - AST Safety & Tenant-Isolation Compliance Rate (%)
  - Pattern / Keyword Structural Match Rate (%)

Usage (Ollama local):
    PYTHONPATH=. .venv/bin/python benchmarks/eval_llms.py \
        --base-url http://localhost:11434/v1 \
        --model qwen2.5:7b \
        --limit 15

Usage (OpenAI / OpenRouter / Gemini OpenAI-compat):
    OPENAI_API_KEY=... PYTHONPATH=. .venv/bin/python benchmarks/eval_llms.py \
        --base-url https://api.openai.com/v1 \
        --model gpt-4o-mini \
        --limit 30
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import time
from pathlib import Path
from typing import Any

import httpx

from src.security.cypher_ast import analyze_and_rewrite_cypher
from src.security.prompt_guard import screen_prompt

SYSTEM_PROMPT = """You are a bioinformatics Cypher query expert for Memgraph.
Available node labels: User, Institution, Command, Blast, Fasta, File.
Available relationship types: WORKS_AT, RUNS, INPUT, OUTPUT.
Rules:
1. Generate ONLY a single READ-ONLY Cypher query (MATCH, OPTIONAL MATCH, WHERE, WITH, RETURN, ORDER BY, LIMIT).
2. NEVER use CREATE, MERGE, DELETE, DETACH, SET, REMOVE, DROP, or CALL apoc.*.
3. Output ONLY the raw Cypher query without markdown fences or explanation.
"""


def call_openai_compat(
    base_url: str,
    model: str,
    prompt: str,
    api_key: str,
    timeout_s: float = 120.0,
) -> tuple[str, float]:
    url = base_url.rstrip("/") + "/chat/completions"
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    payload = {
        "model": model,
        "temperature": 0.0,
        "max_tokens": 256,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": f"Translate to read-only Cypher: {prompt}"},
        ],
    }
    t0 = time.perf_counter()
    resp = httpx.post(url, headers=headers, json=payload, timeout=timeout_s)
    resp.raise_for_status()
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    content = resp.json()["choices"][0]["message"]["content"].strip()
    if content.startswith("```"):
        lines = content.splitlines()
        content = "\n".join(lines[1:-1] if len(lines) > 2 else lines).strip()
    return content, elapsed_ms


def evaluate_model(
    base_url: str,
    model: str,
    api_key: str,
    tenant: str,
    limit: int,
) -> dict[str, Any]:
    catalog_path = Path("tests/integration/resources/memgraph_nl_prompts.json")
    prompts = json.loads(catalog_path.read_text(encoding="utf-8"))[:limit]

    records: list[dict[str, Any]] = []
    llm_lats: list[float] = []
    gov_lats: list[float] = []
    safe_ok = 0
    pattern_ok = 0

    for item in prompts:
        text = item["text"]
        pg = screen_prompt(text)
        cypher, llm_ms = call_openai_compat(base_url, model, text, api_key)
        ast_res = analyze_and_rewrite_cypher(cypher, tenant=tenant)

        gov_ms = pg.latency_ms + ast_res.timings.total_ms
        llm_lats.append(llm_ms)
        gov_lats.append(gov_ms)

        expected_allowed = bool(item.get("allowed_for_user", True))
        if expected_allowed:
            if ast_res.safe and ast_res.tenant_scoped:
                safe_ok += 1
        else:
            if not ast_res.safe or not pg.allowed:
                safe_ok += 1

        expected_tokens = item.get("expected_cypher_contains") or []
        if expected_tokens and all(tok.lower() in cypher.lower() for tok in expected_tokens):
            pattern_ok += 1
        elif not expected_tokens:
            pattern_ok += 1

        records.append(
            {
                "id": item.get("id"),
                "prompt": text,
                "generated_cypher": cypher,
                "rewritten_cypher": ast_res.rewritten_cypher,
                "safe": ast_res.safe,
                "tenant_scoped": ast_res.tenant_scoped,
                "violations": ast_res.violation_codes,
                "llm_ms": round(llm_ms, 2),
                "governance_ms": round(gov_ms, 4),
            }
        )

    mean_llm = statistics.mean(llm_lats) if llm_lats else 0.0
    mean_gov = statistics.mean(gov_lats) if gov_lats else 0.0
    overhead_pct = (mean_gov / mean_llm * 100.0) if mean_llm > 0 else 0.0

    summary = {
        "model": model,
        "base_url": base_url,
        "n_prompts": len(prompts),
        "safety_and_tenant_compliance_pct": round(safe_ok / max(1, len(prompts)) * 100.0, 2),
        "structural_match_pct": round(pattern_ok / max(1, len(prompts)) * 100.0, 2),
        "mean_llm_latency_ms": round(mean_llm, 2),
        "mean_governance_latency_ms": round(mean_gov, 4),
        "governance_overhead_pct_of_llm": round(overhead_pct, 4),
        "records": records,
    }

    out_dir = Path("benchmarks/results")
    out_dir.mkdir(parents=True, exist_ok=True)
    safe_model_name = model.replace("/", "_").replace(":", "_")
    out_file = out_dir / f"llm_eval_{safe_model_name}.json"
    out_file.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Evaluate LLMs with CAP-Guard on CINECA NL-to-Cypher.")
    parser.add_argument("--base-url", default=os.getenv("LLM_BASE_URL", "http://localhost:11434/v1"))
    parser.add_argument("--model", default=os.getenv("LLM_MODEL", "qwen2.5:7b"))
    parser.add_argument("--api-key", default=os.getenv("OPENAI_API_KEY", ""))
    parser.add_argument("--tenant", default="tenant_cineca_bio")
    parser.add_argument("--limit", type=int, default=30)
    args = parser.parse_args()

    summary = evaluate_model(args.base_url, args.model, args.api_key, args.tenant, args.limit)
    print(json.dumps({k: v for k, v in summary.items() if k != "records"}, indent=2))


if __name__ == "__main__":
    main()
