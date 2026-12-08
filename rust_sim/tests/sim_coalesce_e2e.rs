//! Seam S1 (D162), v2 ticket 05: coalescing in the `sim` binary. Real rule (rust_server lib_segment.rs
//! segment_lookup, LookupMode::Real): cache hit -> served at main; coalesce on -> the first request of a path
//! LEADS (table entry until its body is at main = complete()), later ones FOLLOW: never reach a site, done at
//! the leader's publish + hit send time (D175 Q1); a failed (504) leader gives its followers 502.
//! Helpers copied from sim_cache_e2e.rs:
//! the `sim` binary with the Slfu segment cache (at main) and the Alfu asset cache
//! (per site), ticket 04f. Real behaviour (rust_server lib_segment.rs / offload_server.rs):
//! segment hit = served at main (~4 ms, no LB call), a miss is added after its body is at main;
//! asset cache = per site, per resource file: hits cost `hit_file_ms`, only missed files pay the
//! network fetch, missed files are added. Both use rust_obm's CacheIndex (= PolicyCache policy).
//! Bin caches (v2 ticket 03): rust_obm BinIndex, bin picked at add by BinCache::cost_s(fb, site config).

use std::path::{Path, PathBuf};
use std::process::Command;

fn dir(name: &str) -> PathBuf {
    let d = Path::new(env!("CARGO_TARGET_TMPDIR"))
        .join("cache")
        .join(name);
    let _ = std::fs::remove_dir_all(&d);
    std::fs::create_dir_all(&d).unwrap();
    d
}

/// Paths /a (files s1 1 kB, s2 1 kB, v1 2 MB video; resp 2 MB) and /b (s1 + s3; resp 1 MB).
/// Network (D169) per request q0 4 + 0 RTT, per fetch e0 5 + R 2 RTT, video 1 RTT ms per MB; body a0 1,
/// rest 0. Work / U fixed. /a no cache = 4 + 3 x 25 + 2 MB x 10 = 99.
fn files(d: &Path) {
    std::fs::write(
        d.join("asset_paths.csv"),
        "path,n_small,n_dup,small_bytes,n_video,video_bytes,resp_bytes,n_next,next_bytes\n/a,2,0,2000,1,2000000,2000000,0,0\n/b,2,0,2000,0,0,1000000,0,0\n",
    )
    .unwrap();
    std::fs::write(
        d.join("asset_files.csv"),
        "path_idx,resource,bytes,next\n0,/s1,1000,0\n0,/s2,1000,0\n0,/v1,2000000,0\n1,/s1,1000,0\n1,/s3,1000,0\n",
    )
    .unwrap();
    std::fs::write(
        d.join("network.toml"),
        "[asset]\ne0_ms = 5.0\nr_rtt = 2.0\nq0_ms = 4.0\nq1_rtt = 0.0\nnocache_rtt = 0.0\nv1_rtt_per_mb = 1.0\nv2_rtt2_per_mb = 0.0\n[body]\na0_ms = 1.0\na_rtt = 0.0\nb0_ms_per_mb = 0.0\nb_rtt_per_mb = 0.0\n",
    )
    .unwrap();
}

fn setting(d: &Path, hit_file_ms: f64) -> String {
    let p = |f: &str| d.join(f).display().to_string();
    format!(
        "name = \"t\"\n[models.work]\nkind = \"fixed\"\nms = 100.0\n[models.u]\nkind = \"fixed\"\nms = 0.0\n\
         [models.asset]\nkind = \"mechanistic\"\nnetwork = \"{}\"\npaths = \"{}\"\nfiles = \"{}\"\nhit_file_ms = {hit_file_ms}\n\
         [models.body]\nkind = \"mechanistic\"\nnetwork = \"{}\"\npaths = \"{}\"\n\
         [[site]]\nname = \"s1\"\nhost = \"h\"\nrtt_ms = 10.0\ndecode = \"gpu\"\nrender = \"gpu\"\nencode = \"cpu\"\ncpus = 4\nmachine = \"om\"\n",
        p("network.toml"),
        p("asset_paths.csv"),
        p("asset_files.csv"),
        p("network.toml"),
        p("asset_paths.csv"),
    )
}

struct Run {
    ok: bool,
    stderr: String,
    csv: String,
    resolved: String,
}

