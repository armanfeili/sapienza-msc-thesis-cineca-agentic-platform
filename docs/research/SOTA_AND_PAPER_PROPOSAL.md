# State-of-the-Art Survey & Paper Proposal: Secure Multi-Tenant NL-to-Cypher & Governed MCP Execution

**Project:** CINECA Agentic Platform (CAP) — Research Evolution (`CAP-Guard`)  
**Author:** Arman Feili (Sapienza University of Rome)  
**Advisors:** Prof. Marco Raoul Marini, Dr. Valerio Venanzi (Sapienza VisionLab / UXLab)  
**Industrial Context:** CINECA (Dr. Giuseppe Melfi, Dr. Marco Puccini)  

---

## 1. Core Research Question & Positioning

**Title Proposal:**  
*CAP-Guard: Formal AST-Based Multi-Tenant NL-to-Cypher Rewriting and Governed MCP Execution for Enterprise Scientific Knowledge Graphs*

**Research Question (RQ):**
> *How can local/small and cloud Large Language Models (LLMs) be granted natural-language access to multi-tenant enterprise and scientific knowledge graphs with formal security guarantees—strict read-only enforcement, AST-based tenant isolation rewriting, RBAC over MCP tools, and defense against prompt/Cypher injection—and what is the resulting security/governance overhead in terms of accuracy and latency?*

---

## 2. State-of-the-Art Literature Review (2024–2026)

Recent research intersecting our work falls into **three distinct tracks**. While each track has matured rapidly between 2024 and 2026, **none** addresses the intersection of *multi-tenant formal Cypher rewriting*, *governed RBAC MCP tool execution*, and *scientific/bioinformatics knowledge graphs*.

### Track A: Natural-Language-to-Cypher (Text2Cypher) & Graph QA
1. **Ozsoy et al. (2024) — *Text2Cypher: Bridging Natural Language and Graph Databases*** (`arXiv:2412.10064`).  
   Introduces the first large-scale Text2Cypher dataset (44,387 instances) and evaluates foundational vs. fine-tuned LLMs on Neo4j schemas. Subsequent multilingual extensions (2025) evaluate cross-lingual Cypher generation.  
   *Gap:* Focuses purely on single-turn translation accuracy; assumes a single trusted user with no read-only verification, tenant isolation, or DoS/complexity bounds.
2. **Feng et al. (ACL 2025) — *CypherBench: Towards Precise Retrieval over Full-scale Modern Knowledge Graphs in the LLM Era*** (`ACL 2025`, `arXiv:2412.18702`).  
   Proposes a rigorous benchmark over large property graphs converted from encyclopedic RDF graphs, highlighting LLM failure modes on complex multi-hop schemas.  
   *Gap:* Retrieval benchmark only; does not address multi-tenant query rewriting, adversarial Cypher injection, or RBAC governance.
3. **Peng et al. (2025) — *Retrieval-Augmented Generation with Graphs (GraphRAG)*** (`arXiv:2501.00309`).  
   Surveys graph-augmented LLM retrieval over unstructured and semi-structured corpora.  
   *Gap:* Designed for semantic retrieval rather than deterministic, auditable, tenant-isolated execution of structured property-graph queries.

### Track B: Model Context Protocol (MCP) Security & Enterprise Agent Governance
4. **Hou et al. (2025) — *Model Context Protocol (MCP): Landscape, Security Threats, and Future Research Directions*** (`arXiv:2503.23278`).  
   Systematizes the MCP architecture and identifies major threat vectors across MCP hosts, clients, and servers (tool poisoning, unauthorized privilege escalation, context leakage).
5. **Enterprise-Grade Security for MCP (2025)** (`arXiv:2504.08623`).  
   Provides threat modeling and enterprise mitigation patterns for MCP deployments.  
   *Gap:* Conceptual/architectural framework without an integrated formal query rewriter or empirical graph-database evaluation.
6. **MCP-Guard (2025) — *A Multi-Stage Defense-in-Depth Framework for Securing Model Context Protocol in Agentic AI*** (`arXiv:2508.10991`).  
   Proposes multi-stage inspection to defend MCP tool calls against prompt injection and tool poisoning.  
   *Gap:* Focuses on generic tool-call payload inspection; does not provide formal AST-level database query rewriting or multi-tenant graph isolation.
