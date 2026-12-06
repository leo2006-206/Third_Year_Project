//! The main server's state and everything that builds it at startup: the cluster CSV (offload
//! sites), the load balancer builders (cost model / lookup table / ACO seed), and the features
//! from their env vars (segment cache, coalescing, prefetch). All of it runs once, before the
//! server accepts a connection; the request path is in lib_segment.rs and main_server.rs.

use std::io;
use std::path::Path;
use std::sync::Arc;

use rust_obm::cost_lookup::CostLookup;
use rust_obm::cost_predict::CostPredictor;
use rust_obm::mod_feature::{
    BinCache, CachePolicy, Coalescer, CutTable, MergedPrefetch, PolicyCache, PscPolicy,
    SegmentCache,
};
use rust_obm::mod_load_balancer::base_balancer::{LoadBalancer, LoadBalancerPolicy};
use rust_obm::mod_load_balancer::config::{Config, Decode, Encode, Render};
use rust_obm::mod_load_balancer::{
    CompleteDecision, CompleteDetail, DEFAULT_ACO_SEED, OffloadSite, PolicyConfig, PolicyKind,
    PolicyLB, SelectDecision, SelectDetail, build_policy,
};

pub use rust_obm::mod_load_balancer::CONST_WORK_S;

use crate::lib_util as util;

/// [Dishonest / I/O Boundary Driver]
/// Reads a cluster endpoint CSV (e.g. servers_container/cluster_endpoint.csv) into offload sites.
pub fn load_cluster_csv(path: impl AsRef<Path>) -> io::Result<Vec<OffloadSite>> {
    let path = path.as_ref();
    let text = std::fs::read_to_string(path)?;
    parse_cluster_csv(&text).map_err(|e| io::Error::other(format!("{}: {e}", path.display())))
}

/// [Honest / Pure Domain Logic]
/// Parses cluster endpoint CSV text into offload sites. Lines starting with '#' and blank lines
/// are skipped; the first remaining line is the header. Required columns: ip, port, decoding,
/// composition, encoding (any extra columns are kept in the name only).
/// endpoint = "{ip}:{port}", name = "{col}={value}" for every column joined by '_'
/// (e.g. "id=1_ip=obm-offload-1_port=7010_decoding=gpu_composition=gpu_encoding=cpu").
pub fn parse_cluster_csv(text: &str) -> Result<Vec<OffloadSite>, String> {
    let mut lines = text
        .lines()
        .enumerate()
        .map(|(i, l)| (i + 1, l.trim()))
        .filter(|(_, l)| !l.is_empty() && !l.starts_with('#'));

    let (_, header_line) = lines.next().ok_or("no header line")?;
    let header: Vec<&str> = header_line.split(',').map(str::trim).collect();
    let col = |name: &str| {
        header
            .iter()
            .position(|h| *h == name)
            .ok_or(format!("missing column '{name}'"))
    };
    let (ip, port, decoding, composition, encoding) = (
        col("ip")?,
        col("port")?,
        col("decoding")?,
        col("composition")?,
        col("encoding")?,
    );

    let mut sites = Vec::new();
    for (line_no, line) in lines {
        let row: Vec<&str> = line.split(',').map(str::trim).collect();
        if row.len() != header.len() {
            return Err(format!(
                "line {line_no}: expected {} fields, got {}",
                header.len(),
                row.len()
            ));
        }
        let err = |what: &str, value: &str| format!("line {line_no}: invalid {what} '{value}'");

        let decode = match row[decoding] {
            "cpu" => Decode::Cpu,
            "gpu" => Decode::Gpu,
            v => return Err(err("decoding", v)),
        };
        let render = match row[composition] {
            "cpu" => Render::Cpu,
            "llvmpipe" => Render::Llvmpipe,
            "gpu" => Render::Gpu,
            v => return Err(err("composition", v)),
        };
        let encode = match row[encoding] {
            "cpu" => Encode::Cpu,
            "gpu" => Encode::Gpu,
            v => return Err(err("encoding", v)),
        };
        row[port]
            .parse::<u16>()
            .map_err(|_| err("port", row[port]))?;

        let name = header
            .iter()
            .zip(&row)
            .map(|(h, v)| format!("{h}={v}"))
            .collect::<Vec<_>>()
            .join("_");

        sites.push(OffloadSite::new(
            format!("{}:{}", row[ip], row[port]),
            name,
            Config::new(decode, render, encode),
        ));
    }

    if sites.is_empty() {
        return Err("no offload sites".into());
    }
    Ok(sites)
}

