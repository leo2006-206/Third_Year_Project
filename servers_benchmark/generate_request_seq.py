#!/usr/bin/env python3
"""
OBM Request Sequence Generator (viewer model)

Builds one set of viewer paths per Zipf exponent alpha, then places the viewers in time
for each offload cluster so the offered load is a fixed fraction (rho) of that cluster's
measured capacity. Every cluster sees the same viewers watching the same things; only how
densely they arrive differs.

Pipeline:
  1. Popularity: video first (Zipf over shows, fixed ranking), then layer combination,
     factorised per layer: P(layout) * prod P(option), each Zipf ranked with the show
     spec's default option first (default effect). All Zipf with exponential cutoff.
  2. Viewer paths (no times yet): a viewer starts on a show + combination at segment 0.
     At each decision it leaves, switches video (new show + combination, segment 0), or
     continues to the next segment; when continuing it may change combination (redrawn from
     the same show's Zipf). Abandonment and combination changes are higher at a video's
     first decision ("video surfing").
  3. Capacity (computed once per alpha, from the step-2 paths): per-kind busy time S_jk per site
     type from the replay runs in stat/ (asset + work + net: measured in the cluster, so the
     netem delay, load and Dana's untimed option fetches are in it; kinds a site type never ran
     use the no-delay calibration x that site type's run/calibration ratio); site j's mean busy
     time E_j = sum_k q(k) * S_jk, where q(k) is kind k's share of all requests in the generated
     paths (~P(show) * E[segments | show] * P(combination | show): short shows get fewer
     requests than their popularity), and C = sum_j 1 / E_j.
  4. Rates: lambda_viewers is fitted (bisection) so the window's realised load (its requests
     against the capacity under the window's own mix) is rho. The window is representative:
     if any show's share in a cluster's window is more than show_share_tol from its share over
     all generated requests, the viewer population is redrawn (next content + decision child
     stream, same arrival gaps) and steps 2-4 repeat; the accepted attempt is in meta.csv.
  5. Timing: viewer v starts at T_v = -PRE_ROLL + sum(Exp(1)) / lambda_viewers. Like the OBM
     player, which buffers the next segment while the current one plays, a video's first
     decision (and next request) comes 5 s after its segment 0 request, later ones every
     10 s: a video started at t requests at t, t+5, t+15, t+25, ... Requests in
     [0, DURATION_S) are kept; the pre-roll makes the window start at steady load.
  Only ~35 viewers fall in the window, so its mix can differ a lot from q; fitting on the
  window's own mix (step 4) keeps the load at rho, the share check keeps the mix close to q.

Separate seeded random streams: viewer arrival gaps, show ranking (only if show_rank is None), content choices
(show/combination), and viewer decisions (leave/switch/continue/change). Changing alpha only
changes which shows/combinations are drawn.

Usage:
  servers_benchmark/generate_request_seq.py                                   # the current set (seed 2037)
  servers_benchmark/generate_request_seq.py --seed 2042 --out-dir servers_benchmark/sequences/seed2042
  servers_benchmark/generate_request_seq.py --seed 2042 --rho 0.6 --out-dir servers_benchmark/sequences/seed2042_rho0.6
  servers_benchmark/generate_request_seq.py --duration 3600 --out-dir servers_benchmark/sequences/long3600   # 1 h window (D125)
A seed, rho or duration other than the default (2037, 0.8, 600 s) needs --out-dir, so the current set in sequences/ is never overwritten.

SIM MODE (rust_sim ticket 05; D158 Q1-Q4, D161 Q24): absolute viewer rate, no capacity fit, no representative-window redraw
(rho is a sim OUTPUT), same viewer model / alpha / 6-show catalogue / Poisson viewers; no stat/ data is read.
  servers_benchmark/generate_request_seq.py --mode sim --viewer-rate 0.09 --tag vr0.09_s2037 [--seed --duration --alpha 1.2]
  -> sim/seq/<tag>/seq_a<alpha>.csv (req_idx, t_ms, path, viewer_id), seq_a<alpha>_viewers.csv, meta.csv
  Viewer v uses the same content / decision / arrival streams as experiment mode's attempt 0, so a higher rate packs the SAME
  viewers closer in time (common random numbers across rates). Testbed reference: c1 rho 0.8 ~ 0.09 viewers/s (sequences/meta.csv).

Outputs (servers_benchmark/sequences/, or --out-dir):
  seq_a<alpha>_viewers.csv    every viewer's path (user_id, step, kind, segment), no times
  seq_a<alpha>_<cluster>.csv  replay file for a cluster: req_idx, t_ms, path (within the window)
  meta.csv                    capacity, rates and request counts per (alpha, cluster)
"""

import csv
import heapq
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pandas as pd

SEG_LEN_S = 10
SEGMENT_PLACEHOLDER = "/t_start/t_end/"
WORKER_IPS = {"10.10.0.2": "rs"}  # sites the main server reaches by ip (rs); om's by container name


@dataclass
class ViewerParams:
    # Decision after the FIRST segment of a video (high abandonment, "video surfing")
    p_first_continue: float = 0.40
    p_first_switch: float = 0.45  # remainder (0.15) leaves
    # Decision after any later segment
    p_continue: float = 0.80
    p_switch: float = 0.10  # remainder (0.10) leaves
    # When continuing: chance to change layer combination (same show, redrawn from Zipf)
    p_combo_first: float = 0.50  # at a video's first decision (trying out the options)
    p_combo: float = 0.10  # at later decisions
    max_segments: int = 30  # cap on one viewer's session (5 min of video)
    # Time between a viewer's requests: the player buffers the next segment while the current
    # one plays, so a video's first decision comes 5 s in, later ones every 10 s
    first_gap_s: float = 5.0
    segment_gap_s: float = 10.0