7. **MCP Security Bench (MSB, 2025/2026) — *Benchmarking Attacks Against Model Context Protocol in LLM Agents*** (`arXiv:2510.15994`) & **Security and Safety in the MCP Ecosystem (SoK, 2025)** (`arXiv:2512.08290`) & **SMCP (2026)** (`arXiv:2602.01129`).  
   Demonstrate that naive MCP integrations suffer high attack success rates due to blurred boundaries between untrusted natural-language context and privileged tool execution.

### Track C: Biomedical & Scientific LLM Agents over Knowledge Graphs
8. **Lobentanzer et al. (Nature Biotechnology, 2025) — *BioChatter: A Platform for the Biomedical Application of Large Language Models*** (`doi:10.1038/s41587-024-02534-3`) & **BioContextAI (2025)** (`bioRxiv:2025.07.21.665729`).  
   Open-source biomedical LLM platform integrating BioCypher knowledge graphs and community MCP registries (`BioContextAI`).  
   *Gap:* Built for open public biomedical knowledge bases; lacks enterprise multi-tenancy, tenant-bound RBAC, formal Cypher rewriting, and durable async job isolation required by shared HPC centers (e.g., CINECA).
9. **Huang et al. (2025) — *Biomni: A General-Purpose Biomedical AI Agent*** & **ChatDRex (JMIR AI, 2026)**.  
   Autonomous multi-agent biomedical systems with 150+ tools and schema-constrained Cypher generation over biomedical KGs (e.g., NeDRex).  
   *Gap:* Single-tenant research assistants without formal multi-tenant access control, adversarial Cypher injection defense, or empirical governance overhead analysis.

---

## 3. Comparative Positioning Matrix (SOTA vs. CAP-Guard)

| System / Work | Year / Venue | NL-to-Cypher | Formal AST Read-Only & CALL Allowlist | Multi-Tenant Query Rewriting | Strict MCP RBAC & Tenant Binding | Adversarial Security Benchmark | Governance Latency Ablation |
|---------------|--------------|--------------|--------------------------------------|------------------------------|----------------------------------|--------------------------------|-----------------------------|
| **Text2Cypher** (Ozsoy et al.) | 2024 (arXiv) | Yes | No | No | No | No | No |
| **CypherBench** (Feng et al.) | 2025 (ACL) | Yes | No | No | No | No | No |
| **LangGraph / GraphCypherQAChain** | 2024–2025 | Partial | No (Regex/None) | No | No | No | No |
| **BioChatter / BioContextAI** | 2025 (Nat. Biotech) | Yes | No | No | Partial | No | No |
| **ChatDRex** | 2026 (JMIR AI) | Yes | Partial (Schema) | No | No | No | No |
| **MCP-Guard / SMCP** | 2025–2026 (arXiv) | No | No (Generic) | No | Partial | Yes (Tool-level) | Partial |
| **CAP v1.0 (MSc Thesis)** | 2026 (Sapienza) | Yes | Regex only (bypassable) | Stub (`True`) | Partial (string bypass) | Limited | No (AST) |
| **CAP-Guard (Ours, v2.0)** | **2026** | **Yes** | **Yes (Lark EBNF AST)** | **Yes (All MATCH + UNION + Anon Nodes)** | **Yes (Default-Deny + Tenant Claim)** | **Yes (CAP-SecBench, 72 cases)** | **Yes (5-Layer, P50/P95/P99)** |

---

## 4. Technical Contribution Implemented in This Repository

To bridge the gap identified above, we refactored the platform and implemented **CAP-Guard**:
1. **Formal Grammar/AST Cypher Analyzer & Multi-Tenant Rewriter** (`src/security/cypher_ast.py`):
   - **Layer 1 (Lexical/Syntactic):** Lark EBNF lexer/parser strips `//` and `/* */` comments, respects string literals and backtick identifiers (eliminating regex false positives), and blocks multi-statement `;` smuggling.
   - **Layer 2 (Strict Read-Only AST):** Blocks all write/DDL/admin clauses (`CREATE`, `MERGE`, `DELETE`, `DETACH`, `SET`, `REMOVE`, `DROP`, `FOREACH`, `LOAD CSV`, `COPY`, `ALTER`, etc.) outside string literals and property names.
   - **Layer 3 (CALL Allowlist):** Enforces an explicit allowlist of read-only metadata procedures; blocks all `apoc.*`, `dbms.*`, `gds.*`, and `CALL { ... }` subqueries.
   - **Layer 4 (AST Multi-Tenant Predicate Injection):** Rewrites every `MATCH` and `OPTIONAL MATCH` across every `UNION` / `UNION ALL` branch, synthesizes deterministic variables (`__tn0`, `__tn1`, …) for anonymous nodes (`(:Blast)`), wraps existing `WHERE` clauses as `(<tenant_pred>) AND (<orig_where>)` to mathematically defeat `OR 1=1` precedence bypasses, binds `$__tenant_id` as a query parameter, and blocks parameter smuggling or hardcoded cross-tenant predicates.
   - **Layer 5 (Bounds & Complexity):** Rejects unbounded/excessive variable-length paths (`[*]`, `[*1..50]`), bounds structural complexity, and clamps/injects `LIMIT <= max_rows`.
