#!/usr/bin/env python3
"""Compare a few mct feature labels against ONE baseline label over a set of sequences (11-10).

Made for two 11-10 run sets that do not fit feature_summary.py (other root / other baseline):
  ideal PSC show (fake):  --root stat/psc_ideal --seeds 2037 --base none
                          --labels Slfu SlfuAlfu PSC11 AlfuPSC11 --name psc_ideal --fake
  P under low load (BBC): --root stat/sitefix --seeds 2037 2042 --base SlfuAlfu
                          --labels SlfuAlfuP SlfuAlfuCP --name p_lowload
The baseline must have 2 runs per sequence (mct_<base>_1 / _2): its mean is the reference (1.0) and each
of its runs is also drawn on its own, so the run-to-run noise is visible next to the features.

Usage: stat/feature_plot/compare_plot.py --root R --seeds S.. --base B --labels L.. --name N [--fake] [--out DIR]
Output (default temp/figs/<name>/):
  <name>_ratio.png  2 panels (mean, p99): latency / baseline mean per sequence (dots), geometric mean (bar
                    + value), grey band = mean noise of the 2 baseline runs. Log y.
  <name>_where.png  stacked mean time per request (all requests, s; mean over sequences): site queue /
                    central wait / work / asset + net / follower wait, total above, black line = queue per
                    site render (q_render, feature_detail_plot).
stdout: per-sequence table (mean p50 p90 p99, ratio, parts, q_render, prefetch read %), geomean table,
parts table (CLI rule, kb/project/plot.md).
"""
import argparse
import textwrap
import sys
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import matplotlib.ticker  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "stat" / "feature_plot"))
sys.path.insert(0, str(ROOT / "stat"))
from feature_detail_plot import PARTS, run_metrics  # noqa: E402
from latency_plot import FEATURE_STYLE  # noqa: E402

SEQS = ("a0.5_c1", "a0.5_c2", "a1.2_c1", "a1.2_c2")
INK, MUTED, GRID, SURF = "#3b3a37", "#52514e", "#e4e3df", "#fcfcfb"
BASE_RUN_COL = ("#8a8984", "#b5b4ad")  # baseline run 1 / run 2 (neutral grey: noise reference)
FAKE = "IDEAL-WORLD (FAKE) SHOW - not a realistic workload (D95 / D107)"


def scan(root, seeds, labels):
    """[Dishonest I/O] One row per run file mct_<label>_<n>.csv: latency stats + parts + metrics."""
    rows = []
    for s in seeds:
        for q in SEQS:
            d = ROOT / root / f"seed{s}" / f"run_{q}"
            for lab in labels:
                for csv in sorted(d.glob(f"mct_{lab}_[0-9]*.csv")):
                    if not csv.stem.rsplit("_", 1)[1].isdigit():  # bad run renamed *_e (batch_run.md), skip (11-21)
                        continue
                    df = pd.read_csv(csv)
                    lat = df.loc[df["status"] == 200, "latency_ms"].to_numpy() / 1000
                    met = run_metrics(csv)
                    rows.append({
                        "seed": s, "seq": q, "label": lab, "run": int(csv.stem.rsplit("_", 1)[1]),
                        "fail": int((df["status"] != 200).sum()), "mean": lat.mean(),
                        **{f"p{p}": np.percentile(lat, p) for p in (50, 90, 99)},
                        **{c: met[f"all_{c}"] for c, *_ in PARTS},
                        "q_render": met.get("q_render", np.nan),
                        "pf_issue": met.get("pf_issue", 0), "pf_read": met.get("pf_read", 0),
                    })
    return pd.DataFrame(rows)


def columns(runs, base, labels):
    """[Honest] Display columns: (key, tick, colour, rows). Baseline run 1 / run 2 first, then features
    (several runs of a feature -> mean of the run statistics)."""
    cols = []
    for k in (1, 2):
        g = runs[(runs["label"] == base) & (runs["run"] == k)]
        cols.append((f"{base}_{k}", f"{base} run {k}", BASE_RUN_COL[k - 1], g))
    for lab in labels:
        g = runs[runs["label"] == lab].groupby(["seed", "seq"]).mean(numeric_only=True).reset_index()
        cols.append((lab, lab, FEATURE_STYLE.get(lab, ("#c3c2b7", False))[0], g))
    return cols