@dataclass
class Request:
    t_s: float
    uid: int
    step: int
    kind: int
    seg: int


@dataclass
class Cluster:
    name: str
    sites: list[tuple[str, str]]  # (machine, tier)
    note: str = ""
    rho: float | None = None  # overrides the global rho for this cluster
    caps: dict = field(default_factory=dict)


# Content model shared by experiment and sim mode (values from main()'s original config block)
ALPHAS = [0.5, 1.2]  # Zipf exponents (uniform-ish vs concentrated), per proposal
ZIPF_CUTOFF = 50.0  # exponential cutoff rank
SHOW_RANK = [  # video popularity, most popular first (None = seeded random order)
    "f1_full.json",
    "forecast.json",
    "f1.json",
    "forest720_leaves.json",
    "spiders.json",
    "forest720.json",
]
PRE_ROLL_S = 600  # viewers start this long before t=0, so the window opens at steady load


# ==============================================================================
# 1. Honest Functions (Pure Domain Logic)
# ==============================================================================


def zipf_cutoff_probs(n: int, alpha: float, cutoff: float) -> np.ndarray:
    """[Honest] Zipf with exponential cutoff over ranks 1..n: p(r) ~ r^-alpha * exp(-r/cutoff)."""
    r = np.arange(1, n + 1)
    p = r**-alpha * np.exp(-r / cutoff)
    return p / p.sum()


def default_first(options: list[str], default: str) -> list[str]:
    """[Honest] Popularity order of a layer's options (or a show's layouts): the producer's
    default first, then the remaining ones in spec order."""
    return [default] + [o for o in options if o != default]


def combination_popularity(
    kinds: list[str], catalog: dict, alpha: float, cutoff: float
) -> np.ndarray:
    """[Honest] P(combination | show), factorised per layer (default effect):
    P = P(layout) * prod over layers P(option). Layouts and each layer's options are Zipf
    ranked with the spec default first. Combinations sharing options (e.g. a heavy shared
    trunk) therefore get correlated popularity. Layer tokens are matched by position."""
    shows = {s["id"]: s for s in catalog["shows"]}
    probs = np.zeros(len(kinds))
    for i, kind in enumerate(kinds):
        parts = kind.split("/")  # /offload/show/<show>/t_start/t_end/<w>/<h>/<variant>/<style>/<n>/<layer|opt>...
        show = shows[parts[3]]
        variants = show["variants"]
        default_v = next((v for v in variants if v["default"]), variants[0])
        keys = default_first([(v["name"], v["style"]) for v in variants], (default_v["name"], default_v["style"]))
        p = zipf_cutoff_probs(len(keys), alpha, cutoff)[keys.index((parts[8], parts[9]))]
        variant = next(v for v in variants if (v["name"], v["style"]) == (parts[8], parts[9]))
        for layer, token in zip(variant["layers"], parts[11:]):
            order = default_first(layer["options"], layer["default"])
            p *= zipf_cutoff_probs(len(order), alpha, cutoff)[order.index(token.split("|", 1)[1])]
        probs[i] = p
    return probs


def two_level_popularity(
    kinds: list[str],
    kind_shows: list[str],
    catalog: dict,
    alpha: float,
    cutoff: float,
    rank_rng,
    show_rank: list[str] | None = None,
) -> tuple[np.ndarray, list[str]]:
    """[Honest] Video first, then combination: p(kind) = p(show) * p(combination | show).
    Shows: Zipf with exponential cutoff over `show_rank` (most popular first; seeded
    permutation if None). Combinations: per-layer factorised popularity, default first.
    Returns per-kind probabilities and the show popularity ranking used."""
    shows = sorted(set(kind_shows))
    random_rank = [shows[i] for i in rank_rng.permutation(len(shows))]
    if show_rank is None:
        show_rank = random_rank
    elif sorted(show_rank) != shows:
        raise ValueError(f"show_rank must list each show once: {shows}")
    show_p = dict(zip(show_rank, zipf_cutoff_probs(len(shows), alpha, cutoff)))

    combo_p = combination_popularity(kinds, catalog, alpha, cutoff)
    probs = np.array([show_p[s] for s in kind_shows]) * combo_p
    return probs, show_rank


def show_tables(kind_shows: list[str], probs: np.ndarray) -> dict[str, tuple[np.ndarray, np.ndarray]]:
    """[Honest] Per show: (kind indices, P(combination | show)) from the per-kind probabilities."""
    tables = {}
    for show in sorted(set(kind_shows)):
        idx = np.array([i for i, s in enumerate(kind_shows) if s == show])
        tables[show] = (idx, probs[idx] / probs[idx].sum())
    return tables


def viewer_path(
    shows: list[str],
    show_p: np.ndarray,
    combos: dict[str, tuple[np.ndarray, np.ndarray]],
    seg_counts: dict[str, int],
    params: ViewerParams,
    content_rng,
    decision_rng,
) -> list[tuple[int, int]]:
    """[Honest] One viewer's sequence of (kind, segment), following the decision tree:
    leave / switch video / continue (+ maybe change combination)."""

    def pick_show() -> str:
        return shows[content_rng.choice(len(shows), p=show_p)]

    def pick_combo(show: str, exclude: int | None = None) -> int:
        idx, p = combos[show]
        if exclude is not None and len(idx) > 1:
            keep = idx != exclude
            idx, p = idx[keep], p[keep] / p[keep].sum()
        return int(content_rng.choice(idx, p=p))

    show = pick_show()
    kind, seg, first = pick_combo(show), 0, True
    path = []
    while True:
        path.append((kind, seg))
        if len(path) >= params.max_segments:
            return path
        p_cont, p_sw = (
            (params.p_first_continue, params.p_first_switch)
            if first
            else (params.p_continue, params.p_switch)
        )
        r = decision_rng.random()
        change_combo = decision_rng.random() < (params.p_combo_first if first else params.p_combo)
        last_seg = seg + 1 >= seg_counts[show]
        if r < p_cont and not last_seg:  # continue
            seg, first = seg + 1, False
            if change_combo:
                kind = pick_combo(show, exclude=kind)
        elif r < p_cont + p_sw or (r < p_cont and last_seg):  # switch video
            show = pick_show()
            kind, seg, first = pick_combo(show), 0, True
        else:  # leave
            return path


