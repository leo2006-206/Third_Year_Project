//! Model slots of the `sim` binary (D153 Q10): one slot per time source (asset, work, U, body),
//! kind + params from the sim setting. A request's times are drawn when its site is chosen
//! (they depend on the site), with per-request KEYED draws (seed.rs): request i gets the same
//! uniforms whatever policy ran before it (common random numbers, D147 Q14).
//!
//! Kinds (files = sim/model/ from stat_predict/sim_train, schemas in its README):
//! - `fixed`  (any slot): `ms` = constant (hand-made tests).
//! - work `sampled`: `coef` (work_coef.csv), `features` (stat_predict/features.csv), `factor`
//!   (factor.csv), `offset` / `offset_layout` / `offset_view` (offset*.csv), `within`
//!   (residual_within.csv). work = sum over stages of (a + sum beta x) x factor[machine, stage,
//!   backend] x seg_frac, x OFFSET(path, tier) x ONE within-path residual draw per request for the
//!   site's tier (empirical inverse CDF, or lognormal for thin tiers). Offset (D167) = first of
//!   (path, tier) -> (layout, tier) -> (view, tier) -> 1.0 (layout = path minus
//!   /offload/show/<show>/<t0>/<t1>/, view = 9th '/' part). The co-location (1 + beta k) is applied
//!   by the engine with a PER-SITE beta (D169, Models::site_betas): [[site]] beta if set, else the
//!   work slot's `coloc` table (coloc.csv, [machine, tier] -> beta; a site whose cell is missing is an
//!   error, never a silent default), else setting.beta. Same formula as
//!   sim_train/work_model.py _predict_uncoloc x WorkResidual.factor x sample_from_residual_table.
//! - asset `mechanistic` (D169, per file): `network` (network.toml [asset]), `paths` (asset_paths.csv,
//!   the request's OWN segment files): q0 + q1 RTT (per request) + n_fetch x (e0 + R x RTT) + video MB
//!   x (v1 RTT + v2 RTT^2) + nocache_rtt x RTT, n_fetch = own files + duplicate asks (deterministic;
//!   mean fit; nocache_rtt = extra RTTs a no-cache site pays per request). Optional
//!   `files` (asset_files.csv) + `hit_file_ms`: per-resource list for the Alfu asset cache: q0 + q1 RTT
//!   always, a missed own file e0 + R x RTT (+ MB x (v1 RTT + v2 RTT^2) if >= 100 kB, sim_train
//!   SMALL_THRESHOLD_BYTES), a hit hit_file_ms; duplicate asks are hits (not listed); next-segment
//!   files (next = 1) are fetched during the render: they fill the cache but cost no asset time.
//! - body `mechanistic`: network.toml [body]: (a0 + a_rtt x RTT) + (b0 + b_rtt x RTT) x resp MB.
//! - u `table`: `table` (u_table.csv): quantile draw at the site RTT, linear between the two
//!   nearest table RTTs (clamped outside).
//! - psc (v2 ticket 09, only with PSC on): the real request itself renders the PSC pair `<k>*<n>` or
//!   rebuild `<k>+<n>`. Work: pair = full `<n>` decode + render + encode + sub `<k>` encode, x the full's
//!   seg_frac (= CostPredictor::predict_pair); rebuild = the `<k>+<n>` features row; both through the
//!   work slot's stage x factor model, x psc OFFSET(kind, site tier) INSTEAD of the D167 path offset
//!   (ticket 08, sim/model/psc_offset.csv), x the same within-path residual draw as a plain render of
//!   the request (CRN). Asset / U / body / size = the full path's (D180: a rebuild fetches the full
//!   asset list; the viewer gets the full). The sub crosses the network once, sub MB x (b0 + b_rtt RTT)
//!   (body per-MB term; 0 with a fixed body slot): a rebuild pushes it over the request leg (story 13),
//!   a pair's reply carries full + sub so its body is longer (real fetch_offload reads both before the
//!   split; 12-08 review A2: rs pair body real 899 ms vs full-only 640 / full + sub 812). Sub size:
//!   `fixed` `sub_bytes`, or `table` psc_sub_bytes.csv (median measured bytes per store key) else
//!   `sub_ratio` x the full's response bytes.

use crate::config::{Setting, Slot};
use crate::csvio::Table;
use crate::des::from_ms;
use crate::engine::{JobTimes, SiteColoc};
use crate::seed::Seeds;
use crate::seq::SeqReq;
use rand_core::Rng;
use std::collections::{BTreeMap, HashMap};
use std::path::Path;

/// What the models give for one request on one site.
pub struct Drawn {
    pub times: JobTimes,
    /// decode / render / encode share of work (CSV stage columns).
    pub stage_frac: [f64; 3],
    pub size_bytes: u64,
}

const STAGES: [&str; 3] = ["decode", "render", "encode"];

/// Uniform in [0, 1) from 53 random bits.
pub fn uniform(rng: &mut impl Rng) -> f64 {
    (rng.next_u64() >> 11) as f64 / (1u64 << 53) as f64
}

/// Standard normal (Box-Muller).
pub fn normal(rng: &mut impl Rng) -> f64 {
    let u1 = 1.0 - uniform(rng); // (0, 1]
    let u2 = uniform(rng);
    (-2.0 * u1.ln()).sqrt() * (2.0 * std::f64::consts::PI * u2).cos()
}

/// Linear interpolation of y at x on sorted knots (clamped), like numpy.interp.
fn interp(x: f64, xs: &[f64], ys: &[f64]) -> f64 {
    if x <= xs[0] {
        return ys[0];
    }
    let n = xs.len();
    if x >= xs[n - 1] {
        return ys[n - 1];
    }
    let i = xs.partition_point(|&v| v <= x); // xs[i-1] <= x < xs[i]
    let (x0, x1, y0, y1) = (xs[i - 1], xs[i], ys[i - 1], ys[i]);
    if x1 == x0 {
        y0
    } else {
        y0 + (y1 - y0) * (x - x0) / (x1 - x0)
    }
}

fn param_str<'a>(slot_name: &str, s: &'a Slot, k: &str) -> Result<&'a str, String> {
    s.params.get(k).and_then(|v| v.as_str()).ok_or(format!(
        "model slot '{slot_name}' ({}): missing string '{k}'",
        s.kind
    ))
}

fn param_num(slot_name: &str, s: &Slot, k: &str) -> Result<f64, String> {
    let v = s.params.get(k).ok_or(format!(
        "model slot '{slot_name}' ({}): missing '{k}'",
        s.kind
    ))?;
    let x = v
        .as_float()
        .or(v.as_integer().map(|i| i as f64))
        .ok_or(format!("model slot '{slot_name}': '{k}' must be a number"))?;
    if x.is_finite() && x >= 0.0 {
        Ok(x)
    } else {
        Err(format!("model slot '{slot_name}': '{k}' must be >= 0"))
    }
}

fn toml_table(path: &str, section: &str) -> Result<BTreeMap<String, f64>, String> {
    let text = std::fs::read_to_string(path).map_err(|e| format!("cannot read {path}: {e}"))?;
    let v: toml::Table = toml::from_str(&text).map_err(|e| format!("{path}: {e}"))?;
    let t = v
        .get(section)
        .and_then(|s| s.as_table())
        .ok_or(format!("{path}: no [{section}]"))?;
    Ok(t.iter()
        .filter_map(|(k, v)| {
            v.as_float()
                .or(v.as_integer().map(|i| i as f64))
                .map(|x| (k.clone(), x))
        })
        .collect())
}

fn need(m: &BTreeMap<String, f64>, path: &str, k: &str) -> Result<f64, String> {
    m.get(k).copied().ok_or(format!("{path}: missing '{k}'"))
}

/// Per-path asset summary (asset_paths.csv).
#[derive(Clone, Copy)]
struct PathAssets {
    /// Fetches without a cache: own files (small + video) + duplicate asks (fetched again).
    n_files: f64,
    n_dup: f64,
    video_mb: f64,
    resp_bytes: u64,
}

