#!/usr/bin/env python3
"""Multi-feature study figures that compare_plot.py cannot draw (11-21, D134 / D135).

Modes (all over the 8 fixed-site seqs = seeds 2037 + 2042 x a0.5 / a1.2 x c1 / c2, latency of status 200 only,
a label with 2+ runs = mean of its run statistics, ratio per seq, then geometric mean over seqs):
  addone   best-effort set: forward add-one curve over the full 2^4 S / A / C / P factorial (mct, stat/sitefix).
           x = number of features, every subset drawn faded, greedy path (at each step add the feature with the
           lowest geomean mean) bold, min..max over seqs as whiskers on the path.     -> <out>/best_effort_addone.png
  grid     best set: 4x4 S / A / C / P grid. Left = latency / none (diagonal = one feature, off-diagonal = the pair),
           right = pair interaction = ratio(XY) / (ratio(X) x ratio(Y)) (1 = independent, < 1 = better together,
           > 1 = overlap). Rows mean / p99.                                            -> <out>/best_set_grid.png
  policy   policy x features: latency / mct of the SAME feature set (none or SlfuAlfu), per policy, c1 / c2 panels,
           mean + p99; second figure = absolute mean seconds.        -> <out>/policy_feature_{ratio,abs}.png
  lowload  rho 0.6 vs 0.8: each set / none of the same load, side by side, + absolute mean s.
                                                                      -> <out>/low_load_{ratio,abs}.png
  highload load 0.8 / 1.2 / 1.6 (merged seqs, D129 / D130): SlfuAlfu, +P, +C, +CP; mean s and last-third queue (q3)
           per alpha (overload shows as a growing queue); geomean over c1 / c2 x 2 seeds. -> <out>/high_load.png
stdout: the numbers of every plotted value (CLI rule, kb/project/plot.md).
Usage: stat/feature_plot/study_plot.py MODE --out DIR
"""
import argparse
import itertools
import sys
import textwrap
from functools import lru_cache
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.colors as mcolors  # noqa: E402
import matplotlib.pyplot as plt  # noqa: E402
import matplotlib.ticker  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "stat"))
from latency_plot import FEATURE_STYLE, STYLE  # noqa: E402

SEEDS = (2037, 2042)
SEQS = ("a0.5_c1", "a0.5_c2", "a1.2_c1", "a1.2_c2")
INK, MUTED, GRID, SURF = "#3b3a37", "#52514e", "#e4e3df", "#fcfcfb"
NONE_COL = "#8a8984"
# factorial letters -> label parts (S = Slfu 100 MiB, A = Alfu 50 MiB / site, C = coalescing, P = prefetch 30 s)
LETTER = {"S": "Slfu", "A": "Alfu", "C": "C", "P": "P"}
FEATS = "SACP"


def label_of(letters):
    return "".join(LETTER[f] for f in FEATS if f in letters) or "none"


def short_of(letters):
    return "".join(f for f in FEATS if f in letters) or "none"


def colour(label):
    if label == "none":
        return NONE_COL
    return FEATURE_STYLE.get(label, ("#c3c2b7", False))[0]


@lru_cache(maxsize=None)
def run_stats(csv):
    """[Dishonest I/O] mean / p99 latency (s) of one run + last-third mean queue (s, by req_idx)."""
    df = pd.read_csv(csv)
    lat = df.loc[df["status"] == 200, "latency_ms"].to_numpy() / 1000
    d = df.sort_values("req_idx")
    n = len(d) // 3
    return {"mean": lat.mean(), "p50": np.percentile(lat, 50), "p90": np.percentile(lat, 90), "p99": np.percentile(lat, 99), "q3": d["queue_ms"].iloc[2 * n:].mean() / 1000,
            "fail": int((df["status"] != 200).sum())}


def cell(root, seed, seq, policy, label):
    """[Dishonest I/O] mean of the run statistics of <policy>_<label>_<n>.csv (None if no run)."""
    files = sorted((ROOT / root / f"seed{seed}" / f"run_{seq}").glob(f"{policy}_{label}_[0-9]*.csv"))
    files = [f for f in files if f.stem[len(policy) + 1:].rsplit("_", 1)[0] == label]  # mct_const_flat vs mct
    if not files:
        return None
    st = [run_stats(f) for f in files]
    return {k: float(np.mean([s[k] for s in st])) for k in st[0]} | {"runs": len(files)}


def gmean(x):
    return float(np.exp(np.mean(np.log(np.asarray(x, float)))))


def wrap(t, n):
    return "\n".join(textwrap.fill(line, n) for line in t.split("\n"))


def style_ax(ax, title=None, ylabel=None):
    if title:
        ax.set_title(title, fontsize=14, color=INK, loc="left")
    if ylabel:
        ax.set_ylabel(ylabel, fontsize=12, color=INK)
    ax.set_facecolor(SURF)
    ax.grid(axis="y", color=GRID, zorder=0)
    ax.set_axisbelow(True)
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    for side in ("left", "bottom"):
        ax.spines[side].set_color(MUTED)
    ax.tick_params(colors=MUTED, labelsize=11)


def spread(ys, gap):
    """[Honest] Label positions for sorted values ys: overlapping labels form a cluster centred on its members'
    mean, members gap apart (no label crosses another, each stays as close to its value as it can)."""
    clusters = [[y] for y in ys]
    while True:
        pos = []
        for c in clusters:
            mid = np.mean(c)
            pos.append([mid + (k - (len(c) - 1) / 2) * gap for k in range(len(c))])
        for i in range(len(clusters) - 1):
            if pos[i + 1][0] - pos[i][-1] < gap - 1e-9:
                clusters[i:i + 2] = [clusters[i] + clusters[i + 1]]
                break
        else:
            return [p for c in pos for p in c]


