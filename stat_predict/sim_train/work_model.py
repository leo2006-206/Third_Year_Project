"""Truth work model for rust_sim: stat_predict formula refit with joint co-location beta,
per-(machine, stage, backend) hardware factors, per-(path, tier) work OFFSET (fallback layout / view / 1.0)
and a per-tier within-path residual table (D167; the pooled residual table is gone).

Imports STAGES, backend_key, CostModel from stat_predict/model.py (never modifies stat_predict/).
"""

from dataclasses import dataclass
from pathlib import Path
import sys
import tomllib

import numpy as np
import pandas as pd
from scipy.optimize import minimize_scalar, nnls

SIM_TRAIN_DIR = Path(__file__).resolve().parent
STAT_PREDICT_DIR = SIM_TRAIN_DIR.parent
if str(STAT_PREDICT_DIR) not in sys.path:
    sys.path.append(str(STAT_PREDICT_DIR))

from model import CostModel, STAGES, backend_key  # noqa: E402

MIN_EMPIRICAL_N = 200
N_QUANTILE_KNOTS = 1001
# Standard 8-core llvmpipe tier uses port 7020; calib1/llvm 4-core (7010) and 2-core (7030)
# are distinct core-count cells (calib.md: 2-core llvmpipe encode x2.3) and are excluded from
# the 8-core render|llvmpipe / encode|llvmpipe+cpu fit.
EXCLUDED_FIT_TIERS = ("llvm_4c", "llvm_2c")


# D169 / D171: co-location per (machine, tier) cell; cells with fewer rows keep the pooled value.
MIN_COLOC_CELL_N = 1000
# D171 (option B): slowdown = (1 + b_cpu[machine, tier] x u_cpu + b_gpu[machine] x u_gpu) x (1 + g[machine] x (heat - h0)+)
#   u_cpu = other working containers' cores / machine cores; u_gpu = other GPU-rendering containers / machine GPUs (own
#   render on GPU only); heat = 120 s moving average of all working cores / machine cores (data.compute_busy).
B_CPU_BOUNDS = (0.0, 5.0)
B_GPU_BOUNDS = (0.0, 1.0)
HEAT_G_BOUNDS = (0.0, 2.0)  # >= 0: heat never speeds work up (e7: om's free fit < 0 -> 0)
HEAT_THRESHOLD = 0.15  # h0: machine busyness (cores share) above which the heat term starts (e7 grid)
MIN_GPU_SHARE_N = 300  # rows with u_gpu > 0 needed to fit a machine's b_gpu


@dataclass
class WorkModelResult:
    cost_model: CostModel
    factors: dict[tuple[str, str, str], float]  # (machine, stage, backend) -> factor
    beta: float  # pooled b_cpu (one value for every cell), reference
    coloc: dict[tuple[str, str], tuple[float, int, str]]  # (machine, tier) -> (b_cpu, n rows, 'fit' | 'pooled')
    train_log_rmse: float
    ref_machine: str
    weight_mode: str
    b_gpu: dict[str, float] = None  # machine -> GPU-share slope (D171)
    heat_g: dict[str, float] = None  # machine -> heat strength (D171)
    heat_threshold: float = HEAT_THRESHOLD
    heat_window_s: float = 120.0


def _estimate_stage_factors(
    machines: np.ndarray,
    paths: np.ndarray,
    y_stage: np.ndarray,
    ref_machine: str,
) -> dict[str, float]:
    """[Honest] Per-machine speed factor relative to ref_machine via n-weighted geomean of matched-path medians."""
    out = {ref_machine: 1.0}
    ref_mask = machines == ref_machine
    if not ref_mask.any():
        return out
    ref_stats = pd.Series(y_stage[ref_mask]).groupby(paths[ref_mask]).agg(["median", "size"])
    for mach in sorted(set(machines)):
        if mach == ref_machine:
            continue
        m_mask = machines == mach
        m_stats = pd.Series(y_stage[m_mask]).groupby(paths[m_mask]).agg(["median", "size"])
        joined = ref_stats.join(m_stats, lsuffix="_ref", rsuffix="_m", how="inner")
        joined = joined[(joined["median_ref"] > 0) & (joined["median_m"] > 0)]
        if len(joined) == 0:
            out[mach] = 1.0
            continue
        ratios = (joined["median_m"] / joined["median_ref"]).to_numpy(dtype=np.float64)
        weights = np.minimum(joined["size_ref"].to_numpy(dtype=np.float64), joined["size_m"].to_numpy(dtype=np.float64))
        out[mach] = float(np.exp(np.average(np.log(ratios), weights=weights)))
    return out


