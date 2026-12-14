//! Seam S1, sim-scaleup ticket 01: clients IN THE LOOP (D189, D193).
//! seq t_ms = client SEND time; main arrival = send + one-way uplink (client RTT draw / 2), per-viewer FIFO
//! (arrival_i = max(send_i + up_i, arrival_{i-1})); client time = up + server latency + down (RTT / 2) +
//! bytes / bandwidth (200 only). No [clients] table = today's output, byte for byte.

use rust_sim::clients::{ClientClass, ClientsConfig};
use rust_sim::seed::Seeds;
use std::path::{Path, PathBuf};
use std::process::Command;

fn dir(name: &str) -> PathBuf {
    let d = Path::new(env!("CARGO_TARGET_TMPDIR"))
        .join("sim_clients_loop")
        .join(name);
    let _ = std::fs::remove_dir_all(&d);
    std::fs::create_dir_all(&d).unwrap();
    d
}

const SETUP: &str = "lb = \"rr\"\nfeatures = \"none\"\n";

/// One site; asset 100, work 200, U 25, body 30 ms.
const BASE: &str = "name = \"t\"\n[models.asset]\nkind = \"fixed\"\nms = 100.0\n[models.work]\nkind = \"fixed\"\nms = 200.0\n[models.u]\nkind = \"fixed\"\nms = 25.0\n[models.body]\nkind = \"fixed\"\nms = 30.0\n[[site]]\nname = \"s1\"\nhost = \"h1\"\nrtt_ms = 10.0\ndecode = \"gpu\"\nrender = \"gpu\"\nencode = \"cpu\"\ncpus = 4\nmachine = \"h1\"\n";

