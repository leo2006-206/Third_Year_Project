//! OBM request engine on the DES core (timing_model.md sec 1, 7; D158 Q10-Q11).
//!
//! One site request:
//!   arrive at main --leg_req--> site_arrive -> FIFO site queue -> start -> asset -> work -> U
//!   -> site_free (next job may start) --leg_head--> head at main --body--> done.
//! Site busy = asset + work + U (ONE worker per site); legs and body do not block the site.
//! Co-location: work is an AMOUNT drained at rate 1 / (1 + beta x n), n = other sites of the same
//! host in their work phase, recomputed at every work start / end on the host; a rate change
//! reschedules work_done with a new version, stale work_done events are skipped.
//! A segment-cache hit is served at main after its own time, no site, no LB.
//! Site choice (ticket 04): at arrival the engine asks a [`Router`] (trace: the real site;
//! sim: the real rust_obm policy). `Park` = the policy holds the request at main (throttled);
//! parked requests wait FIFO and the head is retried after every complete(). complete() is
//! called after the whole body (lib_segment.rs: finish after the body is read), with the
//! feedback the real server parses from the head (send -> head ms minus queue + asset + work).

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
}

#[derive(Debug, Clone)]
pub struct Job {
    pub idx: u64,
    pub arrive: Time,
    /// Segment-cache hit: served at main, no site, no LB.
    pub hit: bool,
    /// Site index: set by the router at select time (None = hit, or never selected).
    pub site: Option<usize>,
    pub times: JobTimes,
}

/// What a router decides for one request at select time.
pub enum Select {
    /// Send to `site` with these (site-dependent) times; `decision` goes to the event log.
    Site {
        site: usize,
        times: JobTimes,
        decision: Option<serde_json::Value>,
    },
    /// No site free: hold the request at main (FIFO), retry after the next complete().
    Park,
}

/// Picks the site of a request and gets the LB feedback (trace: forced real site; sim: policy).
pub trait Router {
    /// At arrival, before any LB call: Some(time at main) = segment-cache hit (Slfu).
    fn arrive(&mut self, _job: &Job, _now: Time) -> Option<Time> {
        None
    }
    fn select(&mut self, job: &Job, now: Time) -> Select;
    /// The site starts the job: Some(asset time) replaces the drawn one (Alfu: decided by the
    /// site's asset cache at START time, one job at a time per site).
    fn on_start(&mut self, _job: &Job, _site: usize, _now: Time) -> Option<Time> {
        None
    }
    /// The request's body is fully at main: report it to the policy (real server: finish()).
    /// Returns the policy's decision record for the event log.
    fn complete(&mut self, job: &Job, out: &Outcome, now: Time) -> Option<serde_json::Value>;
}

/// Trace router: every job already carries its real site and measured times.
pub struct Forced;

impl Router for Forced {
    fn select(&mut self, job: &Job, _now: Time) -> Select {
        Select::Site {
            site: job.site.expect("trace job without a site"),
            times: job.times.clone(),
            decision: None,
        }
    }
    fn complete(&mut self, _job: &Job, _out: &Outcome, _now: Time) -> Option<serde_json::Value> {
        None
    }
}

/// Engine site description (from the sim setting).
#[derive(Debug, Clone)]
pub struct EngineSite {
    pub host: usize,
    pub leg_req: Time,
    pub leg_head: Time,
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
    pub finished: bool,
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
    WorkDone { job: usize, version: u32 },
    SiteFree(usize),
    Done(usize),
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
        }
    }
    pub fn job(&self) -> usize {
        match *self {
            Event::Arrive(j)
            | Event::CacheHit(j)
            | Event::SiteArrive(j)
            | Event::AssetDone(j)
            | Event::SiteFree(j)
            | Event::Done(j) => j,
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
    pub site: Option<usize>,
    /// Site queue length after the event (site events only).
    pub queue_len: Option<usize>,
    /// Policy decision record (select / complete events of the sim).
    pub detail: Option<serde_json::Value>,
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
    pub beta: f64,
    jobs: Vec<Job>,
    out: Vec<Outcome>,
    site_state: Vec<SiteState>,
    work: Vec<WorkState>,
    /// Jobs in their work phase, per host.
    in_work: Vec<Vec<usize>>,
    /// Requests held at main by the policy (FIFO).
    parked: VecDeque<usize>,
    sim: Sim<Event>,
}

impl Engine {
    pub fn new(sites: Vec<EngineSite>, beta: f64, jobs: Vec<Job>) -> Self {
        let n_hosts = sites.iter().map(|s| s.host + 1).max().unwrap_or(0);
        let n = jobs.len();
        let mut sim = Sim::new();
        for (j, job) in jobs.iter().enumerate() {
            sim.schedule_at(job.arrive, Event::Arrive(j));
        }
        Engine {
            site_state: (0..sites.len()).map(|_| SiteState::default()).collect(),
            in_work: vec![vec![]; n_hosts],
            parked: VecDeque::new(),
            sites,
            beta,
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
        }
        (self.jobs, self.out)
    }

    fn emit<F: FnMut(&Trace)>(
        &self,
        on_trace: &mut F,
        event: &'static str,
        j: usize,
        detail: Option<serde_json::Value>,
    ) {
        let site = self.jobs[j].site;
        on_trace(&Trace {
            t: self.sim.now(),
            event,
            job: j,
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
        match router.select(&self.jobs[j], now) {
            Select::Park => false,
            Select::Site {
                site,
                times,
                decision,
            } => {
                self.jobs[j].site = Some(site);
                self.jobs[j].times = times;
                self.out[j].select = now;
                self.sim
                    .schedule(self.sites[site].leg_req, Event::SiteArrive(j));
                self.emit(on_trace, "select", j, decision);
                true
            }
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
        let site = self.jobs[j].site;
        match ev {
            Event::Arrive(_) => {
                self.emit(on_trace, "arrive", j, None);
                if !self.jobs[j].hit
                    && let Some(t) = router.arrive(&self.jobs[j], now)
                {
                    self.jobs[j].hit = true;
                    self.jobs[j].times.hit = t;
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
                self.in_work[h].push(j);
                self.work[j] = WorkState {
                    remaining: self.jobs[j].times.work as f64,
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
                let head = self.sites[s].leg_head;
                self.out[j].head = now + head;
                self.sim
                    .schedule(head + self.jobs[j].times.body, Event::Done(j));
            }
            Event::Done(_) => {
                self.out[j].done = now;
                self.out[j].finished = true;
                if site.is_some() {
                    self.emit(on_trace, "done", j, None);
                    let d = router.complete(&self.jobs[j], &self.out[j], now);
                    self.emit(on_trace, "complete", j, d);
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

    fn start<R: Router>(&mut self, j: usize, s: usize, router: &mut R) {
        let now = self.sim.now();
        if let Some(a) = router.on_start(&self.jobs[j], s, now) {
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

    /// New rate for every work-phase job of host h; reschedule work_done where it changed.
    fn rerate_host(&mut self, h: usize, now: Time) {
        let n = self.in_work[h].len();
        let others = n.saturating_sub(1);
        let rate = 1.0 / (1.0 + self.beta * others as f64);
        for &j in &self.in_work[h] {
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
