"""Hold-out evaluation and text report generator for trained sim truth models (seam S4)."""

import numpy as np
import pandas as pd

from network_model import NetworkModelResult
from work_model import (
    WorkModelResult,
    OFFSET_LEVELS,
    WorkResidual,
    predict_work_mean,
    sample_work_ratio,
)


def _dist_stats(x: np.ndarray) -> tuple[float, float, float, float]:
    return (
        float(np.mean(x)),
        float(np.percentile(x, 50)),
        float(np.percentile(x, 90)),
        float(np.percentile(x, 99)),
    )


def _fmt_err(mod: float, obs: float) -> str:
    return f"{(mod / obs - 1.0) * 100.0:+5.1f}%" if obs > 0 else "   n/a"


def sample_holdout_work(
    wm: WorkModelResult,
    wr: WorkResidual,
    df_ho: pd.DataFrame,
    feat_ho: np.ndarray,
    col_idx: dict[str, int],
    n_mc: int = 50,
    seed: int = 20261206,
) -> dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]]:
    """[Honest] Return per-tier (obs_work_s, pred_mean_s, sampled_work_s) arrays on holdout."""
    pred_ho = predict_work_mean(wm, df_ho, feat_ho, col_idx, apply_coloc=True)
    rng = np.random.default_rng(seed)
    out: dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]] = {}
    for tier in ("gpu", "llvm", "cpu"):
        mask = df_ho["tier"].to_numpy(dtype=object) == tier
        if not mask.any():
            continue
        obs = df_ho["work"].to_numpy(dtype=np.float64)[mask]
        p = pred_ho[mask]
        draws = sample_work_ratio(wr, df_ho["path"].to_numpy(dtype=object)[mask], tier, n_mc, rng)
        sim = (p[:, None] * draws).ravel()
        out[tier] = (obs, p, sim)
    return out


