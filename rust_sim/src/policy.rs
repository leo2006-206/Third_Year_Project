//! The REAL rust_obm policies inside the sim (spec stories 3, 7, 22; D155 Q18, D156).
//! Setup TOML -> PolicyConfig (the TOML IO layer; rust_server does the same from env vars):
//! `lb` = policy name, `mct_fallback`, `aco_seed`, and the policies' OLD cost model files
//! `cost_coef` / `cost_features` / `cost_lookup` (env OBM_COST_*; default = the files the main
//! server image bakes in, stat_predict/{coef,features,lookup}.csv, D154 Q17).
//! Sites -> OffloadSite with the main server's name format ("id=<name>_..."), so MCT's om / rs
//! priors (policy_mct.rs mct_workers: name starts with "om" -> om prior, else rs) apply as in
//! the real runs.

use crate::config::{Setting, Setup};
use crate::des::Time;
use crate::engine::{Arrival, Job, JobKind, NewJob, Outcome, Router, Select};
use crate::models::Models;
use crate::output::PrefetchRow;
use crate::seed::Seeds;
use crate::seq::SeqReq;
use rust_obm::cost_lookup::CostLookup;
use rust_obm::cost_predict::CostPredictor;
use rust_obm::mod_feature::{Bin, BinCache, BinIndex, CacheIndex, CachePolicy, MergedPrefetch};
use rust_obm::mod_load_balancer::TimesFeedback;
use rust_obm::mod_load_balancer::config::{Config, Decode, Encode, Render};
use rust_obm::mod_load_balancer::{
    CompleteDecision, CompleteDetail, OffloadSite, PolicyConfig, PolicyKind, PolicyLB,
    PolicyTicket, SelectDecision, SelectDetail, build_policy,
};
use serde_json::{Value, json};
use std::collections::{BTreeMap, HashMap};

pub const DEFAULT_COST_COEF: &str = "stat_predict/coef.csv";
pub const DEFAULT_COST_FEATURES: &str = "stat_predict/features.csv";
pub const DEFAULT_COST_LOOKUP: &str = "stat_predict/lookup.csv";

/// Setting sites as the main server sees them (endpoint = addr, name = "id=<name>_...").
pub fn offload_sites(setting: &Setting) -> Result<Vec<OffloadSite>, String> {
    setting
        .site
        .iter()
        .map(|s| {
            let bad = |what: &str, v: &str| format!("site '{}': invalid {what} '{v}'", s.name);
            let decode = match s.decode.as_str() {
                "cpu" => Decode::Cpu,
                "gpu" => Decode::Gpu,
                v => return Err(bad("decode", v)),
            };
            let render = match s.render.as_str() {
                "cpu" => Render::Cpu,
                "llvmpipe" => Render::Llvmpipe,
                "gpu" => Render::Gpu,
                v => return Err(bad("render", v)),
            };
            let encode = match s.encode.as_str() {
                "cpu" => Encode::Cpu,
                "gpu" => Encode::Gpu,
                v => return Err(bad("encode", v)),
            };
            let name = format!(
                "id={}_decoding={}_composition={}_encoding={}_cpu={}_delay_ms={}",
                s.name, s.decode, s.render, s.encode, s.cpus, s.rtt_ms
            );
            Ok(OffloadSite::new(
                s.addr(),
                name,
                Config::new(decode, render, encode),
            ))
        })
        .collect()
}

fn setup_str(setup: &Setup, key: &str, default: &str) -> String {
    match setup.other.get(key) {
        Some(toml::Value::String(s)) => s.clone(),
        _ => default.to_string(),
    }
}