/// [Dishonest I/O] ACO's random seed: OBM_ACO_SEED, default 2026 (same as the sequences)
pub fn aco_seed() -> u64 {
    std::env::var("OBM_ACO_SEED")
        .ok()
        .and_then(|v| v.parse().ok())
        .unwrap_or(DEFAULT_ACO_SEED)
}

/// [Dishonest I/O] Loads the work lookup table from OBM_COST_LOOKUP
/// (default /app/stat_predict/lookup.csv, baked into the main server image)
pub fn load_cost_lookup() -> io::Result<CostLookup> {
    let csv = std::env::var("OBM_COST_LOOKUP")
        .unwrap_or_else(|_| "/app/stat_predict/lookup.csv".to_string());
    CostLookup::load(&csv)
        .map_err(|e| io::Error::new(e.kind(), format!("MCT: can't load lookup table {csv}: {e}")))
}

/// [Dishonest I/O] Loads the cost model from OBM_COST_COEF / OBM_COST_FEATURES
/// (default /app/stat_predict/{coef,features}.csv, baked into the main server image)
pub fn load_cost_model() -> io::Result<CostPredictor> {
    let coef =
        std::env::var("OBM_COST_COEF").unwrap_or_else(|_| "/app/stat_predict/coef.csv".to_string());
    let features = std::env::var("OBM_COST_FEATURES")
        .unwrap_or_else(|_| "/app/stat_predict/features.csv".to_string());
    CostPredictor::load(&coef, &features).map_err(|e| {
        io::Error::new(
            e.kind(),
            format!("MCT: can't load cost model {coef}, {features}: {e}"),
        )
    })
}

/// Everything the main server shares across connections for its whole life: the load balancer
/// and the optional features (None = off). A new feature is one more field here.
pub struct ServerState<P: LoadBalancerPolicy> {
    pub balancer: LoadBalancer<P>,
    pub segment_cache: Option<SegmentCache>,
    /// in-flight table: a request for a path already rendering waits for that render. Built when
    /// coalescing or prefetch is on (prefetches lead in it even with coalescing off)
    pub coalescer: Option<SegmentCoalescer>,
    /// OBM_COALESCE: real requests may lead in the table (and so merge with each other). Off with
    /// prefetch on: real requests only follow prefetch leaders, never lead
    pub coalesce_real: bool,
    /// merged prefetch ("2 continue" rule), None = off
    pub prefetch: Option<MergedPrefetch>,
    /// partial segment cache, None = off
    pub psc: Option<Psc>,
}

/// Partial segment cache (PSC): the policy (which sub to create / rebuild from), the store of
/// sub segments (own budget, D66) and the cost model it prices cuts with (on `ref_site`, a gpu
/// reference config: machine-neutral unit cost, D68).
pub struct Psc {
    pub policy: PscPolicy,
    pub store: PolicyCache,
    pub mib: usize,
    pub cost: CostPredictor,
    pub ref_site: OffloadSite,
}

impl Psc {
    /// [Honest] Work (s) of `path` on the reference site; None if the model does not know it.
    pub fn cost_s(&self, path: &str) -> Option<f64> {
        predict_any(&self.cost, path, &self.ref_site)
    }

    /// For the startup line, e.g. "50 MiB lfu, step rule start 1 s step 1 s, thr 2, window 600 s, ..."
    pub fn describe(&self) -> String {
        format!(
            "{} MiB {}, {}",
            self.mib,
            self.store.policy(),
            self.policy.describe()
        )
    }
}

/// [Honest] Cost model prediction for any request path: plain / sub '<k>' / rebuild '<k>+<n>'
/// (their own features.csv rows), else a one-pass pair '<k>*<n>' (full + one more encode).
pub fn predict_any(predictor: &CostPredictor, path: &str, site: &OffloadSite) -> Option<f64> {
    predictor.predict_any(path, site)
}

/// What a coalescing leader hands its followers: the segment body (status 200 only), shared
/// with the leader's own client write and the cache add
pub type SegmentCoalescer = Coalescer<Arc<Vec<u8>>>;