/// Path table + row order (asset_files.csv path_idx = 0-based row).
fn read_asset_paths(path: &str) -> Result<(HashMap<String, PathAssets>, Vec<String>), String> {
    let t = Table::read(Path::new(path))?;
    let mut m = HashMap::with_capacity(t.rows.len());
    let mut order = Vec::with_capacity(t.rows.len());
    for r in 0..t.rows.len() {
        order.push(t.str(r, "path")?.to_string());
        m.insert(
            t.str(r, "path")?.to_string(),
            PathAssets {
                n_files: t.f64(r, "n_small")? + t.f64(r, "n_video")? + t.f64(r, "n_dup")?,
                n_dup: t.f64(r, "n_dup")?,
                video_mb: t.f64(r, "video_bytes")? / 1e6,
                resp_bytes: t.f64(r, "resp_bytes")?.round().max(0.0) as u64,
            },
        );
    }
    Ok((m, order))
}

/// Video threshold of the network fit (stat_predict/sim_train/network_model.py).
const SMALL_THRESHOLD_BYTES: u64 = 100_000;

/// (machine, tier) -> co-location slope (coloc.csv): column `beta` = D169 legacy count model, column
/// `b_cpu` = D171 core-weighted busyness (needs machine_busy.csv + [[host]] cores).
struct ColocTable {
    busy: bool,
    m: HashMap<(String, String), f64>,
}

/// Per-site co-location terms + the machine busyness rows (None = legacy / no busyness tables).
pub type SiteColocs = (Vec<SiteColoc>, Option<HashMap<String, MachineBusy>>);

/// machine_busy.csv row (D171): GPU-share slope, heat strength, heat window (s) and threshold.
#[derive(Debug, Clone, Copy)]
pub struct MachineBusy {
    pub b_gpu: f64,
    pub heat_g: f64,
    pub heat_window_s: f64,
    pub heat_threshold: f64,
}

/// One asset_files.csv row for deterministic A-1 two-phase model.
struct TwoPhaseFile {
    resource: String,
    bytes: u64,
    next: bool,
    /// 0 = next-segment prefetch, 1 = Phase 1 serial, 2 = Phase 2 parallel track, 3 = lazy late-frame PNG.
    phase: u8,
    track: usize,
}

type TwoPhaseFileMap = HashMap<String, (usize, Vec<TwoPhaseFile>)>;

/// asset_files.csv (with phase, track columns) -> per path: (n_tracks, [TwoPhaseFile]).
fn read_asset_files_two_phase(path: &str, order: &[String]) -> Result<TwoPhaseFileMap, String> {
    let t = Table::read(Path::new(path))?;
    let mut raw: HashMap<String, (HashMap<String, usize>, Vec<TwoPhaseFile>)> = HashMap::new();
    for r in 0..t.rows.len() {
        let i = t.u64(r, "path_idx")? as usize;
        let p = order
            .get(i)
            .ok_or(format!("{path}: path_idx {i} not in the path table"))?;
        let next = t.u64(r, "next")? == 1;
        let phase = t.u64(r, "phase")? as u8;
        let trk_str = t.str(r, "track")?;
        let entry = raw.entry(p.clone()).or_default();
        let track = if phase == 2 {
            let next_id = entry.0.len();
            *entry.0.entry(trk_str.to_string()).or_insert(next_id)
        } else {
            0
        };
        entry.1.push(TwoPhaseFile {
            resource: t.str(r, "resource")?.to_string(),
            bytes: t.u64(r, "bytes")?,
            next,
            phase,
            track,
        });
    }
    Ok(raw
        .into_iter()
        .map(|(p, (trks, rows))| (p, (trks.len(), rows)))
        .collect())
}

/// One asset_files.csv row: resource, bytes, next-segment file (cache fill only, no asset time).
type FileRow = (String, u64, bool);

/// asset_files.csv -> per path: [(resource, bytes, next)].
fn read_asset_files(path: &str, order: &[String]) -> Result<HashMap<String, Vec<FileRow>>, String> {
    let t = Table::read(Path::new(path))?;
    let mut m: HashMap<String, Vec<FileRow>> = HashMap::new();
    for r in 0..t.rows.len() {
        let i = t.u64(r, "path_idx")? as usize;
        let p = order
            .get(i)
            .ok_or(format!("{path}: path_idx {i} not in the path table"))?;
        m.entry(p.clone()).or_default().push((
            t.str(r, "resource")?.to_string(),
            t.u64(r, "bytes")?,
            t.u64(r, "next")? == 1,
        ));
    }
    Ok(m)
}

enum Residual {
    Empirical { q: Vec<f64>, ratio: Vec<f64> },
    Lognormal { mu: f64, sigma: f64 },
}

impl Residual {
    fn draw(&self, rng: &mut impl Rng) -> f64 {
        match self {
            Residual::Empirical { q, ratio } => interp(uniform(rng), q, ratio),
            Residual::Lognormal { mu, sigma } => (mu + sigma * normal(rng)).exp(),
        }
    }
}

/// One stage on one site: a + sum beta x (s per full segment), times the machine factor.
#[derive(Clone)]
struct StageModel {
    a: f64,
    /// (feature column, beta) for the non-zero betas.
    betas: Vec<(usize, f64)>,
    factor: f64,
}

struct WorkModel {
    /// features.csv rows by path (column order = `cols`).
    rows: HashMap<String, Vec<f64>>,
    seg_frac: usize,
    /// Per site: per stage (a, [(feature col, beta)], factor).
    site_stages: Vec<[StageModel; 3]>,
    /// Per site: its tier and the within-path residual of that tier.
    site_tier: Vec<String>,
    site_residual: Vec<usize>,
    residuals: Vec<Residual>,
    /// D167 offsets per level (path, layout, view): tier -> key -> factor.
    offsets: [HashMap<String, HashMap<String, f64>>; 3],
    /// D169 / D171 co-location table (file, table), if the slot names one (`coloc`).
    coloc: Option<(String, ColocTable)>,
    /// D171 per-machine busyness terms (file, machine -> terms), slot param `busy`.
    busy: Option<(String, HashMap<String, MachineBusy>)>,
}

/// Path minus `/offload/show/<show>/<t0>/<t1>/` (sim_train work_model.path_layout); "" if shorter.
pub fn path_layout(path: &str) -> &str {
    path.match_indices('/')
        .nth(5)
        .map_or("", |(i, _)| &path[i + 1..])
}

/// The view part of a path (sim_train work_model.path_view); "" if the path is too short.
pub fn path_view(path: &str) -> &str {
    path.split('/').nth(8).unwrap_or("")
}

/// tier -> key -> factor from an offset table (`key` column = level name).
fn read_offsets(p: &str, key: &str) -> Result<HashMap<String, HashMap<String, f64>>, String> {
    let t = Table::read(Path::new(p))?;
    let mut m: HashMap<String, HashMap<String, f64>> = HashMap::new();
    for r in 0..t.rows.len() {
        let f = t.f64(r, "factor")?;
        if !(f > 0.0 && f.is_finite()) {
            return Err(format!("{p}: row {r}: factor {f} must be > 0"));
        }
        m.entry(t.str(r, "tier")?.to_string())
            .or_default()
            .insert(t.str(r, key)?.to_string(), f);
    }
    Ok(m)
}

/// Residual tier of a site (sim_train/data.py site_config_for_port): render backend, prefixed
/// cpudec_ when decode is on the CPU.
pub fn tier(decode: &str, render: &str) -> String {
    let base = match render {
        "gpu" => "gpu",
        "llvmpipe" => "llvm",
        _ => "cpu",
    };
    if decode == "cpu" {
        format!("cpudec_{base}")
    } else {
        base.to_string()
    }
}