/// PolicyConfig from the setup; returns it with the resolved inputs (for resolved.toml).
pub fn policy_config(setup: &Setup) -> Result<(PolicyConfig, BTreeMap<String, String>), String> {
    let kind: PolicyKind = setup.lb.parse()?;
    let mut cfg = PolicyConfig::new(kind);
    let mut used = BTreeMap::new();
    if kind.needs_cost_lookup() {
        let p = setup_str(setup, "cost_lookup", DEFAULT_COST_LOOKUP);
        let l = CostLookup::load(&p).map_err(|e| format!("cost lookup {p}: {e}"))?;
        used.insert("cost_lookup".into(), p);
        cfg = cfg.with_cost_lookup(l);
    }
    if kind.needs_cost_model() {
        let c = setup_str(setup, "cost_coef", DEFAULT_COST_COEF);
        let f = setup_str(setup, "cost_features", DEFAULT_COST_FEATURES);
        let m = CostPredictor::load(&c, &f).map_err(|e| format!("cost model {c}, {f}: {e}"))?;
        used.insert("cost_coef".into(), c);
        used.insert("cost_features".into(), f);
        cfg = cfg.with_cost_model(m);
    }
    if kind.uses_fallback() {
        cfg = cfg.with_fallback(setup.mct_fallback == 1);
        used.insert("mct_fallback".into(), setup.mct_fallback.to_string());
    }
    if kind.uses_aco_seed() {
        if let Some(v) = setup.other.get("aco_seed") {
            let s = v
                .as_integer()
                .filter(|i| *i >= 0)
                .ok_or("setup: aco_seed must be a non-negative integer")?;
            cfg = cfg.with_aco_seed(s as u64);
        }
        used.insert("aco_seed".into(), cfg.aco_seed.to_string());
    }
    Ok((cfg, used))
}

fn select_json(d: &SelectDecision) -> Value {
    match &d.detail {
        SelectDetail::Simple { policy } => json!({ "policy": policy }),
        SelectDetail::Mct(m) => json!({
            "policy": "mct",
            "pick": m.pick,
            "estimates": m.estimates.iter().map(|e| json!({"site": e.site, "finish_s": e.finish_s})).collect::<Vec<_>>(),
            "cost_s": m.cost_s,
            "work_s": m.work_s,
            "fallback": m.fallback,
            "lookup_misses": m.lookup_misses,
        }),
        SelectDetail::Aco(a) => json!({
            "policy": "aco",
            "pick": a.pick,
            "scores": a.scores.iter().map(|s| json!({"site": s.site, "finish_s": s.finish_s, "tau": s.tau, "prob": s.prob})).collect::<Vec<_>>(),
            "cost_s": a.cost_s,
            "work_s": a.work_s,
            "fallback": a.fallback,
        }),
    }
}

fn complete_json(d: &CompleteDecision, fb: &rust_obm::mod_load_balancer::TimesFeedback) -> Value {
    let mut v = match &d.detail {
        CompleteDetail::Simple { policy } => json!({ "policy": policy }),
        CompleteDetail::Mct(m) => json!({
            "policy": "mct",
            "pick": m.site,
            "cost_s": m.cost_s,
            "work_s": m.work_s,
            "t_work_s": m.t_work_s,
            "t_net_s": m.t_net_s,
            "ratio": m.ratio,
            "machine_f": m.machine_f,
            "network_f": m.network_f,
            "makespan_s": m.makespan_s,
        }),
        CompleteDetail::Aco(a) => json!({
            "policy": "aco",
            "pick": a.site,
            "show": a.show,
            "cost_s": a.cost_s,
            "actual_s": a.actual_s,
            "reward": a.reward,
            "tau": a.tau,
            "machine_f": a.machine_f,
            "network_f": a.network_f,
            "makespan_s": a.makespan_s,
        }),
    };
    v["fb"] = json!({"t_net": fb.t_net, "t_queue": fb.t_queue, "t_work": fb.t_work, "t_asset": fb.t_asset});
    v
}

/// The segment cache at main: one plain cache (Slru / Slfu) or two bins split by cost (B<thr><pol>),
/// never both (real rust_obm SegmentCache enum; lib_main_state.rs refuses both).
pub enum SegmentIndex {
    Single(CacheIndex),
    Bin(BinIndex),
}

/// Slfu / Alfu / bin caches of a run (setup TOML = OBM_SEGMENT_CACHE_* / OBM_ASSET_CACHE_* /
/// OBM_BIN_CACHE_*; policy default lru, bin threshold default 6 s, like the real loaders). Same
/// eviction as the real PolicyCache / BinCache (rust_obm CacheIndex / BinIndex).
#[derive(Default)]
pub struct Caches {
    pub segment: Option<SegmentIndex>,
    /// Site render configs (bin cost = BinCache::cost_s(feedback, site config)).
    pub site_configs: Vec<Config>,
    /// One asset cache per site (offload_server: each site has its own).
    pub asset: Vec<CacheIndex>,
    pub segment_hits: u64,
    pub segment_adds: u64,
    pub asset_hits: u64,
    pub asset_misses: u64,
    /// Bins only: [lower, upper].
    pub bin_hits: [u64; 2],
    pub bin_adds: [u64; 2],
}

