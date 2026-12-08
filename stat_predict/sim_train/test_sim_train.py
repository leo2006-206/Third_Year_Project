#!/usr/bin/env python3
"""Tests for stat_predict/sim_train (known-answer unit tests + seam S4 export checks).

Run:
    python3 -m unittest discover -s stat_predict/sim_train -p 'test_*.py' -v
"""

import csv
import json
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

import numpy as np
import pandas as pd

SIM_TRAIN_DIR = Path(__file__).resolve().parent
STAT_PREDICT_DIR = SIM_TRAIN_DIR.parent
WT_ROOT = STAT_PREDICT_DIR.parent
for p in (str(SIM_TRAIN_DIR), str(STAT_PREDICT_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from data import (  # noqa: E402
    INCLUDED_DATASETS,
    classify_run,
    compute_busy,
    compute_keff,
    discover_run_csvs,
    machine_of_worker,
    site_config_for_port,
)
from network_model import (  # noqa: E402
    add_derived_paths,
    build_u_table,
    export_network_models,
    fit_asset_params,
    fit_body_params,
    fit_legs_rtt,
    is_next_segment,
    parse_asset_requests,
    parse_asset_site_log,
)
from show_assets import ShowAssets, catalogue_paths  # noqa: E402
from work_model import (  # noqa: E402
    MIN_EMPIRICAL_N,
    build_residual_table,
    build_work_residual,
    export_work_models,
    fit_work_model,
    load_exported_work_model,
    path_layout,
    path_view,
    predict_work_mean,
    sample_from_residual_table,
)


class TestDataHygiene(unittest.TestCase):
    def test_compute_keff_exact_overlaps(self):
        # 3 requests on om (7010 + 7020) and 1 on rs (7010, should NOT overlap with om)
        # om 7010 req 0: work [1000, 3000] (dur 2000)
        # om 7020 req 1: work [2000, 4000] (overlaps req 0 by 1000 -> k=0.5 for both)
        # om 7030 req 2: work [1000, 3000] (overlaps req 0 by 2000 -> +1.0 for req 0 -> total 1.5)
        # rs 7010 req 3: work [1000, 3000] (different host -> k=0.0)
        df = pd.DataFrame(
            {
                "worker": [
                    "obm-offload-om1:7010",
                    "obm-offload-om2:7020",
                    "obm-offload-om3:7030",
                    "10.10.0.2:7010",
                ],
                "send_epoch_ms": [970.0, 1970.0, 970.0, 940.0],
                "wait_ms": [0.0, 0.0, 0.0, 0.0],
                "queue_ms": [0.0, 0.0, 0.0, 0.0],
                "asset_ms": [0.0, 0.0, 0.0, 0.0],
                "work_ms": [2000.0, 2000.0, 2000.0, 2000.0],
            }
        )
        k, machines, ports = compute_keff(df, d_om=30.0, d_rs=60.0)
        np.testing.assert_allclose(k, [1.5, 1.0, 1.5, 0.0], atol=1e-9)
        self.assertEqual(list(machines), ["om", "om", "om", "rs"])
        self.assertEqual(list(ports), ["7010", "7020", "7030", "7010"])

    def test_compute_busy_core_weighted_gpu_share_and_heat(self):
        """D171: same 4 requests as above; cores om 4 / 8 / 2, 7010 + 7020 render on the GPU (2 s heat window)."""
        df = pd.DataFrame(
            {
                "worker": ["obm-offload-om1:7010", "obm-offload-om2:7020", "obm-offload-om3:7030", "10.10.0.2:7010"],
                "send_epoch_ms": [970.0, 1970.0, 970.0, 940.0],
                "wait_ms": [0.0] * 4,
                "queue_ms": [0.0] * 4,
                "asset_ms": [0.0] * 4,
                "work_ms": [2000.0] * 4,
            }
        )
        _, machines, ports = compute_keff(df, d_om=30.0, d_rs=60.0)
        cores = np.array([4.0, 8.0, 2.0, 4.0])
        gpu = np.array([True, True, False, True])
        u_cpu, u_gpu, heat = compute_busy(df, machines, ports, cores, gpu, 30.0, 60.0, window_s=2.0)
        # req0: 1000 ms x 8 cores (req1) + 2000 x 2 (req2) over 2000 ms / 32 cores
        np.testing.assert_allclose(u_cpu, [12000 / 2000 / 32, 6000 / 2000 / 32, 16000 / 2000 / 32, 0.0], atol=1e-12)
        np.testing.assert_allclose(u_gpu, [0.5, 0.5, 0.0, 0.0], atol=1e-12)
        # req1 starts at 2000: window [0, 2000] holds req0 1000 ms x 4 + req2 1000 ms x 2
        np.testing.assert_allclose(heat, [0.0, 6000 / 2000 / 32, 0.0, 0.0], atol=1e-12)

    def test_classify_run_holdout_and_exclusions(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cases = [
                ("sitefix/seed2037/run_a1.2_c1/mct_none_1.csv", "train", False, (30.0, 60.0)),
                ("sitefix/seed2042/run_a1.2_c1/mct_none_1.csv", "holdout", False, (30.0, 60.0)),
                ("sitefix/seed2045/run_a0.5_c2/mct_none_1.csv", "holdout", False, (30.0, 60.0)),
                ("calib1/s2049/run_a1.2_c1/mct_none_1.csv", "holdout", False, (30.0, 60.0)),
                ("calib1/swap/run_a1.2_c1/mct_none_1.csv", "train", False, (60.0, 30.0)),
                ("calib1/net100/run_a1.2_c1/mct_none_1.csv", "train", False, (100.0, 100.0)),
                ("sitefix/seed2037/run_a1.2_c1/mct_PSC11_1.csv", "train", True, (30.0, 60.0)),
            ]
            for rel, exp_split, exp_psc, exp_del in cases:
                p = root / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("x\n")
                meta = classify_run(p, root)
                self.assertEqual(meta.split, exp_split, rel)
                self.assertEqual(meta.is_psc, exp_psc, rel)
                self.assertEqual((meta.d_om, meta.d_rs), exp_del, rel)

            # Excluded dirs & bad files must never be discovered
            for excl in [
                "pre-sitefix/seed2037/run_a1.2_c1/mct_none_1.csv",
                "old_nonfifo/seed2037/run_a1.2_c1/mct_none_1.csv",
                "timings/syn_timings.csv",
                "sitefix/feature_plot/summary/runs.csv",
                "sitefix/seed2037/run_a0.5_c1/mct_SlfuAlfuPSC11_1_e.csv",
            ]:
                p = root / excl
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("x\n")

            found = discover_run_csvs(root)
            rel_found = {str(f.relative_to(root)) for f in found}
            self.assertEqual(len(rel_found), len(cases))
            for rel, *_ in cases:
                self.assertIn(rel, rel_found)
            self.assertEqual(
                set(INCLUDED_DATASETS),
                {"sitefix", "sitefix_rho0.6", "calib1", "long3600", "load1.2", "load1.6"},
            )

    def test_site_config_mapping(self):
        self.assertEqual(site_config_for_port("7010", is_c2=False, tag="base"), ("gpu", "gpu", "cpu", "gpu"))
        self.assertEqual(site_config_for_port("7020", is_c2=True, tag="sitefix"), ("gpu", "gpu", "cpu", "gpu"))
        self.assertEqual(site_config_for_port("7020", is_c2=False, tag="base"), ("gpu", "llvmpipe", "cpu", "llvm"))
        self.assertEqual(site_config_for_port("7030", is_c2=False, tag="base"), ("gpu", "cpu", "cpu", "cpu"))
        self.assertEqual(site_config_for_port("7010", is_c2=False, tag="cpudec"), ("cpu", "gpu", "cpu", "cpudec_gpu"))
        self.assertEqual(site_config_for_port("7030", is_c2=False, tag="llvm"), ("gpu", "llvmpipe", "cpu", "llvm_2c"))


class TestWorkModelRecovery(unittest.TestCase):
    def test_joint_beta_factor_coef_recovery(self):
        """Synthetic data with known D171 co-location (b_cpu, b_gpu, heat g), per-(stage, backend) factors, linear stage coefs."""
        rng = np.random.default_rng(123)
        true_bcpu = {"om": 1.4, "rs": 0.6}  # per (machine, tier), same for both tiers here
        true_bgpu = {"om": 0.15, "rs": 0.10}
        true_heat = {"om": 0.0, "rs": 0.30}
        true_factors = {
            ("om", "decode", "gpu"): 1.0,
            ("rs", "decode", "gpu"): 0.70,
            ("om", "render", "gpu"): 1.0,
            ("rs", "render", "gpu"): 0.85,
            ("om", "render", "llvmpipe"): 1.0,
            ("rs", "render", "llvmpipe"): 0.72,
            ("om", "encode", "gpu+cpu"): 1.0,
            ("rs", "encode", "gpu+cpu"): 0.78,
            ("om", "encode", "llvmpipe+cpu"): 1.0,
            ("rs", "encode", "llvmpipe+cpu"): 0.76,
        }
        # Build 40 synthetic paths with varied features
        n_paths = 40
        paths = [f"/offload/show/s.json/{i*10}/{(i+1)*10}/1280/720/v/landscape/2/a|b" for i in range(n_paths)]
        feat_names = [
            "n_video", "dec_mpix", "dec_mbps",
            "n_layers", "disp_frac", "anim_frac", "scaled_frac", "chroma_frac", "alpha_frac", "n_reframe",
            "video_frac", "n_anim", "out_mpix", "seg_frac",
        ]
        feat_map = {}
        for i, p in enumerate(paths):
            feat_map[p] = {
                "n_video": float(1 + (i % 4)),
                "dec_mpix": float(0.5 + 0.5 * (i % 5)),
                "dec_mbps": float(1.0 + 1.5 * (i % 6)),
                "n_layers": float(2 + (i % 4)),
                "disp_frac": float(1.0 + 0.3 * (i % 3)),
                "anim_frac": float(0.5 * (i % 3)),
                "scaled_frac": float(0.25 * (i % 4)),
                "chroma_frac": float(1.0 if i % 5 == 0 else 0.0),
                "alpha_frac": float(1.0 if i % 4 == 1 else 0.0),
                "n_reframe": float(i % 2),
                "video_frac": float(0.5 + 0.5 * (i % 2)),
                "n_anim": float(i % 3),
                "out_mpix": 0.9216,
                "seg_frac": 0.4 if i % 10 == 9 else 1.0,
            }

        rows = []
        for tier, dec_b, ren_b, enc_b in [("gpu", "gpu", "gpu", "cpu"), ("llvm", "gpu", "llvmpipe", "cpu")]:
            for mach in ("om", "rs"):
                for p in paths:
                    f = feat_map[p]
                    for _ in range(8):
                        u_cpu = float(rng.uniform(0.0, 0.4))
                        u_gpu = float(rng.uniform(0.0, 1.0)) if (tier == "gpu" and rng.uniform() < 0.6) else 0.0
                        heat = float(rng.uniform(0.0, 0.45))
                        coloc = (1.0 + true_bcpu[mach] * u_cpu + true_bgpu[mach] * u_gpu) * (1.0 + true_heat[mach] * max(heat - 0.15, 0.0))
                        sf = f["seg_frac"]
                        noise = float(np.exp(rng.normal(0.0, 0.01)))
                        t_dec = (0.05 + 0.15 * f["n_video"] + 0.45 * f["dec_mpix"] + 0.02 * f["dec_mbps"]) * sf * true_factors[(mach, "decode", dec_b)] * coloc * noise
                        if ren_b == "gpu":
                            t_ren = (0.10 + 0.20 * f["scaled_frac"] + 4.5 * f["chroma_frac"] + 1.4 * f["alpha_frac"]) * sf * true_factors[(mach, "render", ren_b)] * coloc * noise
                        else:
                            t_ren = (0.80 + 0.25 * f["n_layers"] + 0.30 * f["scaled_frac"] + 4.8 * f["chroma_frac"] + 1.2 * f["alpha_frac"]) * sf * true_factors[(mach, "render", ren_b)] * coloc * noise
                        enc_k = f"{ren_b}+{enc_b}"
                        t_enc = (1.30 + 0.40 * f["video_frac"]) * sf * true_factors[(mach, "encode", enc_k)] * coloc * noise
                        rows.append(
                            {
                                "machine": mach,
                                "decode": dec_b,
                                "render": ren_b,
                                "encode": enc_b,
                                "tier": tier,
                                "k_eff": 0.0,
                                "u_cpu": u_cpu,
                                "u_gpu": u_gpu,
                                "heat": heat,
                                "t_decode": t_dec,
                                "t_render": t_ren,
                                "t_encode": t_enc,
                                "work": t_dec + t_ren + t_enc,
                                "path": p,
                            }
                        )
        df = pd.DataFrame(rows)
        feat_matrix = np.array([[feat_map[p][c] for c in feat_names] for p in df["path"]], dtype=np.float64)
        col_idx = {c: i for i, c in enumerate(feat_names)}

        wm = fit_work_model(df, feat_matrix, col_idx, ref_machine="om", min_coloc_n=100, min_gpu_n=50)
        for (m, t), (b, n, src) in wm.coloc.items():
            self.assertEqual(src, "fit")
            self.assertAlmostEqual(b, true_bcpu[m], delta=0.08, msg=f"b_cpu {m} {t}")
        for m in ("om", "rs"):
            self.assertAlmostEqual(wm.b_gpu[m], true_bgpu[m], delta=0.03, msg=f"b_gpu {m}")
            self.assertAlmostEqual(wm.heat_g[m], true_heat[m], delta=0.06, msg=f"heat_g {m}")
        for key, true_f in true_factors.items():
            self.assertAlmostEqual(wm.factors[key], true_f, delta=0.02, msg=f"factor {key}")
        self.assertAlmostEqual(wm.cost_model.coef["decode|gpu"]["dec_mpix"], 0.45, delta=0.02)
        self.assertAlmostEqual(wm.cost_model.coef["render|gpu"]["chroma_frac"], 4.50, delta=0.05)

        pred = predict_work_mean(wm, df, feat_matrix, col_idx)
        rel_err = np.abs(pred - df["work"].values) / df["work"].values
        self.assertLess(float(np.median(rel_err)), 0.015)

        # Residual table: thick tiers get empirical, synthetic thin tier gets lognormal fallback
        ratios = df["work"].values / pred
        tiers = df["tier"].values
        # Append a thin tier with 25 rows
        thin_r = np.exp(rng.normal(0.0, 0.15, size=25))
        res_df = build_residual_table(
            np.concatenate([ratios, thin_r]),
            np.concatenate([tiers, np.array(["thin_tier"] * 25)]),
            min_empirical_n=MIN_EMPIRICAL_N,
        )
        self.assertEqual(set(res_df[res_df["tier"] == "gpu"]["mode"]), {"empirical"})
        self.assertEqual(set(res_df[res_df["tier"] == "thin_tier"]["mode"]), {"lognormal"})
        self.assertEqual(len(res_df[res_df["tier"] == "thin_tier"]), 1)

        draws_emp = sample_from_residual_table(res_df, "gpu", 500, np.random.default_rng(1))
        draws_ln = sample_from_residual_table(res_df, "thin_tier", 500, np.random.default_rng(1))
        self.assertAlmostEqual(float(np.median(draws_emp)), 1.0, delta=0.03)
        self.assertGreater(float(np.min(draws_ln)), 0.0)


class TestWorkOffsets(unittest.TestCase):
    """D167: per-(path, tier) offset with layout / view / 1.0 fallback + within-path residual."""

    P1 = "/offload/show/f1.json/60/70/1280/720/race/landscape/4/race|race/driver|Sam"
    P2 = "/offload/show/f1.json/80/90/1280/720/race/landscape/4/race|race/driver|Sam"  # same layout as P1
    P3 = "/offload/show/x.json/0/10/1280/720/race/portrait/1/race|race"  # same view only

    def test_prefetch_runs_flagged(self):
        root = Path("/x/stat")
        d = root / "sitefix" / "seed2037" / "run_a1.2_c1"
        for name, want in (("mct_SlfuAlfuP_1.csv", True), ("mct_SlfuAlfuCP_2.csv", True), ("mct_P_1.csv", True),
                           ("mct_AlfuC_1.csv", False), ("mct_PSC11_1.csv", False), ("mct_PSC0.5-0.5_1.csv", False),
                           ("mct_none_1.csv", False), ("mct_const_flat_SlfuAlfu_1.csv", False)):
            self.assertEqual(classify_run(d / name, root).is_prefetch, want, name)

    def test_all_data_makes_holdout_train(self):
        import data as data_mod
        root = Path("/x/stat")
        f = root / "sitefix" / "seed2042" / "run_a1.2_c1" / "mct_none_1.csv"
        self.assertEqual(classify_run(f, root).split, "holdout")
        saved = data_mod.HOLDOUT_MARKERS
        try:
            data_mod.set_all_data()
            self.assertEqual(classify_run(f, root).split, "train")
        finally:
            data_mod.HOLDOUT_MARKERS = saved

    def test_rs_only_workers_are_rs(self):
        w = pd.Series(["10.10.0.2:7010", "obm-offload-rs1:7010", "obm-offload-om2:7020"])
        self.assertEqual(list(machine_of_worker(w)), ["rs", "rs", "om"])

    def test_path_parts(self):
        self.assertEqual(path_layout(self.P1), "1280/720/race/landscape/4/race|race/driver|Sam")
        self.assertEqual(path_layout(self.P1), path_layout(self.P2))
        self.assertEqual(path_view(self.P3), "race")

    def _fit(self):
        rng = np.random.default_rng(7)
        paths, tiers, r = [], [], []
        # gpu: P1 offset 1.3, P3 offset 0.8, within noise sd 0.05; thin tier cpudec_gpu (lognormal, no offsets)
        for p, off in ((self.P1, 1.3), (self.P3, 0.8)):
            for _ in range(300):
                paths.append(p)
                tiers.append("gpu")
                r.append(off * np.exp(rng.normal(0.0, 0.05)))
        for _ in range(20):
            paths.append(self.P1)
            tiers.append("cpudec_gpu")
            r.append(np.exp(rng.normal(0.1, 0.2)))
        return build_work_residual(np.array(r), np.array(paths, dtype=object), np.array(tiers, dtype=object), min_empirical_n=200)

    def test_offset_lookup_chain(self):
        wr = self._fit()
        self.assertAlmostEqual(wr.factor(self.P1, "gpu"), 1.3, delta=0.02)
        self.assertAlmostEqual(wr.factor(self.P2, "gpu"), wr.factor(self.P1, "gpu"))  # layout fallback
        p4 = "/offload/show/y.json/0/10/640/360/race/x/1/a"  # view 'race' only: mean of both paths
        self.assertAlmostEqual(wr.factor(p4, "gpu"), float(np.exp((np.log(1.3) + np.log(0.8)) / 2)), delta=0.02)
        self.assertEqual(wr.factor("/offload/show/y.json/0/10/640/360/track/x/1/a", "gpu"), 1.0)
        self.assertEqual(wr.factor(self.P1, "llvm"), 1.0)
        self.assertEqual(wr.factor(self.P1, "cpudec_gpu"), 1.0)  # thin tier: no offsets

    def test_within_is_what_is_left(self):
        wr = self._fit()
        g = wr.within[wr.within["tier"] == "gpu"]
        self.assertEqual(set(g["mode"]), {"empirical"})
        self.assertAlmostEqual(float(np.interp(0.5, g["q"], g["ratio"])), 1.0, delta=0.01)
        self.assertAlmostEqual(float(g["sigma_log"].iloc[0]), 0.05, delta=0.006)
        thin = wr.within[wr.within["tier"] == "cpudec_gpu"]
        self.assertEqual(list(thin["mode"]), ["lognormal"])
        self.assertAlmostEqual(float(thin["mu_log"].iloc[0]), 0.1, delta=0.1)

    def test_export_round_trip(self):
        wr = self._fit()
        wm = fit_work_model.__globals__["WorkModelResult"](
            cost_model=fit_work_model.__globals__["CostModel"](coef={}, machine_factor={"om": 1.0}),
            factors={}, beta=0.1, coloc={("om", "gpu"): (0.2, 9, "fit")}, train_log_rmse=0.0, ref_machine="om", weight_mode="irls",
            b_gpu={"om": 0.12}, heat_g={"om": 0.0, "rs": 0.2},
        )
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "residual.csv").write_text("stale")
            export_work_models(Path(td), wm, wr)
            self.assertFalse((Path(td) / "residual.csv").exists())
            wm2, wr2 = load_exported_work_model(Path(td))
        self.assertAlmostEqual(wm2.coloc[("om", "gpu")][0], 0.2)
        self.assertAlmostEqual(wm2.heat_g["rs"], 0.2)
        self.assertAlmostEqual(wm2.b_gpu["om"], 0.12)
        for p in (self.P1, self.P2, self.P3):
            self.assertAlmostEqual(wr2.factor(p, "gpu"), wr.factor(p, "gpu"), places=5)


class TestNetworkModelRecovery(unittest.TestCase):
    def test_parse_asset_site_log_and_psc_filter(self):
        sample_log = "\n".join(
            [
                "request '/offload/show/f1.json/0/10/1280/720/race/landscape/4/race%7Crace' arrived",
                "[12:00:01.000]\t[ASSET] added 1200 B | /shows/f1.json",
                "[12:00:01.066]\t[ASSET] hit 800 B | /assets/f1/icon.png",
                "[12:00:01.200]\t[ASSET] added 2500000 B | /assets/f1/race_0_10.h264",
                "request done took 500ms (queue: 0ms, asset: 200ms, work: 300ms)",
                "request '/offload/show/f1.json/0/10/1280/720/race/landscape/2+4/race%7Crace' arrived",
                "[12:00:02.000]\t[ASSET] hit 1200 B | /shows/f1.json",
                "request done took 100ms (queue: 0ms, asset: 10ms, work: 90ms)",
            ]
        )
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "mct_SlfuAlfu_1_site_om1.log"
            p.write_text(sample_log)
            parsed = parse_asset_site_log(p)
            self.assertEqual(len(parsed), 1)  # PSC 2+4 skipped
            path, items = next(iter(parsed.items()))
            self.assertEqual(path, "/offload/show/f1.json/0/10/1280/720/race/landscape/4/race|race")
            self.assertEqual(len(items), 3)
            self.assertEqual(items[2], (2500000, "/assets/f1/race_0_10.h264"))

    def test_parse_asset_requests_and_next_segment(self):
        log = "\n".join(
            [
                "request '/offload/show/f1.json/10/20/1280/720/race/landscape/4/race%7Crace' arrived",
                "[12:00:01.000]\t[ASSET] added 1200 B | /shows/f1.json",
                "[12:00:01.066]\t[ASSET] added 800 B | /assets/icon.png",
                "[12:00:01.070]\t[ASSET] hit 800 B | /assets/icon.png",
                "[12:00:01.200]\t[ASSET] added 2500000 B | /assets/f1_seg_10_20.h264",
                "request done took 500ms (queue: 0ms, asset: 200ms, work: 300ms)",
                "[12:00:01.400]\t[ASSET] added 2600000 B | /assets/f1_seg_20_30.h264",
            ]
        )
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "mct_Alfu_1_site_om1.log"
            p.write_text(log)
            reqs = parse_asset_requests(p)
        self.assertEqual(len(reqs), 1)
        items = reqs[0]["items"]
        self.assertEqual([i[0] for i in items], ["added", "added", "hit", "added", "added"])
        self.assertEqual(items[1][3] - items[0][3], 66)
        self.assertEqual([i[4] for i in items], [False, False, False, False, True])  # last one after 'took'
        self.assertEqual(reqs[0]["asset_ms"], 200)
        path = reqs[0]["path"]
        self.assertFalse(is_next_segment(path, "/assets/f1_seg_10_20.h264"))
        self.assertTrue(is_next_segment(path, "/assets/f1_seg_20_30.h264"))
        self.assertFalse(is_next_segment(path, "/shows/f1.json"))

    def test_catalog_drops_files_of_the_previous_request(self):
        """An async add of the PREVIOUS request logged after this 'arrived' line must not join this path's list."""
        from network_model import build_asset_catalog
        pa = "/offload/show/a.json/10/20/1280/720/race/landscape/1/race%7Crace"
        req = lambda extra: "\n".join(
            [f"request '{pa}' arrived", "[12:00:01.000]\t[ASSET] added 1200 B | /shows/a.json"] + extra
            + ["[12:00:01.300]\t[ASSET] added 2500000 B | /assets/a_seg_10_20.h264", "request done took 300ms (queue: 0ms, asset: 300ms, work: 1ms)"])
        log = "\n".join([req(["[12:00:01.100]\t[ASSET] added 9000000 B | /assets/other_seg_80_90.h264"]), req([]), req([])])
        with tempfile.TemporaryDirectory() as td:
            d = Path(td) / "stat" / "sitefix" / "seed2037" / "run_a1.2_c1"
            d.mkdir(parents=True)
            (d / "mct_Alfu_1_site_om1.log").write_text(log)
            (d / "mct_Alfu_1.csv").write_text("status,size_bytes,path\n200,100,/x\n")
            cat, files, reqs = build_asset_catalog(Path(td) / "stat")
        self.assertEqual(sorted(r for _, r, _ in files[cat.path[0]]), ["/assets/a_seg_10_20.h264", "/shows/a.json"])
        self.assertEqual(list(reqs.n_miss), [2, 2, 2])

    def test_mechanistic_network_recovery(self):
        rng = np.random.default_rng(99)
        true = {"q0_ms": 50.0, "q1_rtt": 7.0, "e0_ms": 6.0, "r_rtt": 1.3, "v1_rtt_per_mb": 0.7, "v2_rtt2_per_mb": 0.0033}
        nocache_rtt = 10.0  # no-cache rows pay this many extra RTTs per request (cache-run requests do not)
        true_legs = 2.09
        true_a0, true_ar, true_b0, true_br = 3.0, 5.0, 4.0, 3.2

        def asset_of(nf, vmb, d):
            return true["q0_ms"] + true["q1_rtt"] * d + nf * (true["e0_ms"] + true["r_rtt"] * d) + vmb * (true["v1_rtt_per_mb"] * d + true["v2_rtt2_per_mb"] * d * d)

        rows = []
        for d in (0.0, 10.0, 30.0, 60.0, 100.0, 200.0):
            for _ in range(150):
                nf = float(rng.integers(10, 30))
                v_mb = float(rng.uniform(2.0, 20.0))
                r_mb = float(rng.uniform(1.0, 6.0))
                noise = float(np.exp(rng.normal(0.0, 0.02)))
                u = 20.0 if rng.random() > 0.3 else 170.0
                net = true_legs * d + u + float(rng.normal(0.0, 1.0))
                body = (true_a0 + true_ar * d + (true_b0 + true_br * d) * r_mb) * noise
                rows.append((d, nf, nf, 1, v_mb, r_mb, (asset_of(nf, v_mb, d) + nocache_rtt * d) * noise, net, body))
        df = pd.DataFrame(rows, columns=["d", "n_files", "n_small", "n_video", "video_MB", "resp_MB", "asset_ms", "net_ms", "client_net_ms"])
        creq = []
        for d in (30.0, 60.0, 100.0):  # cache-run requests: few misses, some video
            for _ in range(300):
                nm = float(rng.integers(0, 12)); vmb = float(rng.uniform(0.0, 8.0)) * (nm > 0)
                creq.append((d, "train", nm, 5.0, vmb, asset_of(nm, vmb, d) * float(np.exp(rng.normal(0.0, 0.02)))))
        ap = fit_asset_params(df, pd.DataFrame(creq, columns=["rtt", "split", "n_miss", "n_hit", "video_MB", "asset_ms"]))
        for k, v in true.items():
            self.assertAlmostEqual(ap[k] / v, 1.0, delta=0.08, msg=k)
        self.assertAlmostEqual(ap["nocache_rtt"], nocache_rtt, delta=1.0)

        legs = fit_legs_rtt(df)
        self.assertAlmostEqual(legs["total_rtt"], true_legs, delta=0.05)

        bp = fit_body_params(df)
        self.assertAlmostEqual(bp["a_rtt"], true_ar, delta=0.3)
        self.assertAlmostEqual(bp["b_rtt_per_mb"], true_br, delta=0.2)

        ut = build_u_table(df, legs["total_rtt"])
        self.assertEqual(sorted(ut["rtt_ms"].unique()), [0.0, 10.0, 30.0, 60.0, 100.0, 200.0])
        # Each RTT's U quantiles must be non-negative and non-decreasing
        for d, grp in ut.groupby("rtt_ms"):
            vals = grp.sort_values("q")["u_ms"].values
            self.assertGreaterEqual(vals[0], 0.0)
            self.assertTrue(np.all(np.diff(vals) >= -1e-9))


class TestShowAssets(unittest.TestCase):
    """Ticket 05: asset lists of never-logged paths resolved from the show spec (show_assets.py rules)."""

    def _tree(self, d: Path) -> ShowAssets:
        def w(rel, data):
            (d / rel).parent.mkdir(parents=True, exist_ok=True)
            (d / rel).write_bytes(data if isinstance(data, bytes) else json.dumps(data).encode())

        seg = lambda base, ext: {"entities": [{"seg_base": base, "seg_ext": ext}]}
        w("shows/s.json", {"variants": [
            {"name": "v", "style": "land", "icon": "assets/s/ic_v.png", "layers": [
                {"name": "main", "type": "source", "options": [{"type": "video", "name": "m", "spec": "assets/s/m.json", "default": True}]},
                {"name": "pip", "type": "source", "optionSelect": {"icon": "assets/s/sel.png"}, "options": [
                    {"type": "none", "name": "Off"}, {"type": "video", "name": "P", "spec": "assets/s/p.json", "default": True}]},
                {"name": "map", "type": "source", "options": [
                    {"type": "anim_img", "name": "a", "spec": "assets/s/a.json", "default": True},
                    {"type": "anim_img", "name": "b", "spec": "assets/s/b.json"}]}],
             "timelines": [{"spec": "assets/s/tl.json", "icon": "assets/s/tl.png"}]},
            {"name": "w", "style": "land", "icon": "assets/s/ic_w.png", "layers": []}]})
        for n, ext in [("m", "h264"), ("p", "h264"), ("a", "af"), ("b", "af")]:
            w(f"assets/s/{n}.json", seg(f"assets/s/{n}_seg", ext))
            for a in (0, 10):
                body = f"assets/s/img_{n}{a}.png".encode() if ext == "af" else b"x" * 200_000
                w(f"assets/s/{n}_seg_{a}_{a + 10}.{ext}", body)
        for f in ["ic_v.png", "ic_w.png", "sel.png", "tl.json", "tl.png"] + [f"img_{n}{a}.png" for n in "ab" for a in (0, 10)]:
            w(f"assets/s/{f}", b"i")
        return ShowAssets([d], {"s.json": 20})

    def test_resolve_rules(self):
        with tempfile.TemporaryDirectory() as t:
            sa = self._tree(Path(t))
            own, nxt = sa.resolve("/offload/show/s.json/0/10/1/1/v/land/3/main|m/pip|Off/map|b")
            self.assertEqual(own, {
                "/shows/s.json", "/assets/s/ic_v.png", "/assets/s/ic_w.png", "/assets/s/sel.png",  # R0
                "/assets/s/m.json", "/assets/s/p.json", "/assets/s/a.json", "/assets/s/b.json",  # R1: every spec
                "/assets/s/m_seg_0_10.h264", "/assets/s/b_seg_0_10.af",  # chosen segments (pip Off: none)
                "/assets/s/a_seg_0_10.af",  # R3: map = real alternatives -> default 'a' too
                "/assets/s/img_b0.png", "/assets/s/img_a0.png",  # R2
                "/assets/s/img_b10.png",  # R4: next segment's .af images
                "/assets/s/tl.json", "/assets/s/tl.png"})  # R5
            self.assertEqual(nxt, {"/assets/s/m_seg_10_20.h264", "/assets/s/b_seg_10_20.af"})
            own2, nxt2 = sa.resolve("/offload/show/s.json/10/20/1/1/v/land/3/main|m/pip|P/map|a")
            self.assertEqual(nxt2, set())  # last segment of a 20 s show: nothing prefetched
            self.assertIn("/assets/s/p_seg_10_20.h264", own2)

    def test_add_derived_paths_fallbacks(self):
        with tempfile.TemporaryDirectory() as t:
            sa = self._tree(Path(t))
            seen = "/offload/show/s.json/0/10/1/1/v/land/3/main|m/pip|P/map|a"
            obs = pd.DataFrame([{"path": seen, "n_small": 1, "n_dup": 3.0, "small_bytes": 1, "n_video": 1,
                                 "video_bytes": 1, "resp_bytes": 5000, "n_next": 0, "next_bytes": 0}])
            new_same_kind = "/offload/show/s.json/10/20/1/1/v/land/3/main|m/pip|P/map|a"
            new_kind = "/offload/show/s.json/0/10/1/1/v/land/3/main|m/pip|Off/map|b"
            df, files = add_derived_paths(obs, {seen: [(1, "/x", 0)]}, [seen, new_same_kind, new_kind], sa)
            self.assertEqual(list(df["source"]), ["observed", "derived", "derived"])
            self.assertEqual(df.loc[0, "n_small"], 1)  # observed row untouched
            d = df.set_index("path")
            self.assertEqual(d.loc[new_same_kind, "n_dup"], 3.0)  # kind median
            self.assertEqual(d.loc[new_kind, "resp_bytes"], 5000)  # layout fallback
            self.assertEqual(d.loc[new_kind, "n_video"], 1)  # m_seg 200 kB; .af / png small
            self.assertEqual(len([f for f in files[new_kind] if f[2] == 0]), d.loc[new_kind, "n_small"] + 1)

    def test_resp_rule_scales_by_seg_frac_and_ignores_driver_name(self):
        from network_model import RespRule
        base = "/offload/show/f1.json/{t0}/{t1}/1280/720/race/landscape/4/race|race/driver|{d}/track|track/drivers|{n}"
        full = base.format(t0=0, t1=10, d="Sam", n="Rossi")
        feat = pd.DataFrame({"seg_frac": [1.0, 0.4, 1.0], "n_video": [2, 2, 1]},
                            index=[full, base.format(t0=80, t1=90, d="Sam", n="Alex"), base.format(t0=0, t1=10, d="Off", n="Alex")])
        rule = RespRule({full: 4_000_000, base.format(t0=0, t1=10, d="Off", n="Smith"): 100_000}, feat)
        self.assertEqual(rule.predict(base.format(t0=80, t1=90, d="Sam", n="Alex")), 1_600_000)  # kind, x seg_frac 0.4
        self.assertEqual(rule.predict(base.format(t0=0, t1=10, d="Off", n="Alex")), 100_000)  # kind w/o driver name, not Sam's 4 MB
        self.assertEqual(rule.predict("/offload/show/f1.json/0/10/1280/720/race/landscape/4/race|race/driver|X/track|off/drivers|Y"), 2_050_000)  # layout: median of the two


class TestExportedModelArtifacts(unittest.TestCase):
    """Seam S4 contract tests on sim/model/ outputs once generated."""

    MODEL_DIR = WT_ROOT / "sim" / "model"

    def setUp(self):
        if not (self.MODEL_DIR / "work_coef.csv").exists():
            self.skipTest("sim/model/ not generated yet (run stat_predict/sim_train/train.py first)")

    def test_required_files_exist(self):
        required = [
            "work_coef.csv",
            "factor.csv",
            "offset.csv",
            "offset_layout.csv",
            "offset_view.csv",
            "residual_within.csv",
            "coloc.csv",
            "machine_busy.csv",
            "asset_paths.csv",
            "network.toml",
            "u_table.csv",
            "report.txt",
        ]
        for name in required:
            p = self.MODEL_DIR / name
            self.assertTrue(p.exists(), f"missing {p}")
            self.assertGreater(p.stat().st_size, 0, f"empty {p}")

    def test_work_coef_matches_stat_predict_schema(self):
        old_header = (STAT_PREDICT_DIR / "coef.csv").read_text().splitlines()[0]
        new_lines = (self.MODEL_DIR / "work_coef.csv").read_text().splitlines()
        self.assertEqual(new_lines[0], old_header)
        with (self.MODEL_DIR / "work_coef.csv").open() as fh:
            rows = list(csv.DictReader(fh))
        stages = {(r["stage"], r["backend"]) for r in rows}
        for req in [
            ("decode", "gpu"),
            ("decode", "cpu"),
            ("render", "gpu"),
            ("render", "llvmpipe"),
            ("render", "cpu"),
            ("encode", "gpu+cpu"),
            ("encode", "llvmpipe+cpu"),
            ("encode", "cpu+cpu"),
        ]:
            self.assertIn(req, stages)
        for r in rows:
            for k, v in r.items():
                if k in ("stage", "backend"):
                    continue
                val = float(v)
                self.assertTrue(np.isfinite(val) and val >= 0.0, f"bad {k}={v} in {r}")

    def test_factor_table(self):
        df = pd.read_csv(self.MODEL_DIR / "factor.csv")
        self.assertEqual(list(df.columns), ["machine", "stage", "backend", "factor"])
        self.assertTrue((df["factor"] > 0).all())
        om_rows = df[df["machine"] == "om"]
        self.assertTrue(np.allclose(om_rows["factor"].values, 1.0))
        rs_rows = df[df["machine"] == "rs"]
        self.assertGreaterEqual(len(rs_rows), 7)
        self.assertTrue(((rs_rows["factor"] > 0.5) & (rs_rows["factor"] < 1.1)).all())

    def test_no_pooled_residual(self):
        self.assertFalse((self.MODEL_DIR / "residual.csv").exists(), "D167: pooled residual table removed")

    def test_offset_tables(self):
        for name, key in (("offset.csv", "path"), ("offset_layout.csv", "layout"), ("offset_view.csv", "view")):
            df = pd.read_csv(self.MODEL_DIR / name)
            self.assertEqual(list(df.columns), [key, "tier", "factor", "n"])
            self.assertTrue((df["factor"] > 0).all() and (df["n"] >= 1).all())
            self.assertEqual(set(df["tier"]), {"gpu", "llvm", "cpu"})
            self.assertFalse(df.duplicated([key, "tier"]).any())

    def test_residual_table(self):
        df = pd.read_csv(self.MODEL_DIR / "residual_within.csv")
        self.assertEqual(list(df.columns), ["tier", "mode", "q", "ratio", "mu_log", "sigma_log", "n"])
        for t in ("gpu", "llvm", "cpu"):
            sub = df[df["tier"] == t]
            self.assertGreater(len(sub), 100)
            self.assertEqual(set(sub["mode"]), {"empirical"})
            ratios = sub.sort_values("q")["ratio"].values
            self.assertTrue(np.all(np.diff(ratios) >= -1e-9))
            self.assertTrue(0.85 <= float(np.median(ratios)) <= 1.15)
        # Thin cpudec tiers must use lognormal fallback
        thin = df[df["mode"] == "lognormal"]
        self.assertGreaterEqual(len(thin), 1)
        self.assertTrue((thin["sigma_log"] > 0).all())

    def test_asset_paths_schema(self):
        df = pd.read_csv(self.MODEL_DIR / "asset_paths.csv")
        self.assertEqual(
            list(df.columns),
            ["path", "n_small", "n_dup", "small_bytes", "n_video", "video_bytes", "resp_bytes", "n_next", "next_bytes", "source"],
        )
        self.assertGreaterEqual(len(df), 888)
        self.assertEqual(set(df["source"]), {"observed", "derived"})
        # ticket 05: every catalogue path the seq generator can draw has a list (observed or show-spec derived)
        kinds = [k.strip() for k in (WT_ROOT / "servers_benchmark/request_kind.txt").read_text().splitlines() if k.strip()]
        secs = pd.read_csv(WT_ROOT / "servers_benchmark/video_duration.csv").set_index("video")["duration"].to_dict()
        self.assertEqual(set(catalogue_paths(kinds, secs)) - set(df["path"]), set())
        self.assertTrue(df["path"].is_unique)
        for col in ["n_small", "small_bytes", "n_video", "video_bytes", "resp_bytes"]:
            self.assertTrue((df[col] >= 0).all(), f"negative in {col}")

        # Companion asset_files.csv must match asset_paths.csv counts and bounds
        af = pd.read_csv(self.MODEL_DIR / "asset_files.csv")
        self.assertIn(
            list(af.columns),
            (["path_idx", "resource", "bytes", "next"], ["path_idx", "resource", "bytes", "next", "phase", "track"]),
        )
        self.assertEqual(int(af["path_idx"].min()), 0)
        self.assertEqual(int(af["path_idx"].max()), len(df) - 1)
        counts = af[af["next"] == 0].groupby("path_idx").size()
        expected = (df["n_small"] + df["n_video"]).to_numpy()
        np.testing.assert_array_equal(af[af["next"] == 1].groupby("path_idx").size().reindex(range(len(df)), fill_value=0).to_numpy(), df["n_next"].to_numpy())
        np.testing.assert_array_equal(counts.reindex(range(len(df))).to_numpy(), expected)

    def test_network_toml_and_u_table(self):
        cfg = tomllib.loads((self.MODEL_DIR / "network.toml").read_text())
        for sec in ("asset", "legs", "body"):
            self.assertIn(sec, cfg)
        self.assertGreater(cfg["asset"]["e0_ms"], 0.0)
        self.assertGreater(cfg["asset"]["r_rtt"], 1.0)
        for k in ("q0_ms", "q1_rtt", "v1_rtt_per_mb", "v2_rtt2_per_mb"):
            self.assertGreaterEqual(cfg["asset"][k], 0.0)
        self.assertTrue(1.9 <= cfg["legs"]["total_rtt"] <= 2.3)
        self.assertGreater(cfg["body"]["a_rtt"], 0.0)
        self.assertGreater(cfg["body"]["b_rtt_per_mb"], 0.0)

        ut = pd.read_csv(self.MODEL_DIR / "u_table.csv")
        self.assertEqual(list(ut.columns), ["rtt_ms", "q", "u_ms", "n"])
        self.assertEqual(sorted(ut["rtt_ms"].unique()), [0.0, 10.0, 30.0, 60.0, 100.0, 200.0])
        for _, grp in ut.groupby("rtt_ms"):
            vals = grp.sort_values("q")["u_ms"].values
            self.assertGreaterEqual(vals[0], 0.0)
            self.assertTrue(np.all(np.diff(vals) >= -1e-9))

    def test_report_contains_holdout_tiers(self):
        txt = (self.MODEL_DIR / "report.txt").read_text()
        for tok in ("gpu", "llvm", "cpu", "p50", "p90", "p99", "b_cpu", "heat_g"):
            self.assertIn(tok, txt)


class TestTwoPhaseAsset(unittest.TestCase):
    """Deterministic A-1: Phase 1 serial + Phase 2 parallel track-max, TCP slow-start/AIMD, q1_rtt = 0."""

    def test_phase_and_track_assignment_with_lazy_forecast_pngs(self):
        from network_model import assign_path_file_phases

        files = [
            (3700, "/shows/forecast.json", 0),
            (2000, "/assets/forecaster/icons/ui/map_toggle.png", 0),
            (9900, "/assets/forecaster/meta/weather_osm_seg_0_10.af", 0),
            (290000, "/assets/forecaster/overlays/tuesday/rainfall/1400.png", 0),
            (291000, "/assets/forecaster/overlays/tuesday/rainfall/1500.png", 0),
            (120000, "/assets/forecaster/overlays/tuesday/cloud/1400.png", 0),
            (121000, "/assets/forecaster/overlays/tuesday/cloud/1500.png", 0),
            (700000, "/assets/forecaster/video/presenter1080p_seg_0_10.h264", 0),
            (710000, "/assets/forecaster/video/presenter1080p_seg_10_20.h264", 1),
        ]
        assigned = {res: (nx, ph, trk) for _, res, nx, ph, trk in assign_path_file_phases(files)}
        self.assertEqual(assigned["/shows/forecast.json"], (0, 1, "p1"))
        self.assertEqual(assigned["/assets/forecaster/icons/ui/map_toggle.png"], (0, 1, "p1"))
        self.assertEqual(assigned["/assets/forecaster/video/presenter1080p_seg_0_10.h264"], (0, 2, "fc_video"))
        self.assertEqual(assigned["/assets/forecaster/video/presenter1080p_seg_10_20.h264"], (1, 0, ""))
        # First image per overlay dir is Phase 2; later timestamps are Phase 3 (lazy)
        self.assertEqual(assigned["/assets/forecaster/overlays/tuesday/cloud/1400.png"][1], 2)
        self.assertEqual(assigned["/assets/forecaster/overlays/tuesday/cloud/1500.png"][1], 3)
        self.assertEqual(assigned["/assets/forecaster/overlays/tuesday/rainfall/1400.png"][1], 2)
        self.assertEqual(assigned["/assets/forecaster/overlays/tuesday/rainfall/1500.png"][1], 3)

    def test_synthetic_parameter_recovery(self):
        from network_model import fit_asset_two_phase, predict_two_phase_asset_ms

        true_p = {
            "q0_ms": 60.0,
            "e0_ms": 6.0,
            "r1_rtt": 2.2,
            "hit_ms": 4.0,
            "c1_rtt": 0.4,
            "c2_rtt2": 0.002,
            "s1_rtt": 4.0,
            "s2_rtt2": 0.015,
            "v0_ms_per_mb": 5.0,
        }
        # Two synthetic paths with different Phase-1 counts and Phase-2 parallel tracks
        asset_files = {
            "p_a": [
                (2000, "/shows/f1.json", 0),
                (2000, "/assets/f1/meta/race.json", 0),
                (8_000_000, "/assets/f1/video/race_seg_0_10.h264", 0),
                (250_000, "/assets/f1/tracks/bahrain_track.png", 0),
            ],
            "p_b": [
                (2000, "/shows/forecast.json", 0),
                (2000, "/assets/forecaster/meta/a.json", 0),
                (2000, "/assets/forecaster/meta/b.json", 0),
                (2000, "/assets/forecaster/meta/c.json", 0),
                (1_000_000, "/assets/forecaster/video/p_seg_0_10.h264", 0),
                (500_000, "/assets/forecaster/map/0.jpg", 0),
            ],
        }
        ap_df = pd.DataFrame([{"path": "p_a", "n_dup": 1.0}, {"path": "p_b", "n_dup": 0.0}])
        nc_rows, reqs_2p = [], []
        for d in (0.0, 10.0, 30.0, 60.0, 100.0, 200.0):
            for p, np1, ndup, trks in [
                ("p_a", 2, 1.0, {"f1_main_vid": [8_000_000], "f1_track_bg": [250_000]}),
                ("p_b", 4, 0.0, {"fc_video": [1_000_000], "fc_map": [500_000]}),
            ]:
                y = predict_two_phase_asset_ms(np1 + ndup, 0.0, trks, {}, d, true_p)
                nc_rows.append({"path": p, "d": d, "asset_ms": y})
            # 0-miss Alfu request (identifies q0_ms and hit_ms cleanly, independent of d!)
            for nh in (0, 5):
                y0 = predict_two_phase_asset_ms(0, nh, {}, {}, d, true_p)
                reqs_2p.append((d, "train", 0, nh, {}, {}, y0))
        fit = fit_asset_two_phase(pd.DataFrame(nc_rows), reqs_2p, asset_files, ap_df)
        self.assertAlmostEqual(fit["q0_ms"], true_p["q0_ms"], delta=1.5)
        self.assertAlmostEqual(fit["r1_rtt"], true_p["r1_rtt"], delta=0.05)
        self.assertAlmostEqual(fit["hit_ms"], true_p["hit_ms"], delta=0.5)
        # Check prediction accuracy across all synthetic points
        for r in nc_rows:
            trks = {"f1_main_vid": [8_000_000], "f1_track_bg": [250_000]} if r["path"] == "p_a" else {"fc_video": [1_000_000], "fc_map": [500_000]}
            np1, ndup = (2, 1.0) if r["path"] == "p_a" else (4, 0.0)
            yhat = predict_two_phase_asset_ms(np1 + ndup, 0.0, trks, {}, r["d"], fit)
            self.assertAlmostEqual(yhat, r["asset_ms"], delta=max(2.0, 0.01 * r["asset_ms"]))


if __name__ == "__main__":
    unittest.main()