def busy_scale(df: pd.DataFrame, b_cpu: "float | np.ndarray", b_gpu: "float | np.ndarray" = 0.0,
               heat_g: "float | np.ndarray" = 0.0, h0: float = HEAT_THRESHOLD) -> np.ndarray:
    """[Honest] D171 co-location multiplier per row (b_* / heat_g scalar or one value per row)."""
    u = df["u_cpu"].to_numpy(dtype=np.float64)
    g = df["u_gpu"].to_numpy(dtype=np.float64)
    h = np.maximum(df["heat"].to_numpy(dtype=np.float64) - h0, 0.0)
    return (1.0 + b_cpu * u + b_gpu * g) * (1.0 + heat_g * h)


def _fit_given_beta(
    df: pd.DataFrame,
    feat_matrix: np.ndarray,
    col_idx: dict[str, int],
    scale: np.ndarray,
    ref_machine: str = "om",
    weight_mode: str = "irls",
    min_rows: int = 3,
) -> tuple[float, dict[tuple[str, str, str], float], CostModel, np.ndarray]:
    """[Honest] Fit stage NNLS models and (machine, stage, backend) factors for a fixed co-location multiplier
    per row (`scale`, from busy_scale)."""
    scale = np.asarray(scale, dtype=np.float64)
    machines = df["machine"].to_numpy(dtype=object)
    paths = df["path"].to_numpy(dtype=object)
    dec_arr = df["decode"].to_numpy(dtype=object)
    ren_arr = df["render"].to_numpy(dtype=object)
    enc_arr = df["encode"].to_numpy(dtype=object)
    seg_frac = feat_matrix[:, col_idx["seg_frac"]]
    seg_frac_safe = np.maximum(seg_frac, 0.04)

    factors: dict[tuple[str, str, str], float] = {}
    coef_dict: dict[str, dict[str, float]] = {}

    for stage, feats in STAGES.items():
        y_stage_0 = df[f"t_{stage}"].to_numpy(dtype=np.float64) / scale
        bks = np.array([backend_key(stage, d, r, e) for d, r, e in zip(dec_arr, ren_arr, enc_arr)], dtype=object)
        for bk in sorted(set(bks)):
            mask = bks == bk
            if int(mask.sum()) < min_rows:
                continue
            m_factors = _estimate_stage_factors(machines[mask], paths[mask], y_stage_0[mask], ref_machine)
            for mach, fval in m_factors.items():
                factors[(mach, stage, bk)] = fval

            fac_vec = np.array([m_factors.get(m, 1.0) for m in machines[mask]], dtype=np.float64)
            y_norm = y_stage_0[mask] / fac_vec / seg_frac_safe[mask]
            X = np.column_stack([np.ones(int(mask.sum()), dtype=np.float64)] + [feat_matrix[mask, col_idx[f]] for f in feats])

            # Relative-error NNLS (same formula as stat_predict/model.py; IRLS removes 1/y downward bias)
            w = 1.0 / np.maximum(y_norm, 0.05)
            c, _ = nnls(X * w[:, None], y_norm * w)
            if weight_mode == "irls":
                for _ in range(6):
                    yhat = np.maximum(X @ c, 0.05)
                    w = 1.0 / yhat
                    c, _ = nnls(X * w[:, None], y_norm * w)
            coef_dict[f"{stage}|{bk}"] = {"a": float(c[0]), **{f: float(v) for f, v in zip(feats, c[1:])}}

    # Overall machine factor summary for CostModel compatibility (mean over stage factors)
    mach_summary = {ref_machine: 1.0}
    for m in sorted(set(machines)):
        if m != ref_machine:
            vals = [v for (mm, _, _), v in factors.items() if mm == m]
            mach_summary[m] = float(np.mean(vals)) if vals else 1.0

    cm = CostModel(coef=coef_dict, machine_factor=mach_summary)
    pred0 = _predict_uncoloc(cm, factors, df, feat_matrix, col_idx)
    pred = pred0 * scale
    work = df["work"].to_numpy(dtype=np.float64)
    valid = (pred > 0) & (work > 0)
    log_err = np.log(work[valid] / pred[valid])
    loss = float(np.mean(log_err ** 2))
    return loss, factors, cm, pred0


