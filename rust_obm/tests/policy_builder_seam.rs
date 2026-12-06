//! Seam S2 tests: pure policy builders in `rust_obm` vs the pre-refactor direct constructors,
//! verifying identical picks, identical decision records, and identical feedback state across
//! all 11 policies on both generated inputs and recorded experiment inputs.

use std::collections::VecDeque;
use std::path::Path;

use rust_obm::cost_lookup::CostLookup;
use rust_obm::cost_predict::CostPredictor;
use rust_obm::mod_load_balancer::base_balancer::{LoadBalancer, LoadBalancerPolicy};
use rust_obm::mod_load_balancer::config::{Config, Decode, Encode, Render};
use rust_obm::mod_load_balancer::policy_aco::ACO;
use rust_obm::mod_load_balancer::policy_mct::MCT;
use rust_obm::mod_load_balancer::policy_throttled::Throttled;
use rust_obm::mod_load_balancer::{
    AcoLB, CONST_WORK_S, CompleteDetail, DEFAULT_ACO_SEED, EsceLB, FLAT_PRIOR,
    InterleavedWeightedRRLB, MctLB, OffloadSite, POLICIES, Policy, PolicyConfig, PolicyKind,
    RoundRobinLB, SelectDetail, Throttled2LB, ThrottledCore, ThrottledLB, TimesFeedback,
    build_policy,
};

const SYNTH_COEF: &str = "\
stage,backend,a,n_video,chroma_frac,video_frac
decode,gpu,0.1,0.5,0,0
decode,cpu,0.3,0.9,0,0
render,gpu,0.2,0,3,0
render,llvmpipe,1.2,0,5,0
render,cpu,5.0,0,4,0
encode,gpu+cpu,1.5,0,0,0.5
encode,llvmpipe+cpu,1.8,0,0,0.6
encode,cpu+cpu,1.0,0,0,0.2
";

const SYNTH_FEATURES: &str = "\
n_video,chroma_frac,video_frac,seg_frac,path
2,1,1,1,/offload/show/f1.json/0/10/1280/720/race/landscape/2/race|race/drivers|Sam
1,0,0.5,1,/offload/show/f1.json/0/10/1280/720/race/landscape/1/race|race/drivers|Sam
1,0,1,1,/offload/show/f1.json/0/10/1280/720/race/landscape/1+2/race|race/drivers|Sam
3,0.5,1,1,/offload/show/forecast.json/0/10/1280/720/core/landscape/3/map|map_colour/w|Weather Icons
1,0,1,0.4,/offload/show/forest.json/80/90/1280/720/core/landscape/1/bg|calm,dots
";

// Lookup table intentionally covers only a subset of (config, path) pairs so `mct_lookup` hits
// BOTH lookup hits and lookup misses (falling back to CostPredictor).
const SYNTH_LOOKUP: &str = "\
config,time_s,n,path
gpu_gpu_cpu,3.1,5,/offload/show/f1.json/0/10/1280/720/race/landscape/2/race|race/drivers|Sam
gpu_llvmpipe_cpu,5.4,4,/offload/show/f1.json/0/10/1280/720/race/landscape/2/race|race/drivers|Sam
gpu_gpu_cpu,4.2,3,/offload/show/forecast.json/0/10/1280/720/core/landscape/3/map|map_colour/w|Weather Icons
gpu_cpu_cpu,11.5,2,/offload/show/forest.json/80/90/1280/720/core/landscape/1/bg|calm,dots
";

fn synth_sites() -> Vec<OffloadSite> {
    let cfg = |r| Config::new(Decode::Gpu, r, Encode::Cpu);
    vec![
        OffloadSite::new(
            "obm-offload-om1:7010",
            "id=om1_ip=obm-offload-om1_port=7010_decoding=gpu_composition=gpu_encoding=cpu",
            cfg(Render::Gpu),
        ),
        OffloadSite::new(
            "obm-offload-om2:7020",
            "id=om2_ip=obm-offload-om2_port=7020_decoding=gpu_composition=llvmpipe_encoding=cpu",
            cfg(Render::Llvmpipe),
        ),
        OffloadSite::new(
            "obm-offload-om3:7030",
            "id=om3_ip=obm-offload-om3_port=7030_decoding=gpu_composition=cpu_encoding=cpu",
            cfg(Render::Cpu),
        ),
        OffloadSite::new(
            "10.10.0.2:7010",
            "id=rs1_ip=10.10.0.2_port=7010_decoding=gpu_composition=gpu_encoding=cpu",
            cfg(Render::Gpu),
        ),
        OffloadSite::new(
            "10.10.0.2:7020",
            "id=rs2_ip=10.10.0.2_port=7020_decoding=gpu_composition=llvmpipe_encoding=cpu",
            cfg(Render::Llvmpipe),
        ),
        OffloadSite::new(
            "10.10.0.2:7030",
            "id=rs3_ip=10.10.0.2_port=7030_decoding=gpu_composition=cpu_encoding=cpu",
            cfg(Render::Cpu),
        ),
    ]
}

