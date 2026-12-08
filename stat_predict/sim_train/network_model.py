"""Mechanistic network model training and asset path catalog export for rust_sim.

Methods follow temp/calib1/asset_fit.py, temp/calib1/gap_fit.py, temp/calib1/first_looks.py,
and timing_model.md sec 1 rows 5-9:
  - Asset fetch (D169, per file): q0 + q1 * RTT (per request) + n_fetch * (e0_ms + r_rtt * RTT)
    + video_MB * (v1 * RTT + v2 * RTT^2); n_fetch = own-segment files + duplicate asks (no cache) or the missed own
    files (Alfu; hits ~0); next-segment files are fetched during the render (not in asset_ms), they only fill the
    Alfu cache. Fit jointly on cache-run requests (exact logged misses, RTT 30-100) + per-RTT means of no-cache rows
    (RTT 0-200)
  - Legs:        req_rtt * RTT + head_rtt * RTT  (total ~ 2.09 * RTT)
  - Body:        (a0_ms + a_rtt * RTT) + (b0_ms_per_mb + b_rtt_per_mb * RTT) * resp_MB
  - Untimed U:   empirical quantile table by RTT of max(0, net_ms - total_rtt * RTT)

Bounded memory: streams site logs and run CSVs one file at a time.
"""

from dataclasses import dataclass
from pathlib import Path
import re
from urllib.parse import unquote

import numpy as np
import pandas as pd
from scipy.optimize import least_squares, nnls

from data import INCLUDED_DATASETS, REPO_ROOT, classify_run, discover_run_csvs, machine_of_worker
from show_assets import ShowAssets, catalogue_paths

SMALL_THRESHOLD_BYTES = 100_000
IW_MB = 0.0146  # 10 MSS = 14.6 KB TCP initial congestion window (RFC 6928)
N_U_QUANTILES = 1001

_RE_ASSET = re.compile(r"^\[(\d+):(\d+):(\d+)\.(\d+)\]\t\[ASSET\] (added|hit) (\d+) B.*\| (\S+)")
_RE_ARR = re.compile(r"^request '(.+)' arrived")
_RE_TOOK = re.compile(r"took (\d+)ms \(queue: (\d+)ms, asset: (\d+)ms")
_RE_SEG = re.compile(r"_seg_(\d+)_")
MAJORITY = 0.5  # a logged file belongs to a path if it appears in >= half of the path's requests
NOCACHE_MEAN_WEIGHT = 2000  # each no-cache RTT mean counts like this many cache-run requests in the joint fit


@dataclass
class NetworkModelResult:
    asset_params: dict[str, float]
    legs_params: dict[str, float]
    body_params: dict[str, float]
    u_table: pd.DataFrame
    asset_paths: pd.DataFrame
    asset_files: dict[str, list[tuple[int, str, int]]]  # path -> [(bytes, resource, next_seg 0 / 1)]
    asset_two_phase: dict[str, float] | None = None


def classify_asset_phase_track(res: str, path: str = "") -> tuple[int, str]:
    """[Honest] Structural classification of an asset resource into (phase, track_group) matching Dana's
    Experience.dn / DataGet.dn:
      phase 1 = serial Experience.dn DataGet (show JSON, variant/UI icons, meta/*.json, timelines)
      phase 2 = parallel per-track DataGet (.h264, .mask, .af, first-frame overlay images)
    """
    _ = path
    if res.startswith("/shows/") or res.endswith(".json"):
        return (1, "p1")
    if "/icons/ui/" in res or res.endswith(
        ("spider_blocker.png", "spider_blocker_on.png", "timeline_warning.png", "leaves.png")
    ):
        return (1, "p1")
    if "/forecaster/" in res:
        if "/video/" in res:
            return (2, "fc_video")
        if "/map/" in res or "map_osm" in res or "map_sketch" in res:
            return (2, "fc_map")
        if "/time/" in res or "time_osm" in res:
            return (2, "fc_time")
        if "/overlays/" in res or "weather_osm" in res or "weather_sym" in res:
            return (2, "fc_weather")
        return (2, "fc_other")
    if "/forest/" in res:
        m = re.search(r"(layer\d+)", res)
        ext = "mask" if res.endswith(".mask") else "vid"
        return (2, f"for_{m.group(1)}_{ext}" if m else "for_other")
    if "/f1/" in res:
        if res.endswith(".h264"):
            return (2, "f1_drv_vid" if "driver" in res else "f1_main_vid")
        if "track_bahrain_seg_" in res or "bahrain_track.png" in res:
            return (2, "f1_track_bg")
        if "track_bahrain_" in res or "/icons/driver_" in res:
            return (2, "f1_track_drv")
        return (2, "f1_other")
    if "/avoid/" in res:
        return (2, "sp_vid" if res.endswith(".h264") else "sp_overlay")
    return (2, "other")


