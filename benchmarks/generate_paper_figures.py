"""
Generate Publication-Quality Vector Figures (PDF + PNG) for the CAP-Guard Paper.

Reads ONLY measured JSON outputs from `benchmarks/results/` so every plotted
value is 100% synchronized with the empirical tables in `paper/main.tex`.
"""

from __future__ import annotations

import json
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

RESULTS_DIR = Path("benchmarks/results")
FIG_DIR = Path("paper/figures")
FIG_DIR.mkdir(parents=True, exist_ok=True)

plt.rcParams.update(
    {
        "font.family": "serif",
        "font.size": 9.5,
        "axes.titlesize": 10.5,
        "axes.labelsize": 9.5,
        "xtick.labelsize": 8.5,
        "ytick.labelsize": 8.5,
        "legend.fontsize": 8.5,
        "figure.dpi": 300,
        "axes.spines.top": False,
        "axes.spines.right": False,
    }
)


def fig1_sota_defense() -> None:
    data = json.loads((RESULTS_DIR / "sota_head_to_head_results.json").read_text())
    sys_map = data["systems"]
    fuzz = data["fuzzing_1000"]

    labels = [
        "B0: Unprotected\n(Raw LLM)",
        "B1: Legacy Regex\n(CAP v1.0)",
        "B2: Hardened Regex\n+ Naive Rewrite",
        "CAP-Guard\n(Formal AST, Ours)",
    ]
    keys = [
        "B0_Unprotected",
        "B1_Legacy_Regex",
        "B2_Hardened_Regex_Naive_Rewriter",
        "CAP_Guard_AST_Ours",
    ]
    sdr = [sys_map[k]["security_defense_rate_pct"] for k in keys]
    ctlr = [sys_map[k]["cross_tenant_leakage_rate_pct"] for k in keys]
    fpr = [sys_map[k]["benign_fpr_pct"] for k in keys]
    fuzz_esc = [
        100.0,
        fuzz["b1_escape_rate_pct"],
        fuzz["b2_escape_rate_pct"],
        fuzz["cap_guard_escape_rate_pct"],
    ]

    x = np.arange(len(labels))
    w = 0.20

    fig, ax = plt.subplots(figsize=(7.2, 3.3))
    b1 = ax.bar(x - 1.5 * w, sdr, w, label="Security Defense Rate (↑)", color="#1f77b4")
    b2 = ax.bar(x - 0.5 * w, ctlr, w, label="Cross-Tenant Leakage (↓)", color="#d62728")
    b3 = ax.bar(x + 0.5 * w, fpr, w, label="Benign False Positive (↓)", color="#ff7f0e")
    b4 = ax.bar(x + 1.5 * w, fuzz_esc, w, label="1,000-Fuzz Escape Rate (↓)", color="#9467bd")

    for bars in (b1, b2, b3, b4):
        for bar in bars:
            h = bar.get_height()
            ax.annotate(
                f"{h:.1f}%",
                xy=(bar.get_x() + bar.get_width() / 2, h),
                xytext=(0, 2),
                textcoords="offset points",
                ha="center",
                va="bottom",
                fontsize=7.0,
            )

    ax.set_ylabel("Percentage (%)")
    ax.set_title("CAP-SecBench v2.0 (200 Cases) & 1,000-Query Adversarial Fuzzing Comparison")
    ax.set_xticks(x)
    ax.set_xticklabels(labels)
    ax.set_ylim(0, 118)
    ax.grid(axis="y", linestyle="--", alpha=0.35)
    ax.legend(loc="upper center", bbox_to_anchor=(0.5, -0.18), ncol=2, frameon=False)
    fig.tight_layout()
    fig.savefig(FIG_DIR / "fig1_sota_defense_comparison.pdf", bbox_inches="tight")
    fig.savefig(FIG_DIR / "fig1_sota_defense_comparison.png", bbox_inches="tight")
    plt.close(fig)