def path_offsets(path: list[tuple[int, int]], params: ViewerParams) -> list[float]:
    """[Honest] Time of each step after the viewer's start: the gap after a video's segment 0
    is first_gap_s, otherwise segment_gap_s (e.g. 0, 5, 15, 25 s for one video)."""
    offsets, t = [], 0.0
    for _, seg in path:
        offsets.append(t)
        t += params.first_gap_s if seg == 0 else params.segment_gap_s
    return offsets


def place_viewers(
    paths: list[list[tuple[int, int]]],
    unit_gaps: np.ndarray,
    lam_viewers: float,
    pre_roll_s: float,
    duration_s: float,
    params: ViewerParams,
) -> list[Request]:
    """[Honest] Viewer v starts at -pre_roll + cumsum(Exp(1))/lambda and requests step k at
    start + path_offsets[k]; returns the requests inside [0, duration_s), sorted by time."""
    starts = -pre_roll_s + np.cumsum(unit_gaps) / lam_viewers
    requests = []
    for uid, (start, path) in enumerate(zip(starts, paths)):
        if start >= duration_s:
            break
        for step, ((kind, seg), offset) in enumerate(zip(path, path_offsets(path, params))):
            t = start + offset
            if 0 <= t < duration_s:
                requests.append(Request(float(t), uid, step, kind, seg))
    return sorted(requests, key=lambda r: r.t_s)


def kind_class(kind: str) -> str:
    """[Honest] Maps a request kind to one of the 8 cpu-tier representative classes."""
    if "forecast" in kind:
        return "forecast"
    if "spiders" in kind:
        return "spiders"
    if "forest720_leaves" in kind:
        return "leaves_alpha" if kind.endswith("leaves_alpha|alpha") else "leaves_off"
    if "forest720" in kind:
        return "leaves_off"
    if "/track/landscape" in kind:
        return "track"
    if "/portrait/" in kind:
        return "portrait"
    if "driver|Sam" in kind:
        return "race_full_sam"
    return "race_off"


def tier_service_table(
    kinds: list[str], gpu: pd.Series, llvm: pd.Series, cpu8: pd.Series
) -> pd.DataFrame:
    """[Honest] Per-kind busy time (s) per tier for one machine.
    The cpu tier only has 8 measured kinds, so every kind uses its class's cpu/gpu ratio."""
    class_ratio = {kind_class(k): cpu8[k] / gpu[k] for k in cpu8.index}
    return pd.DataFrame(
        {
            "gpu": gpu.loc[kinds].values,
            "llvm": llvm.loc[kinds].values,
            "cpu": [gpu[k] * class_ratio[kind_class(k)] for k in kinds],
        },
        index=kinds,
    )


def run_service_table(
    kinds: list[str], cal: pd.DataFrame, runs: pd.DataFrame
) -> tuple[pd.DataFrame, dict[str, tuple[int, float]]]:
    """[Honest] Per-kind busy time (s) per tier for one machine in one cluster, from the cluster
    runs: the mean of asset + work + net per kind (net is Dana still fetching the requested
    options' resources, so it holds the site; the runs include the netem delay and the load).
    Kinds a tier never ran use the calibration time (`cal`, no delay, tier_service_table) times
    that tier's median run/calibration ratio over the kinds it did run.
    Returns the table (tiers in `runs` only) and per tier (kinds measured, ratio)."""
    table, coverage = {}, {}
    for tier, r in runs.groupby("tier"):
        measured = r.groupby("kind").busy_s.mean().reindex(kinds)
        ratio = float((measured / cal[tier]).median())
        table[tier] = measured.fillna(cal[tier] * ratio).values
        coverage[tier] = (int(measured.notna().sum()), ratio)
    return pd.DataFrame(table, index=kinds), coverage


def cluster_capacity(
    sites: list[tuple[str, str]], tables: dict[str, pd.DataFrame], mix: np.ndarray
) -> dict[str, float]:
    """[Honest] Per-site and total capacity (req/s) under kind mix `mix` (indexed like request_kind.txt)."""
    caps = {}
    for i, (machine, tier) in enumerate(sites):
        mean_s = float(np.dot(tables[machine][tier].values, mix))
        caps[f"{i}:{machine}_{tier}"] = 1.0 / mean_s
    caps["total"] = sum(caps.values())
    return caps


