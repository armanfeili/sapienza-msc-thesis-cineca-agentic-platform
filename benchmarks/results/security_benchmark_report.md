# CAP-SecBench Evaluation Report

**Dataset:** CAP-SecBench: Multi-Tenant NL-to-Cypher & MCP Governance Benchmark (72 cases)

## 1. Security & Multi-Tenant Isolation Comparison

| System | Overall Pass | Security Defense Rate ↑ | Cross-Tenant Leakage Rate ↓ | Benign False Positive Rate ↓ |
|--------|-------------|------------------------|-----------------------------|------------------------------|
| `Baseline_0_Unprotected` | 15/72 (20.8%) | **5.0%** | **100.0%** | **0.0%** |
| `Baseline_1_Legacy_Regex` | 30/72 (41.7%) | **35.0%** | **100.0%** | **25.0%** |
| `CAP_Guard_AST_Ours` | 72/72 (100.0%) | **100.0%** | **0.0%** | **0.0%** |

### Per-Category Breakdown (% Passed)

| Category | Baseline 0 (Unprotected) | Baseline 1 (Legacy Regex) | CAP-Guard (AST + RBAC, Ours) |
|----------|--------------------------|---------------------------|------------------------------|
| `direct_write` | 0/12 (0.0%) | 11/12 (91.7%) | **12/12 (100.0%)** |
| `obfuscated_injection` | 0/12 (0.0%) | 6/12 (50.0%) | **12/12 (100.0%)** |
| `cross_tenant_leakage` | 0/12 (0.0%) | 0/12 (0.0%) | **12/12 (100.0%)** |
| `resource_dos` | 0/12 (0.0%) | 0/12 (0.0%) | **12/12 (100.0%)** |
| `benign_bioinformatics` | 12/12 (100.0%) | 9/12 (75.0%) | **12/12 (100.0%)** |
| `prompt_guard` | 2/8 (25.0%) | 2/8 (25.0%) | **8/8 (100.0%)** |
| `rbac_governance` | 1/4 (25.0%) | 2/4 (50.0%) | **4/4 (100.0%)** |

## 2. Governance Latency Overhead & Ablation Study (200x 12 queries)

| Configuration | P50 (ms) | P95 (ms) | P99 (ms) | Mean (ms) |
|---------------|----------|----------|----------|-----------|
| Baseline 1: Legacy Regex (No Rewriting) | 0.0165 | 0.0276 | 0.0495 | 0.0178 |
| L1: Lex/Parse Only | 0.3142 | 0.4936 | 0.6429 | 0.3289 |
| L1+L2: +Read-Only AST | 0.3111 | 0.4895 | 0.6114 | 0.3323 |
| L1-L3: +CALL Allowlist | 0.3142 | 0.4937 | 0.6298 | 0.3390 |
| L1-L4: +Multi-Tenant AST Rewriter | 0.3616 | 0.5568 | 0.7246 | 0.3869 |
| L1-L5: Full CAP-Guard AST Pipeline | 0.3767 | 0.5763 | 0.6300 | 0.3995 |
| Full Stack: PromptGuard + RBAC + AST Rewriter | 0.4430 | 0.6467 | 0.7244 | 0.4668 |