def _predict_uncoloc(
    cm: CostModel,
    factors: dict[tuple[str, str, str], float],
    df: pd.DataFrame,
    feat_matrix: np.ndarray,
    col_idx: dict[str, int],
) -> np.ndarray:
    """[Honest] Predict un-colocated (k_eff=0) work in seconds using per-(machine, stage, backend) factors."""
    n = len(df)
    out = np.zeros(n, dtype=np.float64)
    machines = df["machine"].to_numpy(dtype=object)
    dec_arr = df["decode"].to_numpy(dtype=object)
    ren_arr = df["render"].to_numpy(dtype=object)
    enc_arr = df["encode"].to_numpy(dtype=object)
    seg_frac = feat_matrix[:, col_idx["seg_frac"]]

    for stage, feats in STAGES.items():
        bks = np.array([backend_key(stage, d, r, e) for d, r, e in zip(dec_arr, ren_arr, enc_arr)], dtype=object)
        for bk in set(bks):
            key = f"{stage}|{bk}"
            if key not in cm.coef:
                raise KeyError(f"missing stage model {key}")
            c_map = cm.coef[key]
            c_vec = np.array([c_map["a"]] + [c_map[f] for f in feats], dtype=np.float64)
            mask = bks == bk
            X = np.column_stack([np.ones(int(mask.sum()), dtype=np.float64)] + [feat_matrix[mask, col_idx[f]] for f in feats])
            fac_vec = np.array([factors.get((m, stage, bk), 1.0) for m in machines[mask]], dtype=np.float64)
            out[mask] += (X @ c_vec) * fac_vec * seg_frac[mask]
    return out


def fit_work_model(
    df_train: pd.DataFrame,
    feat_matrix: np.ndarray,
    col_idx: dict[str, int],
    ref_machine: str = "om",
    weight_mode: str = "irls",
    min_coloc_n: int = MIN_COLOC_CELL_N,
    coloc_passes: int = 2,
    min_gpu_n: int = MIN_GPU_SHARE_N,
) -> WorkModelResult:
    """[Honest] Jointly fit the D171 co-location terms (pooled b_cpu, then b_cpu per (machine, tier) cell, b_gpu and heat g
    per machine, coordinate descent), (machine, stage, backend) factors, and stage NNLS models."""
    machines = df_train["machine"].to_numpy(dtype=object)
    mach_list = sorted(set(machines))
    cell = list(zip(df_train["machine"], df_train["tier"]))
    sizes = pd.Series(cell).value_counts()
    cells = sorted(c for c, n in sizes.items() if n >= min_coloc_n)
    gpu_n = {m: int(((machines == m) & (df_train["u_gpu"].to_numpy() > 0)).sum()) for m in mach_list}

    def loss_of(bc: dict, bg: dict, hg: dict) -> float:
        sc = busy_scale(
            df_train,
            np.array([bc[c] for c in cell]),
            np.array([bg[m] for m in machines]),
            np.array([hg[m] for m in machines]),
        )
        return _fit_given_beta(df_train, feat_matrix, col_idx, sc, ref_machine=ref_machine, weight_mode=weight_mode)[0]

    zero = {m: 0.0 for m in mach_list}
    res = minimize_scalar(lambda x: loss_of({c: x for c in sizes.index}, zero, zero), bounds=B_CPU_BOUNDS,
                          method="bounded", options={"xatol": 1e-3})
    pooled = float(res.x)
    bc = {c: pooled for c in sizes.index}
    bg, hg = dict(zero), dict(zero)
    opt = {"method": "bounded", "options": {"xatol": 2e-3}}
    for _ in range(coloc_passes):
        for c in cells:
            bc[c] = float(minimize_scalar(lambda x: loss_of({**bc, c: x}, bg, hg), bounds=B_CPU_BOUNDS, **opt).x)
        for m in mach_list:
            if gpu_n[m] >= min_gpu_n:
                bg[m] = float(minimize_scalar(lambda x: loss_of(bc, {**bg, m: x}, hg), bounds=B_GPU_BOUNDS, **opt).x)
            hg[m] = float(minimize_scalar(lambda x: loss_of(bc, bg, {**hg, m: x}), bounds=HEAT_G_BOUNDS, **opt).x)
    sc = busy_scale(df_train, np.array([bc[c] for c in cell]), np.array([bg[m] for m in machines]),
                    np.array([hg[m] for m in machines]))
    import data as _data  # noqa: E402  (window the rows were built with)
    loss, factors, cm, _ = _fit_given_beta(df_train, feat_matrix, col_idx, sc, ref_machine=ref_machine, weight_mode=weight_mode)
    coloc = {c: (bc[c], int(sizes[c]), "fit" if c in cells else "pooled") for c in sizes.index}
    return WorkModelResult(
        cost_model=cm,
        factors=factors,
        beta=pooled,
        coloc=coloc,
        train_log_rmse=float(np.sqrt(loss)),
        ref_machine=ref_machine,
        weight_mode=weight_mode,
        b_gpu=bg,
        heat_g=hg,
        heat_window_s=_data.HEAT_WINDOW_S,
    )