#[derive(Clone)]
enum Step {
    Select {
        req_id: usize,
        path: Option<String>,
    },
    Complete {
        req_id: usize,
        feedback: Option<TimesFeedback>,
    },
}

fn synth_workload(include_unknown: bool) -> Vec<Step> {
    let mut paths: Vec<Option<String>> = vec![
        Some("/offload/show/f1.json/0/10/1280/720/race/landscape/2/race|race/drivers|Sam".into()),
        // percent-encoded path
        Some(
            "/offload/show/forecast.json/0/10/1280/720/core/landscape/3/map%7Cmap_colour/w%7CWeather%20Icons"
                .into(),
        ),
        // PSC one-pass pair path (<k>*<n>) -> exercises predict_any -> predict_pair
        Some(
            "/offload/show/f1.json/0/10/1280/720/race/landscape/1*2/race|race/drivers|Sam".into(),
        ),
        // PSC rebuild path (<k>+<n>)
        Some(
            "/offload/show/f1.json/0/10/1280/720/race/landscape/1+2/race|race/drivers|Sam".into(),
        ),
        // comma in path + short segment
        Some("/offload/show/forest.json/80/90/1280/720/core/landscape/1/bg|calm,dots".into()),
    ];
    if include_unknown {
        paths.push(Some(
            "/offload/show/unseen.json/0/10/1280/720/x/landscape/1/a|b".into(),
        ));
        paths.push(None);
    }

    // Interleaved bursty schedule: up to 10 requests in flight, completions out of order,
    // including None feedback (failed request) and all-zero feedback (missing timings).
    let mut steps = Vec::new();
    let mut inflight: VecDeque<usize> = VecDeque::new();
    let mut next_id = 0usize;

    for round in 0..40 {
        let burst = if round % 5 == 0 { 3 } else { 1 };
        for b in 0..burst {
            let path = paths[(round * 3 + b) % paths.len()].clone();
            steps.push(Step::Select {
                req_id: next_id,
                path,
            });
            inflight.push_back(next_id);
            next_id += 1;
        }
        while inflight.len() > 6 {
            let done_id = if round % 3 == 0 {
                inflight.pop_back().unwrap()
            } else {
                inflight.pop_front().unwrap()
            };
            let feedback = match done_id % 11 {
                0 => None,
                1 => Some(TimesFeedback::default()),
                k => Some(TimesFeedback {
                    t_net: 120 + (k as i64) * 35,
                    t_queue: (k as i64) * 10,
                    t_work: 2200 + (k as i64) * 450,
                    t_asset: 1400 + (k as i64) * 210,
                }),
            };
            steps.push(Step::Complete {
                req_id: done_id,
                feedback,
            });
        }
    }
    while let Some(done_id) = inflight.pop_front() {
        steps.push(Step::Complete {
            req_id: done_id,
            feedback: Some(TimesFeedback {
                t_net: 200,
                t_queue: 0,
                t_work: 3500,
                t_asset: 1800,
            }),
        });
    }
    steps
}