impl WorkModel {
    fn load(slot: &Slot, setting: &Setting) -> Result<Self, String> {
        let coef_p = param_str("work", slot, "coef")?;
        let feat_p = param_str("work", slot, "features")?;
        let fac_p = param_str("work", slot, "factor")?;
        if slot.params.contains_key("residual") {
            return Err("work: 'residual' (pooled table) was removed (D167): use offset / offset_layout / offset_view + within".into());
        }
        let res_p = param_str("work", slot, "within")?;
        let coloc = match slot.params.get("coloc") {
            None => None,
            Some(_) => {
                let p = param_str("work", slot, "coloc")?;
                let t = Table::read(Path::new(p))?;
                let busy = t.col("b_cpu").is_ok();
                let key = if busy { "b_cpu" } else { "beta" };
                let mut m = HashMap::new();
                for r in 0..t.rows.len() {
                    let b = t.f64(r, key)?;
                    if !(b >= 0.0 && b.is_finite()) {
                        return Err(format!("{p}: row {r}: {key} {b} must be >= 0"));
                    }
                    m.insert(
                        (
                            t.str(r, "machine")?.to_string(),
                            t.str(r, "tier")?.to_string(),
                        ),
                        b,
                    );
                }
                Some((p.to_string(), ColocTable { busy, m }))
            }
        };
        let busy = match slot.params.get("busy") {
            None => None,
            Some(_) => {
                let p = param_str("work", slot, "busy")?;
                let t = Table::read(Path::new(p))?;
                let mut m = HashMap::new();
                for r in 0..t.rows.len() {
                    let b = MachineBusy {
                        b_gpu: t.f64(r, "b_gpu")?,
                        heat_g: t.f64(r, "heat_g")?,
                        heat_window_s: t.f64(r, "heat_window_s")?,
                        heat_threshold: t.f64(r, "heat_threshold")?,
                    };
                    if [b.b_gpu, b.heat_g, b.heat_window_s, b.heat_threshold]
                        .iter()
                        .any(|v| !(*v >= 0.0 && v.is_finite()))
                    {
                        return Err(format!("{p}: row {r}: values must be >= 0"));
                    }
                    m.insert(t.str(r, "machine")?.to_string(), b);
                }
                Some((p.to_string(), m))
            }
        };
        if coloc.as_ref().is_some_and(|(_, c)| c.busy) != busy.is_some() {
            return Err("work: a b_cpu coloc table (D171) and the `busy` table (machine_busy.csv) go together".into());
        }
        let offsets = [
            read_offsets(param_str("work", slot, "offset")?, "path")?,
            read_offsets(param_str("work", slot, "offset_layout")?, "layout")?,
            read_offsets(param_str("work", slot, "offset_view")?, "view")?,
        ];

        let ft = Table::read(Path::new(feat_p))?;
        let pcol = ft.col("path")?;
        let cols: Vec<String> = ft
            .header
            .iter()
            .enumerate()
            .filter(|(i, _)| *i != pcol)
            .map(|(_, h)| h.clone())
            .collect();
        let mut rows = HashMap::with_capacity(ft.rows.len());
        for r in 0..ft.rows.len() {
            let x = cols
                .iter()
                .map(|c| ft.f64(r, c))
                .collect::<Result<Vec<_>, _>>()?;
            rows.insert(ft.str(r, "path")?.to_string(), x);
        }
        let fidx = |c: &str| {
            cols.iter()
                .position(|h| h == c)
                .ok_or(format!("{feat_p}: no column '{c}'"))
        };
        let seg_frac = fidx("seg_frac")?;

        // coef: (stage, backend) -> (a, [(feature col, beta != 0)])
        let ct = Table::read(Path::new(coef_p))?;
        let mut coef: HashMap<(String, String), StageModel> = HashMap::new();
        for r in 0..ct.rows.len() {
            let mut betas = vec![];
            for h in &ct.header {
                if h == "stage" || h == "backend" || h == "a" {
                    continue;
                }
                let b = ct.f64(r, h)?;
                if b != 0.0 {
                    betas.push((fidx(h)?, b));
                }
            }
            coef.insert(
                (ct.str(r, "stage")?.into(), ct.str(r, "backend")?.into()),
                StageModel {
                    a: ct.f64(r, "a")?,
                    betas,
                    factor: 1.0,
                },
            );
        }

        let fac_t = Table::read(Path::new(fac_p))?;
        let mut factor: HashMap<(String, String, String), f64> = HashMap::new();
        for r in 0..fac_t.rows.len() {
            factor.insert(
                (
                    fac_t.str(r, "machine")?.into(),
                    fac_t.str(r, "stage")?.into(),
                    fac_t.str(r, "backend")?.into(),
                ),
                fac_t.f64(r, "factor")?,
            );
        }

        // residual: tier -> knots or lognormal
        let rt = Table::read(Path::new(res_p))?;
        let mut knots: BTreeMap<String, Vec<(f64, f64)>> = BTreeMap::new();
        let mut logn: BTreeMap<String, (f64, f64)> = BTreeMap::new();
        for r in 0..rt.rows.len() {
            let t = rt.str(r, "tier")?.to_string();
            match rt.str(r, "mode")? {
                "empirical" => knots
                    .entry(t)
                    .or_default()
                    .push((rt.f64(r, "q")?, rt.f64(r, "ratio")?)),
                "lognormal" => {
                    logn.insert(t, (rt.f64(r, "mu_log")?, rt.f64(r, "sigma_log")?));
                }
                m => return Err(format!("{res_p}: unknown mode '{m}'")),
            }
        }
        let mut res_names: Vec<String> = vec![];
        let mut residuals = vec![];
        let mut site_stages = vec![];
        let mut site_residual = vec![];
        let mut site_tier = vec![];
        for s in &setting.site {
            let backends = [
                s.decode.clone(),
                s.render.clone(),
                format!("{}+{}", s.render, s.encode),
            ];
            let mut st: Vec<StageModel> = vec![];
            for (stage, bk) in STAGES.iter().zip(&backends) {
                let m = coef.get(&(stage.to_string(), bk.clone())).ok_or(format!(
                    "{coef_p}: no work model for {stage} | {bk} (site '{}')",
                    s.name
                ))?;
                let f = match s.factor {
                    Some(f) => f,
                    None => *factor
                        .get(&(s.machine.clone(), stage.to_string(), bk.clone()))
                        .ok_or(format!(
                            "{fac_p}: no factor for machine '{}' {stage} | {bk} (site '{}')",
                            s.machine, s.name
                        ))?,
                };
                st.push(StageModel {
                    factor: f,
                    ..m.clone()
                });
            }
            site_stages.push(st.try_into().map_err(|_| "3 stages")?);
            let t = tier(&s.decode, &s.render);
            let i = match res_names.iter().position(|n| *n == t) {
                Some(i) => i,
                None => {
                    let r = if let Some(k) = knots.get_mut(&t) {
                        k.sort_by(|a, b| a.0.total_cmp(&b.0));
                        Residual::Empirical {
                            q: k.iter().map(|x| x.0).collect(),
                            ratio: k.iter().map(|x| x.1).collect(),
                        }
                    } else if let Some(&(mu, sigma)) = logn.get(&t) {
                        Residual::Lognormal { mu, sigma }
                    } else {
                        return Err(format!(
                            "{res_p}: no residual for tier '{t}' (site '{}')",
                            s.name
                        ));
                    };
                    residuals.push(r);
                    res_names.push(t.clone());
                    residuals.len() - 1
                }
            };
            site_residual.push(i);
            site_tier.push(t);
        }
        Ok(WorkModel {
            rows,
            seg_frac,
            site_stages,
            site_tier,
            site_residual,
            residuals,
            offsets,
            coloc,
            busy,
        })
    }

    /// D167 work offset of `path` on `site`'s tier: path -> layout -> view -> 1.0.
    fn offset(&self, path: &str, site: usize) -> f64 {
        let t = &self.site_tier[site];
        let keys = [path, path_layout(path), path_view(path)];
        self.offsets
            .iter()
            .zip(keys)
            .find_map(|(m, k)| m.get(t).and_then(|by| by.get(k)).copied())
            .unwrap_or(1.0)
    }

    /// Per-stage mean work (ms) on `site`, before the residual.
    fn stages_ms(&self, path: &str, site: usize) -> [f64; 3] {
        let x = &self.rows[path];
        let sf = x[self.seg_frac];
        self.site_stages[site].each_ref().map(|m| {
            (m.a + m.betas.iter().map(|(i, b)| b * x[*i]).sum::<f64>()) * m.factor * sf * 1000.0
        })
    }
}

