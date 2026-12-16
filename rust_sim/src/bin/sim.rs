//! `sim`: seq mode (ticket 04). Open-loop seq arrivals; the REAL rust_obm policy picks the site at
//! select time (throttled may park the request at main); times come from the setting's model
//! slots, drawn per request with keyed seeds (CRN); LB feedback = the real server's.
//!
//! sim --setup S.toml --setting T.toml --seq SEQ.csv --seed N --out DIR [--log-level off|requests|full]
//! Writes DIR/<lb>_<features>_<seed>.{csv, events.jsonl, resolved.toml}.

use rust_sim::cli::{cap, engine_hosts, engine_sites, parse_args, parse_log_level, parse_seed};
use rust_sim::config::{Setting, Setup, read_toml};
use rust_sim::des::{MS, from_ms};
use rust_sim::engine::{Engine, Job};
use rust_sim::models::Models;
use rust_sim::output::{
    EventLog, ReqInfo, Resolved, RunFiles, seeds_map, write_csv, write_prefetch_csv, write_resolved,
};
use rust_sim::policy::{Caches, PolicyRouter, psc_policy};
use rust_sim::seed::Seeds;
use rust_sim::seq::read_seq;
use std::collections::BTreeMap;
use std::path::PathBuf;

const USAGE: &str = "usage: sim --setup S.toml --setting T.toml --seq SEQ.csv --seed N --out DIR [--log-level off|requests|full]";

fn run() -> Result<(), String> {
    let m = parse_args(
        std::env::args().skip(1),
        &["setup", "setting", "seq", "seed", "out"],
        &["log-level"],
        USAGE,
    )?;
    let (setup_path, setting_path) = (PathBuf::from(&m["setup"]), PathBuf::from(&m["setting"]));
    let (seq_path, out_dir) = (PathBuf::from(&m["seq"]), PathBuf::from(&m["out"]));
    let seed = parse_seed(&m["seed"])?;
    let setup: Setup = read_toml(&setup_path)?;
    setup.check_supported()?;
    let mut setting: Setting = read_toml(&setting_path)?;
    setting.validate()?;
    if let Some(l) = parse_log_level(m.get("log-level"))? {
        setting.log_level = l;
    }
    let models = Models::new(&setting)?;
    let (lb, lb_inputs) = PolicyRouter::build(&setup, &setting)?;
    let caches = Caches::from_setup(&setup, &setting)?;
    if !caches.asset.is_empty() {
        models.check_asset_cache()?;
    }
    let reqs = read_seq(&seq_path)?;
    models.check_paths(&reqs)?;
    std::fs::create_dir_all(&out_dir)
        .map_err(|e| format!("cannot create {}: {e}", out_dir.display()))?;

    let seeds = Seeds::new(seed);
    // clients in the loop (sim-scaleup 01, D189 / D193): t_ms = client send, main arrival = send + uplink
    let client_legs = match &setting.clients {
        Some(c) => Some(c.legs(&reqs, &seeds)?),
        None => None,
    };
    let jobs: Vec<Job> = reqs
        .iter()
        .enumerate()
        .map(|(i, r)| {
            let t = client_legs.as_ref().map_or(r.t_ms, |l| l[i].arrive_ms);
            Job::real(r.idx, from_ms(t))
        })
        .collect();
    let last = jobs.iter().map(|j| j.arrive).max().unwrap_or(0);
    let cap = cap(&setting);

    let files = RunFiles::new(&out_dir, &setup, seed);
    let header = serde_json::json!({
        "ev": "header",
        "bin": "sim",
        "time_unit": "us",
        "setting": setting.name,
        "lb": setup.lb,
        "features": setup.features,
        "seeds": seeds_map(&seeds),
        "seq": seq_path.display().to_string(),
        "lb_inputs": lb_inputs,
    });
    let names = setting.site.iter().map(|s| s.name.clone()).collect();
    let mut log = EventLog::open(&files.events, setting.log_level, header, names)?;

    // PSC policy owned here: the router borrows it (its 'creating' guards live across events)
    let psc = psc_policy(&setup)?;
    let mut router = PolicyRouter::new(lb, &models, &seeds, &reqs, caches)
        .with_decisions(setting.log_level != rust_sim::config::LogLevel::Off)
        .with_features(&setup, &setting)?;
    if let Some(p) = &psc {
        router = router.with_psc(p, &setup)?;
    }
    let (coloc, busy) = models.site_coloc(&setting)?;
    let hosts = engine_hosts(&setting, busy.as_ref())?;
    let engine = Engine::new(engine_sites(&setting, &coloc), hosts, jobs);
    let (jobs, out) = engine.run(&mut router, cap, |t| log.event(t));
    log.requests(&jobs, &out);
    log.close()?;
    let info: Vec<ReqInfo> = reqs
        .iter()
        .zip(&router.drawn)
        .map(|(r, (frac, size))| ReqInfo {
            idx: r.idx,
            sched_ms: r.t_ms,
            lag_ms: 0.0,
            path: r.path.clone(),
            size_bytes: *size,
            stage_frac: *frac,
            ttfb_tail: 0,
        })
        .collect();
    if router.prefetch.is_some() {
        router.finish_prefetch_rows();
        write_prefetch_csv(&files.prefetch, &router.prefetch_rows)?;
    }
    let (ok, bad) = write_csv(
        &files.csv,
        &setting,
        &jobs,
        &info,
        &out,
        cap,
        setup.coalesce != 0 || setup.prefetch != 0,
        setting.clients.as_ref().zip(client_legs.as_deref()),
    )?;

    let mut run = BTreeMap::new();
    run.insert("bin".into(), "sim".into());
    run.insert("seq".into(), seq_path.display().to_string());
    run.insert("setup_file".into(), setup_path.display().to_string());
    run.insert("setting_file".into(), setting_path.display().to_string());
    run.insert("requests".into(), reqs.len().to_string());
    if jobs.len() > reqs.len() {
        // v1 runs push nothing: the key stays absent, their resolved.toml unchanged
        run.insert("pushed_jobs".into(), (jobs.len() - reqs.len()).to_string());
    }
    run.insert("status_200".into(), ok.to_string());
    run.insert("status_504".into(), bad.to_string());
    run.insert("last_arrival_ms".into(), (last / MS).to_string());
    for (k, v) in router.summary() {
        run.insert(k, v);
    }
    for (k, v) in lb_inputs {
        run.insert(format!("lb_{k}"), v);
    }
    write_resolved(
        &files.resolved,
        &Resolved {
            run,
            seeds: seeds_map(&seeds),
            setup: &setup,
            setting: &setting,
        },
    )?;
    println!(
        "sim: {} requests ({ok} ok, {bad} 504) -> {}",
        jobs.len(),
        files.csv.display()
    );
    Ok(())
}

fn main() {
    if let Err(e) = run() {
        eprintln!("sim: {e}");
        std::process::exit(2);
    }
}