def wrap(t, n):
    return "\n".join(textwrap.fill(line, n) for line in t.split("\n"))


def gmean(x):
    return float(np.exp(np.mean(np.log(np.asarray(x, float)))))


def style_ax(ax, title=None, ylabel=None):
    if title:
        ax.set_title(title, fontsize=15, color=INK, loc="left")
    if ylabel:
        ax.set_ylabel(ylabel, fontsize=13, color=INK)
    ax.set_facecolor(SURF)
    ax.grid(axis="y", color=GRID, zorder=0)
    ax.set_axisbelow(True)
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    for side in ("left", "bottom"):
        ax.spines[side].set_color(MUTED)
    ax.tick_params(colors=MUTED, labelsize=12)


def ref_of(runs, base):
    """[Honest] Baseline reference per (seed, seq): mean of its run statistics."""
    return runs[runs["label"] == base].groupby(["seed", "seq"]).mean(numeric_only=True)


def plot_ratio(runs, base, labels, a, out):
    ref = ref_of(runs, base)
    cols = columns(runs, base, labels)
    nseq = len(ref)
    fig, axes = plt.subplots(1, 2, figsize=(18, 7.5), facecolor=SURF, sharey=True)
    table = {}
    lo, hi = 1.0, 1.0
    for ax, st in zip(axes, ("mean", "p99")):
        b1 = runs[(runs["label"] == base) & (runs["run"] == 1)].set_index(["seed", "seq"])[st]
        b2 = runs[(runs["label"] == base) & (runs["run"] == 2)].set_index(["seed", "seq"])[st]
        band = float(np.exp(np.abs(np.log(b1 / b2)).mean() / 2))  # each run vs the mean of the two
        ax.axhspan(1 / band, band, color=GRID, zorder=0)
        ax.axhline(1, color=INK, linewidth=1, linestyle="--", zorder=1)
        for i, (key, _, col, g) in enumerate(cols):
            r = g.set_index(["seed", "seq"])[st] / ref[st]
            for (s, q), v in r.items():
                a12, c2 = q.startswith("a1.2"), q.endswith("c2")
                off = (-0.15 if not a12 else 0.15) + (0.05 if s == 2042 else -0.05 if len(a.seeds) > 1 else 0)
                ax.scatter(i + off, v, marker="^" if a12 else "o", s=60, zorder=3,
                           facecolor=SURF if c2 else col, edgecolor=col, linewidth=1.7)
            gm = gmean(r)
            lo, hi = min(lo, r.min()), max(hi, r.max())
            table.setdefault(key, []).extend([gm, r.min(), r.max()])
            ax.hlines(gm, i - 0.32, i + 0.32, color=INK, linewidth=2.6, zorder=4)
            ax.text(i, max(r.max(), gm) * 1.05, f"{gm:.2f}", ha="center", va="bottom",
                    fontsize=12, color=INK, fontweight="bold")
        ax.axvline(1.5, color=MUTED, linewidth=1, linestyle=":")
        style_ax(ax, f"{st} latency", f"latency / {base} (mean of 2 runs), log")
        ax.set_xticks(range(len(cols)), [c[1] for c in cols], rotation=20, ha="right")
    ticks = [t for t in (0.05, 0.07, 0.1, 0.15, 0.2, 0.3, 0.5, 0.7, 1, 1.4, 2) if lo / 1.3 <= t <= hi * 1.4]
    for ax in axes:
        ax.set_yscale("log")
        ax.set_ylim(lo / 1.25, hi * 1.35)
        ax.set_yticks(ticks, [f"{t:g}" for t in ticks])
        ax.yaxis.set_minor_formatter(matplotlib.ticker.NullFormatter())
    print(f"\n== ratio: latency / {base} mean of 2 runs, per sequence; geomean over {nseq} seqs (min, max)")
    print(f"{'column':14}" + "".join(f"{s + ' gm':>9}{s + ' min':>9}{s + ' max':>9}" for s in ("mean", "p99")))
    for k, v in table.items():
        print(f"{k:14}" + "".join(f"{y:>9.2f}" for y in v))
    h = [
        plt.Line2D([], [], marker="o", ls="", mfc=INK, mec=INK, label="a0.5 c1"),
        plt.Line2D([], [], marker="o", ls="", mfc=SURF, mec=INK, label="a0.5 c2"),
        plt.Line2D([], [], marker="^", ls="", mfc=INK, mec=INK, label="a1.2 c1"),
        plt.Line2D([], [], marker="^", ls="", mfc=SURF, mec=INK, label="a1.2 c2"),
        plt.Line2D([], [], color=INK, lw=2.6, label=f"geometric mean ({nseq} seqs)"),
        plt.Rectangle((0, 0), 1, 1, color=GRID, label=f"noise: {base} run 1 vs run 2"),
    ]
    fig.legend(handles=h, loc="upper center", ncol=6, frameon=False, fontsize=12, bbox_to_anchor=(0.5, 0.905))
    fig.suptitle(a.title, fontsize=19, color="#c0392b" if a.fake else INK, y=0.975)
    fig.text(0.01, 0.015, wrap(a.foot, 210), fontsize=10.5, color=MUTED)
    fig.subplots_adjust(left=0.06, right=0.99, top=0.80, bottom=0.22, wspace=0.05)
    p = out / f"{a.name}_ratio.png"
    fig.savefig(p, dpi=130)
    print(f"plot -> {p}")