def log_ticks(ax, lo, hi):
    ticks = [t for t in (0.1, 0.15, 0.2, 0.3, 0.5, 0.7, 1, 1.4, 2, 3, 5, 7, 10, 15, 20) if lo / 1.3 <= t <= hi * 1.4]
    ax.set_yscale("log")
    ax.set_ylim(lo / 1.2, hi * 1.3)
    ax.set_yticks(ticks, [f"{t:g}" for t in ticks])
    ax.yaxis.set_minor_formatter(matplotlib.ticker.NullFormatter())


def finish(fig, title, foot, path, top=0.84, bottom=0.16, **adj):
    fig.suptitle(title, fontsize=18, color=INK, y=0.975)
    fig.text(0.01, 0.012, wrap(foot, int(fig.get_figwidth() * 12.5)), fontsize=10, color=MUTED)
    fig.subplots_adjust(top=top, bottom=bottom, **adj)
    fig.savefig(path, dpi=130)
    print(f"plot -> {path}")


# ---------------------------------------------------------------- factorial (addone, grid)
def factorial():
    """[Dishonest I/O] ratio[(letters, stat)] = list over 8 seqs of set / none (mct, stat/sitefix)."""
    subsets = ["".join(c) for k in range(5) for c in itertools.combinations(FEATS, k)]
    ratio = {}
    for s, q in itertools.product(SEEDS, SEQS):
        base = cell("stat/sitefix", s, q, "mct", "none")
        for sub in subsets:
            c = cell("stat/sitefix", s, q, "mct", label_of(sub))
            for st in ("mean", "p99"):
                ratio.setdefault((sub, st), []).append(c[st] / base[st])
    return subsets, ratio


def mode_addone(out):
    subsets, ratio = factorial()
    gm = {k: gmean(v) for k, v in ratio.items()}
    path = [""]
    while len(path[-1]) < 4:
        cands = ["".join(sorted(path[-1] + f, key=FEATS.index)) for f in FEATS if f not in path[-1]]
        path.append(min(cands, key=lambda c: gm[(c, "mean")]))
    print("== add-one: geomean latency / mct none over 8 seqs (min, max); greedy path by mean")
    print(f"{'set':6}{'n':>3}{'mean gm':>9}{'min':>7}{'max':>7}{'p99 gm':>9}{'min':>7}{'max':>7}  on path")
    for sub in sorted(subsets, key=lambda x: (len(x), gm[(x, 'mean')])):
        r = "".join(f"{gm[(sub, st)]:>9.2f}{min(ratio[(sub, st)]):>7.2f}{max(ratio[(sub, st)]):>7.2f}"
                    for st in ("mean", "p99"))
        print(f"{short_of(sub):6}{len(sub):>3}{r}  {'*' if sub in path else ''}")
    print("step gains (next / previous, mean): " + ", ".join(
        f"{short_of(a)} -> {short_of(b)} x{gm[(b, 'mean')] / gm[(a, 'mean')]:.2f}" for a, b in zip(path, path[1:])))
    fig, axes = plt.subplots(1, 2, figsize=(18, 7.8), facecolor=SURF, sharey=True)
    lo = min(min(v) for v in ratio.values())
    hi = max(max(v) for v in ratio.values())
    for ax, st in zip(axes, ("mean", "p99")):
        ax.axhline(1, color=INK, lw=1, ls="--", zorder=1)
        for a, b in zip(path, path[1:]):  # faded edges: from the path set to every add-one option
            for f in FEATS:
                if f in a:
                    continue
                nb = "".join(sorted(a + f, key=FEATS.index))
                ax.plot([len(a), len(nb)], [gm[(a, st)], gm[(nb, st)]], color=GRID, lw=1.4, zorder=2)
        for sub in subsets:
            on = sub in path
            lab = label_of(sub)
            ax.scatter(len(sub), gm[(sub, st)], s=150 if on else 70, zorder=4, color=colour(lab),
                       alpha=1 if on else 0.45, edgecolor=INK if on else "none", linewidth=1.2)
            if on:
                ax.vlines(len(sub), min(ratio[(sub, st)]), max(ratio[(sub, st)]), color=colour(lab), lw=2, zorder=3)
        for n in range(5):  # labels right of the dots, spread apart in log y where they would overlap
            col = sorted((s for s in subsets if len(s) == n), key=lambda s: gm[(s, st)])
            ys = spread([np.log10(gm[(s, st)]) for s in col], 0.05)
            for s, y in zip(col, ys):
                on = s in path
                y0 = np.log10(gm[(s, st)])
                if abs(y - y0) > 0.004:  # moved: thin leader from the dot to its label
                    ax.plot([n + 0.03, n + 0.12], [10 ** y0, 10 ** y], color="#b5b4ad", lw=0.8, zorder=5)
                ax.text(n + 0.13, 10 ** y, f"{short_of(s)} {gm[(s, st)]:.2f}", va="center", ha="left",
                        fontsize=11.5 if on else 10, color=INK if on else MUTED, fontweight="bold" if on else "normal",
                        zorder=6, bbox={"fc": SURF, "ec": "none", "alpha": 0.85, "pad": 0.5})
        ax.plot([len(p) for p in path], [gm[(p, st)] for p in path], color=INK, lw=2.6, zorder=3)
        style_ax(ax, f"{st} latency", "latency / mct none (geomean of 8 seqs), log")
        ax.set_xticks(range(5), ["none", "1 feature", "2 features", "3 features", "all 4"])
        ax.set_xlim(-0.3, 4.8)
        log_ticks(ax, lo, hi)
    h = [plt.Line2D([], [], color=INK, lw=2.6, marker="o", ms=10, mfc=INK, label="best-effort path (greedy: add the "
                    "feature that cuts the mean most)"),
         plt.Line2D([], [], color=GRID, lw=1.4, marker="o", ms=7, mfc="#b5b4ad", mec="none",
                    label="other subsets / add-one options (faded)"),
         plt.Line2D([], [], color=MUTED, lw=2, label="min..max over the 8 seqs (path sets)")]
    fig.legend(handles=h, loc="upper center", ncol=3, frameon=False, fontsize=12, bbox_to_anchor=(0.5, 0.915))
    finish(fig, "Best-effort feature set: add one feature at a time (mct, rho 0.8, below 1 = faster)",
           "S = segment cache Slfu 100 MiB, A = asset cache Alfu 50 MiB per site, C = request coalescing, "
           "P = merged prefetch (window 30 s, hold 30 s). Full 2^4 factorial, 16 sets x 8 fixed-site seqs "
           "(seeds 2037 + 2042 x a0.5 / a1.2 x c1 / c2), 1 run per set (none / SlfuAlfu / SlfuAlfuC / SlfuEq... = mean of "
           "2 runs), status 200 only; run-to-run noise ~2-4 % (max ~10 %). stat/sitefix; study_plot.py addone",
           out / "best_effort_addone.png", left=0.06, right=0.99, wspace=0.05)