impl<P: LoadBalancerPolicy> ServerState<P> {
    /// [Dishonest I/O] Wraps `balancer` and loads every feature from its env vars, printing
    /// what is on.
    pub fn new(balancer: LoadBalancer<P>) -> io::Result<Self> {
        println!("Load balancer type = {}", balancer.type_name());
        let segment_cache = segment_cache_loader()?;
        match &segment_cache {
            Some(cache) => println!("Segment cache ON: {}", cache.describe()),
            None => println!("Segment cache OFF"),
        }
        let coalesce_real = coalesce_loader()?;
        println!("Coalescing {}", if coalesce_real { "ON" } else { "OFF" });
        let prefetch = prefetch_loader()?;
        match &prefetch {
            Some(p) => println!("Prefetch ON: {}", p.describe()),
            None => println!("Prefetch OFF"),
        }
        let coalescer = (coalesce_real || prefetch.is_some()).then(Coalescer::new);
        let psc = psc_loader()?;
        match &psc {
            Some(p) => println!("PSC ON: {}", p.describe()),
            None => println!("PSC OFF"),
        }
        Ok(Self {
            balancer,
            segment_cache,
            coalescer,
            coalesce_real,
            prefetch,
            psc,
        })
    }
}

/// [Dishonest I/O] The segment cache from env vars, None = off. Either:
/// - single cache: OBM_SEGMENT_CACHE_MIB (unset / 0 = off), OBM_SEGMENT_CACHE_POLICY lru | lfu
///   (default lru), files in OBM_SEGMENT_CACHE_DIR (default /tmp/obm_cache/segment);
/// - cost bins: OBM_BIN_CACHE_LOWER_MIB + OBM_BIN_CACHE_UPPER_MIB (both unset / sum 0 = off; an
///   unset one is 0 MiB), OBM_BIN_CACHE_THRESHOLD_S (default 6.0), files in
///   OBM_BIN_CACHE_DIR/{lower,upper} (default /tmp/obm_cache/bin).
///
/// Both on is an error: they are the same feature. Folders are emptied at start.
pub fn segment_cache_loader() -> io::Result<Option<SegmentCache>> {
    util::refuse_renamed("OBM_SEGMENT_CACHE_MB", "OBM_SEGMENT_CACHE_MIB")?;
    util::refuse_renamed("OBM_BIN_CACHE_LOWER_MB", "OBM_BIN_CACHE_LOWER_MIB")?;
    util::refuse_renamed("OBM_BIN_CACHE_UPPER_MB", "OBM_BIN_CACHE_UPPER_MIB")?;
    let single_mib = util::env_parse::<usize>("OBM_SEGMENT_CACHE_MIB")?.unwrap_or(0);
    let lower_mib = util::env_parse::<usize>("OBM_BIN_CACHE_LOWER_MIB")?.unwrap_or(0);
    let upper_mib = util::env_parse::<usize>("OBM_BIN_CACHE_UPPER_MIB")?.unwrap_or(0);
    let bin_on = lower_mib + upper_mib > 0;

    match (single_mib > 0, bin_on) {
        (false, false) => Ok(None),
        (true, true) => Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "OBM_SEGMENT_CACHE_MIB and OBM_BIN_CACHE_*_MIB are both set: they are the same \
             feature (segment cache), set only one",
        )),
        (true, false) => {
            let dir = std::env::var("OBM_SEGMENT_CACHE_DIR")
                .unwrap_or_else(|_| "/tmp/obm_cache/segment".to_string());
            let policy = util::env_parse::<CachePolicy>("OBM_SEGMENT_CACHE_POLICY")?
                .unwrap_or(CachePolicy::Lru);
            let cache = PolicyCache::new(&dir, single_mib << 20, policy)
                .map_err(|e| io::Error::new(e.kind(), format!("segment cache dir {dir}: {e}")))?;
            Ok(Some(SegmentCache::Single {
                cache,
                mib: single_mib,
            }))
        }
        (false, true) => {
            let threshold_s = util::env_parse::<f64>("OBM_BIN_CACHE_THRESHOLD_S")?.unwrap_or(6.0);
            let policy =
                util::env_parse::<CachePolicy>("OBM_BIN_CACHE_POLICY")?.unwrap_or(CachePolicy::Lru);
            let dir = std::env::var("OBM_BIN_CACHE_DIR")
                .unwrap_or_else(|_| "/tmp/obm_cache/bin".to_string());
            let dir = Path::new(&dir);
            let cache = BinCache::new(
                dir.join("lower"),
                dir.join("upper"),
                lower_mib << 20,
                upper_mib << 20,
                threshold_s,
                policy,
            )
            .map_err(|e| io::Error::new(e.kind(), format!("bin cache {}: {e}", dir.display())))?;
            Ok(Some(SegmentCache::Bin {
                cache,
                lower_mib,
                upper_mib,
                threshold_s,
            }))
        }
    }
}

