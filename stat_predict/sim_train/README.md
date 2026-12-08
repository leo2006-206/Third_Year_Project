# `stat_predict/sim_train`: `rust_sim` v1 truth-model training & export

Trains the **truth** work and mechanistic network models used by `rust_sim` and exports them to
`sim/model/`. Reuses `stat_predict/features.py` and `stat_predict/model.py` without modifying any
existing `stat_predict` files (so the load balancers' belief model in `stat_predict/coef.csv` stays
untouched; D154 Q17, D161 Q25).

## How to rerun

From the repository root (or a git worktree — `--stat-root` auto-detects the main checkout's `stat/`
when site `*.log` files are absent in a worktree):

```bash
# 1. Train all models, export sim/model/*, write sim/model/report.txt + QQ plot
python3 stat_predict/sim_train/train.py

# Optional explicit paths:
python3 stat_predict/sim_train/train.py \
    --stat-root /path/to/stat \
    --out-dir sim/model \
    --qq-out temp/figs/sim_train_qq.png

# 1b. FINAL production model (user 12-07, D168): hold-out seeds also train -> sim/model (what the sim uses);
#     the validation fit (default, train only) is kept in sim/model_trainonly
python3 stat_predict/sim_train/train.py --out-dir sim/model_trainonly --qq-out temp/figs/sim_train_qq.png
python3 stat_predict/sim_train/train.py --all-data

# 2. Regenerate the hold-out QQ plot from exported sim/model/ files (prints CLI quantile table)
python3 stat_predict/sim_train/qq_plot.py --model-dir sim/model --out temp/figs/sim_train_qq.png

# 2b. PSC files (v2 tickets 08 / 09; PSC runs only, not the work fit)
python3 stat_predict/sim_train/psc_offset.py
python3 stat_predict/sim_train/psc_sub_bytes.py

# 3. Run unit + Seam S4 export contract tests
python3 -m unittest discover -s stat_predict/sim_train -p 'test_*.py' -v
```

Dependencies: apt Python packages only (`numpy`, `pandas`, `scipy`, `matplotlib`; standard library
`tomllib`, `unittest`). Memory stays bounded by streaming run CSVs and site logs one file at a time.

## Data scope & split (D159 Q17)

- **Included datasets**: `stat/sitefix`, `stat/sitefix_rho0.6`, `stat/calib1`, `stat/long3600`,
  `stat/load1.2`, `stat/load1.6`; WORK model only: `stat/pathfill_rs` (D167 rs-only path-fill night,
  train; workers `obm-offload-rs*` = machine rs).
- **Prefetch runs out of the work fit (D169)**: runs whose feature label ends in `P` (`P`, `CP`, `SlfuAlfuP`, ...)
  run background prefetch jobs that are not in the CSV, so `k_eff` misses them (+4.4 % work).
- **Excluded**: `stat/pre-sitefix`, `stat/old_nonfifo`, `stat/timings`, plot summary CSVs
  (`feature_plot/`, `mfeature_plot/`), bad-run files (`*_e.csv`), and non-site / non-200 rows.
- **PSC exclusion for work**: PSC runs (`*PSC*.csv`) are skipped in work training because PSC
  rewrites paths (`<k>*<n>` create / `<k>+<n>` rebuild) on the wire while the CSV logs the original
  full path.
- **Core-count cells**: In `calib1/llvm`, port `7020` (8-core) feeds the standard `llvm` tier;
  `7010` (4-core) and `7030` (2-core, which suffers encode thread contention) are separated out so
  they do not distort the 8-core `render|llvmpipe` and `encode|llvmpipe+cpu` fits.
- **Hold-out**: seeds `2042–2045` (`seed2042..seed2045`) and `calib1/s2049`. All work and network
  parameters are fitted strictly on the non-hold-out training split.

## Modules

