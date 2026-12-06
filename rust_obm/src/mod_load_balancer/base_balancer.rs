use std::future::Future;
use std::sync::Arc;

use super::decision::{CompleteDecision, SelectDecision};

/// Result of a policy's `select` / `try_select` / `select_wait`:
/// the chosen worker index, the opaque ticket to hand back to `complete`, and the
/// structured decision record for logging.
#[derive(Debug)]
pub struct SelectOutcome<T> {
    pub worker_idx: usize,
    pub ticket: T,
    pub decision: SelectDecision,
}

impl<T> SelectOutcome<T> {
    pub fn map_ticket<U>(self, f: impl FnOnce(T) -> U) -> SelectOutcome<U> {
        SelectOutcome {
            worker_idx: self.worker_idx,
            ticket: f(self.ticket),
            decision: self.decision,
        }
    }
}

pub trait LoadBalancerPolicy: Send + Sync {
    // What select hands to complete for the same request (e.g. MCT's predicted cost), () if nothing.
    // Associated type defaults are unstable, so every policy names it
    type Ticket: Send;
    fn new(offloads: &[OffloadSite]) -> Self;
    fn select(&self, key: Option<&str>, workers: &[OffloadSite]) -> SelectOutcome<Self::Ticket>;
    /// Non-blocking selection: returns `None` when a throttling policy has no free slot and the
    /// caller must park and retry after a `complete()`. Non-throttling policies always return `Some`.
    fn try_select(
        &self,
        key: Option<&str>,
        workers: &[OffloadSite],
    ) -> Option<SelectOutcome<Self::Ticket>> {
        Some(self.select(key, workers))
    }
    // For a policy that may hold a request until a site is free (e.g. Throttled); the others
    // decide at once. impl Future + Send, not async fn: the main server spawns the request task
    fn select_wait(
        &self,
        key: Option<&str>,
        workers: &[OffloadSite],
    ) -> impl Future<Output = SelectOutcome<Self::Ticket>> + Send {
        std::future::ready(self.select(key, workers))
    }
    fn complete(
        &self,
        worker_idx: usize,
        ticket: Self::Ticket,
        feedback: Option<&TimesFeedback>,
    ) -> CompleteDecision;
    /// Concrete policy type name for startup logs (matches `std::any::type_name::<Self>()` for
    /// concrete policies; overridden by the `Policy` enum to report its active variant's type).
    fn policy_type_name(&self) -> &'static str {
        std::any::type_name::<Self>()
    }
}

pub mod config {
    #[derive(Debug, Clone, Copy, PartialEq, Eq)]
    pub enum Decode {
        Cpu,
        Gpu,
    }
    #[derive(Debug, Clone, Copy, PartialEq, Eq)]
    pub enum Render {
        Cpu,
        Llvmpipe,
        Gpu,
    }
    #[derive(Debug, Clone, Copy, PartialEq, Eq)]
    pub enum Encode {
        Cpu,
        Gpu,
    }
    #[derive(Debug, Clone, Copy, PartialEq, Eq)]
    pub struct Config {
        pub decode: Decode,
        pub render: Render,
        pub encode: Encode,
    }
    impl Config {
        pub const fn new(decode: Decode, render: Render, encode: Encode) -> Self {
            Self {
                decode,
                render,
                encode,
            }
        }
    }
}
#[derive(Debug, Clone)]
pub struct OffloadSite {
    pub endpoint: String,
    pub name: String,
    pub config: config::Config,
}
impl OffloadSite {
    pub fn new(
        endpoint: impl Into<String>,
        name: impl Into<String>,
        config: config::Config,
    ) -> Self {
        Self {
            endpoint: endpoint.into(),
            name: name.into(),
            config,
        }
    }
}
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct TimesFeedback {
    // all used i64 for ms
    pub t_net: i64,
    pub t_queue: i64,
    pub t_work: i64,
    pub t_asset: i64,
}

pub struct LoadBalancer<P: LoadBalancerPolicy> {
    workers: Vec<OffloadSite>, //vec of endpoint
    policy: Arc<P>,
}

pub struct SelectionGuard<'a, P: LoadBalancerPolicy> {
    pub endpoint: &'a str,
    pub name: &'a str,
    pub config: config::Config,
    pub worker_idx: usize,
    decision: SelectDecision,
    policy: Arc<P>,
    ticket: Option<P::Ticket>, // Some until the request is reported to the policy
}

