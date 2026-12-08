//! Seam S1 (D162), v2 ticket 09: partial segment cache (PSC) in the `sim` binary, a copy of the real
//! main server (rust_server lib_segment.rs fetch_segment + finish_psc): on a segment cache miss the
//! UNCHANGED rust_obm PscPolicy::decide (sim seconds; cached = PSC store peek; cost = the policies' old
//! cost model on the gpu reference site) gives Plain(why) / Create / Rebuild; the REAL request itself
//! renders the pair / rebuild; a pair's sub enters the PSC store (CacheIndex, psc_mib + psc_policy)
//! when the request is done, then its 'creating' guard is dropped.
//!
//! Fixed models: asset 100, work 200, U 25, body 30 ms; one site rtt 10 (legs 10 + 10.9): one render
//! = 375.9 ms, the site is busy 325 ms of it. Path P (forecast, 4 roots) has cut k=3 with save
//! 5.89 s on the reference site (real log: 'create k=3 | full 8.42 s rebuild 2.53 s'); NH (f1_full
//! race) has cuts that save < 1 s ('not heavy' in the real logs).

use std::path::{Path, PathBuf};
use std::process::Command;

const P: &str = "/offload/show/forecast.json/0/10/1280/720/core/landscape/4/map|map_colour/weather|Meteorological/presenter|hearing/presenter_chroma|chroma/time|time";
const NH: &str = "/offload/show/f1_full.json/0/10/1280/720/race/landscape/4/race|race/driver|Sam/track|track/drivers|Sam";
const KEY: &str = "forecast.json/1280/720/core/landscape/3/map|map_colour/presenter_chroma|chroma/presenter|hearing/weather|Meteorological|0";

fn dir(name: &str) -> PathBuf {
    let d = Path::new(env!("CARGO_TARGET_TMPDIR"))
        .join("psc")
        .join(name);
    let _ = std::fs::remove_dir_all(&d);
    std::fs::create_dir_all(&d).unwrap();
    d
}

fn repo(p: &str) -> String {
    format!("{}/../{p}", env!("CARGO_MANIFEST_DIR"))
}

const SETTING: &str = "name = \"t\"\n[models.asset]\nkind = \"fixed\"\nms = 100.0\n[models.work]\nkind = \"fixed\"\nms = 200.0\n\
[models.u]\nkind = \"fixed\"\nms = 25.0\n[models.body]\nkind = \"fixed\"\nms = 30.0\n\
[models.psc]\nkind = \"fixed\"\nsub_bytes = 800000\n\
[[site]]\nname = \"s1\"\nhost = \"h\"\nrtt_ms = 10.0\ndecode = \"gpu\"\nrender = \"gpu\"\nencode = \"cpu\"\ncpus = 4\nmachine = \"om\"\n";

fn psc_setup(extra: &str) -> String {
    format!(
        "lb = \"rr\"\nfeatures = \"PSC11\"\npsc_mib = 50\npsc_policy = \"lfu\"\npsc_heavy_s = 1.0\npsc_step_s = 1.0\n\
psc_thr = 2\npsc_window_s = 600.0\npsc_cuts = \"{}\"\ncost_coef = \"{}\"\ncost_features = \"{}\"\n{extra}",
        repo("stat_predict/psc_cuts.csv"),
        repo("stat_predict/coef.csv"),
        repo("stat_predict/features.csv"),
    )
}

struct Run {
    ok: bool,
    stderr: String,
    csv: String,
    resolved: String,
    events: String,
}