struct AssetModel {
    /// Per request: q0 + q1 RTT (paid even when every file hits).
    q0: f64,
    q1: f64,
    /// Per fetched (missed) file: e0 + R RTT.
    e0: f64,
    r: f64,
    /// Video ms per MB = v[0] RTT + v[1] RTT^2 (D169: superlinear in RTT).
    v: [f64; 2],
    /// Extra RTTs per request on a site WITHOUT an asset cache (fitted on no-cache runs).
    nocache_rtt: f64,
    /// Per-path resource list (asset cache only).
    files: Option<HashMap<String, Vec<FileRow>>>,
    hit_file_ms: f64,
}

impl AssetModel {
    fn video_ms_per_mb(&self, rtt: f64) -> f64 {
        self.v[0] * rtt + self.v[1] * rtt * rtt
    }

    fn request_ms(&self, rtt: f64) -> f64 {
        self.q0 + self.q1 * rtt
    }

    /// One missed own file: e0 + R RTT, + MB x video_ms_per_mb for a video (sum = the path formula).
    fn file_ms(&self, bytes: u64, rtt: f64) -> f64 {
        let mut ms = self.e0 + self.r * rtt;
        if bytes >= SMALL_THRESHOLD_BYTES {
            ms += bytes as f64 / 1e6 * self.video_ms_per_mb(rtt);
        }
        ms
    }
}

struct BodyModel {
    a0: f64,
    a_rtt: f64,
    b0: f64,
    b_rtt: f64,
}

struct UTable {
    /// (rtt, q knots, u knots), sorted by rtt.
    rtts: Vec<(f64, Vec<f64>, Vec<f64>)>,
}

impl UTable {
    fn load(path: &str) -> Result<Self, String> {
        let t = Table::read(Path::new(path))?;
        let mut by: BTreeMap<i64, Vec<(f64, f64)>> = BTreeMap::new();
        for r in 0..t.rows.len() {
            let rtt = t.f64(r, "rtt_ms")?;
            by.entry((rtt * 1000.0).round() as i64)
                .or_default()
                .push((t.f64(r, "q")?, t.f64(r, "u_ms")?));
        }
        if by.is_empty() {
            return Err(format!("{path}: empty"));
        }
        Ok(UTable {
            rtts: by
                .into_iter()
                .map(|(k, mut v)| {
                    v.sort_by(|a, b| a.0.total_cmp(&b.0));
                    (
                        k as f64 / 1000.0,
                        v.iter().map(|x| x.0).collect(),
                        v.iter().map(|x| x.1).collect(),
                    )
                })
                .collect(),
        })
    }

    fn at(&self, rtt: f64, u: f64) -> f64 {
        let v = |i: usize| interp(u, &self.rtts[i].1, &self.rtts[i].2);
        let n = self.rtts.len();
        if rtt <= self.rtts[0].0 {
            return v(0);
        }
        if rtt >= self.rtts[n - 1].0 {
            return v(n - 1);
        }
        let i = self.rtts.partition_point(|r| r.0 <= rtt);
        let (r0, r1) = (self.rtts[i - 1].0, self.rtts[i].0);
        v(i - 1) + (v(i) - v(i - 1)) * (rtt - r0) / (r1 - r0)
    }
}

struct AssetTwoPhaseModel {
    q0: f64,
    e0: f64,
    r1: f64,
    hit_ms: f64,
    iw_mb: f64,
    c1: f64,
    c2: f64,
    s1: f64,
    s2: f64,
    v0: f64,
    files: TwoPhaseFileMap,
}

impl AssetTwoPhaseModel {
    fn file_ms(&self, bytes: u64, rtt: f64) -> f64 {
        let mb = bytes as f64 / 1e6;
        let mut ms = self.e0 + self.r1 * rtt;
        if mb > self.iw_mb {
            let l2 = (1.0 + mb / self.iw_mb).log2();
            let sq = mb.sqrt();
            ms += (self.c1 * rtt + self.c2 * rtt * rtt) * l2
                + (self.s1 * rtt + self.s2 * rtt * rtt) * sq
                + self.v0 * mb;
        }
        ms
    }

    fn nocache_ms(&self, path: &str, n_dup: f64, rtt: f64) -> f64 {
        // Without an asset cache, duplicate Phase-1 asks are re-fetched over the network.
        let mut ms = self.q0 + n_dup * (self.e0 + self.r1 * rtt);
        if let Some((n_trks, list)) = self.files.get(path) {
            let mut p2 = vec![0.0_f64; *n_trks];
            for f in list {
                if f.next || f.phase == 3 {
                    continue;
                }
                if f.phase == 1 {
                    ms += self.e0 + self.r1 * rtt;
                } else if f.phase == 2 {
                    p2[f.track] += self.file_ms(f.bytes, rtt);
                }
            }
            ms += p2.into_iter().fold(0.0_f64, f64::max);
        }
        ms
    }

    fn cached_ms(
        &self,
        path: &str,
        rtt: f64,
        cache: &mut rust_obm::mod_feature::CacheIndex,
    ) -> (f64, u32, u32) {
        let (mut ms, mut hits, mut misses) = (self.q0, 0u32, 0u32);
        if let Some((n_trks, list)) = self.files.get(path) {
            let mut p2 = vec![0.0_f64; *n_trks];
            for f in list {
                if f.next || f.phase == 3 {
                    if !cache.use_key(&f.resource) && (f.bytes as usize) <= cache.byte_cap() {
                        cache.insert(&f.resource, f.bytes as usize);
                    }
                    continue;
                }
                if cache.use_key(&f.resource) {
                    hits += 1;
                    if f.phase == 1 {
                        ms += self.hit_ms;
                    } else if f.phase == 2 {
                        p2[f.track] += self.hit_ms;
                    }
                } else {
                    misses += 1;
                    if f.phase == 1 {
                        ms += self.e0 + self.r1 * rtt;
                    } else if f.phase == 2 {
                        p2[f.track] += self.file_ms(f.bytes, rtt);
                    }
                    if (f.bytes as usize) <= cache.byte_cap() {
                        cache.insert(&f.resource, f.bytes as usize);
                    }
                }
            }
            ms += p2.into_iter().fold(0.0_f64, f64::max);
        }
        (ms, hits, misses)
    }
}

enum WorkKind {
    Fixed(f64),
    Sampled(Box<WorkModel>),
}
enum AssetKind {
    Fixed(f64),
    Mech(AssetModel),
    TwoPhase(AssetTwoPhaseModel),
}
enum BodyKind {
    Fixed(f64),
    Mech(BodyModel),
}
enum UKind {
    Fixed(f64),
    Table(UTable),
}

type PathTable = (HashMap<String, PathAssets>, Vec<String>);

/// Load the asset / body slot's path table once (both slots must name the same file).
fn load_paths(
    paths: &mut Option<(String, PathTable)>,
    slot_name: &str,
    s: &Slot,
) -> Result<(), String> {
    let p = param_str(slot_name, s, "paths")?;
    match paths {
        Some((q, _)) if q == p => Ok(()),
        Some((q, _)) => Err(format!(
            "asset and body slots name different path tables ({q}, {p})"
        )),
        None => {
            *paths = Some((p.to_string(), read_asset_paths(p)?));
            Ok(())
        }
    }
}

fn refuse(slot_name: &str, k: &str) -> String {
    if k == "trace" {
        format!(
            "model slot '{slot_name}' has kind 'trace': the sim binary needs sampled kinds (use the trace binary to replay a real run)"
        )
    } else {
        format!("model slot '{slot_name}': unknown kind '{k}'")
    }
}

/// What the real request renders through the PSC (ticket 09).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PscRender {
    Pair,
    Rebuild,
}

impl PscRender {
    pub fn name(self) -> &'static str {
        match self {
            PscRender::Pair => "pair",
            PscRender::Rebuild => "rebuild",
        }
    }
}

/// A PSC render of one request: kind, cut k, and the store key of its sub.
#[derive(Debug, Clone)]
pub struct PscJob {
    pub kind: PscRender,
    pub k: u32,
    /// The path sent to the site (and priced by the LB): `<k>*<n>` / `<k>+<n>`.
    pub render: String,
    pub key: String,
    pub sub_bytes: u64,
}

