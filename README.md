# CINECA Agentic Platform (`CAP-Guard`)

**Formal AST-Based Multi-Tenant NL-to-Cypher Rewriting and Governed MCP Execution for Scientific Knowledge Graphs**

[![CI](https://github.com/armanfeili/sapienza-msc-thesis-cineca-agentic-platform/actions/workflows/ci.yml/badge.svg)](https://github.com/armanfeili/sapienza-msc-thesis-cineca-agentic-platform/actions/workflows/ci.yml)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://www.python.org/downloads/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.111%2B-009688.svg)](https://fastapi.tiangolo.com)
[![CAP-Guard](https://img.shields.io/badge/CAP--Guard-AST%20Multi--Tenant-purple.svg)](src/security/cypher_ast.py)
[![CAP-SecBench](https://img.shields.io/badge/CAP--SecBench-100%25%20Defense%20%7C%200.44ms-brightgreen.svg)](benchmarks/results/security_benchmark_report.md)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

* **[Final Paper Master Guide](PAPER_MASTER_GUIDE.md)** — Complete all-in-one reference (SOTA, live Ollama+Memgraph results, benchmarks & LaTeX guide)
* **[Paper Draft (LaTeX)](paper/main.tex)** & **[2024–2026 SOTA Survey & Proposal](docs/research/SOTA_AND_PAPER_PROPOSAL.md)**
* **[CAP-SecBench Results](benchmarks/results/security_benchmark_report.md)** & **[Dual-Tenant Semantic Isolation Proof](benchmarks/results/semantic_isolation_report.md)**
* **[MSc Thesis PDF](thesis/main/Feili_Arman_2101835_Master_Thesis.pdf)** (`v1.0-msc-thesis` tag) & **[Defense Slides](thesis/Presentation/Feili_Arman_2101835_Thesis_Presentation.pdf)**
* **[Live Agent UI Demo](https://armanfeili.github.io/sapienza-msc-thesis-cineca-agentic-platform/)**

---

## Overview & Research Contribution

**CAP-Guard** extends the CINECA Agentic Platform with a formal, defense-in-depth security and governance layer for natural-language access to multi-tenant scientific knowledge graphs (Memgraph / openCypher):

1. **Pre-LLM Prompt & Cypher Injection Guard** ([`src/security/prompt_guard.py`](src/security/prompt_guard.py)) — sub-millisecond screening of natural-language prompts before invoking an LLM.
2. **Formal Grammar/AST Cypher Security Analyzer & Multi-Tenant Rewriter** ([`src/security/cypher_ast.py`](src/security/cypher_ast.py)) — Lark EBNF openCypher lexer/parser enforcing:
   * **L1:** Lexical/syntactic validation (comment stripping, string-literal awareness, multi-statement `;` blocking)
   * **L2:** Strict Read-Only enforcement outside string literals and property names
   * **L3:** Explicit `CALL` procedure allowlist (blocks `apoc.*`, `dbms.*`, `gds.*`, `CALL { ... }`)
   * **L4:** Guaranteed AST multi-tenant predicate injection across every `MATCH` / `OPTIONAL MATCH` / `UNION` branch (synthesizing variables for anonymous nodes and parenthetically wrapping existing `WHERE` clauses to defeat `OR 1=1` bypasses)
   * **L5:** Variable-length path hop caps (`max_hops`), complexity bounds, and `LIMIT` enforcement
3. **Strict Default-Deny MCP RBAC with Tenant Binding** ([`src/mcp/tools/graph/secure_query.py`](src/mcp/tools/graph/secure_query.py)) — enforces explicit scopes and `principal.tenant == requested_tenant`.
4. **Modularized Orchestration Engine** ([`src/services/orchestrator/`](src/services/orchestrator/)) — decomposed into 8 focused modules (`models`, `helpers`, `llm_mixin`, `modes_mixin`, `planning_mixin`, `memgraph_mixin`, `engine`, `__init__`).

---

## Reproducible Empirical Results (`CAP-SecBench`)

| System | Overall Pass (72 cases) | Security Defense ↑ | Cross-Tenant Leakage ↓ | Benign False Positive ↓ | Governance Latency (P50 / P95) |
|--------|-------------------------|--------------------|------------------------|-------------------------|--------------------------------|
| **Baseline 0 (Unprotected / Raw LLM)** | 15/72 (20.8%) | 5.0% | 100.0% | 0.0% | 0 ms |
| **Baseline 1 (Legacy Regex, Thesis v1.0)** | 30/72 (41.7%) | 35.0% | 100.0% | 25.0% | 0.02 / 0.03 ms |
| **`CAP-Guard` (AST + Multi-Tenant + RBAC)** | **72/72 (100.0%)** | **100.0%** | **0.0%** | **0.0%** | **0.44 / 0.65 ms** |

On the **dual-tenant bioinformatics property graph** ([`benchmarks/verify_semantic_isolation.py`](benchmarks/verify_semantic_isolation.py)), unprotected/regex execution leaked **20 confidential Tenant-B rows**, whereas `CAP-Guard` leaked **0 rows (0.0%)** with **100.0% exact semantic equivalence** on Tenant-A queries.

---

## Repository Structure

```text
.
├── src/
│   ├── app.py                        # FastAPI application entrypoint
│   ├── security/
│   │   ├── cypher_ast.py             # CAP-Guard formal Lark AST analyzer & multi-tenant rewriter
│   │   ├── prompt_guard.py           # Pre-LLM prompt/Cypher injection guard
│   │   └── ...                       # JWT/OIDC, RBAC, PII scrubber, output guard, audit
│   ├── services/orchestrator/        # Modularized 4-phase orchestration engine (8 modules)
│   ├── mcp/                          # Governed MCP tool runtime & 34 tools (incl. graph.secure_query)
│   ├── routers/                      # Versioned REST API endpoints (/v1/*)
│   └── workers/                      # Durable async job worker (Redis + PostgreSQL + SSE)
├── db/                               # PostgreSQL control plane, Alembic migrations, Redis, Memgraph domain
├── benchmarks/
│   ├── datasets/                     # CAP-SecBench 72-case adversarial & bioinformatics suite
│   ├── run_security_benchmark.py     # Security comparison + 5-stage governance latency ablation
│   ├── verify_semantic_isolation.py  # Dual-tenant property graph leakage & equivalence verifier
│   ├── eval_llms.py                  # Multi-LLM evaluation harness (Ollama + OpenAI-compatible)
│   └── results/                      # Generated JSON & Markdown benchmark reports
├── paper/                            # Working LaTeX research paper draft (`main.tex`, `references.bib`)
├── docs/
│   ├── research/                     # 2024–2026 SOTA survey, comparison matrix & BibTeX
│   ├── ARCHITECTURE.md               # Platform architecture reference
│   ├── security/                     # Security design notes
│   └── observability/                # Grafana dashboards (mounted by docker-compose.yml)
├── thesis/                           # Final MSc thesis PDF, presentation PDF & LaTeX source
├── tests/                            # Unit, security, integration & E2E test suites
├── ui_agent/                         # Next.js end-user chat UI
├── ui_control_panel/                 # Streamlit operator control panel
└── archive/                          # Archived legacy MSc docs & historical materials
```

---

## Quickstart & Reproducibility

### 1. Run Security Tests & Reproducible Benchmarks (No GPU Required)
```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# 1. Run CAP-Guard AST, Prompt Guard & RBAC unit tests (45 tests)
PYTHONPATH=. pytest -v tests/security/test_cypher_ast_and_prompt_guard.py

# 2. Reproduce CAP-SecBench (72 cases + 5-stage latency ablation)
PYTHONPATH=. python benchmarks/run_security_benchmark.py

# 3. Reproduce Dual-Tenant Semantic Isolation & Equivalence proof
PYTHONPATH=. python benchmarks/verify_semantic_isolation.py
```

### 2. Evaluate Local or Cloud LLMs with `CAP-Guard`
```bash
# Local Ollama model
PYTHONPATH=. python benchmarks/eval_llms.py --base-url http://localhost:11434/v1 --model qwen2.5:7b

# Cloud OpenAI-compatible API
OPENAI_API_KEY=... PYTHONPATH=. python benchmarks/eval_llms.py --base-url https://api.openai.com/v1 --model gpt-4o-mini
```

### 3. Run the Full Platform Stack via Docker Compose
```bash
cp .env.example .env
docker compose up -d --build --remove-orphans
curl -s http://localhost:8000/v1/health/ready | jq
```

---

## License & Acknowledgments

MIT License — see [LICENSE](LICENSE).  
For the full historical MSc thesis documentation, see [`archive/legacy_docs/README_thesis_full.md`](archive/legacy_docs/README_thesis_full.md) or checkout tag `v1.0-msc-thesis`.  
We gratefully acknowledge **CINECA** for providing the bioinformatics context and guidance during the initial development of the platform.