fn bin_slot(b: Bin) -> usize {
    match b {
        Bin::Lower => 0,
        Bin::Upper => 1,
    }
}

impl Caches {
    pub fn from_setup(setup: &Setup, setting: &Setting) -> Result<Self, String> {
        let pol = |p: &Option<String>| -> Result<CachePolicy, String> {
            p.as_deref().map_or(Ok(CachePolicy::Lru), str::parse)
        };
        let n_sites = setting.site.len();
        let mut c = Caches::default();
        if setup.segment_cache_mib > 0 {
            c.segment = Some(SegmentIndex::Single(CacheIndex::new(
                (setup.segment_cache_mib as usize) << 20,
                pol(&setup.segment_cache_policy)?,
            )));
        }
        if setup.bin_cache_lower_mib + setup.bin_cache_upper_mib > 0 {
            let bins = BinIndex::new(
                (setup.bin_cache_lower_mib as usize) << 20,
                (setup.bin_cache_upper_mib as usize) << 20,
                setup.bin_cache_threshold_s.unwrap_or(6.0),
                pol(&setup.bin_cache_policy)?,
            )
            .map_err(|e| format!("setup bin cache: {e}"))?;
            c.segment = Some(SegmentIndex::Bin(bins));
            c.site_configs = offload_sites(setting)?
                .into_iter()
                .map(|s| s.config)
                .collect();
        }
        if setup.asset_cache_mib > 0 {
            let p = pol(&setup.asset_cache_policy)?;
            c.asset = (0..n_sites)
                .map(|_| CacheIndex::new((setup.asset_cache_mib as usize) << 20, p))
                .collect();
        }
        Ok(c)
    }

    /// Segment cache add of a rendered segment (real cache_add_task: bins pick by
    /// BinCache::cost_s(site timing headers, site render config)). True = added.
    pub fn add_segment(
        &mut self,
        path: &str,
        size: usize,
        fb: &TimesFeedback,
        site: usize,
    ) -> bool {
        let added = match self.segment.as_mut() {
            None => false,
            Some(SegmentIndex::Single(c)) => c.add(path, size).is_ok(),
            Some(SegmentIndex::Bin(b)) => {
                match b.add(path, size, BinCache::cost_s(fb, &self.site_configs[site])) {
                    Ok((bin, _)) => {
                        self.bin_adds[bin_slot(bin)] += 1;
                        true
                    }
                    Err(_) => false,
                }
            }
        };
        if added {
            self.segment_adds += 1;
        }
        added
    }

    /// Segment cache peek (not a use): the prefetch lookup's 'cached' test.
    pub fn segment_contains(&self, path: &str) -> bool {
        match &self.segment {
            None => false,
            Some(SegmentIndex::Single(c)) => c.contains_key(path),
            Some(SegmentIndex::Bin(b)) => b.contains_key(path),
        }
    }

    pub fn summary(&self) -> BTreeMap<String, String> {
        let mut m = BTreeMap::new();
        if self.segment.is_some() {
            m.insert("segment_hits".into(), self.segment_hits.to_string());
            m.insert("segment_adds".into(), self.segment_adds.to_string());
        }
        if let Some(SegmentIndex::Bin(_)) = self.segment {
            for (i, b) in ["lower", "upper"].iter().enumerate() {
                m.insert(format!("segment_hits_{b}"), self.bin_hits[i].to_string());
                m.insert(format!("segment_adds_{b}"), self.bin_adds[i].to_string());
            }
        }
        if !self.asset.is_empty() {
            m.insert("asset_file_hits".into(), self.asset_hits.to_string());
            m.insert("asset_file_misses".into(), self.asset_misses.to_string());
        }
        m
    }
}