/// Runs the exact same non-throttling workload through two balancers (`old` and `new`) and asserts
/// identical picks, identical decision records (optionally ignoring `lookup_misses` on the old
/// closure-based `mct_lookup`), and identical completion records.
fn assert_identical_run<P1: LoadBalancerPolicy, P2: LoadBalancerPolicy>(
    old: &LoadBalancer<P1>,
    new: &LoadBalancer<P2>,
    steps: &[Step],
    ignore_lookup_misses: bool,
) {
    let mut old_inflight = std::collections::HashMap::new();
    let mut new_inflight = std::collections::HashMap::new();

    for (step_idx, step) in steps.iter().enumerate() {
        match step {
            Step::Select { req_id, path } => {
                let o1 = old.select_ticket(path.as_deref());
                let o2 = new.select_ticket(path.as_deref());
                assert_eq!(
                    o1.worker_idx, o2.worker_idx,
                    "step {step_idx} req {req_id} path {path:?}: worker_idx mismatch"
                );
                if ignore_lookup_misses {
                    let mut d1 = o1.decision.clone();
                    let mut d2 = o2.decision.clone();
                    if let SelectDetail::Mct(m) = &mut d1.detail {
                        m.lookup_misses.clear();
                    }
                    if let SelectDetail::Mct(m) = &mut d2.detail {
                        m.lookup_misses.clear();
                    }
                    assert_eq!(
                        d1, d2,
                        "step {step_idx} req {req_id}: select decision mismatch"
                    );
                } else {
                    assert_eq!(
                        o1.decision, o2.decision,
                        "step {step_idx} req {req_id}: select decision mismatch"
                    );
                }
                old_inflight.insert(*req_id, (o1.worker_idx, o1.ticket));
                new_inflight.insert(*req_id, (o2.worker_idx, o2.ticket));
            }
            Step::Complete { req_id, feedback } => {
                let (w1, t1) = old_inflight.remove(req_id).unwrap();
                let (w2, t2) = new_inflight.remove(req_id).unwrap();
                let c1 = old.complete_ticket(w1, t1, feedback.as_ref());
                let c2 = new.complete_ticket(w2, t2, feedback.as_ref());
                assert_eq!(
                    c1, c2,
                    "step {step_idx} req {req_id}: complete decision mismatch"
                );
            }
        }
    }
}

#[test]
fn test_seam_s2_identical_picks_and_state_synthetic_all_policies() {
    let sites = synth_sites();
    let predictor = CostPredictor::from_csv(SYNTH_COEF, SYNTH_FEATURES).unwrap();
    let lookup = CostLookup::from_csv(SYNTH_LOOKUP).unwrap();
    let steps = synth_workload(false);
    let steps_with_unknown = synth_workload(true);

    // 1. rr
    {
        let old = RoundRobinLB::new(sites.clone());
        let new = build_policy(sites.clone(), PolicyConfig::new(PolicyKind::Rr)).unwrap();
        assert_identical_run(&old, &new, &steps_with_unknown, false);
    }

    // 2. iwrr
    {
        let old = InterleavedWeightedRRLB::new(sites.clone());
        let new = build_policy(sites.clone(), PolicyConfig::new(PolicyKind::Iwrr)).unwrap();
        assert_identical_run(&old, &new, &steps_with_unknown, false);
    }

    // 3. esce
    {
        let old = EsceLB::new(sites.clone());
        let new = build_policy(sites.clone(), PolicyConfig::new(PolicyKind::Esce)).unwrap();
        assert_identical_run(&old, &new, &steps_with_unknown, false);
        let Policy::Esce(new_esce) = new.policy() else {
            panic!("expected Esce");
        };
        assert_eq!(old.policy().in_flight(), new_esce.in_flight());
    }

    // 4. mct (fallback = false and fallback = true)
    for (fallback, wl) in [(false, &steps), (true, &steps_with_unknown)] {
        let p_old = predictor.clone();
        let old_mct = MCT::with_predict(
            &sites,
            move |path: &str, site: &OffloadSite| p_old.predict_any(path, site),
            fallback,
        );
        let old = MctLB::with_policy(sites.clone(), old_mct);
        let new = build_policy(
            sites.clone(),
            PolicyConfig::new(PolicyKind::Mct)
                .with_cost_model(predictor.clone())
                .with_fallback(fallback),
        )
        .unwrap();
        assert_identical_run(&old, &new, wl, false);
        let Policy::Mct(new_mct) = new.policy() else {
            panic!("expected Mct");
        };
        assert_eq!(old.policy().worker_states(), new_mct.worker_states());
    }

    // 5. mct_lookup (verifies picks, state, AND lookup_misses)
    {
        let l_old = lookup.clone();
        let p_old = predictor.clone();
        let old_mct = MCT::with_predict(
            &sites,
            move |path: &str, site: &OffloadSite| {
                l_old
                    .predict(path, site)
                    .or_else(|| p_old.predict_any(path, site))
            },
            false,
        );
        let old = MctLB::with_policy(sites.clone(), old_mct);
        let new = build_policy(
            sites.clone(),
            PolicyConfig::new(PolicyKind::MctLookup)
                .with_cost_lookup(lookup.clone())
                .with_cost_model(predictor.clone()),
        )
        .unwrap();
        assert_identical_run(&old, &new, &steps, true);
        let Policy::Mct(new_mct) = new.policy() else {
            panic!("expected Mct");
        };
        assert_eq!(old.policy().worker_states(), new_mct.worker_states());

        // Check lookup_misses explicitly on a path present in lookup only for gpu_gpu_cpu & gpu_llvmpipe_cpu
        let path = "/offload/show/f1.json/0/10/1280/720/race/landscape/2/race|race/drivers|Sam";
        let out = new.select_ticket(Some(path));
        let SelectDetail::Mct(detail) = out.decision.detail else {
            panic!("expected Mct detail");
        };
        // om3 and rs3 are gpu_cpu_cpu -> not in SYNTH_LOOKUP for this path
        assert_eq!(
            detail.lookup_misses,
            vec![sites[2].name.clone(), sites[5].name.clone()]
        );
    }

    // 6. mct_const
    {
        let old_mct =
            MCT::with_predict(&sites, |_: &str, _: &OffloadSite| Some(CONST_WORK_S), false);
        let old = MctLB::with_policy(sites.clone(), old_mct);
        let new = build_policy(sites.clone(), PolicyConfig::new(PolicyKind::MctConst)).unwrap();
        assert_identical_run(&old, &new, &steps, false);
        let Policy::Mct(new_mct) = new.policy() else {
            panic!("expected Mct");
        };
        assert_eq!(old.policy().worker_states(), new_mct.worker_states());
    }

    // 7. mct_const_flat
    {
        let old_mct = MCT::with_prior(
            &sites,
            |_: &str, _: &OffloadSite| Some(CONST_WORK_S),
            false,
            Some(FLAT_PRIOR),
        );
        let old = MctLB::with_policy(sites.clone(), old_mct);
        let new = build_policy(sites.clone(), PolicyConfig::new(PolicyKind::MctConstFlat)).unwrap();
        assert_identical_run(&old, &new, &steps, false);
        let Policy::Mct(new_mct) = new.policy() else {
            panic!("expected Mct");
        };
        assert_eq!(old.policy().worker_states(), new_mct.worker_states());
    }

    // 8. aco (fallback = false and fallback = true, default & custom seed)
    for (fallback, seed, wl) in [
        (false, DEFAULT_ACO_SEED, &steps),
        (true, 9999, &steps_with_unknown),
    ] {
        let p_old = predictor.clone();
        let old_aco = ACO::with_predict(
            &sites,
            move |path: &str, site: &OffloadSite| p_old.predict_any(path, site),
            fallback,
            seed,
        );
        let old = AcoLB::with_policy(sites.clone(), old_aco);
        let new = build_policy(
            sites.clone(),
            PolicyConfig::new(PolicyKind::Aco)
                .with_cost_model(predictor.clone())
                .with_fallback(fallback)
                .with_aco_seed(seed),
        )
        .unwrap();
        assert_identical_run(&old, &new, wl, false);
        let Policy::Aco(new_aco) = new.policy() else {
            panic!("expected Aco");
        };
        assert_eq!(old.policy().state_snapshot(), new_aco.state_snapshot());
    }

    // 9. aco_const
    {
        let seed = 4242;
        let old_aco = ACO::with_predict(
            &sites,
            |_: &str, _: &OffloadSite| Some(CONST_WORK_S),
            false,
            seed,
        );
        let old = AcoLB::with_policy(sites.clone(), old_aco);
        let new = build_policy(
            sites.clone(),
            PolicyConfig::new(PolicyKind::AcoConst).with_aco_seed(seed),
        )
        .unwrap();
        assert_identical_run(&old, &new, &steps, false);
        let Policy::Aco(new_aco) = new.policy() else {
            panic!("expected Aco");
        };
        assert_eq!(old.policy().state_snapshot(), new_aco.state_snapshot());
    }
}