def assign_path_file_phases(
    files: list[tuple[int, str, int]], path: str = ""
) -> list[tuple[int, str, int, int, str]]:
    """[Honest] Assign (bytes, resource, next, phase, track) to every file of a path while
    PRESERVING the exact input row order (so Alfu/Alru cache insertion order stays byte-identical):
      next=1  -> phase=0, track=""   (next-segment prefetch: fills Alfu, 0 asset time)
      phase=1 -> track="p1"          (serial Phase 1)
      phase=2 -> track="<track_id>"  (parallel Phase 2 across tracks, serial within track)
      phase=3 -> track=""            (lazy late-frame image in anim_img track: fills Alfu, 0 asset time)
    """
    p2_groups: dict[str, list[tuple[int, str]]] = {}
    res_meta: dict[str, tuple[int, str]] = {}
    for b, res, nx in files:
        if nx:
            continue
        ph, tg = classify_asset_phase_track(res, path)
        if ph == 1:
            res_meta[res] = (1, "p1")
        else:
            p2_groups.setdefault(tg, []).append((b, res))

    for tg in sorted(p2_groups):
        items = p2_groups[tg]
        afs = [(b, r) for b, r in items if r.endswith(".af")]
        imgs = [(b, r) for b, r in items if not r.endswith(".af")]
        if afs and imgs:
            by_dir: dict[str, list[tuple[int, str]]] = {}
            for b, r in imgs:
                by_dir.setdefault(str(Path(r).parent), []).append((b, r))
            for i_d, (_dk, lst) in enumerate(sorted(by_dir.items())):
                lst_s = sorted(lst, key=lambda x: x[1])
                trk = f"{tg}_{i_d}"
                if i_d == 0:
                    for _, r in afs:
                        res_meta[r] = (2, trk)
                res_meta[lst_s[0][1]] = (2, trk)
                for _, r in lst_s[1:]:
                    res_meta[r] = (3, "")
        else:
            for _, r in items:
                res_meta[r] = (2, tg)

    return [
        (b, res, 1, 0, "") if nx else (b, res, 0, res_meta[res][0], res_meta[res][1])
        for b, res, nx in files
    ]


def predict_two_phase_file_ms(bytes_sz: int, d: float, p: dict[str, float]) -> float:
    """[Honest] Deterministic A-1 per-file fetch time (ms):
    e0 + r1*d + [MB > IW] * ((c1*d + c2*d^2)*log2(1 + MB/IW) + (s1*d + s2*d^2)*sqrt(MB) + v0*MB).
    """
    mb = bytes_sz / 1e6
    t = p["e0_ms"] + p["r1_rtt"] * d
    if mb > IW_MB:
        l2 = float(np.log2(1.0 + mb / IW_MB))
        sq = float(np.sqrt(mb))
        t += (
            (p["c1_rtt"] * d + p["c2_rtt2"] * d * d) * l2
            + (p["s1_rtt"] * d + p["s2_rtt2"] * d * d) * sq
            + p["v0_ms_per_mb"] * mb
        )
    return t


def predict_two_phase_asset_ms(
    n_p1_miss: float,
    n_p1_hit: float,
    tracks_miss: dict[str, list[int]],
    tracks_hit: dict[str, int],
    d: float,
    p: dict[str, float],
) -> float:
    """[Honest] Deterministic A-1 asset time (ms): Phase 1 serial + Phase 2 max across tracks, q1_rtt = 0."""
    t = p["q0_ms"] + n_p1_miss * (p["e0_ms"] + p["r1_rtt"] * d) + n_p1_hit * p["hit_ms"]
    all_trks = set(tracks_miss) | set(tracks_hit)
    if not all_trks:
        return t
    p2 = 0.0
    for trk in all_trks:
        tt = tracks_hit.get(trk, 0) * p["hit_ms"]
        for b in tracks_miss.get(trk, ()):
            tt += predict_two_phase_file_ms(b, d, p)
        if tt > p2:
            p2 = tt
    return t + p2


def _is_psc_path(path: str) -> bool:
    parts = path.split("/")
    if len(parts) <= 10:
        return False
    tok = parts[10]
    return ("+" in tok) or ("*" in tok)


def _path_kind(path: str) -> str:
    parts = path.split("/")
    if len(parts) > 5:
        parts[4] = "T0"
        parts[5] = "T1"
    return "/".join(parts)


def parse_asset_site_log(log_path: Path) -> dict[str, list[tuple[int, str]]]:
    """[Dishonest I/O] Stream one site log file and extract path -> [(bytes, resource), ...]."""
    found: dict[str, list[tuple[int, str]]] = {}
    cur_path: str | None = None
    cur_items: list[tuple[int, str]] = []
    with log_path.open("r", errors="replace") as fh:
        for ln in fh:
            m = _RE_ARR.match(ln)
            if m:
                cur_path = unquote(m.group(1))
                cur_items = []
                continue
            m = _RE_ASSET.match(ln)
            if m and cur_path is not None:
                cur_items.append((int(m.group(6)), m.group(7)))
                continue
            if _RE_TOOK.search(ln) and cur_path is not None:
                if cur_items and cur_path not in found and not _is_psc_path(cur_path):
                    found[cur_path] = cur_items
                cur_path = None
    return found


def is_next_segment(path: str, resource: str) -> bool:
    """[Honest] A resource of a LATER segment than the request's own (t0 = 5th '/' part): next-segment prefetch."""
    m = _RE_SEG.search(resource)
    try:
        t0 = int(path.split("/")[4])
    except (IndexError, ValueError):
        return False
    return m is not None and int(m.group(1)) > t0


def parse_asset_requests(log_path: Path) -> list[dict]:
    """[Dishonest I/O] Stream one cache-run site log -> per request: path, [(kind, bytes, resource, t_ms, after_took)]."""
    out: list[dict] = []
    cur: dict | None = None
    with log_path.open("r", errors="replace") as fh:
        for ln in fh:
            m = _RE_ARR.match(ln)
            if m:
                cur = {"path": unquote(m.group(1)), "items": [], "took": False, "asset_ms": None}
                out.append(cur)
                continue
            if cur is None:
                continue
            m = _RE_ASSET.match(ln)
            if m:
                t = ((int(m.group(1)) * 60 + int(m.group(2))) * 60 + int(m.group(3))) * 1000 + int(m.group(4))
                cur["items"].append((m.group(5), int(m.group(6)), m.group(7), t, cur["took"]))
                continue
            m = _RE_TOOK.search(ln)
            if m and not cur["took"]:
                cur["took"] = True
                cur["asset_ms"] = int(m.group(3))
    return [r for r in out if r["items"] and not _is_psc_path(r["path"])]