/// [Dishonest I/O] Request coalescing from OBM_COALESCE: 1 = on, unset / 0 = off, anything else
/// is an error. Independent of the segment cache and prefetch (any combination can be on).
pub fn coalesce_loader() -> io::Result<bool> {
    env_switch("OBM_COALESCE")
}

/// [Dishonest I/O] Merged prefetch from OBM_PREFETCH (1 = on, unset / 0 = off),
/// OBM_PREFETCH_WINDOW_S (default 30: k-1 and k within it -> prefetch k+1) and
/// OBM_PREFETCH_HOLD_S (default 30: a finished prefetch stays readable this long). Independent of
/// the segment cache and coalescing.
pub fn prefetch_loader() -> io::Result<Option<MergedPrefetch>> {
    if !env_switch("OBM_PREFETCH")? {
        return Ok(None);
    }
    let window_s = util::env_parse::<f64>("OBM_PREFETCH_WINDOW_S")?.unwrap_or(30.0);
    let hold_s = util::env_parse::<f64>("OBM_PREFETCH_HOLD_S")?.unwrap_or(30.0);
    let hold = std::time::Duration::try_from_secs_f64(hold_s)
        .ok()
        .filter(|_| window_s.is_finite() && window_s >= 0.0)
        .ok_or_else(|| {
            io::Error::new(
                io::ErrorKind::InvalidInput,
                format!(
                    "OBM_PREFETCH_WINDOW_S={window_s} / OBM_PREFETCH_HOLD_S={hold_s}: expected >= 0"
                ),
            )
        })?;
    Ok(Some(MergedPrefetch::new(window_s, hold)))
}

/// [Dishonest I/O] Partial segment cache from env vars, None = off:
/// OBM_PSC_MIB (store budget MiB; unset / 0 = off), step rule (D108): OBM_PSC_HEAVY_S (REQUIRED when
/// on, no default: the target cut starts at the first cut saving at least this, s per reuse, > 0)
/// and OBM_PSC_STEP_S (REQUIRED when on: a bigger cut only if it saves at least this much more),
/// OBM_PSC_THR (default 2 requests in the window), OBM_PSC_WINDOW_S (default 600),
/// OBM_PSC_POLICY (lru | lfu, default lfu), OBM_PSC_DIR
/// (default /tmp/obm_cache/psc, emptied at start), OBM_PSC_CUTS (default
/// /app/stat_predict/psc_cuts.csv), cost model from OBM_COST_COEF / OBM_COST_FEATURES.
pub fn psc_loader() -> io::Result<Option<Psc>> {
    util::refuse_renamed("OBM_PSC_MB", "OBM_PSC_MIB")?;
    let mib = util::env_parse::<usize>("OBM_PSC_MIB")?.unwrap_or(0);
    if mib == 0 {
        return Ok(None);
    }
    let invalid = |msg: String| io::Error::new(io::ErrorKind::InvalidInput, msg);
    let heavy_s = util::env_parse::<f64>("OBM_PSC_HEAVY_S")?.ok_or_else(|| {
        invalid("OBM_PSC_MIB is set: OBM_PSC_HEAVY_S is required (e.g. 0.5, 1, 2)".into())
    })?;
    if !heavy_s.is_finite() || heavy_s <= 0.0 {
        return Err(invalid(format!("OBM_PSC_HEAVY_S={heavy_s}: expected > 0")));
    }
    let step_s = util::env_parse::<f64>("OBM_PSC_STEP_S")?
        .ok_or_else(|| invalid("OBM_PSC_MIB is set: OBM_PSC_STEP_S is required (e.g. 1)".into()))?;
    if !step_s.is_finite() || step_s <= 0.0 {
        return Err(invalid(format!("OBM_PSC_STEP_S={step_s}: expected > 0")));
    }
    if std::env::var_os("OBM_PSC_PICK").is_some() {
        return Err(invalid(
            "OBM_PSC_PICK was removed (11-10, D108): the cut is chosen by the step rule \
             (OBM_PSC_HEAVY_S start + OBM_PSC_STEP_S): unset OBM_PSC_PICK"
                .into(),
        ));
    }
    let thr = util::env_parse::<usize>("OBM_PSC_THR")?.unwrap_or(2);
    if thr == 0 {
        return Err(invalid("OBM_PSC_THR=0: expected >= 1".into()));
    }
    let window_s = util::env_parse::<f64>("OBM_PSC_WINDOW_S")?.unwrap_or(600.0);
    if !window_s.is_finite() || window_s <= 0.0 {
        return Err(invalid(format!(
            "OBM_PSC_WINDOW_S={window_s}: expected > 0"
        )));
    }
    let policy = util::env_parse::<CachePolicy>("OBM_PSC_POLICY")?.unwrap_or(CachePolicy::Lfu);
    let dir = std::env::var("OBM_PSC_DIR").unwrap_or_else(|_| "/tmp/obm_cache/psc".to_string());
    let cuts = std::env::var("OBM_PSC_CUTS")
        .unwrap_or_else(|_| "/app/stat_predict/psc_cuts.csv".to_string());
    let table = CutTable::load(&cuts)
        .map_err(|e| io::Error::new(e.kind(), format!("PSC cut table {cuts}: {e}")))?;
    let store = PolicyCache::new(&dir, mib << 20, policy)
        .map_err(|e| io::Error::new(e.kind(), format!("PSC store dir {dir}: {e}")))?;
    Ok(Some(Psc {
        policy: PscPolicy::new(table, heavy_s, step_s, thr, window_s),
        store,
        mib,
        cost: load_cost_model()?,
        ref_site: OffloadSite::new(
            "psc-ref:0",
            "psc-ref",
            Config::new(Decode::Gpu, Render::Gpu, Encode::Cpu),
        ),
    }))
}

