//! Seam S1 (D162): the `sim` binary with the Slfu segment cache (at main) and the Alfu asset cache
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
const ASSET: &str = "asset_cache_mib = 50\nasset_cache_policy = \"lfu\"\n";

#[test]
fn segment_hit_is_served_at_main_after_the_first_miss_is_done() {
    let d = dir("seg_hit");
    files(&d);
    // /a: leg 10 + asset 99 + work 100 + head 10.9 + body 1 = 220.9
    // req 1 arrives at 100 (first not done: miss too, no coalescing), site_arrive 110, starts at
    // site_free 209, done 419.9 -> 320; req 2 at 1000: hit (added at 220.9)
    let r = run(
        &d,
        "Slfu",
        SEG,
        &setting(&d, 0.0),
        &[(0, "/a"), (100, "/a"), (1000, "/a")],
    );
    assert!(r.ok, "{}", r.stderr);
    assert_eq!(col(&r.csv, "worker"), ["s1", "s1", "cache"]);
    assert_eq!(col(&r.csv, "latency_ms"), ["221", "320", "4"]);
}

#[test]
fn segment_bigger_than_the_cache_is_never_cached() {
    let d = dir("seg_big");
    files(&d);
    let small = "segment_cache_mib = 1\nsegment_cache_policy = \"lru\"\n";
    let r = run(
        &d,
        "Slru",
        small,
        &setting(&d, 0.0),
        &[(0, "/a"), (1000, "/a"), (2000, "/b"), (3000, "/b")],
    );
    assert!(r.ok, "{}", r.stderr);
    // /a = 2 MB > 1 MiB: never cached; /b = 1 MB fits
    assert_eq!(col(&r.csv, "worker"), ["s1", "s1", "s1", "cache"]);
}

#[test]
fn asset_cache_only_missed_files_pay() {
    let d = dir("asset");
    files(&d);
    // the no-cache extra RTTs are NOT paid by a site with an asset cache
    let n = d.join("network.toml");
    let t = std::fs::read_to_string(&n)
        .unwrap()
        .replace("nocache_rtt = 0.0", "nocache_rtt = 5.0");
    std::fs::write(&n, t).unwrap();
    let r = run(
        &d,
        "Alfu",
        ASSET,
        &setting(&d, 2.0),
        &[(0, "/a"), (1000, "/a"), (2000, "/b")],
    );
    assert!(r.ok, "{}", r.stderr);
    // per request 4 always; req 0: all miss 4 + 25 + 25 + (25 + 20) = 99; req 1: 4 + 3 hits x 2 = 10;
    // req 2: 4 + s1 hit 2 + s3 miss 25 = 31
    assert_eq!(col(&r.csv, "asset_ms"), ["99", "10", "31"]);
}

#[test]
fn next_segment_files_fill_the_cache_without_asset_time() {
    let d = dir("asset_next");
    files(&d);
    // /a also prefetches /s3 (next segment, D169): no asset time for it, but /b then hits it
    let f = d.join("asset_files.csv");
    let mut t = std::fs::read_to_string(&f).unwrap();
    t += "0,/s3,1000,1\n";
    std::fs::write(&f, t).unwrap();
    let r = run(
        &d,
        "Alfu",
        ASSET,
        &setting(&d, 2.0),
        &[(0, "/a"), (2000, "/b")],
    );
    assert!(r.ok, "{}", r.stderr);
    // req 0: 99 (s3 not charged); req 1: 4 + s1 hit 2 + s3 hit 2 = 8 (31 without the next file)
    assert_eq!(col(&r.csv, "asset_ms"), ["99", "8"]);
}

#[test]
fn asset_cache_needs_the_file_list() {
    let d = dir("asset_nofiles");
    files(&d);
    let st = setting(&d, 0.0).replace(
        &format!("files = \"{}\"\n", d.join("asset_files.csv").display()),
        "",
    );
    let r = run(&d, "Alfu", ASSET, &st, &[(0, "/a")]);
    assert!(!r.ok);
    assert!(r.stderr.contains("files"), "{}", r.stderr);
}

/// Bins with lower 1 MiB / upper 2 MiB, gpu site. Cost = (work / 1.0 + asset) / 1000 s (BinCache::cost_s):
/// /a = (100 + 99) ms = 0.199 s, /b = (100 + 4 + 25 + 25) ms = 0.154 s.
fn bins(threshold_s: f64) -> String {
    format!(
        "bin_cache_lower_mib = 1\nbin_cache_upper_mib = 2\nbin_cache_threshold_s = {threshold_s}\nbin_cache_policy = \"lru\"\n"
    )
}

fn resolved_val(r: &str, key: &str) -> String {
    r.lines()
        .find_map(|l| l.strip_prefix(&format!("{key} = ")))
        .unwrap_or_else(|| panic!("{key} not in resolved.toml"))
        .trim_matches('"')
        .to_string()
}

#[test]
fn bin_cost_decides_the_bin() {
    let d = dir("bin_split");
    files(&d);
    // threshold 0.18 s: /a (0.199) -> upper (2 MB fits 2 MiB), /b (0.154) -> lower (1 MB fits 1 MiB)
    let r = run(
        &d,
        "B018lru",
        &bins(0.18),
        &setting(&d, 0.0),
        &[(0, "/a"), (1000, "/b"), (2000, "/a"), (3000, "/b")],
    );
    assert!(r.ok, "{}", r.stderr);
    assert_eq!(col(&r.csv, "worker"), ["s1", "s1", "cache", "cache"]);
    assert_eq!(col(&r.csv, "latency_ms")[2..], ["4", "4"]);
    for (k, v) in [
        ("segment_adds_lower", "1"),
        ("segment_adds_upper", "1"),
        ("segment_hits_lower", "1"),
        ("segment_hits_upper", "1"),
        ("segment_hits", "2"),
    ] {
        assert_eq!(resolved_val(&r.resolved, k), v, "{k}");
    }
}

#[test]
fn bin_too_small_for_its_segment_never_caches_it() {
    let d = dir("bin_low");
    files(&d);
    // threshold 0.25 s: both go to the 1 MiB lower bin; /a = 2 MB is bigger than it -> never cached
    let r = run(
        &d,
        "B025lru",
        &bins(0.25),
        &setting(&d, 0.0),
        &[(0, "/a"), (1000, "/b"), (2000, "/a"), (3000, "/b")],
    );
    assert!(r.ok, "{}", r.stderr);
    assert_eq!(col(&r.csv, "worker"), ["s1", "s1", "s1", "cache"]);
    assert_eq!(resolved_val(&r.resolved, "segment_adds_lower"), "1");
    assert_eq!(resolved_val(&r.resolved, "segment_adds_upper"), "0");
}

#[test]
fn single_and_bin_segment_cache_together_are_refused() {
    let d = dir("bin_and_single");
    files(&d);
    let r = run(
        &d,
        "x",
        &format!("{SEG}{}", bins(0.18)),
        &setting(&d, 0.0),
        &[(0, "/a")],
    );
    assert!(!r.ok);
    assert!(r.stderr.contains("same cache"), "{}", r.stderr);
}
