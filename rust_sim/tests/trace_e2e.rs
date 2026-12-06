//! Seam S1 (D162): the `trace` binary end to end, small hand-made inputs with known answers.

use std::path::{Path, PathBuf};
use std::process::Command;

const HDR: &str = "req_idx,sched_ms,lag_ms,ttfb_ms,latency_ms,status,size_bytes,worker,net_ms,queue_ms,wait_ms,asset_ms,work_ms,decode_ms,render_ms,encode_ms,client_net_ms,send_epoch_ms,error,path";

fn dir(name: &str) -> PathBuf {
    let d = Path::new(env!("CARGO_TARGET_TMPDIR")).join(name);
    let _ = std::fs::remove_dir_all(&d);
    std::fs::create_dir_all(&d).unwrap();
    d
}

/// A real-run style row: (idx, sched, worker, net, asset, work, client_net).
fn row(idx: u32, sched: u32, worker: &str, net: u32, asset: u32, work: u32, body: u32) -> String {
    let lat = net + asset + work + body;
    format!(
        "{idx},{sched},0,{},{lat},200,1000,{worker},{net},0,0,{asset},{work},{},{},{},{body},0,,/p/{idx}",
        lat - 1,
        work / 2,
        work / 4,
        work - work / 2 - work / 4
    )
}

fn site(name: &str, host: &str, rtt: f64) -> String {
    format!(
        "[[site]]\nname = \"{name}\"\nhost = \"{host}\"\nrtt_ms = {rtt}\ndecode = \"gpu\"\nrender = \"gpu\"\nencode = \"cpu\"\ncpus = 4\nmachine = \"{host}\"\n"
    )
}

struct Run {
    status: std::process::ExitStatus,
    stderr: String,
    csv: Option<String>,
}

fn run_trace(d: &Path, setup: &str, setting: &str, rows: &[String], seed: u64) -> Run {
    std::fs::write(d.join("setup.toml"), setup).unwrap();
    std::fs::write(d.join("setting.toml"), setting).unwrap();
    std::fs::write(d.join("real.csv"), format!("{HDR}\n{}\n", rows.join("\n"))).unwrap();
    let out = d.join("out");
    let o = Command::new(env!("CARGO_BIN_EXE_trace"))
        .args(["--setup", d.join("setup.toml").to_str().unwrap()])
        .args(["--setting", d.join("setting.toml").to_str().unwrap()])
        .args(["--run", d.join("real.csv").to_str().unwrap()])
        .args(["--seed", &seed.to_string()])
        .args(["--out", out.to_str().unwrap()])
        .args(["--log-level", "full"])
        .output()
        .unwrap();
    let csv = std::fs::read_to_string(out.join(format!("mct_none_{seed}.csv"))).ok();
    Run {
        status: o.status,
        stderr: String::from_utf8_lossy(&o.stderr).into(),
        csv,
    }
}

/// column `name` of every data row
fn col(csv: &str, name: &str) -> Vec<String> {
    let mut lines = csv.lines();
    let h: Vec<&str> = lines.next().unwrap().split(',').collect();
    let i = h.iter().position(|c| *c == name).unwrap();
    lines
        .map(|l| l.split(',').nth(i).unwrap().to_string())
        .collect()
}

const SETUP: &str = "lb = \"mct\"\nfeatures = \"none\"\n";

#[test]
fn one_site_fixed_times_give_exact_latency_and_fifo_queue() {
    let d = dir("one_site");
    let setting = format!("name = \"t\"\n{}", site("s1", "h1", 10.0));
    // d = 10: legs 1.0 d + 1.09 d = 20.9 ms; net 46 -> U = 25.1 ms.
    // req 0 at 0: site_arrive 10, start 10, asset 100, work 200, U 25.1 -> free 335.1,
    //   head 10.9 + body 30 -> done 376 -> latency 376 (= net + asset + work + body).
    // req 1 at 1: site_arrive 11, waits for free 335.1 -> queue 324.1;
    //   done = 335.1 + 100 + 200 + 25.1 + 10.9 + 30 = 701.1 -> latency 700.1 -> 700.
    let rows = [
        row(0, 0, "s1", 46, 100, 200, 30),
        row(1, 1, "s1", 46, 100, 200, 30),
    ];
    let r = run_trace(&d, SETUP, &setting, &rows, 1);
    assert!(r.status.success(), "{}", r.stderr);
    let csv = r.csv.unwrap();
    assert_eq!(col(&csv, "latency_ms"), ["376", "700"]);
    assert_eq!(col(&csv, "queue_ms"), ["0", "324"]);
    assert_eq!(col(&csv, "net_ms"), ["46", "46"]);
    assert_eq!(col(&csv, "site_free_us"), ["335100", "660200"]);
    assert_eq!(col(&csv, "worker"), ["s1", "s1"]);
}

