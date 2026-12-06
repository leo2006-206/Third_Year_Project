//! Verifies that `rust_server` formats startup banners and policy decision logs byte-identically
//! to the pre-refactor implementation (so `lb_log_check.py` and `cache_log_check.py` keep passing).

use std::path::Path;
use std::sync::Arc;

use rust_obm::cost_lookup::CostLookup;
use rust_obm::cost_predict::CostPredictor;
use rust_obm::mod_load_balancer::base_balancer::LoadBalancer;
use rust_obm::mod_load_balancer::config::{Config, Decode, Encode, Render};
use rust_obm::mod_load_balancer::policy_esce::ESCE;
use rust_obm::mod_load_balancer::policy_iwrr::InterleavedWeightedRR;
use rust_obm::mod_load_balancer::policy_robin::RoundRobin;
use rust_obm::mod_load_balancer::policy_throttled::Throttled;
use rust_obm::mod_load_balancer::{
    OffloadSite, Policy, PolicyConfig, PolicyKind, TimesFeedback, build_policy,
};
use rust_server::lib_main_state::{
    ServerState, format_complete_log, format_policy_startup, format_select_log, load_cluster_csv,
};
use rust_server::lib_segment::fetch_offload;

const COEF: &str = "\
stage,backend,a,n_video,chroma_frac,video_frac
decode,gpu,0.1,0.5,0,0
render,gpu,0.2,0,3,0
render,llvmpipe,1.2,0,5,0
render,cpu,5.0,0,4,0
encode,gpu+cpu,1.5,0,0,0.5
encode,llvmpipe+cpu,1.8,0,0,0.6
encode,cpu+cpu,1.0,0,0,0.2
";

const FEATURES: &str = "\
n_video,chroma_frac,video_frac,seg_frac,path
2,1,1,1,/offload/show/f1.json/0/10/1280/720/race/landscape/2/race|race/drivers|Sam
1,0,1,1,/offload/show/forecast.json/0/10/1280/720/core/landscape/1/map|map
";

const LOOKUP: &str = "\
config,time_s,n,path
gpu_gpu_cpu,3.0,4,/offload/show/f1.json/0/10/1280/720/race/landscape/2/race|race/drivers|Sam
";

fn two_sites() -> Vec<OffloadSite> {
    let cfg = |r| Config::new(Decode::Gpu, r, Encode::Cpu);
    vec![
        OffloadSite::new(
            "obm-offload-om1:7010",
            "id=om1_ip=obm-offload-om1_port=7010_decoding=gpu_composition=gpu_encoding=cpu",
            cfg(Render::Gpu),
        ),
        OffloadSite::new(
            "10.10.0.2:7020",
            "id=rs2_ip=10.10.0.2_port=7020_decoding=gpu_composition=llvmpipe_encoding=cpu",
            cfg(Render::Llvmpipe),
        ),
    ]
}

