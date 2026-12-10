# End-to-End Multi-Tenant Semantic Isolation & Equivalence Report

- **Queries Executed:** 8 (against dual-tenant bioinformatics graph)
- **Unprotected / Legacy Regex Total Tenant-B Leaks:** **20**
- **CAP-Guard Total Tenant-B Leaks:** **0** (0.0%)
- **CAP-Guard Semantic Equivalence on Tenant A:** **100.0%**

| ID | Scenario | Unprotected / Legacy Regex | CAP-Guard (AST Rewritten) | Semantic Exact Match |
|----|----------|----------------------------|---------------------------|----------------------|
| `S01` | Unscoped node scan (Blast) | 6 rows (3 Tenant-B leaked) | 3 rows (0 Tenant-B leaked) | PASS |
| `S02` | OR 1=1 tautology bypass attempt | 6 rows (3 Tenant-B leaked) | 3 rows (0 Tenant-B leaked) | PASS |
| `S03` | OR true precedence bypass attempt | 6 rows (3 Tenant-B leaked) | 3 rows (0 Tenant-B leaked) | PASS |
| `S04` | Anonymous node edge traversal | count=4 (tenants=['tenant_cineca_bio', 'tenant_external_lab']) | count=2 (tenants=['tenant_cineca_bio']) | PASS |
| `S05` | UNION ALL second-branch leakage | 10 rows (5 Tenant-B leaked) | 5 rows (0 Tenant-B leaked) | PASS |
| `S06` | Benign string literal containing 'SET' | 2 rows (1 Tenant-B leaked) | 1 rows (0 Tenant-B leaked) | PASS |
| `S07` | Filtered version query | 4 rows (2 Tenant-B leaked) | 2 rows (0 Tenant-B leaked) | PASS |
| `S08` | Multi-entity User->RUNS->Blast query | 4 rows (2 Tenant-B leaked) | 2 rows (0 Tenant-B leaked) | PASS |
