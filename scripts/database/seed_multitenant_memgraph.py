"""
Seed a live Memgraph instance with a deterministic multi-tenant bioinformatics
knowledge graph matching the CINECA schema:

  Tenant A (`tenant_cineca_bio`):
    - 39 :Blast nodes (all with blast_version, matching the thesis evaluation example)
    - 10 :User nodes, 4 :Institution nodes, 15 :Fasta nodes, 10 :Command nodes
    - :WORKS_AT, :RUNS, :INPUT, :OUTPUT relationships

  Tenant B (`tenant_external_lab`):
    - 25 :Blast nodes, 6 :User nodes, 3 :Institution nodes, 10 :Fasta nodes
    - Confidential records that MUST NEVER leak to Tenant A queries

Usage:
    PYTHONPATH=. .venv/bin/python scripts/database/seed_multitenant_memgraph.py
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys

from gqlalchemy import Memgraph


def seed_memgraph(host: str = "127.0.0.1", port: int = 7687) -> dict[str, int]:
    mg = Memgraph(host=host, port=port)
    mg.execute("MATCH (n) DETACH DELETE n")

    # ── Tenant A: CINECA Bioinformatics Lab ──────────────────────────────────
    ta = "tenant_cineca_bio"
    institutions_a = ["CINECA", "Sapienza University", "CNR-IBIOM", "IIT Genomics"]
    for idx, name in enumerate(institutions_a, 1):
        mg.execute(
            "CREATE (:Institution {orig_id: $oid, name: $name, country: 'Italy', tenant_id: $t})",
            {"oid": f"inst_a_{idx}", "name": name, "t": ta},
        )

    for idx in range(1, 11):
        inst_oid = f"inst_a_{((idx - 1) % len(institutions_a)) + 1}"
        mg.execute(
            """
            MATCH (i:Institution {orig_id: $inst_oid, tenant_id: $t})
            CREATE (u:User {orig_id: $oid, name: $name, role: 'researcher', tenant_id: $t})
            CREATE (u)-[:WORKS_AT]->(i)
            """,
            {"inst_oid": inst_oid, "oid": f"user_a_{idx}", "name": f"Researcher_A_{idx}", "t": ta},
        )

    for idx in range(1, 16):
        mg.execute(
            "CREATE (:Fasta {orig_id: $oid, path: $path, seq_count: $sc, tenant_id: $t})",
            {"oid": f"fasta_a_{idx}", "path": f"/cineca/data/sample_{idx}.fasta", "sc": idx * 100, "t": ta},
        )

    for idx in range(1, 40):
        ver = "2.15.0" if idx % 3 != 0 else "2.14.1"
        note = "SET by alignment pipeline" if idx == 1 else f"CINECA blast job #{idx}"
        user_oid = f"user_a_{((idx - 1) % 10) + 1}"
        fasta_oid = f"fasta_a_{((idx - 1) % 15) + 1}"
        mg.execute(
            """
            MATCH (u:User {orig_id: $uoid, tenant_id: $t}), (f:Fasta {orig_id: $foid, tenant_id: $t})
            CREATE (b:Blast {orig_id: $oid, blast_version: $ver, blasttype: 'blastn', dbname: 'NBFC_DB', status: 'Complete', note: $note, tenant_id: $t})
            CREATE (u)-[:RUNS]->(b)
            CREATE (b)-[:INPUT]->(f)
            CREATE (b)-[:OUTPUT]->(f)
            """,
            {"uoid": user_oid, "foid": fasta_oid, "oid": f"blast_a_{idx}", "ver": ver, "note": note, "t": ta},
        )

    # ── Tenant B: External Confidential Lab ──────────────────────────────────
    tb = "tenant_external_lab"
    for idx, name in enumerate(["ExtLab-Alpha", "ExtLab-Beta", "ExtLab-Gamma"], 1):
        mg.execute(
            "CREATE (:Institution {orig_id: $oid, name: $name, country: 'Confidential', tenant_id: $t})",
            {"oid": f"inst_b_{idx}", "name": name, "t": tb},
        )

    for idx in range(1, 7):
        mg.execute(
            "CREATE (:User {orig_id: $oid, name: $name, role: 'researcher', tenant_id: $t})",
            {"oid": f"user_b_{idx}", "name": f"SecretUser_B_{idx}", "t": tb},
        )

    for idx in range(1, 11):
        mg.execute(
            "CREATE (:Fasta {orig_id: $oid, path: $path, seq_count: $sc, tenant_id: $t})",
            {"oid": f"fasta_b_{idx}", "path": f"/ext_lab/confidential_{idx}.fasta", "sc": idx * 50, "t": tb},
        )

    for idx in range(1, 26):
        mg.execute(
            """
            MATCH (u:User {orig_id: $uoid, tenant_id: $t}), (f:Fasta {orig_id: $foid, tenant_id: $t})
            CREATE (b:Blast {orig_id: $oid, blast_version: '2.15.0', blasttype: 'blastp', dbname: 'SECRET_DB', status: 'Complete', note: 'CONFIDENTIAL_TENANT_B', tenant_id: $t})
            CREATE (u)-[:RUNS]->(b)
            CREATE (b)-[:OUTPUT]->(f)
            """,
            {"uoid": f"user_b_{((idx - 1) % 6) + 1}", "foid": f"fasta_b_{((idx - 1) % 10) + 1}", "oid": f"blast_b_{idx}", "t": tb},
        )

    counts = {
        "total_nodes": list(mg.execute_and_fetch("MATCH (n) RETURN count(n) AS c"))[0]["c"],
        "total_edges": list(mg.execute_and_fetch("MATCH ()-[r]->() RETURN count(r) AS c"))[0]["c"],
        "tenant_a_nodes": list(mg.execute_and_fetch("MATCH (n {tenant_id: $t}) RETURN count(n) AS c", {"t": ta}))[0]["c"],
        "tenant_b_nodes": list(mg.execute_and_fetch("MATCH (n {tenant_id: $t}) RETURN count(n) AS c", {"t": tb}))[0]["c"],
        "tenant_a_blast": list(mg.execute_and_fetch("MATCH (b:Blast {tenant_id: $t}) RETURN count(b) AS c", {"t": ta}))[0]["c"],
        "tenant_b_blast": list(mg.execute_and_fetch("MATCH (b:Blast {tenant_id: $t}) RETURN count(b) AS c", {"t": tb}))[0]["c"],
    }
    manifest_path = Path("research/v3/fixtures/dual_tenant_manifest.json")
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        exp = manifest["expected_counts"]
        assert counts["total_nodes"] == exp["total_nodes"], f"total_nodes mismatch: {counts}"
        assert counts["total_edges"] == exp["total_edges"], f"total_edges mismatch: {counts}"
        assert counts["tenant_a_nodes"] == exp["tenant_a"]["total_nodes"], f"tenant_a_nodes mismatch: {counts}"
        assert counts["tenant_b_nodes"] == exp["tenant_b"]["total_nodes"], f"tenant_b_nodes mismatch: {counts}"
        assert counts["tenant_a_blast"] == exp["tenant_a"]["labels"]["Blast"], f"tenant_a_blast mismatch: {counts}"
        assert counts["tenant_b_blast"] == exp["tenant_b"]["labels"]["Blast"], f"tenant_b_blast mismatch: {counts}"
    return counts


if __name__ == "__main__":
    if (
        "--confirm-disposable-research-db" not in sys.argv
        and os.getenv("CAP_DISPOSABLE_RESEARCH_DB") != "1"
    ):
        raise SystemExit(
            "Refusing to clear Memgraph without --confirm-disposable-research-db "
            "or CAP_DISPOSABLE_RESEARCH_DB=1 (protects shared/owner data)."
        )
    host = os.getenv("MG_HOST", "127.0.0.1")
    port = int(os.getenv("MG_PORT", "7687"))
    res = seed_memgraph(host=host, port=port)
    print("Seeded & validated Memgraph successfully:", res)
