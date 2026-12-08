//! Seam S1 (D162), v2 ticket 06: merged prefetch in the `sim` binary, a copy of the real one (D175 Q3;
//! rust_server main_server.rs serve_offload + lib_segment.rs prefetch_task, rust_obm MergedPrefetch):
//! every real arrival feeds observe() ("2 continue": segment k-1 and k within window -> prefetch k+1);
//! prefetch lookup = cached (peek) -> skip, in the in-flight table -> skip, else a speculative leader that
//! goes through the same LB (parks when throttled); published at its Done, then HELD `prefetch_hold_s` in
//! the table (later requests get it at once); at hold end read (joined > 0) + segment cache on -> cache add.
//! Coalesce off: real requests only FOLLOW a prefetch. Followers: worker 'prefetch', done = publish + 4 ms.
//!
//! Fixed models: asset 100, work 200, U 25, body 30 ms; one site rtt 10 (legs 10 + 10.9):
//! one render = 375.9 ms, the site is busy 325 ms of it. Show forest720_leaves.json has segments 0..2,
//! so S0 then S1 (within 30 s) prefetch S2 and nothing else.

use std::path::{Path, PathBuf};
use std::process::Command;

const S: [&str; 3] = [
    "/offload/show/forest720_leaves.json/0/10/1280/720/x",
    "/offload/show/forest720_leaves.json/10/20/1280/720/x",
    "/offload/show/forest720_leaves.json/20/30/1280/720/x",
];

fn dir(name: &str) -> PathBuf {
    let d = Path::new(env!("CARGO_TARGET_TMPDIR"))
        .join("prefetch")
        .join(name);
    let _ = std::fs::remove_dir_all(&d);
    std::fs::create_dir_all(&d).unwrap();
    d
}

const SETTING: &str = "name = \"t\"\n[models.asset]\nkind = \"fixed\"\nms = 100.0\n[models.work]\nkind = \"fixed\"\nms = 200.0\n\
[models.u]\nkind = \"fixed\"\nms = 25.0\n[models.body]\nkind = \"fixed\"\nms = 30.0\n\
[[site]]\nname = \"s1\"\nhost = \"h\"\nrtt_ms = 10.0\ndecode = \"gpu\"\nrender = \"gpu\"\nencode = \"cpu\"\ncpus = 4\nmachine = \"om\"\n";

struct Run {
    ok: bool,
    stderr: String,
    csv: String,
    resolved: String,
    prefetch: String,
    events: String,
}