def mode_grid(out):
    subsets, ratio = factorial()
    gm = {k: gmean(v) for k, v in ratio.items()}
    fig, axes = plt.subplots(2, 2, figsize=(15, 12.5), facecolor=SURF)
    ratio_cmap = mcolors.LinearSegmentedColormap.from_list("r", ["#3b1f5a", "#a77fc4", "#f1ecf6"])
    inter_cmap = mcolors.LinearSegmentedColormap.from_list("i", ["#1f6f8b", "#f7f6f2", "#b0306a"])
    print("== 4x4 grid: geomean over 8 seqs. ratio = set / mct none (diagonal = one feature); "
          "interaction = ratio(XY) / (ratio(X) x ratio(Y))")
    for row, st in enumerate(("mean", "p99")):
        R = np.full((4, 4), np.nan)
        I = np.full((4, 4), np.nan)
        for i, x in enumerate(FEATS):
            for j, y in enumerate(FEATS):
                if i == j:
                    R[i, j] = gm[(x, st)]
                else:
                    xy = "".join(sorted(x + y, key=FEATS.index))
                    R[i, j] = gm[(xy, st)]
                    I[i, j] = gm[(xy, st)] / (gm[(x, st)] * gm[(y, st)])
        for col, (M, cmap, norm, name) in enumerate((
                (R, ratio_cmap, mcolors.LogNorm(0.15, 1.3), "latency / none"),
                (I, inter_cmap, mcolors.TwoSlopeNorm(1, 0.6, 1.4), "interaction (1 = independent)"))):
            ax = axes[row, col]
            ax.imshow(M, cmap=cmap, norm=norm)
            for i in range(4):
                for j in range(4):
                    v = M[i, j]
                    if np.isnan(v):
                        ax.text(j, i, "-", ha="center", va="center", fontsize=14, color=MUTED)
                        continue
                    dark = (col == 0 and v < 0.45) or (col == 1 and abs(np.log(v)) > 0.25)
                    ax.text(j, i, f"{v:.2f}", ha="center", va="center", fontsize=16, fontweight="bold",
                            color=SURF if dark else INK)
            names = [f"{f} ({LETTER[f]})" if LETTER[f] != f else f for f in FEATS]
            ax.set_xticks(range(4), names, fontsize=12, color=INK)
            ax.set_yticks(range(4), names, fontsize=12, color=INK)
            ax.tick_params(length=0)
            for sp in ax.spines.values():
                sp.set_visible(False)
            ax.set_title(f"{st}: {name}", fontsize=14, color=INK, loc="left")
            print(f"-- {st} {name}\n{'':6}" + "".join(f"{f:>7}" for f in FEATS))
            for i, f in enumerate(FEATS):
                print(f"{f:6}" + "".join(f"{v:>7.2f}" if not np.isnan(v) else f"{'-':>7}" for v in M[i]))
    finish(fig, "Best feature set: which pairs work together? (mct, rho 0.8)",
           "LEFT: geomean latency / mct none over 8 seqs; diagonal = that feature alone, cell (X, Y) = X and Y on together "
           "(symmetric). RIGHT: interaction = ratio(XY) / (ratio(X) x ratio(Y)): 1 = the gains multiply (independent), "
           "> 1 (rose) = they overlap (less than the product), < 1 (blue) = better together. Noise ~2-4 % per run, so "
           "0.95-1.05 is not solid. S = Slfu 100 MiB, A = Alfu 50 MiB / site, C = coalescing, P = prefetch 30 s; "
           "8 fixed-site seqs (2037 + 2042), stat/sitefix; study_plot.py grid",
           out / "best_set_grid.png", top=0.91, bottom=0.08, left=0.07, right=0.98, hspace=0.18, wspace=0.12)


# ---------------------------------------------------------------- policy x features
POLICIES = ("mct_const_flat", "esce", "throttled2", "rr")
PSETS = ("none", "SlfuAlfu")


