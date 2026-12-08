#!/usr/bin/env python3
"""Known-answer unit tests and Seam S4 export contract tests for stat_predict/sim_train/psc_offset.py.

Run:
    python3 -m unittest discover -s stat_predict/sim_train -p 'test_*.py' -v
"""

import sys
import tempfile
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

from model import CostModel  # noqa: E402
from psc_offset import (  # noqa: E402
    MIN_CELL_N,
    STANDARD_TIERS,
    PscLogEvent,
    discover_psc_runs,
    fit_psc_offsets,
    match_psc_events_to_csv,
    parse_psc_main_log_lines,
    predict_psc_uncoloc,
    run_psc_offset_fit,
    with_count,
)
from work_model import WorkModelResult, WorkResidual, export_work_models  # noqa: E402


FULL_PATH = "/offload/show/forecast.json/0/10/1280/720/core/landscape/4/map|map_colour/weather|Weather Icons/presenter|hearing/presenter_chroma|chroma/time|time"
FULL_PATH_ENC = "/offload/show/forecast.json/0/10/1280/720/core/landscape/4/map%7Cmap_colour/weather%7CWeather%20Icons/presenter%7Chearing/presenter_chroma%7Cchroma/time%7Ctime"
OTHER_PATH = "/offload/show/f1.json/0/10/1280/720/race/landscape/4/race|race/driver|Sam/track|off/drivers|Sam"
OTHER_PATH_ENC = "/offload/show/f1.json/0/10/1280/720/race/landscape/4/race%7Crace/driver%7CSam/track%7Coff/drivers%7CSam"


class TestPscLogParser(unittest.TestCase):
    def test_parse_create_rebuild_offload_and_skip_plain_and_cache(self):
        lines = [
            "Offload site: obm-offload-om1:7010 (id=om1_ip=obm-offload-om1_port=7010_decoding=gpu_composition=gpu_encoding=cpu_cpu=4_memory=2_delay_ms=30_jitter_ms=3)",
            f"[00:00:10.000]\t[PSC] plain | not popular | {FULL_PATH_ENC}",
            "mct done   site=om1 cost=8.0 work=7.0 t_work=6.71 t_net=3.00 ratio=0.96 f=1.000 n=1.500 makespan=0.0",
            f"[00:00:17.100]\t[OFFLOAD] -> id=om1_ip=obm-offload-om1_port=7010_decoding=gpu_composition=gpu_encoding=cpu_cpu=4_memory=2_delay_ms=30_jitter_ms=3 | 9800ms | {FULL_PATH_ENC}",
            f"[00:00:18.000]\t[OFFLOAD] -> cache | 3ms | {FULL_PATH_ENC}",
            "mct done   site=rs1 cost=12.3 work=10.3 t_work=8.03 t_net=3.08 ratio=0.78 f=0.809 n=3.877 makespan=0.0",
            f"[00:00:30.761]\t[PSC] create k=3 | full 8.42 s rebuild 2.53 s save 5.89 s | id=rs1_ip=10.10.0.2_port=7010_decoding=gpu_composition=gpu_encoding=cpu_cpu=4_memory=2_delay_ms=60_jitter_ms=6 | sub 805735 B | {FULL_PATH_ENC}",
            f"[00:00:30.762]\t[OFFLOAD] -> id=rs1_ip=10.10.0.2_port=7010_decoding=gpu_composition=gpu_encoding=cpu_cpu=4_memory=2_delay_ms=60_jitter_ms=6 | 11128ms | {FULL_PATH_ENC}",
            "[00:00:30.763]\t[PSC] stored 805735 B (used 805735 B) | forecast.json/1280/720/core/landscape/3/map|map_colour|0",
            "mct done   site=om2 cost=5.0 work=3.1 t_work=3.28 t_net=1.50 ratio=1.06 f=1.000 n=1.500 makespan=0.0",
            f"[00:00:45.100]\t[PSC] rebuild k=3 | full 8.42 s rebuild 2.53 s save 5.89 s | id=om2_ip=obm-offload-om2_port=7020_decoding=gpu_composition=llvmpipe_encoding=cpu_cpu=8_memory=2_delay_ms=30_jitter_ms=3 | {FULL_PATH_ENC}",
            f"[00:00:45.102]\t[OFFLOAD] -> id=om2_ip=obm-offload-om2_port=7020_decoding=gpu_composition=llvmpipe_encoding=cpu_cpu=8_memory=2_delay_ms=30_jitter_ms=3 | 5200ms | {FULL_PATH_ENC}",
            f"[00:00:50.000]\t[PSC] create failed | id=om1_ip=obm-offload-om1_port=7010_decoding=gpu_composition=gpu_encoding=cpu | timeout | {OTHER_PATH_ENC}",
            f"[00:00:51.000]\t[PSC] rebuild failed | id=om1_ip=obm-offload-om1_port=7010_decoding=gpu_composition=gpu_encoding=cpu | status not 200 | {OTHER_PATH_ENC}",
        ]
        parsed = parse_psc_main_log_lines(lines)
        self.assertEqual(parsed.n_create, 1)
        self.assertEqual(parsed.n_rebuild, 1)
        self.assertEqual(parsed.n_create_failed, 1)
        self.assertEqual(parsed.n_rebuild_failed, 1)
        self.assertEqual(parsed.n_leftover_psc, 0)
        # 3 site offloads (cache hit ignored): plain, pair, rebuild
        self.assertEqual(len(parsed.offloads), 3)
        self.assertIsNone(parsed.offloads[0].psc)
        self.assertEqual(parsed.offloads[0].worker, "obm-offload-om1:7010")
        self.assertEqual(parsed.offloads[0].path, FULL_PATH)
        self.assertEqual(parsed.offloads[0].total_ms, 9800)

        ev_pair = parsed.offloads[1].psc
        self.assertIsNotNone(ev_pair)
        self.assertEqual(ev_pair.kind, "pair")
        self.assertEqual(ev_pair.k, 3)
        self.assertEqual(ev_pair.worker, "10.10.0.2:7010")
        self.assertEqual(ev_pair.path, FULL_PATH)
        self.assertEqual(ev_pair.sub_bytes, 805735)
        self.assertAlmostEqual(ev_pair.t_work_hint_s, 8.03)
        self.assertEqual(parsed.offloads[1].total_ms, 11128)

        ev_reb = parsed.offloads[2].psc
        self.assertIsNotNone(ev_reb)
        self.assertEqual(ev_reb.kind, "rebuild")
        self.assertEqual(ev_reb.k, 3)
        self.assertEqual(ev_reb.worker, "obm-offload-om2:7020")
        self.assertEqual(ev_reb.path, FULL_PATH)
        self.assertAlmostEqual(ev_reb.t_work_hint_s, 3.28)
        self.assertEqual(parsed.offloads[2].total_ms, 5200)