def coloc_scale(wm: WorkModelResult, df: pd.DataFrame) -> np.ndarray:
    """[Honest] Per-row D171 co-location multiplier: the (machine, tier) cell's b_cpu (pooled for unseen cells),
    the machine's b_gpu and heat g (0 for unseen machines)."""
    bc = np.array([wm.coloc.get(c, (wm.beta,))[0] for c in zip(df["machine"], df["tier"])], dtype=np.float64)
    bg = np.array([(wm.b_gpu or {}).get(m, 0.0) for m in df["machine"]], dtype=np.float64)
    hg = np.array([(wm.heat_g or {}).get(m, 0.0) for m in df["machine"]], dtype=np.float64)
    return busy_scale(df, bc, bg, hg, wm.heat_threshold)


def predict_work_mean(
    wm: WorkModelResult,
    df: pd.DataFrame,
    feat_matrix: np.ndarray,
    col_idx: dict[str, int],
    apply_coloc: bool = True,
) -> np.ndarray:
    """[Honest] Predict mean work (seconds), with or without the D171 co-location multiplier."""
    pred0 = _predict_uncoloc(wm.cost_model, wm.factors, df, feat_matrix, col_idx)
    if apply_coloc:
        return pred0 * coloc_scale(wm, df)
    return pred0


def build_residual_table(
    ratios: np.ndarray,
    tiers: np.ndarray,
    min_empirical_n: int = MIN_EMPIRICAL_N,
    n_knots: int = N_QUANTILE_KNOTS,
) -> pd.DataFrame:
    """[Honest] Build empirical quantile table per thick tier and lognormal fallback per thin tier (D160 Q20)."""
    rows: list[dict] = []
    qs = np.linspace(0.0, 1.0, n_knots)
    for tier in sorted(set(tiers)):
        mask = tiers == tier
        r = ratios[mask]
        r = r[np.isfinite(r) & (r > 0)]
        n = int(len(r))
        if n == 0:
            continue
        lr = np.log(r)
        mu_log = float(np.mean(lr))
        sigma_log = float(np.std(lr, ddof=1)) if n > 1 else 0.0
        if n >= min_empirical_n:
            vals = np.quantile(r, qs)
            for q, v in zip(qs, vals):
                rows.append(
                    {
                        "tier": tier,
                        "mode": "empirical",
                        "q": round(float(q), 6),
                        "ratio": float(v),
                        "mu_log": mu_log,
                        "sigma_log": sigma_log,
                        "n": n,
                    }
                )
        else:
            rows.append(
                {
                    "tier": tier,
                    "mode": "lognormal",
                    "q": np.nan,
                    "ratio": np.nan,
                    "mu_log": mu_log,
                    "sigma_log": sigma_log,
                    "n": n,
                }
            )
    return pd.DataFrame(rows, columns=["tier", "mode", "q", "ratio", "mu_log", "sigma_log", "n"])


def sample_from_residual_table(
    res_df: pd.DataFrame,
    tier: str,
    size: int,
    rng: np.random.Generator,
) -> np.ndarray:
    """[Honest] Draw `size` multiplicative residual ratios for `tier` from residual.csv."""
    sub = res_df[res_df["tier"] == tier]
    if len(sub) == 0:
        raise KeyError(f"no residual entry for tier '{tier}'")
    mode = str(sub["mode"].iloc[0])
    if mode == "empirical":
        sub = sub.sort_values("q")
        u = rng.uniform(0.0, 1.0, size=size)
        return np.interp(u, sub["q"].to_numpy(dtype=np.float64), sub["ratio"].to_numpy(dtype=np.float64))
    mu = float(sub["mu_log"].iloc[0])
    sigma = float(sub["sigma_log"].iloc[0])
    return np.exp(rng.normal(mu, sigma, size=size))


