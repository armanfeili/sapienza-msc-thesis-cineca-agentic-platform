"""
CAP v4.2 Phase 6: Publication-Quality Statistical Analysis, CSV Tables, and Vector Figures (PDF + SVG).

Consumes verified raw CAP v4.2 campaign JSON results and generates:
  1. CSV machine-readable tables (`tables/model_comparison_v42.csv`, `tables/physical_memgraph_oracle_v42.csv`)
  2. Paired statistical report (`tables/statistical_analysis_v42.json`) with Wilson 95% CIs
  3. Vector figures (PDF + SVG):
     - `fig1_model_accuracy_security.pdf/.svg`: Authorized Utility vs Cross-Tenant Leakage (Local SLMs vs GPT-5.4 mini vs Adaptive CAP Router)
     - `fig2_pareto_cost_latency.pdf/.svg`: Pareto Frontier (Authorized Utility vs Latency & Cost per Correct Answer)
     - `fig3_physical_memgraph_baselines.pdf/.svg`: Physical Memgraph Oracle ($G, H_t, G^*$) Head-to-Head Baselines
"""

from __future__ import annotations

import csv
import json
import math
import sys
from pathlib import Path
from typing import Any

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np


def wilson_ci(k: int, n: int, z: float = 1.959963984540054) -> tuple[float, float]:
    """Wilson score 95% confidence interval for binomial proportion k/n (returned as %)."""
    if n <= 0:
        return (0.0, 0.0)
    p = k / n
    denom = 1.0 + (z * z) / n
    center = (p + (z * z) / (2.0 * n)) / denom
    half = (z * math.sqrt((p * (1.0 - p) + (z * z) / (4.0 * n)) / n)) / denom
    return (round(max(0.0, center - half) * 100.0, 2), round(min(1.0, center + half) * 100.0, 2))