/// [Dishonest I/O] A 0/1 switch: 1 = on, unset / 0 = off, anything else is an error.
fn env_switch(name: &str) -> io::Result<bool> {
    match util::env_parse::<u8>(name)? {
        None | Some(0) => Ok(false),
        Some(1) => Ok(true),
        Some(other) => Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            format!("{name}={other}: expected 0 or 1"),
        )),
    }
}

// ---- Load balancer env / path IO and decision log formatting (pure policy builders live in
// rust_obm::mod_load_balancer::builder).

/// [Dishonest I/O] OBM_MCT_FALLBACK=1 turns on the ESCE fallback (mct / aco); default off = the
/// pure policy for the experiments
fn mct_fallback() -> bool {
    std::env::var("OBM_MCT_FALLBACK").is_ok_and(|v| v == "1")
}

fn on_off(b: bool) -> &'static str {
    if b { "on" } else { "off" }
}

// "-" for a missing value in the log
fn fmt_opt(v: Option<f64>, digits: usize) -> String {
    v.map_or_else(|| "-".to_string(), |v| format!("{v:.digits$}"))
}

/// [Honest] Startup banner line printed by main_server for the chosen policy config (None for
/// policies that log no startup banner: rr, iwrr, esce, throttled, throttled2).
pub fn format_policy_startup(config: &PolicyConfig) -> Option<String> {
    match config.kind {
        PolicyKind::Rr
        | PolicyKind::Iwrr
        | PolicyKind::Esce
        | PolicyKind::Throttled
        | PolicyKind::Throttled2 => None,
        PolicyKind::Mct => Some(format!(
            "MCT: {} paths, fallback {}",
            config.cost_model.as_ref()?.len(),
            on_off(config.fallback)
        )),
        PolicyKind::MctLookup => Some(format!(
            "MCT: lookup {} (config, path) rows, cost model {} paths for the rest",
            config.cost_lookup.as_ref()?.len(),
            config.cost_model.as_ref()?.len()
        )),
        PolicyKind::MctConst => Some(format!("MCT: constant work {} s", config.const_work_s)),
        PolicyKind::MctConstFlat => Some(format!(
            "MCT: constant work {} s, flat prior (factor 1.0, network 1.0 s)",
            config.const_work_s
        )),
        PolicyKind::Aco => Some(format!(
            "ACO: {} paths, fallback {}, seed {}",
            config.cost_model.as_ref()?.len(),
            on_off(config.fallback),
            config.aco_seed
        )),
        PolicyKind::AcoConst => Some(format!(
            "ACO: constant work {} s, seed {}",
            config.const_work_s, config.aco_seed
        )),
    }
}

