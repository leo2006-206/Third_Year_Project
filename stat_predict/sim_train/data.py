"""Bounded-memory per-run data discovery, split classification, feature loading, and k_eff computation.

Dataset scope (D159 Q17):
  INCLUDE: stat/sitefix, stat/sitefix_rho0.6, stat/calib1, stat/long3600, stat/load1.2, stat/load1.6
  WORK ONLY (D167): stat/pathfill_rs (rs-only path-fill night 12-07, rr none; train) -> work model + offsets,
  not the network models (no mct_none rows, no [ASSET] logs).
  HOLD OUT: seeds 2042-2045 (seed2042..seed2045) + calib1/s2049
  EXCLUDE: stat/pre-sitefix, stat/old_nonfifo, stat/timings, bad runs (*_e.csv), plot summary CSVs.
"""

from dataclasses import dataclass
from pathlib import Path
import re
import sys
from typing import Iterator

import numpy as np
import pandas as pd

SIM_TRAIN_DIR = Path(__file__).resolve().parent
STAT_PREDICT_DIR = SIM_TRAIN_DIR.parent
REPO_ROOT = STAT_PREDICT_DIR.parent
if str(STAT_PREDICT_DIR) not in sys.path:
    sys.path.append(str(STAT_PREDICT_DIR))

import features as sp_features  # noqa: E402
from features import ALL as FEATURE_ALL  # noqa: E402

INCLUDED_DATASETS = (
    "sitefix",
    "sitefix_rho0.6",
    "calib1",
    "long3600",
    "load1.2",
    "load1.6",
)

# Extra datasets for the WORK model only (D167 path-fill: rs-only sites named obm-offload-rs*).
WORK_EXTRA_DATASETS = ("pathfill_rs",)

HOLDOUT_MARKERS = ("seed2042", "seed2043", "seed2044", "seed2045", "s2049")


def set_heat_window(seconds: float) -> None:
    """D171: moving-average window of the machine busyness (heat) used by load_work_dataset."""
    global HEAT_WINDOW_S
    HEAT_WINDOW_S = float(seconds)


def set_all_data() -> None:
    """Final refit (user 12-07): every run is TRAIN (hold-out seeds included) -> the sim's production model.
    Validation numbers come only from the default train-only fit (sim/model_trainonly)."""
    global HOLDOUT_MARKERS
    HOLDOUT_MARKERS = ()


SKIP_DIR_PARTS = ("feature_plot", "mfeature_plot")

# Per-tag netem RTT delays (ms) for calib1 (default elsewhere: om=30, rs=60)
CALIB1_DELAYS: dict[str, tuple[float, float]] = {
    "net0": (0.0, 0.0),
    "net10": (10.0, 10.0),
    "swap": (60.0, 30.0),
    "net100": (100.0, 100.0),
    "net200": (200.0, 200.0),
}

PORT_BACKENDS: dict[str, tuple[str, str, str, str]] = {
    "7010": ("gpu", "gpu", "cpu", "gpu"),
    "7020": ("gpu", "llvmpipe", "cpu", "llvm"),
    "7030": ("gpu", "cpu", "cpu", "cpu"),
}


@dataclass(frozen=True)
class RunMeta:
    path: Path
    dataset: str
    tag: str
    split: str  # "train" | "holdout"
    is_c2: bool
    is_psc: bool
    is_mct_none: bool
    is_prefetch: bool  # feature label ends with P (P, CP, SlfuAlfuP, AlfuCP, ...): hidden background prefetch jobs
    d_om: float
    d_rs: float


def resolve_default_stat_root(repo_root: Path = REPO_ROOT) -> Path:
    """Prefer repo_root/stat if it contains site logs; otherwise check main checkout (git worktree)."""
    local_stat = repo_root / "stat"
    if local_stat.exists() and any((local_stat / "calib1").rglob("*_site_*.log")):
        return local_stat
    # If running inside a git worktree (e.g. <main>/temp/wt/train), inspect parent checkout
    git_file = repo_root / ".git"
    if git_file.is_file():
        txt = git_file.read_text().strip()
        if txt.startswith("gitdir:"):
            gitdir = Path(txt.split(":", 1)[1].strip())
            if not gitdir.is_absolute():
                gitdir = (repo_root / gitdir).resolve()
            # gitdir is typically <main>/.git/worktrees/<name>
            if gitdir.parent.name == "worktrees" and gitdir.parent.parent.name == ".git":
                main_root = gitdir.parent.parent.parent
                main_stat = main_root / "stat"
                if main_stat.exists():
                    return main_stat
    return local_stat