fn run(name: &str, setup: &str, setting: &str, seq: &[(u32, &str)]) -> Run {
    let d = dir(name);
    std::fs::write(d.join("setup.toml"), setup).unwrap();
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
        .args(["--log-level", "full"])
        .output()
        .unwrap();
    let f = |ext: &str| {
        std::fs::read_to_string(out.join(format!("rr_PSC11_1.{ext}"))).unwrap_or_default()
    };
    Run {
        ok: o.status.success(),
        stderr: String::from_utf8_lossy(&o.stderr).into(),
        csv: f("csv"),
        resolved: f("resolved.toml"),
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
        .unwrap_or_else(|| panic!("{key} not in resolved.toml:\n{r}"))
        .trim_matches('"')
        .to_string()
}

/// The PSC notes of the event log: (event, req, whole line; the note detail is merged into it).
fn psc_events(ev: &str) -> Vec<(String, u64, serde_json::Value)> {
    ev.lines()
        .filter_map(|l| serde_json::from_str::<serde_json::Value>(l).ok())
        .filter(|v| v["ev"].as_str().is_some_and(|e| e.starts_with("psc_")))
        .map(|v| {
            (
                v["ev"].as_str().unwrap().to_string(),
                v["req"].as_u64().unwrap(),
                v.clone(),
            )
        })
        .collect()
}

#[test]
fn create_then_rebuild_with_creating_and_not_heavy_plains() {
    // 0: P not popular (1st in the window); 1: P create (2nd) -> pair done 1375.9, sub stored;
    // 2: P at 1100 while the pair is in flight -> plain 'creating' (queued behind 1: 1335 + 365.9);
    // 3: P at 5000 -> rebuild from the stored sub; 4: NH -> plain 'not heavy'
    let r = run(
        "create_rebuild",
        &psc_setup(""),
        SETTING,
        &[(0, P), (1000, P), (1100, P), (5000, P), (6000, NH)],
    );
    assert!(r.ok, "{}", r.stderr);
    assert_eq!(col(&r.csv, "worker"), ["s1", "s1", "s1", "s1", "s1"]);
    assert_eq!(
        col(&r.csv, "latency_ms"),
        ["376", "376", "601", "376", "376"]
    );
    // the CSV path stays the client's path (real CSV rows: the request as it came)
    assert_eq!(col(&r.csv, "path")[1], P);
    for (k, v) in [
        ("psc_create", "1"),
        ("psc_stored", "1"),
        ("psc_store_failed", "0"),
        ("psc_rebuild", "1"),
        ("psc_plain_not_popular", "1"),
        ("psc_plain_creating", "1"),
        ("psc_plain_not_heavy", "1"),
        ("psc_store_used_bytes", "800000"),
    ] {
        assert_eq!(val(&r.resolved, k), v, "{k}");
    }
    let ev = psc_events(&r.events);
    let kinds: Vec<(&str, u64)> = ev.iter().map(|(e, q, _)| (e.as_str(), *q)).collect();
    assert_eq!(
        kinds,
        [
            ("psc_plain", 0),
            ("psc_create", 1),
            ("psc_plain", 2),
            ("psc_stored", 1),
            ("psc_rebuild", 3),
            ("psc_plain", 4),
        ]
    );
    assert_eq!(ev[0].2["reason"], "not popular");
    assert_eq!(ev[1].2["k"], 3);
    assert_eq!(ev[1].2["key"], KEY);
    assert_eq!(ev[1].2["render"], P.replace("/4/map", "/3*4/map"));
    assert!(
        (ev[1].2["save_s"].as_f64().unwrap() - 5.89).abs() < 0.01,
        "{}",
        ev[1].2
    );
    assert_eq!(ev[2].2["reason"], "creating");
    assert_eq!(ev[4].2["render"], P.replace("/4/map", "/3+4/map"));
    assert_eq!(ev[5].2["reason"], "not heavy");
}

#[test]
fn psc_runs_are_deterministic_and_trace_refuses_psc() {
    let seq = [(0, P), (1000, P), (5000, P)];
    let a = run("det_a", &psc_setup(""), SETTING, &seq);
    let b = run("det_b", &psc_setup(""), SETTING, &seq);
    assert!(a.ok, "{}", a.stderr);
    assert_eq!(a.csv, b.csv);
    assert_eq!(val(&a.resolved, "psc_rebuild"), "1");
    // the trace binary replays measured site rows: PSC has no such row to replay
    let d = dir("trace_refuse");
    std::fs::write(d.join("setup.toml"), psc_setup("")).unwrap();
    std::fs::write(d.join("setting.toml"), SETTING).unwrap();
    std::fs::write(d.join("seq.csv"), "req_idx,t_ms,path\n").unwrap();
    let o = Command::new(env!("CARGO_BIN_EXE_trace"))
        .args(["--setup", d.join("setup.toml").to_str().unwrap()])
        .args(["--setting", d.join("setting.toml").to_str().unwrap()])
        .args(["--run", d.join("seq.csv").to_str().unwrap()])
        .args(["--seed", "1"])
        .args(["--out", d.join("out").to_str().unwrap()])
        .output()
        .unwrap();
    assert!(!o.status.success());
    assert!(
        String::from_utf8_lossy(&o.stderr).contains("psc"),
        "{}",
        String::from_utf8_lossy(&o.stderr)
    );
}

#[test]
fn psc_needs_its_model_slot_and_step_rule() {
    // no [models.psc]: the sim cannot size subs / price pairs -> refused, never invented
    let no_slot = SETTING.replace("[models.psc]\nkind = \"fixed\"\nsub_bytes = 800000\n", "");
    let r = run("no_slot", &psc_setup(""), &no_slot, &[(0, P)]);
    assert!(!r.ok);
    assert!(r.stderr.contains("models.psc"), "{}", r.stderr);
    // like the real psc_loader: heavy / step required, psc_pick removed
    let r = run(
        "no_heavy",
        &psc_setup("").replace("psc_heavy_s = 1.0\n", ""),
        SETTING,
        &[(0, P)],
    );
    assert!(!r.ok);
    assert!(r.stderr.contains("psc_heavy_s"), "{}", r.stderr);
    let r = run("pick", &psc_setup("psc_pick = 1\n"), SETTING, &[(0, P)]);
    assert!(!r.ok);
    assert!(r.stderr.contains("psc_pick"), "{}", r.stderr);
}

#[test]
fn segment_cache_gets_the_pair_full() {
    // S on: 0 plain (S add at 375.9), 1 at 100 misses (0 not done) -> create; its full is added too
    // (already cached -> no second add); 2 at 2000 is a segment cache hit
    let r = run(
        "slfu",
        &psc_setup("segment_cache_mib = 100\nsegment_cache_policy = \"lfu\"\n"),
        SETTING,
        &[(0, P), (100, P), (2000, P)],
    );
    assert!(r.ok, "{}", r.stderr);
    assert_eq!(col(&r.csv, "worker"), ["s1", "s1", "cache"]);
    assert_eq!(val(&r.resolved, "psc_create"), "1");
    assert_eq!(val(&r.resolved, "psc_stored"), "1");
    assert_eq!(val(&r.resolved, "segment_hits"), "1");
}

#[test]
fn sub_crosses_the_network_once_pair_body_and_rebuild_push() {
    // mechanistic body: 100 ms per MB, no fixed part; P = 1 MB -> plain body 100 ms (render 445.9 ms).
    // Sub 0.5 MB = 50 ms: the pair's reply carries full + sub (body 150 -> 495.9); the rebuild pushes the
    // sub on the request leg (+50 -> 495.9); the 'creating' plain waits for the pair (site free 1335)
    let d = dir("sub_net_files");
    std::fs::write(
        d.join("network.toml"),
        "[body]\na0_ms = 0.0\na_rtt = 0.0\nb0_ms_per_mb = 100.0\nb_rtt_per_mb = 0.0\n",
    )
    .unwrap();
    std::fs::write(
        d.join("asset_paths.csv"),
        format!(
            "path,n_small,n_dup,small_bytes,n_video,video_bytes,resp_bytes\n{P},1,0,1,0,0,1000000\n"
        ),
    )
    .unwrap();
    let setting = SETTING
        .replace(
            "[models.body]\nkind = \"fixed\"\nms = 30.0\n",
            &format!(
                "[models.body]\nkind = \"mechanistic\"\nnetwork = \"{}\"\npaths = \"{}\"\n",
                d.join("network.toml").display(),
                d.join("asset_paths.csv").display()
            ),
        )
        .replace("sub_bytes = 800000", "sub_bytes = 500000");
    let r = run(
        "sub_net",
        &psc_setup(""),
        &setting,
        &[(0, P), (1000, P), (1100, P), (5000, P)],
    );
    assert!(r.ok, "{}", r.stderr);
    assert_eq!(col(&r.csv, "latency_ms"), ["446", "496", "671", "496"]);
    assert_eq!(col(&r.csv, "client_net_ms"), ["100", "150", "100", "100"]);
    assert_eq!(val(&r.resolved, "psc_rebuild"), "1");
}
