//! `trace`: replay a REAL run through the engine (validation step 1, D148 Q23 / D155):
//! real arrivals + each request's measured asset / work / U / body + its real site.
//!
//! trace --setup S.toml --setting T.toml --run REAL.csv --seed N --out DIR [--log-level off|requests|full]
//! Writes DIR/<lb>_<features>_<seed>.{csv, events.jsonl, resolved.toml}.

use rust_sim::cli::{cap, engine_hosts, engine_sites, parse_args, parse_log_level, parse_seed};
use rust_sim::config::{Setting, Setup, read_toml};
use rust_sim::des::MS;
use rust_sim::engine::{Engine, Forced, SiteColoc};
use rust_sim::output::{EventLog, Resolved, RunFiles, seeds_map, write_csv, write_resolved};
use rust_sim::seed::Seeds;
use rust_sim::trace::{last_arrival, read_trace};
use std::collections::BTreeMap;
use std::path::PathBuf;

const USAGE: &str = "usage: trace --setup S.toml --setting T.toml --run REAL.csv --seed N --out DIR [--log-level off|requests|full]";

fn run() -> Result<(), String> {
    let m = parse_args(
        std::env::args().skip(1),
        &["setup", "setting", "run", "seed", "out"],
        &["log-level"],
        USAGE,
    )?;
    let (setup_path, setting_path) = (PathBuf::from(&m["setup"]), PathBuf::from(&m["setting"]));
    let (run_path, out_dir) = (PathBuf::from(&m["run"]), PathBuf::from(&m["out"]));
    let seed = parse_seed(&m["seed"])?;
    let setup: Setup = read_toml(&setup_path)?;
    setup.check_trace_supported()?;
    let mut setting: Setting = read_toml(&setting_path)?;
    setting.validate()?;
    if setting.clients.is_some() {
        return Err(
            "trace replays the REAL main-server arrivals: [clients] is for the sim binary only"
                .into(),
        );
    }
    if let Some(l) = parse_log_level(m.get("log-level"))? {
        setting.log_level = l;
    }
    for (slot, s) in [
        ("asset", &setting.models.asset),
        ("work", &setting.models.work),
        ("u", &setting.models.u),
        ("body", &setting.models.body),
    ] {
        if s.kind != "trace" {
            return Err(format!(
                "trace binary: model slot '{slot}' has kind '{}', only 'trace' is allowed here",
                s.kind
            ));
        }
    }
    std::fs::create_dir_all(&out_dir)
        .map_err(|e| format!("cannot create {}: {e}", out_dir.display()))?;

    let seeds = Seeds::new(seed);
    let input = read_trace(&run_path, &setting)?;
    for (idx, why) in &input.skipped {
        eprintln!("trace: skipped req_idx {idx} ({why})");
    }
    let coloc: Vec<SiteColoc> = setting
        .site
        .iter()
        .map(|s| SiteColoc {
            beta: s.beta.unwrap_or(setting.beta),
            ..Default::default()
        })
        .collect();
    let sites = engine_sites(&setting, &coloc);
    let hosts = engine_hosts(&setting, None)?;
    let cap = cap(&setting);

    let files = RunFiles::new(&out_dir, &setup, seed);
    let header = serde_json::json!({
        "ev": "header",
        "bin": "trace",
        "time_unit": "us",
        "setting": setting.name,
        "lb": setup.lb,
        "features": setup.features,
        "seeds": seeds_map(&seeds),
        "run": run_path.display().to_string(),
    });
    let names = setting.site.iter().map(|s| s.name.clone()).collect();
    let mut log = EventLog::open(&files.events, setting.log_level, header, names)?;

    let last = last_arrival(&input.jobs);
    let engine = Engine::new(sites, hosts, input.jobs);
    let (jobs, out) = engine.run(&mut Forced, cap, |t| log.event(t));
    log.requests(&jobs, &out);
    log.close()?;
    let (ok, bad) = write_csv(
        &files.csv,
        &setting,
        &jobs,
        &input.info,
        &out,
        cap,
        false,
        None,
    )?;

    let mut run = BTreeMap::new();
    run.insert("bin".into(), "trace".into());
    run.insert("run_csv".into(), run_path.display().to_string());
    run.insert("setup_file".into(), setup_path.display().to_string());
    run.insert("setting_file".into(), setting_path.display().to_string());
    run.insert("requests".into(), jobs.len().to_string());
    run.insert("skipped".into(), input.skipped.len().to_string());
    run.insert("u_clipped".into(), input.u_clipped.to_string());
    run.insert("status_200".into(), ok.to_string());
    run.insert("status_504".into(), bad.to_string());
    run.insert("last_arrival_ms".into(), (last / MS).to_string());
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
        "trace: {} requests ({ok} ok, {bad} 504, {} skipped, {} U clipped) -> {}",
        jobs.len(),
        input.skipped.len(),
        input.u_clipped,
        files.csv.display()
    );
    Ok(())
}

fn main() {
    if let Err(e) = run() {
        eprintln!("trace: {e}");
        std::process::exit(2);
    }
}