/// 10 & 11. Throttled (limit 1) and Throttled2 (limit 2): compares
/// - pure `ThrottledCore` + external FIFO park queue,
/// - `PolicyLB` via sync `try_select_ticket` / `complete_ticket` + FIFO park queue,
/// - old `ThrottledLB` / `Throttled2LB` via async `select_wait` / `complete`,
/// - new `PolicyLB` via async `select_wait` / `complete`.
#[test]
fn test_seam_s2_throttled_and_throttled2_sync_vs_async_parity() {
    let sites = synth_sites();
    let n_sites = sites.len();

    for (limit, kind) in [
        (1usize, PolicyKind::Throttled),
        (2usize, PolicyKind::Throttled2),
    ] {
        // Schedule: 30 requests arrive in bursts; completions free slots in varied order.
        let mut core = ThrottledCore::new(n_sites, limit);
        let sync_lb = build_policy(sites.clone(), PolicyConfig::new(kind)).unwrap();
        let async_new_lb = build_policy(sites.clone(), PolicyConfig::new(kind)).unwrap();

        let mut core_picks = Vec::new();
        let mut sync_picks = Vec::new();
        let mut async_new_picks = Vec::new();
        let mut async_old_picks = Vec::new();

        // 1) Pure ThrottledCore + FIFO park queue
        {
            let mut parked: VecDeque<usize> = VecDeque::new();
            let mut active: VecDeque<(usize, usize)> = VecDeque::new(); // (req_id, site_idx)
            for req_id in 0..30 {
                if parked.is_empty()
                    && let Some(idx) = core.try_select()
                {
                    core_picks.push((req_id, idx));
                    active.push_back((req_id, idx));
                } else {
                    parked.push_back(req_id);
                }
                // Release one active job periodically once saturated
                if req_id >= n_sites * limit && req_id % 2 == 0 {
                    let (_, freed) = if req_id % 4 == 0 {
                        active.pop_back().unwrap()
                    } else {
                        active.pop_front().unwrap()
                    };
                    core.release(freed);
                    if let Some(w_req) = parked.pop_front() {
                        let idx = core.try_select().expect("slot just released");
                        core_picks.push((w_req, idx));
                        active.push_back((w_req, idx));
                    }
                }
            }
            while let Some((_, freed)) = active.pop_front() {
                core.release(freed);
                if let Some(w_req) = parked.pop_front() {
                    let idx = core.try_select().expect("slot just released");
                    core_picks.push((w_req, idx));
                    active.push_back((w_req, idx));
                }
            }
            assert!(parked.is_empty());
        }

        // 2) PolicyLB via sync `try_select_ticket` / `complete_ticket` + FIFO park queue
        {
            let mut parked: VecDeque<usize> = VecDeque::new();
            let mut active: VecDeque<(usize, usize, rust_obm::mod_load_balancer::PolicyTicket)> =
                VecDeque::new();
            for req_id in 0..30 {
                if parked.is_empty()
                    && let Some(out) = sync_lb.try_select_ticket(Some("/p"))
                {
                    sync_picks.push((req_id, out.worker_idx));
                    active.push_back((req_id, out.worker_idx, out.ticket));
                } else {
                    parked.push_back(req_id);
                }
                if req_id >= n_sites * limit && req_id % 2 == 0 {
                    let (_, freed, ticket) = if req_id % 4 == 0 {
                        active.pop_back().unwrap()
                    } else {
                        active.pop_front().unwrap()
                    };
                    sync_lb.complete_ticket(freed, ticket, None);
                    if let Some(w_req) = parked.pop_front() {
                        let out = sync_lb
                            .try_select_ticket(Some("/p"))
                            .expect("slot just released");
                        sync_picks.push((w_req, out.worker_idx));
                        active.push_back((w_req, out.worker_idx, out.ticket));
                    }
                }
            }
            while let Some((_, freed, ticket)) = active.pop_front() {
                sync_lb.complete_ticket(freed, ticket, None);
                if let Some(w_req) = parked.pop_front() {
                    let out = sync_lb
                        .try_select_ticket(Some("/p"))
                        .expect("slot just released");
                    sync_picks.push((w_req, out.worker_idx));
                    active.push_back((w_req, out.worker_idx, out.ticket));
                }
            }
            assert!(parked.is_empty());
        }

        // 3) Async select_wait on new PolicyLB
        smol::block_on(async {
            let mut waiting = VecDeque::new();
            let mut active = VecDeque::new();
            for req_id in 0..30 {
                let fut = async_new_lb.policy().select_wait(Some("/p"), &sites);
                if active.len() < n_sites * limit && waiting.is_empty() {
                    let out = fut.await;
                    async_new_picks.push((req_id, out.worker_idx));
                    active.push_back((req_id, out.worker_idx, out.ticket));
                } else {
                    waiting.push_back((req_id, fut));
                }
                if req_id >= n_sites * limit && req_id % 2 == 0 {
                    let (_, freed, ticket) = if req_id % 4 == 0 {
                        active.pop_back().unwrap()
                    } else {
                        active.pop_front().unwrap()
                    };
                    async_new_lb.complete_ticket(freed, ticket, None);
                    if let Some((w_req, w_fut)) = waiting.pop_front() {
                        let out = w_fut.await;
                        async_new_picks.push((w_req, out.worker_idx));
                        active.push_back((w_req, out.worker_idx, out.ticket));
                    }
                }
            }
            while let Some((_, freed, ticket)) = active.pop_front() {
                async_new_lb.complete_ticket(freed, ticket, None);
                if let Some((w_req, w_fut)) = waiting.pop_front() {
                    let out = w_fut.await;
                    async_new_picks.push((w_req, out.worker_idx));
                    active.push_back((w_req, out.worker_idx, out.ticket));
                }
            }
        });

        // 4) Old concrete ThrottledLB / Throttled2LB via async select_wait
        smol::block_on(async {
            macro_rules! run_old {
                ($lb:expr) => {{
                    let lb = $lb;
                    let mut waiting = VecDeque::new();
                    let mut active = VecDeque::new();
                    for req_id in 0..30 {
                        let fut = lb.policy().select_wait(Some("/p"), &sites);
                        if active.len() < n_sites * limit && waiting.is_empty() {
                            let out = fut.await;
                            async_old_picks.push((req_id, out.worker_idx));
                            active.push_back((req_id, out.worker_idx, out.ticket));
                        } else {
                            waiting.push_back((req_id, fut));
                        }
                        if req_id >= n_sites * limit && req_id % 2 == 0 {
                            let (_, freed, ticket) = if req_id % 4 == 0 {
                                active.pop_back().unwrap()
                            } else {
                                active.pop_front().unwrap()
                            };
                            lb.complete_ticket(freed, ticket, None);
                            if let Some((w_req, w_fut)) = waiting.pop_front() {
                                let out = w_fut.await;
                                async_old_picks.push((w_req, out.worker_idx));
                                active.push_back((w_req, out.worker_idx, out.ticket));
                            }
                        }
                    }
                    while let Some((_, freed, ticket)) = active.pop_front() {
                        lb.complete_ticket(freed, ticket, None);
                        if let Some((w_req, w_fut)) = waiting.pop_front() {
                            let out = w_fut.await;
                            async_old_picks.push((w_req, out.worker_idx));
                            active.push_back((w_req, out.worker_idx, out.ticket));
                        }
                    }
                    lb.policy().free_queue()
                }};
            }

            let old_free_q = if limit == 1 {
                run_old!(ThrottledLB::new(sites.clone()))
            } else {
                run_old!(Throttled2LB::new(sites.clone()))
            };

            let sync_free_q = match sync_lb.policy() {
                Policy::Throttled(p) => p.free_queue(),
                Policy::Throttled2(p) => p.free_queue(),
                _ => unreachable!(),
            };
            let async_new_free_q = match async_new_lb.policy() {
                Policy::Throttled(p) => p.free_queue(),
                Policy::Throttled2(p) => p.free_queue(),
                _ => unreachable!(),
            };
            let core_free_q: Vec<usize> = core.free_queue().iter().copied().collect();

            assert_eq!(
                core_picks, sync_picks,
                "limit {limit}: core vs sync PolicyLB"
            );
            assert_eq!(
                sync_picks, async_new_picks,
                "limit {limit}: sync vs async PolicyLB"
            );
            assert_eq!(
                async_new_picks, async_old_picks,
                "limit {limit}: new vs old Throttled"
            );
            assert_eq!(
                core_free_q, sync_free_q,
                "limit {limit}: core vs sync free_queue"
            );
            assert_eq!(
                sync_free_q, async_new_free_q,
                "limit {limit}: sync vs async free_queue"
            );
            assert_eq!(
                async_new_free_q, old_free_q,
                "limit {limit}: new vs old free_queue"
            );
        });
    }
}

