//! Pure policy builders on plain data (no env vars, no file paths, no stdout).
//!
//! Callers (`rust_server` from env vars / CSV files, `rust_sim` from TOML / CSV files) build a
//! [`PolicyConfig`] at the I/O boundary and pass it to [`build_policy`] (or [`build_policy_inner`]).

use std::fmt;
use std::future::Future;
use std::str::FromStr;

use crate::cost_lookup::CostLookup;
use crate::cost_predict::CostPredictor;

use super::base_balancer::{
    LoadBalancer, LoadBalancerPolicy, OffloadSite, SelectOutcome, TimesFeedback,
};
use super::decision::CompleteDecision;
use super::policy_aco::{ACO, AcoTicket};
use super::policy_esce::ESCE;
use super::policy_iwrr::InterleavedWeightedRR;
use super::policy_mct::{MCT, MctTicket, WorkPredictor};
use super::policy_robin::RoundRobin;
use super::policy_throttled::{Throttled, ThrottledWait};

/// Work time (s) for the `_const` policies: mean over the v3 replays (stat/old_nonfifo/run_a*_c1,
/// run_a*_c2_p75, 4027 ok requests), weighted by how often each request really arrives.
pub const CONST_WORK_S: f64 = 5.59;

/// Default ACO random seed (same as the experiment sequences).
pub const DEFAULT_ACO_SEED: u64 = 2026;

/// Flat prior `(machine_factor, network_s)` used by `mct_const_flat`.
pub const FLAT_PRIOR: (f64, f64) = (1.0, 1.0);

/// Every policy name supported by OBM (`main_server` and `rust_sim`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum PolicyKind {
    Rr,
    Iwrr,
    Esce,
    Mct,
    MctLookup,
    MctConst,
    MctConstFlat,
    Aco,
    AcoConst,
    Throttled,
    Throttled2,
}

impl PolicyKind {
    /// All supported policy kinds, in the same order as [`super::POLICIES`].
    pub const ALL: [Self; 11] = [
        Self::Rr,
        Self::Iwrr,
        Self::Esce,
        Self::Mct,
        Self::MctLookup,
        Self::MctConst,
        Self::MctConstFlat,
        Self::Aco,
        Self::AcoConst,
        Self::Throttled,
        Self::Throttled2,
    ];

    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Rr => "rr",
            Self::Iwrr => "iwrr",
            Self::Esce => "esce",
            Self::Mct => "mct",
            Self::MctLookup => "mct_lookup",
            Self::MctConst => "mct_const",
            Self::MctConstFlat => "mct_const_flat",
            Self::Aco => "aco",
            Self::AcoConst => "aco_const",
            Self::Throttled => "throttled",
            Self::Throttled2 => "throttled2",
        }
    }

    pub const fn needs_cost_model(self) -> bool {
        matches!(self, Self::Mct | Self::MctLookup | Self::Aco)
    }

    pub const fn needs_cost_lookup(self) -> bool {
        matches!(self, Self::MctLookup)
    }

    pub const fn uses_fallback(self) -> bool {
        matches!(self, Self::Mct | Self::Aco)
    }

    pub const fn uses_aco_seed(self) -> bool {
        matches!(self, Self::Aco | Self::AcoConst)
    }
}

impl fmt::Display for PolicyKind {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

impl FromStr for PolicyKind {
    type Err = String;