class TestPscMatching(unittest.TestCase):
    def test_distinguishes_plain_then_create_then_rebuild_same_path_and_site(self):
        """A path rendered plain first, then created (pair), then rebuilt on the SAME worker
        must match the exact CSV rows (not shift onto the earlier plain row)."""
        lines = [
            # 1. plain render on rs1 (work 6714, total 9900)
            "mct done   site=rs1 cost=8.0 work=7.0 t_work=6.71 t_net=3.19 ratio=0.96 f=0.8 n=3.0 makespan=0.0",
            f"[00:01:00.000]\t[OFFLOAD] -> id=rs1_ip=10.10.0.2_port=7010_decoding=gpu_composition=gpu_encoding=cpu | 9900ms | {FULL_PATH_ENC}",
            # 2. pair create on rs1 (work 8034, total 11128)
            "mct done   site=rs1 cost=12.0 work=10.0 t_work=8.03 t_net=3.09 ratio=0.80 f=0.8 n=3.0 makespan=0.0",
            f"[00:02:00.000]\t[PSC] create k=3 | full 8.42 s rebuild 2.53 s save 5.89 s | id=rs1_ip=10.10.0.2_port=7010_decoding=gpu_composition=gpu_encoding=cpu | sub 805735 B | {FULL_PATH_ENC}",
            f"[00:02:00.001]\t[OFFLOAD] -> id=rs1_ip=10.10.0.2_port=7010_decoding=gpu_composition=gpu_encoding=cpu | 11128ms | {FULL_PATH_ENC}",
            # 3. rebuild on rs1 (work 2176, total 3600)
            "mct done   site=rs1 cost=4.0 work=2.5 t_work=2.18 t_net=1.42 ratio=0.87 f=0.8 n=3.0 makespan=0.0",
            f"[00:03:00.000]\t[PSC] rebuild k=3 | full 8.42 s rebuild 2.53 s save 5.89 s | id=rs1_ip=10.10.0.2_port=7010_decoding=gpu_composition=gpu_encoding=cpu | {FULL_PATH_ENC}",
            f"[00:03:00.001]\t[OFFLOAD] -> id=rs1_ip=10.10.0.2_port=7010_decoding=gpu_composition=gpu_encoding=cpu | 3600ms | {FULL_PATH_ENC}",
        ]
        # CSV has a cache hit row interspersed + the 3 site renders (same worker & path!)
        df = pd.DataFrame(
            [
                {"req_idx": 0, "status": 200, "worker": "10.10.0.2:7010", "send_epoch_ms": 1000, "latency_ms": 10000, "wait_ms": 0, "net_ms": 140, "queue_ms": 6, "asset_ms": 3040, "work_ms": 6714, "path": FULL_PATH},
                {"req_idx": 1, "status": 200, "worker": "cache", "send_epoch_ms": 20000, "latency_ms": 4, "wait_ms": 0, "net_ms": 0, "queue_ms": 0, "asset_ms": 0, "work_ms": 0, "path": FULL_PATH},
                {"req_idx": 2, "status": 200, "worker": "10.10.0.2:7010", "send_epoch_ms": 60000, "latency_ms": 11500, "wait_ms": 0, "net_ms": 154, "queue_ms": 9, "asset_ms": 2931, "work_ms": 8034, "path": FULL_PATH},
                {"req_idx": 3, "status": 200, "worker": "10.10.0.2:7010", "send_epoch_ms": 120000, "latency_ms": 3900, "wait_ms": 0, "net_ms": 140, "queue_ms": 4, "asset_ms": 1280, "work_ms": 2176, "path": FULL_PATH},
            ]
        )
        site_df = df[(df["status"] == 200) & (df["worker"].str.contains(":70"))].reset_index(drop=True)
        parsed = parse_psc_main_log_lines(lines)
        matched, stats = match_psc_events_to_csv(parsed, site_df)

        self.assertEqual(stats.total_events, 2)
        self.assertEqual(stats.matched_events, 2)
        self.assertEqual(stats.exact_total_ms, 2)
        self.assertEqual(stats.exact_work_hint, 2)
        self.assertEqual([(m.event.kind, int(site_df.loc[m.row_idx, "work_ms"])) for m in matched], [
            ("pair", 8034),
            ("rebuild", 2176),
        ])

    def test_matches_out_of_arrival_order_completion_and_total_ms_tiebreak(self):
        """Two concurrent requests on the same worker+path finishing in swapped order
        are disambiguated by completion time / exact total_ms."""
        lines = [
            f"[00:00:10.000]\t[PSC] create k=3 | full 8 s rebuild 2 s save 6 s | id=om1_ip=obm-offload-om1_port=7010_decoding=gpu_composition=gpu_encoding=cpu | sub 500 B | {FULL_PATH_ENC}",
            f"[00:00:10.001]\t[OFFLOAD] -> id=om1_ip=obm-offload-om1_port=7010_decoding=gpu_composition=gpu_encoding=cpu | 5000ms | {FULL_PATH_ENC}",
            f"[00:00:10.005]\t[PSC] rebuild k=3 | full 8 s rebuild 2 s save 6 s | id=om1_ip=obm-offload-om1_port=7010_decoding=gpu_composition=gpu_encoding=cpu | {FULL_PATH_ENC}",
            f"[00:00:10.006]\t[OFFLOAD] -> id=om1_ip=obm-offload-om1_port=7010_decoding=gpu_composition=gpu_encoding=cpu | 3000ms | {FULL_PATH_ENC}",
        ]
        # Row 0 arrived first but finished LATER (total_ms 3000); Row 1 finished earlier (total_ms 5000)
        site_df = pd.DataFrame(
            [
                {"req_idx": 0, "status": 200, "worker": "obm-offload-om1:7010", "send_epoch_ms": 5000, "latency_ms": 5020, "wait_ms": 0, "net_ms": 100, "queue_ms": 0, "asset_ms": 900, "work_ms": 2000, "path": FULL_PATH},
                {"req_idx": 1, "status": 200, "worker": "obm-offload-om1:7010", "send_epoch_ms": 5010, "latency_ms": 5000, "wait_ms": 0, "net_ms": 100, "queue_ms": 0, "asset_ms": 900, "work_ms": 4000, "path": FULL_PATH},
            ]
        )
        parsed = parse_psc_main_log_lines(lines)
        matched, stats = match_psc_events_to_csv(parsed, site_df)
        self.assertEqual(stats.matched_events, 2)
        self.assertEqual(stats.exact_total_ms, 2)
        self.assertEqual([(m.event.kind, int(site_df.loc[m.row_idx, "work_ms"])) for m in matched], [
            ("pair", 4000),
            ("rebuild", 2000),
        ])