/// Real recorded experiment inputs: loads `servers_container/cluster_endpoint_c1.csv`,
/// `stat_predict/{coef,features,lookup}.csv`, and `servers_benchmark/sequences/seq_a1.2_case1.csv`
/// (300 real requests) and verifies old-vs-new identical picks + feedback state across all
/// non-throttling policies plus throttled/throttled2.
#[test]
fn test_seam_s2_recorded_seq_a1_2_case1_all_policies() {
    let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("..");
    let coef_path = root.join("stat_predict/coef.csv");
    let feat_path = root.join("stat_predict/features.csv");
    let lookup_path = root.join("stat_predict/lookup.csv");
    let seq_path = root.join("servers_benchmark/sequences/seq_a1.2_case1.csv");

    let (Ok(predictor), Ok(lookup), Ok(seq_text)) = (
        CostPredictor::load(&coef_path, &feat_path),
        CostLookup::load(&lookup_path),
        std::fs::read_to_string(&seq_path),
    ) else {
        // Skipped only if repo data files are absent
        return;
    };

    let sites = synth_sites(); // exact same 6-site c1 layout (om1..3, rs1..3)

    // Parse seq CSV by column name (`path` column)
    let mut lines = seq_text.lines().filter(|l| !l.trim().is_empty());
    let header: Vec<&str> = lines.next().unwrap().split(',').collect();
    let path_col = header.iter().position(|&h| h == "path").unwrap();
    let seq_paths: Vec<String> = lines
        .map(|l| {
            let parts: Vec<&str> = l.splitn(header.len(), ',').collect();
            parts[path_col].to_string()
        })
        .collect();
    assert_eq!(seq_paths.len(), 300);

    // Build an overlapping 300-request replay schedule with deterministic realistic feedback
    let mut steps = Vec::new();
    let mut inflight = VecDeque::new();
    for (req_id, path) in seq_paths.iter().enumerate() {
        steps.push(Step::Select {
            req_id,
            path: Some(path.clone()),
        });
        inflight.push_back(req_id);
        if inflight.len() > 8 {
            let done_id = inflight.pop_front().unwrap();
            let fb = if done_id % 37 == 0 {
                None
            } else {
                Some(TimesFeedback {
                    t_net: 90 + (done_id % 7) as i64 * 25,
                    t_queue: (done_id % 5) as i64 * 80,
                    t_work: 2500 + (done_id % 13) as i64 * 350,
                    t_asset: 1600 + (done_id % 9) as i64 * 220,
                })
            };
            steps.push(Step::Complete {
                req_id: done_id,
                feedback: fb,
            });
        }
    }
    while let Some(done_id) = inflight.pop_front() {
        steps.push(Step::Complete {
            req_id: done_id,
            feedback: Some(TimesFeedback {
                t_net: 150,
                t_queue: 0,
                t_work: 3200,
                t_asset: 1800,
            }),
        });
    }

    // rr, iwrr, esce
    assert_identical_run(
        &RoundRobinLB::new(sites.clone()),
        &build_policy(sites.clone(), PolicyConfig::new(PolicyKind::Rr)).unwrap(),
        &steps,
        false,
    );
    assert_identical_run(
        &InterleavedWeightedRRLB::new(sites.clone()),
        &build_policy(sites.clone(), PolicyConfig::new(PolicyKind::Iwrr)).unwrap(),
        &steps,
        false,
    );
    {
        let old = EsceLB::new(sites.clone());
        let new = build_policy(sites.clone(), PolicyConfig::new(PolicyKind::Esce)).unwrap();
        assert_identical_run(&old, &new, &steps, false);
        let Policy::Esce(new_esce) = new.policy() else {
            unreachable!()
        };
        assert_eq!(old.policy().in_flight(), new_esce.in_flight());
    }

    // mct
    {
        let p_old = predictor.clone();
        let old = MctLB::with_policy(
            sites.clone(),
            MCT::with_predict(&sites, move |p, s| p_old.predict_any(p, s), false),
        );
        let new = build_policy(
            sites.clone(),
            PolicyConfig::new(PolicyKind::Mct).with_cost_model(predictor.clone()),
        )
        .unwrap();
        assert_identical_run(&old, &new, &steps, false);
        let Policy::Mct(new_mct) = new.policy() else {
            unreachable!()
        };
        assert_eq!(old.policy().worker_states(), new_mct.worker_states());
    }

    // mct_lookup
    {
        let l_old = lookup.clone();
        let p_old = predictor.clone();
        let old = MctLB::with_policy(
            sites.clone(),
            MCT::with_predict(
                &sites,
                move |p, s| l_old.predict(p, s).or_else(|| p_old.predict_any(p, s)),
                false,
            ),
        );
        let new = build_policy(
            sites.clone(),
            PolicyConfig::new(PolicyKind::MctLookup)
                .with_cost_lookup(lookup.clone())
                .with_cost_model(predictor.clone()),
        )
        .unwrap();
        assert_identical_run(&old, &new, &steps, true);
        let Policy::Mct(new_mct) = new.policy() else {
            unreachable!()
        };
        assert_eq!(old.policy().worker_states(), new_mct.worker_states());
    }

    // mct_const
    {
        let old = MctLB::with_policy(
            sites.clone(),
            MCT::with_predict(&sites, |_, _| Some(CONST_WORK_S), false),
        );
        let new = build_policy(sites.clone(), PolicyConfig::new(PolicyKind::MctConst)).unwrap();
        assert_identical_run(&old, &new, &steps, false);
        let Policy::Mct(new_mct) = new.policy() else {
            unreachable!()
        };
        assert_eq!(old.policy().worker_states(), new_mct.worker_states());
    }

    // mct_const_flat
    {
        let old = MctLB::with_policy(
            sites.clone(),
            MCT::with_prior(&sites, |_, _| Some(CONST_WORK_S), false, Some(FLAT_PRIOR)),
        );
        let new = build_policy(sites.clone(), PolicyConfig::new(PolicyKind::MctConstFlat)).unwrap();
        assert_identical_run(&old, &new, &steps, false);
        let Policy::Mct(new_mct) = new.policy() else {
            unreachable!()
        };
        assert_eq!(old.policy().worker_states(), new_mct.worker_states());
    }

    // aco
    {
        let p_old = predictor.clone();
        let old = AcoLB::with_policy(
            sites.clone(),
            ACO::with_predict(
                &sites,
                move |p, s| p_old.predict_any(p, s),
                false,
                DEFAULT_ACO_SEED,
            ),
        );
        let new = build_policy(
            sites.clone(),
            PolicyConfig::new(PolicyKind::Aco).with_cost_model(predictor.clone()),
        )
        .unwrap();
        assert_identical_run(&old, &new, &steps, false);
        let Policy::Aco(new_aco) = new.policy() else {
            unreachable!()
        };
        assert_eq!(old.policy().state_snapshot(), new_aco.state_snapshot());
    }

    // aco_const
    {
        let old = AcoLB::with_policy(
            sites.clone(),
            ACO::with_predict(&sites, |_, _| Some(CONST_WORK_S), false, DEFAULT_ACO_SEED),
        );
        let new = build_policy(sites.clone(), PolicyConfig::new(PolicyKind::AcoConst)).unwrap();
        assert_identical_run(&old, &new, &steps, false);
        let Policy::Aco(new_aco) = new.policy() else {
            unreachable!()
        };
        assert_eq!(old.policy().state_snapshot(), new_aco.state_snapshot());
    }

    // throttled2 (12 slots on 6 sites; 8 in-flight fits cleanly in direct sync select too)
    {
        let old = Throttled2LB::new(sites.clone());
        let new = build_policy(sites.clone(), PolicyConfig::new(PolicyKind::Throttled2)).unwrap();
        assert_identical_run(&old, &new, &steps, false);
        let Policy::Throttled2(new_t2) = new.policy() else {
            unreachable!()
        };
        assert_eq!(old.policy().free_queue(), new_t2.free_queue());
    }
}