    fn from_str(s: &str) -> Result<Self, Self::Err> {
        match s {
            "rr" => Ok(Self::Rr),
            "iwrr" => Ok(Self::Iwrr),
            "esce" => Ok(Self::Esce),
            "mct" => Ok(Self::Mct),
            "mct_lookup" => Ok(Self::MctLookup),
            "mct_const" => Ok(Self::MctConst),
            "mct_const_flat" => Ok(Self::MctConstFlat),
            "aco" => Ok(Self::Aco),
            "aco_const" => Ok(Self::AcoConst),
            "throttled" => Ok(Self::Throttled),
            "throttled2" => Ok(Self::Throttled2),
            other => Err(format!(
                "Unknown policy '{other}' (expected {})",
                super::POLICIES.join(" | ")
            )),
        }
    }
}

/// Pure plain-data configuration for building any OBM load-balancer policy.
/// Holds no env vars and performs no file I/O.
#[derive(Debug, Clone)]
pub struct PolicyConfig {
    pub kind: PolicyKind,
    /// Enable ESCE fallback for unknown paths (`mct` and `aco` only; off for all other policies).
    pub fallback: bool,
    /// RNG seed for `aco` and `aco_const`.
    pub aco_seed: u64,
    /// Constant work prediction (s) for `mct_const`, `mct_const_flat`, and `aco_const`.
    pub const_work_s: f64,
    /// Pre-loaded cost model (`mct`, `mct_lookup`, `aco`).
    pub cost_model: Option<CostPredictor>,
    /// Pre-loaded measured lookup table (`mct_lookup`).
    pub cost_lookup: Option<CostLookup>,
    /// Start `(machine_factor, network_s)` of every site for `mct`, `mct_lookup`, `mct_const`, `aco`,
    /// `aco_const`; None = the testbed rule (site name starts with "om" -> om prior, else rs).
    /// `mct_const_flat` always uses [`FLAT_PRIOR`]. Scale sims with other site names set it (E5b, D183).
    pub prior: Option<(f64, f64)>,
}

impl PolicyConfig {
    pub fn new(kind: PolicyKind) -> Self {
        Self {
            kind,
            fallback: false,
            aco_seed: DEFAULT_ACO_SEED,
            const_work_s: CONST_WORK_S,
            cost_model: None,
            cost_lookup: None,
            prior: None,
        }
    }

    pub fn with_prior(mut self, prior: Option<(f64, f64)>) -> Self {
        self.prior = prior;
        self
    }

    pub fn with_fallback(mut self, fallback: bool) -> Self {
        self.fallback = fallback;
        self
    }

    pub fn with_aco_seed(mut self, seed: u64) -> Self {
        self.aco_seed = seed;
        self
    }

    pub fn with_const_work_s(mut self, work_s: f64) -> Self {
        self.const_work_s = work_s;
        self
    }

    pub fn with_cost_model(mut self, predictor: CostPredictor) -> Self {
        self.cost_model = Some(predictor);
        self
    }

    pub fn with_cost_lookup(mut self, lookup: CostLookup) -> Self {
        self.cost_lookup = Some(lookup);
        self
    }
}

/// Ticket returned by [`Policy`] and handed back to `complete`.
#[derive(Debug, Clone, PartialEq)]
pub enum PolicyTicket {
    Unit(()),
    Mct(MctTicket),
    Aco(AcoTicket),
}

/// Unified enum over every concrete OBM load-balancing policy.
/// Allows `rust_server` and `rust_sim` to build and drive any policy through one concrete type.
pub enum Policy {
    RoundRobin(RoundRobin),
    Iwrr(InterleavedWeightedRR),
    Esce(ESCE),
    Throttled(Throttled<1>),
    Throttled2(Throttled<2>),
    Mct(MCT<WorkPredictor>),
    Aco(ACO<WorkPredictor>),
}

pub type PolicyLB = LoadBalancer<Policy>;

impl LoadBalancerPolicy for Policy {
    type Ticket = PolicyTicket;

    fn new(_offloads: &[OffloadSite]) -> Self {
        panic!("Policy needs a PolicyConfig, use build_policy or build_policy_inner")
    }