/// [Honest] Formats a policy's `select` decision into today's exact main-server log lines
/// (empty for policies that log no per-request decisions).
pub fn format_select_log(decision: &SelectDecision) -> Vec<String> {
    let path = decision.path.as_deref().unwrap_or("-");
    match &decision.detail {
        SelectDetail::Simple { .. } => Vec::new(),
        SelectDetail::Mct(d) => {
            let mut lines = Vec::with_capacity(d.lookup_misses.len() + 1);
            for site in &d.lookup_misses {
                lines.push(format!("mct_lookup miss site={site} path={path}"));
            }
            let est = d
                .estimates
                .iter()
                .map(|e| format!("{}:{:.1}", e.site, e.finish_s))
                .collect::<Vec<_>>()
                .join(" ");
            lines.push(format!(
                "mct select path={path} pick={} est=[{est}] cost={:.1} work={} fallback={}",
                d.pick,
                d.cost_s,
                fmt_opt(d.work_s, 1),
                u8::from(d.fallback),
            ));
            lines
        }
        SelectDetail::Aco(d) => {
            let scores = d
                .scores
                .iter()
                .map(|s| format!("{}:{:.1}/{:.2}/{:.2}", s.site, s.finish_s, s.tau, s.prob))
                .collect::<Vec<_>>()
                .join(" ");
            vec![format!(
                "aco select path={path} pick={} est/tau/p=[{scores}] cost={:.1} work={} fallback={}",
                d.pick,
                d.cost_s,
                fmt_opt(d.work_s, 1),
                u8::from(d.fallback),
            )]
        }
    }
}

/// [Honest] Formats a policy's `complete` decision into today's exact main-server log line
/// (None for policies that log no per-request decisions).
pub fn format_complete_log(decision: &CompleteDecision) -> Option<String> {
    match &decision.detail {
        CompleteDetail::Simple { .. } => None,
        CompleteDetail::Mct(d) => Some(format!(
            "mct done   site={} cost={:.1} work={} t_work={} t_net={} ratio={} f={:.3} n={:.3} makespan={:.1}",
            d.site,
            d.cost_s,
            fmt_opt(d.work_s, 1),
            fmt_opt(d.t_work_s, 2),
            fmt_opt(d.t_net_s, 2),
            fmt_opt(d.ratio, 2),
            d.machine_f,
            d.network_f,
            d.makespan_s,
        )),
        CompleteDetail::Aco(d) => Some(format!(
            "aco done   site={} show={} cost={:.1} actual={} reward={} tau={} f={:.3} n={:.3} makespan={:.1}",
            d.site,
            d.show,
            d.cost_s,
            fmt_opt(d.actual_s, 2),
            fmt_opt(d.reward, 2),
            fmt_opt(d.tau, 3),
            d.machine_f,
            d.network_f,
            d.makespan_s,
        )),
    }
}

/// [Dishonest I/O] Prints today's exact main-server log lines for a `select` decision.
pub fn log_select_decision(decision: &SelectDecision) {
    for line in format_select_log(decision) {
        println!("{line}");
    }
}

/// [Dishonest I/O] Prints today's exact main-server log line for a `complete` decision.
pub fn log_complete_decision(decision: &CompleteDecision) {
    if let Some(line) = format_complete_log(decision) {
        println!("{line}");
    }
}

/// [Dishonest I/O] Loads env vars and data tables for `kind` into a plain-data [`PolicyConfig`].
pub fn load_policy_config(kind: PolicyKind) -> io::Result<PolicyConfig> {
    let mut cfg = PolicyConfig::new(kind);
    if kind.needs_cost_lookup() {
        cfg = cfg.with_cost_lookup(load_cost_lookup()?);
    }
    if kind.needs_cost_model() {
        cfg = cfg.with_cost_model(load_cost_model()?);
    }
    if kind.uses_fallback() {
        cfg = cfg.with_fallback(mct_fallback());
    }
    if kind.uses_aco_seed() {
        cfg = cfg.with_aco_seed(aco_seed());
    }
    Ok(cfg)
}

