//! OBM request engine on the DES core (timing_model.md sec 1, 7; D158 Q10-Q11).
//!
//! One site request:
//!   arrive at main --leg_req--> site_arrive -> FIFO site queue -> start -> asset -> work -> U
//!   -> site_free (next job may start) --leg_head--> head at main --body--> done.
//! Site busy = asset + work + U (ONE worker per site); legs and body do not block the site.
//! Co-location (D171, option B): work is an AMOUNT drained at rate 1 / (1 + load), recomputed at every work start /
//! end on the host (a rate change reschedules work_done with a new version, stale work_done events are skipped):
//!   load(job on site i) = sum over the OTHER sites s of the host in their work phase of
//!     beta_i (legacy count model, D169) + b_cpu_i x cores_s / host cores + b_gpu_i x [i and s render on the GPU] / host GPUs.
//! Heat (machine busyness memory): at work start the amount is multiplied by 1 + heat_g_i x (h - h0)+, h = moving
//! average over the last `heat_window` of the host's working cores / host cores (before the run = idle).
//! A segment-cache hit is served at main after its own time, no site, no LB.
//! Site choice (ticket 04): at arrival the engine asks a [`Router`] (trace: the real site;
//! sim: the real rust_obm policy). `Park` = the policy holds the request at main (throttled);
//! parked requests wait FIFO and the head is retried after every complete(). complete() is
//! called after the whole body (lib_segment.rs: finish after the body is read), with the
//! feedback the real server parses from the head (send -> head ms minus queue + asset + work).
//! Dynamic jobs (v2 ticket 04, D175 Q4): the job table grows during the run. A router may push
//! jobs (prefetch / PSC renders) from any callback; the engine drains them after the callback
//! (`Router::take_new_jobs`), in order, at index = table length (the router predicts it, the engine
//! checks). Pushed jobs select / park / co-locate / heat exactly like seq jobs. At arrival the router
//! may make a job FOLLOW an in-flight leader (coalescing / prefetch): it never reaches a site and is
//! done at the leader's Done (= publish, complete() time) + its own send time.

use crate::des::{Sim, Time};
use std::collections::VecDeque;

/// Per-request times, already drawn (trace: measured; sim: sampled). All in microseconds.
#[derive(Debug, Clone, Default)]
pub struct JobTimes {
    pub asset: Time,
    /// Work amount at rate 1 (no co-location).
    pub work: Time,
    pub u: Time,
    pub body: Time,
    /// Cache hit only: whole time at main.
    pub hit: Time,
    /// Extra request-leg time (PSC rebuild: the sub pushed with the job, ticket 09); 0 = none.
    pub push: Time,
    /// Per-request RTT multiplier (D186 rtt_sigma); None = exact RTT. Scales the legs.
    pub rtt_mult: Option<f64>,
}

/// A site leg scaled by the job's RTT multiplier (None = unchanged, byte-identical).
pub fn leg(t: Time, m: Option<f64>) -> Time {
    match m {
        None => t,
        Some(m) => (t as f64 * m).round() as Time,
    }
}

/// What a job is (D175 Q4). Seq jobs start as `Real` and become `Follower` when they join a
/// leader; `Prefetch` / `PscPair` / `PscRebuild` are pushed by the router (PSC kinds may also
/// relabel a seq job's own render).
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub enum JobKind {
    #[default]
    Real,
    Follower,
    Prefetch,
    PscPair,
    PscRebuild,
}

impl JobKind {
    pub fn name(self) -> &'static str {
        match self {
            JobKind::Real => "real",
            JobKind::Follower => "follower",
            JobKind::Prefetch => "prefetch",
            JobKind::PscPair => "psc_pair",
            JobKind::PscRebuild => "psc_rebuild",
        }
    }
}

#[derive(Debug, Clone, Default)]
pub struct Job {
    /// Seq jobs: req_idx. Pushed jobs: the req_idx of the request that issued them.
    pub idx: u64,
    pub arrive: Time,
    /// Segment-cache hit: served at main, no site, no LB.
    pub hit: bool,
    /// Site index: set by the router at select time (None = hit, or never selected).
    pub site: Option<usize>,
    pub times: JobTimes,
    pub kind: JobKind,
    /// Follower only: the leader's job index.
    pub leader: Option<usize>,
}

impl Job {
    /// A seq request (kind Real, no site yet).
    pub fn real(idx: u64, arrive: Time) -> Self {
        Job {
            idx,
            arrive,
            ..Default::default()
        }
    }
}

/// A job the router pushes during the run (arrives at `at` >= now, then like any job).
#[derive(Debug, Clone)]
pub struct NewJob {
    /// The job index the router expects (= table length when drained; checked).
    pub index: usize,
    pub kind: JobKind,
    pub idx: u64,
    pub at: Time,
}