# ---- D167 per-(path, tier) offset + within-path residual -------------------------------------------------
# Path: /offload/show/<show>/<t0>/<t1>/<w>/<h>/<view>/<orient>/<n>/<layers...>
OFFSET_LEVELS = ("path", "layout", "view")  # lookup order; rust_sim models.rs mirrors it (then 1.0)
SHRINK_K = 0.0  # pseudo-rows at log 0 (prototype 12-07: K 0 best on hold-out)


def path_layout(path: str) -> str:
    """[Honest] Path minus /offload/show/<show>/<t0>/<t1>/ (= resolution / view / layout / layers)."""
    return "/".join(path.split("/")[6:])


def path_view(path: str) -> str:
    """[Honest] The view part of a path (track, race, driver, ...); '' if the path is too short."""
    parts = path.split("/")
    return parts[8] if len(parts) > 8 else ""


def _level_key(level: str, path: str) -> str:
    return {"path": path, "layout": path_layout(path), "view": path_view(path)}[level]


@dataclass
class WorkResidual:
    """offsets[level] = {(key, tier): factor}, n[level] = {(key, tier): rows}; within = residual table
    (tier, mode, q, ratio, mu_log, sigma_log, n) of what is left after the offset."""

    offsets: dict[str, dict[tuple[str, str], float]]
    counts: dict[str, dict[tuple[str, str], int]]
    within: pd.DataFrame

    def factor(self, path: str, tier: str) -> float:
        """[Honest] Offset of (path, tier): path -> layout -> view -> 1.0 (first level that has it)."""
        for level in OFFSET_LEVELS:
            f = self.offsets[level].get((_level_key(level, path), tier))
            if f is not None:
                return f
        return 1.0

    def factors(self, paths: np.ndarray, tiers: np.ndarray) -> np.ndarray:
        cache: dict[tuple[str, str], float] = {}
        out = np.empty(len(paths), dtype=np.float64)
        for i, k in enumerate(zip(paths, tiers)):
            if k not in cache:
                cache[k] = self.factor(*k)
            out[i] = cache[k]
        return out


def build_work_residual(
    ratios: np.ndarray,
    paths: np.ndarray,
    tiers: np.ndarray,
    min_empirical_n: int = MIN_EMPIRICAL_N,
    shrink_k: float = SHRINK_K,
    n_knots: int = N_QUANTILE_KNOTS,
) -> WorkResidual:
    """[Honest] D167: offset = exp(shrunk mean log ratio) per (path | layout | view, tier) for THICK tiers
    (>= min_empirical_n rows); within = empirical table of log ratio minus its path offset per thick tier
    (cells with >= 2 rows, deviation scaled by sqrt(n / (n - 1)) so a cell's own mean does not shrink it).
    THIN tiers (cpudec_*): no offsets, within = lognormal of the whole ratio (unchanged, D160 Q20)."""
    ok = np.isfinite(ratios) & (ratios > 0)
    d = pd.DataFrame({"lr": np.log(ratios[ok]), "path": paths[ok], "tier": tiers[ok]})
    n_tier = d.groupby("tier").size()
    thick = set(n_tier[n_tier >= min_empirical_n].index)
    dt = d[d["tier"].isin(thick)].copy()

    offsets: dict[str, dict[tuple[str, str], float]] = {}
    counts: dict[str, dict[tuple[str, str], int]] = {}
    for level in OFFSET_LEVELS:
        dt["key"] = [_level_key(level, p) for p in dt["path"]]
        g = dt.groupby(["key", "tier"])["lr"].agg(["sum", "size"])
        offsets[level] = {k: float(np.exp(s / (n + shrink_k))) for k, s, n in zip(g.index, g["sum"], g["size"])}
        counts[level] = {k: int(n) for k, n in zip(g.index, g["size"])}

    cell = dt.groupby(["path", "tier"])["lr"]
    n_cell = cell.transform("size").to_numpy(dtype=np.float64)
    dev = dt["lr"].to_numpy() - cell.transform("mean").to_numpy()
    keep = n_cell >= 2
    left = pd.DataFrame(
        {"tier": dt["tier"].to_numpy()[keep], "r": np.exp(dev[keep] * np.sqrt(n_cell[keep] / (n_cell[keep] - 1.0)))}
    )
    within = pd.concat(
        [
            build_residual_table(left["r"].to_numpy(), left["tier"].to_numpy(dtype=object), 0, n_knots),
            build_residual_table(
                d["lr"].map(np.exp).to_numpy()[~d["tier"].isin(thick).to_numpy()],
                d["tier"].to_numpy(dtype=object)[~d["tier"].isin(thick).to_numpy()],
                10**12,
                n_knots,
            ),
        ],
        ignore_index=True,
    )
    return WorkResidual(offsets=offsets, counts=counts, within=within)


