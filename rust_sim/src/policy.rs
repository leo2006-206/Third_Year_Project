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
use crate::engine::{Job, Outcome, Router, Select};
use crate::models::Models;
use crate::seed::Seeds;
use crate::seq::SeqReq;
use rust_obm::cost_lookup::CostLookup;
use rust_obm::cost_predict::CostPredictor;
use rust_obm::mod_feature::{CacheIndex, CachePolicy};
use rust_obm::mod_load_balancer::config::{Config, Decode, Encode, Render};
use rust_obm::mod_load_balancer::{
    CompleteDecision, CompleteDetail, OffloadSite, PolicyConfig, PolicyKind, PolicyLB,
    PolicyTicket, SelectDecision, SelectDetail, build_policy,
};
use serde_json::{Value, json};
use std::collections::BTreeMap;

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

/// Slfu / Alfu caches of a run (setup TOML = OBM_SEGMENT_CACHE_* / OBM_ASSET_CACHE_*; policy
/// default lru like the real loaders). Same eviction as the real PolicyCache (rust_obm CacheIndex).
#[derive(Default)]
pub struct Caches {
    pub segment: Option<CacheIndex>,
    /// One asset cache per site (offload_server: each site has its own).
    pub asset: Vec<CacheIndex>,
    pub segment_hits: u64,
    pub segment_adds: u64,
    pub asset_hits: u64,
    pub asset_misses: u64,
}

impl Caches {
    pub fn from_setup(setup: &Setup, n_sites: usize) -> Result<Self, String> {
        let pol = |p: &Option<String>| -> Result<CachePolicy, String> {
            p.as_deref().map_or(Ok(CachePolicy::Lru), str::parse)
        };
        let mut c = Caches::default();
        if setup.segment_cache_mib > 0 {
            c.segment = Some(CacheIndex::new(
                (setup.segment_cache_mib as usize) << 20,
                pol(&setup.segment_cache_policy)?,
            ));
        }
        if setup.asset_cache_mib > 0 {
            let p = pol(&setup.asset_cache_policy)?;
            c.asset = (0..n_sites)
                .map(|_| CacheIndex::new((setup.asset_cache_mib as usize) << 20, p))
                .collect();
        }
        Ok(c)
    }

    pub fn summary(&self) -> BTreeMap<String, String> {
        let mut m = BTreeMap::new();
        if self.segment.is_some() {
            m.insert("segment_hits".into(), self.segment_hits.to_string());
            m.insert("segment_adds".into(), self.segment_adds.to_string());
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
    pos: std::collections::HashMap<u64, usize>,
    pub caches: Caches,
    /// Per job: (stage_frac, size_bytes) of the draw (for the CSV).
    pub drawn: Vec<([f64; 3], u64)>,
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
            pos: reqs.iter().enumerate().map(|(i, r)| (r.idx, i)).collect(),
            drawn: vec![([0.0; 3], 0); reqs.len()],
        }
    }

    pub fn build(
        setup: &Setup,
        setting: &Setting,
    ) -> Result<(PolicyLB, BTreeMap<String, String>), String> {
        let (cfg, used) = policy_config(setup)?;
        Ok((build_policy(offload_sites(setting)?, cfg)?, used))
    }

    fn job_index(&self, job: &Job) -> usize {
        // jobs are built 1:1 from reqs (req_idx unique, read_seq checks)
        *self
            .pos
            .get(&job.idx)
            .unwrap_or_else(|| panic!("job {} not in the seq", job.idx))
    }
}

impl Router for PolicyRouter<'_> {
    /// Real server (lib_segment.rs segment_lookup): segment cache get(path) before any LB call.
    fn arrive(&mut self, job: &Job, _now: Time) -> Option<Time> {
        let seg = self.caches.segment.as_mut()?;
        let path = &self.reqs[self.pos[&job.idx]].path;
        if seg.use_key(path) {
            self.caches.segment_hits += 1;
            Some(crate::des::from_ms(self.models.hit_ms()))
        } else {
            None
        }
    }

    fn on_start(&mut self, job: &Job, site: usize, _now: Time) -> Option<Time> {
        if self.caches.asset.is_empty() {
            return None;
        }
        let path = &self.reqs[self.pos[&job.idx]].path;
        let (ms, h, m) = self
            .models
            .asset_cached(path, site, &mut self.caches.asset[site]);
        self.caches.asset_hits += h as u64;
        self.caches.asset_misses += m as u64;
        Some(crate::des::from_ms(ms))
    }

    fn select(&mut self, job: &Job, _now: Time) -> Select {
        let j = self.job_index(job);
        let req = &self.reqs[j];
        let Some(o) = self.lb.try_select_ticket(Some(&req.path)) else {
            return Select::Park;
        };
        let d = self.models.draw(req, o.worker_idx, self.seeds);
        self.drawn[j] = (d.stage_frac, d.size_bytes);
        self.tickets[j] = Some(o.ticket);
        Select::Site {
            site: o.worker_idx,
            times: d.times,
            decision: Some(select_json(&o.decision)),
        }
    }

    fn complete(&mut self, job: &Job, out: &Outcome, _now: Time) -> Option<Value> {
        let j = self.job_index(job);
        let site = job.site.expect("complete of an unselected job");
        let ticket = self.tickets[j].take().expect("complete called twice");
        let fb = out.feedback();
        let d = self.lb.complete_ticket(site, ticket, Some(&fb));
        // the body is at main: the segment cache stores it (offload_cache_add, 200 only)
        if let Some(seg) = self.caches.segment.as_mut()
            && seg
                .add(&self.reqs[j].path, self.drawn[j].1 as usize)
                .is_ok()
        {
            self.caches.segment_adds += 1;
        }
        Some(complete_json(&d, &fb))
    }
}
