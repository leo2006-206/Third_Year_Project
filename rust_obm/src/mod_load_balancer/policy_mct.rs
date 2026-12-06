use crate::cost_lookup::CostLookup;
use crate::cost_predict::CostPredictor;

use super::base_balancer::*;
use super::decision::{
    CompleteDecision, CompleteDetail, MctCompleteDetail, MctSelectDetail, MctSiteEstimate,
    SelectDecision, SelectDetail,
};
use std::sync::{Mutex, MutexGuard};

/// Result of predicting machine-neutral work (s) for one `(path, site)` pair.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct WorkPrediction {
    pub work: Option<f64>,
    /// `true` when a lookup table missed this `(config, path)` and fell back to the cost model.
    pub lookup_miss: bool,
}

/// Pure work predictor interface used by `MCT` and `ACO`.
pub trait PredictWork: Send + Sync {
    fn predict_work(&self, path: &str, site: &OffloadSite) -> WorkPrediction;
}

/// Adapter allowing any `Fn(&str, &OffloadSite) -> Option<f64>` closure/fn to be used as a
/// `PredictWork` implementation.
pub struct FnPredictor<F>(pub F);

impl<F> PredictWork for FnPredictor<F>
where
    F: Fn(&str, &OffloadSite) -> Option<f64> + Send + Sync,
{
    fn predict_work(&self, path: &str, site: &OffloadSite) -> WorkPrediction {
        WorkPrediction {
            work: (self.0)(path, site),
            lookup_miss: false,
        }
    }
}

/// Concrete pure work predictors used by the built-in MCT and ACO policy variants.
#[derive(Debug, Clone)]
pub enum WorkPredictor {
    /// Stat-predict linear cost model (`predict_any`: plain / sub / rebuild / pair).
    Model(CostPredictor),
    /// Measured lookup table per `(site config, path)`, falling back to `fallback_model` on miss.
    Lookup {
        lookup: CostLookup,
        fallback_model: CostPredictor,
    },
    /// Constant work prediction (s) for every path and site (ablation policies).
    Constant(f64),
}

impl PredictWork for WorkPredictor {
    fn predict_work(&self, path: &str, site: &OffloadSite) -> WorkPrediction {
        match self {
            Self::Model(predictor) => WorkPrediction {
                work: predictor.predict_any(path, site),
                lookup_miss: false,
            },
            Self::Lookup {
                lookup,
                fallback_model,
            } => match lookup.predict(path, site) {
                Some(work) => WorkPrediction {
                    work: Some(work),
                    lookup_miss: false,
                },
                None => WorkPrediction {
                    work: fallback_model.predict_any(path, site),
                    lookup_miss: true,
                },
            },
            Self::Constant(work_s) => WorkPrediction {
                work: Some(*work_s),
                lookup_miss: false,
            },
        }
    }
}

// exponentially weighted moving average
pub struct EWMA {
    learn_rate: f64,
    value: f64,
}

impl EWMA {
    pub(super) fn new(a: f64, init: f64) -> Self {
        assert!(a > 0.0);
        assert!(a < 1.0);
        assert!(init > 0.0);
        Self {
            learn_rate: a,
            value: init,
        }
    }
    pub(super) fn update(&mut self, x: f64) {
        self.value = (1.0 - self.learn_rate) * self.value + self.learn_rate * x;
    }
    pub(super) fn get(&self) -> f64 {
        self.value
    }
}

// What select remembers for complete: the exact cost it added (so complete removes the same
// number, even if the factors changed meanwhile) and the predicted work for the factor update
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct MctTicket {
    pub(super) cost: f64,         // s added to the site's makespan
    pub(super) work: Option<f64>, // machine-neutral predicted work (s), None if the path was unknown
}

/// Read-only snapshot of one MCT / ACO worker's adaptive feedback state.
#[derive(Debug, Clone, PartialEq)]
pub struct MctWorkerSnapshot {
    pub id: String,
    pub machine_f: f64,
    pub network_f: f64,
    pub makespan: f64,
    pub in_flight: usize,
}

