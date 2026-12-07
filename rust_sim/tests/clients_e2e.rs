//! Seam S1 (D162) for ticket 06: `sim` -> `clients` end to end, and `clients` on a hand-made response CSV.

use std::path::{Path, PathBuf};
use std::process::{Command, Output};

fn dir(name: &str) -> PathBuf {
    let d = Path::new(env!("CARGO_TARGET_TMPDIR"))
        .join("clients")
        .join(name);
    let _ = std::fs::remove_dir_all(&d);
    std::fs::create_dir_all(&d).unwrap();
    d
}

fn clients(args: &[&str]) -> Output {
    Command::new(env!("CARGO_BIN_EXE_clients"))
        .args(args)
        .output()
        .unwrap()
}

fn col(csv: &str, name: &str) -> Vec<String> {
    let mut lines = csv.lines();
    let h: Vec<&str> = lines.next().unwrap().split(',').collect();
    let i = h.iter().position(|c| *c == name).unwrap();
    lines
        .map(|l| l.split(',').nth(i).unwrap().to_string())
        .collect()
}

/// Two classes, no jitter: viewer 7 / 8 land in whichever class the seed says; client = server + RTT + transfer.
const TWO: &str = "name = \"t\"\n[[class]]\nname = \"near\"\nshare = 1.0\nrtt_ms = 10.0\nbw_mbps = 8.0\n[[class]]\nname = \"far\"\nshare = 1.0\nrtt_ms = 200.0\nbw_mbps = 80.0\n";

#[test]
fn sim_then_clients_follows_viewers_and_reads_the_seq_from_the_run() {
    let d = dir("sim_then_clients");
    let site = "[[site]]\nname = \"s1\"\nhost = \"h\"\nrtt_ms = 0\ndecode = \"gpu\"\nrender = \"gpu\"\nencode = \"cpu\"\ncpus = 4\nmachine = \"h\"\n";
    let fixed = "[models.asset]\nkind = \"fixed\"\nms = 100.0\n[models.work]\nkind = \"fixed\"\nms = 200.0\n[models.u]\nkind = \"fixed\"\nms = 25.0\n[models.body]\nkind = \"fixed\"\nms = 30.0\n";
    std::fs::write(d.join("setup.toml"), "lb = \"rr\"\nfeatures = \"none\"\n").unwrap();
    std::fs::write(
        d.join("setting.toml"),
        format!("name = \"t\"\n{fixed}{site}"),
    )
    .unwrap();
    // sim-mode seq: viewer 7 asks twice, viewer 8 once
    std::fs::write(
        d.join("seq_a1.2.csv"),
        "req_idx,t_ms,path,viewer_id\n0,0,/p/0,7\n1,5000,/p/1,8\n2,10000,/p/2,7\n",
    )
    .unwrap();
    let s = Command::new(env!("CARGO_BIN_EXE_sim"))
        .args(["--setup", d.join("setup.toml").to_str().unwrap()])
        .args(["--setting", d.join("setting.toml").to_str().unwrap()])
        .args(["--seq", d.join("seq_a1.2.csv").to_str().unwrap()])
        .args(["--seed", "1", "--out", d.join("run").to_str().unwrap()])
        .output()
        .unwrap();
    assert!(s.status.success(), "{}", String::from_utf8_lossy(&s.stderr));
    std::fs::write(d.join("c.toml"), TWO).unwrap();
    let resp = d.join("run/rr_none_1.csv");
    let out = d.join("rr_none_1_clients.csv");
    let o = clients(&[
        "--resp",
        resp.to_str().unwrap(),
        "--clients",
        d.join("c.toml").to_str().unwrap(),
        "--seed",
        "5",
        "--out",
        out.to_str().unwrap(),
    ]);
    assert!(o.status.success(), "{}", String::from_utf8_lossy(&o.stderr));
    let csv = std::fs::read_to_string(&out).unwrap();
    let class = col(&csv, "client_class");
    assert_eq!(class[0], class[2], "same viewer -> same class");
    let (lat, cli) = (col(&csv, "latency_ms"), col(&csv, "client_ms"));
    for i in 0..3 {
        let rtt = if class[i] == "near" { 10.0 } else { 200.0 };
        let l: f64 = lat[i].parse().unwrap();
        let c: f64 = cli[i].parse().unwrap();
        assert!((c - (l + rtt)).abs() < 0.11, "row {i}: {c} vs {l} + {rtt}"); // fixed body: size 0
    }
    let sum = std::fs::read_to_string(d.join("rr_none_1_clients.summary.csv")).unwrap();
    assert!(sum.starts_with("scope,n,server_mean_ms"));
    assert!(sum.lines().nth(1).unwrap().starts_with("all,3,"));
    // same seed -> same output (deterministic)
    let out2 = d.join("again.csv");
    clients(&[
        "--resp",
        resp.to_str().unwrap(),
        "--clients",
        d.join("c.toml").to_str().unwrap(),
        "--seed",
        "5",
        "--out",
        out2.to_str().unwrap(),
    ]);
    assert_eq!(std::fs::read_to_string(&out2).unwrap(), csv);
}

#[test]
fn transfer_term_non_200_rows_and_experiment_seq_refused() {
    let d = dir("hand_made");
    std::fs::write(
        d.join("resp.csv"),
        "req_idx,latency_ms,status,size_bytes\n0,1000,200,1000000\n1,30000,504,0\n",
    )
    .unwrap();
    std::fs::write(
        d.join("seq.csv"),
        "req_idx,t_ms,path,viewer_id\n0,0,/p,1\n1,10,/p,2\n",
    )
    .unwrap();
    std::fs::write(
        d.join("one.toml"),
        "name = \"one\"\n[[class]]\nname = \"c\"\nshare = 1\nrtt_ms = 50\nbw_mbps = 8\n",
    )
    .unwrap();
    let out = d.join("out.csv");
    let a = |seq: &Path| {
        clients(&[
            "--resp",
            d.join("resp.csv").to_str().unwrap(),
            "--clients",
            d.join("one.toml").to_str().unwrap(),
            "--seed",
            "1",
            "--out",
            out.to_str().unwrap(),
            "--seq",
            seq.to_str().unwrap(),
        ])
    };
    let o = a(&d.join("seq.csv"));
    assert!(o.status.success(), "{}", String::from_utf8_lossy(&o.stderr));
    let csv = std::fs::read_to_string(&out).unwrap();
    // 1 MB at 8 Mbit/s = 1000 ms + 50 ms RTT + 1000 ms server
    assert_eq!(col(&csv, "client_ms"), vec!["2050.0", ""]);
    // an experiment seq (no viewer_id) is refused
    std::fs::write(d.join("exp.csv"), "req_idx,t_ms,path\n0,0,/p\n1,10,/p\n").unwrap();
    let o = a(&d.join("exp.csv"));
    assert!(!o.status.success());
    assert!(String::from_utf8_lossy(&o.stderr).contains("viewer_id"));
}
