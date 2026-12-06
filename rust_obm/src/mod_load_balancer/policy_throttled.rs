use super::base_balancer::*;
use super::decision::{CompleteDecision, CompleteDetail, SelectDecision, SelectDetail};
use async_channel::{Receiver, Sender};
use std::collections::VecDeque;
use std::future::Future;
use std::sync::{Mutex, MutexGuard};

/// Pure synchronous token-pool core for Throttled (no async runtime, no channels, no Mutex).
///
/// Each site starts with `limit` tokens interleaved (`0..n, 0..n, ...`), and a returned token
/// goes to the back of the queue so ties rotate over the sites. Every operation is O(1).
/// `rust_sim` can park requests on `None` and retry the FIFO head after `release`; `Throttled<LIMIT>`
/// wraps this core with a Mutex + async waiter queue for `rust_server::select_wait`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ThrottledCore {
    limit: usize,
    free: VecDeque<usize>,
}

impl ThrottledCore {
    pub fn new(num_sites: usize, limit: usize) -> Self {
        assert!(limit > 0, "throttled: limit must be at least 1");
        Self {
            limit,
            free: (0..limit).flat_map(|_| 0..num_sites).collect(),
        }
    }

    /// Take the next free site slot, or `None` if every site is at its limit.
    pub fn try_select(&mut self) -> Option<usize> {
        self.free.pop_front()
    }

    /// Return a site slot to the back of the free queue.
    pub fn release(&mut self, worker_idx: usize) {
        self.free.push_back(worker_idx);
    }

    /// Number of currently free slots across all sites.
    pub fn free_slots(&self) -> usize {
        self.free.len()
    }

    /// Per-site concurrency limit.
    pub fn limit(&self) -> usize {
        self.limit
    }

    /// Snapshot of the free token queue (front = next to hand out).
    pub fn free_queue(&self) -> &VecDeque<usize> {
        &self.free
    }
}

// Throttled (limit LIMIT): a site runs at most LIMIT requests; the others wait here, at the main
// server, in arrival order. A freed slot goes straight to the oldest waiter, so a newcomer can
// never take it first. Free slots are managed by `ThrottledCore`; `select_wait` is a thin async
// wrapper over it. Every operation is O(1).
pub struct Throttled<const LIMIT: usize> {
    state: Mutex<State>,
}

struct State {
    core: ThrottledCore,
    waiters: VecDeque<Sender<usize>>, // one single-use channel per waiting request, oldest first
}

impl<const LIMIT: usize> Throttled<LIMIT> {
    const fn policy_name() -> &'static str {
        match LIMIT {
            1 => "throttled",
            2 => "throttled2",
            _ => "throttled",
        }
    }

    fn lock(&self) -> MutexGuard<'_, State> {
        // A panic while holding the lock leaves free / waiters consistent, so keep using them
        self.state
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
    }

    /// Synchronous non-blocking slot acquisition over `ThrottledCore`.
    /// Returns `None` if all slots are busy (or an async waiter is already queued).
    pub fn try_select(&self) -> Option<usize> {
        let mut state = self.lock();
        if state.waiters.is_empty() {
            state.core.try_select()
        } else {
            None
        }
    }

    /// Synchronous slot release: hands the slot to the oldest live async waiter if any,
    /// otherwise returns it to `ThrottledCore`.
    pub fn release(&self, worker_idx: usize) {
        let mut state = self.lock();
        // hand the slot to the oldest waiter still there; a closed channel = that request
        // was dropped while waiting, try the next one
        // (not covered: a request dropped after the hand-off but before it read the index)
        while let Some(tx) = state.waiters.pop_front() {
            if tx.try_send(worker_idx).is_ok() {
                return;
            }
        }
        state.core.release(worker_idx);
    }

    /// Snapshot of currently free slots in the core.
    pub fn free_slots(&self) -> usize {
        self.lock().core.free_slots()
    }

    /// Snapshot of the free token queue (front = next to hand out).
    pub fn free_queue(&self) -> Vec<usize> {
        self.lock().core.free_queue().iter().copied().collect()
    }

    // A free slot now (only if nobody is waiting, or it would jump the queue), else a place
    // at the back of the queue. Decided at call time, so the order is the order of the calls
    fn take_or_wait(&self) -> Result<usize, Receiver<usize>> {
        let mut state = self.lock();
        if state.waiters.is_empty()
            && let Some(idx) = state.core.try_select()
        {
            return Ok(idx);
        }
        let (tx, rx) = async_channel::bounded(1);
        state.waiters.push_back(tx);
        Err(rx)
    }

    pub(super) fn prepare_wait(&self, key: Option<&str>) -> ThrottledWait {
        ThrottledWait {
            slot: self.take_or_wait(),
            path: key.map(str::to_string),
            policy: Self::policy_name(),
        }
    }

    fn outcome(worker_idx: usize, path: Option<String>) -> SelectOutcome<()> {
        SelectOutcome {
            worker_idx,
            ticket: (),
            decision: SelectDecision {
                worker_idx,
                path,
                detail: SelectDetail::Simple {
                    policy: Self::policy_name(),
                },
            },
        }
    }
}