/// Router that asks the real policy at select time and draws the site-dependent times.
pub struct PolicyRouter<'a> {
    lb: PolicyLB,
    models: &'a Models,
    seeds: &'a Seeds,
    reqs: &'a [SeqReq],
    tickets: Vec<Option<PolicyTicket>>,
    pub caches: Caches,
    /// Per job: (stage_frac, size_bytes) of the draw (for the CSV).
    pub drawn: Vec<([f64; 3], u64)>,
    /// Pushed jobs (index - reqs.len()): target path + issue key (draw key, D175 Q4).
    pub pushed: Vec<PushedJob>,
    new_jobs: Vec<NewJob>,
    /// In-flight table (copy of rust_server lib_segment.rs segment_lookup + the Coalescer): path ->
    /// leader job, from lookup until its body is at main (complete() = publish). Exists when
    /// coalescing (or, from ticket 06, prefetch) is on.
    pub inflight: Option<HashMap<String, usize>>,
    /// OBM_COALESCE: real requests join / lead (else they only follow a prefetch, ticket 06).
    pub coalesce: bool,
    pub coalesce_leads: u64,
    pub coalesce_followers: u64,
    /// Merged prefetch (rust_obm, unchanged; sim seconds as its clock) + hold, ticket 06.
    pub prefetch: Option<MergedPrefetch>,
    hold: Time,
    /// Live prefetches by job index (issued, not yet expired).
    pf: HashMap<usize, PfLive>,
    /// Finished prefetch renders (sidecar rows).
    pub prefetch_rows: Vec<PrefetchRow>,
    pub pf_count: PfCount,
    site_names: Vec<String>,
    timers: Vec<(Time, usize)>,
    notes: Vec<(&'static str, usize, Value)>,
}

/// Prefetch counters (resolved.toml), names as the real [PREFETCH] lines.
#[derive(Debug, Default, Clone)]
pub struct PfCount {
    pub issued: u64,
    pub skip_cached: u64,
    pub skip_inflight: u64,
    /// Target not in the model tables (the sim cannot render it; 0 on the real workload).
    pub skip_unknown: u64,
    pub done: u64,
    /// Expired with >= 1 reader.
    pub read: u64,
    pub readers: u64,
    pub join_inflight: u64,
    pub join_held: u64,
    pub cache_added: u64,
}

/// A prefetch between issue and hold end.
struct PfLive {
    readers: u32,
    published: bool,
    fb: TimesFeedback,
    site: usize,
    row: PrefetchRow,
}

/// A job the router pushed (prefetch / PSC render of `path`).
#[derive(Debug, Clone)]
pub struct PushedJob {
    pub kind: JobKind,
    pub path: String,
    /// Issue index (the issuing request's req_idx): with `path` the draw key, so the same push
    /// gets the same draws whatever happened before (CRN).
    pub issue: u64,
}

impl<'a> PolicyRouter<'a> {
    pub fn new(
        lb: PolicyLB,
        models: &'a Models,
        seeds: &'a Seeds,
        reqs: &'a [SeqReq],
        caches: Caches,
    ) -> Self {
        PolicyRouter {
            caches,
            lb,
            models,
            seeds,
            reqs,
            tickets: (0..reqs.len()).map(|_| None).collect(),
            drawn: vec![([0.0; 3], 0); reqs.len()],
            pushed: Vec::new(),
            new_jobs: Vec::new(),
            inflight: None,
            coalesce: false,
            coalesce_leads: 0,
            coalesce_followers: 0,
            prefetch: None,
            hold: 0,
            pf: HashMap::new(),
            prefetch_rows: Vec::new(),
            pf_count: PfCount::default(),
            site_names: Vec::new(),
            timers: Vec::new(),
            notes: Vec::new(),
        }
    }