def mode_policy(out):
    rows = []
    for s, q in itertools.product(SEEDS, SEQS):
        for fs in PSETS:
            ref = cell("stat/sitefix", s, q, "mct", fs)
            rows.append({"seed": s, "seq": q, "policy": "mct", "set": fs, **ref})
            for p in POLICIES:
                c = cell("stat/sitefix", s, q, p, fs)
                if c:
                    rows.append({"seed": s, "seq": q, "policy": p, "set": fs, **c,
                                 "x_mean": c["mean"] / ref["mean"], "x_p99": c["p99"] / ref["p99"]})
    df = pd.DataFrame(rows)
    df["case"] = df["seq"].str[-2:]
    print("== policy x features: latency / mct of the same set, geomean over 4 seqs per case (min, max); abs = mean s")
    print(f"{'case':5}{'policy':16}{'set':10}{'n':>3}{'mean x':>8}{'min':>6}{'max':>6}{'p99 x':>8}{'min':>6}{'max':>6}"
          f"{'abs mean':>10}{'abs p99':>9}")
    for (cs, p, fs), g in df.groupby(["case", "policy", "set"], sort=False):
        xm = g["x_mean"] if p != "mct" else pd.Series([1.0])
        xp = g["x_p99"] if p != "mct" else pd.Series([1.0])
        print(f"{cs:5}{p:16}{fs:10}{len(g):>3}{gmean(xm):>8.2f}{xm.min():>6.2f}{xm.max():>6.2f}{gmean(xp):>8.2f}"
              f"{xp.min():>6.2f}{xp.max():>6.2f}{gmean(g['mean']):>10.2f}{gmean(g['p99']):>9.2f}")
    # ratio figure: rows mean / p99, cols c1 / c2
    fig, axes = plt.subplots(2, 2, figsize=(18, 11), facecolor=SURF, sharey="row")
    for r, st in enumerate(("mean", "p99")):
        sub = df[df["policy"] != "mct"]
        lo, hi = min(sub[f"x_{st}"].min(), 0.9), max(sub[f"x_{st}"].max(), 1.1)
        for c, cs in enumerate(("c1", "c2")):
            ax = axes[r, c]
            ax.axhline(1, color=INK, lw=1, ls="--", zorder=1)
            for i, p in enumerate(POLICIES):
                col = STYLE[p][0]
                for k, fs in enumerate(PSETS):
                    g = df[(df["policy"] == p) & (df["set"] == fs) & (df["case"] == cs)]
                    x = i + (-0.18 if fs == "none" else 0.18)
                    if g.empty:
                        ax.text(x, 1, "no fixed-\nsite run", ha="center", va="bottom", fontsize=9, color=MUTED)
                        continue
                    v = g[f"x_{st}"]
                    for (_, rr), yv in zip(g.iterrows(), v):
                        ax.scatter(x + (0.05 if rr.seed == 2042 else -0.05), yv, s=55, zorder=3,
                                   marker="^" if rr.seq.startswith("a1.2") else "o",
                                   facecolor=SURF if fs == "none" else col, edgecolor=col if col != "#9ec5f4" else "#5f8fc9",
                                   linewidth=1.7)
                    gv = gmean(v)
                    ax.hlines(gv, x - 0.14, x + 0.14, color=INK, lw=2.6, zorder=4)
                    ax.text(x, max(v.max(), gv) * 1.06, f"{gv:.2f}", ha="center", va="bottom", fontsize=11.5,
                            color=INK, fontweight="bold")
            style_ax(ax, f"{cs} ({'heterogeneous sites' if cs == 'c1' else 'similar sites'}): {st} latency",
                     f"latency / mct of the same set, log" if c == 0 else None)
            ax.set_xticks(range(len(POLICIES)), POLICIES)
            log_ticks(ax, lo, hi)
    h = [plt.Line2D([], [], marker="s", ls="", mfc=SURF, mec=INK, ms=10, mew=1.7, label="no feature (vs mct none)"),
         plt.Line2D([], [], marker="s", ls="", mfc=INK, mec=INK, ms=10, label="SlfuAlfu (vs mct SlfuAlfu)"),
         plt.Line2D([], [], marker="o", ls="", mfc=MUTED, mec=MUTED, label="a0.5 seq"),
         plt.Line2D([], [], marker="^", ls="", mfc=MUTED, mec=MUTED, label="a1.2 seq"),
         plt.Line2D([], [], color=INK, lw=2.6, label="geometric mean (4 seqs)")]
    fig.legend(handles=h, loc="upper center", ncol=5, frameon=False, fontsize=12, bbox_to_anchor=(0.5, 0.925))
    foot = ("Each policy vs mct with the SAME feature set: hollow = no feature (/ mct none, mean of 2 runs), filled = "
            "SlfuAlfu (/ mct SlfuAlfu, 2 runs); 1 run per policy cell; 4 seqs per case (seeds 2037 + 2042 x a0.5 / a1.2), "
            "rho 0.8, fixed site, status 200 only. rr none has no fixed-site run (pre-sitefix rr c1 hit 504). "
            "Noise ~2-4 %. stat/sitefix; study_plot.py policy")
    finish(fig, "Do caches change the policy gap? Policy vs mct, without and with SlfuAlfu", foot,
           out / "policy_feature_ratio.png", top=0.86, bottom=0.09, left=0.06, right=0.99, hspace=0.25, wspace=0.05)
    # absolute figure: mean s per policy x set, c1 / c2
    fig, axes = plt.subplots(1, 2, figsize=(18, 7.2), facecolor=SURF, sharey=True)
    allp = ("mct",) + POLICIES
    for ax, cs in zip(axes, ("c1", "c2")):
        for i, p in enumerate(allp):
            for k, fs in enumerate(PSETS):
                g = df[(df["policy"] == p) & (df["set"] == fs) & (df["case"] == cs)]
                if g.empty:
                    continue
                v = gmean(g["mean"])
                col = STYLE[p][0]
                x = i + (-0.2 if fs == "none" else 0.2)
                ax.bar(x, v, 0.38, color=SURF if fs == "none" else col, edgecolor=col if col != "#9ec5f4" else "#5f8fc9",
                       linewidth=2, hatch="//" if STYLE[p][1] else None, zorder=2)
                ax.text(x, v * 1.04, f"{v:.1f}", ha="center", va="bottom", fontsize=11, color=INK, fontweight="bold")
        style_ax(ax, f"{cs}: mean latency (geomean of 4 seqs)", "mean latency (s)" if cs == "c1" else None)
        ax.set_xticks(range(len(allp)), allp)
    h = [plt.Rectangle((0, 0), 1, 1, fc=SURF, ec=INK, lw=2, label="no feature"),
         plt.Rectangle((0, 0), 1, 1, fc=INK, label="SlfuAlfu")]
    fig.legend(handles=h, loc="upper center", ncol=2, frameon=False, fontsize=12, bbox_to_anchor=(0.5, 0.905))
    finish(fig, "Policy x features in seconds: caches shrink every policy's latency", foot.replace("ratio", "abs"),
           out / "policy_feature_abs.png", top=0.80, bottom=0.17, left=0.06, right=0.99, wspace=0.05)