def build_asset_catalog(stat_root: Path) -> tuple[pd.DataFrame, dict[str, list[tuple[int, str, int]]], pd.DataFrame]:
    """[Dishonest I/O] Per-path asset catalog from cache-run [ASSET] site logs (D169) + resp_bytes from CSVs.

    Own files = own-segment resources seen in >= MAJORITY of the path's requests (drops async adds of the previous
    request that the log attributes to this one; max bytes); n_dup = median per request of
    repeated own-file asks (a no-cache site fetches them again); next-segment files kept separately (Alfu cache only).
    Also returns per cache-run request (rtt, split, n_miss, n_hit, video_MB_miss, asset_ms) for the per-file fit.
    Train runs only (meta.split == "train"; with --all-data every run is train): paths seen only in hold-out runs
    are filled later by add_derived_paths like never-logged catalogue paths (D168, 12-08 review A1).
    Bounded memory: one site log or run CSV at a time.
    """
    logs: list[tuple[Path, float, str]] = []
    for ds in INCLUDED_DATASETS:
        ds_dir = stat_root / ds
        if not ds_dir.exists():
            continue
        for log_f in sorted(ds_dir.rglob("*Al*u*_site_*.log")):
            if "_e_" in log_f.name or log_f.name.endswith("_e.log") or "PSC" in log_f.name:
                continue
            m = re.match(r"(.+)_site_(\w+)\.log$", log_f.name)
            meta = classify_run(log_f.with_name(m.group(1) + ".csv"), stat_root)
            if meta.split != "train":
                continue  # D168: the train-only catalogue never sees hold-out runs (12-08 review A1)
            logs.append((log_f, meta.d_om if m.group(2).startswith("om") else meta.d_rs, meta.split))

    # pass 1: in how many of a path's requests does each resource appear? Async adds of the PREVIOUS request
    # (next-segment prefetch, late video) are logged after the next 'arrived' line -> random other-show files;
    # a file belongs to the path only if it appears in >= MAJORITY of the path's requests.
    n_req: dict[str, int] = {}
    seen: dict[tuple[str, str], int] = {}
    for log_f, _, _ in logs:
        for req in parse_asset_requests(log_f):
            p = req["path"]
            n_req[p] = n_req.get(p, 0) + 1
            for res in {it[2] for it in req["items"]}:
                seen[(p, res)] = seen.get((p, res), 0) + 1

    def belongs(p: str, res: str) -> bool:
        return seen.get((p, res), 0) >= MAJORITY * n_req[p]

    # pass 2: own / next lists, dup asks, per-request misses (belonging files only)
    own: dict[str, dict[str, int]] = {}
    nxt: dict[str, dict[str, int]] = {}
    dups: dict[str, list[int]] = {}
    reqs: list[tuple] = []
    reqs_2p: list[tuple] = []  # (rtt, split, n_p1_miss, n_p1_hit, tracks_miss_bytes, tracks_hit_n, asset_ms)
    for log_f, rtt, split in logs:
        for req in parse_asset_requests(log_f):
            p = req["path"]
            o, nx = own.setdefault(p, {}), nxt.setdefault(p, {})
            asks: list[str] = []
            n_miss = n_hit = 0
            vmb = 0.0
            n_p1_m = n_p1_h = 0
            tr_raw_m: dict[str, list[tuple[int, str]]] = {}
            tr_h: dict[str, int] = {}
            for kind, b, res, t, after in req["items"]:
                if not belongs(p, res):
                    continue
                if is_next_segment(p, res):
                    nx[res] = max(nx.get(res, 0), b)
                    continue
                o[res] = max(o.get(res, 0), b)
                if not after:
                    asks.append(res)
                    ph, tg = classify_asset_phase_track(res, p)
                    if kind == "added":
                        n_miss += 1
                        vmb += b / 1e6 if b >= SMALL_THRESHOLD_BYTES else 0.0
                        if ph == 1:
                            n_p1_m += 1
                        else:
                            tr_raw_m.setdefault(tg, []).append((b, res))
                    else:
                        n_hit += 1
                        if ph == 1:
                            n_p1_h += 1
                        else:
                            tr_h[tg] = tr_h.get(tg, 0) + 1
            dups.setdefault(p, []).append(len(asks) - len(set(asks)))
            if req["asset_ms"] is not None:
                reqs.append((rtt, split, n_miss, n_hit, vmb, float(req["asset_ms"])))
                tr_m_bytes: dict[str, list[int]] = {}
                for tg, items in tr_raw_m.items():
                    afs = [b for b, r in items if r.endswith(".af")]
                    imgs = [(b, r) for b, r in items if not r.endswith(".af")]
                    if afs and imgs:
                        by_d: dict[str, list[tuple[int, str]]] = {}
                        for b, r in imgs:
                            by_d.setdefault(str(Path(r).parent), []).append((b, r))
                        for i_d, (_dk, lst) in enumerate(sorted(by_d.items())):
                            lst_s = sorted(lst, key=lambda x: x[1])
                            trk = f"{tg}_{i_d}"
                            tr_m_bytes[trk] = (list(afs) if i_d == 0 else []) + [lst_s[0][0]]
                    else:
                        tr_m_bytes[tg] = [b for b, _ in items]
                reqs_2p.append((rtt, split, n_p1_m, n_p1_h, tr_m_bytes, tr_h, float(req["asset_ms"])))

    # Gather median response size (size_bytes) per path across non-PSC runs (streaming per CSV)
    resp_lists: dict[str, list[int]] = {}
    for csv_f in discover_run_csvs(stat_root):
        meta = classify_run(csv_f, stat_root)
        if meta.is_psc or meta.split != "train":
            continue  # hold-out paths get derived rows (add_derived_paths), D168 / 12-08 review A1
        df = pd.read_csv(csv_f, usecols=["status", "size_bytes", "path"])
        ok = df[(df["status"] == 200) & (df["size_bytes"] > 0)]
        for p, s in zip(ok["path"].values, ok["size_bytes"].values):
            resp_lists.setdefault(p, []).append(int(s))

    resp_med: dict[str, int] = {p: int(round(float(np.median(v)))) for p, v in resp_lists.items()}
    resp_rule = RespRule(resp_med, load_path_features())  # logged path without a measured 200 response (E7, D183)

    rows: list[dict] = []
    path_files: dict[str, list[tuple[int, str, int]]] = {}
    for p in sorted(p for p in own if own[p]):
        files = own[p]
        small = [b for b in files.values() if b < SMALL_THRESHOLD_BYTES]
        video = [b for b in files.values() if b >= SMALL_THRESHOLD_BYTES]
        rows.append(
            {
                "path": p,
                "n_small": len(small),
                "n_dup": float(np.median(dups[p])),
                "small_bytes": sum(small),
                "n_video": len(video),
                "video_bytes": sum(video),
                "resp_bytes": resp_med[p] if p in resp_med else resp_rule.predict(p),
                "n_next": len(nxt[p]),
                "next_bytes": sum(nxt[p].values()),
            }
        )
        path_files[p] = [(b, r, 0) for r, b in sorted(files.items())] + [(b, r, 1) for r, b in sorted(nxt[p].items())]
    catalog_df = pd.DataFrame(
        rows,
        columns=["path", "n_small", "n_dup", "small_bytes", "n_video", "video_bytes", "resp_bytes", "n_next", "next_bytes"],
    )
    catalog_df.attrs["resp_measured"] = resp_med  # add_derived_paths' size rule learns from MEASURED sizes only
    cache_reqs_df = pd.DataFrame(reqs, columns=["rtt", "split", "n_miss", "n_hit", "video_MB", "asset_ms"])
    cache_reqs_df.attrs["reqs_2p"] = reqs_2p
    return catalog_df, path_files, cache_reqs_df


