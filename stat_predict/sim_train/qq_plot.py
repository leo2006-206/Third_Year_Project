#!/usr/bin/env python3
"""Hold-out work QQ plot per tier (gpu / llvm / cpu), following kb/project/plot.md rules:
  - CLI OUTPUT RULE: prints the exact plotted quantile table (header + units) to stdout;
    last line is 'plot -> <path>'.
  - Style: light surface #fcfcfb, ink #3b3a37, muted #52514e, recessive grid #e4e3df,
    top/right spines off, fixed subplots_adjust (no tight_layout), legend one row on top,
    width <= 2048 px.
"""

import argparse
from pathlib import Path
import sys

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

SIM_TRAIN_DIR = Path(__file__).resolve().parent
REPO_ROOT = SIM_TRAIN_DIR.parent.parent
if str(SIM_TRAIN_DIR) not in sys.path:
    sys.path.insert(0, str(SIM_TRAIN_DIR))

SURFACE = "#fcfcfb"
INK = "#3b3a37"
MUTED = "#52514e"
GRID = "#e4e3df"
TIER_COLOR = {"gpu": "#104281", "llvm": "#0e7d55", "cpu": "#eb6834"}
TIER_TITLE = {"gpu": "GPU compose (4-core / c2)", "llvm": "llvmpipe compose (8-core)", "cpu": "CPU compose (2-core)"}
PRINT_PROBS = [0.01, 0.05, 0.10, 0.25, 0.50, 0.75, 0.90, 0.95, 0.99]
PLOT_PROBS = np.linspace(0.01, 0.99, 99)