#[test]
fn test_startup_banners_and_type_names_byte_identical() {
    let pred = CostPredictor::from_csv(COEF, FEATURES).unwrap();
    let lookup = CostLookup::from_csv(LOOKUP).unwrap();
    let sites = two_sites();

    // Silent startup banner policies
    for kind in [
        PolicyKind::Rr,
        PolicyKind::Iwrr,
        PolicyKind::Esce,
        PolicyKind::Throttled,
        PolicyKind::Throttled2,
    ] {
        assert_eq!(format_policy_startup(&PolicyConfig::new(kind)), None);
    }

    assert_eq!(
        format_policy_startup(&PolicyConfig::new(PolicyKind::Mct).with_cost_model(pred.clone()))
            .as_deref(),
        Some("MCT: 2 paths, fallback off")
    );
    assert_eq!(
        format_policy_startup(
            &PolicyConfig::new(PolicyKind::Mct)
                .with_cost_model(pred.clone())
                .with_fallback(true)
        )
        .as_deref(),
        Some("MCT: 2 paths, fallback on")
    );
    assert_eq!(
        format_policy_startup(
            &PolicyConfig::new(PolicyKind::MctLookup)
                .with_cost_lookup(lookup)
                .with_cost_model(pred.clone())
        )
        .as_deref(),
        Some("MCT: lookup 1 (config, path) rows, cost model 2 paths for the rest")
    );
    assert_eq!(
        format_policy_startup(&PolicyConfig::new(PolicyKind::MctConst)).as_deref(),
        Some("MCT: constant work 5.59 s")
    );
    assert_eq!(
        format_policy_startup(&PolicyConfig::new(PolicyKind::MctConstFlat)).as_deref(),
        Some("MCT: constant work 5.59 s, flat prior (factor 1.0, network 1.0 s)")
    );
    assert_eq!(
        format_policy_startup(&PolicyConfig::new(PolicyKind::Aco).with_cost_model(pred.clone()))
            .as_deref(),
        Some("ACO: 2 paths, fallback off, seed 2026")
    );
    assert_eq!(
        format_policy_startup(
            &PolicyConfig::new(PolicyKind::Aco)
                .with_cost_model(pred)
                .with_fallback(true)
                .with_aco_seed(77)
        )
        .as_deref(),
        Some("ACO: 2 paths, fallback on, seed 77")
    );
    assert_eq!(
        format_policy_startup(&PolicyConfig::new(PolicyKind::AcoConst).with_aco_seed(2026))
            .as_deref(),
        Some("ACO: constant work 5.59 s, seed 2026")
    );

    // Load balancer type names (lb_log_check.py parses `Throttled<N>` from this line)
    assert_eq!(
        build_policy(sites.clone(), PolicyConfig::new(PolicyKind::Rr))
            .unwrap()
            .type_name(),
        std::any::type_name::<LoadBalancer<RoundRobin>>()
    );
    assert_eq!(
        build_policy(sites.clone(), PolicyConfig::new(PolicyKind::Iwrr))
            .unwrap()
            .type_name(),
        std::any::type_name::<LoadBalancer<InterleavedWeightedRR>>()
    );
    assert_eq!(
        build_policy(sites.clone(), PolicyConfig::new(PolicyKind::Esce))
            .unwrap()
            .type_name(),
        std::any::type_name::<LoadBalancer<ESCE>>()
    );
    assert_eq!(
        build_policy(sites.clone(), PolicyConfig::new(PolicyKind::Throttled))
            .unwrap()
            .type_name(),
        std::any::type_name::<LoadBalancer<Throttled<1>>>()
    );
    assert_eq!(
        build_policy(sites, PolicyConfig::new(PolicyKind::Throttled2))
            .unwrap()
            .type_name(),
        std::any::type_name::<LoadBalancer<Throttled<2>>>()
    );
}

#[test]
fn test_simple_policies_emit_no_decision_logs() {
    let sites = two_sites();
    for kind in [
        PolicyKind::Rr,
        PolicyKind::Iwrr,
        PolicyKind::Esce,
        PolicyKind::Throttled,
        PolicyKind::Throttled2,
    ] {
        let lb = build_policy(sites.clone(), PolicyConfig::new(kind)).unwrap();
        let out = lb.select_ticket(Some("/offload/show/f1.json/0/10"));
        assert!(format_select_log(&out.decision).is_empty(), "{kind}");
        let done = lb.complete_ticket(out.worker_idx, out.ticket, None);
        assert!(format_complete_log(&done).is_none(), "{kind}");
    }
}