def sample_work_ratio(wr: WorkResidual, paths: np.ndarray, tier: str, n_mc: int, rng: np.random.Generator) -> np.ndarray:
    """[Honest] (len(paths), n_mc) ratios = offset(path, tier) x within draw (what the sim draws per request)."""
    off = wr.factors(paths, np.full(len(paths), tier, dtype=object))
    return off[:, None] * sample_from_residual_table(wr.within, tier, len(paths) * n_mc, rng).reshape(len(paths), n_mc)


def export_work_models(
    out_dir: Path,
    wm: WorkModelResult,
    wr: WorkResidual,
) -> None:
    """[Dishonest I/O] Write work_coef.csv, factor.csv, offset{,_layout,_view}.csv, residual_within.csv and
    work_params.toml into out_dir; removes a stale pooled residual.csv (D167)."""
    out_dir.mkdir(parents=True, exist_ok=True)

    # 1. work_coef.csv — exact same column schema as stat_predict/coef.csv
    feats = list(dict.fromkeys(f for fs in STAGES.values() for f in fs))
    with (out_dir / "work_coef.csv").open("w") as fh:
        fh.write(",".join(["stage", "backend", "a"] + feats) + "\n")
        for key, c in sorted(wm.cost_model.coef.items()):
            stage, backend = key.split("|", 1)
            fh.write(
                ",".join([stage, backend, f"{c['a']:.6g}"] + [f"{c.get(f, 0.0):.6g}" for f in feats]) + "\n"
            )

    # 2. factor.csv — [machine, stage, backend] -> factor
    fac_rows = [
        {"machine": m, "stage": s, "backend": bk, "factor": f"{val:.6g}"}
        for (m, s, bk), val in sorted(wm.factors.items())
    ]
    pd.DataFrame(fac_rows, columns=["machine", "stage", "backend", "factor"]).to_csv(
        out_dir / "factor.csv", index=False
    )

    # 3. D167 offsets (path / layout / view, tier) + within-path residual table; pooled residual.csv removed
    for level, fname in zip(OFFSET_LEVELS, ("offset.csv", "offset_layout.csv", "offset_view.csv")):
        rows = sorted(wr.offsets[level].items())
        pd.DataFrame(
            {
                level: [k[0] for k, _ in rows],
                "tier": [k[1] for k, _ in rows],
                "factor": [f for _, f in rows],
                "n": [wr.counts[level][k] for k, _ in rows],
            }
        ).to_csv(out_dir / fname, index=False, float_format="%.6g")
    wr.within.to_csv(out_dir / "residual_within.csv", index=False, float_format="%.6g")
    pd.DataFrame(
        [{"machine": m, "tier": t, "b_cpu": b, "n": n, "source": src} for (m, t), (b, n, src) in sorted(wm.coloc.items())],
        columns=["machine", "tier", "b_cpu", "n", "source"],
    ).to_csv(out_dir / "coloc.csv", index=False, float_format="%.6g")
    # D171 per machine: hardware (cores, gpus: the training testbed) + fitted GPU-share slope and heat strength
    from data import MACHINE_CORES, MACHINE_GPUS  # noqa: E402

    ms = sorted(set(MACHINE_CORES) | set(wm.b_gpu or {}) | set(wm.heat_g or {}))
    pd.DataFrame(
        [
            {
                "machine": m,
                "cores": MACHINE_CORES.get(m, np.nan),
                "gpus": MACHINE_GPUS.get(m, np.nan),
                "b_gpu": (wm.b_gpu or {}).get(m, 0.0),
                "heat_g": (wm.heat_g or {}).get(m, 0.0),
                "heat_window_s": wm.heat_window_s,
                "heat_threshold": wm.heat_threshold,
            }
            for m in ms
        ],
        columns=["machine", "cores", "gpus", "b_gpu", "heat_g", "heat_window_s", "heat_threshold"],
    ).to_csv(out_dir / "machine_busy.csv", index=False, float_format="%.6g")
    (out_dir / "residual.csv").unlink(missing_ok=True)

    # 4. work_params.toml — co-location beta and training metadata
    toml_txt = "\n".join(
        [
            "# Truth work model scalar parameters (generated by stat_predict/sim_train/train.py)",
            "[coloc]",
            "# pooled b_cpu (reference); the sim uses coloc.csv (b_cpu per (machine, tier)) + machine_busy.csv (D171)",
            f"beta = {wm.beta:.6f}",
            "",
            "[meta]",
            f'ref_machine = "{wm.ref_machine}"',
            f'weight_mode = "{wm.weight_mode}"',
            f"train_log_rmse = {wm.train_log_rmse:.6f}",
            f"min_empirical_n = {MIN_EMPIRICAL_N}",
            f"offset_shrink_k = {SHRINK_K:g}",
            "",
        ]
    )
    (out_dir / "work_params.toml").write_text(toml_txt)