def load_mct_none_network_dataset(stat_root: Path, asset_paths_df: pd.DataFrame) -> pd.DataFrame:
    """[Dishonest I/O] Stream all mct_none_*.csv runs across INCLUDED_DATASETS into a compact DataFrame."""
    meta_map = {
        r.path: (float(r.n_small) + float(r.n_video) + float(r.n_dup), int(r.n_video), float(r.video_bytes) / 1e6)
        for r in asset_paths_df.itertuples(index=False)
    }
    chunks: list[pd.DataFrame] = []
    usecols = ["status", "worker", "asset_ms", "net_ms", "client_net_ms", "size_bytes", "path"]
    for csv_f in discover_run_csvs(stat_root):
        meta = classify_run(csv_f, stat_root)
        if not meta.is_mct_none:
            continue
        df = pd.read_csv(csv_f, usecols=usecols)
        df = df[(df["status"] == 200) & (df["worker"].str.contains(":70", na=False))].copy()
        if len(df) == 0:
            continue
        machines = machine_of_worker(df["worker"])
        d = np.where(machines == "rs", meta.d_rs, meta.d_om)
        paths = df["path"].to_numpy(dtype=object)
        ns = np.array([meta_map[p][0] if p in meta_map else np.nan for p in paths], dtype=np.float64)
        nv = np.array([meta_map[p][1] if p in meta_map else np.nan for p in paths], dtype=np.float64)
        vmb = np.array([meta_map[p][2] if p in meta_map else np.nan for p in paths], dtype=np.float64)
        chunks.append(
            pd.DataFrame(
                {
                    "dataset": meta.dataset,
                    "tag": meta.tag,
                    "split": meta.split,
                    "machine": machines,
                    "d": d,
                    "n_small": ns,  # n_fetch: own files + duplicate asks (each a full fetch without a cache)
                    "n_video": nv,
                    "n_files": ns + nv,
                    "video_MB": vmb,
                    "resp_MB": df["size_bytes"].to_numpy(dtype=np.float64) / 1e6,
                    "asset_ms": df["asset_ms"].to_numpy(dtype=np.float64),
                    "net_ms": df["net_ms"].to_numpy(dtype=np.float64),
                    "client_net_ms": df["client_net_ms"].to_numpy(dtype=np.float64),
                    "path": paths,
                }
            )
        )
    return pd.concat(chunks, ignore_index=True)


def _asset_cols(n_fetch, vmb, d, nocache: bool = False) -> list:
    return [np.ones(len(d)), d, n_fetch, n_fetch * d, vmb * d, vmb * d * d, d if nocache else np.zeros(len(d))]