#[test]
fn same_host_sites_slow_each_other_by_beta_with_reschedule() {
    let d = dir("beta");
    // rtt 0 -> legs 0; net 0 -> U 0; body 0. beta 0.5 -> rate 1 / 1.5 with one other busy site.
    let setting = format!(
        "name = \"t\"\nbeta = 0.5\n{}{}{}",
        site("a", "h1", 0.0),
        site("b", "h1", 0.0),
        site("c", "h2", 0.0)
    );
    // a: work 100 from 0. b: asset 50 then work 100 from 50.
    // 0-50 a alone (50 left); 50.. both at 2/3: a needs 75 -> done 125; b did 50 by 125,
    // then alone: 50 more -> done 175. c (other host, same times as a) is never slowed: 100.
    let rows = [
        row(0, 0, "a", 0, 0, 100, 0),
        row(1, 0, "b", 0, 50, 100, 0),
        row(2, 0, "c", 0, 0, 100, 0),
    ];
    let r = run_trace(&d, SETUP, &setting, &rows, 1);
    assert!(r.status.success(), "{}", r.stderr);
    let csv = r.csv.unwrap();
    assert_eq!(col(&csv, "latency_ms"), ["125", "175", "100"]);
    assert_eq!(col(&csv, "work_ms"), ["125", "125", "100"]);
    // k_eff: a had 1 other for 75 of 125 ms -> 0.6; b 1 other for 75 of 125 -> 0.6
    assert_eq!(col(&csv, "k_eff"), ["0.6000", "0.6000", "0.0000"]);
}

#[test]
fn same_seed_gives_byte_identical_output() {
    let setting = format!(
        "name = \"t\"\nbeta = 0.087\n{}{}",
        site("a", "h", 30.0),
        site("b", "h", 60.0)
    );
    let rows: Vec<String> = (0..50)
        .map(|i| {
            row(
                i,
                i * 37,
                if i % 3 == 0 { "b" } else { "a" },
                150 + i,
                300 + 7 * i,
                900 + 13 * i,
                20,
            )
        })
        .collect();
    let a = run_trace(&dir("det_a"), SETUP, &setting, &rows, 42)
        .csv
        .unwrap();
    let b = run_trace(&dir("det_b"), SETUP, &setting, &rows, 42)
        .csv
        .unwrap();
    assert_eq!(a, b);
    let ev_a =
        std::fs::read_to_string(dir_path("det_a").join("out/mct_none_42.events.jsonl")).unwrap();
    let ev_b =
        std::fs::read_to_string(dir_path("det_b").join("out/mct_none_42.events.jsonl")).unwrap();
    assert_eq!(ev_a.replace("det_a", "det_b"), ev_b);
    assert!(ev_a.lines().next().unwrap().contains("\"seeds\""));
}

fn dir_path(name: &str) -> PathBuf {
    Path::new(env!("CARGO_TARGET_TMPDIR")).join(name)
}

#[test]
fn unsupported_feature_is_refused() {
    let d = dir("refuse");
    let setting = format!("name = \"t\"\n{}", site("s1", "h1", 10.0));
    let r = run_trace(
        &d,
        "lb = \"mct\"\nfeatures = \"x\"\ncoalesce = 1\n",
        &setting,
        &[row(0, 0, "s1", 46, 1, 1, 1)],
        1,
    );
    assert!(!r.status.success());
    assert!(r.stderr.contains("coalesce"), "{}", r.stderr);
}

#[test]
fn slower_than_client_timeout_is_504() {
    let d = dir("timeout");
    let setting = format!(
        "name = \"t\"\n[timeouts]\nclient_ms = 500\n{}",
        site("s1", "h1", 10.0)
    );
    let rows = [
        row(0, 0, "s1", 46, 100, 200, 30),
        row(1, 1, "s1", 46, 100, 200, 30),
    ];
    let r = run_trace(&d, SETUP, &setting, &rows, 1);
    assert!(r.status.success(), "{}", r.stderr);
    let csv = r.csv.unwrap();
    assert_eq!(col(&csv, "status"), ["200", "504"]);
    assert_eq!(col(&csv, "latency_ms"), ["376", "500"]);
    assert_eq!(col(&csv, "error"), ["", "timeout"]);
}

#[test]
fn unknown_worker_is_an_error() {
    let d = dir("worker");
    let setting = format!("name = \"t\"\n{}", site("s1", "h1", 10.0));
    let r = run_trace(&d, SETUP, &setting, &[row(0, 0, "zz:7010", 46, 1, 1, 1)], 1);
    assert!(!r.status.success());
    assert!(r.stderr.contains("zz:7010"), "{}", r.stderr);
}
