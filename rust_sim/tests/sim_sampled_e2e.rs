//! Seam S1 (D162): the `sim` binary with SAMPLED model kinds (ticket 04b), on small hand-made
//! model files with known answers (same schemas as sim/model/ from stat_predict/sim_train).

use std::path::{Path, PathBuf};
use std::process::Command;

fn dir(name: &str) -> PathBuf {
    let d = Path::new(env!("CARGO_TARGET_TMPDIR"))
        .join("sampled")
        .join(name);
    let _ = std::fs::remove_dir_all(&d);
    std::fs::create_dir_all(&d).unwrap();
    d
}

const P: &str = "/p/a";
/// D167 offset chain paths: PA has a path offset; PB = PA's layout, other window; PC = same view
/// 'race', other layout; PD = view 'track' (no offset on gpu, only on llvm).
const PA: &str = "/offload/show/s.json/0/10/1280/720/race/landscape/1/race|race";
const PB: &str = "/offload/show/s.json/10/20/1280/720/race/landscape/1/race|race";
const PC: &str = "/offload/show/s.json/0/10/1280/720/race/portrait/1/race|race";
const PD: &str = "/offload/show/s.json/0/10/1280/720/track/landscape/1/track|race";
const FEAT: &str = "n_video,dec_mpix,dec_mbps,n_layers,disp_frac,anim_frac,scaled_frac,chroma_frac,alpha_frac,n_reframe,video_frac,n_anim,out_mpix,seg_frac,path";

