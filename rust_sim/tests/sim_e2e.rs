//! Seam S1 (D162): the `sim` binary end to end (ticket 04a skeleton).
//! Hand-made seq + setting with 'fixed' model slots -> known latencies, picks, waits and the
//! LB feedback the real server would give (timing_model.md sec 1; lib_server_main.rs
//! parse_times_feedback: t_net = (send -> head ms) - (queue + asset + work)).

use std::path::{Path, PathBuf};
use std::process::Command;

fn dir(name: &str) -> PathBuf {
    let d = Path::new(env!("CARGO_TARGET_TMPDIR"))
        .join("sim")
        .join(name);
    let _ = std::fs::remove_dir_all(&d);
    std::fs::create_dir_all(&d).unwrap();
    d
}

fn site(name: &str, host: &str, rtt: f64) -> String {
    format!(
        "[[site]]\nname = \"{name}\"\nhost = \"{host}\"\nrtt_ms = {rtt}\ndecode = \"gpu\"\nrender = \"gpu\"\nencode = \"cpu\"\ncpus = 4\nmachine = \"{host}\"\n"
    )
}

/// asset 100, work 200, U 25, body 30 ms on every site.
const FIXED: &str = "[models.asset]\nkind = \"fixed\"\nms = 100.0\n[models.work]\nkind = \"fixed\"\nms = 200.0\n[models.u]\nkind = \"fixed\"\nms = 25.0\n[models.body]\nkind = \"fixed\"\nms = 30.0\n";

fn setting(sites: &[String]) -> String {
    format!("name = \"t\"\n{FIXED}{}", sites.join(""))
}

fn seq(times: &[u32]) -> String {
    let mut s = String::from("req_idx,t_ms,path\n");
    for (i, t) in times.iter().enumerate() {
        s += &format!("{i},{t},/p/{i}\n");
    }
    s
}

struct Run {
    status: std::process::ExitStatus,
    stderr: String,
    csv: Option<String>,
    events: Option<String>,
}

fn run_sim(d: &Path, setup: &str, setting: &str, seq: &str, seed: u64) -> Run {
    std::fs::write(d.join("setup.toml"), setup).unwrap();
    std::fs::write(d.join("setting.toml"), setting).unwrap();
    std::fs::write(d.join("seq_a1.2_case1.csv"), seq).unwrap();
    let out = d.join("out");
    let o = Command::new(env!("CARGO_BIN_EXE_sim"))
        .args(["--setup", d.join("setup.toml").to_str().unwrap()])
        .args(["--setting", d.join("setting.toml").to_str().unwrap()])
        .args(["--seq", d.join("seq_a1.2_case1.csv").to_str().unwrap()])
        .args(["--seed", &seed.to_string()])
        .args(["--out", out.to_str().unwrap()])
        .args(["--log-level", "full"])
        .output()
        .unwrap();
    let lb = setup
        .lines()
        .find_map(|l| l.strip_prefix("lb = "))
        .unwrap()
        .trim_matches('"');
    let stem = format!("{lb}_none_{seed}");
    Run {
        status: o.status,
        stderr: String::from_utf8_lossy(&o.stderr).into(),
        csv: std::fs::read_to_string(out.join(format!("{stem}.csv"))).ok(),
        events: std::fs::read_to_string(out.join(format!("{stem}.events.jsonl"))).ok(),
    }
}

fn col(csv: &str, name: &str) -> Vec<String> {
    let mut lines = csv.lines();
    let h: Vec<&str> = lines.next().unwrap().split(',').collect();
    let i = h.iter().position(|c| *c == name).unwrap();
    lines
        .map(|l| l.split(',').nth(i).unwrap().to_string())
        .collect()
}

/// Event-log lines with "ev" == `ev`.
fn events(log: &str, ev: &str) -> Vec<serde_json::Value> {
    log.lines()
        .map(|l| serde_json::from_str::<serde_json::Value>(l).unwrap())
        .filter(|v| v["ev"] == ev)
        .collect()
}

fn setup(lb: &str) -> String {
    format!("lb = \"{lb}\"\nfeatures = \"none\"\n")
}

#[test]
fn rr_alternates_sites_and_latency_is_exact() {
    let d = dir("rr");
    let st = setting(&[site("s1", "h1", 10.0), site("s2", "h2", 20.0)]);
    let r = run_sim(&d, &setup("rr"), &st, &seq(&[0, 1000, 2000]), 1);
    assert!(r.status.success(), "{}", r.stderr);
    let csv = r.csv.unwrap();
    // rr: s1, s2, s1. s1: 10 + 100 + 200 + 25 + 10.9 + 30 = 375.9; s2: 20 + 325 + 21.8 + 30 = 396.8
    assert_eq!(col(&csv, "worker"), ["s1", "s2", "s1"]);
    assert_eq!(col(&csv, "latency_ms"), ["376", "397", "376"]);
    assert_eq!(col(&csv, "wait_ms"), ["0", "0", "0"]);
    assert_eq!(col(&csv, "status"), ["200", "200", "200"]);
    // one select decision per request, in the event log
    let sel = events(&r.events.unwrap(), "select");
    assert_eq!(sel.len(), 3);
    assert_eq!(sel[1]["site"], "s2");
    assert_eq!(sel[1]["policy"], "rr");
}