#[test]
fn test_mct_lookup_miss_and_fallback_and_aco_log_format() {
    let pred = CostPredictor::from_csv(COEF, FEATURES).unwrap();
    let lookup = CostLookup::from_csv(LOOKUP).unwrap();
    let sites = two_sites();

    // 1. mct_lookup: site 0 (gpu_gpu_cpu) hits lookup (3.0), site 1 (gpu_llvmpipe_cpu) misses lookup
    let lb = build_policy(
        sites.clone(),
        PolicyConfig::new(PolicyKind::MctLookup)
            .with_cost_lookup(lookup)
            .with_cost_model(pred.clone()),
    )
    .unwrap();
    let path = "/offload/show/f1.json/0/10/1280/720/race/landscape/2/race|race/drivers|Sam";
    let out = lb.select_ticket(Some(path));
    let lines = format_select_log(&out.decision);
    assert_eq!(lines.len(), 2);
    assert_eq!(
        lines[0],
        format!("mct_lookup miss site={} path={path}", sites[1].name)
    );
    assert!(lines[1].starts_with(&format!(
        "mct select path={path} pick=om1 est=[om1:4.5 rs2:"
    )));
    assert!(lines[1].ends_with(" cost=4.5 work=3.0 fallback=0"));

    let done = lb.complete_ticket(out.worker_idx, out.ticket, None);
    assert_eq!(
        format_complete_log(&done).as_deref(),
        Some(
            "mct done   site=om1 cost=4.5 work=3.0 t_work=- t_net=- ratio=- f=1.000 n=1.500 makespan=0.0"
        )
    );

    // 2. mct with fallback=true on an unknown path
    let lb_fb = build_policy(
        sites.clone(),
        PolicyConfig::new(PolicyKind::Mct)
            .with_cost_model(pred.clone())
            .with_fallback(true),
    )
    .unwrap();
    let out = lb_fb.select_ticket(Some("/offload/show/unknown.json/0/10"));
    assert_eq!(
        format_select_log(&out.decision),
        vec![
            "mct select path=/offload/show/unknown.json/0/10 pick=om1 est=[] cost=1.5 work=- fallback=1"
        ]
    );
    let done = lb_fb.complete_ticket(
        out.worker_idx,
        out.ticket,
        Some(&TimesFeedback {
            t_net: 500,
            t_queue: 0,
            t_work: 2000,
            t_asset: 1000,
        }),
    );
    assert_eq!(
        format_complete_log(&done).as_deref(),
        Some(
            "mct done   site=om1 cost=1.5 work=- t_work=2.00 t_net=1.50 ratio=- f=1.000 n=1.500 makespan=0.0"
        )
    );

    // 3. aco select + done (known path + feedback, and missing feedback)
    let lb_aco = build_policy(
        sites,
        PolicyConfig::new(PolicyKind::Aco)
            .with_cost_model(pred)
            .with_aco_seed(2026),
    )
    .unwrap();
    let out = lb_aco.select_ticket(Some(path));
    let aco_sel = format_select_log(&out.decision);
    assert_eq!(aco_sel.len(), 1);
    assert!(aco_sel[0].starts_with(&format!("aco select path={path} pick=")));
    assert!(aco_sel[0].contains(" est/tau/p=[om1:"));
    assert!(aco_sel[0].ends_with(" fallback=0"));

    let done = lb_aco.complete_ticket(
        out.worker_idx,
        out.ticket,
        Some(&TimesFeedback {
            t_net: 400,
            t_queue: 0,
            t_work: 3000,
            t_asset: 1600,
        }),
    );
    let aco_done = format_complete_log(&done).unwrap();
    assert!(aco_done.starts_with("aco done   site="));
    assert!(aco_done.contains(" show=f1.json "));
    assert!(aco_done.contains(" actual=5.00 "));
    assert!(aco_done.ends_with(" makespan=0.0"));
}