def plot_where(runs, base, labels, a, out):
    cols = columns(runs, base, labels)
    parts = [p for p in PARTS if any(g[p[0]].fillna(0).abs().sum() > 0 for *_, g in cols)]
    fig, ax = plt.subplots(figsize=(max(10, 2 * len(cols) + 4), 7.5), facecolor=SURF)
    print(f"\n== where: mean time per request (all requests, s), mean over sequences; q_render = queue per site render")
    print(f"{'column':14}" + "".join(f"{lab.split(' (')[0]:>14}" for _, lab, *_ in parts) + f"{'total':>9}{'q_render':>10}")
    tops = []
    big = max(sum(g[c].fillna(0).mean() for c, *_ in parts) for *_, g in cols)  # tallest bar, s
    for i, (key, tk, col, g) in enumerate(cols):
        bottom = 0.0
        vals = [g[c].fillna(0).mean() for c, *_ in parts]
        for (c, lab, pc, hat), v in zip(parts, vals):
            ax.bar(i, v, 0.62, bottom=bottom, color=pc, hatch=hat, edgecolor=SURF,
                   label=lab if i == 0 else None, zorder=2)
            if v > 0.045 * big:  # label only segments tall enough to hold the text
                ax.text(i, bottom + v / 2, f"{v:.1f}", ha="center", va="center", fontsize=10,
                        color=SURF if c != "wait" else INK)
            bottom += v
        qr = g["q_render"].mean()
        ax.hlines(qr, i - 0.36, i + 0.36, color="black", linewidth=2.2, zorder=5,
                  label="queue per site render" if i == 0 else None)
        tops.append(max(bottom, qr))
        ax.text(i, max(bottom, qr) * 1.02 + 0.2, f"{bottom:.1f} s", ha="center", va="bottom",
                fontsize=12, color=INK, fontweight="bold")
        print(f"{key:14}" + "".join(f"{v:>14.2f}" for v in vals) + f"{bottom:>9.2f}{qr:>10.2f}")
    ax.axvline(1.5, color=MUTED, linewidth=1, linestyle=":")
    ax.set_ylim(0, max(tops) * 1.15)
    ax.set_xticks(range(len(cols)), [c[1] for c in cols], rotation=15, ha="right")
    for t, (*_, col, _g) in zip(ax.get_xticklabels(), cols):
        t.set_color(col)
        t.set_fontweight("bold")
    style_ax(ax, None, "mean time per request (s)")
    ax.legend(loc="upper center", ncol=len(parts) + 1, frameon=False, fontsize=11, bbox_to_anchor=(0.5, 1.1))
    fig.suptitle(a.where_title, fontsize=17, color="#c0392b" if a.fake else INK, y=0.975)
    fig.text(0.01, 0.015, wrap(a.where_foot, int(fig.get_figwidth() * 11)), fontsize=10, color=MUTED)
    fig.subplots_adjust(left=0.07, right=0.99, top=0.82, bottom=0.23)
    p = out / f"{a.name}_where.png"
    fig.savefig(p, dpi=130)
    print(f"plot -> {p}")