fn run(d: &Path, features: &str, extra: &str, setting: &str, seq: &[(u32, &str)]) -> Run {
    std::fs::write(
        d.join("setup.toml"),
        format!("lb = \"rr\"\nfeatures = \"{features}\"\n{extra}"),
    )
    .unwrap();
    std::fs::write(d.join("setting.toml"), setting).unwrap();
    let mut s = String::from("req_idx,t_ms,path\n");
    for (i, (t, p)) in seq.iter().enumerate() {
        s += &format!("{i},{t},{p}\n");
    }
    std::fs::write(d.join("seq.csv"), s).unwrap();
    let out = d.join("out");
    let o = Command::new(env!("CARGO_BIN_EXE_sim"))
        .args(["--setup", d.join("setup.toml").to_str().unwrap()])
        .args(["--setting", d.join("setting.toml").to_str().unwrap()])
        .args(["--seq", d.join("seq.csv").to_str().unwrap()])
        .args(["--seed", "1"])
        .args(["--out", out.to_str().unwrap()])
        .args(["--log-level", "off"])
        .output()
        .unwrap();
    Run {
        ok: o.status.success(),
        stderr: String::from_utf8_lossy(&o.stderr).into(),
        csv: std::fs::read_to_string(out.join(format!("rr_{features}_1.csv"))).unwrap_or_default(),
        resolved: std::fs::read_to_string(out.join(format!("rr_{features}_1.resolved.toml")))
            .unwrap_or_default(),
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

const SEG: &str = "segment_cache_mib = 100\nsegment_cache_policy = \"lfu\"\n";
const C: &str = "coalesce = 1\n";

#[test]
fn second_request_in_flight_follows_the_first() {
    let d = dir("c_follow");
    files(&d);
    // /a alone = 220.9 ms (sim_cache_e2e); req 1 at 100 follows: done 220.9 + hit 4 = 224.9 -> 124.9
    let r = run(
        &d,
        "C",
        C,
        &setting(&d, 0.0),
        &[(0, "/a"), (100, "/a"), (300, "/a")],
    );
    assert!(r.ok, "{}", r.stderr);
    assert_eq!(col(&r.csv, "worker"), ["s1", "coalesce", "s1"]);
    assert_eq!(col(&r.csv, "latency_ms"), ["221", "125", "221"]);
    assert_eq!(col(&r.csv, "wait_ms"), ["0", "121", "0"]);
    assert_eq!(col(&r.csv, "work_ms"), ["100", "0", "100"]);
    assert_eq!(col(&r.csv, "size_bytes"), ["2000000", "2000000", "2000000"]);
    assert_eq!(col(&r.csv, "leader_req"), ["", "0", ""]);
    assert_eq!(resolved_val(&r.resolved, "coalesce_followers"), "1");
    assert_eq!(resolved_val(&r.resolved, "coalesce_leads"), "2");
}

#[test]
fn coalesce_off_renders_twice() {
    let d = dir("c_off");
    files(&d);
    let r = run(&d, "none", "", &setting(&d, 0.0), &[(0, "/a"), (100, "/a")]);
    assert!(r.ok, "{}", r.stderr);
    assert_eq!(col(&r.csv, "worker"), ["s1", "s1"]);
    assert!(!r.csv.lines().next().unwrap().contains("leader_req"));
}

#[test]
fn coalesce_with_slfu_hits_after_the_leader_published() {
    let d = dir("c_slfu");
    files(&d);
    let r = run(
        &d,
        "SlfuC",
        &format!("{SEG}{C}"),
        &setting(&d, 0.0),
        &[(0, "/a"), (100, "/a"), (300, "/a"), (310, "/b")],
    );
    assert!(r.ok, "{}", r.stderr);
    assert_eq!(col(&r.csv, "worker"), ["s1", "coalesce", "cache", "s1"]);
}

#[test]
fn failed_leader_gives_its_follower_502() {
    let d = dir("c_502");
    files(&d);
    // gateway timeout 150 ms: leader (221) -> 504 at 150; follower (at 100) -> 502 after 50
    let st = format!("{}[timeouts]\nclient_ms = 150\n", setting(&d, 0.0));
    let r = run(&d, "C", C, &st, &[(0, "/a"), (100, "/a")]);
    assert!(r.ok, "{}", r.stderr);
    assert_eq!(col(&r.csv, "status"), ["504", "502"]);
    assert_eq!(col(&r.csv, "latency_ms"), ["150", "50"]);
    assert_eq!(col(&r.csv, "error"), ["timeout", "leader"]);
}

fn resolved_val(r: &str, key: &str) -> String {
    r.lines()
        .find_map(|l| l.strip_prefix(&format!("{key} = ")))
        .unwrap_or_else(|| panic!("{key} not in resolved.toml"))
        .trim_matches('"')
        .to_string()
}
