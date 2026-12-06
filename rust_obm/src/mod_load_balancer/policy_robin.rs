use std::sync::atomic::{AtomicUsize, Ordering};

use super::base_balancer::*;
use super::decision::{CompleteDecision, CompleteDetail, SelectDecision, SelectDetail};

pub struct RoundRobin {
    counter: AtomicUsize,
}

impl LoadBalancerPolicy for RoundRobin {
    type Ticket = ();
    fn new(_offloads: &[OffloadSite]) -> Self {
        Self {
            counter: AtomicUsize::default(),
        }
    }
    fn select(&self, key: Option<&str>, workers: &[OffloadSite]) -> SelectOutcome<()> {
        let worker_idx = self.counter.fetch_add(1, Ordering::Relaxed) % workers.len();
        SelectOutcome {
            worker_idx,
            ticket: (),
            decision: SelectDecision {
                worker_idx,
                path: key.map(str::to_string),
                detail: SelectDetail::Simple { policy: "rr" },
            },
        }
    }
    fn complete(
        &self,
        worker_idx: usize,
        _ticket: (),
        _feedback: Option<&TimesFeedback>,
    ) -> CompleteDecision {
        CompleteDecision {
            worker_idx,
            detail: CompleteDetail::Simple { policy: "rr" },
        }
    }
}
pub type RoundRobinLB = LoadBalancer<RoundRobin>;
