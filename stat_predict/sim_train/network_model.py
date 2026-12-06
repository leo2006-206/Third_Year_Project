"""Mechanistic network model training and asset path catalog export for rust_sim.

Methods follow temp/calib1/asset_fit.py, temp/calib1/gap_fit.py, temp/calib1/first_looks.py,
and timing_model.md sec 1 rows 5-9:
  - Asset fetch: n_files * (e0_ms + r_rtt * RTT) + video_MB * RTT / w_mb_per_rtt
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

from data import INCLUDED_DATASETS, classify_run, discover_run_csvs

SMALL_THRESHOLD_BYTES = 100_000
N_U_QUANTILES = 1001

_RE_ASSET = re.compile(r"^\[(\d+):(\d+):(\d+)\.(\d+)\]\t\[ASSET\] (added|hit) (\d+) B.*\| (\S+)")
_RE_ARR = re.compile(r"^request '(.+)' arrived")
_RE_TOOK = re.compile(r"took (\d+)ms \(queue: (\d+)ms, asset: (\d+)ms")


@dataclass
class NetworkModelResult:
    asset_params: dict[str, float]
    legs_params: dict[str, float]
    body_params: dict[str, float]
    u_table: pd.DataFrame
    asset_paths: pd.DataFrame
    asset_files: dict[str, list[tuple[int, str]]]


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


def build_asset_catalog(stat_root: Path) -> tuple[pd.DataFrame, dict[str, list[tuple[int, str]]]]:
    """[Dishonest I/O] Build per-path asset file list from cache-run [ASSET] site logs + resp_bytes from CSVs.

    Bounded memory: parses one site log or run CSV at a time.
    """
    path_files: dict[str, list[tuple[int, str]]] = {}
    for ds in INCLUDED_DATASETS:
        ds_dir = stat_root / ds
        if not ds_dir.exists():
            continue
        for log_f in sorted(ds_dir.rglob("*Al*u*_site_*.log")):
            if "_e_" in log_f.name or log_f.name.endswith("_e.log"):
                continue
            parsed = parse_asset_site_log(log_f)
            for p, items in parsed.items():
                if p not in path_files:
                    path_files[p] = items

    # Gather median response size (size_bytes) per path across non-PSC runs (streaming per CSV)
    resp_lists: dict[str, list[int]] = {}
    for csv_f in discover_run_csvs(stat_root):
        meta = classify_run(csv_f, stat_root)
        if meta.is_psc:
            continue
        df = pd.read_csv(csv_f, usecols=["status", "size_bytes", "path"])
        ok = df[(df["status"] == 200) & (df["size_bytes"] > 0)]
        for p, s in zip(ok["path"].values, ok["size_bytes"].values):
            resp_lists.setdefault(p, []).append(int(s))

    resp_med: dict[str, int] = {p: int(round(float(np.median(v)))) for p, v in resp_lists.items()}
    kind_resp: dict[str, list[int]] = {}
    for p, sz in resp_med.items():
        kind_resp.setdefault(_path_kind(p), []).append(sz)
    kind_resp_med = {k: int(round(float(np.median(v)))) for k, v in kind_resp.items()}
    global_resp_med = int(round(float(np.median(list(resp_med.values()))))) if resp_med else 0

    rows: list[dict] = []
    for p in sorted(path_files):
        items = path_files[p]
        n_small = sum(1 for b, _ in items if b < SMALL_THRESHOLD_BYTES)
        small_bytes = sum(b for b, _ in items if b < SMALL_THRESHOLD_BYTES)
        n_video = sum(1 for b, _ in items if b >= SMALL_THRESHOLD_BYTES)
        video_bytes = sum(b for b, _ in items if b >= SMALL_THRESHOLD_BYTES)
        resp_b = resp_med.get(p, kind_resp_med.get(_path_kind(p), global_resp_med))
        rows.append(
            {
                "path": p,
                "n_small": n_small,
                "small_bytes": small_bytes,
                "n_video": n_video,
                "video_bytes": video_bytes,
                "resp_bytes": resp_b,
            }
        )
    catalog_df = pd.DataFrame(
        rows, columns=["path", "n_small", "small_bytes", "n_video", "video_bytes", "resp_bytes"]
    )
    return catalog_df, path_files


def load_mct_none_network_dataset(stat_root: Path, asset_paths_df: pd.DataFrame) -> pd.DataFrame:
    """[Dishonest I/O] Stream all mct_none_*.csv runs across INCLUDED_DATASETS into a compact DataFrame."""
    meta_map = {
        r.path: (int(r.n_small), int(r.n_video), float(r.video_bytes) / 1e6)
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
        machines = np.where(df["worker"].str.startswith("10.10."), "rs", "om")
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
                    "n_small": ns,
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


def fit_asset_params(df: pd.DataFrame) -> dict[str, float]:
    """[Honest] Mechanistic asset fit: asset_ms = n_files * (e0_ms + r_rtt * d) + video_MB * d / w_mb_per_rtt.

    Uses equal-per-RTT, d-scaled weights 1 / (sqrt(n_d) * (200 + 60 * d)) so each RTT level has
    balanced leverage without 1/y downward bias.
    """
    sub = df.dropna(subset=["n_files", "video_MB", "asset_ms"]).copy()
    sub = sub[sub["asset_ms"] > 0]
    counts = sub.groupby("d")["d"].transform("count").to_numpy(dtype=np.float64)
    d = sub["d"].to_numpy(dtype=np.float64)
    nf = sub["n_files"].to_numpy(dtype=np.float64)
    vmb = sub["video_MB"].to_numpy(dtype=np.float64)
    y = sub["asset_ms"].to_numpy(dtype=np.float64)

    w = 1.0 / (np.sqrt(counts) * (200.0 + 60.0 * d))
    X = np.column_stack([nf, nf * d, vmb * d])
    coef, _ = nnls(X * w[:, None], y * w)
    e0_ms, r_rtt, inv_w = float(coef[0]), float(coef[1]), float(coef[2])
    w_mb_per_rtt = (1.0 / inv_w) if inv_w > 1e-12 else float("inf")

    pred = X @ coef
    mask_pos = (d >= 10.0) & (pred > 0)
    sigma_log = float(np.std(np.log(y[mask_pos] / pred[mask_pos]), ddof=1)) if mask_pos.sum() > 1 else 0.0
    return {
        "e0_ms": e0_ms,
        "r_rtt": r_rtt,
        "w_mb_per_rtt": w_mb_per_rtt,
        "inv_w_rtt_per_mb": inv_w,
        "sigma_log": sigma_log,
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


def fit_network_models(stat_root: Path) -> tuple[NetworkModelResult, pd.DataFrame]:
    """[Dishonest I/O] Build asset catalog and fit all mechanistic network models on non-holdout mct_none rows."""
    asset_paths_df, asset_files = build_asset_catalog(stat_root)
    net_df = load_mct_none_network_dataset(stat_root, asset_paths_df)
    tr_net = net_df[net_df["split"] == "train"].copy()

    asset_params = fit_asset_params(tr_net)
    legs_params = fit_legs_rtt(tr_net)
    body_params = fit_body_params(tr_net)
    u_table = build_u_table(tr_net, legs_params["total_rtt"])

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

    # 1. asset_paths.csv (path, n_small, small_bytes, n_video, video_bytes, resp_bytes)
    net.asset_paths.to_csv(out_dir / "asset_paths.csv", index=False)

    # 2. asset_files.csv (path_idx, resource, bytes) — compact per-file list for Alfu cache simulation
    #    path_idx is the 0-based row index into asset_paths.csv (sorted by path).
    file_rows = [
        {"path_idx": idx, "resource": res, "bytes": b}
        for idx, p in enumerate(net.asset_paths["path"].values)
        for b, res in net.asset_files[p]
    ]
    pd.DataFrame(file_rows, columns=["path_idx", "resource", "bytes"]).to_csv(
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
        "# asset_ms = (n_small + n_video) * (e0_ms + r_rtt * rtt_ms) + (video_bytes / 1e6) * rtt_ms / w_mb_per_rtt",
        f"e0_ms = {ap['e0_ms']:.6f}",
        f"r_rtt = {ap['r_rtt']:.6f}",
        f"w_mb_per_rtt = {ap['w_mb_per_rtt']:.6f}",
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