# ---------------------------------------------------------------- rho 0.6 vs 0.8
LSETS = ("Slfu", "Alfu", "C", "P", "SlfuAlfu", "SlfuAlfuCP")
LOADS = (("stat/sitefix", "rho 0.8", "#104281"), ("stat/sitefix_rho0.6", "rho 0.6", "#6da7ec"))


def mode_lowload(out):
    rows = []
    for root, ln, _ in LOADS:
        for s, q in itertools.product(SEEDS, SEQS):
            base = cell(root, s, q, "mct", "none")
            for fs in ("none",) + LSETS:
                c = cell(root, s, q, "mct", fs)
                rows.append({"load": ln, "seed": s, "seq": q, "set": fs, **c,
                             "x_mean": c["mean"] / base["mean"], "x_p99": c["p99"] / base["p99"]})
    df = pd.DataFrame(rows)
    print("== low load: set / mct none of the SAME load, geomean over 8 seqs (min, max); abs = geomean mean s")
    print(f"{'set':12}{'load':9}{'mean x':>8}{'min':>6}{'max':>6}{'p99 x':>8}{'min':>6}{'max':>6}{'abs mean':>10}{'abs p99':>9}")
    for fs in ("none",) + LSETS:
        for _, ln, _ in LOADS:
            g = df[(df["set"] == fs) & (df["load"] == ln)]
            print(f"{fs:12}{ln:9}{gmean(g.x_mean):>8.2f}{g.x_mean.min():>6.2f}{g.x_mean.max():>6.2f}{gmean(g.x_p99):>8.2f}"
                  f"{g.x_p99.min():>6.2f}{g.x_p99.max():>6.2f}{gmean(g['mean']):>10.2f}{gmean(g['p99']):>9.2f}")
    foot = ("rho 0.6 = 8 new seqs (same seeds 2037 + 2042, a0.5 / a1.2, c1 / c2; 208-230 req vs 281-313 at 0.8; NOT a "
            "thinned 0.8 set -> compare sets, not seq by seq). mct, fixed site, 1 run per set (none = mean of 2 runs at "
            "both loads), status 200 only. Hit rates unchanged (seg ~0.23, asset ~0.62-0.66). stat/sitefix + "
            "stat/sitefix_rho0.6; study_plot.py lowload")
    for kind in ("ratio", "abs"):
        fig, axes = plt.subplots(1, 2, figsize=(18, 7.4), facecolor=SURF, sharey=True)
        sets = LSETS if kind == "ratio" else ("none",) + LSETS
        vals = []
        for ax, st in zip(axes, ("mean", "p99")):
            if kind == "ratio":
                ax.axhline(1, color=INK, lw=1, ls="--", zorder=1)
            for i, fs in enumerate(sets):
                for k, (_, ln, lc) in enumerate(LOADS):
                    g = df[(df["set"] == fs) & (df["load"] == ln)]
                    v = g[f"x_{st}"] if kind == "ratio" else g[st]
                    gv = gmean(v)
                    vals += [v.min(), v.max()]
                    x = i + (-0.2 if k == 0 else 0.2)
                    ax.bar(x, gv, 0.38, color=lc, edgecolor=colour(fs), linewidth=2.2, zorder=2)
                    if kind == "ratio":
                        ax.vlines(x, v.min(), v.max(), color=INK, lw=1.2, zorder=3)
                    ax.text(x, (v.max() if kind == "ratio" else gv) * 1.05, f"{gv:.2f}" if kind == "ratio" else f"{gv:.1f}",
                            ha="center", va="bottom", fontsize=10.5, color=INK, fontweight="bold")
            style_ax(ax, f"{st} latency", ("latency / mct none of the same load, log" if kind == "ratio"
                                           else "latency (s), geomean of 8 seqs") if st == "mean" else None)
            ax.set_xticks(range(len(sets)), sets)
            for t, fs in zip(ax.get_xticklabels(), sets):
                t.set_color(colour(fs))
                t.set_fontweight("bold")
        for ax in axes:
            if kind == "ratio":
                log_ticks(ax, min(vals), max(vals + [1.2]))
        h = [plt.Rectangle((0, 0), 1, 1, fc=lc, label=ln) for _, ln, lc in LOADS]
        if kind == "ratio":
            h.append(plt.Line2D([], [], color=INK, lw=1.2, label="min..max over the 8 seqs"))
        fig.legend(handles=h, loc="upper center", ncol=len(h), frameon=False, fontsize=12, bbox_to_anchor=(0.5, 0.905))
        title = ("Low load: every feature gain shrinks at rho 0.6, the ranking stays (below 1 = faster)" if kind == "ratio"
                 else "Low load in seconds: none halves at rho 0.6, the cache sets barely move")
        finish(fig, title, foot, out / f"low_load_{kind}.png", top=0.80, bottom=0.17, left=0.06, right=0.99, wspace=0.05)