def resolve_extra_asset_roots(repo_root: Path = REPO_ROOT) -> list[Path]:
    """Find main checkout's obm/ if running inside a worktree where obm/ is absent."""
    roots: list[Path] = []
    if (repo_root / "obm").exists():
        return roots
    git_file = repo_root / ".git"
    if git_file.is_file():
        txt = git_file.read_text().strip()
        if txt.startswith("gitdir:"):
            gitdir = Path(txt.split(":", 1)[1].strip())
            if not gitdir.is_absolute():
                gitdir = (repo_root / gitdir).resolve()
            if gitdir.parent.name == "worktrees" and gitdir.parent.parent.name == ".git":
                main_root = gitdir.parent.parent.parent
                if (main_root / "obm").exists():
                    roots.append(main_root / "obm")
    return roots


def classify_run(csv_path: Path, stat_root: Path) -> RunMeta:
    """[Honest] Classify a discovered run CSV by dataset, tag, train/holdout split, and netem RTT."""
    rel = csv_path.relative_to(stat_root)
    dataset = rel.parts[0]
    tag = rel.parts[1] if dataset == "calib1" else dataset
    rel_str = rel.as_posix()
    split = "holdout" if any(m in rel_str for m in HOLDOUT_MARKERS) else "train"
    is_c2 = "_c2" in csv_path.parent.name
    is_psc = "PSC" in csv_path.name
    is_mct_none = csv_path.name.startswith("mct_none_")
    label = re.sub(r"_\d+(_e)?$", "", csv_path.stem)
    is_prefetch = label.rsplit("_", 1)[-1].endswith("P")
    d_om, d_rs = CALIB1_DELAYS.get(tag, (30.0, 60.0)) if dataset == "calib1" else (30.0, 60.0)
    return RunMeta(
        path=csv_path,
        dataset=dataset,
        tag=tag,
        split=split,
        is_c2=is_c2,
        is_psc=is_psc,
        is_mct_none=is_mct_none,
        is_prefetch=is_prefetch,
        d_om=d_om,
        d_rs=d_rs,
    )


def discover_run_csvs(stat_root: Path, datasets: tuple[str, ...] = INCLUDED_DATASETS) -> list[Path]:
    """[Dishonest I/O] List valid run CSVs in `datasets`, skipping plots and *_e bad runs."""
    out: list[Path] = []
    for ds in datasets:
        ds_dir = stat_root / ds
        if not ds_dir.exists():
            continue
        for f in sorted(ds_dir.rglob("*.csv")):
            if any(part in SKIP_DIR_PARTS for part in f.parts):
                continue
            if f.stem.endswith("_e") or "_e_" in f.stem:
                continue
            out.append(f)
    return out


def site_config_for_port(port: str, is_c2: bool, tag: str) -> tuple[str, str, str, str]:
    """[Honest] Return (decode, render, encode, tier) for a site port in a given run configuration."""
    if is_c2:
        return ("gpu", "gpu", "cpu", "gpu")
    if tag == "cpudec":
        _, ren_b, enc_b, base_tier = PORT_BACKENDS[port]
        return ("cpu", ren_b, enc_b, f"cpudec_{base_tier}")
    if tag == "llvm":
        # port 7020 is the standard 8-core llvmpipe tier; 7010 (4c) and 7030 (2c) are distinct core cells
        tier = {"7010": "llvm_4c", "7020": "llvm", "7030": "llvm_2c"}[port]
        return ("gpu", "llvmpipe", "cpu", tier)
    return PORT_BACKENDS[port]


def machine_of_worker(worker: pd.Series) -> np.ndarray:
    """[Honest] Physical laptop of a worker: rs = 10.10.* (om-hosted main reaches rs by IP) or obm-offload-rs*
    (rs-only runs, D167 path-fill); everything else (obm-offload-om*) = om."""
    w = worker.astype(str)
    return np.where(w.str.startswith("10.10.") | w.str.startswith("obm-offload-rs"), "rs", "om")


def compute_keff(df: pd.DataFrame, d_om: float, d_rs: float) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """[Honest] Co-location k_eff per request (temp/calib1/coloc_fit.py method).

    k_eff = time-averaged count of OTHER sites on the same physical laptop in their work phase
    during this request's work phase [ws, we].
    """
    machines = machine_of_worker(df["worker"])
    ports = df["worker"].str[-4:].to_numpy(dtype=object)
    d = np.where(machines == "rs", d_rs, d_om)
    arr = df["send_epoch_ms"].to_numpy(dtype=np.float64) + df["wait_ms"].to_numpy(dtype=np.float64) + d
    qsite = np.maximum(df["queue_ms"].to_numpy(dtype=np.float64) - df["wait_ms"].to_numpy(dtype=np.float64), 0.0)
    ws = arr + qsite + df["asset_ms"].to_numpy(dtype=np.float64)
    we = ws + df["work_ms"].to_numpy(dtype=np.float64)

    n = len(df)
    k = np.zeros(n, dtype=np.float64)
    for i in range(n):
        other = (machines == machines[i]) & (ports != ports[i])
        if other.any():
            ov = np.clip(np.minimum(we[other], we[i]) - np.maximum(ws[other], ws[i]), 0.0, None).sum()
            k[i] = ov / max(we[i] - ws[i], 1.0)
    return k, machines, ports