pub struct MctWorker {
    pub(super) id: String,       // short site id for the log, e.g. om1
    pub(super) machine_f: EWMA,  // actual work / predicted work
    pub(super) network_f: EWMA,  // net + asset time (s)
    pub(super) makespan: f64,    // sum of the costs of the requests in flight (s), self-correcting
    pub(super) in_flight: usize, // for the fallback when a path has no prediction
}

impl MctWorker {
    fn new(id: &str, mach: f64, net: f64, learn: f64) -> Self {
        Self {
            id: id.to_string(),
            machine_f: EWMA::new(learn, mach),
            network_f: EWMA::new(learn, net),
            makespan: 0.0,
            in_flight: 0,
        }
    }
    pub(super) fn snapshot(&self) -> MctWorkerSnapshot {
        MctWorkerSnapshot {
            id: self.id.clone(),
            machine_f: self.machine_f.get(),
            network_f: self.network_f.get(),
            makespan: self.makespan,
            in_flight: self.in_flight,
        }
    }
    // this request's own cost on this site
    pub(super) fn taskspan(&self, predicted_work: f64) -> f64 {
        self.network_f.get() + (self.machine_f.get() * predicted_work)
    }
    // estimated completion time from now
    pub(super) fn predict(&self, predicted_work: f64) -> f64 {
        self.makespan + self.taskspan(predicted_work)
    }
    pub(super) fn add(&mut self, predicted_taskspan: f64) {
        self.makespan += predicted_taskspan;
        self.in_flight += 1;
    }
    // returns the raw (unclamped) work ratio, None if there was no sample to learn from
    pub(super) fn remove_update(
        &mut self,
        ticket: &MctTicket,
        feedback: Option<&TimesFeedback>,
    ) -> Option<f64> {
        // max: float rounding must not leave a negative backlog
        self.makespan = (self.makespan - ticket.cost).max(0.0);
        self.in_flight = self.in_flight.saturating_sub(1);

        // None = failed / timed out; t_work 0 = the site sent no X-Dana-Timings: no real sample
        let fb = feedback.filter(|fb| fb.t_work > 0)?;

        // feedback is in ms, the model in s
        self.network_f
            .update((fb.t_asset + fb.t_net) as f64 / 1000.0);
        let work = ticket.work.filter(|w| *w > 0.0)?;
        // clamped so one odd render (or a tiny prediction) can't swing the factor
        let ratio = (fb.t_work as f64 / 1000.0) / work;
        self.machine_f.update(ratio.clamp(0.25, 4.0));
        Some(ratio)
    }
}

// Minimum Completion Time: send to the site with the earliest estimated finish
// makespan + network + machine factor * predict(path, site).
// predict(path, site) gives the machine-neutral work (s) of the path on that site, None if unknown
// (e.g. CostPredictor::predict, or a constant). Unknown path: ESCE if fallback, else the request
// fails (panic in its own task)
pub struct MCT<P> {
    predict: P,
    fallback: bool,
    mct_vec: Mutex<Vec<MctWorker>>,
}

impl<P: PredictWork> MCT<P> {
    /// Builds MCT from a `PredictWork` implementation and optional flat prior `(machine_f, network_s)`.
    pub fn with_predictor(
        offloads: &[OffloadSite],
        predict: P,
        fallback: bool,
        prior: Option<(f64, f64)>,
    ) -> Self {
        Self {
            predict,
            fallback,
            mct_vec: Mutex::new(mct_workers(offloads, prior)),
        }
    }

    /// Read-only snapshot of every worker's adaptive feedback state.
    pub fn worker_states(&self) -> Vec<MctWorkerSnapshot> {
        self.lock().iter().map(MctWorker::snapshot).collect()
    }

    fn lock(&self) -> MutexGuard<'_, Vec<MctWorker>> {
        // A panic while holding the lock leaves the counts themselves consistent, so keep using them
        self.mct_vec
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
    }
}