/// seq = (t_ms, segment index into S)
fn run(name: &str, lb: &str, extra: &str, seq: &[(u32, usize)]) -> Run {
    let d = dir(name);
    std::fs::write(
        d.join("setup.toml"),
        format!("lb = \"{lb}\"\nfeatures = \"P\"\nprefetch = 1\n{extra}"),
    )
    .unwrap();
    std::fs::write(d.join("setting.toml"), SETTING).unwrap();
    let mut s = String::from("req_idx,t_ms,path\n");
    for (i, (t, k)) in seq.iter().enumerate() {
        s += &format!("{i},{t},{}\n", S[*k]);
    }
    std::fs::write(d.join("seq.csv"), s).unwrap();
    let out = d.join("out");
    let o = Command::new(env!("CARGO_BIN_EXE_sim"))
        .args(["--setup", d.join("setup.toml").to_str().unwrap()])
        .args(["--setting", d.join("setting.toml").to_str().unwrap()])
        .args(["--seq", d.join("seq.csv").to_str().unwrap()])
        .args(["--seed", "1"])
        .args(["--out", out.to_str().unwrap()])
        .args(["--log-level", "full"])
        .output()
        .unwrap();
    let f = |ext: &str| {
        std::fs::read_to_string(out.join(format!("{lb}_P_1.{ext}"))).unwrap_or_default()
    };
    Run {
        ok: o.status.success(),
        stderr: String::from_utf8_lossy(&o.stderr).into(),
        csv: f("csv"),
        resolved: f("resolved.toml"),
        prefetch: f("prefetch.csv"),
        events: f("events.jsonl"),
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

fn val(r: &str, key: &str) -> String {
    r.lines()
        .find_map(|l| l.strip_prefix(&format!("{key} = ")))
        .unwrap_or_else(|| panic!("{key} not in resolved.toml"))
        .trim_matches('"')
        .to_string()
}

const SLFU: &str = "segment_cache_mib = 100\nsegment_cache_policy = \"lfu\"\n";

#[test]
fn request_joins_a_prefetch_in_flight() {
    // S1 at 1000 issues prefetch S2 (same time, behind S1 at the site): starts 1335, done 1700.9.
    // S2 at 1200 follows it: 1700.9 + 4 - 1200 = 504.9
    let r = run("inflight", "rr", "", &[(0, 0), (1000, 1), (1200, 2)]);
    assert!(r.ok, "{}", r.stderr);
    assert_eq!(col(&r.csv, "worker"), ["s1", "s1", "prefetch"]);
    assert_eq!(col(&r.csv, "latency_ms"), ["376", "376", "505"]);
    assert_eq!(col(&r.csv, "wait_ms")[2], "501");
    assert_eq!(col(&r.csv, "leader_req")[2], "p1");
    for (k, v) in [
        ("prefetch_issued", "1"),
        ("prefetch_done", "1"),
        ("prefetch_read", "1"),
        ("prefetch_join_inflight", "1"),
        ("prefetch_join_held", "0"),
        ("pushed_jobs", "1"),
    ] {
        assert_eq!(val(&r.resolved, k), v, "{k}");
    }
    // sidecar: target, trigger 1, issue 1000, select 1000, site s1, queue 325, publish 1701, 1 reader
    assert_eq!(col(&r.prefetch, "trigger"), ["1"]);
    assert_eq!(col(&r.prefetch, "site"), ["s1"]);
    assert_eq!(col(&r.prefetch, "queue_ms"), ["325"]);
    assert_eq!(col(&r.prefetch, "publish_ms"), ["1701"]);
    assert_eq!(col(&r.prefetch, "readers"), ["1"]);
    assert_eq!(col(&r.prefetch, "outcome"), ["cache off"]);
    assert!(r.events.contains("\"ev\":\"prefetch_issue\""));
}

#[test]
fn request_reads_a_held_prefetch_then_the_cache_has_it() {
    // S2 at 5000: published at 1700.9, held until 31700.9 -> served at once (4 ms); read + Slfu on ->
    // cache add at hold end; S2 at 40000 = cache hit
    let r = run(
        "held",
        "rr",
        SLFU,
        &[(0, 0), (1000, 1), (5000, 2), (40000, 2)],
    );
    assert!(r.ok, "{}", r.stderr);
    assert_eq!(col(&r.csv, "worker"), ["s1", "s1", "prefetch", "cache"]);
    assert_eq!(col(&r.csv, "latency_ms")[2], "4");
    assert_eq!(val(&r.resolved, "prefetch_join_held"), "1");
    assert_eq!(col(&r.prefetch, "outcome"), ["cache added"]);
}

#[test]
fn unread_prefetch_expires_and_is_not_cached() {
    let r = run("unread", "rr", SLFU, &[(0, 0), (1000, 1), (40000, 2)]);
    assert!(r.ok, "{}", r.stderr);
    assert_eq!(col(&r.csv, "worker"), ["s1", "s1", "s1"]);
    assert_eq!(val(&r.resolved, "prefetch_read"), "0");
    assert_eq!(col(&r.prefetch, "outcome"), ["not read"]);
    assert_eq!(col(&r.prefetch, "readers"), ["0"]);
}

#[test]
fn throttled_parks_a_prefetch_in_the_main_fifo() {
    // throttled (1 per site): the prefetch waits until S1 is done (1375.9), then renders
    let r = run("park", "throttled", "", &[(0, 0), (1000, 1)]);
    assert!(r.ok, "{}", r.stderr);
    assert_eq!(col(&r.prefetch, "issue_ms"), ["1000"]);
    assert_eq!(col(&r.prefetch, "select_ms"), ["1376"]);
    assert!(
        r.events
            .lines()
            .any(|l| l.contains("\"ev\":\"park\"") && l.contains("\"kind\":\"prefetch\""))
    );
}

#[test]
fn coalesce_leader_in_flight_makes_the_prefetch_skip() {
    // C + P: S2 at 900 leads (table entry); S1 at 1000 would prefetch S2 -> skip 'in flight'
    let r = run(
        "cp_skip",
        "rr",
        "coalesce = 1\n",
        &[(0, 0), (900, 2), (1000, 1)],
    );
    assert!(r.ok, "{}", r.stderr);
    assert_eq!(val(&r.resolved, "prefetch_issued"), "0");
    assert_eq!(val(&r.resolved, "prefetch_skip_inflight"), "1");
    assert!(r.events.contains("\"ev\":\"prefetch_skip\""));
}

#[test]
fn cached_target_makes_the_prefetch_skip() {
    // S2 rendered and cached first (done 375.9 + 0), then S0, S1 -> target S2 cached -> skip (peek)
    let r = run("cached", "rr", SLFU, &[(0, 2), (1000, 0), (2000, 1)]);
    assert!(r.ok, "{}", r.stderr);
    assert_eq!(val(&r.resolved, "prefetch_skip_cached"), "1");
    assert_eq!(val(&r.resolved, "prefetch_issued"), "0");
}