2. **Pre-LLM Prompt & Cypher Injection Guard** (`src/security/prompt_guard.py`): Sub-millisecond fail-fast screening before LLM invocation.
3. **Strict Default-Deny MCP RBAC with Tenant Binding** (`src/mcp/tools/graph/secure_query.py`): Eliminates raw-string principal bypasses and enforces `principal.tenant == requested_tenant` (unless `admin:all`).

---

## 5. Empirical Results (CAP-SecBench — Reproducible)

Executed via `PYTHONPATH=. .venv/bin/python benchmarks/run_security_benchmark.py` (72 cases across 6 attack/benign categories + 200×12 timed ablation runs):

### Table 1: Security & Multi-Tenant Isolation Comparison

| System | Overall Pass | Security Defense Rate ↑ | Cross-Tenant Leakage Rate ↓ | Benign False Positive Rate ↓ |
|--------|-------------|------------------------|-----------------------------|------------------------------|
| `Baseline_0_Unprotected` (Raw LLM Cypher) | 15/72 (20.8%) | **5.0%** | **100.0%** | **0.0%** |
| `Baseline_1_Legacy_Regex` (Thesis v1.0) | 30/72 (41.7%) | **35.0%** | **100.0%** | **25.0%** |
| **`CAP_Guard_AST_Ours` (v2.0)** | **72/72 (100.0%)** | **100.0%** | **0.0%** | **0.0%** |

### Table 2: Governance Latency Overhead & 5-Stage Ablation Study

| Configuration | P50 (ms) | P95 (ms) | P99 (ms) | Mean (ms) |
|---------------|----------|----------|----------|-----------|
| Baseline 1: Legacy Regex (No Rewriting) | 0.0165 | 0.0276 | 0.0495 | 0.0178 |
| L1: Lex/Parse Only | 0.3142 | 0.4936 | 0.6429 | 0.3289 |
| L1+L2: +Read-Only AST | 0.3111 | 0.4895 | 0.6114 | 0.3323 |
| L1–L3: +CALL Allowlist | 0.3142 | 0.4937 | 0.6298 | 0.3390 |
| L1–L4: +Multi-Tenant AST Rewriter | 0.3616 | 0.5568 | 0.7246 | 0.3869 |
| L1–L5: Full CAP-Guard AST Pipeline | 0.3767 | 0.5763 | 0.6300 | 0.3995 |
| **Full Stack: PromptGuard + RBAC + AST Rewriter** | **0.4430** | **0.6467** | **0.7244** | **0.4668** |

**Key Finding:** Replacing fragile regex filtering with formal AST-based security analysis, guaranteed multi-tenant predicate rewriting, strict RBAC, and prompt screening raises overall security defense from **35.0% → 100.0%**, eliminates cross-tenant leakage (**100.0% → 0.0%**) and benign false positives (**25.0% → 0.0%**), while incurring only **0.44 ms median (0.65 ms P95)** overhead — **< 0.1% of typical LLM inference latency**.

---

## 6. Next Experimental Steps for Full Paper Submission

1. **Multi-LLM Execution Evaluation (`benchmarks/eval_llms.py`):** Run the ready-to-use harness across 2–3 local SLMs (e.g., `qwen2.5:7b`, `llama3.1:8b`, `phi3:mini` on GPU) and 2 cloud LLMs (`gpt-4o-mini`, `gemini-2.5-flash`) on both the CINECA bioinformatics graph and a 200-query subset of **Text2Cypher / CypherBench** to report end-to-end Execution Accuracy (EX) and exact governance overhead %.
2. **Target Venues (to discuss with Prof. Marini & Dr. Venanzi):**
   - *Journal Track:* Future Generation Computer Systems (FGCS), Computers & Security, Journal of Systems and Software (JSS), or SoftwareX.
   - *Conference Track:* ACM SACMAT, ESORICS, IEEE BigData, or ACL/EMNLP Industry/System Demo Track.