    fn select(&self, key: Option<&str>, workers: &[OffloadSite]) -> SelectOutcome<PolicyTicket> {
        match self {
            Self::RoundRobin(p) => p.select(key, workers).map_ticket(PolicyTicket::Unit),
            Self::Iwrr(p) => p.select(key, workers).map_ticket(PolicyTicket::Unit),
            Self::Esce(p) => p.select(key, workers).map_ticket(PolicyTicket::Unit),
            Self::Throttled(p) => p.select(key, workers).map_ticket(PolicyTicket::Unit),
            Self::Throttled2(p) => p.select(key, workers).map_ticket(PolicyTicket::Unit),
            Self::Mct(p) => p.select(key, workers).map_ticket(PolicyTicket::Mct),
            Self::Aco(p) => p.select(key, workers).map_ticket(PolicyTicket::Aco),
        }
    }

    fn try_select(
        &self,
        key: Option<&str>,
        workers: &[OffloadSite],
    ) -> Option<SelectOutcome<PolicyTicket>> {
        match self {
            Self::RoundRobin(p) => p
                .try_select(key, workers)
                .map(|o| o.map_ticket(PolicyTicket::Unit)),
            Self::Iwrr(p) => p
                .try_select(key, workers)
                .map(|o| o.map_ticket(PolicyTicket::Unit)),
            Self::Esce(p) => p
                .try_select(key, workers)
                .map(|o| o.map_ticket(PolicyTicket::Unit)),
            Self::Throttled(p) => <Throttled<1> as LoadBalancerPolicy>::try_select(p, key, workers)
                .map(|o| o.map_ticket(PolicyTicket::Unit)),
            Self::Throttled2(p) => {
                <Throttled<2> as LoadBalancerPolicy>::try_select(p, key, workers)
                    .map(|o| o.map_ticket(PolicyTicket::Unit))
            }
            Self::Mct(p) => p
                .try_select(key, workers)
                .map(|o| o.map_ticket(PolicyTicket::Mct)),
            Self::Aco(p) => p
                .try_select(key, workers)
                .map(|o| o.map_ticket(PolicyTicket::Aco)),
        }
    }

    fn select_wait(
        &self,
        key: Option<&str>,
        workers: &[OffloadSite],
    ) -> impl Future<Output = SelectOutcome<PolicyTicket>> + Send {
        enum Pending {
            Wait(ThrottledWait),
            Ready(SelectOutcome<PolicyTicket>),
        }
        // Register throttled waiters (or decide non-throttled picks) eagerly at call time.
        let pending = match self {
            Self::Throttled(p) => Pending::Wait(p.prepare_wait(key)),
            Self::Throttled2(p) => Pending::Wait(p.prepare_wait(key)),
            _ => Pending::Ready(self.select(key, workers)),
        };
        async move {
            match pending {
                Pending::Wait(wait) => wait.wait().await.map_ticket(PolicyTicket::Unit),
                Pending::Ready(out) => out,
            }
        }
    }

    fn complete(
        &self,
        worker_idx: usize,
        ticket: PolicyTicket,
        feedback: Option<&TimesFeedback>,
    ) -> CompleteDecision {
        match (self, ticket) {
            (Self::RoundRobin(p), PolicyTicket::Unit(())) => p.complete(worker_idx, (), feedback),
            (Self::Iwrr(p), PolicyTicket::Unit(())) => p.complete(worker_idx, (), feedback),
            (Self::Esce(p), PolicyTicket::Unit(())) => p.complete(worker_idx, (), feedback),
            (Self::Throttled(p), PolicyTicket::Unit(())) => p.complete(worker_idx, (), feedback),
            (Self::Throttled2(p), PolicyTicket::Unit(())) => p.complete(worker_idx, (), feedback),
            (Self::Mct(p), PolicyTicket::Mct(t)) => p.complete(worker_idx, t, feedback),
            (Self::Aco(p), PolicyTicket::Aco(t)) => p.complete(worker_idx, t, feedback),
            _ => panic!("Policy::complete: mismatched ticket for policy variant"),
        }
    }

