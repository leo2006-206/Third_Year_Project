"""Shared code of segment_plot.py / asset_plot.py / coalesce_plot.py: mct with no feature vs mct + the feature's labels.

Left panel: each latency part as % of the no-feature run (no feature = 100 %): queue (site queue +
central wait), work, asset + net, and the total (without body). Below 100 % = the feature removed
that much, above = it added. Right panel: mean time per request stacked (site queue, central wait,
work, asset + net), as stat/latency_detail_plot.py. Bottom line: per feature, cache hits / misses
and hit ratio (segment: requests, B also hits per bin; asset: file fetches, all sites summed;
coalesce: followers = requests served by an in-flight render, prefetches issued / read, site renders). All requests (status 200) count; a segment
cache hit counts 0 s in every part. Numbers = mean over the runs of each bar (feature_detail_plot).
"""

import argparse
import sys
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.patches
import matplotlib.pyplot as plt
import numpy as np

from feature_detail_plot import (PARTS, QUEUE_NOTE, bar_colour, finish, load, queue_marker, rank_badges, short, stacked,
                                 INK, MUTED, SURF)
from latency_plot import FEATURE_STYLE, single  # importable: feature_detail_plot puts stat/ on sys.path

FS_TITLE, FS_LABEL, FS_TICK, FS_VALUE = 18, 14, 12, 11
# left panel groups: (label, part columns summed)
GROUPS = [
    ("queue\n(site queue + central wait)", ["site_queue", "wait"]),
    ("work", ["work"]),
    ("asset + net", ["asset_net"]),
    ("total", [c for c, *_ in PARTS]),
]
# coalescing / prefetch: a follower's whole latency is 'follower wait' -> its own group
GROUPS_COAL = GROUPS[:3] + [("follower wait (C / P)\n% of none's total", ["follow"])] + GROUPS[3:]


# coalesce: site cost of the prefetch renders (no csv row, from the main log) stacked on top of
# the client part of these groups, in its own colour
EXTRA = {"work": "pf_work", "asset + net": "pf_asset"}
PF_COLOUR = "#5c1a3c"  # prefetch render part (log), dark rose: not a feature colour


def groups(kind):
    return GROUPS_COAL if kind in ("coalesce", "multicp") else GROUPS  # multicp = multi with C / P runs (11-10)


def relative(s, base, kind):
    """[Honest] Per bar and group: sum of the group's parts / the no-feature bar's (1.0 = same).
    A group that is 0 in the no-feature bar (follower wait) is / the no-feature TOTAL instead."""
    out, total = {}, [c for c, *_ in PARTS]
    for bar in s.index:
        out[bar] = []
        for _, cols in groups(kind):
            b = s.loc[base, [f"all_{c}" for c in cols]].sum()
            b = b if b > 0 else s.loc[base, [f"all_{c}" for c in total]].sum()
            out[bar].append(s.loc[bar, [f"all_{c}" for c in cols]].sum() / b)
    return out


def extra(s, base, kind):
    """[Honest] Per bar and group: prefetch render work / asset (from the main log) / the
    no-feature bar's group (0 where there is none)."""
    out = {}
    for bar in s.index:
        out[bar] = []
        for g, cols in groups(kind):
            col = EXTRA.get(g) if kind in ("coalesce", "multicp") else None
            if not (col and col in s.columns):
                out[bar].append(0.0)  # group without a prefetch part (queue, follower, total)
                continue
            out[bar].append(np.nan_to_num(s.loc[bar, col])
                            / s.loc[base, [f"all_{c}" for c in cols]].sum())
    return out


MULTI_HITS = False  # multi_plot --hits (11-21, user: memory + psc groups): one combined hit entry per bar


def multi_hit_entry(bar, r):
    """[Honest] Combined hit text of one multi-feature bar: segment / bin cache (requests), asset cache (files, all
    sites), PSC (rebuild / eligible); only the parts that are on in that run."""
    parts = []
    if not np.isnan(r["seg_req"]):
        parts.append(f"seg {100 * r['seg_req']:.0f}% ({r['n_hit']:.0f}/{r['n']:.0f} req)")
    if not np.isnan(r["asset_file"]):
        parts.append(f"asset {100 * r['asset_file']:.0f}% of files")
    if "psc_elig" in r.index and not np.isnan(r["psc_elig"]):
        parts.append(f"PSC {100 * r['psc_hit']:.0f}% ({r['psc_rebuild']:.0f}/{r['psc_elig']:.0f} rebuilt, "
                     f"{r['psc_create']:.0f} created)")
    return f"{short(bar)}: " + ("; ".join(parts) if parts else "no cache")