impl<const LIMIT: usize> LoadBalancerPolicy for Throttled<LIMIT> {
    type Ticket = ();
    fn new(offloads: &[OffloadSite]) -> Self {
        const { assert!(LIMIT > 0, "throttled: LIMIT must be at least 1") };
        Self {
            state: Mutex::new(State {
                core: ThrottledCore::new(offloads.len(), LIMIT),
                waiters: VecDeque::new(),
            }),
        }
    }
    // sync path (tests, LoadBalancer::select) can't wait: only valid while a slot is free
    fn select(&self, key: Option<&str>, workers: &[OffloadSite]) -> SelectOutcome<()> {
        <Self as LoadBalancerPolicy>::try_select(self, key, workers)
            .expect("throttled: no free site, use select_wait")
    }
    fn try_select(&self, key: Option<&str>, _workers: &[OffloadSite]) -> Option<SelectOutcome<()>> {
        Throttled::try_select(self).map(|idx| Self::outcome(idx, key.map(str::to_string)))
    }
    fn select_wait(
        &self,
        key: Option<&str>,
        _workers: &[OffloadSite],
    ) -> impl Future<Output = SelectOutcome<()>> + Send {
        self.prepare_wait(key).wait()
    }
    fn complete(
        &self,
        worker_idx: usize,
        _ticket: (),
        _feedback: Option<&TimesFeedback>,
    ) -> CompleteDecision {
        self.release(worker_idx);
        CompleteDecision {
            worker_idx,
            detail: CompleteDetail::Simple {
                policy: Self::policy_name(),
            },
        }
    }
}
pub(super) struct ThrottledWait {
    slot: Result<usize, Receiver<usize>>,
    path: Option<String>,
    policy: &'static str,
}

impl ThrottledWait {
    pub(super) async fn wait(self) -> SelectOutcome<()> {
        let worker_idx = match self.slot {
            Ok(idx) => idx,
            // the sender is only dropped after it has sent (complete) or with the policy
            Err(rx) => rx.recv().await.expect("throttled: policy dropped"),
        };
        SelectOutcome {
            worker_idx,
            ticket: (),
            decision: SelectDecision {
                worker_idx,
                path: self.path,
                detail: SelectDetail::Simple {
                    policy: self.policy,
                },
            },
        }
    }
}

pub type ThrottledLB = LoadBalancer<Throttled<1>>;
pub type Throttled2LB = LoadBalancer<Throttled<2>>;

#[cfg(test)]
mod tests {
    use super::*;
    use config::{Config, Decode, Encode, Render};

    fn sites(n: usize) -> Vec<OffloadSite> {
        let cfg = Config::new(Decode::Gpu, Render::Gpu, Encode::Cpu);
        (0..n)
            .map(|i| OffloadSite::new(format!("site{i}:7010"), format!("s{i}"), cfg))
            .collect()
    }

    #[test]
    fn test_throttled_core_try_select_and_release() {
        let mut core = ThrottledCore::new(3, 2);
        assert_eq!(core.limit(), 2);
        assert_eq!(core.free_slots(), 6);
        let picks: Vec<_> = (0..6).map(|_| core.try_select().unwrap()).collect();
        assert_eq!(picks, [0, 1, 2, 0, 1, 2]);
        assert_eq!(core.try_select(), None);
        assert_eq!(core.free_slots(), 0);

        core.release(2);
        core.release(0);
        assert_eq!(core.free_slots(), 2);
        assert_eq!(core.try_select(), Some(2));
        assert_eq!(core.try_select(), Some(0));
        assert_eq!(core.try_select(), None);
    }

    #[test]
    fn test_throttled_free_sites_rotate() {
        let s = sites(3);
        let p = Throttled::<1>::new(&s);
        assert_eq!(p.select(None, &s).worker_idx, 0);
        assert_eq!(p.select(None, &s).worker_idx, 1);
        p.complete(0, (), None); // back of the free queue, behind site 2
        assert_eq!(p.select(None, &s).worker_idx, 2);
        assert_eq!(p.select(None, &s).worker_idx, 0);
    }