/// `path` with its count token (10th '/' part) replaced (sim_train psc_offset.with_count).
pub fn with_count(path: &str, token: &str) -> String {
    let mut p: Vec<&str> = path.split('/').collect();
    if p.len() > 10 {
        p[10] = token;
    }
    p.join("/")
}

/// The [models.psc] slot.
struct PscModel {
    /// (kind, tier, show) -> work offset (psc_offset.csv; show "" = the (kind, tier) row, D183 J-3);
    /// empty = 1.0 (fixed kind).
    offsets: HashMap<(String, String, String), f64>,
    /// Store key -> sub bytes (psc_sub_bytes.csv); fixed kind: `fixed_sub`.
    sub: HashMap<String, u64>,
    fixed_sub: Option<u64>,
    sub_ratio: f64,
}

impl PscModel {
    /// Work offset of a PSC job: the (kind, tier, show) row, else the (kind, tier) row, else 1.0.
    fn offset(&self, kind: &str, tier: &str, full: &str) -> f64 {
        let show = full.split('/').nth(3).unwrap_or("");
        let key = |s: &str| (kind.to_string(), tier.to_string(), s.to_string());
        self.offsets
            .get(&key(show))
            .or_else(|| self.offsets.get(&key("")))
            .copied()
            .unwrap_or(1.0)
    }

    fn load(slot: &Slot, setting: &Setting) -> Result<Self, String> {
        match slot.kind.as_str() {
            "fixed" => Ok(PscModel {
                offsets: HashMap::new(),
                sub: HashMap::new(),
                fixed_sub: Some(param_num("psc", slot, "sub_bytes")?.round() as u64),
                sub_ratio: 0.0,
            }),
            "table" => {
                let op = param_str("psc", slot, "offset")?;
                let t = Table::read(Path::new(op))?;
                let mut offsets = HashMap::new();
                let has_show = t.col("show").is_ok();
                for r in 0..t.rows.len() {
                    let f = t.f64(r, "factor")?;
                    if !(f > 0.0 && f.is_finite()) {
                        return Err(format!("{op}: row {r}: factor {f} must be > 0"));
                    }
                    let show = if has_show { t.str(r, "show")? } else { "" };
                    offsets.insert(
                        (
                            t.str(r, "kind")?.to_string(),
                            t.str(r, "tier")?.to_string(),
                            show.to_string(),
                        ),
                        f,
                    );
                }
                // every site tier needs both offsets (never a silent 1.0)
                for st in &setting.site {
                    let tr = tier(&st.decode, &st.render);
                    for k in ["pair", "rebuild"] {
                        if !offsets.contains_key(&(k.to_string(), tr.clone(), String::new())) {
                            return Err(format!(
                                "{op}: no {k} offset for tier '{tr}' (site '{}')",
                                st.name
                            ));
                        }
                    }
                }
                let sp = param_str("psc", slot, "sub_bytes")?;
                let t = Table::read(Path::new(sp))?;
                let mut sub = HashMap::new();
                for r in 0..t.rows.len() {
                    sub.insert(t.str(r, "key")?.to_string(), t.u64(r, "bytes")?);
                }
                Ok(PscModel {
                    offsets,
                    sub,
                    fixed_sub: None,
                    sub_ratio: param_num("psc", slot, "sub_ratio")?,
                })
            }
            k => Err(format!(
                "model slot 'psc': unknown kind '{k}' (fixed | table)"
            )),
        }
    }
}

pub struct Models {
    work: WorkKind,
    asset: AssetKind,
    body: BodyKind,
    u: UKind,
    /// Path table (asset_paths.csv) when a mechanistic asset / body slot loaded it.
    paths: Option<HashMap<String, PathAssets>>,
    rtt: Vec<f64>,
    hit: f64,
    psc: Option<PscModel>,
    /// Optional multiplier on drawn site service (work + asset; U excluded, D184).
    service_scale: Option<f64>,
    /// Per-request RTT noise sigma (D186); None / 0 = off.
    rtt_sigma: Option<f64>,
}

impl Models {
    /// RTT multiplier of (request key, site): 1 + sigma x z, z ~ N(0, 1) clipped to [-3, 3], >= 0.05.
    /// Keyed stream "rtt" (CRN: same request + site -> same multiplier under every policy). None = off.
    pub fn rtt_mult(&self, key: u64, site: usize, seeds: &Seeds) -> Option<f64> {
        let s = self.rtt_sigma.filter(|s| *s > 0.0)?;
        let k = key.wrapping_mul(0x9E37_79B9_7F4A_7C15) ^ (site as u64);
        let z = normal(&mut seeds.keyed("rtt", k)).clamp(-3.0, 3.0);
        Some((1.0 + s * z).max(0.05))
    }

    pub fn new(setting: &Setting) -> Result<Self, String> {
        let m = &setting.models;
        let mut paths: Option<(String, PathTable)> = None;
        let work = match m.work.kind.as_str() {
            "fixed" => WorkKind::Fixed(param_num("work", &m.work, "ms")?),
            "sampled" => WorkKind::Sampled(Box::new(WorkModel::load(&m.work, setting)?)),
            k => return Err(refuse("work", k)),
        };
        let asset = match m.asset.kind.as_str() {
            "fixed" => AssetKind::Fixed(param_num("asset", &m.asset, "ms")?),
            "mechanistic" => {
                let p = param_str("asset", &m.asset, "network")?;
                let t = toml_table(p, "asset")?;
                load_paths(&mut paths, "asset", &m.asset)?;
                let files = match m.asset.params.get("files").and_then(|v| v.as_str()) {
                    Some(f) => Some(read_asset_files(
                        f,
                        &paths.as_ref().expect("loaded above").1.1,
                    )?),
                    None => None,
                };
                AssetKind::Mech(AssetModel {
                    q0: need(&t, p, "q0_ms")?,
                    q1: need(&t, p, "q1_rtt")?,
                    e0: need(&t, p, "e0_ms")?,
                    r: need(&t, p, "r_rtt")?,
                    v: [
                        need(&t, p, "v1_rtt_per_mb")?,
                        need(&t, p, "v2_rtt2_per_mb")?,
                    ],
                    nocache_rtt: need(&t, p, "nocache_rtt")?,
                    files,
                    hit_file_ms: match m.asset.params.get("hit_file_ms") {
                        Some(_) => param_num("asset", &m.asset, "hit_file_ms")?,
                        None => 0.0,
                    },
                })
            }
            "two_phase" => {
                let p = param_str("asset", &m.asset, "network")?;
                let t = toml_table(p, "asset_two_phase")?;
                load_paths(&mut paths, "asset", &m.asset)?;
                let f = param_str("asset", &m.asset, "files")?;
                let files =
                    read_asset_files_two_phase(f, &paths.as_ref().expect("loaded above").1.1)?;
                AssetKind::TwoPhase(AssetTwoPhaseModel {
                    q0: need(&t, p, "q0_ms")?,
                    e0: need(&t, p, "e0_ms")?,
                    r1: need(&t, p, "r1_rtt")?,
                    hit_ms: need(&t, p, "hit_ms")?,
                    iw_mb: need(&t, p, "iw_mb")?,
                    c1: need(&t, p, "c1_rtt")?,
                    c2: need(&t, p, "c2_rtt2")?,
                    s1: need(&t, p, "s1_rtt")?,
                    s2: need(&t, p, "s2_rtt2")?,
                    v0: need(&t, p, "v0_ms_per_mb")?,
                    files,
                })
            }
            k => return Err(refuse("asset", k)),
        };
        let body = match m.body.kind.as_str() {
            "fixed" => BodyKind::Fixed(param_num("body", &m.body, "ms")?),
            "mechanistic" => {
                let p = param_str("body", &m.body, "network")?;
                let t = toml_table(p, "body")?;
                load_paths(&mut paths, "body", &m.body)?;
                BodyKind::Mech(BodyModel {
                    a0: need(&t, p, "a0_ms")?,
                    a_rtt: need(&t, p, "a_rtt")?,
                    b0: need(&t, p, "b0_ms_per_mb")?,
                    b_rtt: need(&t, p, "b_rtt_per_mb")?,
                })
            }
            k => return Err(refuse("body", k)),
        };
        let hit = match &m.hit {
            None => 4.0,
            Some(h) if h.kind == "fixed" => param_num("hit", h, "ms")?,
            Some(h) => return Err(refuse("hit", &h.kind)),
        };
        let u = match m.u.kind.as_str() {
            "fixed" => UKind::Fixed(param_num("u", &m.u, "ms")?),
            "table" => UKind::Table(UTable::load(param_str("u", &m.u, "table")?)?),
            k => return Err(refuse("u", k)),
        };
        Ok(Models {
            work,
            asset,
            body,
            u,
            paths: paths.map(|p| p.1.0),
            rtt: setting.site.iter().map(|s| s.rtt_ms).collect(),
            hit,
            psc: match &m.psc {
                None => None,
                Some(slot) => Some(PscModel::load(slot, setting)?),
            },
            service_scale: setting.service_scale,
            rtt_sigma: setting.rtt_sigma,
        })
    }