def fit_asset_params(df: pd.DataFrame, cache_reqs: pd.DataFrame) -> dict[str, float]:
    """[Honest] D169 per-file asset model, ONE NNLS on two sources:
    (1) cache-run requests (exact logged misses): asset_ms = q0 + q1 d + n_miss (e0 + R d) + missed video MB (v1 d + v2 d^2);
    (2) per-RTT MEANS of no-cache rows (n_fetch = own files + dup asks, all own video MB) + nocache_rtt x d (extra RTTs a
        site without an asset cache pays per request; 12-07 v2 nocache_gap.py: the cache-run fit alone is -18 % on no-cache
        rows at every d >= 30) [cause inferred: the previous request's next-segment fetch overlapping, or uncached re-asks].
        Each mean is weighted like NOCACHE_MEAN_WEIGHT requests, relative to its own mean (anchors RTT 0 / 10 / 200).
    """
    M = np.column_stack(_asset_cols(cache_reqs["n_miss"].to_numpy(float), cache_reqs["video_MB"].to_numpy(float), cache_reqs["rtt"].to_numpy(float)))
    y = cache_reqs["asset_ms"].to_numpy(float)
    ref = float(np.mean(y)) if len(y) else 1.0
    sub = df.dropna(subset=["n_small", "video_MB", "asset_ms"])
    rows, ys = [], []
    for d, g in sub.groupby("d"):
        w = np.sqrt(NOCACHE_MEAN_WEIGHT) * ref / g["asset_ms"].mean()
        rows.append(np.array(_asset_cols(np.array([g["n_small"].mean()]), np.array([g["video_MB"].mean()]), np.array([float(d)]), True)).ravel() * w)
        ys.append(g["asset_ms"].mean() * w)
    c, _ = nnls(np.vstack([M] + rows), np.concatenate([y, ys]))
    d = sub["d"].to_numpy(float)
    pred = np.column_stack(_asset_cols(sub["n_small"].to_numpy(float), sub["video_MB"].to_numpy(float), d, True)) @ c
    m = (d >= 10.0) & (pred > 0)
    sigma_log = float(np.std(np.log(sub["asset_ms"].to_numpy(float)[m] / pred[m]), ddof=1)) if m.sum() > 1 else 0.0
    return {
        "q0_ms": float(c[0]),
        "q1_rtt": float(c[1]),
        "e0_ms": float(c[2]),
        "r_rtt": float(c[3]),
        "v1_rtt_per_mb": float(c[4]),
        "v2_rtt2_per_mb": float(c[5]),
        "nocache_rtt": float(c[6]),
        "sigma_log": sigma_log,
        "n_cache_reqs": int(len(cache_reqs)),
    }