def per_seq_table(runs, base):
    ref = ref_of(runs, base)
    print(f"== per sequence (s; x = mean / {base} mean of 2 runs; parts s/req; pf read = prefetch renders read / issued)")
    print(f"{'seq':16}{'column':14}{'mean':>7}{'p50':>7}{'p90':>7}{'p99':>7}{'x':>6}{'queue':>7}{'work':>7}{'asset':>7}"
          f"{'follow':>7}{'q_rend':>7}{'pf read':>9}{'fail':>5}")
    for (s, q), g in runs.groupby(["seed", "seq"]):
        for _, r in g.sort_values(["label", "run"]).iterrows():
            pf = f"{r.pf_read}/{r.pf_issue}" if r.pf_issue else "-"
            print(f"{s} {q:11}{r.label + '_' + str(r.run):14}{r['mean']:>7.2f}{r.p50:>7.2f}{r.p90:>7.2f}{r.p99:>7.2f}"
                  f"{r['mean'] / ref.loc[(s, q), 'mean']:>6.2f}{r.site_queue + r.wait:>7.2f}{r.work:>7.2f}"
                  f"{r.asset_net:>7.2f}{(r.follow if r.follow == r.follow else 0):>7.2f}{r.q_render:>7.2f}{pf:>9}{r.fail:>5}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", required=True)
    ap.add_argument("--seeds", type=int, nargs="+", required=True)
    ap.add_argument("--base", required=True)
    ap.add_argument("--labels", nargs="+", required=True)
    ap.add_argument("--name", required=True)
    ap.add_argument("--fake", action="store_true", help="ideal-world fake show: red title + fake note")
    ap.add_argument("--title", default=None)
    ap.add_argument("--where-title", default=None)
    ap.add_argument("--foot", default="")
    ap.add_argument("--out", default=None)
    a = ap.parse_args()
    out = Path(a.out) if a.out else ROOT / "temp" / "figs" / a.name
    out.mkdir(parents=True, exist_ok=True)
    runs = scan(a.root, a.seeds, [a.base] + a.labels)
    nseq = runs.groupby(["seed", "seq"]).ngroups
    print(f"runs: {len(runs)} from {a.root} seeds {a.seeds} ({nseq} seqs), failed requests {runs['fail'].sum()}")
    fake = (FAKE + ". ") if a.fake else ""
    a.title = a.title or f"mct + feature vs mct + {a.base}: latency per sequence (below 1 = faster)"
    a.where_title = a.where_title or f"Where the time goes: mct + {a.base} vs features (mean of {nseq} sequences)"
    if a.fake:
        a.title, a.where_title = f"{a.title}\n{FAKE}", f"{a.where_title}\n{FAKE}"
    a.foot = (fake + a.foot + f"\n{a.root} seeds {', '.join(map(str, a.seeds))} x 4 seqs; {a.base} = 2 runs per seq "
              f"(reference = their mean, each run also drawn = noise), features 1 run per seq; status 200 only; "
              f"compare_plot.py")
    a.where_foot = (fake + "all requests (segment hit = 0 s, C / P follower = its whole latency as follower wait); "
                    "black line = queue per SITE RENDER (site queue + central wait of renders that ran / renders)"
                    f"\n{a.root} seeds {', '.join(map(str, a.seeds))} x 4 seqs, mean over sequences; compare_plot.py")
    per_seq_table(runs, a.base)
    plot_ratio(runs, a.base, a.labels, a, out)
    plot_where(runs, a.base, a.labels, a, out)


if __name__ == "__main__":
    main()
