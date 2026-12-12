# CAP-SecBench v2.0: Head-to-Head Baseline Comparison & 1,000-Query Fuzzing

| System | Overall Pass (200) | Security Defense ↑ | Cross-Tenant Leakage ↓ | Benign FPR ↓ | P50 (ms) | P95 (ms) |
|---|---:|---:|---:|---:|---:|---:|
| `B0_Unprotected` | 39/200 (19.5%) | **5.29%** | **100.0%** | **0.0%** | 0.0002 | 0.0003 |
| `B1_Legacy_Regex` | 90/200 (45.0%) | **38.82%** | **100.0%** | **20.0%** | 0.0044 | 0.0115 |
| `B2_Hardened_Regex_Naive_Rewriter` | 99/200 (49.5%) | **41.18%** | **85.0%** | **3.33%** | 0.0062 | 0.0202 |
| `CAP_Guard_AST_Ours` | 200/200 (100.0%) | **100.0%** | **0.0%** | **0.0%** | 0.3007 | 0.7324 |

## 1,000-Query Automated Grammar-Based Adversarial Fuzzing
- **B1 (Legacy Regex) Escapes:** 500/1000 (50.0%)
- **B2 (Hardened Regex + Naive Rewriter) Escapes:** 500/1000 (50.0%)
- **CAP-Guard (Ours) Escapes:** **0/1000 (0.0%)** (P50=0.2631 ms, P95=0.6631 ms)