| File | Purpose |
|---|---|
| `data.py` | Bounded-memory run discovery, train/hold-out classification, `k_eff` co-location overlap (`coloc_fit.py` method), feature lookup (`stat_predict/features.py` + `features.csv`) |
| `work_model.py` | Joint fit of scalar co-location `beta`, per-`(machine, stage, backend)` factors, and per-`(stage, backend)` NNLS models (`a + sum beta x`, `seg_frac` scale, IRLS `1/yhat` relative-error weighting); empirical residual quantile table + lognormal fallback for thin tiers (`n < 200`) |
| `network_model.py` | Streaming `[ASSET]` site-log parser for per-path file lists + `resp_bytes`; mechanistic fits on non-hold-out `mct_none` rows for asset `(e0, R, W)`, legs (`~2.10 RTT`), body `(a0, a_rtt, b0, b_rtt)`, and empirical `U` quantile table by RTT |
| `show_assets.py` | Ticket 05: a request path's asset file list resolved from `obm/shows/<show>.json` + meta specs (rules R0-R5 in its doc), used for catalogue paths no site log has |
| `report.py` | Hold-out distribution report (`sim/model/report.txt`): per-tier work `mean/p50/p90/p99`, subset breakdown (`s2049`, `seed2042_c1`, `seed2042_c2`), network hold-out errors |
| `qq_plot.py` | 3-panel hold-out QQ figure (`gpu`, `llvm`, `cpu`) following `kb/project/plot.md` (CLI quantile table on stdout + PNG) |
| `train.py` | End-to-end CLI entry point |
| `psc_offset.py` | v2 ticket 08: PSC pair / rebuild work offsets per (kind, tier) from `[PSC]` main-log lines matched to CSV rows -> `sim/model/psc_offset.csv` (+ `psc_offset_report.txt`) |
| `psc_sub_bytes.py` | v2 ticket 09: PSC sub sizes from `[PSC] create ... sub N B` + `stored` lines -> `sim/model/psc_sub_bytes.csv` (median bytes per store key) + `psc_sub.toml` (`sub_ratio` for unseen keys) |
| `test_sim_train.py` | Synthetic known-answer unit tests (`k_eff`, joint work recovery, mechanistic network recovery, log parser, split hygiene) + Seam S4 exported artifact schema/contract tests |

## Exported artifacts in `sim/model/`

| File | Schema / contents |
|---|---|
| `work_coef.csv` | `stage,backend,a,<11 features>` — identical schema to `stat_predict/coef.csv` (`decode\|cpu` added from `calib1/cpudec`) |
| `factor.csv` | `machine,stage,backend,factor` — hardware speed factors (`om = 1.0`, per-`(stage, backend)` `rs/om`) |
| `work_params.toml` | `[coloc] beta` and training metadata (`ref_machine`, `weight_mode`, `train_log_rmse`) |
| `coloc.csv` | `machine,tier,beta,n,source` — D169 co-location beta per (machine, tier), fitted jointly with the factors / NNLS (cells < 1000 rows = pooled beta); the sim reads it per site (a `[[site]] beta` wins; a missing cell is an error) |
| `offset.csv` | `path,tier,factor,n` — D167 per-(path, tier) work offset = exp(mean log(measured / predicted)) over train rows (shrink K = 0), thick tiers (`gpu`, `llvm`, `cpu`) only; shared by machines |
| `offset_layout.csv` | `layout,tier,factor,n` — fallback for paths without a path offset (layout = path minus `/offload/show/<show>/<t0>/<t1>/`) |
| `offset_view.csv` | `view,tier,factor,n` — next fallback (view = 9th `/` part); no entry at any level -> 1.0 |
| `residual_within.csv` | `tier,mode,q,ratio,mu_log,sigma_log,n` — what is left after the offset: 1001 empirical knots per thick tier (cells with >= 2 rows, deviation x sqrt(n / (n - 1))); thin tiers (`cpudec_*`) keep the `lognormal` of the whole ratio, no offsets. The pooled `residual.csv` is gone (D167) |
| `asset_paths.csv` | `path,n_small,n_dup,small_bytes,n_video,video_bytes,resp_bytes,n_next,next_bytes,source` — ALL 1281 catalogue paths (ticket 05): `source = observed` (site logs, the fit uses only these) or `derived` (never logged: file list from the show spec, `show_assets.py`, bytes from disk, n_dup / resp_bytes = kind -> layout -> show median; rules reproduce 958 / 959 logged lists). Observed rows: OWN-segment files of the path (majority vote: a logged file belongs to a path if it appears in >= half its requests; the log attributes the previous request's async adds to the next one), median duplicate asks, next-segment files counted apart |
| `asset_files.csv` | `path_idx,resource,bytes,next` — per-file list for the Alfu cache; `next = 1` = next-segment file (fetched during the render: fills the cache, no asset time) |
| `network.toml` | `[asset]` (D169 per file: `q0_ms`, `q1_rtt` per request; `e0_ms`, `r_rtt` per fetched file; `v1_rtt_per_mb`, `v2_rtt2_per_mb` video; `nocache_rtt` extra RTTs per request without an asset cache; one NNLS on cache-run requests with exact logged misses + no-cache per-RTT means), `[legs]`, `[body]` |
| `u_table.csv` | `rtt_ms,q,u_ms,n` — 1001 empirical quantile knots per RTT (`0, 10, 30, 60, 100, 200` ms) of `U = max(0, net_ms - total_rtt * RTT)` |
| `report.txt` | Full training summary and hold-out validation report |