    /// Segment-cache hit time at main (ms).
    pub fn hit_ms(&self) -> f64 {
        self.hit
    }

    /// PSC on: the setting needs a [models.psc] slot (never invent sub sizes / pair work).
    pub fn check_psc(&self) -> Result<(), String> {
        match self.psc {
            Some(_) => Ok(()),
            None => Err("psc on (psc_mib > 0): the sim setting needs a [models.psc] slot (table: offset = sim/model/psc_offset.csv, sub_bytes = sim/model/psc_sub_bytes.csv, sub_ratio)".into()),
        }
    }

    /// Bytes of the sub stored under `key` (cut of `full`): measured per key, else sub_ratio x the
    /// full's response bytes.
    pub fn psc_sub_bytes(&self, key: &str, full: &str) -> u64 {
        let p = self.psc.as_ref().expect("check_psc first");
        if let Some(b) = p.fixed_sub {
            return b;
        }
        if let Some(&b) = p.sub.get(key) {
            return b;
        }
        let full_bytes = self
            .paths
            .as_ref()
            .and_then(|m| m.get(full))
            .map_or(0, |a| a.resp_bytes);
        (full_bytes as f64 * p.sub_ratio).round() as u64
    }

    /// Times of the real request `full` rendered as a PSC pair / rebuild on `site` (see the module
    /// doc); same draw key as its plain render. Work falls back to the plain full model (x the psc
    /// offset) when a features row is missing; the bool says so.
    pub fn draw_psc(
        &self,
        full: &str,
        job: &PscJob,
        key: u64,
        site: usize,
        seeds: &Seeds,
    ) -> (Drawn, bool) {
        let mut d = self.draw_keyed(full, key, site, seeds);
        let mut fallback = false;
        if let WorkKind::Sampled(w) = &self.work {
            let st = match job.kind {
                PscRender::Rebuild if w.rows.contains_key(&job.render) => {
                    Some(w.stages_ms(&job.render, site))
                }
                PscRender::Pair => {
                    let sub = with_count(full, &job.k.to_string());
                    w.rows.get(&sub).map(|xs| {
                        let mut st = w.stages_ms(full, site);
                        let sf = w.rows[full][w.seg_frac];
                        let m = &w.site_stages[site][2];
                        st[2] += (m.a + m.betas.iter().map(|(i, b)| b * xs[*i]).sum::<f64>())
                            * m.factor
                            * sf
                            * 1000.0;
                        st
                    })
                }
                PscRender::Rebuild => None,
            };
            let st = st.unwrap_or_else(|| {
                fallback = true;
                w.stages_ms(full, site)
            });
            let mean: f64 = st.iter().sum();
            let mut rng = seeds.keyed("work", key);
            let p = self.psc.as_ref().expect("check_psc first");
            let off = p.offset(job.kind.name(), &w.site_tier[site], full);
            let ratio = off * w.residuals[w.site_residual[site]].draw(&mut rng);
            let scaled = match self.service_scale {
                Some(s) => mean * ratio * s,
                None => mean * ratio,
            };
            d.times.work = from_ms(scaled);
            d.stage_frac = if mean > 0.0 {
                st.map(|x| x / mean)
            } else {
                [0.0; 3]
            };
        }
        if let BodyKind::Mech(b) = &self.body {
            // the sub crosses the network once: a rebuild pushes it with the job (request leg), a pair's
            // reply carries full + sub and main reads it all before the split (fetch_offload)
            let sub_ms = job.sub_bytes as f64 / 1e6
                * (b.b0 + b.b_rtt * self.rtt[site] * d.times.rtt_mult.unwrap_or(1.0));
            match job.kind {
                PscRender::Rebuild => d.times.push = from_ms(sub_ms),
                PscRender::Pair => d.times.body += from_ms(sub_ms),
            }
        }
        (d, fallback)
    }

    /// Asset-cache support: a mechanistic (with `files`) or two_phase asset slot.
    pub fn check_asset_cache(&self) -> Result<(), String> {
        match &self.asset {
            AssetKind::Mech(a) if a.files.is_some() => Ok(()),
            AssetKind::TwoPhase(_) => Ok(()),
            _ => Err("asset cache on: the asset slot must be 'mechanistic' (with 'files') or 'two_phase' (sim/model/asset_files.csv)".into()),
        }
    }

    /// Asset time (ms) of `path` on `site` through that site's asset cache: hits cost
    /// hit_file_ms / hit_ms, misses pay the fetch and are added (rust_obm CacheIndex = PolicyCache policy).
    /// Returns (ms, hits, misses).
    pub fn asset_cached(
        &self,
        path: &str,
        site: usize,
        key: u64,
        seeds: &Seeds,
        cache: &mut rust_obm::mod_feature::CacheIndex,
    ) -> (f64, u32, u32) {
        let rtt = self.rtt[site] * self.rtt_mult(key, site, seeds).unwrap_or(1.0);
        let (mut ms, hits, misses) = match &self.asset {
            AssetKind::Mech(a) => {
                let files = a.files.as_ref().expect("check_asset_cache first");
                let (mut ms, mut hits, mut misses) = (a.request_ms(rtt), 0, 0);
                for (res, bytes, next) in files.get(path).map(Vec::as_slice).unwrap_or(&[]) {
                    if *next {
                        // next-segment file: fetched during the render -> fills the cache, no asset time
                        if !cache.use_key(res) && (*bytes as usize) <= cache.byte_cap() {
                            cache.insert(res, *bytes as usize);
                        }
                        continue;
                    }
                    if cache.use_key(res) {
                        ms += a.hit_file_ms;
                        hits += 1;
                    } else {
                        ms += a.file_ms(*bytes, rtt);
                        misses += 1;
                        if (*bytes as usize) <= cache.byte_cap() {
                            cache.insert(res, *bytes as usize);
                        }
                    }
                }
                (ms, hits, misses)
            }
            AssetKind::TwoPhase(a) => a.cached_ms(path, rtt, cache),
            AssetKind::Fixed(_) => panic!("check_asset_cache first"),
        };
        if let Some(s) = self.service_scale {
            ms *= s;
        }
        (ms, hits, misses)
    }