/// Model files in `d`: work = decode 0.1 + render 0.2 + encode 0.3 s (only `a`), seg_frac `sf`;
/// factor om 1, rs 0.5; within residual tier gpu = `ratio_lo`..`ratio_hi` linear in q;
/// offsets (D167): PA gpu 2 (path), PA's layout gpu 3, view race gpu 4, PD llvm 5 (path);
/// tier cpudec_gpu lognormal mu ln(2) sigma 0; asset path 2 small + 1 video (2 MB), resp 2 MB;
/// network e0 5, R 2, W 1 MB/RTT; body a0 1, a_rtt 2, b0 3, b_rtt 0.5; U table rtt 0 -> 10 ms,
/// rtt 20 -> 30 ms (constant).
fn model_files(d: &Path, sf: f64, ratio_lo: f64, ratio_hi: f64) {
    let zeros = "0,0,0,0,0,0,0,0,0,0,0";
    std::fs::write(
        d.join("work_coef.csv"),
        format!(
            "stage,backend,a,n_video,dec_mpix,dec_mbps,n_layers,disp_frac,anim_frac,scaled_frac,chroma_frac,alpha_frac,n_reframe,video_frac\n\
             decode,gpu,0.1,{zeros}\ndecode,cpu,0.1,{zeros}\nrender,gpu,0.2,{zeros}\nencode,gpu+cpu,0.3,{zeros}\n"
        ),
    )
    .unwrap();
    std::fs::write(
        d.join("features.csv"),
        format!(
            "{FEAT}\n1,1,1,1,1,0,0,0,0,0,1,0,1,{sf},{P}\n2,1,1,1,1,0,0,0,0,0,1,0,1,1,/p/b\n{}",
            [PA, PB, PC, PD]
                .map(|p| format!("1,1,1,1,1,0,0,0,0,0,1,0,1,1,{p}\n"))
                .concat()
        ),
    )
    .unwrap();
    let mut fac = String::from("machine,stage,backend,factor\n");
    for (m, f) in [("om", 1.0), ("rs", 0.5)] {
        for (s, b) in [
            ("decode", "gpu"),
            ("decode", "cpu"),
            ("render", "gpu"),
            ("encode", "gpu+cpu"),
        ] {
            fac += &format!("{m},{s},{b},{f}\n");
        }
    }
    std::fs::write(d.join("factor.csv"), fac).unwrap();
    std::fs::write(
        d.join("coloc.csv"),
        "machine,tier,beta,n,source\nom,gpu,0.5,9,fit\nrs,gpu,0.25,9,fit\n",
    )
    .unwrap();
    let mut res = String::from("tier,mode,q,ratio,mu_log,sigma_log,n\n");
    for i in 0..=10 {
        let q = i as f64 / 10.0;
        res += &format!(
            "gpu,empirical,{q},{},0,0.1,500\n",
            ratio_lo + (ratio_hi - ratio_lo) * q
        );
    }
    res += &format!("cpudec_gpu,lognormal,,,{},0,50\n", 2f64.ln());
    std::fs::write(d.join("residual_within.csv"), res).unwrap();
    std::fs::write(
        d.join("offset.csv"),
        format!("path,tier,factor,n\n{PA},gpu,2,9\n{PD},llvm,5,9\n"),
    )
    .unwrap();
    std::fs::write(
        d.join("offset_layout.csv"),
        "layout,tier,factor,n\n1280/720/race/landscape/1/race|race,gpu,3,9\n",
    )
    .unwrap();
    std::fs::write(
        d.join("offset_view.csv"),
        "view,tier,factor,n\nrace,gpu,4,9\n",
    )
    .unwrap();
    std::fs::write(
        d.join("asset_paths.csv"),
        format!(
            "path,n_small,n_dup,small_bytes,n_video,video_bytes,resp_bytes\n{P},1,1,1000,1,2000000,2000000\n/p/b,0,0,0,0,0,0\n{}",
            [PA, PB, PC, PD].map(|p| format!("{p},0,0,0,0,0,0\n")).concat()
        ),
    )
    .unwrap();
    std::fs::write(
        d.join("network.toml"),
        "[asset]\ne0_ms = 5.0\nr_rtt = 2.0\nq0_ms = 3.0\nq1_rtt = 0.5\nnocache_rtt = 0.5\nv1_rtt_per_mb = 1.0\nv2_rtt2_per_mb = 0.01\nsigma_log = 0.3\n\
         [legs]\nreq_rtt = 1.0\nhead_rtt = 1.09\ntotal_rtt = 2.09\n\
         [body]\na0_ms = 1.0\na_rtt = 2.0\nb0_ms_per_mb = 3.0\nb_rtt_per_mb = 0.5\n",
    )
    .unwrap();
    let mut u = String::from("rtt_ms,q,u_ms,n\n");
    for (r, v) in [(0, 10.0), (20, 30.0)] {
        for q in [0.0, 0.5, 1.0] {
            u += &format!("{r},{q},{v},300\n");
        }
    }
    std::fs::write(d.join("u_table.csv"), u).unwrap();
}

fn slots(d: &Path) -> String {
    let p = |f: &str| d.join(f).display().to_string();
    format!(
        "[models.work]\nkind = \"sampled\"\ncoef = \"{}\"\nfeatures = \"{}\"\nfactor = \"{}\"\nwithin = \"{}\"\n\
         offset = \"{}\"\noffset_layout = \"{}\"\noffset_view = \"{}\"\n\
         [models.asset]\nkind = \"mechanistic\"\nnetwork = \"{}\"\npaths = \"{}\"\n\
         [models.body]\nkind = \"mechanistic\"\nnetwork = \"{}\"\npaths = \"{}\"\n\
         [models.u]\nkind = \"table\"\ntable = \"{}\"\n",
        p("work_coef.csv"),
        p("features.csv"),
        p("factor.csv"),
        p("residual_within.csv"),
        p("offset.csv"),
        p("offset_layout.csv"),
        p("offset_view.csv"),
        p("network.toml"),
        p("asset_paths.csv"),
        p("network.toml"),
        p("asset_paths.csv"),
        p("u_table.csv"),
    )
}

fn site(name: &str, machine: &str, decode: &str, rtt: f64) -> String {
    format!(
        "[[site]]\nname = \"{name}\"\nhost = \"{name}\"\nrtt_ms = {rtt}\ndecode = \"{decode}\"\nrender = \"gpu\"\nencode = \"cpu\"\ncpus = 4\nmachine = \"{machine}\"\n"
    )
}