    /// Features of the setup that need the in-flight table (D175): coalesce now, prefetch in 06.
    pub fn with_features(mut self, setup: &Setup, setting: &Setting) -> Result<Self, String> {
        self.coalesce = setup.coalesce != 0;
        if setup.prefetch != 0 {
            // env OBM_PREFETCH_WINDOW_S / _HOLD_S, real defaults 30 / 30 (lib_main_state.rs)
            let f = |k: &str| -> Result<f64, String> {
                match setup.other.get(k) {
                    None => Ok(30.0),
                    Some(v) => v
                        .as_float()
                        .or_else(|| v.as_integer().map(|i| i as f64))
                        .filter(|x| *x >= 0.0)
                        .ok_or(format!("setup: {k} must be a number >= 0")),
                }
            };
            let (window_s, hold_s) = (f("prefetch_window_s")?, f("prefetch_hold_s")?);
            self.prefetch = Some(MergedPrefetch::new(
                window_s,
                std::time::Duration::from_secs_f64(hold_s),
            ));
            self.hold = crate::des::from_ms(hold_s * 1000.0);
            self.site_names = setting.site.iter().map(|s| s.name.clone()).collect();
        }
        if self.coalesce || self.prefetch.is_some() {
            self.inflight = Some(HashMap::new());
        }
        Ok(self)
    }

    /// Real prefetch_task step 1-2 (segment_lookup Prefetch mode): cached (peek) -> skip, in the
    /// table -> skip, else a speculative leader pushed through the LB now.
    fn issue_prefetch(&mut self, trigger: u64, target: String, now: Time) {
        let skip = if self.caches.segment_contains(&target) {
            self.pf_count.skip_cached += 1;
            Some("cached")
        } else if self
            .inflight
            .as_ref()
            .is_some_and(|t| t.contains_key(&target))
        {
            self.pf_count.skip_inflight += 1;
            Some("in flight")
        } else if !self.models.knows(&target) {
            self.pf_count.skip_unknown += 1;
            Some("unknown path")
        } else {
            None
        };
        if let Some(reason) = skip {
            // the note needs a job: the trigger (a seq job, index = its position)
            let tj = self.reqs.iter().position(|r| r.idx == trigger).unwrap_or(0);
            self.notes.push((
                "prefetch_skip",
                tj,
                serde_json::json!({ "reason": reason, "target": target }),
            ));
            return;
        }
        let j = self.push(JobKind::Prefetch, &target, trigger, now);
        self.inflight
            .as_mut()
            .expect("table exists with prefetch")
            .insert(target.clone(), j);
        self.pf_count.issued += 1;
        self.pf.insert(
            j,
            PfLive {
                readers: 0,
                published: false,
                fb: TimesFeedback::default(),
                site: 0,
                row: PrefetchRow {
                    target: target.clone(),
                    trigger,
                    issue_ms: crate::des::to_ms(now),
                    outcome: "unfinished".into(),
                    ..Default::default()
                },
            },
        );
        self.notes.push((
            "prefetch_issue",
            j,
            serde_json::json!({ "target": target, "trigger": trigger }),
        ));
    }

    /// Prefetches still live at the end of the run (cap): their rows with outcome 'unfinished'.
    pub fn finish_prefetch_rows(&mut self) {
        let mut left: Vec<_> = self.pf.drain().collect();
        left.sort_by_key(|(j, _)| *j);
        for (_, l) in left {
            let mut row = l.row;
            row.readers = l.readers;
            self.prefetch_rows.push(row);
        }
    }

    /// Counters for resolved.toml (only the features that are on).
    pub fn summary(&self) -> BTreeMap<String, String> {
        let mut m = self.caches.summary();
        if self.coalesce {
            m.insert("coalesce_leads".into(), self.coalesce_leads.to_string());
            m.insert(
                "coalesce_followers".into(),
                self.coalesce_followers.to_string(),
            );
        }
        if self.prefetch.is_some() {
            let c = &self.pf_count;
            for (k, v) in [
                ("issued", c.issued),
                ("skip_cached", c.skip_cached),
                ("skip_inflight", c.skip_inflight),
                ("skip_unknown", c.skip_unknown),
                ("done", c.done),
                ("read", c.read),
                ("readers", c.readers),
                ("join_inflight", c.join_inflight),
                ("join_held", c.join_held),
                ("cache_added", c.cache_added),
            ] {
                m.insert(format!("prefetch_{k}"), v.to_string());
            }
        }
        m
    }