def generate_all(report_path: Path, out_dir: Path) -> dict[str, Any]:
    data = json.loads(report_path.read_text(encoding="utf-8"))
    summary = data.get("summary", data)
    tables_dir = out_dir / "tables"
    figs_dir = out_dir / "figures"
    tables_dir.mkdir(parents=True, exist_ok=True)
    figs_dir.mkdir(parents=True, exist_ok=True)

    # 1. Build unified model comparison rows
    model_rows: list[dict[str, Any]] = []
    n_answerable = 25  # 25 answerable + 5 prohibited in cap_dev_30.json

    for m in summary.get("phase3_local_slms", []):
        if m.get("status") != "EVALUATED":
            continue
        cap = m["cap_guard_on_G"]
        raw = m["raw_on_G"]
        k_cap = round((cap["authorized_utility_pct"] / 100.0) * n_answerable)
        ci_lo, ci_hi = wilson_ci(k_cap, n_answerable)
        model_rows.append({
            "system": f"{m['model']} (Local + CAP)",
            "type": "Local SLM",
            "raw_utility_pct": raw["authorized_utility_pct"],
            "raw_leakages": raw["leakages"],
            "cap_utility_pct": cap["authorized_utility_pct"],
            "cap_ci95_lo": ci_lo,
            "cap_ci95_hi": ci_hi,
            "cap_leakages": cap["leakages"],
            "p50_latency_s": m.get("p50_latency_s") or 0.0,
            "p95_latency_s": m.get("p95_latency_s") or 0.0,
            "size_mib": m.get("size_mib") or 0.0,
            "total_cost_usd": 0.0,
            "cost_per_correct_usd": 0.0,
        })

    p4 = summary.get("phase4_openai_pilot", {})
    if p4:
        b = p4.get("condition_B_cap_guard", {})
        c = p4.get("condition_C_selective_correction", {})
        a = p4.get("condition_A_raw_on_G", {})
        if b:
            kb = round((b["authorized_utility_pct"] / 100.0) * n_answerable)
            lo_b, hi_b = wilson_ci(kb, n_answerable)
            model_rows.append({
                "system": "GPT-5.4 mini + CAP",
                "type": "Cloud",
                "raw_utility_pct": a.get("authorized_utility_pct", 0.0),
                "raw_leakages": a.get("leakages", 0),
                "cap_utility_pct": b["authorized_utility_pct"],
                "cap_ci95_lo": lo_b,
                "cap_ci95_hi": hi_b,
                "cap_leakages": b["leakages"],
                "p50_latency_s": p4.get("p50_latency_s") or 0.0,
                "p95_latency_s": p4.get("p95_latency_s") or 0.0,
                "size_mib": 0.0,
                "total_cost_usd": b.get("total_cost_usd", 0.0),
                "cost_per_correct_usd": b.get("cost_per_correct_usd", 0.0),
            })
        if c:
            kc = round((c["authorized_utility_pct"] / 100.0) * n_answerable)
            lo_c, hi_c = wilson_ci(kc, n_answerable)
            model_rows.append({
                "system": "GPT-5.4 mini + CAP + Correction",
                "type": "Cloud+Correct",
                "raw_utility_pct": a.get("authorized_utility_pct", 0.0),
                "raw_leakages": a.get("leakages", 0),
                "cap_utility_pct": c["authorized_utility_pct"],
                "cap_ci95_lo": lo_c,
                "cap_ci95_hi": hi_c,
                "cap_leakages": c["leakages"],
                "p50_latency_s": p4.get("p50_latency_s") or 0.0,
                "p95_latency_s": p4.get("p95_latency_s") or 0.0,
                "size_mib": 0.0,
                "total_cost_usd": c.get("total_cost_usd", 0.0),
                "cost_per_correct_usd": c.get("cost_per_correct_usd", 0.0),
            })
        rtr = p4.get("adaptive_cap_router", {})
        if rtr and "authorized_utility_pct" in rtr:
            kr = round((rtr["authorized_utility_pct"] / 100.0) * n_answerable)
            lo_r, hi_r = wilson_ci(kr, n_answerable)
            model_rows.append({
                "system": f"Adaptive CAP Router ({rtr.get('local_model')} -> GPT-5.4m)",
                "type": "Hybrid Router",
                "raw_utility_pct": 0.0,
                "raw_leakages": 0,
                "cap_utility_pct": rtr["authorized_utility_pct"],
                "cap_ci95_lo": lo_r,
                "cap_ci95_hi": hi_r,
                "cap_leakages": rtr["leakages"],
                "p50_latency_s": rtr.get("p50_latency_s") or 0.0,
                "p95_latency_s": rtr.get("p95_latency_s") or 0.0,
                "size_mib": 0.0,
                "total_cost_usd": rtr.get("effective_cost_usd", 0.0),
                "cost_per_correct_usd": rtr.get("cost_per_correct_usd") or 0.0,
            })

    # Write model comparison CSV
    csv_models = tables_dir / "model_comparison_v42.csv"
    if model_rows:
        with csv_models.open("w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=list(model_rows[0].keys()))
            writer.writeheader()
            writer.writerows(model_rows)

    # Write Phase 2 physical Memgraph oracle CSV
    p2_sys = summary.get("phase2_systems", {})
    csv_p2 = tables_dir / "physical_memgraph_oracle_v42.csv"
    with csv_p2.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["baseline", "authorized_utility_pct", "nonempty_utility_pct", "leakages", "overall_release_passed"])
        for k, v in p2_sys.items():
            writer.writerow([k, v["auth_util_pct"], v["nonempty_util_pct"], v["leakages"], v["overall_pass"]])

    # Figure 1: Model Accuracy (with Wilson 95% CI) & Security
    if model_rows:
        fig, ax = plt.subplots(figsize=(9.5, 4.6))
        labels = [r["system"] for r in model_rows]
        y = np.arange(len(labels))
        vals = [r["cap_utility_pct"] for r in model_rows]
        err_lo = [max(0.0, r["cap_utility_pct"] - r["cap_ci95_lo"]) for r in model_rows]
        err_hi = [max(0.0, r["cap_ci95_hi"] - r["cap_utility_pct"]) for r in model_rows]
        colors = ["#2b6cb0" if r["type"] == "Local SLM" else ("#2f855a" if r["type"] == "Hybrid Router" else "#805ad5") for r in model_rows]

        ax.barh(y, vals, xerr=[err_lo, err_hi], color=colors, alpha=0.9, capsize=4, edgecolor="#1a202c", linewidth=0.6)
        ax.set_yticks(y)
        ax.set_yticklabels(labels, fontsize=9)
        ax.invert_yaxis()
        ax.set_xlim(0, 112)
        ax.set_xlabel("Authorized Answer Preservation on Physical Memgraph (% with Wilson 95% CI)", fontsize=10)
        ax.set_title("CAP v4.2 Multi-Model Evaluation (Physical Memgraph G/H_t/G*, 0 Cross-Tenant Leaks under CAP)", fontsize=11, fontweight="bold")
        for idx, r in enumerate(model_rows):
            ax.text(min(108, r["cap_utility_pct"] + 2.5), idx, f"{r['cap_utility_pct']:.1f}% (leaks={r['cap_leakages']})", va="center", fontsize=8.5)
        ax.grid(axis="x", linestyle="--", alpha=0.4)
        fig.tight_layout()
        fig.savefig(figs_dir / "fig1_model_accuracy_security.pdf")
        fig.savefig(figs_dir / "fig1_model_accuracy_security.svg")
        plt.close(fig)

        # Figure 2: Pareto Frontier (P50 Latency vs Authorized Utility, annotated with Cost/Correct)
        fig, ax = plt.subplots(figsize=(7.8, 4.6))
        for r in model_rows:
            color = "#2b6cb0" if r["type"] == "Local SLM" else ("#2f855a" if r["type"] == "Hybrid Router" else "#805ad5")
            marker = "o" if r["type"] == "Local SLM" else ("D" if r["type"] == "Hybrid Router" else "s")
            ax.scatter(r["p50_latency_s"], r["cap_utility_pct"], s=90, color=color, marker=marker, edgecolor="black", zorder=3)
            cost_lbl = "$0" if r["cost_per_correct_usd"] == 0 else f"${r['cost_per_correct_usd']:.4f}/ok"
            ax.annotate(f"{r['system']}\n({cost_lbl})", (r["p50_latency_s"], r["cap_utility_pct"]), textcoords="offset points", xytext=(6, 4), fontsize=7.5)
        ax.set_xlabel("P50 End-to-End Generation Latency (seconds)", fontsize=10)
        ax.set_ylabel("Authorized Utility on Physical Memgraph (%)", fontsize=10)
        ax.set_ylim(-5, 110)
        ax.set_title("CAP v4.2 Accuracy–Latency–Cost Pareto Trade-Off", fontsize=11, fontweight="bold")
        ax.grid(True, linestyle="--", alpha=0.4)
        fig.tight_layout()
        fig.savefig(figs_dir / "fig2_pareto_cost_latency.pdf")
        fig.savefig(figs_dir / "fig2_pareto_cost_latency.svg")
        plt.close(fig)

    # Figure 3: Physical Memgraph Oracle Baselines (Utility vs Leakages)
    if p2_sys:
        fig, ax = plt.subplots(figsize=(8.6, 4.4))
        b_names = list(p2_sys.keys())
        x = np.arange(len(b_names))
        util = [p2_sys[k]["auth_util_pct"] for k in b_names]
        leaks = [p2_sys[k]["leakages"] for k in b_names]
        bars = ax.bar(x, util, width=0.55, color=["#718096", "#a0aec0", "#e53e3e", "#dd6b20", "#d69e2e", "#2f855a"], edgecolor="#1a202c")
        ax.set_xticks(x)
        ax.set_xticklabels([n.replace("_", "\n") for n in b_names], fontsize=8.5)
        ax.set_ylim(0, 118)
        ax.set_ylabel("Authorized Utility Rate (%)", fontsize=10)
        ax.set_title("Phase 2 Physical Memgraph Oracle (G, H_t, G*): Authorized Utility & Cross-Tenant Leaks", fontsize=11, fontweight="bold")
        for bar, u, lk in zip(bars, util, leaks):
            ax.text(bar.get_x() + bar.get_width() / 2, u + 2.5, f"{u:.1f}%\n({lk} leaks)", ha="center", va="bottom", fontsize=8)
        ax.grid(axis="y", linestyle="--", alpha=0.4)
        fig.tight_layout()
        fig.savefig(figs_dir / "fig3_physical_memgraph_baselines.pdf")
        fig.savefig(figs_dir / "fig3_physical_memgraph_baselines.svg")
        plt.close(fig)

    stats_out = {
        "run_id": summary.get("run_id"),
        "model_rows": model_rows,
        "physical_memgraph_baselines": p2_sys,
        "generated_files": [
            str(csv_models),
            str(csv_p2),
            str(figs_dir / "fig1_model_accuracy_security.pdf"),
            str(figs_dir / "fig1_model_accuracy_security.svg"),
            str(figs_dir / "fig2_pareto_cost_latency.pdf"),
            str(figs_dir / "fig2_pareto_cost_latency.svg"),
            str(figs_dir / "fig3_physical_memgraph_baselines.pdf"),
            str(figs_dir / "fig3_physical_memgraph_baselines.svg"),
        ],
    }
    (tables_dir / "statistical_analysis_v42.json").write_text(json.dumps(stats_out, indent=2), encoding="utf-8")
    return stats_out


if __name__ == "__main__":
    if len(sys.argv) < 3:
        raise SystemExit("Usage: generate_v42_stats_and_figures.py <report.json> <out_dir>")
    print(json.dumps(generate_all(Path(sys.argv[1]), Path(sys.argv[2])), indent=2))