# ---------------------------------------------------------------- load 0.8 / 1.2 / 1.6
HSETS = ("SlfuAlfu", "SlfuAlfuP", "SlfuAlfuC", "SlfuAlfuCP")
HLOADS = ((0.8, "stat/sitefix"), (1.2, "stat/load1.2"), (1.6, "stat/load1.6"))


def mode_highload(out):
    rows = []
    for L, root in HLOADS:
        for s, q in itertools.product(SEEDS, SEQS):
            for fs in HSETS:
                c = cell(root, s, q, "mct", fs)
                rows.append({"load": L, "seed": s, "seq": q, "alpha": q[:4], "set": fs, **c})
    df = pd.DataFrame(rows)
    sa = df[df["set"] == "SlfuAlfu"].set_index(["load", "seed", "seq"])["mean"]
    df["x_sa"] = [r["mean"] / sa[(r.load, r.seed, r.seq)] for _, r in df.iterrows()]
    print("== high load, ALL 8 seqs (plotted): geomean mean / p99 (s), x SA = mean / SlfuAlfu same load + seq (geomean), "
          "q3 = mean last-third queue (s)")
    print(f"{'load':>5} {'set':12}{'mean':>8}{'p99':>8}{'x SA':>7}{'q3':>8}{'fail':>5}")
    for (L, fs), g in df.groupby(["load", "set"], sort=False):
        print(f"{L:>5} {fs:12}{gmean(g['mean']):>8.2f}{gmean(g['p99']):>8.2f}{gmean(g['x_sa']):>7.2f}"
              f"{g['q3'].mean():>8.2f}{int(g['fail'].sum()):>5}")
    print("-- same per alpha (not plotted; a1.2 = the overloaded half at 1.6)")
    print(f"{'alpha':6}{'load':>5} {'set':12}{'mean':>8}{'p99':>8}{'x SA':>7}{'q3':>8}")
    for (al, L, fs), g in df.groupby(["alpha", "load", "set"], sort=False):
        print(f"{al:6}{L:>5} {fs:12}{gmean(g['mean']):>8.2f}{gmean(g['p99']):>8.2f}{gmean(g['x_sa']):>7.2f}"
              f"{g['q3'].mean():>8.2f}")
    print("-- PLOTTED: arithmetic mean over ALL 8 seqs (s) of mean / p50 / p90 / p99 (high_load.png = mean + p99, "
          "high_load_p50_p90.png = p50 + p90)")
    for (L, fs), g in df.groupby(["load", "set"], sort=False):
        print(f"{L:>5} {fs:12}" + "".join(f"{g[k].mean():>8.2f}" for k in ("mean", "p50", "p90", "p99")))
    foot = ("Bars = ARITHMETIC mean over 8 fixed-site seqs (not geomean: a P set's p50 is ~0.01 s on some seqs) (seeds 2037 + 2042 x a0.5 / a1.2 x c1 / c2). 0.8 = the sets' own "
            "fixed-site runs (mean of 2 runs where they exist); 1.2 / 1.6 = base 0.8 seq + partner seqs merged (D130), 1 run "
            "each. CAVEAT: one partner seq per load -> measured load varies (1.2 -> 0.98-1.51, 1.6 -> 1.30-2.19); at 1.6 "
            "only the a1.2 seqs are overloaded (per-alpha numbers in stdout). mct, status 200 only. stat/sitefix + "
            "stat/load1.2 + stat/load1.6; study_plot.py highload")
    for stats, name, title, extra in (
            (("mean", "p99"), "high_load.png", "Load 0.8 -> 1.6: the cache sets slow down with load; with C it rises least", ""),
            (("p50", "p90"), "high_load_p50_p90.png", "Load 0.8 -> 1.6: median and p90 latency per feature set",
             "\nP sets: p50 is ~0.01 s on seqs where the segment cache + ready prefetches serve over half the requests, 3-38 s on the "
             "others; the bar is their mean.")):
        fig, axes = plt.subplots(1, 2, figsize=(18, 7.4), facecolor=SURF)
        w = 0.2
        for ax, st in zip(axes, stats):
            for i, (L, _) in enumerate(HLOADS):
                for k, fs in enumerate(HSETS):
                    v = df[(df["load"] == L) & (df["set"] == fs)][st].mean()  # seconds: arithmetic (p50 can be ~0)
                    x = i + (k - 1.5) * w
                    ax.bar(x, v, w * 0.9, color=colour(fs), zorder=2, label=fs if (st, i) == (stats[0], 0) else None)
                    ax.text(x, v * 1.01 + 0.2, f"{v:.1f}", ha="center", va="bottom", fontsize=10.5, color=INK,
                            fontweight="bold")
            style_ax(ax, f"{st} latency", f"{st} latency (s), mean of 8 seqs")
            ax.set_xticks(range(len(HLOADS)), [f"load {L}" for L, _ in HLOADS], fontsize=13)
            ax.set_ylim(0, ax.get_ylim()[1] * 1.06)
        fig.legend(loc="upper center", ncol=4, frameon=False, fontsize=13, bbox_to_anchor=(0.5, 0.905))
        finish(fig, title, foot + extra, out / name, top=0.80, bottom=0.17, left=0.06, right=0.99, wspace=0.12)