/// What a router decides at arrival (before any LB call).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Arrival {
    /// Go to the LB (select).
    Lookup,
    /// Segment-cache hit: served at main after this time.
    Hit(Time),
    /// Join the in-flight `leader`: done at the leader's Done + `send`.
    Follow { leader: usize, send: Time },
}

/// What a router decides for one request at select time.
/// (Short-lived, returned by value once per request: the typed decision is not boxed.)
#[allow(clippy::large_enum_variant)]
pub enum Select {
    /// Send to `site` with these (site-dependent) times; `decision` goes to the event log.
    Site {
        site: usize,
        times: JobTimes,
        decision: Option<crate::declog::Detail>,
    },
    /// No site free: hold the request at main (FIFO), retry after the next complete().
    Park,
}

/// Picks the site of a request and gets the LB feedback (trace: forced real site; sim: policy).
/// `j` = the job's index in the engine table (seq jobs: position in the seq).
pub trait Router {
    /// At arrival, before any LB call: hit (Slfu), follow a leader, or look up (LB).
    fn arrive(&mut self, _j: usize, _job: &Job, _now: Time) -> Arrival {
        Arrival::Lookup
    }
    fn select(&mut self, j: usize, job: &Job, now: Time) -> Select;
    /// The site starts the job: Some(asset time) replaces the drawn one (Alfu: decided by the
    /// site's asset cache at START time, one job at a time per site).
    fn on_start(&mut self, _j: usize, _job: &Job, _site: usize, _now: Time) -> Option<Time> {
        None
    }
    /// The request's body is fully at main: report it to the policy (real server: finish()).
    /// Returns the policy's decision record for the event log.
    fn complete(
        &mut self,
        j: usize,
        job: &Job,
        out: &Outcome,
        now: Time,
    ) -> Option<crate::declog::Detail>;
    /// A follower got its leader's segment (leader Done + send): the router may react.
    fn released(&mut self, _j: usize, _job: &Job, _now: Time) {}
    /// Jobs pushed since the last call, in push order.
    fn take_new_jobs(&mut self) -> Vec<NewJob> {
        Vec::new()
    }
    /// Timers set since the last call: (absolute time, job): the engine calls `timer` then
    /// (prefetch hold end).
    fn take_timers(&mut self) -> Vec<(Time, usize)> {
        Vec::new()
    }
    fn timer(&mut self, _j: usize, _job: &Job, _now: Time) {}
    /// Mechanism notes since the last call: (event name, job, detail) for the event log, at now.
    fn take_notes(&mut self) -> Vec<(&'static str, usize, serde_json::Value)> {
        Vec::new()
    }
}

/// Trace router: every job already carries its real site and measured times.
pub struct Forced;

impl Router for Forced {
    fn select(&mut self, _j: usize, job: &Job, _now: Time) -> Select {
        Select::Site {
            site: job.site.expect("trace job without a site"),
            times: job.times.clone(),
            decision: None,
        }
    }
    fn complete(
        &mut self,
        _j: usize,
        _job: &Job,
        _out: &Outcome,
        _now: Time,
    ) -> Option<crate::declog::Detail> {
        None
    }
}

/// Co-location terms of one site (how much OTHER working sites of its host slow it).
#[derive(Debug, Clone, Default, PartialEq)]
pub struct SiteColoc {
    /// Legacy count model (D169): slowdown per other working same-host site.
    pub beta: f64,
    /// D171: slowdown per unit of host-core share used by the other working containers.
    pub b_cpu: f64,
    /// D171: slowdown per other GPU-rendering container (per host GPU), when this site renders on the GPU too.
    pub b_gpu: f64,
    /// D171: heat strength (per unit of moving-average host busyness above the threshold).
    pub heat_g: f64,
}

/// Engine site description (from the sim setting).
#[derive(Debug, Clone)]
pub struct EngineSite {
    pub host: usize,
    pub coloc: SiteColoc,
    /// Container cores (D171 busyness weight).
    pub cores: f64,
    /// Renders (composition) on the host GPU.
    pub gpu_render: bool,
    pub leg_req: Time,
    pub leg_head: Time,
}

/// Engine host (physical machine, D171).
#[derive(Debug, Clone)]
pub struct EngineHost {
    pub cores: f64,
    pub gpus: f64,
    pub heat_window: Time,
    pub heat_threshold: f64,
}

impl Default for EngineHost {
    fn default() -> Self {
        EngineHost {
            cores: 1.0,
            gpus: 1.0,
            heat_window: 120 * 1000 * crate::des::MS,
            heat_threshold: 0.0,
        }
    }
}