    /// Co-location terms per site + the heat terms per machine (D171).
    /// D171 (coloc.csv has b_cpu): b_cpu from coloc.csv [machine, tier], b_gpu / heat_g from machine_busy.csv [machine];
    /// legacy (coloc.csv has beta, D169): beta per site. [[site]] beta / b_cpu / b_gpu / heat_g always win. A missing
    /// cell is an error naming the site (never a silent default); no coloc table = setting.beta for every site.
    pub fn site_coloc(&self, setting: &Setting) -> Result<SiteColocs, String> {
        let (table, busy) = match &self.work {
            WorkKind::Sampled(w) => (w.coloc.as_ref(), w.busy.as_ref()),
            WorkKind::Fixed(_) => (None, None),
        };
        let v = setting
            .site
            .iter()
            .map(|s| {
                let t = tier(&s.decode, &s.render);
                let cell = |p: &str, c: &ColocTable| {
                    c.m.get(&(s.machine.clone(), t.clone())).copied().ok_or(format!(
                        "{p}: no co-location value for machine '{}' tier '{t}' (site '{}'): measure it, or set it in its [[site]] (D169 / D171)",
                        s.machine, s.name
                    ))
                };
                let mut c = SiteColoc::default();
                match (table, busy) {
                    (Some((p, ct)), Some((bp, bm))) => {
                        c.b_cpu = match s.b_cpu {
                            Some(b) => b,
                            None => cell(p, ct)?,
                        };
                        let mb = bm.get(&s.machine);
                        let need = |o: Option<f64>, f: fn(&MachineBusy) -> f64| -> Result<f64, String> {
                            match (o, mb) {
                                (Some(v), _) => Ok(v),
                                (None, Some(m)) => Ok(f(m)),
                                (None, None) => Err(format!(
                                    "{bp}: no machine '{}' (site '{}'): measure it, or set b_gpu / heat_g in its [[site]] (D171)",
                                    s.machine, s.name
                                )),
                            }
                        };
                        c.b_gpu = need(s.b_gpu, |m| m.b_gpu)?;
                        c.heat_g = need(s.heat_g, |m| m.heat_g)?;
                        c.beta = s.beta.unwrap_or(0.0);
                    }
                    (Some((p, ct)), None) => {
                        c.beta = match s.beta {
                            Some(b) => b,
                            None => cell(p, ct)?,
                        };
                    }
                    _ => c.beta = s.beta.unwrap_or(setting.beta),
                }
                Ok(c)
            })
            .collect::<Result<Vec<_>, String>>()?;
        Ok((v, busy.map(|(_, m)| m.clone())))
    }

    /// The loaded tables know `path` (a pushed render of an unknown path would invent times).
    pub fn knows(&self, path: &str) -> bool {
        let in_work = match &self.work {
            WorkKind::Sampled(w) => w.rows.contains_key(path),
            WorkKind::Fixed(_) => true,
        };
        in_work && self.paths.as_ref().is_none_or(|p| p.contains_key(path))
    }

    /// Every seq path must be known to the loaded tables (else the sim would invent times).
    pub fn check_paths(&self, reqs: &[SeqReq]) -> Result<(), String> {
        let mut missing: Vec<&str> = vec![];
        for r in reqs {
            let in_work = match &self.work {
                WorkKind::Sampled(w) => w.rows.contains_key(&r.path),
                WorkKind::Fixed(_) => true,
            };
            let in_paths = self.paths.as_ref().is_none_or(|p| p.contains_key(&r.path));
            if (!in_work || !in_paths) && !missing.contains(&r.path.as_str()) {
                missing.push(&r.path);
            }
        }
        if missing.is_empty() {
            Ok(())
        } else {
            Err(format!(
                "{} seq path(s) not in the model tables, e.g. {}",
                missing.len(),
                missing[..missing.len().min(3)].join(" ; ")
            ))
        }
    }

    /// Times of request `req` on site `site` (keyed draws: same request -> same draws).
    pub fn draw(&self, req: &SeqReq, site: usize, seeds: &Seeds) -> Drawn {
        self.draw_keyed(&req.path, req.idx, site, seeds)
    }

    /// Times of a render of `path` on `site` with draw key `key` (seq jobs: req_idx; pushed jobs:
    /// [`pushed_key`]).
    pub fn draw_keyed(&self, path: &str, key: u64, site: usize, seeds: &Seeds) -> Drawn {
        let rtt0 = self.rtt[site];
        let rtt_mult = self.rtt_mult(key, site, seeds);
        let rtt = rtt0 * rtt_mult.unwrap_or(1.0);
        let pa = self.paths.as_ref().map(|p| p[path]);
        let (work, stage_frac) = match &self.work {
            WorkKind::Fixed(ms) => (*ms, [0.0; 3]),
            WorkKind::Sampled(w) => {
                let st = w.stages_ms(path, site);
                let mean: f64 = st.iter().sum();
                let mut rng = seeds.keyed("work", key);
                let ratio =
                    w.offset(path, site) * w.residuals[w.site_residual[site]].draw(&mut rng);
                let frac = if mean > 0.0 {
                    st.map(|x| x / mean)
                } else {
                    [0.0; 3]
                };
                (mean * ratio, frac)
            }
        };
        let asset = match &self.asset {
            AssetKind::Fixed(ms) => *ms,
            AssetKind::Mech(a) => {
                let p = pa.expect("paths loaded with the asset slot");
                a.request_ms(rtt)
                    + a.nocache_rtt * rtt
                    + p.n_files * (a.e0 + a.r * rtt)
                    + p.video_mb * a.video_ms_per_mb(rtt)
            }
            AssetKind::TwoPhase(a) => {
                let p = pa.expect("paths loaded with the asset slot");
                a.nocache_ms(path, p.n_dup, rtt)
            }
        };
        let body = match &self.body {
            BodyKind::Fixed(ms) => *ms,
            BodyKind::Mech(b) => {
                let p = pa.expect("paths loaded with the body slot");
                (b.a0 + b.a_rtt * rtt) + (b.b0 + b.b_rtt * rtt) * (p.resp_bytes as f64 / 1e6)
            }
        };
        let u = match &self.u {
            UKind::Fixed(ms) => *ms,
            UKind::Table(t) => t.at(rtt0, uniform(&mut seeds.keyed("u", key))),
        };
        let (work, asset) = match self.service_scale {
            Some(s) => (work * s, asset * s),
            None => (work, asset),
        };
        Drawn {
            times: JobTimes {
                asset: from_ms(asset),
                work: from_ms(work),
                u: from_ms(u),
                body: from_ms(body),
                hit: 0,
                push: 0,
                rtt_mult,
            },
            stage_frac,
            size_bytes: pa.map_or(0, |p| p.resp_bytes),
        }
    }
}