def hit_entries(s, kind):
    """[Honest] Per feature bar: (bar, 'bar: (hit H / miss M req) = X% hit (Y% of bytes)').
    hit ratio = hit / (hit + miss); kind 'segment': requests (B: + hits per bin), 'asset': files,
    all sites summed."""
    out = []
    if kind.startswith("multi"):  # multi-feature overview (11-10): no per-feature hit line unless --hits (11-21)
        return [(bar, multi_hit_entry(bar, s.loc[bar])) for bar in s.index[1:]] if MULTI_HITS else out
    for bar in s.index[1:]:
        r = s.loc[bar]
        if kind == "coalesce":
            f = r["n_coal"] + r["n_pref"]
            txt = (f"{short(bar)}: followers {f:.0f} / {r['n']:.0f} req = {100 * f / r['n']:.1f}% no "
                   f"render of their own; site renders {r['renders']:.0f} (none "
                   f"{s.loc[s.index[0], 'renders']:.0f})")
            if r["pf_issue"] > 0:
                txt += (f"; prefetch issued {r['pf_issue']:.0f}, read {r['pf_read']:.0f} "
                        f"({100 * r['pf_read'] / r['pf_issue']:.0f}%)")
            out.append((bar, txt))
            continue
        if kind == "psc":
            plain = ", ".join(f"{c[10:].replace('_', ' ')} {r[c]:.0f}" for c in s.columns
                              if c.startswith("psc_plain_") and r[c] > 0)
            txt = (f"{short(bar)}: rebuild {r['psc_rebuild']:.0f} / {r['psc_elig']:.0f} eligible = "
                   f"{100 * r['psc_hit']:.0f}% hit (failed {np.nan_to_num(r.get('psc_rebuild_failed', 0)):.0f}); create "
                   f"{r['psc_create']:.0f} (stored {r['psc_stored']:.0f}, {r['psc_used_mb']:.0f} MiB); plain: {plain}"
                   f"\n      site service vs none same kind: rebuild {r['psc_rebuild_svc']:.2f} vs "
                   f"{r['psc_rebuild_full']:.2f} s, pair create {r['psc_create_svc']:.2f} vs "
                   f"{r['psc_create_full']:.2f} s -> net {r['psc_net_s']:+.0f} site s per run")
            out.append((bar, txt))
            continue
        if kind == "segment":
            hit, miss, unit, ratio, byte = r["n_hit"], r["n"] - r["n_hit"], "req", r["seg_req"], r["seg_byte"]
        else:
            hit, miss, unit, ratio, byte = (r["asset_hit"], r["asset_miss"], "files",
                                            r["asset_file"], r["asset_byte"])
        txt = f"{short(bar)}: (hit {hit:.0f} / miss {miss:.0f} {unit}) = {100 * ratio:.0f}% hit ({100 * byte:.0f}% of bytes)"
        bins = [f"{c[4:]} {r[c]:.0f}" for c in s.columns if c.startswith("bin_") and not np.isnan(r[c])]
        if bins:
            txt += " [" + ", ".join(bins) + "]"
        out.append((bar, txt))
    return out


HIT_COLS = 2  # hit entries per row (4 segment caches = 2 rows; 11-07: one row clipped B6 / B8, now B6lru / B8lru)


HIT_DY = 0.04  # row height of the hit entries, figure height fraction


def hit_dy(kind):
    return 0.07 if kind == "psc" else HIT_DY  # psc entries have 2 lines


def hit_cols(kind):
    return 1 if kind in ("coalesce", "psc") else HIT_COLS  # long entries: one per row