    #[test]
    fn test_throttled2_two_per_site_interleaved() {
        let s = sites(2);
        let p = Throttled::<2>::new(&s);
        let picks: Vec<usize> = (0..4).map(|_| p.select(None, &s).worker_idx).collect();
        assert_eq!(picks, [0, 1, 0, 1]);
    }

    #[test]
    fn test_throttled2_try_select_and_release() {
        let s = sites(2);
        let p = Throttled::<2>::new(&s);
        let picks: Vec<usize> = (0..4)
            .map(|_| {
                <Throttled<2> as LoadBalancerPolicy>::try_select(&p, None, &s)
                    .unwrap()
                    .worker_idx
            })
            .collect();
        assert_eq!(picks, [0, 1, 0, 1]);
        assert!(<Throttled<2> as LoadBalancerPolicy>::try_select(&p, None, &s).is_none());
        p.release(1);
        assert_eq!(p.try_select(), Some(1));
        assert_eq!(p.try_select(), None);
    }

    #[test]
    #[should_panic(expected = "no free site")]
    fn test_throttled2_sync_select_panics_after_limit() {
        let s = sites(1);
        let p = Throttled::<2>::new(&s);
        p.select(None, &s);
        p.select(None, &s);
        p.select(None, &s);
    }

    #[test]
    fn test_throttled2_waiters_in_arrival_order() {
        let s = sites(2);
        let p = Throttled::<2>::new(&s);
        smol::block_on(async {
            for _ in 0..4 {
                p.select_wait(None, &s).await;
            }
            // all 4 slots busy: three requests wait, in this order
            let w1 = p.select_wait(None, &s);
            let w2 = p.select_wait(None, &s);
            let w3 = p.select_wait(None, &s);
            p.complete(1, (), None);
            p.complete(1, (), None);
            p.complete(0, (), None);
            assert_eq!(w1.await.worker_idx, 1);
            assert_eq!(w2.await.worker_idx, 1);
            assert_eq!(w3.await.worker_idx, 0);
            // nothing was marked free: a fifth request has to wait for the next complete
            let w4 = p.select_wait(None, &s);
            p.complete(0, (), None);
            assert_eq!(w4.await.worker_idx, 0);
        });
    }

    #[test]
    #[should_panic(expected = "no free site")]
    fn test_throttled_sync_select_panics_when_full() {
        let s = sites(1);
        let p = Throttled::<1>::new(&s);
        p.select(None, &s);
        p.select(None, &s);
    }

    #[test]
    fn test_throttled_waiters_get_sites_in_arrival_order() {
        let s = sites(2);
        let p = Throttled::<1>::new(&s);
        smol::block_on(async {
            let a = p.select_wait(None, &s).await.worker_idx;
            let b = p.select_wait(None, &s).await.worker_idx;
            assert_eq!((a, b), (0, 1));
            // both busy: three requests wait, in this order
            let w1 = p.select_wait(None, &s);
            let w2 = p.select_wait(None, &s);
            let w3 = p.select_wait(None, &s);
            p.complete(1, (), None);
            p.complete(0, (), None);
            p.complete(1, (), None);
            // oldest waiter got the first site freed
            assert_eq!(w1.await.worker_idx, 1);
            assert_eq!(w2.await.worker_idx, 0);
            assert_eq!(w3.await.worker_idx, 1);
        });
    }

    #[test]
    fn test_throttled_newcomer_does_not_jump_queue() {
        let s = sites(1);
        let p = Throttled::<1>::new(&s);
        smol::block_on(async {
            p.select_wait(None, &s).await;
            let waiting = p.select_wait(None, &s);
            p.complete(0, (), None); // handed to `waiting`, not marked free
            let newcomer = p.select_wait(None, &s);
            assert_eq!(waiting.await.worker_idx, 0);
            p.complete(0, (), None);
            assert_eq!(newcomer.await.worker_idx, 0);
        });
    }

    #[test]
    fn test_throttled_skips_dropped_waiter() {
        let s = sites(1);
        let p = Throttled::<1>::new(&s);
        smol::block_on(async {
            p.select_wait(None, &s).await;
            drop(p.select_wait(None, &s)); // gave up while waiting
            let next = p.select_wait(None, &s);
            p.complete(0, (), None);
            assert_eq!(next.await.worker_idx, 0);
        });
    }

    #[test]
    fn test_throttled_guard_drop_frees_site() {
        let lb = ThrottledLB::new(sites(1));
        smol::block_on(async {
            {
                let g = lb.select_wait(None).await;
                assert_eq!(g.name, "s0");
            } // dropped without finish -> complete
            assert_eq!(lb.select_wait(None).await.name, "s0");
        });
    }
}