def fit_asset_two_phase(
    df: pd.DataFrame,
    reqs_2p: list[tuple],
    asset_files: dict[str, list[tuple[int, str, int]]],
    asset_paths_df: pd.DataFrame,
) -> dict[str, float]:
    """[Honest] Deterministic A-1 two-phase asset fit (Phase 1 serial + Phase 2 parallel track-max,
    TCP slow-start log2 + AIMD sqrt + linear MB, q1_rtt = 0, NO stochastic spread).
    Jointly fits on (1) train mct_none grouped by (path, d), (2) per-RTT no-cache means (anchors d=0..200
    and keeps d=30 / d=60 unbiased for E4c), and (3) train Alfu cache-run requests.
    """
    ndup_map = dict(zip(asset_paths_df["path"], asset_paths_df["n_dup"]))
    pinfo: dict[str, tuple[int, float, dict[str, list[int]]]] = {}
    for p, flist in asset_files.items():
        assigned = assign_path_file_phases(flist, p)
        n_p1 = sum(1 for _, _, nx, ph, _ in assigned if nx == 0 and ph == 1)
        trks: dict[str, list[int]] = {}
        for b, _, nx, ph, trk in assigned:
            if nx == 0 and ph == 2:
                trks.setdefault(trk, []).append(b)
        pinfo[p] = (n_p1, float(ndup_map.get(p, 0.0)), trks)

    sub = df.dropna(subset=["asset_ms", "d", "path"])
    nc_grp: dict[tuple[str, float], list[float]] = {}
    rtt_rows: dict[float, list[tuple[str, float]]] = {}
    for r in sub.itertuples(index=False):
        if r.path not in pinfo:
            continue
        d = float(r.d)
        y = float(r.asset_ms)
        nc_grp.setdefault((r.path, d), []).append(y)
        rtt_rows.setdefault(d, []).append((r.path, y))
    nc_items = [(p, d, float(np.mean(ys)), float(np.sqrt(len(ys)))) for (p, d), ys in nc_grp.items()]
    rtt_anchors = [
        (d, items, float(np.mean([y for _, y in items])), float(np.sqrt(NOCACHE_MEAN_WEIGHT)))
        for d, items in sorted(rtt_rows.items())
    ]

    # Deterministic even subsample of train Alfu requests (keeps fit fast and reproducible)
    tr_2p = [r for r in reqs_2p if r[1] == "train"]
    step = max(1, len(tr_2p) // 4000)
    af_sub = tr_2p[::step]
    # Per-RTT mean of Alfu requests as a CONSTANT denominator (never divide by noisy per-request y,
    # which biases least-squares toward the harmonic mean E[y]*(1 - CV^2) ~ -6..9%!)
    af_rtt_ys: dict[float, list[float]] = {}
    for r in af_sub:
        af_rtt_ys.setdefault(float(r[0]), []).append(float(r[6]))
    af_rtt_mean = {d: max(float(np.mean(ys)), 100.0) for d, ys in af_rtt_ys.items()}

    keys = ["q0_ms", "e0_ms", "r1_rtt", "hit_ms", "c1_rtt", "c2_rtt2", "s1_rtt", "s2_rtt2", "v0_ms_per_mb"]
    x0 = np.array([80.0, 5.0, 2.2, 4.0, 0.4, 0.001, 4.5, 0.02, 5.0], dtype=np.float64)
    lb = np.array([0.0, 0.0, 1.5, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0], dtype=np.float64)
    ub = np.array([300.0, 25.0, 3.0, 30.0, 5.0, 0.1, 25.0, 0.2, 100.0], dtype=np.float64)

    def unpack(x: np.ndarray) -> dict[str, float]:
        return {k: float(v) for k, v in zip(keys, x)}

    def resid(x: np.ndarray) -> np.ndarray:
        pr = unpack(x)
        res: list[float] = []
        pred_cache: dict[tuple[str, float], float] = {}
        for p, d, y_mean, w in nc_items:
            n_p1, n_dup, trks = pinfo[p]
            # Without an asset cache, duplicate asks are re-fetched over the network (Phase 1 serial)
            yhat = predict_two_phase_asset_ms(n_p1 + n_dup, 0.0, trks, {}, d, pr)
            pred_cache[(p, d)] = yhat
            res.append(w * (yhat - y_mean) / max(y_mean, 100.0))
        for d, items, y_mean, w in rtt_anchors:
            mean_hat = float(np.mean([pred_cache[(p, d)] for p, _ in items]))
            res.append(w * (mean_hat - y_mean) / max(y_mean, 100.0))
        for rtt, _sp, n_p1_m, n_p1_h, tr_m, tr_h, y in af_sub:
            yhat = predict_two_phase_asset_ms(n_p1_m, n_p1_h, tr_m, tr_h, rtt, pr)
            res.append(0.5 * (yhat - y) / af_rtt_mean[float(rtt)])
        return np.array(res, dtype=np.float64)

    sol = least_squares(resid, x0, bounds=(lb, ub), max_nfev=100)
    out = unpack(sol.x)
    out["iw_mb"] = IW_MB
    return out


def fit_legs_rtt(df: pd.DataFrame) -> dict[str, float]:
    """[Honest] Refit legs RTT multiplier from per-RTT 25th percentile of net_ms (clean 1st mode, excl. Dana recycle)."""
    sub = df.dropna(subset=["d", "net_ms"])
    p25 = sub.groupby("d")["net_ms"].quantile(0.25)
    ds = p25.index.to_numpy(dtype=np.float64)
    ys = p25.to_numpy(dtype=np.float64)
    slope, intercept = np.polyfit(ds, ys, 1)
    total_rtt = float(slope)
    req_rtt = 1.0
    head_rtt = max(0.0, total_rtt - req_rtt)
    return {
        "req_rtt": req_rtt,
        "head_rtt": head_rtt,
        "total_rtt": total_rtt,
        "p25_intercept_ms": float(intercept),
    }


def fit_body_params(df: pd.DataFrame) -> dict[str, float]:
    """[Honest] Mechanistic body fit: body_ms = (a0_ms + a_rtt * d) + (b0_ms_per_mb + b_rtt_per_mb * d) * resp_MB."""
    sub = df.dropna(subset=["d", "resp_MB", "client_net_ms"]).copy()
    sub = sub[sub["client_net_ms"] >= 0]
    counts = sub.groupby("d")["d"].transform("count").to_numpy(dtype=np.float64)
    d = sub["d"].to_numpy(dtype=np.float64)
    mb = sub["resp_MB"].to_numpy(dtype=np.float64)
    y = sub["client_net_ms"].to_numpy(dtype=np.float64)

    w = 1.0 / (np.sqrt(counts) * (20.0 + 15.0 * d))
    X = np.column_stack([np.ones(len(sub), dtype=np.float64), d, mb, d * mb])
    coef, _ = nnls(X * w[:, None], y * w)
    return {
        "a0_ms": float(coef[0]),
        "a_rtt": float(coef[1]),
        "b0_ms_per_mb": float(coef[2]),
        "b_rtt_per_mb": float(coef[3]),
    }


def build_u_table(df: pd.DataFrame, legs_total_rtt: float, n_quantiles: int = N_U_QUANTILES) -> pd.DataFrame:
    """[Honest] Empirical U = max(0, net_ms - legs_total_rtt * d) quantile table by RTT."""
    sub = df.dropna(subset=["d", "net_ms"]).copy()
    sub["u_ms"] = np.maximum(0.0, sub["net_ms"].to_numpy(dtype=np.float64) - legs_total_rtt * sub["d"].to_numpy(dtype=np.float64))
    qs = np.linspace(0.0, 1.0, n_quantiles)
    rows: list[dict] = []
    for rtt_ms, grp in sub.groupby("d"):
        u_vals = grp["u_ms"].to_numpy(dtype=np.float64)
        n = int(len(u_vals))
        quants = np.quantile(u_vals, qs)
        for q, u in zip(qs, quants):
            rows.append({"rtt_ms": float(rtt_ms), "q": round(float(q), 6), "u_ms": float(u), "n": n})
    return pd.DataFrame(rows, columns=["rtt_ms", "q", "u_ms", "n"])


def _layout_key(path: str) -> str:
    """[Honest] show / w / h / variant / style of a path (resp_bytes fallback for a kind never measured)."""
    p = path.split("/")
    return "/".join(p[3:4] + p[6:10])


def _kind_nodriver(path: str) -> str:
    """[Honest] _path_kind without the highlighted driver name ('drivers|Rossi' -> 'drivers|*'): the dot on the track
    map does not change the output bitrate, the driver PiP layer ('driver|Sam' vs 'driver|Off') does and stays."""
    return re.sub(r"/drivers\|[^/]+", "/drivers|*", _path_kind(path))


def load_path_features(path: Path | None = None) -> pd.DataFrame | None:
    """[Dishonest I/O] stat_predict/features.csv (show-spec metadata per path: seg_frac, n_video), or None if absent."""
    path = path or REPO_ROOT / "stat_predict" / "features.csv"
    if not path.exists():
        return None
    return pd.read_csv(path, usecols=["path", "seg_frac", "n_video"]).set_index("path")


class RespRule:
    """[Honest] resp_bytes of a path with no measured response (E7, agy pair action A-4, D183): the output size scales
    with the rendered segment length, so the rule works on rate = resp_bytes / seg_frac of the MEASURED paths and
    returns rate x seg_frac of the asked path; rate = median over the first level that has the path's key:
    kind -> kind without driver name -> (layout, n_video) -> layout -> show -> all. seg_frac / n_video come from the
    show spec (features.csv); a path missing there counts as a full segment and skips the n_video level."""

    def __init__(self, measured: dict[str, float], feat: pd.DataFrame | None):
        self.feat = feat
        levels: list[dict[str, list[float]]] = [{} for _ in range(5)]
        rates = []
        for p, b in measured.items():
            r = b / self.seg_frac(p)
            rates.append(r)
            for lv, key in zip(levels, self._keys(p)):
                if key is not None:
                    lv.setdefault(key, []).append(r)
        self.levels = [{k: float(np.median(v)) for k, v in lv.items()} for lv in levels]
        self.all = float(np.median(rates)) if rates else 0.0

    def seg_frac(self, p: str) -> float:
        if self.feat is not None and p in self.feat.index:
            return max(float(self.feat.at[p, "seg_frac"]), 0.05)
        return 1.0

    def _keys(self, p: str) -> list[str | None]:
        nv = None
        if self.feat is not None and p in self.feat.index:
            nv = f"{_layout_key(p)}|nv={int(round(float(self.feat.at[p, 'n_video'])))}"
        parts = p.split("/")
        return [_path_kind(p), _kind_nodriver(p), nv, _layout_key(p), parts[3] if len(parts) > 3 else ""]

    def predict(self, p: str) -> int:
        rate = self.all
        for lv, key in zip(self.levels, self._keys(p)):
            if key is not None and key in lv:
                rate = lv[key]
                break
        return int(round(rate * self.seg_frac(p)))


def add_derived_paths(
    asset_paths_df: pd.DataFrame,
    asset_files: dict[str, list[tuple[int, str, int]]],
    catalogue: list[str],
    shows: ShowAssets,
    resp_rule: RespRule | None = None,
) -> tuple[pd.DataFrame, dict[str, list[tuple[int, str, int]]]]:
    """[Honest given the resolver] Catalogue paths no site log has: file lists from the show spec (show_assets.py rules),
    bytes from disk; n_dup = the kind's median (else all paths'), resp_bytes = RespRule (seg_frac-scaled rate, kind ->
    kind w/o driver name -> (layout, n_video) -> layout -> show -> all; default: learnt from the observed rows' sizes).
    Rows get source = 'derived' (observed rows 'observed'). Called AFTER the fit: derived rows never fit."""
    obs = asset_paths_df.assign(source="observed")
    have = set(obs["path"])
    kind = obs.groupby(obs["path"].map(_path_kind))
    dup_kind = kind["n_dup"].median().to_dict()
    dup_all = float(obs["n_dup"].median())
    if resp_rule is None:
        resp_rule = RespRule(dict(zip(obs["path"], obs["resp_bytes"].astype(float))), load_path_features())
    rows, files = [], dict(asset_files)
    for p in catalogue:
        if p in have:
            continue
        own, nxt = shows.resolve(p)
        own_b = {r: shows.size(r) for r in sorted(own)}
        nxt_b = {r: shows.size(r) for r in sorted(nxt)}
        missing = [r for r, b in {**own_b, **nxt_b}.items() if b is None]
        if missing:
            raise FileNotFoundError(f"{p}: resolved files missing on disk, e.g. {missing[:3]}")
        small = [b for b in own_b.values() if b < SMALL_THRESHOLD_BYTES]
        video = [b for b in own_b.values() if b >= SMALL_THRESHOLD_BYTES]
        k = _path_kind(p)
        resp = resp_rule.predict(p)
        rows.append(
            {
                "path": p,
                "n_small": len(small),
                "n_dup": dup_kind.get(k, dup_all),
                "small_bytes": sum(small),
                "n_video": len(video),
                "video_bytes": sum(video),
                "resp_bytes": int(round(resp)),
                "n_next": len(nxt_b),
                "next_bytes": sum(nxt_b.values()),
                "source": "derived",
            }
        )
        files[p] = [(b, r, 0) for r, b in own_b.items()] + [(b, r, 1) for r, b in nxt_b.items()]
    out = pd.concat([obs, pd.DataFrame(rows, columns=obs.columns)], ignore_index=True) if rows else obs
    return out, files


def default_show_assets() -> tuple[list[str], ShowAssets]:
    """[Dishonest I/O] The seq generator's catalogue (servers_benchmark/request_kind.txt + video_duration.csv) and a
    resolver over obm/ + syn_video/ (where 'assets/...' and 'shows/...' live; stat_predict/features.py ASSET_ROOTS)."""
    sb = REPO_ROOT / "servers_benchmark"
    kinds = [ln.strip() for ln in (sb / "request_kind.txt").read_text().splitlines() if ln.strip()]
    secs = pd.read_csv(sb / "video_duration.csv").set_index("video")["duration"].astype(float).to_dict()
    return catalogue_paths(kinds, secs), ShowAssets([REPO_ROOT / "obm", REPO_ROOT / "syn_video"], secs)


def fit_network_models(stat_root: Path) -> tuple[NetworkModelResult, pd.DataFrame]:
    """[Dishonest I/O] Build asset catalog and fit all mechanistic network models on non-holdout mct_none rows."""
    asset_paths_df, asset_files, cache_reqs = build_asset_catalog(stat_root)
    net_df = load_mct_none_network_dataset(stat_root, asset_paths_df)
    tr_net = net_df[net_df["split"] == "train"].copy()

    asset_params = fit_asset_params(tr_net, cache_reqs[cache_reqs["split"] == "train"])
    asset_two_phase = fit_asset_two_phase(
        tr_net, cache_reqs.attrs.get("reqs_2p", []), asset_files, asset_paths_df
    )
    legs_params = fit_legs_rtt(tr_net)
    body_params = fit_body_params(tr_net)
    u_table = build_u_table(tr_net, legs_params["total_rtt"])
    # ticket 05: catalogue paths never logged get show-spec lists (after the fit: they never enter it)
    catalogue, shows = default_show_assets()
    resp_rule = RespRule(asset_paths_df.attrs["resp_measured"], load_path_features())
    asset_paths_df, asset_files = add_derived_paths(asset_paths_df, asset_files, catalogue, shows, resp_rule)

    result = NetworkModelResult(
        asset_params=asset_params,
        legs_params=legs_params,
        body_params=body_params,
        u_table=u_table,
        asset_paths=asset_paths_df,
        asset_files=asset_files,
        asset_two_phase=asset_two_phase,
    )
    return result, net_df


def export_network_models(out_dir: Path, net: NetworkModelResult) -> None:
    """[Dishonest I/O] Write asset_paths.csv, asset_files.csv, network.toml, and u_table.csv into out_dir."""
    out_dir.mkdir(parents=True, exist_ok=True)

    # 1. asset_paths.csv (path, n_small, n_dup, small_bytes, n_video, video_bytes, resp_bytes, n_next, next_bytes,
    #    source = observed (site logs) / derived (show spec, ticket 05))
    net.asset_paths.to_csv(out_dir / "asset_paths.csv", index=False)

    # 2. asset_files.csv (path_idx, resource, bytes, next, phase, track) — per-file list for Alfu & two_phase A-1;
    #    next = 1: next-segment file (fills cache, 0 asset time); phase = 1 serial, 2 parallel track, 3 lazy late-frame.
    file_rows = [
        {"path_idx": idx, "resource": res, "bytes": b, "next": nx, "phase": ph, "track": trk}
        for idx, p in enumerate(net.asset_paths["path"].values)
        for b, res, nx, ph, trk in assign_path_file_phases(net.asset_files[p], p)
    ]
    pd.DataFrame(file_rows, columns=["path_idx", "resource", "bytes", "next", "phase", "track"]).to_csv(
        out_dir / "asset_files.csv", index=False
    )

    # 3. u_table.csv (rtt_ms, q, u_ms, n)
    net.u_table.to_csv(out_dir / "u_table.csv", index=False, float_format="%.6g")

    # 4. network.toml (e0, R, W, legs, body a/b)
    ap, lp, bp = net.asset_params, net.legs_params, net.body_params
    toml_lines = [
        "# Mechanistic network parameters (refit on non-holdout mct_none rows)",
        "# Generated by stat_predict/sim_train/train.py",
        "",
        "[asset]",
        "# asset_ms = q0 + q1 * rtt + n_fetch * (e0_ms + r_rtt * rtt) + (video_bytes / 1e6) * (v1 * rtt + v2 * rtt^2)  (D169)",
        "# n_fetch = own-segment files + dup asks (no cache) + nocache_rtt * rtt; Alfu: q0 + q1 rtt + per MISSED own file (e0 + r_rtt rtt [+ MB video term])",
        f"q0_ms = {ap['q0_ms']:.6f}",
        f"q1_rtt = {ap['q1_rtt']:.6f}",
        f"e0_ms = {ap['e0_ms']:.6f}",
        f"r_rtt = {ap['r_rtt']:.6f}",
        f"v1_rtt_per_mb = {ap['v1_rtt_per_mb']:.6f}",
        f"v2_rtt2_per_mb = {ap['v2_rtt2_per_mb']:.8f}",
        f"nocache_rtt = {ap['nocache_rtt']:.6f}",
        f"sigma_log = {ap['sigma_log']:.6f}",
        "",
        "[legs]",
        "# non-blocking main <-> site network legs: req_rtt * rtt_ms + head_rtt * rtt_ms = total_rtt * rtt_ms",
        f"req_rtt = {lp['req_rtt']:.6f}",
        f"head_rtt = {lp['head_rtt']:.6f}",
        f"total_rtt = {lp['total_rtt']:.6f}",
        "",
        "[body]",
        "# body_ms = (a0_ms + a_rtt * rtt_ms) + (b0_ms_per_mb + b_rtt_per_mb * rtt_ms) * (resp_bytes / 1e6)",
        f"a0_ms = {bp['a0_ms']:.6f}",
        f"a_rtt = {bp['a_rtt']:.6f}",
        f"b0_ms_per_mb = {bp['b0_ms_per_mb']:.6f}",
        f"b_rtt_per_mb = {bp['b_rtt_per_mb']:.6f}",
        "",
    ]
    if net.asset_two_phase is not None:
        tp = net.asset_two_phase
        toml_lines.extend(
            [
                "[asset_two_phase]",
                "# Deterministic A-1: Phase 1 serial + Phase 2 max across parallel tracks, TCP slow-start (log2) + AIMD (sqrt), q1_rtt = 0",
                f"q0_ms = {tp['q0_ms']:.6f}",
                f"e0_ms = {tp['e0_ms']:.6f}",
                f"r1_rtt = {tp['r1_rtt']:.6f}",
                f"hit_ms = {tp['hit_ms']:.6f}",
                f"iw_mb = {tp['iw_mb']:.6f}",
                f"c1_rtt = {tp['c1_rtt']:.6f}",
                f"c2_rtt2 = {tp['c2_rtt2']:.8f}",
                f"s1_rtt = {tp['s1_rtt']:.6f}",
                f"s2_rtt2 = {tp['s2_rtt2']:.8f}",
                f"v0_ms_per_mb = {tp['v0_ms_per_mb']:.6f}",
                "",
            ]
        )
    (out_dir / "network.toml").write_text("\n".join(toml_lines))