impl<F> MCT<FnPredictor<F>>
where
    F: Fn(&str, &OffloadSite) -> Option<f64> + Send + Sync,
{
    pub fn with_predict(offloads: &[OffloadSite], predict: F, fallback: bool) -> Self {
        Self::with_prior(offloads, predict, fallback, None)
    }

    // prior: Some((machine factor, network s)) for every site instead of the om / rs priors
    pub fn with_prior(
        offloads: &[OffloadSite],
        predict: F,
        fallback: bool,
        prior: Option<(f64, f64)>,
    ) -> Self {
        Self::with_predictor(offloads, FnPredictor(predict), fallback, prior)
    }
}

impl<P: PredictWork> LoadBalancerPolicy for MCT<P> {
    type Ticket = MctTicket;

    // the site list alone can't make a predict function: build with MCT::with_predict /
    // MCT::with_predictor and LoadBalancer::with_policy instead
    fn new(_offloads: &[OffloadSite]) -> Self {
        panic!("MCT needs a predict function, use MCT::with_predict + LoadBalancer::with_policy")
    }

    fn select(&self, key: Option<&str>, workers: &[OffloadSite]) -> SelectOutcome<MctTicket> {
        // predictions don't need the lock
        let mut lookup_misses = Vec::new();
        let works: Option<Vec<f64>> = key.and_then(|path| {
            let mut out = Vec::with_capacity(workers.len());
            for w in workers {
                let pred = self.predict.predict_work(path, w);
                if pred.lookup_miss {
                    lookup_misses.push(w.name.clone());
                }
                out.push(pred.work?);
            }
            Some(out)
        });
        // before the lock: the panic only ends this request's task (smol catches it)
        if works.is_none() && !self.fallback {
            panic!(
                "mct: no prediction for path {} and fallback is off",
                key.unwrap_or("-")
            );
        }

        let mut vec = self.lock();
        let mut estimates = Vec::new();

        let (idx, work) = match works {
            Some(works) => {
                let mut min = f64::MAX;
                let mut idx = usize::default();
                // strict < : ties go to the lowest index
                for (i, &work) in works.iter().enumerate() {
                    let finish = vec[i].predict(work);
                    estimates.push(MctSiteEstimate {
                        site: vec[i].id.clone(),
                        finish_s: finish,
                    });
                    if finish < min {
                        min = finish;
                        idx = i;
                    }
                }
                (idx, Some(works[idx]))
            }
            None => {
                let idx = (0..vec.len()).min_by_key(|&i| vec[i].in_flight).unwrap();
                (idx, None)
            }
        };

        // unknown work: only the network part is counted in the backlog
        let cost = match work {
            Some(w) => vec[idx].taskspan(w),
            None => vec[idx].network_f.get(),
        };
        vec[idx].add(cost);
        let pick = vec[idx].id.clone();
        drop(vec);

        let decision = SelectDecision {
            worker_idx: idx,
            path: key.map(str::to_string),
            detail: SelectDetail::Mct(MctSelectDetail {
                pick,
                estimates,
                cost_s: cost,
                work_s: work,
                fallback: work.is_none(),
                lookup_misses,
            }),
        };
        SelectOutcome {
            worker_idx: idx,
            ticket: MctTicket { cost, work },
            decision,
        }
    }

    fn complete(
        &self,
        worker_idx: usize,
        ticket: MctTicket,
        feedback: Option<&TimesFeedback>,
    ) -> CompleteDecision {
        let mut vec = self.lock();
        let w = &mut vec[worker_idx];
        let ratio = w.remove_update(&ticket, feedback);
        // t_net = net + asset: the sample for the network estimate n
        let detail = MctCompleteDetail {
            site: w.id.clone(),
            cost_s: ticket.cost,
            work_s: ticket.work,
            t_work_s: feedback.map(|fb| fb.t_work as f64 / 1000.0),
            t_net_s: feedback.map(|fb| (fb.t_net + fb.t_asset) as f64 / 1000.0),
            ratio,
            machine_f: w.machine_f.get(),
            network_f: w.network_f.get(),
            makespan_s: w.makespan,
        };
        CompleteDecision {
            worker_idx,
            detail: CompleteDetail::Mct(detail),
        }
    }
}