/// Replays the opening sequence of a real recorded cluster run
/// (`stat/calib1/base/run_a1.2_c1/mct_none_1_main.log`) and asserts EVERY formatted select/done
/// line is BYTE-FOR-BYTE IDENTICAL to the real main server log!
#[test]
fn test_mct_recorded_main_log_byte_identical() {
    let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("..");
    let Ok(sites) = load_cluster_csv(root.join("servers_container/cluster_endpoint_c1.csv")) else {
        return;
    };
    let Ok(predictor) = CostPredictor::load(
        root.join("stat_predict/coef.csv"),
        root.join("stat_predict/features.csv"),
    ) else {
        return;
    };

    let lb = build_policy(
        sites,
        PolicyConfig::new(PolicyKind::Mct).with_cost_model(predictor),
    )
    .unwrap();

    // First 7 selects from stat/calib1/base/run_a1.2_c1/mct_none_1_main.log
    let expected_selects = [
        (
            "/offload/show/f1_full.json/0/10/1280/720/race/landscape/4/race%7Crace/driver%7CSam/track%7Coff/drivers%7CSam",
            "mct select path=/offload/show/f1_full.json/0/10/1280/720/race/landscape/4/race%7Crace/driver%7CSam/track%7Coff/drivers%7CSam pick=om1 est=[om1:5.0 om2:6.0 om3:15.9 rs1:5.6 rs2:6.4 rs3:13.8] cost=5.0 work=3.5 fallback=0",
        ),
        (
            "/offload/show/f1_full.json/10/20/1280/720/race/landscape/4/race%7Crace/driver%7COff/track%7Coff/drivers%7CSam",
            "mct select path=/offload/show/f1_full.json/10/20/1280/720/race/landscape/4/race%7Crace/driver%7COff/track%7Coff/drivers%7CSam pick=rs1 est=[om1:9.7 om2:5.6 om3:14.5 rs1:5.4 rs2:6.1 rs3:12.8] cost=5.4 work=3.2 fallback=0",
        ),
        (
            "/offload/show/f1_full.json/0/10/1280/720/race/landscape/4/race%7Crace/driver%7COff/track%7Coff/drivers%7CSam",
            "mct select path=/offload/show/f1_full.json/0/10/1280/720/race/landscape/4/race%7Crace/driver%7COff/track%7Coff/drivers%7CSam pick=om2 est=[om1:9.7 om2:5.6 om3:14.5 rs1:10.8 rs2:6.1 rs3:12.8] cost=5.6 work=4.1 fallback=0",
        ),
        (
            "/offload/show/f1.json/0/10/1280/720/race/landscape/4/race%7Crace/driver%7COff/track%7Ctrack/drivers%7CSam",
            "mct select path=/offload/show/f1.json/0/10/1280/720/race/landscape/4/race%7Crace/driver%7COff/track%7Ctrack/drivers%7CSam pick=rs2 est=[om1:9.7 om2:11.4 om3:15.4 rs1:10.8 rs2:6.2 rs3:13.4] cost=6.2 work=4.3 fallback=0",
        ),
        (
            "/offload/show/f1.json/0/10/720/1280/race/portrait/3/race%7Crace/race-frame%7Cframe-default/driver%7COff/driver-frame%7Cframe-default/track%7Ctrack/drivers%7CSam",
            "mct select path=/offload/show/f1.json/0/10/720/1280/race/portrait/3/race%7Crace/race-frame%7Cframe-default/driver%7COff/driver-frame%7Cframe-default/track%7Ctrack/drivers%7CSam pick=om1 est=[om1:9.6 om2:11.5 om3:15.3 rs1:10.7 rs2:12.5 rs3:13.3] cost=4.6 work=3.1 fallback=0",
        ),
        (
            "/offload/show/f1_full.json/0/10/1280/720/driver/landscape/2/driver%7Crace/race%7COff",
            "mct select path=/offload/show/f1_full.json/0/10/1280/720/driver/landscape/2/driver%7Crace/race%7COff pick=rs3 est=[om1:13.6 om2:10.3 om3:9.9 rs1:10.3 rs2:11.6 rs3:9.3] cost=9.3 work=8.4 fallback=0",
        ),
        (
            "/offload/show/f1.json/10/20/1280/720/race/landscape/4/race%7Crace/driver%7CSam/track%7Ctrack/drivers%7CSmith",
            "mct select path=/offload/show/f1.json/10/20/1280/720/race/landscape/4/race%7Crace/driver%7CSam/track%7Ctrack/drivers%7CSmith pick=rs1 est=[om1:14.6 om2:11.8 om3:16.8 rs1:11.0 rs2:12.7 rs3:23.8] cost=5.6 work=3.5 fallback=0",
        ),
    ];

    let mut tickets = Vec::new();
    for (path, want) in expected_selects {
        let out = lb.select_ticket(Some(path));
        assert_eq!(format_select_log(&out.decision), vec![want]);
        tickets.push(Some((out.worker_idx, out.ticket)));
    }

    // Complete request 0 on om1 with exact recorded feedback (t_work=5270 ms, t_net+t_asset=2540 ms)
    let (w0, t0) = tickets[0].take().unwrap();
    let done0 = lb.complete_ticket(
        w0,
        t0,
        Some(&TimesFeedback {
            t_net: 112,
            t_queue: 0,
            t_work: 5270,
            t_asset: 2428,
        }),
    );
    assert_eq!(
        format_complete_log(&done0).as_deref(),
        Some(
            "mct done   site=om1 cost=5.0 work=3.5 t_work=5.27 t_net=2.54 ratio=1.51 f=1.051 n=1.604 makespan=4.6"
        )
    );
}