#[test]
fn test_policy_kind_and_config_validation() {
    // Every POLICIES entry parses and round-trips
    assert_eq!(PolicyKind::ALL.len(), POLICIES.len());
    for (kind, &name) in PolicyKind::ALL.iter().zip(POLICIES.iter()) {
        assert_eq!(kind.as_str(), name);
        assert_eq!(kind.to_string(), name);
        assert_eq!(name.parse::<PolicyKind>().unwrap(), *kind);
    }
    let err = "bogus".parse::<PolicyKind>().unwrap_err();
    assert!(err.starts_with("Unknown policy 'bogus' (expected "));

    let sites = synth_sites();
    assert!(build_policy(vec![], PolicyConfig::new(PolicyKind::Rr)).is_err());
    assert!(build_policy(sites.clone(), PolicyConfig::new(PolicyKind::Mct)).is_err());
    assert!(build_policy(sites.clone(), PolicyConfig::new(PolicyKind::Aco)).is_err());
    assert!(build_policy(sites.clone(), PolicyConfig::new(PolicyKind::MctLookup)).is_err());
    assert!(
        build_policy(
            sites.clone(),
            PolicyConfig::new(PolicyKind::MctConst).with_const_work_s(0.0)
        )
        .is_err()
    );
    assert!(
        build_policy(
            sites.clone(),
            PolicyConfig::new(PolicyKind::MctConstFlat).with_const_work_s(f64::NAN)
        )
        .is_err()
    );
    assert!(
        build_policy(
            sites.clone(),
            PolicyConfig::new(PolicyKind::AcoConst).with_const_work_s(-1.0)
        )
        .is_err()
    );

    // Check type_name preserves Throttled<1> / Throttled<2> (needed by lb_log_check.py)
    let t1 = build_policy(sites.clone(), PolicyConfig::new(PolicyKind::Throttled)).unwrap();
    let t2 = build_policy(sites.clone(), PolicyConfig::new(PolicyKind::Throttled2)).unwrap();
    assert_eq!(
        t1.type_name(),
        std::any::type_name::<LoadBalancer<Throttled<1>>>()
    );
    assert_eq!(
        t2.type_name(),
        std::any::type_name::<LoadBalancer<Throttled<2>>>()
    );

    // Verify CompleteDetail variants carry expected policy tag
    let rr = build_policy(sites, PolicyConfig::new(PolicyKind::Rr)).unwrap();
    let out = rr.select_ticket(None);
    let done = rr.complete_ticket(out.worker_idx, out.ticket, None);
    assert_eq!(done.detail, CompleteDetail::Simple { policy: "rr" });
}