def load_exported_work_model(model_dir: Path) -> tuple[WorkModelResult, WorkResidual]:
    """[Dishonest I/O] Reload exported work_coef.csv, factor.csv, offsets, residual_within.csv, work_params.toml."""
    coef_df = pd.read_csv(model_dir / "work_coef.csv")
    coef_dict: dict[str, dict[str, float]] = {}
    for _, row in coef_df.iterrows():
        stage = str(row["stage"])
        bk = str(row["backend"])
        coef_dict[f"{stage}|{bk}"] = {"a": float(row["a"]), **{f: float(row[f]) for f in STAGES[stage]}}

    fac_df = pd.read_csv(model_dir / "factor.csv")
    factors = {
        (str(r.machine), str(r.stage), str(r.backend)): float(r.factor)
        for r in fac_df.itertuples(index=False)
    }

    params = tomllib.loads((model_dir / "work_params.toml").read_text())
    ref_machine = str(params["meta"]["ref_machine"])
    mach_summary = {ref_machine: 1.0}
    for m in sorted({mm for mm, _, _ in factors}):
        if m != ref_machine:
            vals = [v for (mm, _, _), v in factors.items() if mm == m]
            mach_summary[m] = float(np.mean(vals)) if vals else 1.0

    co = pd.read_csv(model_dir / "coloc.csv")
    mb = pd.read_csv(model_dir / "machine_busy.csv") if (model_dir / "machine_busy.csv").exists() else None
    wm = WorkModelResult(
        cost_model=CostModel(coef=coef_dict, machine_factor=mach_summary),
        factors=factors,
        beta=float(params["coloc"]["beta"]),
        coloc={(str(r.machine), str(r.tier)): (float(r.b_cpu), int(r.n), str(r.source)) for r in co.itertuples(index=False)},
        train_log_rmse=float(params["meta"]["train_log_rmse"]),
        ref_machine=ref_machine,
        weight_mode=str(params["meta"]["weight_mode"]),
        b_gpu=None if mb is None else {str(r.machine): float(r.b_gpu) for r in mb.itertuples(index=False)},
        heat_g=None if mb is None else {str(r.machine): float(r.heat_g) for r in mb.itertuples(index=False)},
        heat_threshold=HEAT_THRESHOLD if mb is None else float(mb.heat_threshold.iloc[0]),
        heat_window_s=120.0 if mb is None else float(mb.heat_window_s.iloc[0]),
    )
    offsets: dict[str, dict[tuple[str, str], float]] = {}
    counts: dict[str, dict[tuple[str, str], int]] = {}
    for level, fname in zip(OFFSET_LEVELS, ("offset.csv", "offset_layout.csv", "offset_view.csv")):
        o = pd.read_csv(model_dir / fname, dtype={level: str, "tier": str}, keep_default_na=False)
        offsets[level] = {(k, t): float(f) for k, t, f in zip(o[level], o["tier"], o["factor"])}
        counts[level] = {(k, t): int(n) for k, t, n in zip(o[level], o["tier"], o["n"])}
    within = pd.read_csv(model_dir / "residual_within.csv")
    return wm, WorkResidual(offsets=offsets, counts=counts, within=within)
