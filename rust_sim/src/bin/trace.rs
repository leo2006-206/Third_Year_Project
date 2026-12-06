//! `trace`: replay a REAL run through the engine (validation step 1, D148 Q23 / D155):
//! real arrivals + each request's measured asset / work / U / body + its real site.
//!
//! trace --setup S.toml --setting T.toml --run REAL.csv --seed N --out DIR [--log-level off|requests|full]
//! Writes DIR/<lb>_<features>_<seed>.{csv, events.jsonl, resolved.toml}.

use rust_sim::config::{LogLevel, Setting, Setup, read_toml};
use rust_sim::des::{MS, Time, from_ms};
use rust_sim::engine::{Engine, EngineSite};
use rust_sim::output::{EventLog, Resolved, RunFiles, seeds_map, write_csv, write_resolved};
use rust_sim::seed::Seeds;
use rust_sim::trace::{last_arrival, read_trace};
use std::collections::BTreeMap;
use std::path::PathBuf;

const USAGE: &str = "usage: trace --setup S.toml --setting T.toml --run REAL.csv --seed N --out DIR [--log-level off|requests|full]";

struct Args {
    setup: PathBuf,
    setting: PathBuf,
    run: PathBuf,
    seed: u64,
    out: PathBuf,
    log_level: Option<LogLevel>,
}

fn parse_args() -> Result<Args, String> {
    let mut m: BTreeMap<String, String> = BTreeMap::new();
    let mut it = std::env::args().skip(1);
    while let Some(k) = it.next() {
        let Some(key) = k.strip_prefix("--") else {
            return Err(format!("unexpected argument '{k}'\n{USAGE}"));
        };
        let v = it.next().ok_or(format!("--{key} needs a value\n{USAGE}"))?;
        m.insert(key.to_string(), v);
    }
    let mut take = |k: &str| m.remove(k).ok_or(format!("missing --{k}\n{USAGE}"));
    let a = Args {
        setup: take("setup")?.into(),
        setting: take("setting")?.into(),
        run: take("run")?.into(),
        seed: take("seed")?
            .parse()
            .map_err(|_| "--seed must be an integer")?,
        out: take("out")?.into(),
        log_level: match m.remove("log-level") {
            None => None,
            Some(s) => Some(
                toml::Value::String(s.clone())
                    .try_into()
                    .map_err(|_| format!("bad --log-level '{s}'"))?,
            ),
        },
    };
    if let Some(k) = m.keys().next() {
        return Err(format!("unknown option --{k}\n{USAGE}"));
    }
    Ok(a)
}

fn run() -> Result<(), String> {
    let a = parse_args()?;
    let setup: Setup = read_toml(&a.setup)?;
    setup.check_supported()?;
    let mut setting: Setting = read_toml(&a.setting)?;
    setting.validate()?;
    if let Some(l) = a.log_level {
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
    std::fs::create_dir_all(&a.out)
        .map_err(|e| format!("cannot create {}: {e}", a.out.display()))?;

    let seeds = Seeds::new(a.seed);
    let input = read_trace(&a.run, &setting)?;
    for (idx, why) in &input.skipped {
        eprintln!("trace: skipped req_idx {idx} ({why})");
    }

    // hosts by first appearance
    let mut hosts: Vec<&str> = vec![];
    let sites: Vec<EngineSite> = setting
        .site
        .iter()
        .map(|s| {
            let h = hosts.iter().position(|h| *h == s.host).unwrap_or_else(|| {
                hosts.push(&s.host);
                hosts.len() - 1
            });
            EngineSite {
                host: h,
                leg_req: from_ms(setting.legs.req * s.rtt_ms),
                leg_head: from_ms(setting.legs.head * s.rtt_ms),
            }
        })
        .collect();
    let cap: Time = match setting.timeouts.cap_s {
        Some(s) => s * 1000 * MS,
        None => Time::MAX,
    };

    let files = RunFiles::new(&a.out, &setup, a.seed);
    let header = serde_json::json!({
        "ev": "header",
        "bin": "trace",
        "time_unit": "us",
        "setting": setting.name,
        "lb": setup.lb,
        "features": setup.features,
        "seeds": seeds_map(&seeds),
        "run": a.run.display().to_string(),
    });
    let names = setting.site.iter().map(|s| s.name.clone()).collect();
    let idx = input.jobs.iter().map(|j| j.idx).collect();
    let mut log = EventLog::open(&files.events, setting.log_level, header, names, idx)?;

    let last = last_arrival(&input.jobs);
    let engine = Engine::new(sites, setting.beta, input.jobs);
    let (jobs, out) = engine.run(cap, |t| log.event(t));
    log.requests(&jobs, &out);
    log.close()?;
    let (ok, bad) = write_csv(&files.csv, &setting, &jobs, &input.info, &out, cap)?;

    let mut run = BTreeMap::new();
    run.insert("bin".into(), "trace".into());
    run.insert("run_csv".into(), a.run.display().to_string());
    run.insert("setup_file".into(), a.setup.display().to_string());
    run.insert("setting_file".into(), a.setting.display().to_string());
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
