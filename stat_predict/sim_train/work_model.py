"""Truth work model for rust_sim: stat_predict formula refit with joint co-location beta,
per-(machine, stage, backend) hardware factors, and per-tier empirical residual table.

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


@dataclass
class WorkModelResult:
    cost_model: CostModel
    factors: dict[tuple[str, str, str], float]  # (machine, stage, backend) -> factor
    beta: float
    train_log_rmse: float
    ref_machine: str
    weight_mode: str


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


def _fit_given_beta(
    df: pd.DataFrame,
    feat_matrix: np.ndarray,
    col_idx: dict[str, int],
    beta: float,
    ref_machine: str = "om",
    weight_mode: str = "irls",
    min_rows: int = 3,
) -> tuple[float, dict[tuple[str, str, str], float], CostModel, np.ndarray]:
    """[Honest] Fit stage NNLS models and (machine, stage, backend) factors for a fixed co-location beta."""
    scale = 1.0 + beta * df["k_eff"].to_numpy(dtype=np.float64)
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
    beta_bounds: tuple[float, float] = (0.0, 0.35),
) -> WorkModelResult:
    """[Honest] Jointly fit co-location beta, (machine, stage, backend) factors, and stage NNLS models."""
    res = minimize_scalar(
        lambda b: _fit_given_beta(df_train, feat_matrix, col_idx, b, ref_machine=ref_machine, weight_mode=weight_mode)[0],
        bounds=beta_bounds,
        method="bounded",
        options={"xatol": 1e-4},
    )
    beta_opt = float(res.x)
    loss, factors, cm, _ = _fit_given_beta(
        df_train, feat_matrix, col_idx, beta_opt, ref_machine=ref_machine, weight_mode=weight_mode
    )
    return WorkModelResult(
        cost_model=cm,
        factors=factors,
        beta=beta_opt,
        train_log_rmse=float(np.sqrt(loss)),
        ref_machine=ref_machine,
        weight_mode=weight_mode,
    )


def predict_work_mean(
    wm: WorkModelResult,
    df: pd.DataFrame,
    feat_matrix: np.ndarray,
    col_idx: dict[str, int],
    apply_coloc: bool = True,
) -> np.ndarray:
    """[Honest] Predict mean work (seconds), with or without (1 + beta * k_eff)."""
    pred0 = _predict_uncoloc(wm.cost_model, wm.factors, df, feat_matrix, col_idx)
    if apply_coloc:
        return pred0 * (1.0 + wm.beta * df["k_eff"].to_numpy(dtype=np.float64))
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


def export_work_models(
    out_dir: Path,
    wm: WorkModelResult,
    res_df: pd.DataFrame,
) -> None:
    """[Dishonest I/O] Write work_coef.csv, factor.csv, residual.csv, and work_params.toml into out_dir."""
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

    # 3. residual.csv — empirical quantile table per thick tier + lognormal fallback for thin tiers
    res_out = res_df.copy()
    res_out.to_csv(out_dir / "residual.csv", index=False, float_format="%.6g")

    # 4. work_params.toml — co-location beta and training metadata
    toml_txt = "\n".join(
        [
            "# Truth work model scalar parameters (generated by stat_predict/sim_train/train.py)",
            "[coloc]",
            f"beta = {wm.beta:.6f}",
            "",
            "[meta]",
            f'ref_machine = "{wm.ref_machine}"',
            f'weight_mode = "{wm.weight_mode}"',
            f"train_log_rmse = {wm.train_log_rmse:.6f}",
            f"min_empirical_n = {MIN_EMPIRICAL_N}",
            "",
        ]
    )
    (out_dir / "work_params.toml").write_text(toml_txt)


def load_exported_work_model(model_dir: Path) -> tuple[WorkModelResult, pd.DataFrame]:
    """[Dishonest I/O] Reload exported work_coef.csv, factor.csv, residual.csv, and work_params.toml."""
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

    wm = WorkModelResult(
        cost_model=CostModel(coef=coef_dict, machine_factor=mach_summary),
        factors=factors,
        beta=float(params["coloc"]["beta"]),
        train_log_rmse=float(params["meta"]["train_log_rmse"]),
        ref_machine=ref_machine,
        weight_mode=str(params["meta"]["weight_mode"]),
    )
    res_df = pd.read_csv(model_dir / "residual.csv")
    return wm, res_df
