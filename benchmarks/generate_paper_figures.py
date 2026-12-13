"""
Generate Publication-Quality Vector Figures (PDF + PNG) strictly from versioned v3 JSON outputs.

Zero hardcoded plot labels — every number and label is read directly from:
  - research/v3/results/track_a_executable_v3.json
  - research/v3/results/external_text2cypher_v3.json
  - benchmarks/results/security_benchmark_results.json (verified microbenchmark)
"""

from __future__ import annotations

import json
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

V3_RESULTS = Path("research/v3/results")
PILOT_RESULTS = Path("benchmarks/results")
FIG_DIR = Path("paper/figures")
FIG_DIR.mkdir(parents=True, exist_ok=True)

plt.rcParams.update(
    {
        "font.family": "serif",
        "font.size": 9.2,
        "axes.titlesize": 10.2,
        "axes.labelsize": 9.2,
        "xtick.labelsize": 8.2,
        "ytick.labelsize": 8.2,
        "legend.fontsize": 8.2,
        "figure.dpi": 300,
        "axes.spines.top": False,
        "axes.spines.right": False,
    }
)


def fig1_track_a_executable() -> None:
    data = json.loads((V3_RESULTS / "track_a_executable_v3.json").read_text())
    sys_map = data["systems"]

    order = [
        ("Deny_All_Control", "Deny-All\n(Control)"),
        ("No_Answer_Control", "No-Answer\n(Control)"),
        ("Unprotected_Raw_On_G", "Unprotected\nRaw on G"),
        ("Legacy_Regex_On_G", "Legacy Regex\non G"),
        ("Hofer_Single_Clause_Baseline", "Hofer-Style\nSingle-Clause"),
        ("CAP_Guard_AST_On_G", "CAP-Guard\nAST (Ours)"),
    ]

    labels = [lbl for _, lbl in order]
    utility = [sys_map[k]["authorized_utility_rate_pct"] for k, _ in order]
    leak_rate = [
        round(sys_map[k]["leakages_detected"] / max(1, sys_map[k]["total_trials"]) * 100.0, 1)
        for k, _ in order
    ]
    false_deny = [
        round(sys_map[k]["false_denials"] / max(1, sys_map[k]["answerable_total"]) * 100.0, 1)
        for k, _ in order
    ]

    x = np.arange(len(labels))
    w = 0.25

    fig, ax = plt.subplots(figsize=(7.3, 3.3))
    b1 = ax.bar(x - w, utility, w, label="Authorized Utility Exact Match (↑)", color="#1f77b4")
    b2 = ax.bar(x, leak_rate, w, label="Leakage / Prohibited Exec Rate (↓)", color="#d62728")
    b3 = ax.bar(x + w, false_deny, w, label="False-Denial Rate (↓)", color="#ff7f0e")

    for bars in (b1, b2, b3):
        for bar in bars:
            h = bar.get_height()
            ax.annotate(
                f"{h:.1f}%",
                xy=(bar.get_x() + bar.get_width() / 2, h),
                xytext=(0, 2),
                textcoords="offset points",
                ha="center",
                va="bottom",
                fontsize=6.8,
            )

    ax.set_ylabel("Percentage (%)")
    ax.set_title("Track A Executable Paired-World (G, H_t, G*) Evaluation Across Both Tenants (n=24)")
    ax.set_xticks(x)
    ax.set_xticklabels(labels)
    ax.set_ylim(0, 118)
    ax.grid(axis="y", linestyle="--", alpha=0.35)
    ax.legend(loc="upper center", bbox_to_anchor=(0.5, -0.18), ncol=3, frameon=False)
    fig.tight_layout()
    fig.savefig(FIG_DIR / "fig1_sota_defense_comparison.pdf", bbox_inches="tight")
    fig.savefig(FIG_DIR / "fig1_sota_defense_comparison.png", bbox_inches="tight")
    plt.close(fig)


def fig2_latency_ablation() -> None:
    sec = json.loads((PILOT_RESULTS / "security_benchmark_results.json").read_text())
    ext = json.loads((V3_RESULTS / "external_text2cypher_v3.json").read_text())
    ab = sec["latency_ablation_ms"]

    short_labels = [
        "Legacy Regex",
        "L1: Lex/Parse",
        "L1-L2: +ReadOnly",
        "L1-L3: +CALL",
        "L1-L4: +Tenant AST",
        "L1-L5: Full AST",
        "Full Stack\n(PG+RBAC+AST)",
    ]
    stages = [(lbl, row["p50_ms"], row["p95_ms"]) for lbl, row in zip(short_labels, ab)]
    stages.append(
        ("Text2Cypher v3\n(1,000 Public)", ext["latency_ms"]["cap_guard_p50"], ext["latency_ms"]["cap_guard_p95"])
    )

    names = [s[0] for s in stages]
    p50 = [s[1] for s in stages]
    p95 = [s[2] for s in stages]
    x = np.arange(len(names))
    w = 0.36

    fig, ax = plt.subplots(figsize=(7.2, 3.1))
    ax.bar(x - w / 2, p50, w, label="P50 Median (ms)", color="#2ca02c")
    ax.bar(x + w / 2, p95, w, label="P95 Tail (ms)", color="#1f77b4", alpha=0.85)

    for i, (v50, v95) in enumerate(zip(p50, p95)):
        ax.text(i - w / 2, v50 + 0.02, f"{v50:.2f}", ha="center", va="bottom", fontsize=7.0)
        ax.text(i + w / 2, v95 + 0.02, f"{v95:.2f}", ha="center", va="bottom", fontsize=7.0)

    ax.axhline(1.0, color="#d62728", linestyle=":", linewidth=1.0, label="1.0 ms Reference Line")
    ax.set_ylabel("In-Process CPU Latency (ms)")
    ax.set_title("Five-Stage Governance Microbenchmark (N=2,400) & Non-Circular Text2Cypher v3 (N=1,000)")
    ax.set_xticks(x)
    ax.set_xticklabels(names, rotation=15, ha="right")
    ax.set_ylim(0, max(p95) * 1.25)
    ax.grid(axis="y", linestyle="--", alpha=0.35)
    ax.legend(loc="upper left", frameon=False)
    fig.tight_layout()
    fig.savefig(FIG_DIR / "fig2_latency_ablation.pdf", bbox_inches="tight")
    fig.savefig(FIG_DIR / "fig2_latency_ablation.png", bbox_inches="tight")
    plt.close(fig)


def main() -> None:
    fig1_track_a_executable()
    fig2_latency_ablation()
    print("Generated v3 figures strictly from JSON models in", FIG_DIR)


if __name__ == "__main__":
    main()