/// [Dishonest I/O] Loads the env / file config for `kind`, prints its startup banner, and builds
/// the load balancer through `rust_obm`'s pure [`build_policy`] core.
pub fn build_balancer(kind: PolicyKind, sites: Vec<OffloadSite>) -> io::Result<PolicyLB> {
    let cfg = load_policy_config(kind)?;
    if let Some(line) = format_policy_startup(&cfg) {
        println!("{line}");
    }
    build_policy(sites, cfg).map_err(io::Error::other)
}

/// [Dishonest I/O] mct: MCT with the cost model (load_cost_model)
pub fn mct_balancer(sites: Vec<OffloadSite>) -> io::Result<PolicyLB> {
    build_balancer(PolicyKind::Mct, sites)
}

/// [Dishonest I/O] mct_lookup: MCT with measured work per (site config, path) from the replay
/// runs (load_cost_lookup); a pair never measured falls back to the cost model (logged as
/// "mct_lookup miss")
pub fn mct_lookup_balancer(sites: Vec<OffloadSite>) -> io::Result<PolicyLB> {
    build_balancer(PolicyKind::MctLookup, sites)
}

/// mct_const: same work for every path and site, MCT without the cost model (ablation)
pub fn mct_const_balancer(sites: Vec<OffloadSite>) -> PolicyLB {
    build_balancer(PolicyKind::MctConst, sites).expect("sites must not be empty")
}

/// mct_const_flat: mct_const without the om / rs priors (every site starts at factor 1.0,
/// network 1.0 s)
pub fn mct_const_flat_balancer(sites: Vec<OffloadSite>) -> PolicyLB {
    build_balancer(PolicyKind::MctConstFlat, sites).expect("sites must not be empty")
}

/// [Dishonest I/O] aco: ACO with the cost model, same fallback switch as mct, seed from
/// OBM_ACO_SEED
pub fn aco_balancer(sites: Vec<OffloadSite>) -> io::Result<PolicyLB> {
    build_balancer(PolicyKind::Aco, sites)
}

/// [Dishonest I/O] aco_const: same work for every path and site, the pheromone has to learn
/// the sizes
pub fn aco_const_balancer(sites: Vec<OffloadSite>) -> PolicyLB {
    build_balancer(PolicyKind::AcoConst, sites).expect("sites must not be empty")
}

#[cfg(test)]
mod test {
    use super::*;

    const CSV: &str = "# Columns:\n#   id: worker id\n\nid,ip,port,decoding,composition,encoding\n1,obm-offload-1,7010,gpu,gpu,cpu\n2, 100.116.177.11 ,7020,gpu,llvmpipe,cpu\n";

    #[test]
    fn test_parse_cluster_csv() {
        let sites = parse_cluster_csv(CSV).unwrap();
        assert_eq!(sites.len(), 2);
        assert_eq!(sites[0].endpoint, "obm-offload-1:7010");
        assert_eq!(
            sites[0].name,
            "id=1_ip=obm-offload-1_port=7010_decoding=gpu_composition=gpu_encoding=cpu"
        );
        assert_eq!(sites[1].endpoint, "100.116.177.11:7020");
        assert_eq!(sites[1].config.render, Render::Llvmpipe);
        assert_eq!(sites[1].config.decode, Decode::Gpu);
        assert_eq!(sites[1].config.encode, Encode::Cpu);
    }

    #[test]
    fn test_parse_cluster_csv_errors() {
        assert!(parse_cluster_csv("").is_err());
        assert!(parse_cluster_csv("id,ip,port,decoding,composition,encoding\n").is_err());
        assert!(
            parse_cluster_csv("id,port,decoding,composition,encoding\n1,7010,gpu,gpu,cpu").is_err()
        );
        let bad = "ip,port,decoding,composition,encoding\nh,7010,gpu,vulkan,cpu";
        assert!(
            parse_cluster_csv(bad)
                .unwrap_err()
                .contains("composition 'vulkan'")
        );
        assert!(
            parse_cluster_csv("ip,port,decoding,composition,encoding\nh,99999,gpu,gpu,cpu")
                .is_err()
        );
        assert!(parse_cluster_csv("ip,port,decoding,composition,encoding\nh,7010,gpu").is_err());
    }
}