impl<P: LoadBalancerPolicy> LoadBalancer<P> {
    pub fn new(addrs: impl IntoIterator<Item = OffloadSite>) -> Self {
        let addrs: Vec<OffloadSite> = addrs.into_iter().collect();
        let policy = P::new(&addrs);
        Self::with_policy(addrs, policy)
    }
    // For a policy that needs more than the site list (e.g. MCT's cost predictor);
    // the policy must have been built from the same sites, in the same order
    pub fn with_policy(addrs: impl IntoIterator<Item = OffloadSite>, policy: P) -> Self {
        let addrs: Vec<OffloadSite> = addrs.into_iter().collect();

        assert!(!addrs.is_empty(), "addrs must not empty");

        Self {
            workers: addrs,
            policy: Arc::new(policy),
        }
    }
    pub fn workers(&self) -> &[OffloadSite] {
        &self.workers
    }
    pub fn policy(&self) -> &P {
        &self.policy
    }
    /// Type name matching `std::any::type_name_of_val(&LoadBalancer<ConcretePolicy>)`, even when
    /// `P` is the dynamic `Policy` enum.
    pub fn type_name(&self) -> String {
        let outer = std::any::type_name::<Self>();
        let prefix = outer.split('<').next().unwrap_or(outer);
        format!("{prefix}<{}>", self.policy.policy_type_name())
    }
    pub fn select(&self, key: Option<&str>) -> SelectionGuard<'_, P> {
        let outcome = self.policy.select(key, &self.workers);
        self.guard(outcome)
    }
    /// Non-blocking selection returning `None` if a throttling policy has no free slot.
    pub fn try_select(&self, key: Option<&str>) -> Option<SelectionGuard<'_, P>> {
        self.policy
            .try_select(key, &self.workers)
            .map(|outcome| self.guard(outcome))
    }
    // Same as select, but waits if the policy holds the request (main server path)
    pub async fn select_wait(&self, key: Option<&str>) -> SelectionGuard<'_, P> {
        let outcome = self.policy.select_wait(key, &self.workers).await;
        self.guard(outcome)
    }
    /// Lifetime-free selection returning the raw outcome (for DES / simulator engines that store
    /// in-flight tickets across events).
    pub fn select_ticket(&self, key: Option<&str>) -> SelectOutcome<P::Ticket> {
        self.policy.select(key, &self.workers)
    }
    /// Lifetime-free non-blocking selection (for DES / simulator engines).
    pub fn try_select_ticket(&self, key: Option<&str>) -> Option<SelectOutcome<P::Ticket>> {
        self.policy.try_select(key, &self.workers)
    }
    /// Lifetime-free completion corresponding to `select_ticket` / `try_select_ticket`.
    pub fn complete_ticket(
        &self,
        worker_idx: usize,
        ticket: P::Ticket,
        feedback: Option<&TimesFeedback>,
    ) -> CompleteDecision {
        self.policy.complete(worker_idx, ticket, feedback)
    }
    fn guard(&self, outcome: SelectOutcome<P::Ticket>) -> SelectionGuard<'_, P> {
        let idx = outcome.worker_idx;
        SelectionGuard {
            endpoint: &self.workers[idx].endpoint,
            name: &self.workers[idx].name,
            config: self.workers[idx].config,
            worker_idx: idx,
            decision: outcome.decision,
            policy: Arc::clone(&self.policy),
            ticket: Some(outcome.ticket),
        }
    }
}

impl<P: LoadBalancerPolicy> SelectionGuard<'_, P> {
    pub fn decision(&self) -> &SelectDecision {
        &self.decision
    }
    pub fn finish(mut self, feedback: Option<&TimesFeedback>) -> CompleteDecision {
        let ticket = self
            .ticket
            .take()
            .expect("SelectionGuard::finish called only once");
        self.policy.complete(self.worker_idx, ticket, feedback)
    }
}

impl<P: LoadBalancerPolicy> Drop for SelectionGuard<'_, P> {
    fn drop(&mut self) {
        // still Some -> finish was never called (early return / error)
        if let Some(ticket) = self.ticket.take() {
            let _ = self.policy.complete(self.worker_idx, ticket, None);
        }
    }
}