/// What happened to one request (all absolute sim times, microseconds).
#[derive(Debug, Clone, Default)]
pub struct Outcome {
    /// Site chosen (request sent); select - arrive = main wait.
    pub select: Time,
    pub site_arrive: Time,
    pub start: Time,
    pub asset_done: Time,
    pub work_done: Time,
    pub site_free: Time,
    /// Response head back at main (site_free + head leg): the end of the real server's timing.
    pub head: Time,
    pub done: Time,
    /// Time-integral of (other same-host sites in work) over this job's work phase, in us.
    pub coloc_integral: f64,
    /// Heat factor applied to this job's work amount at work start (1 = none).
    pub heat: f64,
    pub finished: bool,
    /// Follower only: when its leader published (leader Done); 0 = not yet.
    pub publish: Time,
}

impl Outcome {
    /// LB feedback exactly as the real main server builds it (lib_server_main.rs
    /// parse_times_feedback): Dana's integer ms queue / asset / work, t_net = whole ms from send
    /// to head minus those three, at least 0.
    pub fn feedback(&self) -> rust_obm::mod_load_balancer::TimesFeedback {
        let ms = |t: Time| (t / crate::des::MS) as i64;
        let queue = ms(self.start.saturating_sub(self.site_arrive));
        let asset = ms(self.asset_done.saturating_sub(self.start));
        let work = ms(self.work_done.saturating_sub(self.asset_done));
        let elapsed = ms(self.head.saturating_sub(self.select));
        rust_obm::mod_load_balancer::TimesFeedback {
            t_net: (elapsed - (queue + asset + work)).max(0),
            t_queue: queue,
            t_work: work,
            t_asset: asset,
        }
    }