pub type MctLB<P> = LoadBalancer<MCT<P>>;

// One MctWorker per site with the priors: om = reference machine, near; rs ~25% faster, twice
// the RTT (main server site names look like "id=om1_ip=..."; tests use plain "om1").
// prior Some((f, n)): the same start for every site instead
pub(super) fn mct_workers(offloads: &[OffloadSite], prior: Option<(f64, f64)>) -> Vec<MctWorker> {
    const LEARNING: f64 = 0.1;
    offloads
        .iter()
        .map(|of| {
            let id = short_id(&of.name);
            if let Some((mach, net)) = prior {
                MctWorker::new(id, mach, net, LEARNING)
            } else if id.starts_with("om") {
                MctWorker::new(id, 1.0, 1.5, LEARNING)
            } else {
                MctWorker::new(id, 0.75, 3.0, LEARNING)
            }
        })
        .collect()
}

// "id=om1_ip=..." (main server site name) -> "om1"; a plain name is kept
pub(super) fn short_id(name: &str) -> &str {
    let name = name.trim_start_matches("id=");
    name.split('_').next().unwrap_or(name)
}

#[cfg(test)]
mod tests {
    use super::*;
    use config::{Config, Decode, Encode, Render};

    // only "/p" is known: 1 s on a gpu render site, 4 s on a cpu one
    fn work(path: &str, site: &OffloadSite) -> Option<f64> {
        (path == "/p").then_some(match site.config.render {
            Render::Gpu => 1.0,
            _ => 4.0,
        })
    }

    // om1 gpu, om2 cpu: same priors (factor 1.0, net 1.5 s)
    fn sites() -> Vec<OffloadSite> {
        let cfg = |r| Config::new(Decode::Gpu, r, Encode::Cpu);
        vec![
            OffloadSite::new("a:1", "om1", cfg(Render::Gpu)),
            OffloadSite::new("b:1", "om2", cfg(Render::Cpu)),
        ]
    }

    type TestPredict = FnPredictor<fn(&str, &OffloadSite) -> Option<f64>>;

    fn mct(s: &[OffloadSite]) -> MCT<TestPredict> {
        MCT::with_predict(s, work, true)
    }

    fn approx(a: f64, b: f64) -> bool {
        (a - b).abs() < 1e-9
    }

    #[test]
    fn test_mct_picks_earliest_finish() {
        let s = sites();
        let p = mct(&s);
        // gpu 0 + 1.5 + 1 = 2.5 vs cpu 5.5
        let out0 = p.select(Some("/p"), &s);
        assert_eq!(out0.worker_idx, 0);
        assert!(approx(out0.ticket.cost, 2.5));
        // gpu 2.5 + 2.5 = 5.0 < 5.5
        assert_eq!(p.select(Some("/p"), &s).worker_idx, 0);
        // gpu 7.5 > cpu 5.5
        assert_eq!(p.select(Some("/p"), &s).worker_idx, 1);
    }

    #[test]
    fn test_mct_complete_removes_cost_and_learns() {
        let s = sites();
        let p = mct(&s);
        let out = p.select(Some("/p"), &s);
        let fb = TimesFeedback {
            t_net: 1000,
            t_queue: 0,
            t_work: 2000, // 2x the prediction
            t_asset: 1000,
        };
        let done = p.complete(out.worker_idx, out.ticket, Some(&fb));
        let vec = p.lock();
        assert!(approx(vec[0].makespan, 0.0));
        assert_eq!(vec[0].in_flight, 0);
        assert!(approx(vec[0].machine_f.get(), 0.9 * 1.0 + 0.1 * 2.0));
        assert!(approx(vec[0].network_f.get(), 0.9 * 1.5 + 0.1 * 2.0));
        match done.detail {
            CompleteDetail::Mct(d) => {
                assert_eq!(d.site, "om1");
                assert!(approx(d.ratio.unwrap(), 2.0));
                assert!(approx(d.machine_f, 1.1));
                assert!(approx(d.network_f, 1.55));
            }
            other => panic!("expected Mct complete detail, got {other:?}"),
        }
    }