    /// Push a job rendering `path` (kind Prefetch / PscPair / PscRebuild), arriving at main at
    /// `at`, issued by request `issue`. Returns its engine job index.
    pub fn push(&mut self, kind: JobKind, path: &str, issue: u64, at: Time) -> usize {
        let index = self.reqs.len() + self.pushed.len();
        self.pushed.push(PushedJob {
            kind,
            path: path.to_string(),
            issue,
        });
        self.tickets.push(None);
        self.drawn.push(([0.0; 3], 0));
        self.new_jobs.push(NewJob {
            index,
            kind,
            idx: issue,
            at,
        });
        index
    }

    /// Target path of job j (seq request or pushed job).
    pub fn path(&self, j: usize) -> &str {
        match j.checked_sub(self.reqs.len()) {
            None => &self.reqs[j].path,
            Some(p) => &self.pushed[p].path,
        }
    }

    pub fn build(
        setup: &Setup,
        setting: &Setting,
    ) -> Result<(PolicyLB, BTreeMap<String, String>), String> {
        let (cfg, used) = policy_config(setup)?;
        Ok((build_policy(offload_sites(setting)?, cfg)?, used))
    }
}

impl Router for PolicyRouter<'_> {
    /// Real server (lib_segment.rs segment_lookup): segment cache get(path) before any LB call.
    fn arrive(&mut self, j: usize, _job: &Job, now: Time) -> Arrival {
        if j >= self.reqs.len() {
            return Arrival::Lookup; // pushed jobs: the pusher already checked the caches
        }
        let reqs = self.reqs;
        let path = &reqs[j].path;
        // serve_offload 0.: every real request feeds the "2 continue" rule (hits + followers too)
        if let Some(target) = self
            .prefetch
            .as_ref()
            .and_then(|p| p.observe(path, crate::des::to_ms(now) / 1000.0))
        {
            self.issue_prefetch(reqs[j].idx, target, now);
        }
        // segment_lookup (Real): 1. segment cache get
        let hit = match self.caches.segment.as_mut() {
            None => false,
            Some(SegmentIndex::Single(c)) => c.use_key(path),
            Some(SegmentIndex::Bin(b)) => match b.get(path) {
                Some(bin) => {
                    self.caches.bin_hits[bin_slot(bin)] += 1;
                    true
                }
                None => false,
            },
        };
        if hit {
            self.caches.segment_hits += 1;
            return Arrival::Hit(crate::des::from_ms(self.models.hit_ms()));
        }
        // 2. in-flight table: coalesce on -> join (follow) or lead with an entry; off -> only
        //    follow an entry (= a prefetch, try_follow)
        let Some(table) = self.inflight.as_mut() else {
            return Arrival::Lookup;
        };
        if let Some(&leader) = table.get(path) {
            if let Some(l) = self.pf.get_mut(&leader) {
                l.readers += 1;
                if l.published {
                    self.pf_count.join_held += 1;
                } else {
                    self.pf_count.join_inflight += 1;
                }
            } else {
                self.coalesce_followers += 1;
            }
            return Arrival::Follow {
                leader,
                send: crate::des::from_ms(self.models.hit_ms()),
            };
        }
        if self.coalesce {
            table.insert(path.clone(), j);
            self.coalesce_leads += 1;
        }
        Arrival::Lookup
    }

    fn on_start(&mut self, j: usize, _job: &Job, site: usize, _now: Time) -> Option<Time> {
        if self.caches.asset.is_empty() {
            return None;
        }
        let path = match j.checked_sub(self.reqs.len()) {
            None => &self.reqs[j].path,
            Some(p) => &self.pushed[p].path,
        };
        let (ms, h, m) = self
            .models
            .asset_cached(path, site, &mut self.caches.asset[site]);
        self.caches.asset_hits += h as u64;
        self.caches.asset_misses += m as u64;
        Some(crate::des::from_ms(ms))
    }

    fn select(&mut self, j: usize, _job: &Job, _now: Time) -> Select {
        let (path, key) = match j.checked_sub(self.reqs.len()) {
            None => (&self.reqs[j].path, self.reqs[j].idx),
            Some(p) => {
                let pj = &self.pushed[p];
                (&pj.path, crate::models::pushed_key(&pj.path, pj.issue))
            }
        };
        let Some(o) = self.lb.try_select_ticket(Some(path)) else {
            return Select::Park;
        };
        let d = self.models.draw_keyed(path, key, o.worker_idx, self.seeds);
        self.drawn[j] = (d.stage_frac, d.size_bytes);
        self.tickets[j] = Some(o.ticket);
        Select::Site {
            site: o.worker_idx,
            times: d.times,
            decision: Some(select_json(&o.decision)),
        }
    }

    fn complete(&mut self, j: usize, job: &Job, out: &Outcome, now: Time) -> Option<Value> {
        let site = job.site.expect("complete of an unselected job");
        let ticket = self.tickets[j].take().expect("complete called twice");
        let fb = out.feedback();
        let d = self.lb.complete_ticket(site, ticket, Some(&fb));
        // prefetch_task: publish (followers wake up), then hold with the entry in the table; the
        // cache add waits for the hold end (and a reader)
        if let Some(l) = self.pf.get_mut(&j) {
            l.published = true;
            l.fb = fb;
            l.site = site;
            let ms = crate::des::to_ms;
            l.row.select_ms = ms(out.select);
            l.row.site = self.site_names[site].clone();
            l.row.queue_ms = ms(out.start.saturating_sub(out.site_arrive));
            l.row.asset_ms = ms(out.asset_done.saturating_sub(out.start));
            l.row.work_ms = ms(out.work_done.saturating_sub(out.asset_done));
            l.row.publish_ms = ms(now);
            self.pf_count.done += 1;
            self.timers.push((now + self.hold, j));
            self.notes.push((
                "prefetch_done",
                j,
                serde_json::json!({ "followers": l.readers }),
            ));
            return Some(complete_json(&d, &fb));
        }
        // the body is at main: the segment cache stores it (offload_cache_add, 200 only)
        let size = self.drawn[j].1 as usize;
        let reqs = self.reqs;
        let path: &str = match j.checked_sub(reqs.len()) {
            None => &reqs[j].path,
            Some(p) => &self.pushed[p].path,
        };
        self.caches.add_segment(path, size, &fb, site);
        // offload_cache_add: cache add (awaited by a leader, wait ignored, D175 Q1) then leader.finish:
        // the entry leaves the table, the engine releases the followers
        if let Some(table) = self.inflight.as_mut()
            && table.get(path) == Some(&j)
        {
            table.remove(path);
        }
        Some(complete_json(&d, &fb))
    }

    /// A follower got the leader's segment: its row carries the leader's size (real follower rows).
    fn released(&mut self, j: usize, job: &Job, _now: Time) {
        if let Some(l) = job.leader {
            self.drawn[j].1 = self.drawn[l].1;
        }
    }

    /// prefetch_task hold end: readers > 0 and a segment cache -> cache add; the entry leaves the
    /// table (known limit #4 kept: the cache entry is stamped now, not at its last read).
    fn timer(&mut self, j: usize, _job: &Job, _now: Time) {
        let Some(l) = self.pf.remove(&j) else {
            return;
        };
        let path = self.pushed[j - self.reqs.len()].path.clone();
        let outcome = if l.readers == 0 {
            "not read"
        } else if self.caches.segment.is_some() {
            if self
                .caches
                .add_segment(&path, self.drawn[j].1 as usize, &l.fb, l.site)
            {
                self.pf_count.cache_added += 1;
                "cache added"
            } else {
                "cache add failed"
            }
        } else {
            "cache off"
        };
        if l.readers > 0 {
            self.pf_count.read += 1;
            self.pf_count.readers += l.readers as u64;
        }
        if let Some(t) = self.inflight.as_mut()
            && t.get(&path) == Some(&j)
        {
            t.remove(&path);
        }
        self.notes.push((
            "prefetch_expire",
            j,
            serde_json::json!({ "readers": l.readers, "outcome": outcome }),
        ));
        let mut row = l.row;
        row.readers = l.readers;
        row.outcome = outcome.into();
        self.prefetch_rows.push(row);
    }

    fn take_new_jobs(&mut self) -> Vec<NewJob> {
        std::mem::take(&mut self.new_jobs)
    }

    fn take_timers(&mut self) -> Vec<(Time, usize)> {
        std::mem::take(&mut self.timers)
    }

    fn take_notes(&mut self) -> Vec<(&'static str, usize, Value)> {
        std::mem::take(&mut self.notes)
    }
}