    /// Time-averaged number of other busy same-host sites during the work phase.
    pub fn k_eff(&self) -> f64 {
        let w = self.work_done.saturating_sub(self.asset_done);
        if w == 0 {
            0.0
        } else {
            self.coloc_integral / w as f64
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Event {
    Arrive(usize),
    CacheHit(usize),
    SiteArrive(usize),
    AssetDone(usize),
    WorkDone {
        job: usize,
        version: u32,
    },
    SiteFree(usize),
    Done(usize),
    /// A follower gets its leader's segment.
    Release(usize),
    /// A router timer of this job.
    Timer(usize),
}

impl Event {
    pub fn name(&self) -> &'static str {
        match self {
            Event::Arrive(_) => "arrive",
            Event::CacheHit(_) => "cache_hit",
            Event::SiteArrive(_) => "site_arrive",
            Event::AssetDone(_) => "asset_done",
            Event::WorkDone { .. } => "work_done",
            Event::SiteFree(_) => "site_free",
            Event::Done(_) => "done",
            Event::Release(_) => "release",
            Event::Timer(_) => "timer",
        }
    }
    pub fn job(&self) -> usize {
        match *self {
            Event::Arrive(j)
            | Event::CacheHit(j)
            | Event::SiteArrive(j)
            | Event::AssetDone(j)
            | Event::SiteFree(j)
            | Event::Done(j)
            | Event::Release(j)
            | Event::Timer(j) => j,
            Event::WorkDone { job, .. } => job,
        }
    }
}

/// One line of the mechanism trace (the event log writer turns these into JSON).
#[derive(Debug, Clone)]
pub struct Trace {
    pub t: Time,
    pub event: &'static str,
    pub job: usize,
    /// The job's req_idx (pushed jobs: the issuing request's).
    pub req: u64,
    pub kind: JobKind,
    pub site: Option<usize>,
    /// Site queue length after the event (site events only).
    pub queue_len: Option<usize>,
    /// Policy decision record (select / complete events of the sim).
    pub detail: Option<crate::declog::Detail>,
}

#[derive(Default)]
struct SiteState {
    busy: bool,
    queue: VecDeque<usize>,
}

/// Work-phase bookkeeping for co-location.
#[derive(Clone, Default)]
struct WorkState {
    remaining: f64,
    rate: f64,
    last: Time,
    version: u32,
    others: usize,
}

pub struct Engine {
    pub sites: Vec<EngineSite>,
    hosts: Vec<EngineHost>,
    /// Per host: working cores now, and its step history (time, level from then) over the heat window.
    level: Vec<f64>,
    hist: Vec<VecDeque<(Time, f64)>>,
    jobs: Vec<Job>,
    out: Vec<Outcome>,
    site_state: Vec<SiteState>,
    work: Vec<WorkState>,
    /// Jobs in their work phase, per host.
    in_work: Vec<Vec<usize>>,
    /// Requests held at main by the policy (FIFO).
    parked: VecDeque<usize>,
    /// Per job: its followers and their send times.
    followers: Vec<Vec<(usize, Time)>>,
    sim: Sim<Event>,
}

impl Engine {
    /// `hosts[h]` = host h of `sites[*].host` (missing hosts get EngineHost::default: legacy model only).
    pub fn new(sites: Vec<EngineSite>, mut hosts: Vec<EngineHost>, jobs: Vec<Job>) -> Self {
        let n_hosts = sites.iter().map(|s| s.host + 1).max().unwrap_or(0);
        hosts.resize(n_hosts.max(hosts.len()), EngineHost::default());
        let n = jobs.len();
        let mut sim = Sim::new();
        for (j, job) in jobs.iter().enumerate() {
            sim.schedule_at(job.arrive, Event::Arrive(j));
        }
        Engine {
            site_state: (0..sites.len()).map(|_| SiteState::default()).collect(),
            in_work: vec![vec![]; n_hosts],
            level: vec![0.0; hosts.len()],
            hist: vec![VecDeque::new(); hosts.len()],
            hosts,
            parked: VecDeque::new(),
            followers: vec![vec![]; n],
            sites,
            out: vec![Outcome::default(); n],
            work: vec![WorkState::default(); n],
            jobs,
            sim,
        }
    }

    /// Run until every event is handled or the clock would pass `cap`.
    /// `on_trace` sees every event (for the event log); it may ignore them.
    pub fn run<R: Router, F: FnMut(&Trace)>(
        mut self,
        router: &mut R,
        cap: Time,
        mut on_trace: F,
    ) -> (Vec<Job>, Vec<Outcome>) {
        while let Some(ev) = self.next_event(cap) {
            self.handle(ev, router, &mut on_trace);
            self.drain_router(router, &mut on_trace);
        }
        (self.jobs, self.out)
    }

    fn emit<F: FnMut(&Trace)>(
        &self,
        on_trace: &mut F,
        event: &'static str,
        j: usize,
        detail: Option<crate::declog::Detail>,
    ) {
        let site = self.jobs[j].site;
        on_trace(&Trace {
            t: self.sim.now(),
            event,
            job: j,
            req: self.jobs[j].idx,
            kind: self.jobs[j].kind,
            site,
            queue_len: site.map(|s| self.site_state[s].queue.len()),
            detail,
        });
    }

    /// Ask the router for job j's site; true = sent (leg scheduled), false = parked.
    fn try_send<R: Router, F: FnMut(&Trace)>(
        &mut self,
        j: usize,
        router: &mut R,
        on_trace: &mut F,
    ) -> bool {
        let now = self.sim.now();
        match router.select(j, &self.jobs[j], now) {
            Select::Park => false,
            Select::Site {
                site,
                times,
                decision,
            } => {
                self.jobs[j].site = Some(site);
                self.jobs[j].times = times;
                self.out[j].select = now;
                self.sim.schedule(
                    leg(self.sites[site].leg_req, self.jobs[j].times.rtt_mult)
                        + self.jobs[j].times.push,
                    Event::SiteArrive(j),
                );
                self.emit(on_trace, "select", j, decision);
                true
            }
        }
    }

    /// After every event: the router's pushed jobs, timers and notes.
    fn drain_router<R: Router, F: FnMut(&Trace)>(&mut self, router: &mut R, on_trace: &mut F) {
        self.take_new_jobs(router);
        for (at, j) in router.take_timers() {
            self.sim.schedule_at(at, Event::Timer(j));
        }
        for (event, j, detail) in router.take_notes() {
            self.emit(
                on_trace,
                event,
                j,
                Some(crate::declog::Detail::Json(detail)),
            );
        }
    }

    /// Append the router's pushed jobs (index checked) and schedule their arrival.
    fn take_new_jobs<R: Router>(&mut self, router: &mut R) {
        for nj in router.take_new_jobs() {
            let j = self.jobs.len();
            assert_eq!(
                nj.index, j,
                "router pushed job index {} but the table is at {j}",
                nj.index
            );
            assert!(
                nj.at >= self.sim.now(),
                "pushed job {j} arrives in the past"
            );
            self.jobs.push(Job {
                idx: nj.idx,
                arrive: nj.at,
                kind: nj.kind,
                ..Default::default()
            });
            self.out.push(Outcome::default());
            self.work.push(WorkState::default());
            self.followers.push(vec![]);
            self.sim.schedule_at(nj.at, Event::Arrive(j));
        }
    }

    fn next_event(&mut self, cap: Time) -> Option<Event> {
        let mut got = None;
        // Sim::run with a one-shot handler keeps the clock logic in des.rs.
        self.sim.run_one(cap, |_, ev| got = Some(ev));
        got
    }

    fn handle<R: Router, F: FnMut(&Trace)>(&mut self, ev: Event, router: &mut R, on_trace: &mut F) {
        let now = self.sim.now();
        let j = ev.job();
        if let Event::WorkDone { job, version } = ev
            && self.work[job].version != version
        {
            return; // stale: the rate changed after this was scheduled
        }
        if let Event::Timer(_) = ev {
            router.timer(j, &self.jobs[j], now);
            return;
        }
        let site = self.jobs[j].site;
        match ev {
            Event::Timer(_) => unreachable!("handled above"),
            Event::Arrive(_) => {
                self.emit(on_trace, "arrive", j, None);
                if !self.jobs[j].hit {
                    match router.arrive(j, &self.jobs[j], now) {
                        Arrival::Lookup => {}
                        Arrival::Hit(t) => {
                            self.jobs[j].hit = true;
                            self.jobs[j].times.hit = t;
                        }
                        Arrival::Follow { leader, send } => {
                            self.follow(j, leader, send, on_trace);
                            return;
                        }
                    }
                }
                if self.jobs[j].hit {
                    self.sim
                        .schedule(self.jobs[j].times.hit, Event::CacheHit(j));
                } else if !self.parked.is_empty() || !self.try_send(j, router, on_trace) {
                    // FIFO at main: nobody overtakes a parked request
                    self.parked.push_back(j);
                    self.emit(on_trace, "park", j, None);
                }
                return;
            }
            Event::CacheHit(_) => {
                self.out[j].done = now;
                self.out[j].finished = true;
            }
            Event::Release(_) => {
                self.out[j].done = now;
                self.out[j].finished = true;
                router.released(j, &self.jobs[j], now);
            }
            Event::SiteArrive(_) => {
                let s = site.expect("site job");
                self.out[j].site_arrive = now;
                if self.site_state[s].busy {
                    self.site_state[s].queue.push_back(j);
                } else {
                    self.start(j, s, router);
                }
            }
            Event::AssetDone(_) => {
                let s = site.expect("site job");
                self.out[j].asset_done = now;
                let h = self.sites[s].host;
                self.advance_host(h, now);
                let heat = 1.0
                    + self.sites[s].coloc.heat_g
                        * (self.busy_avg(h, now) - self.hosts[h].heat_threshold).max(0.0);
                self.out[j].heat = heat;
                self.in_work[h].push(j);
                self.set_level(h, now, self.sites[s].cores);
                self.work[j] = WorkState {
                    remaining: self.jobs[j].times.work as f64 * heat,
                    rate: 0.0, // forces a schedule in rerate
                    last: now,
                    version: self.work[j].version,
                    others: 0,
                };
                self.rerate_host(h, now);
            }
            Event::WorkDone { .. } => {
                let s = site.expect("site job");
                self.out[j].work_done = now;
                let h = self.sites[s].host;
                self.advance_host(h, now);
                self.in_work[h].retain(|&x| x != j);
                self.set_level(h, now, -self.sites[s].cores);
                self.rerate_host(h, now);
                self.sim.schedule(self.jobs[j].times.u, Event::SiteFree(j));
            }
            Event::SiteFree(_) => {
                let s = site.expect("site job");
                self.out[j].site_free = now;
                let st = &mut self.site_state[s];
                st.busy = false;
                if let Some(next) = st.queue.pop_front() {
                    self.start(next, s, router);
                }
                let head = leg(self.sites[s].leg_head, self.jobs[j].times.rtt_mult);
                self.out[j].head = now + head;
                self.sim
                    .schedule(head + self.jobs[j].times.body, Event::Done(j));
            }
            Event::Done(_) => {
                self.out[j].done = now;
                self.out[j].finished = true;
                if site.is_some() {
                    self.emit(on_trace, "done", j, None);
                    let d = router.complete(j, &self.jobs[j], &self.out[j], now);
                    self.emit(on_trace, "complete", j, d);
                    // publish: every follower gets the segment after its own send time
                    for (f, send) in std::mem::take(&mut self.followers[j]) {
                        self.out[f].publish = now;
                        self.sim.schedule(send, Event::Release(f));
                    }
                    while let Some(&p) = self.parked.front() {
                        if !self.try_send(p, router, on_trace) {
                            break;
                        }
                        self.parked.pop_front();
                    }
                    return;
                }
            }
        }
        self.emit(on_trace, ev.name(), j, None);
    }

    /// Job j joins leader l (D175 Q1): never reaches a site; released at l's Done + `send`.
    fn follow<F: FnMut(&Trace)>(&mut self, j: usize, l: usize, send: Time, on_trace: &mut F) {
        assert!(
            l < self.jobs.len() && l != j,
            "job {j} follows unknown job {l}"
        );
        assert!(
            self.jobs[l].kind != JobKind::Follower,
            "job {j} follows follower {l}"
        );
        self.jobs[j].kind = JobKind::Follower;
        self.jobs[j].leader = Some(l);
        if self.out[l].finished {
            // the router should not do this (the leader left its table), but stay exact
            self.out[j].publish = self.out[l].done;
            self.sim.schedule(send, Event::Release(j));
        } else {
            self.followers[l].push((j, send));
        }
        self.emit(
            on_trace,
            "follow",
            j,
            Some(crate::declog::Detail::Json(
                serde_json::json!({ "leader": l }),
            )),
        );
    }

    fn start<R: Router>(&mut self, j: usize, s: usize, router: &mut R) {
        let now = self.sim.now();
        if let Some(a) = router.on_start(j, &self.jobs[j], s, now) {
            self.jobs[j].times.asset = a;
        }
        self.site_state[s].busy = true;
        self.out[j].start = now;
        self.sim
            .schedule(self.jobs[j].times.asset, Event::AssetDone(j));
    }

    /// Bring every work-phase job of host h up to `now` (drain at its current rate).
    fn advance_host(&mut self, h: usize, now: Time) {
        for &j in &self.in_work[h] {
            let w = &mut self.work[j];
            let dt = (now - w.last) as f64;
            w.remaining = (w.remaining - dt * w.rate).max(0.0);
            self.out[j].coloc_integral += dt * w.others as f64;
            w.last = now;
        }
    }

    /// Change host h's working cores by `delta` at `now` (heat history).
    fn set_level(&mut self, h: usize, now: Time, delta: f64) {
        self.level[h] = (self.level[h] + delta).max(0.0);
        let hist = &mut self.hist[h];
        if hist.back().is_some_and(|&(t, _)| t == now) {
            hist.pop_back();
        }
        hist.push_back((now, self.level[h]));
        let lo = now.saturating_sub(self.hosts[h].heat_window);
        while hist.len() > 1 && hist[1].0 <= lo {
            hist.pop_front();
        }
    }

    /// Moving average of host h's working cores over [now - window, now] / host cores.
    fn busy_avg(&self, h: usize, now: Time) -> f64 {
        let host = &self.hosts[h];
        if host.heat_window == 0 {
            return 0.0;
        }
        let lo = now.saturating_sub(host.heat_window);
        let hist = &self.hist[h];
        let mut area = 0.0;
        for (k, &(t, lv)) in hist.iter().enumerate() {
            let end = hist.get(k + 1).map_or(now, |n| n.0);
            let a = t.max(lo);
            if end > a {
                area += (end - a) as f64 * lv;
            }
        }
        area / host.heat_window as f64 / host.cores
    }

    /// Slowdown weight of a working site `s` on a job of site `i` (same host).
    fn pair_load(&self, i: usize, s: usize) -> f64 {
        let (si, ss) = (&self.sites[i], &self.sites[s]);
        let host = &self.hosts[si.host];
        let gpu = if si.gpu_render && ss.gpu_render {
            1.0
        } else {
            0.0
        };
        si.coloc.beta + si.coloc.b_cpu * ss.cores / host.cores + si.coloc.b_gpu * gpu / host.gpus
    }

    /// New rate for every work-phase job of host h; reschedule work_done where it changed.
    fn rerate_host(&mut self, h: usize, now: Time) {
        let n = self.in_work[h].len();
        let others = n.saturating_sub(1);
        let busy: Vec<usize> = self.in_work[h]
            .iter()
            .map(|&j| self.jobs[j].site.expect("a work-phase job has a site"))
            .collect();
        for (a, &j) in self.in_work[h].iter().enumerate() {
            let site = busy[a];
            let load: f64 = busy
                .iter()
                .enumerate()
                .filter(|&(b, _)| b != a)
                .map(|(_, &s)| self.pair_load(site, s))
                .sum();
            let rate = 1.0 / (1.0 + load);
            let w = &mut self.work[j];
            w.others = others;
            if w.rate == rate {
                continue; // same rate: the scheduled work_done is still right
            }
            w.rate = rate;
            w.version += 1;
            let left = (w.remaining / rate).round() as Time;
            self.sim.schedule_at(
                now + left,
                Event::WorkDone {
                    job: j,
                    version: w.version,
                },
            );
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::des::MS;

    fn job(idx: u64, arrive_ms: u64, site: usize, work_ms: u64) -> Job {
        Job {
            idx,
            arrive: arrive_ms * MS,
            site: Some(site),
            times: JobTimes {
                work: work_ms * MS,
                ..Default::default()
            },
            ..Default::default()
        }
    }

    fn site(cores: f64, gpu_render: bool, coloc: SiteColoc) -> EngineSite {
        EngineSite {
            host: 0,
            coloc,
            cores,
            gpu_render,
            leg_req: 0,
            leg_head: 0,
        }
    }

    fn work_done_ms(sites: Vec<EngineSite>, host: EngineHost, jobs: Vec<Job>) -> Vec<f64> {
        let (_, out) = Engine::new(sites, vec![host], jobs).run(&mut Forced, Time::MAX, |_| {});
        out.iter().map(|o| o.work_done as f64 / MS as f64).collect()
    }

    fn host32() -> EngineHost {
        EngineHost {
            cores: 32.0,
            ..Default::default()
        }
    }

    #[test]
    fn core_weighted_load() {
        // A (4 cores) is slowed by B (8 cores): 3.2 x 8 / 32 = 0.8; B by A: 1.6 x 4 / 32 = 0.2.
        // B done at 1200 ms; A did 1200 / 1.8 = 666.67 ms by then, the rest alone -> 1533.33 ms.
        let a = site(
            4.0,
            false,
            SiteColoc {
                b_cpu: 3.2,
                ..Default::default()
            },
        );
        let b = site(
            8.0,
            false,
            SiteColoc {
                b_cpu: 1.6,
                ..Default::default()
            },
        );
        let d = work_done_ms(
            vec![a, b],
            host32(),
            vec![job(0, 0, 0, 1000), job(1, 0, 1, 1000)],
        );
        assert!((d[0] - 1533.333).abs() < 0.01, "{d:?}");
        assert!((d[1] - 1200.0).abs() < 0.01, "{d:?}");
    }

    #[test]
    fn gpu_share_only_between_gpu_renderers() {
        let c = SiteColoc {
            b_gpu: 0.5,
            ..Default::default()
        };
        let d = work_done_ms(
            vec![
                site(4.0, true, c.clone()),
                site(4.0, true, c.clone()),
                site(2.0, false, c),
            ],
            host32(),
            vec![job(0, 0, 0, 1000), job(1, 0, 1, 1000), job(2, 0, 2, 1000)],
        );
        // the two GPU renderers slow each other by 0.5; the cpu-render site is not slowed and does not slow them
        assert!(
            (d[0] - 1500.0).abs() < 0.01 && (d[1] - 1500.0).abs() < 0.01,
            "{d:?}"
        );
        assert!((d[2] - 1000.0).abs() < 0.01, "{d:?}");
    }

    #[test]
    fn heat_from_moving_average_at_work_start() {
        // 1 s window, threshold 0, g 1, site 16 of 32 cores: job 0 starts idle (x1, done 1000 ms);
        // job 1 starts at 1000 ms after 1 s at 16 / 32 busy -> x1.5 -> done at 2500 ms.
        let host = EngineHost {
            cores: 32.0,
            heat_window: 1000 * MS,
            heat_threshold: 0.0,
            ..Default::default()
        };
        let a = site(
            16.0,
            false,
            SiteColoc {
                heat_g: 1.0,
                ..Default::default()
            },
        );
        let d = work_done_ms(
            vec![a],
            host,
            vec![job(0, 0, 0, 1000), job(1, 1000, 0, 1000)],
        );
        assert!(
            (d[0] - 1000.0).abs() < 0.01 && (d[1] - 2500.0).abs() < 0.01,
            "{d:?}"
        );
    }

    #[test]
    fn legacy_count_model_unchanged() {
        let c = SiteColoc {
            beta: 0.5,
            ..Default::default()
        };
        let d = work_done_ms(
            vec![site(1.0, false, c.clone()), site(1.0, false, c)],
            EngineHost::default(),
            vec![job(0, 0, 0, 1000), job(1, 0, 1, 1000)],
        );
        assert!(
            (d[0] - 1500.0).abs() < 0.01 && (d[1] - 1500.0).abs() < 0.01,
            "{d:?}"
        );
    }

    /// Scripted router for the dynamic-job tests: fixed site per job, optional follows, pushes at
    /// a given job's arrival, and a 1-slot "throttle" (Park while a job is out) when `throttle`.
    #[derive(Default)]
    struct Script {
        site_of: std::collections::HashMap<usize, usize>,
        work_ms: u64,
        follow: std::collections::HashMap<usize, (usize, u64)>,
        push_at_arrive: std::collections::HashMap<usize, (usize, JobKind)>,
        new: Vec<NewJob>,
        throttle: bool,
        out_now: usize,
        completed: Vec<usize>,
        released: Vec<usize>,
        bad_index: bool,
    }

    impl Router for Script {
        fn arrive(&mut self, j: usize, job: &Job, now: Time) -> Arrival {
            if let Some(&(index, kind)) = self.push_at_arrive.get(&j) {
                self.new.push(NewJob {
                    index: if self.bad_index { index + 1 } else { index },
                    kind,
                    idx: job.idx,
                    at: now,
                });
            }
            match self.follow.get(&j) {
                Some(&(leader, send_ms)) => Arrival::Follow {
                    leader,
                    send: send_ms * MS,
                },
                None => Arrival::Lookup,
            }
        }
        fn select(&mut self, j: usize, _job: &Job, _now: Time) -> Select {
            if self.throttle && self.out_now > 0 {
                return Select::Park;
            }
            self.out_now += 1;
            Select::Site {
                site: self.site_of.get(&j).copied().unwrap_or(0),
                times: JobTimes {
                    work: self.work_ms * MS,
                    ..Default::default()
                },
                decision: None,
            }
        }
        fn complete(
            &mut self,
            j: usize,
            _job: &Job,
            _o: &Outcome,
            _now: Time,
        ) -> Option<crate::declog::Detail> {
            self.out_now -= 1;
            self.completed.push(j);
            None
        }
        fn released(&mut self, j: usize, _job: &Job, _now: Time) {
            self.released.push(j);
        }
        fn take_new_jobs(&mut self) -> Vec<NewJob> {
            std::mem::take(&mut self.new)
        }
    }

    fn seq_job(idx: u64, arrive_ms: u64) -> Job {
        Job::real(idx, arrive_ms * MS)
    }

    fn ms(t: Time) -> f64 {
        t as f64 / MS as f64
    }

    #[test]
    fn follower_is_released_at_leader_done_plus_send() {
        // job 0: site 0, work 1000 -> done 1000; job 1 arrives at 200 and follows 0 (send 4 ms)
        let mut r = Script {
            work_ms: 1000,
            follow: [(1, (0, 4))].into(),
            ..Default::default()
        };
        let sites = vec![site(1.0, false, SiteColoc::default())];
        let (jobs, out) = Engine::new(sites, vec![host32()], vec![seq_job(0, 0), seq_job(1, 200)])
            .run(&mut r, Time::MAX, |_| {});
        assert_eq!(jobs[1].kind, JobKind::Follower);
        assert_eq!(jobs[1].leader, Some(0));
        assert_eq!(jobs[1].site, None);
        assert_eq!(
            (ms(out[0].done), ms(out[1].publish), ms(out[1].done)),
            (1000.0, 1000.0, 1004.0)
        );
        assert_eq!(
            (r.completed.clone(), r.released.clone()),
            (vec![0], vec![1])
        );
    }

    #[test]
    fn pushed_job_co_locates_like_a_real_job_and_leads_followers() {
        // job 0 arrives at 0 and pushes job 2 (prefetch) to site 1 on the same host (beta 0.5 each):
        // both work 1000 together -> 1500. Job 1 (at 100) follows the pushed job: done 1500 + 4.
        let c = SiteColoc {
            beta: 0.5,
            ..Default::default()
        };
        let mut r = Script {
            work_ms: 1000,
            site_of: [(2, 1)].into(),
            push_at_arrive: [(0, (2, JobKind::Prefetch))].into(),
            follow: [(1, (2, 4))].into(),
            ..Default::default()
        };
        let sites = vec![site(1.0, false, c.clone()), site(1.0, false, c)];
        let (jobs, out) = Engine::new(
            sites,
            vec![EngineHost::default()],
            vec![seq_job(0, 0), seq_job(1, 100)],
        )
        .run(&mut r, Time::MAX, |_| {});
        assert_eq!(jobs.len(), 3);
        assert_eq!(
            (jobs[2].kind, jobs[2].idx, jobs[2].site),
            (JobKind::Prefetch, 0, Some(1))
        );
        assert!(
            (ms(out[0].work_done) - 1500.0).abs() < 0.01
                && (ms(out[2].work_done) - 1500.0).abs() < 0.01
        );
        assert!(
            (ms(out[1].done) - 1504.0).abs() < 0.01,
            "{}",
            ms(out[1].done)
        );
    }

    #[test]
    fn pushed_job_parks_in_the_main_fifo() {
        // 1-slot throttle: job 0 out (work 1000); pushed job 1 parks, is sent at 1000, done 2000
        let mut r = Script {
            work_ms: 1000,
            throttle: true,
            push_at_arrive: [(0, (1, JobKind::Prefetch))].into(),
            ..Default::default()
        };
        let sites = vec![site(1.0, false, SiteColoc::default())];
        let mut parks = 0;
        let (_, out) =
            Engine::new(sites, vec![host32()], vec![seq_job(0, 0)]).run(&mut r, Time::MAX, |t| {
                parks += (t.event == "park" && t.kind == JobKind::Prefetch) as u32
            });
        assert_eq!(parks, 1);
        assert_eq!((ms(out[1].select), ms(out[1].done)), (1000.0, 2000.0));
    }

    #[test]
    #[should_panic(expected = "router pushed job index")]
    fn pushed_index_must_match_the_table() {
        let mut r = Script {
            work_ms: 10,
            push_at_arrive: [(0, (1, JobKind::Prefetch))].into(),
            bad_index: true,
            ..Default::default()
        };
        let sites = vec![site(1.0, false, SiteColoc::default())];
        Engine::new(sites, vec![host32()], vec![seq_job(0, 0)]).run(&mut r, Time::MAX, |_| {});
    }
}