    #[test]
    fn test_mct_ignores_missing_timings() {
        let s = sites();
        let p = mct(&s);
        let out = p.select(Some("/p"), &s);
        // no X-Dana-Timings -> all-zero feedback
        p.complete(out.worker_idx, out.ticket, Some(&TimesFeedback::default()));
        let out = p.select(Some("/p"), &s);
        p.complete(out.worker_idx, out.ticket, None);
        let vec = p.lock();
        assert!(approx(vec[0].machine_f.get(), 1.0));
        assert!(approx(vec[0].network_f.get(), 1.5));
        assert!(approx(vec[0].makespan, 0.0));
    }

    #[test]
    #[should_panic(expected = "fallback is off")]
    fn test_mct_no_fallback_rejects_unknown_path() {
        let s = sites();
        let p = MCT::with_predict(&s, work, false);
        assert_eq!(p.select(Some("/p"), &s).worker_idx, 0); // known path still fine
        p.select(Some("/unknown"), &s);
    }

    #[test]
    fn test_mct_unknown_path_falls_back_to_least_in_flight() {
        let s = sites();
        let p = mct(&s);
        let out = p.select(Some("/unknown"), &s);
        assert_eq!(out.worker_idx, 0);
        assert!(out.ticket.work.is_none());
        assert_eq!(p.select(None, &s).worker_idx, 1);
        assert_eq!(p.select(None, &s).worker_idx, 0);
    }

    #[test]
    fn test_mct_priors_from_cluster_csv_names() {
        let cfg = Config::new(Decode::Gpu, Render::Gpu, Encode::Cpu);
        let s = vec![
            OffloadSite::new("a:1", "id=om1_ip=obm-offload-om1_port=7010", cfg),
            OffloadSite::new("b:1", "id=rs1_ip=10.10.0.2_port=7010", cfg),
        ];
        let p = mct(&s);
        let vec = p.lock();
        assert!(approx(vec[0].machine_f.get(), 1.0));
        assert!(approx(vec[1].machine_f.get(), 0.75));
        assert!(approx(vec[1].network_f.get(), 3.0));
    }

    #[test]
    fn test_mct_constant_predict_closure() {
        // same work everywhere (no cost model): equal sites alternate by backlog
        let s = sites();
        let w = 2.0;
        let p = MCT::with_predict(&s, move |_: &str, _: &OffloadSite| Some(w), false);
        assert_eq!(p.select(Some("/any"), &s).worker_idx, 0);
        assert_eq!(p.select(Some("/any"), &s).worker_idx, 1);
        assert_eq!(p.select(Some("/any"), &s).worker_idx, 0);
    }

    #[test]
    fn test_mct_guard_drop_releases() {
        let s = sites();
        let lb = MctLB::with_policy(s.clone(), mct(&s));
        {
            let g = lb.select(Some("/p"));
            assert_eq!(g.name, "om1");
        } // dropped without finish
        assert_eq!(lb.select(Some("/p")).name, "om1"); // backlog back to 0, gpu still cheapest
    }

    #[test]
    fn test_mct_flat_prior_same_start_for_om_and_rs() {
        let cfg = Config::new(Decode::Gpu, Render::Gpu, Encode::Cpu);
        let s = vec![
            OffloadSite::new("a:1", "om1", cfg),
            OffloadSite::new("b:1", "rs1", cfg),
        ];
        // default priors: om 1.5 + 1.0 * 1 = 2.5, rs 3.0 + 0.75 * 1 = 3.75
        let p = mct(&s);
        let out = p.select(Some("/p"), &s);
        assert_eq!(out.worker_idx, 0);
        assert!(approx(out.ticket.cost, 2.5));
        // flat: both 1.0 + 1.0 * 1 = 2.0
        let p = MCT::with_prior(&s, work, true, Some((1.0, 1.0)));
        let w = p.lock();
        assert!(w.iter().all(|w| approx(w.taskspan(1.0), 2.0)));
    }
}