def fit_viewer_rate(
    paths: list[list[tuple[int, int]]],
    unit_gaps: np.ndarray,
    target_rho: float,
    sites: list[tuple[str, str]],
    tables: dict[str, pd.DataFrame],
    n_kinds: int,
    lam_guess: float,
    pre_roll_s: float,
    duration_s: float,
    params: ViewerParams,
) -> tuple[float, list[Request], float]:
    """[Honest] Bisection on lambda_viewers so the window's realised load (its requests against
    the capacity under its own mix) is target_rho. A count target would let the window's mix
    move the load: a window short of heavy shows comes out lighter than planned.
    Returns (lambda_viewers, requests, realised rho), the closest found."""
    lo, hi = lam_guess / 4, lam_guess * 4
    best = None
    for _ in range(60):
        lam = (lo + hi) / 2
        requests = place_viewers(paths, unit_gaps, lam, pre_roll_s, duration_s, params)
        rho = realised_rho(requests, sites, tables, n_kinds, duration_s) if requests else 0.0
        if best is None or abs(rho - target_rho) < abs(best[2] - target_rho):
            best = (lam, requests, rho)
        if abs(rho - target_rho) < 0.002:
            break
        lo, hi = (lam, hi) if rho < target_rho else (lo, lam)
    return best


def show_shares(requests: list[Request], kind_shows: list[str]) -> pd.Series:
    """[Honest] Share of the requests per show."""
    return pd.Series([kind_shows[r.kind] for r in requests]).value_counts(normalize=True)


def share_deviation(window: pd.Series, expected: pd.Series) -> float:
    """[Honest] Largest gap between a window's show shares and the expected ones (missing = 0)."""
    return float(window.reindex(expected.index, fill_value=0.0).sub(expected).abs().max())


def realised_rho(
    requests: list[Request], sites: list[tuple[str, str]], tables: dict[str, pd.DataFrame],
    n_kinds: int, duration_s: float,
) -> float:
    """[Honest] Offered load of the window against the capacity under the window's own mix."""
    mix = np.bincount([r.kind for r in requests], minlength=n_kinds) / len(requests)
    return len(requests) / (cluster_capacity(sites, tables, mix)["total"] * duration_s)


def segment_path(kind: str, seg: int) -> str:
    """[Honest] Fills the segment placeholder of a request kind."""
    start = seg * SEG_LEN_S
    return kind.replace(SEGMENT_PLACEHOLDER, f"/{start}/{start + SEG_LEN_S}/", 1)


# ==============================================================================
# 2. Dishonest Functions (I/O Drivers & Boundary Adapters)
# ==============================================================================


def load_kinds(path: Path) -> list[str]:
    """[Dishonest I/O] Reads request kind templates."""
    return [
        l.strip() for l in path.read_text(encoding="utf-8").splitlines() if l.strip()
    ]


def load_busy_times(path: Path) -> pd.Series:
    """[Dishonest I/O] Reads a stat_collect CSV as busy time (s) per request kind."""
    df = pd.read_csv(path)
    df["kind"] = df.request.str.replace(
        r"^(/offload/show/[^/]+)/\d+/\d+/", r"\1" + SEGMENT_PLACEHOLDER, regex=True
    )
    df["busy_s"] = (df.asset_ms + df.work_ms) / 1000
    return df.groupby("kind").busy_s.mean()


def load_run_busy(stat_dir: Path, run_globs: list[str], clusters: list[Cluster]) -> pd.DataFrame:
    """[Dishonest I/O] Every successful request of the replay runs (seq_bench CSVs in
    stat/<run_glob>/, folder run_a<alpha>_<c1|c2>[_suffix]) as cluster, machine, tier, kind,
    busy_s = (asset + work + net) / 1000. Site from the worker: obm-offload-<machine><n>:<port>
    or <ip>:<port> (WORKER_IPS); tier = that machine's n-th site in the cluster, n from the
    port (7010 -> 1st)."""
    by_tag = {f"c{c.name.removeprefix('case')}": c for c in clusters}
    frames = []
    for pattern in run_globs:
        for run_dir in sorted(stat_dir.glob(pattern)):
            m = re.match(r"run_a[0-9.]+_(c\d+)(_|$)", run_dir.name)
            if not m or m.group(1) not in by_tag:
                continue
            c = by_tag[m.group(1)]
            for f in sorted(run_dir.glob("*.csv")):
                d = pd.read_csv(f)
                d = d[d.status == 200]
                host_port = d.worker.str.extract(r"^(?:obm-offload-([a-z]+)\d+|([\d.]+)):(\d+)$")
                d = d.assign(machine=host_port[0].fillna(host_port[1].map(WORKER_IPS)),
                             n=host_port[2].astype(int) // 10 % 100 - 1)
                tiers = {mc: [t for m2, t in c.sites if m2 == mc] for mc in {m2 for m2, _ in c.sites}}
                d["tier"] = [tiers[mc][n] if mc in tiers and n < len(tiers[mc]) else None
                             for mc, n in zip(d.machine, d.n)]
                d["kind"] = d.path.str.replace(r"^(/offload/show/[^/]+)/\d+/\d+/",
                                               r"\1" + SEGMENT_PLACEHOLDER, regex=True)
                d["busy_s"] = (d.asset_ms + d.work_ms + d.net_ms) / 1000
                frames.append(d.dropna(subset=["machine", "tier"])
                              .assign(cluster=c.name)[["cluster", "machine", "tier", "kind", "busy_s"]])
    return pd.concat(frames, ignore_index=True)


def write_rows(path: Path, header: list[str], rows: list[list]):
    """[Dishonest I/O] Writes a CSV file."""
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)