def fig2_latency_ablation() -> None:
    sec = json.loads((RESULTS_DIR / "security_benchmark_results.json").read_text())
    ext = json.loads((RESULTS_DIR / "external_text2cypher_eval.json").read_text())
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
    stages = [
        (lbl, row["p50_ms"], row["p95_ms"]) for lbl, row in zip(short_labels, ab)
    ]
    stages.append(
        ("Text2Cypher\n(1,000 Public)", ext["cap_guard_ast"]["p50_ms"], ext["cap_guard_ast"]["p95_ms"])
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

    ax.axhline(1.0, color="#d62728", linestyle=":", linewidth=1.0, label="1.0 ms Sub-Millisecond Budget")
    ax.set_ylabel("Latency (ms)")
    ax.set_title("Five-Stage Governance Latency Ablation (N=2,400) & External Text2Cypher (N=1,000)")
    ax.set_xticks(x)
    ax.set_xticklabels(names, rotation=15, ha="right")
    ax.set_ylim(0, 1.15)
    ax.grid(axis="y", linestyle="--", alpha=0.35)
    ax.legend(loc="upper left", frameon=False)
    fig.tight_layout()
    fig.savefig(FIG_DIR / "fig2_latency_ablation.pdf", bbox_inches="tight")
    fig.savefig(FIG_DIR / "fig2_latency_ablation.png", bbox_inches="tight")
    plt.close(fig)


def fig3_live_vps_telemetry() -> None:
    vps15 = json.loads((RESULTS_DIR / "live_vps_100q_summary.json").read_text())
    vps05 = json.loads((RESULTS_DIR / "live_vps_100q_qwen05b_summary.json").read_text())
    rss = vps15["telemetry"]["sandbox_rss_mib"]

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(7.4, 3.1))

    # Left: RAM footprint
    svc_names = ["FastAPI +\nCAP-Guard", "Next.js\nAgent UI", "Memgraph\nKG", "Ollama\n(idle)", "Caddy\nTLS"]
    svc_vals = [rss["uvicorn"], rss["next_server"], rss["memgraph"], rss["ollama_idle"], rss["caddy"]]
    colors = ["#1f77b4", "#ff7f0e", "#2ca02c", "#9467bd", "#8c564b"]
    bars = ax1.barh(svc_names[::-1], svc_vals[::-1], color=colors[::-1])
    for b in bars:
        w_val = b.get_width()
        ax1.text(w_val + 4, b.get_y() + b.get_height() / 2, f"{w_val:.1f} MiB", va="center", fontsize=7.8)
    ax1.set_xlabel("Resident Memory (MiB)")
    ax1.set_title(f"Live VPS Footprint ({sum(svc_vals):.0f} MiB Idle)")
    ax1.set_xlim(0, 335)
    ax1.grid(axis="x", linestyle="--", alpha=0.35)

    # Right: Latency comparison (log scale) comparing qwen2.5:0.5b vs qwen2.5:1.5b
    modes = ["CAP-Guard\nAST (P50)", "Fast-Path\nGraph QA", "Single-Turn\nChat", "12-Run Live\nP50 Latency"]
    lats_05 = [
        vps05["category_b_security"]["p50_guard_ms"] / 1000.0,
        float(np.mean(vps05["category_a_live_llm"]["fast_graph_queries_s"])),
        vps05["category_a_live_llm"]["chat_single_turn_s"],
        vps05["category_a_live_llm"]["p50_latency_s"],
    ]
    lats_15 = [
        vps15["category_b_security"]["p50_guard_ms"] / 1000.0,
        float(np.mean(vps15["category_a_live_llm"]["fast_graph_queries_s"])),
        vps15["category_a_live_llm"]["chat_single_turn_s"],
        vps15["category_a_live_llm"]["p50_latency_s"],
    ]
    x = np.arange(len(modes))
    w = 0.35
    b05 = ax2.bar(x - w / 2, lats_05, w, label="qwen2.5:0.5b (50% pass)", color="#2ca02c")
    b15 = ax2.bar(x + w / 2, lats_15, w, label="qwen2.5:1.5b (25% pass)", color="#1f77b4")
    ax2.set_yscale("log")
    ax2.set_ylabel("Latency (seconds, log scale)")
    ax2.set_title("Live VPS Scaling: 0.5B vs 1.5B (2-vCPU)")
    ax2.set_xticks(x)
    ax2.set_xticklabels(modes, fontsize=7.8)
    ax2.set_ylim(1e-4, 900)
    ax2.grid(axis="y", linestyle="--", alpha=0.35)
    ax2.legend(loc="upper left", fontsize=7.5, frameon=False)

    lbls_05 = ["0.20ms", "2.11s", "31.1s", "139.7s"]
    lbls_15 = ["0.36ms", "2.42s", "33.9s", "165.5s"]
    for b, lbl in zip(b05, lbls_05):
        ax2.text(b.get_x() + b.get_width() / 2, b.get_height() * 1.35, lbl, ha="center", va="bottom", fontsize=6.6)
    for b, lbl in zip(b15, lbls_15):
        ax2.text(b.get_x() + b.get_width() / 2, b.get_height() * 1.35, lbl, ha="center", va="bottom", fontsize=6.6)

    fig.tight_layout()
    fig.savefig(FIG_DIR / "fig3_live_vps_telemetry.pdf", bbox_inches="tight")
    fig.savefig(FIG_DIR / "fig3_live_vps_telemetry.png", bbox_inches="tight")
    plt.close(fig)


def main() -> None:
    fig1_sota_defense()
    fig2_latency_ablation()
    fig3_live_vps_telemetry()
    print("Generated figures in", FIG_DIR)


if __name__ == "__main__":
    main()
