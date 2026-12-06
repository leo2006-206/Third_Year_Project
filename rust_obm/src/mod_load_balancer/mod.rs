pub mod base_balancer;
pub mod builder;
pub mod decision;
pub mod policy_aco;
pub mod policy_esce;
pub mod policy_iwrr;
pub mod policy_mct;
pub mod policy_robin;
pub mod policy_throttled;

pub use base_balancer::{OffloadSite, SelectOutcome, SelectionGuard, TimesFeedback, config};
pub use builder::{
    CONST_WORK_S, DEFAULT_ACO_SEED, FLAT_PRIOR, Policy, PolicyConfig, PolicyKind, PolicyLB,
    PolicyTicket, build_policy, build_policy_inner,
};
pub use decision::{
    AcoCompleteDetail, AcoSelectDetail, AcoSiteScore, CompleteDecision, CompleteDetail,
    MctCompleteDetail, MctSelectDetail, MctSiteEstimate, SelectDecision, SelectDetail,
};
pub use policy_aco::{AcoLB, AcoStateSnapshot};
pub use policy_esce::EsceLB;
pub use policy_iwrr::InterleavedWeightedRRLB;
pub use policy_mct::{
    FnPredictor, MctLB, MctWorkerSnapshot, PredictWork, WorkPrediction, WorkPredictor,
};
pub use policy_robin::RoundRobinLB;
pub use policy_throttled::{Throttled2LB, ThrottledCore, ThrottledLB};

/// Every policy name main_server accepts (for usage / error messages); keep in sync with `PolicyKind`.
pub const POLICIES: [&str; 11] = [
    "rr",
    "iwrr",
    "esce",
    "mct",
    "mct_lookup",
    "mct_const",
    "mct_const_flat",
    "aco",
    "aco_const",
    "throttled",
    "throttled2",
];