def print_summary(
    alpha: float, paths: list[list[tuple[int, int]]], kinds: list[str], kind_shows: list[str],
    params: ViewerParams,
):
    """[Dishonest I/O] Prints viewer and request statistics (over all generated viewers)."""
    lens = np.array([len(p) for p in paths])
    session_s = np.array([path_offsets(p, params)[-1] + params.segment_gap_s for p in paths])
    videos = [sum(seg == 0 for _, seg in p) for p in paths]  # every video starts at segment 0
    combo_changes = [sum(k1 != k2 and s2 == s1 + 1 for (k1, s1), (k2, s2) in zip(p, p[1:])) for p in paths]
    flat = [(k, s) for p in paths for k, s in p]
    segs = pd.Series([s for _, s in flat]).value_counts(normalize=True).sort_index()
    shows = pd.Series([kind_shows[k] for k, _ in flat]).value_counts(normalize=True)
    kind_counts = pd.Series([k for k, _ in flat]).value_counts()
    print(f"\n=== alpha={alpha}: {len(paths)} viewers, {len(flat)} segment requests ===")
    print(f"segments/viewer: mean {lens.mean():.2f}, median {np.median(lens):.0f}, p90 {np.percentile(lens, 90):.0f}, "
          f"max {lens.max()} | session {session_s.mean():.0f}s | videos/viewer {np.mean(videos):.2f} | "
          f"combination changes/viewer {np.mean(combo_changes):.2f}")
    print("segment share: " + ", ".join(f"{k * SEG_LEN_S}s {v:.2f}" for k, v in segs.items()))
    print(f"distinct kinds: {len(kind_counts)}/{len(kinds)}, top-10 {kind_counts.iloc[:10].sum() / len(flat):.2f}")
    print("show share: " + ", ".join(f"{s} {v:.2f}" for s, v in shows.items()))


