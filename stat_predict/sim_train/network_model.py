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
from scipy.optimize import nnls

from data import INCLUDED_DATASETS, REPO_ROOT, classify_run, discover_run_csvs, machine_of_worker
from show_assets import ShowAssets, catalogue_paths

SMALL_THRESHOLD_BYTES = 100_000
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
    for log_f, rtt, split in logs:
        for req in parse_asset_requests(log_f):
            p = req["path"]
            o, nx = own.setdefault(p, {}), nxt.setdefault(p, {})
            asks: list[str] = []
            n_miss = n_hit = 0
            vmb = 0.0
            for kind, b, res, t, after in req["items"]:
                if not belongs(p, res):
                    continue
                if is_next_segment(p, res):
                    nx[res] = max(nx.get(res, 0), b)
                    continue
                o[res] = max(o.get(res, 0), b)
                if not after:
                    asks.append(res)
                    if kind == "added":
                        n_miss += 1
                        vmb += b / 1e6 if b >= SMALL_THRESHOLD_BYTES else 0.0
                    else:
                        n_hit += 1
            dups.setdefault(p, []).append(len(asks) - len(set(asks)))
            if req["asset_ms"] is not None:
                reqs.append((rtt, split, n_miss, n_hit, vmb, float(req["asset_ms"])))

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
    return catalog_df, path_files, pd.DataFrame(reqs, columns=["rtt", "split", "n_miss", "n_hit", "video_MB", "asset_ms"])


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
    )
    return result, net_df


def export_network_models(out_dir: Path, net: NetworkModelResult) -> None:
    """[Dishonest I/O] Write asset_paths.csv, asset_files.csv, network.toml, and u_table.csv into out_dir."""
    out_dir.mkdir(parents=True, exist_ok=True)

    # 1. asset_paths.csv (path, n_small, n_dup, small_bytes, n_video, video_bytes, resp_bytes, n_next, next_bytes,
    #    source = observed (site logs) / derived (show spec, ticket 05))
    net.asset_paths.to_csv(out_dir / "asset_paths.csv", index=False)

    # 2. asset_files.csv (path_idx, resource, bytes, next) — per-file list for the Alfu cache simulation;
    #    next = 1: next-segment file (fills the cache during the render, no asset time). path_idx = row in asset_paths.csv.
    file_rows = [
        {"path_idx": idx, "resource": res, "bytes": b, "next": nx}
        for idx, p in enumerate(net.asset_paths["path"].values)
        for b, res, nx in net.asset_files[p]
    ]
    pd.DataFrame(file_rows, columns=["path_idx", "resource", "bytes", "next"]).to_csv(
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
    (out_dir / "network.toml").write_text("\n".join(toml_lines))