def make_qq_plot(
    ho_samples: dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]],
    out_path: Path,
) -> str:
    """[Dishonest I/O] Render 3-panel QQ figure and return the CLI summary table text."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tiers = [t for t in ("gpu", "llvm", "cpu") if t in ho_samples]

    # Build CLI table of plotted quantiles first (plot.md CLI OUTPUT RULE)
    cli_lines = [
        "Hold-out work QQ quantiles (observed vs model-sampled, units: seconds)",
        f"{'tier':6s} {'q':>5s} {'obs_s':>8s} {'model_s':>8s} {'err_%':>7s}",
    ]

    # 16 x 5.4 in @ 120 dpi = 1920 x 648 px (<= 2048 px slide rule)
    fig, axes = plt.subplots(1, len(tiers), figsize=(16.0, 5.4), dpi=120)
    if len(tiers) == 1:
        axes = [axes]
    fig.patch.set_facecolor(SURFACE)

    for idx, (ax, tier) in enumerate(zip(axes, tiers)):
        obs, _, sim = ho_samples[tier]
        obs_q = np.quantile(obs, PLOT_PROBS)
        sim_q = np.quantile(sim, PLOT_PROBS)

        for p in PRINT_PROBS:
            oq = float(np.quantile(obs, p))
            sq = float(np.quantile(sim, p))
            err = (sq / oq - 1.0) * 100.0 if oq > 0 else float("nan")
            cli_lines.append(f"{tier:6s} {p:5.2f} {oq:8.3f} {sq:8.3f} {err:+7.1f}")

        ax.set_facecolor(SURFACE)
        ax.spines["top"].set_visible(False)
        ax.spines["right"].set_visible(False)
        ax.spines["left"].set_color(MUTED)
        ax.spines["bottom"].set_color(MUTED)
        ax.grid(True, color=GRID, linewidth=0.8, zorder=0)
        ax.set_axisbelow(True)

        lim_hi = max(float(obs_q[-1]), float(sim_q[-1])) * 1.06
        xs = np.linspace(0.0, lim_hi, 100)
        ax.fill_between(
            xs,
            xs * 0.95,
            xs * 1.05,
            color="#d9e2ec",
            alpha=0.55,
            zorder=1,
            label="±5 % band" if idx == 0 else None,
        )
        ax.plot(
            xs,
            xs,
            linestyle="--",
            color=MUTED,
            linewidth=1.2,
            zorder=2,
            label="y = x (exact)" if idx == 0 else None,
        )
        ax.plot(
            obs_q,
            sim_q,
            color=TIER_COLOR.get(tier, INK),
            linewidth=2.0,
            zorder=3,
            label="QQ curve (p01–p99)" if idx == 0 else None,
        )

        # Highlight p50, p90, p99 markers
        key_ps = [(0.50, "o", "p50"), (0.90, "s", "p90"), (0.99, "^", "p99")]
        for kp, mk, kname in key_ps:
            oq = float(np.quantile(obs, kp))
            sq = float(np.quantile(sim, kp))
            ax.scatter(
                [oq],
                [sq],
                marker=mk,
                s=44,
                color=INK,
                zorder=4,
                label=kname if idx == 0 else None,
            )
            if kp >= 0.99:
                xytext, ha = (-8, 2), "right"
            else:
                xytext, ha = (6, -12), "left"
            ax.annotate(
                f"{kname} ({(sq/oq - 1)*100:+.1f}%)",
                xy=(oq, sq),
                xytext=xytext,
                textcoords="offset points",
                ha=ha,
                fontsize=8.5,
                color=INK,
            )

        ax.set_xlim(0.0, lim_hi)
        ax.set_ylim(0.0, lim_hi)
        ax.set_title(f"{TIER_TITLE.get(tier, tier)}  (n={len(obs):,})", fontsize=11, color=INK, pad=8)
        ax.set_xlabel("Observed hold-out work (s)", fontsize=10, color=INK)
        if idx == 0:
            ax.set_ylabel("Model-sampled work (s)", fontsize=10, color=INK)
        ax.tick_params(colors=MUTED, labelsize=9)

    fig.suptitle(
        "Truth Work Model vs Hold-Out Measurements (seeds 2042 + s2049, QQ p01–p99)",
        fontsize=13,
        fontweight="bold",
        color=INK,
        y=0.97,
    )
    handles, labels = axes[0].get_legend_handles_labels()
    fig.legend(
        handles,
        labels,
        loc="upper center",
        bbox_to_anchor=(0.5, 0.90),
        ncol=len(labels),
        frameon=False,
        fontsize=9.5,
    )
    fig.subplots_adjust(left=0.055, right=0.985, top=0.77, bottom=0.13, wspace=0.22)
    fig.savefig(out_path, facecolor=SURFACE)
    plt.close(fig)

    cli_lines.append(f"plot -> {out_path}")
    return "\n".join(cli_lines)


def main():
    from data import load_feature_lookup, load_work_dataset, resolve_default_stat_root, resolve_extra_asset_roots
    from report import sample_holdout_work
    from work_model import WorkModelResult, load_exported_work_model

    ap = argparse.ArgumentParser(description="Generate hold-out work QQ plot from exported sim/model/ files")
    ap.add_argument("--model-dir", type=Path, default=REPO_ROOT / "sim/model")
    ap.add_argument("--stat-root", type=Path, default=None)
    ap.add_argument("--out", type=Path, default=REPO_ROOT / "temp/figs/sim_train_qq.png")
    args = ap.parse_args()

    stat_root = args.stat_root or resolve_default_stat_root(REPO_ROOT)
    feat_map, feat_cols = load_feature_lookup(extra_asset_roots=resolve_extra_asset_roots(REPO_ROOT))
    df_all, feat_all, col_idx = load_work_dataset(stat_root, feat_map, feat_cols)
    ho_mask = df_all["split"].to_numpy(dtype=object) == "holdout"
    df_ho = df_all[ho_mask].reset_index(drop=True)
    feat_ho = feat_all[ho_mask]

    wm, res_df = load_exported_work_model(args.model_dir)
    ho_samples = sample_holdout_work(wm, res_df, df_ho, feat_ho, col_idx)
    print(make_qq_plot(ho_samples, args.out))


if __name__ == "__main__":
    main()