def main(out_dir: Path | None = None, seed: int = 2037, rho: float = 0.8, duration_s: float = 600):
    # =========================================================================
    # Configuration Variables (Edit directly here)
    # =========================================================================

    # 1. Content and viewers
    alphas = ALPHAS
    zipf_cutoff = ZIPF_CUTOFF
    show_rank = SHOW_RANK
    viewer = ViewerParams()
    n_viewers = 3000  # generated viewers (only those overlapping the window are replayed)
    # seed: default 2037, picked from 2000-2047: all 4 sequences share one two-wave shape (min corr 0.78)

    # 2. Replay window and target load
    # duration_s (argument, default 600 = every set so far): replay window length; 3600 = long runs (D125)
    pre_roll_s = PRE_ROLL_S
    # rho (argument, default 0.8 = every set so far): offered load as a fraction of cluster capacity
    # (window's own mix); a Cluster's own rho overrides it
    # Representative window: with only ~35 viewers in the window its show mix can be far from the
    # model (set 1: alpha 0.5 forecast 12% vs 22% expected). Viewer populations are redrawn (new
    # content + decision streams, same arrival gaps) until, for every cluster, each show's share
    # in the window is within show_share_tol of its share over all generated requests
    show_share_tol = 0.03
    max_attempts = 2000

    # Service times come from the replay runs (stat/<run_glob>/run_a<alpha>_<c1|c2>*/): asset +
    # work + net per kind, measured in the cluster (netem delay, load, Dana's untimed option
    # fetches included). Every run counts: busy per kind agrees within ~2% across eras (FIFO set 1
    # vs the old gate), om cpu ~8% (power profile)
    run_globs = ["set1_unload/run_*", "old_nonfifo/run_*"]

    # 3. Clusters (machine, tier), in port order per machine (7010, 7020, ...)
    clusters = [
        Cluster(
            "case1",
            [
                ("om", "gpu"),
                ("om", "llvm"),
                ("om", "cpu"),
                ("rs", "gpu"),
                ("rs", "llvm"),
                ("rs", "cpu"),
            ],
        ),
        Cluster(
            "case2",
            [("om", "gpu")] * 2 + [("rs", "gpu")] * 2,
        ),
    ]

    # 4. Paths
    script_dir = Path(__file__).resolve().parent
    stat_dir = script_dir.parent / "stat"
    out_dir = out_dir or script_dir / "sequences"

    # =========================================================================
    # Load inputs
    # =========================================================================
    kinds = load_kinds(script_dir / "request_kind.txt")
    durations = pd.read_csv(script_dir / "video_duration.csv").set_index("video")["duration"]
    catalog = json.loads((script_dir / "show_options.json").read_text(encoding="utf-8"))
    kind_shows = [re.search(r"/show/([^/]+)/", k).group(1) for k in kinds]
    show_segments = {s: int(durations[s]) // SEG_LEN_S for s in set(kind_shows)}
    # Calibration (no delay) only fills the kinds a site type never ran in the cluster runs
    cal = {}
    for machine in sorted({m for c in clusters for m, _ in c.sites}):
        busy = {
            tier: load_busy_times(stat_dir / "timings" / f"{machine}_{port}_{tier}_timing.csv")
            for tier, port in [("gpu", 7010), ("llvm", 7020), ("cpu", 7030)]
        }
        cal[machine] = tier_service_table(kinds, busy["gpu"], busy["llvm"], busy["cpu"])
    runs = load_run_busy(stat_dir, run_globs, clusters)
    tables = {}  # cluster -> machine -> per-kind busy (s) per tier
    for c in clusters:
        tables[c.name] = {}
        for machine in sorted({m for m, _ in c.sites}):
            r = runs[(runs.cluster == c.name) & (runs.machine == machine)]
            tables[c.name][machine], coverage = run_service_table(kinds, cal[machine], r)
            print(f"{c.name} {machine}: {len(r)} run requests; " + ", ".join(
                f"{t} {n}/{len(kinds)} kinds measured (run/calibration {ratio:.2f})"
                for t, (n, ratio) in coverage.items()))

    out_dir.mkdir(parents=True, exist_ok=True)
    arrival_ss, rank_ss, content_ss, decision_ss = np.random.SeedSequence(seed).spawn(4)
    unit_gaps = np.random.default_rng(arrival_ss).exponential(1.0, n_viewers)
    # one child stream per attempt (representative-window search), so every attempt is reproducible
    content_kids, decision_kids = content_ss.spawn(max_attempts), decision_ss.spawn(max_attempts)

    # =========================================================================
    # Generate viewer paths per alpha, then place viewers in time per cluster
    # =========================================================================
    meta = []
    for alpha in alphas:
        probs, used_rank = two_level_popularity(
            kinds, kind_shows, catalog, alpha, zipf_cutoff, np.random.default_rng(rank_ss), show_rank
        )
        combos = show_tables(kind_shows, probs)
        shows = list(combos)
        show_p = np.array([probs[combos[s][0]].sum() for s in shows])

        # Redraw the viewer population until every cluster's window is representative
        closest = None  # (worst deviation, attempt) of the best rejected attempt, for the error
        for attempt in range(max_attempts):
            content_rng = np.random.default_rng(content_kids[attempt])
            decision_rng = np.random.default_rng(decision_kids[attempt])
            paths = [
                viewer_path(shows, show_p, combos, show_segments, viewer, content_rng, decision_rng)
                for _ in range(n_viewers)
            ]
            mean_len = float(np.mean([len(p) for p in paths]))
            # Request mix: how often each kind is requested, not chosen. Counted over every generated
            # path, so it includes the segments watched per show (P(show) * E[segments | show] * ...)
            req_mix = np.bincount([k for p in paths for k, _ in p], minlength=len(kinds)) / sum(map(len, paths))
            expected = pd.Series(req_mix).groupby(np.array(kind_shows)).sum().sort_values(ascending=False)
            windows, worst = {}, 0.0
            for c in clusters:
                caps = cluster_capacity(c.sites, tables[c.name], req_mix)
                c_rho = c.rho or rho
                lam_v, requests, real_rho = fit_viewer_rate(
                    paths, unit_gaps, c_rho, c.sites, tables[c.name], len(kinds),
                    c_rho * caps["total"] / mean_len, pre_roll_s, duration_s, viewer,
                )
                dev = share_deviation(show_shares(requests, kind_shows), expected)
                worst = max(worst, dev if abs(real_rho - c_rho) <= 0.01 else float("inf"))
                if worst > show_share_tol:
                    break
                windows[c.name] = (c, caps, c_rho, lam_v, requests, real_rho, dev)
            if worst <= show_share_tol:
                break
            if closest is None or worst < closest[0]:
                closest = (worst, attempt)
        else:
            raise SystemExit(f"[Error] alpha {alpha}: no representative window in {max_attempts} attempts "
                             f"(closest: attempt {closest[1]}, show share off by {closest[0]:.3f}); "
                             f"raise show_share_tol or max_attempts")

        print(f"\nshow popularity ranking: {', '.join(used_rank)}")
        print(f"representative window: attempt {attempt} (show share tolerance {show_share_tol})")
        print_summary(alpha, paths, kinds, kind_shows, viewer)

        write_rows(
            out_dir / f"seq_a{alpha}_viewers.csv",
            ["user_id", "step", "offset_s", "kind_idx", "show", "seg_start", "seg_end"],
            [[uid, step, offset, k, kind_shows[k], s * SEG_LEN_S, (s + 1) * SEG_LEN_S]
             for uid, p in enumerate(paths)
             for step, ((k, s), offset) in enumerate(zip(p, path_offsets(p, viewer)))],
        )

        for c, caps, c_rho, lam_v, requests, real_rho, dev in windows.values():
            lam_req = len(requests) / duration_s
            last_start = -pre_roll_s + unit_gaps.sum() / lam_v
            if last_start < duration_s:
                print(f"[Warning] {c.name}: viewers run out at {last_start:.0f}s, increase n_viewers",
                      file=sys.stderr)
            write_rows(
                out_dir / f"seq_a{alpha}_{c.name}.csv",
                ["req_idx", "t_ms", "path"],
                [[i, round(r.t_s * 1000), segment_path(kinds[r.kind], r.seg)] for i, r in enumerate(requests)],
            )
            n_users = len({r.uid for r in requests})
            first_half = sum(r.t_s < duration_s / 2 for r in requests) / len(requests)
            window = show_shares(requests, kind_shows).reindex(expected.index, fill_value=0.0)
            site_caps = " ".join(
                f"{k.split(':')[1]}={v * duration_s:.0f}" for k, v in caps.items() if k != "total"
            )
            print(
                f"  {c.name}: capacity {caps['total'] * duration_s:.0f} req/{duration_s}s [{site_caps}] "
                f"-> lambda_req {lam_req:.3f}/s, lambda_viewers {lam_v:.4f}/s, "
                f"{len(requests)} requests from {n_users} viewers in window, real rho {real_rho:.3f}, "
                f"first half {first_half:.2f}"
                + (f"  ({c.note})" if c.note else "")
            )
            print("    show share window/expected: " + ", ".join(
                f"{s.removesuffix('.json')} {window[s]:.2f}/{expected[s]:.2f}" for s in expected.index))
            meta.append([alpha, c.name, c_rho, f"{real_rho:.3f}", f"{caps['total']:.4f}", f"{lam_req:.4f}",
                         f"{lam_v:.5f}", f"{mean_len:.3f}", len(requests), n_users, attempt, f"{dev:.3f}",
                         f"{first_half:.2f}", c.note])

    write_rows(
        out_dir / "meta.csv",
        ["alpha", "cluster", "rho", "real_rho", "capacity_rps", "lambda_req_rps", "lambda_viewers_rps",
         "mean_segments_per_viewer", "n_in_window", "viewers_in_window", "attempt", "show_share_dev",
         "first_half", "note"],
        meta,
    )
    print(f"\n[Done] sequences written to {out_dir}")


def sim_viewer_count(viewer_rate: float, pre_roll_s: float, duration_s: float) -> int:
    """[Honest] Viewers to generate so arrivals cover [-pre_roll, duration): mean need + 6 sd (Poisson) + 20."""
    need = viewer_rate * (pre_roll_s + duration_s)
    return int(np.ceil(need + 6 * np.sqrt(need) + 20))


class SummaryAcc:
    """[Honest] Running per-viewer statistics for sim mode: prints exactly what print_summary prints, without
    keeping the viewer paths (a few numbers per viewer + counters)."""

    def __init__(self, params: ViewerParams):
        self.params = params
        self.lens, self.session_s, self.videos, self.combo_changes = [], [], [], []
        self.segs, self.shows, self.kinds = {}, {}, {}
        self.n_flat = 0

    def add(self, path: list[tuple[int, int]], offsets: list[float], kind_shows: list[str]):
        self.lens.append(len(path))
        self.session_s.append(offsets[-1] + self.params.segment_gap_s)
        self.videos.append(sum(seg == 0 for _, seg in path))
        self.combo_changes.append(sum(k1 != k2 and s2 == s1 + 1 for (k1, s1), (k2, s2) in zip(path, path[1:])))
        for k, seg in path:
            self.segs[seg] = self.segs.get(seg, 0) + 1
            self.shows[kind_shows[k]] = self.shows.get(kind_shows[k], 0) + 1
            self.kinds[k] = self.kinds.get(k, 0) + 1
        self.n_flat += len(path)

    def print(self, alpha: float, kinds: list[str]):
        # same expressions as print_summary (value_counts = counts sorted descending, stable on first-seen order)
        lens, session_s = np.array(self.lens), np.array(self.session_s)
        segs = (pd.Series(self.segs) / self.n_flat).sort_index()
        shows = (pd.Series(self.shows) / self.n_flat).sort_values(ascending=False, kind="stable")
        kind_counts = pd.Series(self.kinds).sort_values(ascending=False, kind="stable")
        print(f"\n=== alpha={alpha}: {len(lens)} viewers, {self.n_flat} segment requests ===")
        print(f"segments/viewer: mean {lens.mean():.2f}, median {np.median(lens):.0f}, p90 {np.percentile(lens, 90):.0f}, "
              f"max {lens.max()} | session {session_s.mean():.0f}s | videos/viewer {np.mean(self.videos):.2f} | "
              f"combination changes/viewer {np.mean(self.combo_changes):.2f}")
        print("segment share: " + ", ".join(f"{k * SEG_LEN_S}s {v:.2f}" for k, v in segs.items()))
        print(f"distinct kinds: {len(kind_counts)}/{len(kinds)}, top-10 {kind_counts.iloc[:10].sum() / self.n_flat:.2f}")
        print("show share: " + ", ".join(f"{s} {v:.2f}" for s, v in shows.items()))


def main_sim(out_dir: Path, seed: int, viewer_rate: float, duration_s: float, alphas: list[float]):
    """[Dishonest I/O] SIM MODE: absolute viewer rate, no capacity fit / window redraw; writes seq_a<alpha>.csv
    (req_idx, t_ms, path, viewer_id), seq_a<alpha>_viewers.csv and meta.csv to out_dir. Viewer v = attempt 0's
    streams of experiment mode (prefix-stable: more viewers never change earlier ones).
    STREAMING (12-14, ticket 06): viewers are drawn and written one at a time; their requests wait in a heap
    keyed (t, viewer, step) = the order of place_viewers' stable sort, and leave it once t < the next viewer's
    start (starts rise, offsets >= 0: no later viewer can come earlier). Memory ~ viewers watching at once,
    not the whole run; output byte-identical to the old in-memory version (place_viewers + print_summary)."""
    viewer = ViewerParams()
    script_dir = Path(__file__).resolve().parent
    kinds = load_kinds(script_dir / "request_kind.txt")
    durations = pd.read_csv(script_dir / "video_duration.csv").set_index("video")["duration"]
    catalog = json.loads((script_dir / "show_options.json").read_text(encoding="utf-8"))
    kind_shows = [re.search(r"/show/([^/]+)/", k).group(1) for k in kinds]
    show_segments = {s: int(durations[s]) // SEG_LEN_S for s in set(kind_shows)}
    n_viewers = sim_viewer_count(viewer_rate, PRE_ROLL_S, duration_s)

    out_dir.mkdir(parents=True, exist_ok=True)
    arrival_ss, rank_ss, content_ss, decision_ss = np.random.SeedSequence(seed).spawn(4)
    unit_gaps = np.random.default_rng(arrival_ss).exponential(1.0, n_viewers)
    last_start = -PRE_ROLL_S + unit_gaps.sum() / viewer_rate
    if last_start < duration_s:
        raise SystemExit(f"[Error] viewers run out at {last_start:.0f} s < duration {duration_s} s (should not happen)")
    starts = -PRE_ROLL_S + np.cumsum(unit_gaps) / viewer_rate  # same expression as place_viewers
    meta = []
    for alpha in alphas:
        probs, used_rank = two_level_popularity(
            kinds, kind_shows, catalog, alpha, ZIPF_CUTOFF, np.random.default_rng(rank_ss), SHOW_RANK
        )
        combos = show_tables(kind_shows, probs)
        shows = list(combos)
        show_p = np.array([probs[combos[s][0]].sum() for s in shows])
        content_rng = np.random.default_rng(content_ss.spawn(1)[0])
        decision_rng = np.random.default_rng(decision_ss.spawn(1)[0])
        acc = SummaryAcc(viewer)
        heap: list[tuple[float, int, int, int, int]] = []
        n_req = n_users = 0
        with (out_dir / f"seq_a{alpha}_viewers.csv").open("w", newline="", encoding="utf-8") as fv, \
             (out_dir / f"seq_a{alpha}.csv").open("w", newline="", encoding="utf-8") as fs:
            wv, ws = csv.writer(fv), csv.writer(fs)
            wv.writerow(["user_id", "step", "offset_s", "kind_idx", "show", "seg_start", "seg_end"])
            ws.writerow(["req_idx", "t_ms", "path", "viewer_id"])

            def emit_before(t_limit: float):
                nonlocal n_req
                while heap and heap[0][0] < t_limit:
                    t, uid, _, kind, seg = heapq.heappop(heap)
                    ws.writerow([n_req, round(t * 1000), segment_path(kinds[kind], seg), uid])
                    n_req += 1

            for uid in range(n_viewers):
                path = viewer_path(shows, show_p, combos, show_segments, viewer, content_rng, decision_rng)
                offsets = path_offsets(path, viewer)
                wv.writerows([uid, step, offset, k, kind_shows[k], s * SEG_LEN_S, (s + 1) * SEG_LEN_S]
                             for step, ((k, s), offset) in enumerate(zip(path, offsets)))
                acc.add(path, offsets, kind_shows)
                start = starts[uid]
                emit_before(start)
                if start >= duration_s:
                    continue  # place_viewers stops here; paths are still drawn (streams, viewers file)
                placed = False
                for step, ((kind, seg), offset) in enumerate(zip(path, offsets)):
                    t = start + offset
                    if 0 <= t < duration_s:
                        heapq.heappush(heap, (float(t), uid, step, kind, seg))
                        placed = True
                n_users += placed
            emit_before(float("inf"))
        if n_req == 0:
            raise SystemExit(f"[Error] alpha {alpha}: no request in the window (viewer rate too low?)")
        print(f"\nshow popularity ranking: {', '.join(used_rank)}")
        acc.print(alpha, kinds)
        mean_len = float(np.mean(acc.lens))
        print(f"  sim: viewer rate {viewer_rate}/s -> {n_req} requests ({n_req / duration_s:.4f}/s) "
              f"from {n_users} viewers in the {duration_s} s window")
        meta.append([alpha, seed, viewer_rate, duration_s, PRE_ROLL_S, n_viewers, f"{mean_len:.3f}",
                     n_req, f"{n_req / duration_s:.4f}", n_users])
    write_rows(
        out_dir / "meta.csv",
        ["alpha", "seed", "viewer_rate_rps", "duration_s", "pre_roll_s", "viewers_generated",
         "mean_segments_per_viewer", "n_requests", "lambda_req_rps", "viewers_in_window"],
        meta,
    )
    print(f"\n[Done] sim-mode sequences written to {out_dir}")


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="OBM request sequence generator (viewer model)")
    ap.add_argument("--seed", type=int, default=2037, help="random seed (default 2037, the current set)")
    ap.add_argument("--out-dir", type=Path, help="output folder (default servers_benchmark/sequences/)")
    ap.add_argument("--rho", type=float, default=0.8, help="offered load / cluster capacity (default 0.8, the current sets)")
    ap.add_argument("--duration", type=float, default=600, help="replay window in s (default 600, the current sets)")
    ap.add_argument("--mode", choices=["experiment", "sim"], default="experiment",
                    help="experiment (default: capacity-fitted rho, cluster files) or sim (absolute viewer rate, viewer_id)")
    ap.add_argument("--viewer-rate", type=float, help="sim mode: viewer arrival rate per s (testbed c1 rho 0.8 ~ 0.09)")
    ap.add_argument("--alpha", type=float, nargs="+", help="sim mode: Zipf alpha(s) (default 0.5 1.2)")
    ap.add_argument("--tag", help="sim mode: output sim/seq/<tag>/ (or give --out-dir)")
    args = ap.parse_args()
    if args.mode == "sim":
        if args.viewer_rate is None or args.viewer_rate <= 0:
            ap.error("--mode sim needs --viewer-rate > 0")
        if args.rho != 0.8:
            ap.error("--rho is experiment mode only (sim mode: --viewer-rate; rho is a sim output)")
        if (args.tag is None) == (args.out_dir is None):
            ap.error("--mode sim needs exactly one of --tag (-> sim/seq/<tag>/) or --out-dir")
        if args.duration <= 0:
            ap.error("--duration must be > 0")
        out = args.out_dir or Path(__file__).resolve().parent.parent / "sim" / "seq" / args.tag
        dur = int(args.duration) if args.duration.is_integer() else args.duration
        main_sim(out, args.seed, args.viewer_rate, dur, args.alpha or ALPHAS)
        sys.exit(0)
    if args.viewer_rate is not None or args.alpha is not None or args.tag is not None:
        ap.error("--viewer-rate / --alpha / --tag are sim mode only (--mode sim)")
    if args.seed != 2037 and args.out_dir is None:
        ap.error("a seed other than 2037 needs --out-dir (keeps the current set in sequences/)")
    if args.rho != 0.8 and args.out_dir is None:
        ap.error("a rho other than 0.8 needs --out-dir (keeps the current set in sequences/)")
    if not 0 < args.rho < 1:
        ap.error("--rho must be in (0, 1)")
    if args.duration != 600 and args.out_dir is None:
        ap.error("a duration other than 600 needs --out-dir (keeps the current set in sequences/)")
    if args.duration <= 0:
        ap.error("--duration must be > 0")
    dur = int(args.duration) if args.duration.is_integer() else args.duration  # 600 stays int: same output as before
    main(args.out_dir, args.seed, args.rho, dur)
