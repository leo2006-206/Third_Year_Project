#!/usr/bin/env python3
"""Train rust_sim v1 truth work + mechanistic network models and export to sim/model/.

Usage:
    python3 stat_predict/sim_train/train.py [--stat-root DIR] [--out-dir DIR] [--qq-out PNG]
"""

import argparse
from pathlib import Path
import sys

import numpy as np

SIM_TRAIN_DIR = Path(__file__).resolve().parent
REPO_ROOT = SIM_TRAIN_DIR.parent.parent
if str(SIM_TRAIN_DIR) not in sys.path:
    sys.path.insert(0, str(SIM_TRAIN_DIR))

import data  # noqa: E402
from data import (  # noqa: E402
    load_feature_lookup,
    load_work_dataset,
    resolve_default_stat_root,
    resolve_extra_asset_roots,
)
from report import build_report_text, sample_holdout_work  # noqa: E402
from network_model import export_network_models, fit_network_models  # noqa: E402
from qq_plot import make_qq_plot  # noqa: E402
from work_model import (  # noqa: E402
    EXCLUDED_FIT_TIERS,
    MIN_EMPIRICAL_N,
    build_work_residual,
    export_work_models,
    fit_work_model,
    predict_work_mean,
)


def run_training(
    stat_root: Path,
    out_dir: Path,
    qq_out: Path | None = None,
    extra_asset_roots: list[Path] | None = None,
    weight_mode: str = "irls",
) -> None:
    asset_roots = list(extra_asset_roots or []) + resolve_extra_asset_roots(REPO_ROOT)
    feat_map, feat_cols = load_feature_lookup(extra_asset_roots=asset_roots)

    print(f"[sim_train] stat_root = {stat_root}")
    print(f"[sim_train] out_dir   = {out_dir}")

    # 1. Work model (joint co-location beta + per-(machine, stage, backend) factors + NNLS stages)
    df_all, feat_all, col_idx = load_work_dataset(stat_root, feat_map, feat_cols)
    tr_mask = (df_all["split"].to_numpy(dtype=object) == "train") & (
        ~df_all["tier"].isin(EXCLUDED_FIT_TIERS).to_numpy(dtype=bool)
    )
    ho_mask = df_all["split"].to_numpy(dtype=object) == "holdout"
    df_tr = df_all[tr_mask].reset_index(drop=True)
    feat_tr = feat_all[tr_mask]
    df_ho = df_all[ho_mask].reset_index(drop=True)
    feat_ho = feat_all[ho_mask]

    print(f"[sim_train] fitting work model on {len(df_tr)} train rows (holdout: {len(df_ho)} rows)...")
    wm = fit_work_model(df_tr, feat_tr, col_idx, ref_machine="om", weight_mode=weight_mode)
    pred_tr = predict_work_mean(wm, df_tr, feat_tr, col_idx, apply_coloc=True)
    tr_ratios = df_tr["work"].to_numpy(dtype=np.float64) / pred_tr
    wr = build_work_residual(
        tr_ratios, df_tr["path"].to_numpy(dtype=object), df_tr["tier"].to_numpy(dtype=object), min_empirical_n=MIN_EMPIRICAL_N
    )
    export_work_models(out_dir, wm, wr)

    # 2. Mechanistic network models + per-path asset catalog
    print("[sim_train] building asset path catalog from cache-run [ASSET] site logs & fitting network models...")
    net, net_df = fit_network_models(stat_root)
    export_network_models(out_dir, net)

    # 3. Hold-out evaluation report
    report = build_report_text(
        df_all=df_all,
        df_train_fit=df_tr,
        df_ho=df_ho,
        feat_tr=feat_tr,
        feat_ho=feat_ho,
        col_idx=col_idx,
        wm=wm,
        wr=wr,
        net=net,
        net_df=net_df,
    )
    (out_dir / "report.txt").write_text(report)
    print(report)

    # 4. Hold-out QQ plot (follows kb/project/plot.md CLI OUTPUT RULE)
    if qq_out is not None:
        ho_samples = sample_holdout_work(wm, wr, df_ho, feat_ho, col_idx)
        print(make_qq_plot(ho_samples, qq_out))


def main():
    ap = argparse.ArgumentParser(description="Train and export rust_sim v1 truth models -> sim/model/")
    ap.add_argument("--stat-root", type=Path, default=None, help="Path to stat/ directory (auto-detects main checkout if in worktree)")
    ap.add_argument("--out-dir", type=Path, default=REPO_ROOT / "sim/model", help="Output directory (default: sim/model)")
    ap.add_argument("--qq-out", type=Path, default=REPO_ROOT / "temp/figs/sim_train_qq.png", help="Hold-out QQ plot PNG path")
    ap.add_argument("--no-qq", action="store_true", help="Skip QQ plot generation")
    ap.add_argument(
        "--all-data",
        action="store_true",
        help="final refit: hold-out seeds also train (production model -> sim/model); validation = default fit -> sim/model_trainonly",
    )
    ap.add_argument("--asset-root", action="append", type=Path, default=[], help="Extra asset root (for obm/ shows)")
    ap.add_argument("--weight-mode", choices=("irls", "1/y"), default="irls", help="Stage NNLS weighting (default: irls)")
    ap.add_argument("--heat-window-s", type=float, default=None, help="D171 heat moving-average window (default data.HEAT_WINDOW_S = 120)")
    args = ap.parse_args()
    if args.heat_window_s is not None:
        data.set_heat_window(args.heat_window_s)

    if args.all_data:
        data.set_all_data()
        args.no_qq = True  # no hold-out rows left to plot
    stat_root = args.stat_root.resolve() if args.stat_root else resolve_default_stat_root(REPO_ROOT)
    out_dir = args.out_dir.resolve()
    qq_out = None if args.no_qq else args.qq_out.resolve()
    run_training(stat_root, out_dir, qq_out=qq_out, extra_asset_roots=args.asset_root, weight_mode=args.weight_mode)


if __name__ == "__main__":
    main()