    fn policy_type_name(&self) -> &'static str {
        match self {
            Self::RoundRobin(_) => std::any::type_name::<RoundRobin>(),
            Self::Iwrr(_) => std::any::type_name::<InterleavedWeightedRR>(),
            Self::Esce(_) => std::any::type_name::<ESCE>(),
            Self::Throttled(_) => std::any::type_name::<Throttled<1>>(),
            Self::Throttled2(_) => std::any::type_name::<Throttled<2>>(),
            Self::Mct(_) => std::any::type_name::<MCT<WorkPredictor>>(),
            Self::Aco(_) => std::any::type_name::<ACO<WorkPredictor>>(),
        }
    }
}

/// [Honest / Pure] Builds a [`Policy`] from plain in-memory data (`sites` + `config`).
pub fn build_policy_inner(sites: &[OffloadSite], config: PolicyConfig) -> Result<Policy, String> {
    if sites.is_empty() {
        return Err("sites must not be empty".into());
    }
    let check_const_work = |w: f64| {
        if w.is_finite() && w > 0.0 {
            Ok(w)
        } else {
            Err(format!("const_work_s={w}: expected finite > 0"))
        }
    };

    match config.kind {
        PolicyKind::Rr => Ok(Policy::RoundRobin(RoundRobin::new(sites))),
        PolicyKind::Iwrr => Ok(Policy::Iwrr(InterleavedWeightedRR::new(sites))),
        PolicyKind::Esce => Ok(Policy::Esce(ESCE::new(sites))),
        PolicyKind::Throttled => Ok(Policy::Throttled(Throttled::<1>::new(sites))),
        PolicyKind::Throttled2 => Ok(Policy::Throttled2(Throttled::<2>::new(sites))),
        PolicyKind::Mct => {
            let predictor = config
                .cost_model
                .ok_or_else(|| "mct requires cost_model".to_string())?;
            Ok(Policy::Mct(MCT::with_predictor(
                sites,
                WorkPredictor::Model(predictor),
                config.fallback,
                config.prior,
            )))
        }
        PolicyKind::MctLookup => {
            let lookup = config
                .cost_lookup
                .ok_or_else(|| "mct_lookup requires cost_lookup".to_string())?;
            let fallback_model = config
                .cost_model
                .ok_or_else(|| "mct_lookup requires cost_model".to_string())?;
            Ok(Policy::Mct(MCT::with_predictor(
                sites,
                WorkPredictor::Lookup {
                    lookup,
                    fallback_model,
                },
                false,
                config.prior,
            )))
        }
        PolicyKind::MctConst => {
            let w = check_const_work(config.const_work_s)?;
            Ok(Policy::Mct(MCT::with_predictor(
                sites,
                WorkPredictor::Constant(w),
                false,
                config.prior,
            )))
        }
        PolicyKind::MctConstFlat => {
            let w = check_const_work(config.const_work_s)?;
            Ok(Policy::Mct(MCT::with_predictor(
                sites,
                WorkPredictor::Constant(w),
                false,
                Some(FLAT_PRIOR),
            )))
        }
        PolicyKind::Aco => {
            let predictor = config
                .cost_model
                .ok_or_else(|| "aco requires cost_model".to_string())?;
            Ok(Policy::Aco(ACO::with_predictor_prior(
                sites,
                WorkPredictor::Model(predictor),
                config.fallback,
                config.aco_seed,
                config.prior,
            )))
        }
        PolicyKind::AcoConst => {
            let w = check_const_work(config.const_work_s)?;
            Ok(Policy::Aco(ACO::with_predictor_prior(
                sites,
                WorkPredictor::Constant(w),
                false,
                config.aco_seed,
                config.prior,
            )))
        }
    }
}

/// [Honest / Pure] Builds a [`LoadBalancer<Policy>`] from plain in-memory data (`sites` + `config`).
pub fn build_policy(sites: Vec<OffloadSite>, config: PolicyConfig) -> Result<PolicyLB, String> {
    let policy = build_policy_inner(&sites, config)?;
    Ok(LoadBalancer::with_policy(sites, policy))
}