struct Run {
    ok: bool,
    stderr: String,
    csv: String,
}

fn run(d: &Path, lb: &str, sites: &[String], seq: &[(u32, &str)], seed: u64) -> Run {
    std::fs::write(
        d.join("setup.toml"),
        format!("lb = \"{lb}\"\nfeatures = \"none\"\n"),
    )
    .unwrap();
    std::fs::write(
        d.join("setting.toml"),
        format!("name = \"t\"\n{}{}", slots(d), sites.join("")),
    )
    .unwrap();
    let mut s = String::from("req_idx,t_ms,path\n");
    for (i, (t, p)) in seq.iter().enumerate() {
        s += &format!("{i},{t},{p}\n");
    }
    std::fs::write(d.join("seq.csv"), s).unwrap();
    let out = d.join(format!("out_{lb}"));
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
        csv: std::fs::read_to_string(out.join(format!("{lb}_none_{seed}.csv"))).unwrap_or_default(),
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

#[test]
fn every_term_has_its_formula_value() {
    let d = dir("formula");
    model_files(&d, 1.0, 1.0, 1.0); // residual = 1 everywhere
    let r = run(&d, "rr", &[site("om1", "om", "gpu", 10.0)], &[(0, P)], 1);
    assert!(r.ok, "{}", r.stderr);
    // asset (D169) 3 + 0.5 x 10 + no-cache 0.5 x 10 + (1 small + 1 video + 1 dup) x (5 + 2 x 10)
    // + 2 MB x (1 x 10 + 0.01 x 10^2) = 8 + 5 + 75 + 22 = 110; work 600 (100 / 200 / 300);
    // U rtt 10 = halfway 10..30 = 20; body (1 + 2 x 10) + (3 + 0.5 x 10) x 2 = 37
    // latency = leg 10 + 110 + 600 + 20 + head 10.9 + 37 = 787.9
    assert_eq!(col(&r.csv, "asset_ms"), ["110"]);
    assert_eq!(col(&r.csv, "work_ms"), ["600"]);
    assert_eq!(col(&r.csv, "decode_ms"), ["100"]);
    assert_eq!(col(&r.csv, "render_ms"), ["200"]);
    assert_eq!(col(&r.csv, "encode_ms"), ["300"]);
    assert_eq!(col(&r.csv, "u_ms"), ["20.000"]);
    assert_eq!(col(&r.csv, "client_net_ms"), ["37"]);
    assert_eq!(col(&r.csv, "size_bytes"), ["2000000"]);
    assert_eq!(col(&r.csv, "latency_ms"), ["788"]);
}

#[test]
fn machine_factor_seg_frac_and_lognormal_tier() {
    let d = dir("factor");
    model_files(&d, 0.5, 1.0, 1.0);
    // rs: every stage x 0.5, seg_frac 0.5 -> 150; cpu decode -> tier cpudec_gpu, ratio exp(ln 2) = 2
    let sites = [site("rs1", "rs", "gpu", 0.0), site("om1", "om", "cpu", 0.0)];
    let r = run(&d, "rr", &sites, &[(0, P), (0, P)], 1);
    assert!(r.ok, "{}", r.stderr);
    assert_eq!(col(&r.csv, "worker"), ["rs1", "om1"]);
    assert_eq!(col(&r.csv, "work_ms"), ["150", "600"]);
}

#[test]
fn site_factor_override_replaces_the_machine_table() {
    // D202 ablation: an rs site (table 0.5) with factor = 1.0 works like om (table 1.0): 600, not 300
    let d = dir("factor_override");
    model_files(&d, 1.0, 1.0, 1.0);
    let rs_neutral = site("rs1", "rs", "gpu", 0.0) + "factor = 1.0\n";
    let r = run(&d, "rr", &[rs_neutral], &[(0, P)], 1);
    assert!(r.ok, "{}", r.stderr);
    assert_eq!(col(&r.csv, "work_ms"), ["600"]);
    let bad = site("rs1", "rs", "gpu", 0.0) + "factor = -1.0\n";
    let r = run(&d, "rr", &[bad], &[(0, P)], 1);
    assert!(!r.ok && r.stderr.contains("factor"), "{}", r.stderr);
}

#[test]
fn work_offset_chain_path_layout_view_then_one() {
    let d = dir("offset");
    model_files(&d, 1.0, 1.0, 1.0);
    // base work 600 ms on om gpu; PA path 2, PB layout 3, PC view 4, PD none on gpu (its llvm
    // offset must not leak) -> 1; /p/a short path -> 1; cpudec tier (thin, lognormal 2): no offset
    let one = [site("om1", "om", "gpu", 0.0)];
    let r = run(
        &d,
        "rr",
        &one,
        &[(0, PA), (0, PB), (0, PC), (0, PD), (0, P)],
        1,
    );
    assert!(r.ok, "{}", r.stderr);
    assert_eq!(
        col(&r.csv, "work_ms"),
        ["1200", "1800", "2400", "600", "600"]
    );
    let r = run(&d, "rr", &[site("om1", "om", "cpu", 0.0)], &[(0, PA)], 1);
    assert!(r.ok, "{}", r.stderr);
    assert_eq!(col(&r.csv, "work_ms"), ["1200"]);
}

/// Two sites on ONE host (both machine `machine`), optional explicit beta on the second.
fn shared_host(d: &Path, machine: &str, beta2: Option<f64>) -> Run {
    let s = |name: &str, b: Option<f64>| {
        format!(
            "[[site]]\nname = \"{name}\"\nhost = \"h\"\nrtt_ms = 0.0\ndecode = \"gpu\"\nrender = \"gpu\"\nencode = \"cpu\"\ncpus = 4\nmachine = \"{machine}\"\n{}",
            b.map_or(String::new(), |b| format!("beta = {b}\n"))
        )
    };
    std::fs::write(d.join("setup.toml"), "lb = \"rr\"\nfeatures = \"none\"\n").unwrap();
    let coloc = format!("coloc = \"{}\"\n", d.join("coloc.csv").display());
    let slots = slots(d).replacen("[models.asset]", &format!("{coloc}[models.asset]"), 1);
    std::fs::write(
        d.join("setting.toml"),
        format!(
            "name = \"t\"\nbeta = 0.9\n{slots}{}{}",
            s("a1", None),
            s("a2", beta2)
        ),
    )
    .unwrap();
    std::fs::write(
        d.join("seq.csv"),
        format!("req_idx,t_ms,path\n0,0,{P}\n1,0,{P}\n"),
    )
    .unwrap();
    let out = d.join("out");
    let o = Command::new(env!("CARGO_BIN_EXE_sim"))
        .args(["--setup", d.join("setup.toml").to_str().unwrap()])
        .args(["--setting", d.join("setting.toml").to_str().unwrap()])
        .args(["--seq", d.join("seq.csv").to_str().unwrap()])
        .args([
            "--seed",
            "1",
            "--out",
            out.to_str().unwrap(),
            "--log-level",
            "off",
        ])
        .output()
        .unwrap();
    Run {
        ok: o.status.success(),
        stderr: String::from_utf8_lossy(&o.stderr).into(),
        csv: std::fs::read_to_string(out.join("rr_none_1.csv")).unwrap_or_default(),
    }
}

#[test]
fn coloc_beta_per_machine_tier_and_site_override() {
    // D169: both jobs run together on one host (same asset 97 ms): work 600 x (1 + beta x 1);
    // om gpu table beta 0.5 -> 900 each (setting beta 0.9 is NOT used when the table is given);
    // rs gpu 0.25 -> 750; an explicit [[site]] beta 0 wins over the table for that site only.
    let d = dir("coloc");
    model_files(&d, 1.0, 1.0, 1.0);
    let r = shared_host(&d, "om", None);
    assert!(r.ok, "{}", r.stderr);
    assert_eq!(col(&r.csv, "work_ms"), ["900", "900"]);
    let r = shared_host(&d, "rs", None);
    assert!(r.ok, "{}", r.stderr);
    // rs factor 0.5: base 300 -> 375 each
    assert_eq!(col(&r.csv, "work_ms"), ["375", "375"]);
    // a2 beta 0 ends at 600; a1 drained 600 / 1.5 = 400 by then, its last 200 run alone -> 800
    let r = shared_host(&d, "om", Some(0.0));
    assert!(r.ok, "{}", r.stderr);
    assert_eq!(col(&r.csv, "work_ms"), ["800", "600"]);
}

#[test]
fn coloc_missing_cell_is_an_error_not_a_default() {
    let d = dir("coloc_missing");
    model_files(&d, 1.0, 1.0, 1.0);
    std::fs::write(
        d.join("coloc.csv"),
        "machine,tier,beta,n,source\nom,gpu,0.5,9,fit\n",
    )
    .unwrap();
    let r = shared_host(&d, "rs", None);
    assert!(!r.ok);
    assert!(
        r.stderr.contains("no co-location value for machine 'rs'"),
        "{}",
        r.stderr
    );
    // ... unless the site states its beta (unmeasured machine: explicit value / sensitivity range)
    let r = shared_host(&d, "rs", Some(0.1));
    assert!(!r.ok, "a1 still has no beta");
}

#[test]
fn pooled_residual_slot_is_refused() {
    let d = dir("pooled");
    model_files(&d, 1.0, 1.0, 1.0);
    std::fs::write(d.join("setup.toml"), "lb = \"rr\"\nfeatures = \"none\"\n").unwrap();
    let setting = format!(
        "name = \"t\"\n{}{}",
        slots(&d).replace("within = ", "residual = "),
        site("om1", "om", "gpu", 0.0)
    );
    std::fs::write(d.join("setting.toml"), setting).unwrap();
    std::fs::write(d.join("seq.csv"), format!("req_idx,t_ms,path\n0,0,{P}\n")).unwrap();
    let o = Command::new(env!("CARGO_BIN_EXE_sim"))
        .args(["--setup", d.join("setup.toml").to_str().unwrap()])
        .args(["--setting", d.join("setting.toml").to_str().unwrap()])
        .args(["--seq", d.join("seq.csv").to_str().unwrap()])
        .args(["--seed", "1", "--out", d.join("out").to_str().unwrap()])
        .output()
        .unwrap();
    assert!(!o.status.success());
    assert!(String::from_utf8_lossy(&o.stderr).contains("D167"));
}

#[test]
fn residual_draw_is_keyed_by_request_crn() {
    let d = dir("crn");
    model_files(&d, 1.0, 0.5, 1.5);
    let one = [site("om1", "om", "gpu", 10.0)];
    let seq: Vec<(u32, &str)> = (0..20).map(|i| (i * 7, P)).collect();
    // same seed, different policy (different timing): every request gets the same work draw
    let a = run(&d, "rr", &one, &seq, 5);
    let b = run(&d, "throttled", &one, &seq, 5);
    assert!(a.ok && b.ok, "{}{}", a.stderr, b.stderr);
    assert_eq!(col(&a.csv, "work_ms"), col(&b.csv, "work_ms"));
    assert_ne!(col(&a.csv, "latency_ms"), col(&b.csv, "latency_ms"));
    // other seed: other draws, inside the table's range
    let c = run(&d, "rr", &one, &seq, 6);
    assert_ne!(col(&a.csv, "work_ms"), col(&c.csv, "work_ms"));
    for w in col(&c.csv, "work_ms") {
        let w: f64 = w.parse().unwrap();
        assert!((300.0..=900.0).contains(&w), "{w}");
    }
}

#[test]
fn unknown_path_and_machine_are_errors() {
    let d = dir("unknown");
    model_files(&d, 1.0, 1.0, 1.0);
    let r = run(
        &d,
        "rr",
        &[site("om1", "om", "gpu", 10.0)],
        &[(0, "/p/zzz")],
        1,
    );
    assert!(!r.ok);
    assert!(r.stderr.contains("/p/zzz"), "{}", r.stderr);
    let r = run(&d, "rr", &[site("x1", "xeon", "gpu", 10.0)], &[(0, P)], 1);
    assert!(!r.ok);
    assert!(r.stderr.contains("xeon"), "{}", r.stderr);
}

/// D171: busyness tables + [[host]]: two GPU-rendering 4-core sites on one 32-core host, both working together.
fn busy_host(d: &Path, host_block: &str) -> Run {
    std::fs::write(
        d.join("coloc.csv"),
        "machine,tier,b_cpu,n,source\nom,gpu,2.0,9,fit\n",
    )
    .unwrap();
    std::fs::write(
        d.join("machine_busy.csv"),
        "machine,cores,gpus,b_gpu,heat_g,heat_window_s,heat_threshold\nom,32,1,0.25,0,120,0.15\n",
    )
    .unwrap();
    let s = |name: &str| {
        format!(
            "[[site]]\nname = \"{name}\"\nhost = \"h\"\nrtt_ms = 0.0\ndecode = \"gpu\"\nrender = \"gpu\"\nencode = \"cpu\"\ncpus = 4\nmachine = \"om\"\n"
        )
    };
    std::fs::write(d.join("setup.toml"), "lb = \"rr\"\nfeatures = \"none\"\n").unwrap();
    let extra = format!(
        "coloc = \"{}\"\nbusy = \"{}\"\n",
        d.join("coloc.csv").display(),
        d.join("machine_busy.csv").display()
    );
    let slots = slots(d).replacen("[models.asset]", &format!("{extra}[models.asset]"), 1);
    std::fs::write(
        d.join("setting.toml"),
        format!("name = \"t\"\n{slots}{host_block}{}{}", s("a1"), s("a2")),
    )
    .unwrap();
    std::fs::write(
        d.join("seq.csv"),
        format!("req_idx,t_ms,path\n0,0,{P}\n1,0,{P}\n"),
    )
    .unwrap();
    let out = d.join("out");
    let o = Command::new(env!("CARGO_BIN_EXE_sim"))
        .args(["--setup", d.join("setup.toml").to_str().unwrap()])
        .args(["--setting", d.join("setting.toml").to_str().unwrap()])
        .args(["--seq", d.join("seq.csv").to_str().unwrap()])
        .args([
            "--seed",
            "1",
            "--out",
            out.to_str().unwrap(),
            "--log-level",
            "off",
        ])
        .output()
        .unwrap();
    Run {
        ok: o.status.success(),
        stderr: String::from_utf8_lossy(&o.stderr).into(),
        csv: std::fs::read_to_string(out.join("rr_none_1.csv")).unwrap_or_default(),
    }
}

#[test]
fn busy_model_core_share_plus_gpu_share() {
    // load = b_cpu 2.0 x 4 / 32 + b_gpu 0.25 x 1 GPU renderer / 1 GPU = 0.5 -> work 600 x 1.5 = 900 each; heat 0
    let d = dir("busy");
    model_files(&d, 1.0, 1.0, 1.0);
    let r = busy_host(&d, "[[host]]\nname = \"h\"\ncores = 32\n");
    assert!(r.ok, "{}", r.stderr);
    assert_eq!(col(&r.csv, "work_ms"), ["900", "900"]);
    assert_eq!(col(&r.csv, "heat"), ["1.0000", "1.0000"]);
    // the busyness model needs the machine's cores
    let r = busy_host(&d, "");
    assert!(
        !r.ok && r.stderr.contains("no [[host]] entry"),
        "{}",
        r.stderr
    );
    // overcommit is a placeholder: only 1 for now
    let r = busy_host(&d, "[[host]]\nname = \"h\"\ncores = 32\novercommit = 2\n");
    assert!(!r.ok && r.stderr.contains("overcommit"), "{}", r.stderr);
}