def hit_rows(s, kind):
    return 0 if kind.startswith("multi") and not MULTI_HITS else -(-(len(s) - 1) // hit_cols(kind))


def draw_hit_line(fig, s, kind, x0=0.05, y_last=None):
    """[Honest] The hit entries at the figure bottom, HIT_COLS per row (last row at y_last, rows
    stacked upwards so they never reach the tick labels), each after a square of its bar colour."""
    y_last = y_last or {"coalesce": 0.13, "psc": 0.135, "multicp": 0.12}.get(kind, 0.095)  # footer +1 line (queue marker)  # footer 4 / 3 / 2 lines
    sq = 0.009  # square side, figure width fraction
    h = sq * fig.bbox.width / fig.bbox.height
    rows, cols = hit_rows(s, kind), hit_cols(kind)
    for k, (bar, txt) in enumerate(hit_entries(s, kind)):
        x, y = x0 + (k % cols) * 0.47, y_last + (rows - 1 - k // cols) * hit_dy(kind)
        colour, _ = bar_colour(bar)
        fig.patches.append(matplotlib.patches.Rectangle((x, y - h / 2), sq, h, color=colour,
                                                       transform=fig.transFigure, figure=fig))
        fig.text(x + sq * 1.6, y, txt, ha="left", va="center",
                 fontsize=FS_TICK + (-1 if kind == "psc" else 0 if kind.startswith("multi") else 1),
                 color=INK, fontweight="bold")


def plot(s, title, out, feature_name, kind, names):
    base = s.index[0]
    rel, ext = relative(s, base, kind), extra(s, base, kind)
    G = groups(kind)
    tick = lambda b: names.get(short(b), short(b))
    fig, (left, right) = plt.subplots(1, 2, figsize=(20, 7.5), facecolor=SURF,
                                      gridspec_kw={"width_ratios": [1.35, 1]})
    # left: % of no feature
    x = np.arange(len(G))
    w = 0.8 / len(s)
    top = max(max(np.add(rel[b], ext[b])) for b in s.index)
    pf_label = True
    for j, bar in enumerate(s.index):
        colour, _ = bar_colour(bar)
        xs = x - 0.4 + w * (j + 0.5)
        v, e = np.array(rel[bar]), np.array(ext[bar])
        left.bar(xs, v, w * 0.9, color=colour, label=tick(bar).replace("\n", " "), edgecolor=SURF, linewidth=0.6, zorder=2)
        if e.any():
            left.bar(xs, e, w * 0.9, bottom=v, color=PF_COLOUR, hatch="//", edgecolor=SURF,
                     linewidth=0.6, zorder=2,
                     label="prefetch renders (main log)" if pf_label else None)
            pf_label = False
            for xi, vi, ei in zip(xs, v, e):
                if ei > top * 0.06:
                    left.text(xi, vi + ei / 2, f"+{100 * ei:.0f}%", ha="center", va="center",
                              fontsize=FS_VALUE - 1, color=SURF, fontweight="bold", zorder=3)
        v = v + e
        for k, (xi, vi) in enumerate(zip(xs, v)):
            if G[k][1] == ["follow"]:  # / none's total: no '(-M%)', it is 0 without C / P
                txt = f"{100 * vi:.0f}%"
            else:
                txt = (f"{100 * vi:.0f}%" if bar == base or len(s) > 5
                       else f"{100 * vi:.0f}%\n({100 * (vi - 1):+.0f}%)")
            many = len(s) > 5  # 6+ bars: one-line label, vertical (11-09, labels overlapped)
            left.text(xi, vi + top * 0.01, txt, ha="center", va="bottom",
                      fontsize=FS_VALUE - (2 if many else 1), color=INK, rotation=90 if many else 0)
    # queue group -> marker = queue per site render vs none's
    for j, bar in enumerate(s.index):
        xi = x[0] - 0.4 + w * (j + 0.5)
        qr = s.loc[bar, "q_render"] / s.loc[base, "q_render"]
        left.plot([xi - w * 0.45, xi + w * 0.45], [qr, qr], color="#1b1b1a", linewidth=2.6, zorder=4,
                  label=None)
        if bar != base:
            left.text(xi + w * 0.5, qr, f"{100 * qr:.0f}%", ha="left", va="center",
                      fontsize=FS_VALUE - 1, color="#1b1b1a", fontweight="bold", zorder=5, bbox={"fc": SURF, "ec": "none", "alpha": 0.85, "pad": 1})
    left.axhline(1.0, color=INK, linewidth=1, linestyle="--", zorder=3)
    left.set_xticks(x, [g for g, _ in G], fontsize=FS_TICK)
    qmax = (s["q_render"] / s.loc[base, "q_render"]).max()
    left.set_ylim(0, max(1.0, top, qmax) * 1.22)
    left.yaxis.set_major_formatter(matplotlib.ticker.PercentFormatter(1.0))
    finish(left, f"Each latency part vs {base} with no feature (= 100 %; dashed line)",
           "% of no feature")
    h, l = left.get_legend_handles_labels()
    many = len(h) > 6  # 7+ entries (multi plots, 11-10): smaller + tighter, else wider than the panel
    left.legend(h, l, fontsize=FS_TICK - (2 if many else 0), frameon=False, loc="upper center", ncol=len(h),
                columnspacing=0.8 if many else 2.0, handlelength=1.5 if many else 2.0)
    # right: stacked seconds
    ymax = s[[f"all_{c}" for c, *_ in PARTS]].sum(axis=1).max() * 1.25  # headroom: legend row
    stacked(right, s, "all", ymax, s["sd"])
    right.set_xticks(np.arange(len(s)), [tick(b) for b in s.index], fontsize=FS_TICK)
    rank_badges(right, s, ymax)
    queue_marker(right, s, FS_VALUE)  # queue per site render (11-09)
    finish(right, "Mean time per request (s)", "s per request")
    h, l = right.get_legend_handles_labels()
    right.legend(h, l, fontsize=FS_TICK - 1, frameon=False, loc="upper center", ncol=len(h))
    fig.suptitle(f"{base} + {feature_name.lower()} vs {base} alone: {title}", fontsize=FS_TITLE,
                 color=INK)
    draw_hit_line(fig, s, kind)
    multi_note = ("every run label in this run dir (single + multi-feature runs); " + (
        "hit lines: seg = segment / bin cache hits over requests, asset = over asset files (all sites), PSC = rebuild / eligible"
        if MULTI_HITS else "per-feature hit details: the family plots"))
    unit = {"multi": multi_note,
            "multicp": multi_note + "\nfollower = answered by an identical in-flight render (C) or a prefetch (P), latency = follower "
                       "wait; left work / asset: + prefetch renders' site work / asset (main log, dark rose hatched)",
            "segment": "hit ratio = hit / (hit + miss) over requests (a segment cache hit = 0 s)",
            "asset": "hit ratio = hit / (hit + miss) over asset files, all sites summed",
            "coalesce": "follower = request answered by an identical in-flight render (C) or a "
                        "prefetch (P), its latency = follower wait; prefetch read = 1+ follower\n"
                        "left work / asset: + prefetch renders' site work / asset per client request "
                        "(main log '[PREFETCH] done'; their queue + net not split, left out)\n"
                        "right = client latency only (a prefetch's render time is inside its "
                        "followers' wait)",
            "psc": "PSC = partial segment cache: create = pair render (full + sub of the first k roots), rebuild = "
                   "full from a stored sub; hit = rebuild / eligible (kinds with a cut);\n"
                   "site service = work + asset + net measured on that run's create / rebuild rows vs the mean of "
                   "the same kind (path without time) in mct none; net = sum of both deltas (< 0 = saved)"}[kind]
    unit = QUEUE_NOTE + "\n" + unit
    fig.text(0.01, 0.01, f"{unit}\nstatus 200 requests, body "
             "left out; mean over runs (" + ", ".join(f"{short(b)} {int(n)}" for b, n in s["runs"].items())
             + "), whisker = std over runs (2+ runs only)", ha="left", fontsize=FS_TICK - 2, color=MUTED)
    fig.subplots_adjust(left=0.05, right=0.99, top=0.88,
                        bottom=0.145 + {"coalesce": 0.05, "psc": 0.065, "multicp": 0.02}.get(kind, 0.02) + hit_dy(kind) * hit_rows(s, kind)
                        + (0.035 if MULTI_HITS else 0),  # multi --hits: keep the hit rows off the 2-line tick labels
                        wspace=0.14)
    out.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out, dpi=140)
    print(f"plot -> {out}")


def print_table(s, title, kind):
    base = s.index[0]
    rel = relative(s, base, kind)
    G = groups(kind)
    total = s[[f"all_{c}" for c, *_ in PARTS]].sum(axis=1)
    print(f"== {title}: s per request, and % of {base} with no feature ('none')")
    print("\n".join(t for _, t in hit_entries(s, kind)))
    names = [g.split("\n")[0].split(" (")[0].replace(" ", "") for g, _ in G]
    rank = total.rank(method="first").astype(int)
    print(f"{'bar':12}" + "".join(f"{n:>13}" for n in names) + f"{'sd':>8}{'rank':>6}"
          + "".join(f"{n + ' %':>15}" for n in names))
    for bar in s.index:
        sec = [s.loc[bar, [f"all_{c}" for c in cols]].sum() for _, cols in G]
        print(f"{short(bar):12}" + "".join(f"{v:>13.2f}" for v in sec) + f"{s.loc[bar, 'sd']:>8.2f}"
              + f"{rank[bar]:>6}" + "".join(f"{100 * v:>14.0f}%" for v in rel[bar]))
    print("queue per site render (client + prefetch renders): "
          + ", ".join(f"{short(b)} {s.loc[b, 'q_render']:.2f} s ({100 * s.loc[b, 'q_render'] / s.loc[base, 'q_render']:.0f}%)"
                      for b in s.index))
    if kind in ("coalesce", "multicp"):
        ext = extra(s, base, kind)
        print("prefetch renders (main log '[PREFETCH] done'; not in the csv): s per client request "
              "and % of none's group; site total s")
        for bar in s.index:
            if s.loc[bar, "pf_done"] > 0:
                r = s.loc[bar]
                wi, ai = [g for g, _ in G].index("work"), [g for g, _ in G].index("asset + net")
                print(f"{short(bar):8} done {r['pf_done']:.0f}: work {r['pf_work']:.2f} s/req "
                      f"(+{100 * ext[bar][wi]:.0f}%, client+prefetch {100 * (rel[bar][wi] + ext[bar][wi]):.0f}%"
                      f" of none) asset {r['pf_asset']:.2f} s/req (+{100 * ext[bar][ai]:.0f}%, "
                      f"{100 * (rel[bar][ai] + ext[bar][ai]):.0f}%); site work total "
                      f"{r['all_work'] * r['n'] + r['pf_work_s']:.0f} s (none "
                      f"{s.loc[base, 'all_work'] * s.loc[base, 'n']:.0f} s)")
    if kind == "psc":
        cols = ["psc_elig", "psc_create", "psc_stored", "psc_rebuild", "psc_hit", "psc_used_mb",
                "psc_rebuild_svc", "psc_rebuild_full", "psc_model_save", "psc_create_svc", "psc_create_full",
                "psc_rebuild_delta_s", "psc_create_delta_s", "psc_net_s"]
        cols += [c for c in s.columns if c.startswith("psc_plain_") or c == "psc_rebuild_failed"]
        cols += [f"psc_share_{k}" for k in ("create", "rebuild", "plain", "nocut")]
        t = s.loc[s.index[1:], [c for c in cols if c in s.columns]].copy()
        t.index = [short(b) for b in t.index]
        t.columns = [c[4:] for c in t.columns]
        print("PSC per bar: counts per run; svc = measured site service s (work+asset+net) of rebuild / "
              "create rows, full = same kind in none; model_save = mean predicted save of rebuilds (log); "
              "delta / net = site s per run vs none (< 0 = saved)\n" + t.T.round(2).to_string())
    print("sd = std over runs of the total (nan = 1 run); rank 1 = lowest total (badges on the plot)"
          + ("; followerwait % = of none's total" if kind in ("coalesce", "multicp") else ""))


def main(labels, feature_name, prefix, doc, names=None):
    """prefix = 'segment' | 'asset' | 'coalesce' (also the hit-line kind); names = tick label per
    feature label (default the label)."""
    ap = argparse.ArgumentParser(description=doc, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("run_dir", type=Path)
    ap.add_argument("--policy", default="mct")
    ap.add_argument("--out", type=Path)
    ap.add_argument("--hits", action="store_true", help="multi only: add the per-bar cache hit line (11-21)")
    ap.add_argument("--extra", nargs="+", default=[], metavar="LABEL",
                    help="multi-feature labels appended after the family (opt-in, 11-10; default singles only, D104)")
    args = ap.parse_args()
    global MULTI_HITS
    MULTI_HITS = args.hits and prefix == "multi"
    assert all(single(l) for l in labels), f"family plots take single features only: {labels}"
    labels = list(labels) + args.extra
    s = load(args.run_dir, args.policy, multi=bool(args.extra) or prefix == "multi")
    if prefix == "multi" and not labels:  # every label present, FEATURE_STYLE order, unknown ones last (11-10)
        have = [b.split("+", 1)[1] for b in s.index if "+" in b]
        labels = [l for l in FEATURE_STYLE if l in have] + sorted(l for l in have if l not in FEATURE_STYLE)
    keep = [args.policy] + [f"{args.policy}+{l}" for l in labels]
    s = s.loc[[b for b in keep if b in s.index]]
    if args.policy not in s.index or len(s) < 2:
        sys.exit(f"need {args.policy}_none_N and one of {labels} runs in {args.run_dir}")
    if prefix == "multi" and (s.loc[s.index[1:], "all_follow"] > 0).any():
        prefix = "multicp"  # C / P runs present: follower group + prefetch render parts (11-10)
    d = args.run_dir.resolve()
    title = d.name if d.parent.name == "stat" else f"{d.parent.name}_{d.name}"
    print_table(s, title, prefix)
    if "psc_ideal" in d.parts:  # ideal-world fake show (D95 / D107): title must say so (11-10)
        title += " - IDEAL-WORLD (FAKE) SHOW, not realistic"
    plot(s, title, args.out or Path(__file__).parent / f"{prefix}_{title}.png", feature_name, prefix,
         names or {})
