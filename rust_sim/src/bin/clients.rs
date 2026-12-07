//! `clients`: client overlay on a sim response CSV (ticket 06; rust_sim::clients for the model).
//!
//! clients --resp RUN.csv --clients C.toml --seed N --out OUT.csv [--seq SEQ.csv]
//! The seq (default: [run] seq in RUN.resolved.toml) must be a SIM-MODE seq with a viewer_id column (D161 Q5).
//! Writes OUT.csv = the response CSV + client_class, client_ms (empty unless status 200) and OUT.summary.csv
//! (scope = all / class name: n, server and client mean / p50 / p90 / p99 in ms; 200s only); prints the summary.

use rust_sim::cli::{parse_args, parse_seed};
use rust_sim::clients::{ClientsConfig, summary};
use rust_sim::config::read_toml;
use rust_sim::csvio::{Table, field};
use rust_sim::seed::Seeds;
use std::collections::HashMap;
use std::fmt::Write as _;
use std::path::{Path, PathBuf};

const USAGE: &str =
    "usage: clients --resp RUN.csv --clients C.toml --seed N --out OUT.csv [--seq SEQ.csv]";

fn seq_of(resp: &Path, given: Option<&String>) -> Result<PathBuf, String> {
    if let Some(s) = given {
        return Ok(PathBuf::from(s));
    }
    let r = resp.with_extension("resolved.toml");
    let v: toml::Value = read_toml(&r).map_err(|e| {
        format!(
            "{e}\n(no --seq given: the seq path is read from {})",
            r.display()
        )
    })?;
    v.get("run")
        .and_then(|x| x.get("seq"))
        .and_then(|x| x.as_str())
        .map(PathBuf::from)
        .ok_or(format!("{}: no [run] seq", r.display()))
}

fn run() -> Result<(), String> {
    let m = parse_args(
        std::env::args().skip(1),
        &["resp", "clients", "seed", "out"],
        &["seq"],
        USAGE,
    )?;
    let (resp_path, out) = (PathBuf::from(&m["resp"]), PathBuf::from(&m["out"]));
    let cfg: ClientsConfig = read_toml(Path::new(&m["clients"]))?;
    cfg.validate()?;
    let seeds = Seeds::new(parse_seed(&m["seed"])?);
    let seq_path = seq_of(&resp_path, m.get("seq"))?;
    let seq = Table::read(&seq_path)?;
    if seq.col("viewer_id").is_err() {
        return Err(format!(
            "{}: no viewer_id column: the client overlay needs a sim-mode seq (generate_request_seq.py --mode sim)",
            seq_path.display()
        ));
    }
    let viewer: HashMap<u64, u64> = (0..seq.rows.len())
        .map(|r| Ok((seq.u64(r, "req_idx")?, seq.u64(r, "viewer_id")?)))
        .collect::<Result<_, String>>()?;

    let resp = Table::read(&resp_path)?;
    let mut text = resp.header.join(",") + ",client_class,client_ms\n";
    let mut by_class: Vec<(Vec<f64>, Vec<f64>)> = vec![(vec![], vec![]); cfg.classes.len()];
    for r in 0..resp.rows.len() {
        let idx = resp.u64(r, "req_idx")?;
        let v = *viewer
            .get(&idx)
            .ok_or(format!("req_idx {idx} not in {}", seq_path.display()))?;
        let class = cfg.class_of(v, &seeds);
        let ok = resp.str(r, "status")?.trim() == "200";
        let client = if ok {
            let lat = resp.f64(r, "latency_ms")?;
            let c = cfg.client_ms(class, idx, lat, resp.f64(r, "size_bytes")?, &seeds);
            by_class[class].0.push(lat);
            by_class[class].1.push(c);
            format!("{c:.1}")
        } else {
            String::new()
        };
        let row: Vec<String> = resp.rows[r].iter().map(|f| field(f)).collect();
        let _ = writeln!(
            text,
            "{},{},{}",
            row.join(","),
            field(&cfg.classes[class].name),
            client
        );
    }
    std::fs::write(&out, text).map_err(|e| format!("cannot write {}: {e}", out.display()))?;

    let mut sum = String::from(
        "scope,n,server_mean_ms,server_p50_ms,server_p90_ms,server_p99_ms,client_mean_ms,client_p50_ms,client_p90_ms,client_p99_ms\n",
    );
    let all: (Vec<f64>, Vec<f64>) = by_class.iter().fold((vec![], vec![]), |mut a, c| {
        a.0.extend(&c.0);
        a.1.extend(&c.1);
        a
    });
    let scopes = std::iter::once(("all".to_string(), &all)).chain(
        cfg.classes
            .iter()
            .map(|c| c.name.clone())
            .zip(by_class.iter()),
    );
    for (name, (srv, cli)) in scopes {
        let (Some(s), Some(c)) = (summary(srv), summary(cli)) else {
            let _ = writeln!(sum, "{},0,,,,,,,,", field(&name));
            continue;
        };
        let f = |x: [f64; 4]| x.map(|v| format!("{v:.1}")).join(",");
        let _ = writeln!(sum, "{},{},{},{}", field(&name), srv.len(), f(s), f(c));
    }
    let sum_path = out.with_extension("summary.csv");
    std::fs::write(&sum_path, &sum)
        .map_err(|e| format!("cannot write {}: {e}", sum_path.display()))?;
    print!("{sum}");
    eprintln!(
        "clients: {} rows, clients '{}' -> {} (+ {})",
        resp.rows.len(),
        cfg.name,
        out.display(),
        sum_path.display()
    );
    Ok(())
}

fn main() {
    if let Err(e) = run() {
        eprintln!("clients: {e}");
        std::process::exit(2);
    }
}