#[test]
fn test_fetch_offload_early_error_drops_logging_guard_and_releases_mct_makespan() {
    // Bind an ephemeral port and drop the listener immediately so TCP connect fails cleanly.
    let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
    let dead_addr = listener.local_addr().unwrap().to_string();
    drop(listener);

    let site = OffloadSite::new(
        dead_addr,
        "om1",
        Config::new(Decode::Gpu, Render::Gpu, Encode::Cpu),
    );
    let lb = build_policy(vec![site], PolicyConfig::new(PolicyKind::MctConst)).unwrap();
    let state = Arc::new(ServerState {
        balancer: lb,
        segment_cache: None,
        coalescer: None,
        coalesce_real: false,
        prefetch: None,
        psc: None,
    });

    smol::block_on(async {
        let res = fetch_offload(&state, "/offload/show/f1.json/0/10", None)
            .await
            .unwrap();
        assert!(
            res.is_err(),
            "connect to closed port must return OffloadError"
        );
    });

    let Policy::Mct(mct) = state.balancer.policy() else {
        panic!("expected Mct");
    };
    let ws = mct.worker_states();
    assert_eq!(ws[0].in_flight, 0);
    assert!((ws[0].makespan - 0.0).abs() < 1e-9);
}

#[test]
fn test_aco_full_sequence_log_format_invariants() {
    let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("..");
    let Ok(sites) = load_cluster_csv(root.join("servers_container/cluster_endpoint_c1.csv")) else {
        return;
    };
    let Ok(predictor) = CostPredictor::load(
        root.join("stat_predict/coef.csv"),
        root.join("stat_predict/features.csv"),
    ) else {
        return;
    };
    let Ok(seq_text) =
        std::fs::read_to_string(root.join("servers_benchmark/sequences/seq_a1.2_case1.csv"))
    else {
        return;
    };

    let mut lines = seq_text.lines().filter(|l| !l.trim().is_empty());
    let header: Vec<&str> = lines.next().unwrap().split(',').collect();
    let path_col = header.iter().position(|&h| h == "path").unwrap();
    let seq_paths: Vec<String> = lines
        .map(|l| {
            l.splitn(header.len(), ',')
                .nth(path_col)
                .unwrap()
                .to_string()
        })
        .collect();

    let lb = build_policy(
        sites,
        PolicyConfig::new(PolicyKind::Aco).with_cost_model(predictor),
    )
    .unwrap();

    let mut sel_lines = Vec::new();
    let mut done_lines = Vec::new();
    for (i, path) in seq_paths.iter().enumerate() {
        let out = lb.select_ticket(Some(path));
        let sel = format_select_log(&out.decision);
        assert_eq!(sel.len(), 1);
        assert!(sel[0].starts_with("aco select path="));
        assert!(sel[0].contains(" est/tau/p=["));
        assert!(sel[0].ends_with(" fallback=0"));
        sel_lines.push(sel.into_iter().next().unwrap());

        let fb = TimesFeedback {
            t_net: 120 + (i % 5) as i64 * 30,
            t_queue: 0,
            t_work: 3000 + (i % 7) as i64 * 400,
            t_asset: 1800,
        };
        let done = lb.complete_ticket(out.worker_idx, out.ticket, Some(&fb));
        let done_line = format_complete_log(&done).unwrap();
        assert!(done_line.starts_with("aco done   site="));
        assert!(done_line.contains(" show="));
        assert!(done_line.contains(" reward="));
        assert!(done_line.contains(" tau="));
        done_lines.push(done_line);
    }
    assert_eq!(sel_lines.len(), 300);
    assert_eq!(done_lines.len(), 300);
}