# D171 machine busyness (option B): machine = physical host; its cores / GPUs (both laptops i9-13900HX, 32 hw threads,
# one iGPU). Container cores come from the run's main log (cpu=N per site), defaults below.
MACHINE_CORES: dict[str, float] = {"om": 32.0, "rs": 32.0}
MACHINE_GPUS: dict[str, float] = {"om": 1.0, "rs": 1.0}
HEAT_WINDOW_S = 120.0  # moving-average window of the machine busyness (e7: 30-480 s similar, 120 s picked)
DEFAULT_PORT_CORES = {"7010": 4.0, "7020": 8.0, "7030": 2.0}
_CORES_RE = re.compile(r"port=(\d+)_decoding=\w+_composition=\w+_encoding=\w+_cpu=(\d+)")


def container_cores(run_csv: Path, ports: np.ndarray, is_c2: bool) -> np.ndarray:
    """[Dishonest I/O] Cores of each request's container: the run's main log 'cpu=N' per port, else the case
    defaults (c1 4 / 8 / 2, c2 4 / 4)."""
    found: dict[str, float] = {}
    log = Path(str(run_csv)[:-4] + "_main.log")
    if log.exists():
        with log.open(errors="ignore") as fh:
            found = {p: float(c) for p, c in _CORES_RE.findall(fh.read(8000))}
    dflt = dict(DEFAULT_PORT_CORES, **({"7020": 4.0} if is_c2 else {}))
    return np.array([found.get(p, dflt[p]) for p in ports], dtype=np.float64)