#[test]
fn throttled_parks_at_main_fifo_and_retries_on_release() {
    let d = dir("throttled");
    let st = setting(&[site("s1", "h1", 10.0)]);
    // limit 1, one site: req 1 and 2 park; each is selected when the one before completes
    // (complete() after the whole body: done = 375.9 after its select).
    let r = run_sim(&d, &setup("throttled"), &st, &seq(&[0, 1, 2]), 1);
    assert!(r.status.success(), "{}", r.stderr);
    let csv = r.csv.unwrap();
    // req1: select at 375.9 -> wait 374.9, done 751.8 -> latency 750.8
    // req2: select at 751.8 -> wait 749.8, done 1127.7 -> latency 1125.7
    assert_eq!(col(&csv, "wait_ms"), ["0", "375", "750"]);
    assert_eq!(col(&csv, "latency_ms"), ["376", "751", "1126"]);
    // experiment schema: queue_ms = main wait + site queue (site queue 0 here)
    assert_eq!(col(&csv, "queue_ms"), ["0", "375", "750"]);
    let log = r.events.unwrap();
    assert_eq!(events(&log, "park").len(), 2);
    let sel: Vec<u64> = events(&log, "select")
        .iter()
        .map(|v| v["req"].as_u64().unwrap())
        .collect();
    assert_eq!(sel, [0, 1, 2]);
}

#[test]
fn mct_feedback_equals_the_real_servers() {
    let d = dir("mct_fb");
    let st = setting(&[site("om1", "om", 10.0)]);
    let r = run_sim(&d, &setup("mct_const"), &st, &seq(&[0]), 1);
    assert!(r.status.success(), "{}", r.stderr);
    let log = r.events.unwrap();
    // send 0 -> head at main 335 + 10.9 = 345.9 -> 345 ms; t_net = 345 - (0 + 100 + 200) = 45;
    // MCT's network sample = t_net + t_asset = 145 ms; t_work = 200 ms
    let c = &events(&log, "complete")[0];
    assert_eq!(c["policy"], "mct");
    assert_eq!(c["t_net_s"], 0.145);
    assert_eq!(c["t_work_s"], 0.2);
    let s = &events(&log, "select")[0];
    assert_eq!(s["estimates"].as_array().unwrap().len(), 1);
}

#[test]
fn mct_loads_the_old_cost_model_from_the_setup() {
    let d = dir("mct_model");
    let sp = Path::new(env!("CARGO_MANIFEST_DIR")).join("../stat_predict");
    let path = "/offload/show/f1.json/0/10/1280/720/driver/landscape/2/driver|race/race|Off";
    let st = setting(&[site("om1", "om", 10.0), site("rs1", "rs", 20.0)]);
    let su = format!(
        "{}cost_coef = \"{}\"\ncost_features = \"{}\"\n",
        setup("mct"),
        sp.join("coef.csv").display(),
        sp.join("features.csv").display()
    );
    let q = format!("req_idx,t_ms,path\n0,0,{path}\n");
    let r = run_sim(&d, &su, &st, &q, 1);
    assert!(r.status.success(), "{}", r.stderr);
    let s = &events(&r.events.unwrap(), "select")[0];
    assert!(s["work_s"].as_f64().unwrap() > 0.0, "{s}");
    assert_eq!(s["fallback"], false);

    let bad = format!("{}cost_coef = \"/nonexistent/coef.csv\"\n", setup("mct"));
    let r = run_sim(&d, &bad, &st, &q, 1);
    assert!(!r.status.success());
    assert!(r.stderr.contains("coef.csv"), "{}", r.stderr);
}

#[test]
fn same_seed_gives_byte_identical_output() {
    let st = setting(&[site("s1", "h1", 10.0), site("s2", "h1", 20.0)]);
    let q = seq(&[0, 5, 10, 400, 401]);
    let a = run_sim(&dir("det_a"), &setup("throttled2"), &st, &q, 9);
    let b = run_sim(&dir("det_b"), &setup("throttled2"), &st, &q, 9);
    assert!(a.status.success(), "{}", a.stderr);
    assert_eq!(a.csv.unwrap(), b.csv.unwrap());
    // the header names the (different) seq path; every event line must match
    let body = |s: String| s.lines().skip(1).collect::<Vec<_>>().join("\n");
    assert_eq!(body(a.events.unwrap()), body(b.events.unwrap()));
}

#[test]
fn refuses_trace_kind_and_asset_cache_without_file_list() {
    let d = dir("refuse");
    let st = format!("name = \"t\"\n{}", site("s1", "h1", 10.0)); // slots default to 'trace'
    let r = run_sim(&d, &setup("rr"), &st, &seq(&[0]), 1);
    assert!(!r.status.success());
    assert!(r.stderr.contains("trace"), "{}", r.stderr);

    let st = setting(&[site("s1", "h1", 10.0)]);
    // 'fixed' asset slot has no per-file list: an asset cache cannot be simulated
    let su = format!("{}asset_cache_mib = 50\n", setup("rr"));
    let r = run_sim(&d, &su, &st, &seq(&[0]), 1);
    assert!(!r.status.success());
    assert!(r.stderr.contains("files"), "{}", r.stderr);
}

#[test]
fn unknown_policy_is_an_error() {
    let d = dir("unknown_lb");
    let st = setting(&[site("s1", "h1", 10.0)]);
    let r = run_sim(&d, &setup("nope"), &st, &seq(&[0]), 1);
    assert!(!r.status.success());
    assert!(r.stderr.contains("Unknown policy"), "{}", r.stderr);
}