class TestPscPredictionAndOffsetFit(unittest.TestCase):
    def _dummy_model(self) -> tuple[WorkModelResult, dict[str, np.ndarray], dict[str, int]]:
        feat_cols = [
            "n_video", "dec_mpix", "dec_mbps",
            "n_layers", "disp_frac", "anim_frac", "scaled_frac", "chroma_frac", "alpha_frac", "n_reframe",
            "video_frac", "n_anim", "out_mpix", "seg_frac",
        ]
        col_idx = {c: i for i, c in enumerate(feat_cols)}
        coef = {
            "decode|gpu": {"a": 0.1, "n_video": 0.5, "dec_mpix": 0.0, "dec_mbps": 0.0},
            "render|gpu": {"a": 0.2, "n_layers": 0.0, "disp_frac": 0.0, "anim_frac": 0.0, "scaled_frac": 0.0, "chroma_frac": 3.0, "alpha_frac": 0.0, "n_reframe": 0.0},
            "encode|gpu+cpu": {"a": 1.5, "video_frac": 0.5, "anim_frac": 0.0},
        }
        factors = {
            ("om", "decode", "gpu"): 1.0,
            ("om", "render", "gpu"): 1.0,
            ("om", "encode", "gpu+cpu"): 1.0,
            ("rs", "decode", "gpu"): 0.8,
            ("rs", "render", "gpu"): 0.9,
            ("rs", "encode", "gpu+cpu"): 0.7,
        }
        wm = WorkModelResult(
            cost_model=CostModel(coef=coef, machine_factor={"om": 1.0, "rs": 0.8}),
            factors=factors,
            beta=0.5,
            coloc={("om", "gpu"): (0.5, 100, "fit"), ("rs", "gpu"): (0.5, 100, "fit")},
            train_log_rmse=0.0,
            ref_machine="om",
            weight_mode="irls",
            b_gpu={"om": 0.0, "rs": 0.0},
            heat_g={"om": 0.0, "rs": 0.0},
        )
        def vec(**kw):
            v = np.zeros(len(feat_cols), dtype=np.float64)
            for k, val in kw.items():
                v[col_idx[k]] = val
            return v
        full = "/offload/show/x.json/0/10/1280/720/v/landscape/4/a|1/b|2"
        sub = with_count(full, "3")
        reb = with_count(full, "3+4")
        feat_map = {
            full: vec(n_video=2, chroma_frac=1.0, video_frac=1.0, seg_frac=0.5),
            sub: vec(n_video=1, chroma_frac=0.0, video_frac=0.5, seg_frac=0.5),
            reb: vec(n_video=1, chroma_frac=0.0, video_frac=1.0, seg_frac=0.5),
        }
        return wm, feat_map, col_idx

    def test_predict_psc_uncoloc_pair_and_rebuild_exact(self):
        wm, feat_map, col_idx = self._dummy_model()
        full = "/offload/show/x.json/0/10/1280/720/v/landscape/4/a|1/b|2"
        # om pair: full=(dec 1.1 + ren 3.2 + enc 2.0) + sub_enc 1.75 = 8.05, * seg_frac 0.5 = 4.025
        p_om = predict_psc_uncoloc(wm, "pair", 3, full, "om", "gpu", "gpu", "cpu", feat_map, col_idx)
        self.assertAlmostEqual(p_om, 4.025, places=9)
        # rs pair: (1.1*0.8 + 3.2*0.9 + 2.0*0.7 + 1.75*0.7) * 0.5 = (0.88 + 2.88 + 1.40 + 1.225) * 0.5 = 3.1925
        p_rs = predict_psc_uncoloc(wm, "pair", 3, full, "rs", "gpu", "gpu", "cpu", feat_map, col_idx)
        self.assertAlmostEqual(p_rs, 3.1925, places=9)
        # om rebuild 3+4: (dec 0.6 + ren 0.2 + enc 2.0) * 0.5 = 1.4
        r_om = predict_psc_uncoloc(wm, "rebuild", 3, full, "om", "gpu", "gpu", "cpu", feat_map, col_idx)
        self.assertAlmostEqual(r_om, 1.4, places=9)
        # rs rebuild 3+4: (0.6*0.8 + 0.2*0.9 + 2.0*0.7) * 0.5 = (0.48 + 0.18 + 1.40) * 0.5 = 1.03
        r_rs = predict_psc_uncoloc(wm, "rebuild", 3, full, "rs", "gpu", "gpu", "cpu", feat_map, col_idx)
        self.assertAlmostEqual(r_rs, 1.03, places=9)

    def test_fit_psc_offsets_recovers_medians_and_pools_thin_cells(self):
        rng = np.random.default_rng(42)
        rows = []
        # Thick cells (n >= 30): pair gpu=1.40, pair llvm=1.15; rebuild gpu=1.80, rebuild llvm=1.20
        # Thin cells (n < 30): pair cpu n=0 (absent), rebuild cpu n=5 (pooled to rebuild median!)
        for _ in range(80):
            rows.append({"kind": "pair", "tier": "gpu", "ratio": 1.40 * np.exp(rng.normal(0.0, 0.02))})
        for _ in range(40):
            rows.append({"kind": "pair", "tier": "llvm", "ratio": 1.15 * np.exp(rng.normal(0.0, 0.02))})
        for _ in range(100):
            rows.append({"kind": "rebuild", "tier": "gpu", "ratio": 1.80 * np.exp(rng.normal(0.0, 0.02))})
        for _ in range(40):
            rows.append({"kind": "rebuild", "tier": "llvm", "ratio": 1.20 * np.exp(rng.normal(0.0, 0.02))})
        for _ in range(5):
            rows.append({"kind": "rebuild", "tier": "cpu", "ratio": 0.50})
        obs = pd.DataFrame(rows)
        out = fit_psc_offsets(obs, min_cell_n=30)

        self.assertEqual(list(out.columns), ["kind", "tier", "show", "factor", "n", "source"])
        self.assertEqual(set(out["show"]), {""})  # no show column in obs -> no show rows
        idx = out.set_index(["kind", "tier"])
        # Thick cells fit directly
        self.assertEqual(idx.loc[("pair", "gpu"), "source"], "fit")
        self.assertEqual(int(idx.loc[("pair", "gpu"), "n"]), 80)
        self.assertAlmostEqual(float(idx.loc[("pair", "gpu"), "factor"]), 1.40, delta=0.02)
        self.assertEqual(idx.loc[("pair", "llvm"), "source"], "fit")
        self.assertAlmostEqual(float(idx.loc[("pair", "llvm"), "factor"]), 1.15, delta=0.02)
        self.assertEqual(idx.loc[("rebuild", "gpu"), "source"], "fit")
        self.assertAlmostEqual(float(idx.loc[("rebuild", "gpu"), "factor"]), 1.80, delta=0.02)
        self.assertEqual(idx.loc[("rebuild", "llvm"), "source"], "fit")
        self.assertAlmostEqual(float(idx.loc[("rebuild", "llvm"), "factor"]), 1.20, delta=0.02)
        # Thin & missing cells fall back to kind-pooled median
        pair_pooled = float(obs[obs["kind"] == "pair"]["ratio"].median())
        reb_pooled = float(obs[obs["kind"] == "rebuild"]["ratio"].median())
        self.assertEqual(idx.loc[("pair", "cpu"), "source"], "pooled")
        self.assertEqual(int(idx.loc[("pair", "cpu"), "n"]), 0)
        self.assertAlmostEqual(float(idx.loc[("pair", "cpu"), "factor"]), pair_pooled, places=9)
        self.assertEqual(idx.loc[("rebuild", "cpu"), "source"], "pooled")
        self.assertEqual(int(idx.loc[("rebuild", "cpu"), "n"]), 5)
        self.assertAlmostEqual(float(idx.loc[("rebuild", "cpu"), "factor"]), reb_pooled, places=9)

    def test_fit_psc_offsets_adds_show_rows_with_enough_jobs(self):
        rows = [{"kind": "rebuild", "tier": "gpu", "show": "forecast.json", "ratio": 0.8}] * 12
        rows += [{"kind": "rebuild", "tier": "gpu", "show": "forest720.json", "ratio": 0.92}] * 30
        rows += [{"kind": "rebuild", "tier": "gpu", "show": "spiders.json", "ratio": 2.0}] * 3
        out = fit_psc_offsets(pd.DataFrame(rows), min_cell_n=30, min_show_n=10)
        idx = out.set_index(["kind", "tier", "show"])
        self.assertAlmostEqual(float(idx.loc[("rebuild", "gpu", "forecast.json"), "factor"]), 0.8)
        self.assertEqual(idx.loc[("rebuild", "gpu", "forest720.json"), "source"], "show")
        self.assertNotIn(("rebuild", "gpu", "spiders.json"), idx.index)  # n 3 < 10
        self.assertEqual(idx.loc[("rebuild", "gpu", ""), "source"], "fit")  # 45 jobs pooled per (kind, tier)

    def test_discover_psc_runs_filters_strictly(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            keep = [
                "sitefix/seed2037/run_a1.2_c1/mct_PSC11_1.csv",
                "sitefix/seed2037/run_a1.2_c1/mct_SlfuAlfuPSC11_1.csv",
                "sitefix/seed2037/run_a1.2_c1/mct_SlfuAlfuPSC11_2.csv",
                "sitefix/seed2042/run_a0.5_c2/mct_AlfuPSC11_1.csv",
                "long3600/seed2037/run_a1.2_c1/mct_SlfuAlfuPSC11_1.csv",
            ]
            drop = [
                "sitefix/seed2037/run_a1.2_c1/mct_PSC0.5-0.5_1.csv",
                "sitefix/seed2037/run_a0.5_c1/mct_SlfuAlfuPSC11_1_e.csv",
                "sitefix_oldpsc/seed2037/run_a1.2_c1/mct_PSC11_1.csv",
                "psc_ideal/seed2037/run_a1.2_c1/mct_PSC11_1.csv",
                "pre-sitefix/seed2037/run_a1.2_c1/mct_PSC11_1.csv",
                "sitefix/mfeature_plot/PSC11/mct_PSC11_1.csv",
                "sitefix/seed2037/run_a1.2_c1/mct_none_1.csv",
            ]
            for rel in keep + drop:
                p = root / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("x\n")
                Path(str(p)[:-4] + "_main.log").write_text("y\n")
            found = sorted(str(p.relative_to(root)) for p in discover_psc_runs(root))
            self.assertEqual(found, sorted(keep))

    def test_end_to_end_synthetic_run_recovers_known_offsets(self):
        """End-to-end synthetic run with known pair=1.50x and rebuild=1.90x gpu offsets."""
        wm, feat_map, col_idx = self._dummy_model()
        feat_cols = sorted(col_idx, key=lambda c: col_idx[c])
        full = "/offload/show/x.json/0/10/1280/720/v/landscape/4/a|1/b|2"
        full_enc = "/offload/show/x.json/0/10/1280/720/v/landscape/4/a%7C1/b%7C2"
        # Known uncolocated predictions on om gpu (isolated requests -> coloc = 1.0):
        # pair om gpu = 4.025 s -> measured 4.025 * 1.50 = 6.0375 s (6038 ms)
        # rebuild om gpu = 1.400 s -> measured 1.400 * 1.90 = 2.6600 s (2660 ms)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            model_dir = root / "model"
            wr = WorkResidual(
                offsets={"path": {}, "layout": {}, "view": {}},
                counts={"path": {}, "layout": {}, "view": {}},
                within=pd.DataFrame(
                    [{"tier": "gpu", "mode": "lognormal", "q": np.nan, "ratio": np.nan, "mu_log": 0.0, "sigma_log": 0.05, "n": 10}]
                ),
            )
            export_work_models(model_dir, wm, wr)

            feat_csv = root / "features.csv"
            with feat_csv.open("w") as fh:
                fh.write(",".join(feat_cols + ["path"]) + "\n")
                for p, vec in feat_map.items():
                    fh.write(",".join(f"{v:.6g}" for v in vec) + f",{p}\n")

            run_dir = root / "stat" / "sitefix" / "seed2037" / "run_a1.2_c1"
            run_dir.mkdir(parents=True)
            csv_rows = []
            log_lines = [
                "Offload site: obm-offload-om1:7010 (id=om1_ip=obm-offload-om1_port=7010_decoding=gpu_composition=gpu_encoding=cpu_cpu=4_memory=2_delay_ms=30_jitter_ms=3)"
            ]
            site_str = "id=om1_ip=obm-offload-om1_port=7010_decoding=gpu_composition=gpu_encoding=cpu_cpu=4_memory=2_delay_ms=30_jitter_ms=3"
            t = 0
            for i in range(4):
                # Non-overlapping requests spaced 300s apart -> u_cpu=u_gpu=heat=0 -> coloc_scale=1.0
                t += 300_000
                work_ms = 6038 if i % 2 == 0 else 2660
                tot_ms = 100 + 500 + work_ms
                csv_rows.append(
                    {
                        "req_idx": i,
                        "status": 200,
                        "worker": "obm-offload-om1:7010",
                        "send_epoch_ms": t,
                        "latency_ms": tot_ms + 50,
                        "wait_ms": 0,
                        "net_ms": 100,
                        "queue_ms": 0,
                        "asset_ms": 500,
                        "work_ms": work_ms,
                        "decode_ms": 500,
                        "render_ms": 1000,
                        "encode_ms": 1000,
                        "path": full,
                    }
                )
                log_lines.append(f"mct done   site=om1 cost=5.0 work=4.0 t_work={work_ms/1000:.2f} t_net=0.60 ratio=1.0 f=1.0 n=1.0 makespan=0.0")
                if i % 2 == 0:
                    log_lines.append(f"[00:05:00.000]\t[PSC] create k=3 | full 3 s rebuild 1 s save 2 s | {site_str} | sub 1000 B | {full_enc}")
                else:
                    log_lines.append(f"[00:10:00.000]\t[PSC] rebuild k=3 | full 3 s rebuild 1 s save 2 s | {site_str} | {full_enc}")
                log_lines.append(f"[00:10:00.001]\t[OFFLOAD] -> {site_str} | {tot_ms}ms | {full_enc}")

            pd.DataFrame(csv_rows).to_csv(run_dir / "mct_PSC11_1.csv", index=False)
            (run_dir / "mct_PSC11_1_main.log").write_text("\n".join(log_lines) + "\n")

            out_csv = root / "out" / "psc_offset.csv"
            rep_txt = root / "out" / "report.txt"
            offsets_df, report = run_psc_offset_fit(
                stat_root=root / "stat",
                model_dir=model_dir,
                out_csv=out_csv,
                report_path=rep_txt,
                features_csv=feat_csv,
                min_cell_n=2,
            )
            self.assertTrue(out_csv.exists())
            self.assertTrue(rep_txt.exists())
            idx = offsets_df.set_index(["kind", "tier"])
            self.assertEqual(idx.loc[("pair", "gpu"), "source"], "fit")
            self.assertEqual(idx.loc[("rebuild", "gpu"), "source"], "fit")
            self.assertAlmostEqual(float(idx.loc[("pair", "gpu"), "factor"]), 1.50, delta=0.005)
            self.assertAlmostEqual(float(idx.loc[("rebuild", "gpu"), "factor"]), 1.90, delta=0.005)
            self.assertEqual(idx.loc[("pair", "cpu"), "source"], "pooled")
            self.assertAlmostEqual(float(idx.loc[("pair", "cpu"), "factor"]), 1.50, delta=0.005)
            self.assertIn("4/4 matched (100.00%)", report)


class TestExportedPscOffsetArtifact(unittest.TestCase):
    """Seam S4 contract test on sim/model/psc_offset.csv once generated."""

    CSV_PATH = WT_ROOT / "sim" / "model" / "psc_offset.csv"

    def setUp(self):
        if not self.CSV_PATH.exists():
            self.skipTest("sim/model/psc_offset.csv not generated yet (run stat_predict/sim_train/psc_offset.py first)")

    def test_schema_and_values(self):
        df = pd.read_csv(self.CSV_PATH)
        self.assertEqual(list(df.columns), ["kind", "tier", "factor", "n", "source"])
        self.assertEqual(set(df["kind"]), {"pair", "rebuild"})
        self.assertTrue(set(STANDARD_TIERS).issubset(set(df["tier"])))
        self.assertFalse(df.duplicated(["kind", "tier"]).any())
        self.assertTrue(np.isfinite(df["factor"]).all() and (df["factor"] > 0.0).all())
        self.assertTrue((df["n"] >= 0).all())
        self.assertTrue(set(df["source"]).issubset({"fit", "pooled"}))
        for _, r in df.iterrows():
            if int(r["n"]) < MIN_CELL_N:
                self.assertEqual(r["source"], "pooled")
            else:
                self.assertEqual(r["source"], "fit")


if __name__ == "__main__":
    unittest.main()