def build_report_text(
    df_all: pd.DataFrame,
    df_train_fit: pd.DataFrame,
    df_ho: pd.DataFrame,
    feat_tr: np.ndarray,
    feat_ho: np.ndarray,
    col_idx: dict[str, int],
    wm: WorkModelResult,
    wr: WorkResidual,
    net: NetworkModelResult,
    net_df: pd.DataFrame,
    n_mc: int = 50,
    seed: int = 20261206,
) -> str:
    """[Honest] Format the complete hold-out validation report (sim/model/report.txt)."""
    lines: list[str] = []
    lines.append("rust_sim v1 Truth Model Training & Hold-Out Report (Seam S4)")
    lines.append("=" * 72)

    # 1. Dataset summary
    lines.append("")
    lines.append("1. Dataset & Split Summary")
    lines.append("-" * 72)
    lines.append(f"Total work rows loaded (non-PSC, status=200, site): {len(df_all)}")
    lines.append(f"  Train rows (fitted):   {len(df_train_fit)}  (excl. calib1/llvm 4c & 2c core-count cells)")
    lines.append(f"  Hold-out rows:         {len(df_ho)}  (seeds 2042-2045 + calib1/s2049)")
    split_tbl = df_all.groupby(["dataset", "split"]).size().unstack(fill_value=0)
    lines.append(split_tbl.to_string())

    # 2. Work model parameters
    lines.append("")
    lines.append("2. Work Model Parameters (Joint Co-Location + Per-(Machine, Stage, Backend) Factors)")
    lines.append("-" * 72)
    lines.append(f"Weight mode:             {wm.weight_mode} (relative-error NNLS, unbiased 1/yhat weights)")
    lines.append(f"Reference machine:       {wm.ref_machine} (factor = 1.0)")
    lines.append(f"Pooled b_cpu:            {wm.beta:.4f} per unit machine-core share of co-working containers (reference)")
    lines.append("Co-location b_cpu per (machine, tier) (D171, coloc.csv; the sim uses these):")
    for (m, t), (b, n, src) in sorted(wm.coloc.items()):
        lines.append(f"  {m:4s} {t:12s} b_cpu {b:.4f}  n {n:6d}  {src}")
    lines.append(f"Per machine (machine_busy.csv): heat window {wm.heat_window_s:g} s, threshold {wm.heat_threshold:g}")
    for m in sorted(set(wm.b_gpu or {}) | set(wm.heat_g or {})):
        lines.append(f"  {m:4s} b_gpu {(wm.b_gpu or {}).get(m, 0.0):.4f}  heat_g {(wm.heat_g or {}).get(m, 0.0):.4f}")
    lines.append(f"Train log-RMSE (work):   {wm.train_log_rmse:.4f}")
    lines.append("")
    lines.append("Machine factors (rs / om):")
    for (m, s, bk), val in sorted(wm.factors.items()):
        if m != wm.ref_machine:
            lines.append(f"  {m:4s}  {s:6s} | {bk:14s} = {val:.4f}")
    lines.append("")
    lines.append("Stage NNLS coefficients (seconds per full 10 s segment on reference machine om):")
    for key, c in sorted(wm.cost_model.coef.items()):
        nz = "  ".join(f"{k}={v:.4f}" for k, v in c.items() if k == "a" or v > 1e-6)
        lines.append(f"  {key:20s}: {nz}")

    # 3. D167 offsets + within-path residual
    lines.append("")
    lines.append("3. Work Offset (per path / layout / view, tier) + Within-Path Residual (train split, D167)")
    lines.append("-" * 72)
    for level in OFFSET_LEVELS:
        f = np.array(list(wr.offsets[level].values()))
        if len(f):
            p1, p50, p99 = np.percentile(f, [1, 50, 99])
            lines.append(f"  offsets by {level:6s}: {len(f):6d} (key, tier) cells, factor p1 {p1:.2f} p50 {p50:.2f} p99 {p99:.2f}")
    lines.append(f"{'tier':14s} {'mode':10s} {'n':>6s} {'p10':>6s} {'med':>6s} {'p90':>6s} {'p99':>6s} {'sig_log':>8s}")
    for tier, grp in wr.within.groupby("tier", sort=True):
        mode = str(grp["mode"].iloc[0])
        n = int(grp["n"].iloc[0])
        if mode == "empirical":
            g = grp.sort_values("q")
            p10, p50, p90, p99 = (float(np.interp(q, g["q"], g["ratio"])) for q in (0.1, 0.5, 0.9, 0.99))
        else:
            p10 = p50 = p90 = p99 = float("nan")
        lines.append(f"{tier:14s} {mode:10s} {n:6d} {p10:6.3f} {p50:6.3f} {p90:6.3f} {p99:6.3f} {float(grp['sigma_log'].iloc[0]):8.3f}")
    ho_cov = np.mean([(p, t) in wr.offsets["path"] for p, t in zip(df_ho["path"], df_ho["tier"])]) if len(df_ho) else float("nan")
    lines.append(f"Hold-out rows with a per-path offset: {100.0 * ho_cov:.1f} % (rest: layout / view / 1.0)")
    if len(df_ho):
        pred_ho = predict_work_mean(wm, df_ho, feat_ho, col_idx, apply_coloc=True)
        lr = np.log(df_ho["work"].to_numpy(dtype=np.float64) / pred_ho)
        left = lr - np.log(wr.factors(df_ho["path"].to_numpy(dtype=object), df_ho["tier"].to_numpy(dtype=object)))
        for tier in ("gpu", "llvm", "cpu"):
            m = df_ho["tier"].to_numpy(dtype=object) == tier
            if m.any():
                lines.append(f"  hold-out {tier:4s}: sd_log before offset {lr[m].std():.3f}, after {left[m].std():.3f}, mean ratio left {np.exp(left[m]).mean():.3f}")

    # 4. Hold-out work distribution per tier (PRIMARY SEAM S4 CHECK)
    lines.append("")
    lines.append(f"4. Hold-Out Work Distribution per Tier (obs vs model, {n_mc}x MC draws, units: seconds)")
    lines.append("-" * 72)
    ho_samples = sample_holdout_work(wm, wr, df_ho, feat_ho, col_idx, n_mc=n_mc, seed=seed)
    lines.append(
        f"{'tier':6s} {'n':>6s} | {'obs mean/p50/p90/p99 (s)':27s} | {'mod mean/p50/p90/p99 (s)':27s} | {'err mean/p50/p90/p99':26s}"
    )
    for tier in ("gpu", "llvm", "cpu"):
        if tier not in ho_samples:
            continue
        obs, pred_only, sim = ho_samples[tier]
        o_m, o50, o90, o99 = _dist_stats(obs)
        s_m, s50, s90, s99 = _dist_stats(sim)
        lines.append(
            f"{tier:6s} {len(obs):6d} | "
            f"{o_m:5.2f} / {o50:5.2f} / {o90:5.2f} / {o99:5.2f} | "
            f"{s_m:5.2f} / {s50:5.2f} / {s90:5.2f} / {s99:5.2f} | "
            f"{_fmt_err(s_m, o_m)} / {_fmt_err(s50, o50)} / {_fmt_err(s90, o90)} / {_fmt_err(s99, o99)}"
        )

    # Pred-only diagnostic (before residual draw)
    lines.append("")
    lines.append("Diagnostic — deterministic pred_only (before empirical residual resampling):")
    for tier in ("gpu", "llvm", "cpu"):
        if tier not in ho_samples:
            continue
        obs, pred_only, _ = ho_samples[tier]
        o_m, o50, o90, o99 = _dist_stats(obs)
        p_m, p50, p90, p99 = _dist_stats(pred_only)
        lines.append(
            f"  {tier:6s}: pred_only err mean/p50/p90/p99 = "
            f"{_fmt_err(p_m, o_m)} / {_fmt_err(p50, o50)} / {_fmt_err(p90, o90)} / {_fmt_err(p99, o99)}"
        )

    # Breakdown by hold-out subset (s2049, seed2042 c1, seed2042 c2)
    lines.append("")
    lines.append("Breakdown by hold-out subset (s2049 vs seed2042 c1 vs seed2042 c2):")
    subsets = [
        ("s2049", df_ho["tag"].to_numpy(dtype=object) == "s2049"),
        ("seed2042_c1", (df_ho["tag"].to_numpy(dtype=object) != "s2049") & (~df_ho["is_c2"].to_numpy(dtype=bool))),
        ("seed2042_c2", (df_ho["tag"].to_numpy(dtype=object) != "s2049") & (df_ho["is_c2"].to_numpy(dtype=bool))),
    ]
    for sname, smask in subsets:
        if not smask.any():
            continue
        sub_samples = sample_holdout_work(wm, wr, df_ho[smask].reset_index(drop=True), feat_ho[smask], col_idx, n_mc=n_mc, seed=seed)
        lines.append(f"  [{sname}]")
        for tier in ("gpu", "llvm", "cpu"):
            if tier not in sub_samples:
                continue
            obs, _, sim = sub_samples[tier]
            o_m, o50, o90, o99 = _dist_stats(obs)
            s_m, s50, s90, s99 = _dist_stats(sim)
            lines.append(
                f"    {tier:4s} n={len(obs):5d} | obs {o50:5.2f}/{o90:5.2f}/{o99:5.2f} s | "
                f"mod {s50:5.2f}/{s90:5.2f}/{s99:5.2f} s | err p50/p90/p99 = "
                f"{_fmt_err(s50, o50)} / {_fmt_err(s90, o90)} / {_fmt_err(s99, o99)}"
            )

    lines.append("")
    # 5. Network models evaluation
    lines.append("")
    lines.append("5. Mechanistic Network Models (fit on non-holdout mct_none rows)")
    lines.append("-" * 72)
    ap, lp, bp = net.asset_params, net.legs_params, net.body_params
    tr_net = net_df[net_df["split"] == "train"]
    ho_net = net_df[net_df["split"] == "holdout"]
    n_der = int((net.asset_paths.get("source") == "derived").sum()) if "source" in net.asset_paths else 0
    lines.append(
        f"Asset path catalog: {len(net.asset_paths)} paths ({len(net.asset_paths) - n_der} from cache-run [ASSET] site logs, "
        f"{n_der} derived from the show spec, ticket 05)"
    )
    lines.append(f"mct_none rows: train={len(tr_net)}, holdout={len(ho_net)}")
    lines.append(
        f"Asset params (D169): per request {ap['q0_ms']:.1f} ms + {ap['q1_rtt']:.2f} RTT, per fetch {ap['e0_ms']:.2f} ms + {ap['r_rtt']:.3f} RTT, "
        f"no-cache extra {ap['nocache_rtt']:.2f} RTT/req, video ms/MB = {ap['v1_rtt_per_mb']:.4f} d + {ap['v2_rtt2_per_mb']:.6f} d^2 "
        f"(30 / 60 / 100 / 200: " + " / ".join(f"{ap['v1_rtt_per_mb'] * x + ap['v2_rtt2_per_mb'] * x * x:.0f}" for x in (30, 60, 100, 200))
        + f"), sigma_log={ap['sigma_log']:.3f}"
    )
    lines.append(
        f"Legs params:  req={lp['req_rtt']:.3f} RTT, head={lp['head_rtt']:.3f} RTT, total={lp['total_rtt']:.3f} RTT"
    )
    lines.append(
        f"Body params:  a0={bp['a0_ms']:.2f} ms, a_rtt={bp['a_rtt']:.3f} ms/RTT, "
        f"b0={bp['b0_ms_per_mb']:.2f} ms/MB, b_rtt={bp['b_rtt_per_mb']:.3f} ms/(MB*RTT)"
    )

    # Check asset & body & net_ms(legs+U) on train & holdout by RTT
    lines.append("")
    lines.append("Asset mean error by RTT (ms):")
    for sname, sdf in (("train", tr_net), ("holdout", ho_net)):
        p = (
            ap["q0_ms"] + ap["q1_rtt"] * sdf["d"].values
            + sdf["n_small"].values * (ap["e0_ms"] + ap["r_rtt"] * sdf["d"].values)
            + sdf["video_MB"].values * (ap["v1_rtt_per_mb"] * sdf["d"].values + ap["v2_rtt2_per_mb"] * sdf["d"].values ** 2)
            + ap["nocache_rtt"] * sdf["d"].values
        )
        parts = []
        for dv, g in sdf.assign(p=p).groupby("d"):
            parts.append(f"d={int(dv):3d}: obs={g['asset_ms'].mean():6.0f} pred={g['p'].mean():6.0f} ({(g['p'].mean()/g['asset_ms'].mean()-1)*100:+.1f}%)")
        lines.append(f"  {sname:7s}: " + " | ".join(parts))

    lines.append("")
    lines.append("Body mean error by RTT (ms):")
    for sname, sdf in (("train", tr_net.dropna(subset=["client_net_ms"])), ("holdout", ho_net.dropna(subset=["client_net_ms"]))):
        p = (
            bp["a0_ms"] + bp["a_rtt"] * sdf["d"].values
            + (bp["b0_ms_per_mb"] + bp["b_rtt_per_mb"] * sdf["d"].values) * sdf["resp_MB"].values
        )
        parts = []
        for dv, g in sdf.assign(p=p).groupby("d"):
            parts.append(f"d={int(dv):3d}: obs={g['client_net_ms'].mean():5.0f} pred={g['p'].mean():5.0f} ({(g['p'].mean()/g['client_net_ms'].mean()-1)*100:+.1f}%)")
        lines.append(f"  {sname:7s}: " + " | ".join(parts))

    lines.append("")
    lines.append("Untimed site tail U = max(0, net_ms - legs * RTT) summary by RTT (ms):")
    for dv, grp in net.u_table.groupby("rtt_ms"):
        n_u = int(grp["n"].iloc[0])
        u50 = float(np.interp(0.50, grp["q"], grp["u_ms"]))
        u90 = float(np.interp(0.90, grp["q"], grp["u_ms"]))
        u99 = float(np.interp(0.99, grp["q"], grp["u_ms"]))
        lines.append(f"  d={int(dv):3d} ms (n={n_u:4d}): U p50={u50:5.1f} ms, p90={u90:6.1f} ms, p99={u99:7.1f} ms")

    lines.append("")
    return "\n".join(lines)