# ---------------------------------------------------------------- 1 h long runs (D125 / D127)
LONG_ROOT = "stat/long3600/seed2037"
LONG_CASES = {"c1": "c1 = heterogeneous sites, 1773 requests", "c2": "c2 = similar sites, 1676 requests"}
LONG_RUNS = (("mct", "none"), ("throttled2", "none"), ("mct", "SlfuAlfu"), ("mct", "SlfuAlfuC"), ("mct", "SlfuAlfuP"),
             ("mct", "SlfuAlfuCP"), ("mct", "SlfuAlfuPSC11"))  # c1 C / P added 11-22 (D138), c2 all 11-22
LONG_BIN_S = 300


def long_name(pol, fs):
    return f"{pol} none" if fs == "none" else fs


def long_colour(pol, fs):
    return STYLE[pol][0] if fs == "none" else colour(fs)


def mode_long(out):
    for case in LONG_CASES:  # one set of figures per site case (11-22: c2 long runs, D138)
        mode_long_case(out, case)


def mode_long_case(out, case):
    LONG_DIR = f"{LONG_ROOT}/run_a1.2_{case}"
    runs = {}
    for pol, fs in LONG_RUNS:
        d = pd.read_csv(ROOT / LONG_DIR / f"{pol}_{fs}_1.csv")
        d = d[d["status"] == 200].copy()
        d["t"] = d["sched_ms"] / 1000
        d["lat"] = d["latency_ms"] / 1000
        d["src"] = d["worker"].astype(str).str.split(":").str[0]
        d["bin"] = (d["t"] // LONG_BIN_S).astype(int)
        runs[(pol, fs)] = d
    ref = runs[("mct", "none")]["lat"].mean()
    print(f"== 1 h long runs ({LONG_DIR}, 1 run each): whole run + first 10 min vs after 10 min (s); x = mean / mct none")
    print(f"{'run':16}{'n':>6}{'mean':>8}{'p50':>8}{'p90':>8}{'p99':>8}{'x none':>8}{'mean<600s':>11}{'mean>600s':>11}"
          f"{'seg hit<600':>12}{'seg hit>600':>12}{'no-site>600':>12}")
    for (pol, fs), d in runs.items():
        a, b = d[d["t"] < 600], d[d["t"] >= 600]
        print(f"{long_name(pol, fs):16}{len(d):>6}{d.lat.mean():>8.2f}" + "".join(f"{d.lat.quantile(q):>8.2f}" for q in (.5, .9, .99))
              + f"{d.lat.mean() / ref:>8.2f}{a.lat.mean():>11.2f}{b.lat.mean():>11.2f}{(a.src == 'cache').mean():>12.2f}"
              f"{(b.src == 'cache').mean():>12.2f}{b.src.isin(['cache', 'coalesce', 'prefetch']).mean():>12.2f}")
    print(f"-- per {LONG_BIN_S} s bin (by send time): mean latency s | segment-cache hit share")
    for (pol, fs), d in runs.items():
        g = d.groupby("bin")
        print(f"{long_name(pol, fs):16}" + " ".join(f"{v:6.1f}" for v in g["lat"].mean())
              + "  |  " + " ".join(f"{v:4.2f}" for v in g["src"].apply(lambda s: (s == "cache").mean())))
    # figure 1: over time
    fig, axes = plt.subplots(2, 1, figsize=(17, 11), facecolor=SURF, sharex=True,
                             gridspec_kw={"height_ratios": [1.6, 1]})
    for (pol, fs), d in runs.items():
        g = d.groupby("bin")
        x = (g["t"].min().index + 0.5) * LONG_BIN_S / 60
        col = long_colour(pol, fs)
        ls = "--" if STYLE[pol][1] or pol != "mct" else "-"
        axes[0].plot(x, g["lat"].mean(), color=col, lw=2.6, marker="o", ms=6, ls=ls, label=long_name(pol, fs))
        if fs != "none":
            axes[1].plot(x, g["src"].apply(lambda s: (s == "cache").mean()), color=col, lw=2.6, marker="o", ms=6)
    for ax in axes:
        ax.axvline(10, color=MUTED, lw=1.2, ls=":")
    axes[0].set_yscale("log")
    tk = [1, 2, 3, 5, 7, 10, 20, 30, 50, 70, 100]
    lo = min(d.groupby("bin")["lat"].mean().min() for d in runs.values())
    hi = max(d.groupby("bin")["lat"].mean().max() for d in runs.values())
    axes[0].set_yticks([v for v in tk if lo / 1.2 <= v <= hi * 1.2], [f"{v:g}" for v in tk if lo / 1.2 <= v <= hi * 1.2])
    axes[0].yaxis.set_minor_formatter(matplotlib.ticker.NullFormatter())
    axes[0].text(10.4, hi, "10-min runs end here", color=MUTED, fontsize=11, va="top")
    style_ax(axes[0], f"mean latency of the requests sent in each {LONG_BIN_S // 60}-min window", "mean latency (s), log")
    style_ax(axes[1], "segment-cache hit share per window (cache sets only)", "hit share")
    axes[1].set_ylim(0, None)
    axes[1].yaxis.set_major_formatter(matplotlib.ticker.PercentFormatter(1.0, decimals=0))
    axes[1].set_xlabel("time since start (min)", fontsize=12, color=INK)
    axes[1].set_xticks(range(0, 61, 5))
    fig.legend(*axes[0].get_legend_handles_labels(), loc="upper center", ncol=7, frameon=False, fontsize=12,
               bbox_to_anchor=(0.5, 0.94))
    foot = (f"One ~3600 s sequence (seed 2037, {LONG_CASES[case]}, a1.2, rho 0.8), 1 run per line, "
            "fixed site, status 200 only; window = by send time. Long runs are the simulator's baseline (D125 / D127), not "
            "a main experiment: 1 seq, 1 run -> no noise estimate. stat/long3600; study_plot.py long")
    finish(fig, f"1 h runs over time ({case}): does the system settle after the 10-min point?", foot,
           out / f"long_run_time_{case}.png", top=0.87, bottom=0.1, left=0.07, right=0.98, hspace=0.12)
    # figure 2: whole-run statistics, linear bars
    fig, ax = plt.subplots(figsize=(16, 7.2), facecolor=SURF)
    stats = (("mean", None), ("p50", .5), ("p90", .9), ("p99", .99))
    w = 0.8 / len(runs)
    for k, ((pol, fs), d) in enumerate(runs.items()):
        for i, (nm, q) in enumerate(stats):
            v = d.lat.mean() if q is None else d.lat.quantile(q)
            x = i + (k - (len(runs) - 1) / 2) * w
            ax.bar(x, v, w * 0.9, color=long_colour(pol, fs), hatch="//" if pol != "mct" else None, edgecolor=SURF,
                   zorder=2, label=long_name(pol, fs) if i == 0 else None)
            ax.text(x, v + 1.5, f"{v:.1f}" if v < 100 else f"{v:.0f}", ha="center", va="bottom", fontsize=8.5, color=INK,
                    fontweight="bold")
    style_ax(ax, None, "latency (s)")
    ax.set_xticks(range(len(stats)), [nm for nm, _ in stats], fontsize=13)
    fig.legend(loc="upper center", ncol=7, frameon=False, fontsize=12, bbox_to_anchor=(0.5, 0.9))
    finish(fig, f"1 h runs ({case}): whole-run latency per set", foot, out / f"long_run_stats_{case}.png", top=0.8, bottom=0.16,
           left=0.06, right=0.99)
    # figure 3 (user 11-21): 10-min runs vs 60-min runs
    views = (("10-min run (own 600 s seq, same seed / case / alpha)", "#b5b4ad", None),
             ("1 h run: first 10 min", "#7d7c76", None), ("1 h run: whole 60 min", INK, None))
    vals = {}
    for (pol, fs), d in runs.items():
        short_run = cell("stat/sitefix", 2037, f"a1.2_{case}", pol, fs)
        first = d[d["t"] < 600]["lat"]
        vals[(pol, fs)] = [(short_run["mean"], short_run["p99"], short_run["runs"]),
                           (first.mean(), first.quantile(.99), 1), (d.lat.mean(), d.lat.quantile(.99), 1)]
    print(f"== 10 min vs 60 min ({case}, s): 10-min run (stat/sitefix seed 2037 a1.2 {case}, mean of its runs) | 1 h first 600 s | 1 h whole; "
          "x none = mean / mct none of the same view")
    print(f"{'run':16}" + "".join(f"{v:>30}" for v in ("10-min run mean p99 x", "1h first10 mean p99 x", "1h whole mean p99 x")))
    nref = vals[("mct", "none")]
    for key, v in vals.items():
        print(f"{long_name(*key):16}" + "".join(f"{m:>12.2f}{q:>9.2f}{m / nref[j][0]:>9.2f}" for j, (m, q, _) in enumerate(v)))
    fig, axes = plt.subplots(1, 3, figsize=(21, 7.4), facecolor=SURF)
    w = 0.26
    for ax, (st, idx) in zip(axes, (("mean", 0), ("p99", 1), ("mean / mct none", None))):
        for i, key in enumerate(runs):
            for j, (vn, vc, _) in enumerate(views):
                v = vals[key][j][0] / nref[j][0] if idx is None else vals[key][j][idx]
                x = i + (j - 1) * w
                ax.bar(x, v, w * 0.9, color=vc, zorder=2, label=vn if (i, st) == (0, "mean") else None)
                if idx is None and key == ("mct", "none"):
                    continue  # = 1 by definition, labels would overlap
                ax.text(x, v + (0.01 if idx is None else 1), f"{v:.2f}" if idx is None else f"{v:.0f}" if v >= 10 else f"{v:.1f}",
                        ha="center", va="bottom", fontsize=9, color=INK, fontweight="bold")
        style_ax(ax, f"{st} latency" if idx is not None else "mean latency / mct none of the same view",
                 "latency (s)" if idx is not None else "ratio (below 1 = faster)")
        ax.set_xticks(range(len(runs)), [long_name(*k).replace(" ", "\n") for k in runs], fontsize=11)
        for tl, k in zip(ax.get_xticklabels(), runs):
            tl.set_color(long_colour(*k))
            tl.set_fontweight("bold")
        if idx is None:
            ax.axhline(1, color=INK, lw=1, ls="--", zorder=1)
    fig.legend(loc="upper center", ncol=3, frameon=False, fontsize=13, bbox_to_anchor=(0.5, 0.905))
    finish(fig, f"10-min runs vs 60-min runs ({case}): the short runs understate how bad 'none' gets",
           f"10-min run = stat/sitefix seed 2037 a1.2 {case} (600 s seq; mean of its runs: none / SlfuAlfu / SlfuAlfuC / SlfuAlfuPSC11 2, others 1). "
           "1 h run = stat/long3600 (3600 s seq, same seed / case / alpha but a different request stream), 1 run each; "
           "'first 10 min' = its requests sent before 600 s. status 200 only. study_plot.py long",
           out / f"long_run_10_vs_60_{case}.png", top=0.8, bottom=0.2, left=0.05, right=0.99, wspace=0.16)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("mode", choices=("addone", "grid", "policy", "lowload", "highload", "long"))
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    {"addone": mode_addone, "grid": mode_grid, "policy": mode_policy, "lowload": mode_lowload,
     "highload": mode_highload, "long": mode_long}[a.mode](out)


if __name__ == "__main__":
    main()