/// Draw key of a pushed job (D175 Q4): FNV-1a of (target path, issue idx) with the top bit set,
/// so it never equals a seq req_idx (< 2^63) and the same push gets the same draws in every run.
pub fn pushed_key(path: &str, issue: u64) -> u64 {
    let mut h: u64 = 0xcbf2_9ce4_8422_2325;
    for b in path.as_bytes().iter().chain(&issue.to_le_bytes()) {
        h ^= *b as u64;
        h = h.wrapping_mul(0x0100_0000_01b3);
    }
    h | (1 << 63)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn psc_offset_prefers_show_row_then_kind_tier_then_one() {
        let k = |a: &str, b: &str, c: &str| (a.to_string(), b.to_string(), c.to_string());
        let p = PscModel {
            offsets: HashMap::from([
                (k("rebuild", "gpu", ""), 0.9),
                (k("rebuild", "gpu", "forecast.json"), 0.8),
            ]),
            sub: HashMap::new(),
            fixed_sub: None,
            sub_ratio: 1.0,
        };
        let fc = "/offload/show/forecast.json/0/10/1280/720/v/l/3/a|b";
        let fo = "/offload/show/forest720.json/0/10/1280/720/v/l/3/a|b";
        assert_eq!(p.offset("rebuild", "gpu", fc), 0.8);
        assert_eq!(p.offset("rebuild", "gpu", fo), 0.9);
        assert_eq!(p.offset("pair", "gpu", fc), 1.0);
    }

    #[test]
    fn pushed_key_is_stable_and_apart_from_seq_keys() {
        let k = pushed_key("/p/a", 7);
        assert_eq!(k, pushed_key("/p/a", 7));
        assert_ne!(k, pushed_key("/p/a", 8));
        assert_ne!(k, pushed_key("/p/b", 7));
        assert!(k >= 1 << 63);
    }

    #[test]
    fn interp_clamps_and_is_linear() {
        let xs = [0.0, 0.5, 1.0];
        let ys = [1.0, 2.0, 4.0];
        assert_eq!(interp(-1.0, &xs, &ys), 1.0);
        assert_eq!(interp(0.25, &xs, &ys), 1.5);
        assert_eq!(interp(0.75, &xs, &ys), 3.0);
        assert_eq!(interp(2.0, &xs, &ys), 4.0);
    }

    #[test]
    fn path_parts_follow_sim_train() {
        let p = "/offload/show/f1.json/60/70/1280/720/race/landscape/4/race|race/driver|Sam";
        assert_eq!(
            path_layout(p),
            "1280/720/race/landscape/4/race|race/driver|Sam"
        );
        assert_eq!(path_view(p), "race");
        assert_eq!(path_layout("/p/a"), "");
        assert_eq!(path_view("/p/a"), "");
    }

    #[test]
    fn tiers_follow_sim_train() {
        assert_eq!(tier("gpu", "gpu"), "gpu");
        assert_eq!(tier("gpu", "llvmpipe"), "llvm");
        assert_eq!(tier("cpu", "cpu"), "cpudec_cpu");
    }

    #[test]
    fn rtt_sigma_one_keyed_draw_per_request_site() {
        let base = "name = \"t\"\n[[site]]\nname = \"s1\"\nhost = \"h1\"\nrtt_ms = 30.0\ndecode = \"gpu\"\nrender = \"gpu\"\nencode = \"gpu\"\ncpus = 4\nmachine = \"om\"\n[models.work]\nkind = \"fixed\"\nms = 1000.0\n[models.asset]\nkind = \"fixed\"\nms = 500.0\n[models.u]\nkind = \"fixed\"\nms = 100.0\n[models.body]\nkind = \"fixed\"\nms = 200.0\n";
        let off: Setting = toml::from_str(base).unwrap();
        assert!(!toml::to_string(&off).unwrap().contains("rtt_sigma"));
        let zero: Setting = toml::from_str(&format!("rtt_sigma = 0.0\n{base}")).unwrap();
        let on: Setting = toml::from_str(&format!("rtt_sigma = 0.1\n{base}")).unwrap();
        assert!(on.validate().is_ok());
        let bad: Setting = toml::from_str(&format!("rtt_sigma = -0.1\n{base}")).unwrap();
        assert!(bad.validate().is_err());
        let seeds = Seeds::new(7);
        let (m_off, m_zero, m_on) = (
            Models::new(&off).unwrap(),
            Models::new(&zero).unwrap(),
            Models::new(&on).unwrap(),
        );
        assert_eq!(m_off.rtt_mult(3, 0, &seeds), None);
        assert_eq!(m_zero.rtt_mult(3, 0, &seeds), None);
        assert_eq!(m_off.draw_keyed("/p", 3, 0, &seeds).times.rtt_mult, None);
        // CRN: same (key, site) -> same multiplier; different key / site -> different
        let a = m_on.rtt_mult(3, 0, &seeds).unwrap();
        assert_eq!(Some(a), m_on.rtt_mult(3, 0, &Seeds::new(7)));
        assert_ne!(Some(a), m_on.rtt_mult(4, 0, &seeds));
        assert_ne!(Some(a), m_on.rtt_mult(3, 1, &seeds));
        assert_eq!(m_on.draw_keyed("/p", 3, 0, &seeds).times.rtt_mult, Some(a));
        // N(0, 0.1): mean ~1, sd ~0.1, clipped to 1 +- 0.3
        let v: Vec<f64> = (0..20000)
            .map(|k| m_on.rtt_mult(k, 0, &seeds).unwrap())
            .collect();
        let mean = v.iter().sum::<f64>() / v.len() as f64;
        let sd = (v.iter().map(|x| (x - mean).powi(2)).sum::<f64>() / v.len() as f64).sqrt();
        assert!((mean - 1.0).abs() < 0.003, "{mean}");
        assert!((sd - 0.1).abs() < 0.003, "{sd}");
        assert!(v.iter().all(|x| (0.7 - 1e-12..=1.3 + 1e-12).contains(x)));
        assert_eq!(crate::engine::leg(1000, None), 1000);
        assert_eq!(crate::engine::leg(1000, Some(1.1)), 1100);
    }

    #[test]
    fn service_scale_scales_work_and_asset_not_u_or_body() {
        let base_toml = r#"
name = "t"
[[site]]
name = "s1"
host = "h1"
rtt_ms = 30.0
decode = "gpu"
render = "gpu"
encode = "gpu"
cpus = 4
machine = "om"
[models.work]
kind = "fixed"
ms = 1000.0
[models.asset]
kind = "fixed"
ms = 500.0
[models.u]
kind = "fixed"
ms = 100.0
[models.body]
kind = "fixed"
ms = 200.0
"#;
        let s_none: Setting = toml::from_str(base_toml).unwrap();
        assert!(s_none.validate().is_ok());
        assert_eq!(s_none.service_scale, None);
        // absent service_scale must not serialize into resolved.toml
        assert!(!toml::to_string(&s_none).unwrap().contains("service_scale"));

        let s_hi: Setting = toml::from_str(&format!("service_scale = 1.01\n{base_toml}")).unwrap();
        assert!(s_hi.validate().is_ok());
        let s_bad: Setting = toml::from_str(&format!("service_scale = 0.0\n{base_toml}")).unwrap();
        assert!(s_bad.validate().is_err());

        let m_none = Models::new(&s_none).unwrap();
        let m_hi = Models::new(&s_hi).unwrap();
        let seeds = Seeds::new(1);
        let d0 = m_none.draw_keyed("/p", 0, 0, &seeds);
        let d1 = m_hi.draw_keyed("/p", 0, 0, &seeds);
        assert_eq!(d0.times.work, from_ms(1000.0));
        assert_eq!(d1.times.work, from_ms(1010.0));
        assert_eq!(d0.times.asset, from_ms(500.0));
        assert_eq!(d1.times.asset, from_ms(505.0));
        assert_eq!(d1.times.u, d0.times.u);
        assert_eq!(d1.times.body, d0.times.body);
    }

    #[test]
    fn two_phase_asset_parallel_max_and_rtt_independent_alfu_floor() {
        let m = AssetTwoPhaseModel {
            q0: 50.0,
            e0: 5.0,
            r1: 2.0,
            hit_ms: 4.0,
            iw_mb: 0.0146,
            c1: 0.5,
            c2: 0.0,
            s1: 4.0,
            s2: 0.0,
            v0: 10.0,
            files: HashMap::from([(
                "/p".to_string(),
                (
                    2,
                    vec![
                        TwoPhaseFile {
                            resource: "/shows/a.json".into(),
                            bytes: 2000,
                            next: false,
                            phase: 1,
                            track: 0,
                        },
                        TwoPhaseFile {
                            resource: "/t0/big.h264".into(),
                            bytes: 4_000_000,
                            next: false,
                            phase: 2,
                            track: 0,
                        },
                        TwoPhaseFile {
                            resource: "/t1/small.png".into(),
                            bytes: 200_000,
                            next: false,
                            phase: 2,
                            track: 1,
                        },
                        TwoPhaseFile {
                            resource: "/t1/lazy.png".into(),
                            bytes: 200_000,
                            next: false,
                            phase: 3,
                            track: 0,
                        },
                    ],
                ),
            )]),
        };
        // No-cache: q0 + 1*p1 + max(t0, t1); t0 (4 MB) dominates t1 (0.2 MB), lazy excluded
        let d = 60.0;
        let expected = 50.0 + (5.0 + 2.0 * d) + m.file_ms(4_000_000, d);
        assert!((m.nocache_ms("/p", 0.0, d) - expected).abs() < 1e-9);

        // Cached: first call misses all 3 non-lazy files and fills cache; second call hits all 3 ->
        // time = q0 + 1*hit_ms (p1) + max(1*hit_ms, 1*hit_ms) (p2) = 58 ms, INDEPENDENT of RTT!
        let mut cache = rust_obm::mod_feature::CacheIndex::new(
            10 << 20,
            rust_obm::mod_feature::CachePolicy::Lfu,
        );
        let (ms1, h1, miss1) = m.cached_ms("/p", 60.0, &mut cache);
        assert_eq!((h1, miss1), (0, 3));
        assert!((ms1 - expected).abs() < 1e-9);

        let (ms2_30, h2, miss2) = m.cached_ms("/p", 30.0, &mut cache);
        let (ms2_60, _, _) = m.cached_ms("/p", 60.0, &mut cache);
        assert_eq!((h2, miss2), (3, 0));
        assert!((ms2_30 - 58.0).abs() < 1e-9);
        assert!((ms2_60 - 58.0).abs() < 1e-9);
    }
}