def compute_busy(
    df: pd.DataFrame, machines: np.ndarray, ports: np.ndarray, cores: np.ndarray, gpu_render: np.ndarray,
    d_om: float, d_rs: float, window_s: float = HEAT_WINDOW_S,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """[Honest] D171 per request (work phase [ws, we] as in compute_keff):
    u_cpu = time-averaged sum of OTHER working containers' cores / machine cores over [ws, we];
    u_gpu = own render on the GPU x time-averaged count of OTHER working GPU-rendering containers / machine GPUs;
    heat  = moving average over [ws - window, ws] of ALL working cores on the machine / machine cores (before the
            run = idle)."""
    d = np.where(machines == "rs", d_rs, d_om)
    arr = df["send_epoch_ms"].to_numpy(dtype=np.float64) + df["wait_ms"].to_numpy(dtype=np.float64) + d
    qsite = np.maximum(df["queue_ms"].to_numpy(dtype=np.float64) - df["wait_ms"].to_numpy(dtype=np.float64), 0.0)
    ws = arr + qsite + df["asset_ms"].to_numpy(dtype=np.float64)
    we = ws + df["work_ms"].to_numpy(dtype=np.float64)
    n = len(df)
    u_cpu, u_gpu, heat = np.zeros(n), np.zeros(n), np.zeros(n)
    W = window_s * 1000.0
    for m in np.unique(machines):
        idx = np.where(machines == m)[0]
        a, b, cr, pt, g = ws[idx], we[idx], cores[idx], ports[idx], gpu_render[idx].astype(np.float64)
        C, G = MACHINE_CORES.get(m, 32.0), MACHINE_GPUS.get(m, 1.0)
        dur = np.maximum(b - a, 1.0)
        for lo in range(0, len(idx), 2000):  # bounded memory: 2000 x n block
            s = slice(lo, lo + 2000)
            ov = np.clip(np.minimum(b[None, :], b[s, None]) - np.maximum(a[None, :], a[s, None]), 0.0, None)
            other = pt[None, :] != pt[s, None]
            u_cpu[idx[s]] = (ov * other) @ cr / dur[s] / C
            u_gpu[idx[s]] = g[s] * ((ov * other) @ g) / dur[s] / G
            ovw = np.clip(np.minimum(b[None, :], a[s, None]) - np.maximum(a[None, :], a[s, None] - W), 0.0, None)
            heat[idx[s]] = ovw @ cr / W / C
    return u_cpu, u_gpu, heat


def load_feature_lookup(
    features_csv: Path | None = None,
    extra_asset_roots: list[Path] | None = None,
) -> tuple[dict[str, np.ndarray], list[str]]:
    """[Dishonest I/O] Load precomputed features.csv and configure stat_predict/features.py fallback."""
    if extra_asset_roots:
        for r in extra_asset_roots:
            if r not in sp_features.ASSET_ROOTS:
                sp_features.ASSET_ROOTS.append(r)

    csv_path = features_csv or (STAT_PREDICT_DIR / "features.csv")
    if csv_path.exists():
        fdf = pd.read_csv(csv_path)
        cols = [c for c in fdf.columns if c != "path"]
        arr = fdf[cols].to_numpy(dtype=np.float64)
        feat_map = {p: arr[i] for i, p in enumerate(fdf["path"].values)}
        return feat_map, cols
    return {}, list(FEATURE_ALL)


def get_feature_vector(path: str, feat_map: dict[str, np.ndarray], feat_cols: list[str]) -> np.ndarray:
    """Return feature vector for `path`, falling back to stat_predict.features.features(path)."""
    vec = feat_map.get(path)
    if vec is not None:
        return vec
    fdict = sp_features.features(path)
    vec = np.array([fdict[c] for c in feat_cols], dtype=np.float64)
    feat_map[path] = vec
    return vec


def iter_work_runs(stat_root: Path, include_psc: bool = False, include_prefetch: bool = False) -> Iterator[tuple[RunMeta, pd.DataFrame]]:
    """[Dishonest I/O] Stream run CSVs one file at a time (bounded memory) for work modeling."""
    usecols = [
        "status",
        "worker",
        "send_epoch_ms",
        "wait_ms",
        "queue_ms",
        "asset_ms",
        "work_ms",
        "decode_ms",
        "render_ms",
        "encode_ms",
        "path",
    ]
    for csv_path in discover_run_csvs(stat_root, INCLUDED_DATASETS + WORK_EXTRA_DATASETS):
        meta = classify_run(csv_path, stat_root)
        if meta.is_psc and not include_psc:
            continue
        if meta.is_prefetch and not include_prefetch:
            continue  # D169: prefetch jobs run on the sites but are not in the CSV -> k_eff misses them
        df = pd.read_csv(csv_path, usecols=usecols)
        df = df[(df["status"] == 200) & (df["worker"].str.contains(":70", na=False))].copy()
        if len(df) == 0:
            continue
        yield meta, df


def load_work_dataset(
    stat_root: Path,
    feat_map: dict[str, np.ndarray],
    feat_cols: list[str],
) -> tuple[pd.DataFrame, np.ndarray, dict[str, int]]:
    """[Dishonest I/O] Process run CSVs one by one into a compact work DataFrame + feature matrix."""
    chunks: list[pd.DataFrame] = []
    for meta, df in iter_work_runs(stat_root, include_psc=False):
        k_eff, machines, ports = compute_keff(df, meta.d_om, meta.d_rs)
        cfgs = [site_config_for_port(p, meta.is_c2, meta.tag) for p in ports]
        cores = container_cores(meta.path, ports, meta.is_c2)
        gpu_render = np.array([c[1] == "gpu" for c in cfgs])
        u_cpu, u_gpu, heat = compute_busy(df, machines, ports, cores, gpu_render, meta.d_om, meta.d_rs, HEAT_WINDOW_S)
        chunks.append(
            pd.DataFrame(
                {
                    "dataset": meta.dataset,
                    "tag": meta.tag,
                    "split": meta.split,
                    "is_c2": meta.is_c2,
                    "machine": machines,
                    "port": ports,
                    "decode": [c[0] for c in cfgs],
                    "render": [c[1] for c in cfgs],
                    "encode": [c[2] for c in cfgs],
                    "tier": [c[3] for c in cfgs],
                    "k_eff": k_eff,
                    "cores": cores,
                    "u_cpu": u_cpu,
                    "u_gpu": u_gpu,
                    "heat": heat,
                    "t_decode": df["decode_ms"].to_numpy(dtype=np.float64) / 1000.0,
                    "t_render": df["render_ms"].to_numpy(dtype=np.float64) / 1000.0,
                    "t_encode": df["encode_ms"].to_numpy(dtype=np.float64) / 1000.0,
                    "work": df["work_ms"].to_numpy(dtype=np.float64) / 1000.0,
                    "path": df["path"].to_numpy(dtype=object),
                }
            )
        )
    full = pd.concat(chunks, ignore_index=True)
    feat_matrix = np.vstack([get_feature_vector(p, feat_map, feat_cols) for p in full["path"].values])
    col_idx = {c: i for i, c in enumerate(feat_cols)}
    return full, feat_matrix, col_idx