/// (name, share, rtt_ms, jitter_ms, bw_mbps)
type Cls = (&'static str, f64, f64, f64, f64);

fn clients_toml(classes: &[Cls]) -> String {
    let mut s = String::from("[clients]\nname = \"c\"\n");
    for (n, share, rtt, jit, bw) in classes {
        s += &format!(
            "[[clients.class]]\nname = \"{n}\"\nshare = {share:?}\nrtt_ms = {rtt:?}\njitter_ms = {jit:?}\nbw_mbps = {bw:?}\n"
        );
    }
    s
}

fn cfg(classes: &[Cls]) -> ClientsConfig {
    ClientsConfig {
        name: "c".into(),
        classes: classes
            .iter()
            .map(|&(n, share, rtt_ms, jitter_ms, bw_mbps)| ClientClass {
                name: n.into(),
                share,
                rtt_ms,
                jitter_ms,
                bw_mbps,
            })
            .collect(),
    }
}

/// rows: (t_ms, viewer_id); viewer column only when `viewers`.
fn seq(rows: &[(u32, u64)], viewers: bool) -> String {
    let mut s = String::from(if viewers {
        "req_idx,t_ms,path,viewer_id\n"
    } else {
        "req_idx,t_ms,path\n"
    });
    for (i, (t, v)) in rows.iter().enumerate() {
        if viewers {
            s += &format!("{i},{t},/p/{i},{v}\n");
        } else {
            s += &format!("{i},{t},/p/{i}\n");
        }
    }
    s
}

struct Run {
    ok: bool,
    stderr: String,
    csv: String,
}

fn run(d: &Path, setting: &str, seq: &str, seed: u64) -> Run {
    std::fs::write(d.join("setup.toml"), SETUP).unwrap();
    std::fs::write(d.join("setting.toml"), setting).unwrap();
    std::fs::write(d.join("seq.csv"), seq).unwrap();
    let out = d.join("out");
    let _ = std::fs::remove_dir_all(&out);
    let o = Command::new(env!("CARGO_BIN_EXE_sim"))
        .args(["--setup", d.join("setup.toml").to_str().unwrap()])
        .args(["--setting", d.join("setting.toml").to_str().unwrap()])
        .args(["--seq", d.join("seq.csv").to_str().unwrap()])
        .args(["--seed", &seed.to_string()])
        .args(["--out", out.to_str().unwrap()])
        .args(["--log-level", "off"])
        .output()
        .unwrap();
    Run {
        ok: o.status.success(),
        stderr: String::from_utf8_lossy(&o.stderr).into(),
        csv: std::fs::read_to_string(out.join(format!("rr_none_{seed}.csv"))).unwrap_or_default(),
    }
}

fn col(csv: &str, name: &str) -> Vec<String> {
    let mut lines = csv.lines();
    let h: Vec<&str> = lines.next().unwrap().split(',').collect();
    let i = h
        .iter()
        .position(|c| *c == name)
        .unwrap_or_else(|| panic!("no column {name}"));
    lines
        .map(|l| l.split(',').nth(i).unwrap().to_string())
        .collect()
}

fn num(csv: &str, name: &str) -> Vec<f64> {
    col(csv, name).iter().map(|x| x.parse().unwrap()).collect()
}

#[test]
fn far_client_sent_first_arrives_after_near_client() {
    let classes: [Cls; 2] = [("far", 1.0, 400.0, 0.0, 1e6), ("near", 1.0, 0.0, 0.0, 1e6)];
    let c = cfg(&classes);
    let s = Seeds::new(1);
    let far = (0..1000).find(|&v| c.class_of(v, &s) == 0).unwrap();
    let near = (0..1000).find(|&v| c.class_of(v, &s) == 1).unwrap();
    let d = dir("reorder");
    // far sends at 0 (arrives 200), near sends at 100 (arrives 100)
    let r = run(
        &d,
        &format!("{BASE}{}", clients_toml(&classes)),
        &seq(&[(0, far), (100, near)], true),
        1,
    );
    assert!(r.ok, "{}", r.stderr);
    assert_eq!(num(&r.csv, "arrive_us"), vec![200_000.0, 100_000.0]);
    assert_eq!(num(&r.csv, "sched_ms"), vec![0.0, 100.0]);
    let start = num(&r.csv, "start_us");
    assert!(start[1] < start[0], "near must be served first: {start:?}");
    assert_eq!(col(&r.csv, "client_class"), vec!["far", "near"]);
    assert_eq!(num(&r.csv, "client_up_ms"), vec![200.0, 0.0]);
    assert_eq!(num(&r.csv, "client_down_ms"), vec![200.0, 0.0]);
}

#[test]
fn one_client_never_overtakes_itself() {
    let classes: [Cls; 1] = [("j", 1.0, 100.0, 80.0, 1e6)];
    let c = cfg(&classes);
    // a seed where request 1's uplink draw is so much shorter that it would overtake request 0 (sent 1 ms earlier)
    let seed = (1..500)
        .find(|&sd| {
            let s = Seeds::new(sd);
            c.rtt_ms(0, 0, &s) / 2.0 > 1.0 + c.rtt_ms(0, 1, &s) / 2.0 + 5.0
        })
        .expect("no overtaking draw found");
    let d = dir("fifo");
    let r = run(
        &d,
        &format!("{BASE}{}", clients_toml(&classes)),
        &seq(&[(0, 7), (1, 7)], true),
        seed,
    );
    assert!(r.ok, "{}", r.stderr);
    let a = num(&r.csv, "arrive_us");
    let s = Seeds::new(seed);
    let up0 = c.rtt_ms(0, 0, &s) / 2.0;
    assert!(
        (a[0] / 1000.0 - up0).abs() < 1e-3,
        "arrive0 {} up0 {up0}",
        a[0]
    );
    assert_eq!(
        a[1], a[0],
        "FIFO: request 1 arrives with request 0, not before"
    );
    let up = num(&r.csv, "client_up_ms");
    assert!(
        (up[1] - (a[1] / 1000.0 - 1.0)).abs() < 1e-3,
        "up1 = arrival - send"
    );
}

#[test]
fn client_time_is_up_plus_latency_plus_down_plus_transfer() {
    // RTT 40 -> up 20 + down 20; transfer = size x 8 / (bw x 1000)
    let classes: [Cls; 1] = [("a", 1.0, 40.0, 0.0, 8.0)];
    let d = dir("formula");
    let r = run(
        &d,
        &format!("{BASE}{}", clients_toml(&classes)),
        &seq(&[(0, 1), (5000, 2)], true),
        3,
    );
    assert!(r.ok, "{}", r.stderr);
    let (lat, size, cl) = (
        num(&r.csv, "latency_ms"),
        num(&r.csv, "size_bytes"),
        num(&r.csv, "client_ms"),
    );
    for i in 0..2 {
        let want = 20.0 + lat[i] + 20.0 + size[i] * 8.0 / 8000.0;
        assert!((cl[i] - want).abs() < 1.0, "row {i}: {} vs {want}", cl[i]);
    }
}

#[test]
fn no_clients_table_and_zero_clients_give_the_same_server_rows() {
    let rows = [(0, 1), (10, 2), (10, 1), (400, 3), (405, 2)];
    let d = dir("off");
    let off = run(&d, BASE, &seq(&rows, true), 5);
    assert!(off.ok, "{}", off.stderr);
    assert!(!off.csv.lines().next().unwrap().contains("client_class"));
    let zero = run(
        &d,
        &format!("{BASE}{}", clients_toml(&[("z", 1.0, 0.0, 0.0, 1e12)])),
        &seq(&rows, true),
        5,
    );
    assert!(zero.ok, "{}", zero.stderr);
    let n_off = off.csv.lines().next().unwrap().split(',').count();
    let cut = |csv: &str| -> Vec<String> {
        csv.lines()
            .map(|l| l.split(',').take(n_off).collect::<Vec<_>>().join(","))
            .collect()
    };
    assert_eq!(cut(&zero.csv), cut(&off.csv));
}

#[test]
fn clients_need_a_viewer_id_column() {
    let d = dir("noviewer");
    let r = run(
        &d,
        &format!("{BASE}{}", clients_toml(&[("a", 1.0, 10.0, 0.0, 10.0)])),
        &seq(&[(0, 0), (10, 0)], false),
        1,
    );
    assert!(!r.ok);
    assert!(r.stderr.contains("viewer_id"), "{}", r.stderr);
}

#[test]
fn same_seed_same_output() {
    let classes: [Cls; 2] = [("a", 1.0, 30.0, 10.0, 50.0), ("b", 1.0, 80.0, 20.0, 5.0)];
    let rows: Vec<(u32, u64)> = (0..40).map(|i| (i * 37, (i % 9) as u64)).collect();
    let d = dir("determinism");
    let st = format!("{BASE}{}", clients_toml(&classes));
    let a = run(&d, &st, &seq(&rows, true), 11);
    let b = run(&d, &st, &seq(&rows, true), 11);
    assert!(a.ok, "{}", a.stderr);
    assert_eq!(a.csv, b.csv);
}
