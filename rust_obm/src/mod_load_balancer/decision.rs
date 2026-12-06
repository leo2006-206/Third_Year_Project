//! Pure decision records returned by load-balancer `select` / `complete` calls.
//!
//! Policies never write to stdout: `rust_server` formats today's exact log lines from these
//! structs, and `rust_sim` serialises them into its JSON Lines event log.

/// Structured record of one load-balancer `select` / `try_select` / `select_wait` decision.
#[derive(Debug, Clone, PartialEq)]
pub struct SelectDecision {
    pub worker_idx: usize,
    pub path: Option<String>,
    pub detail: SelectDetail,
}

#[derive(Debug, Clone, PartialEq)]
pub enum SelectDetail {
    /// Policies without extra per-site scoring state (rr, iwrr, esce, throttled, throttled2).
    Simple {
        policy: &'static str,
    },
    Mct(MctSelectDetail),
    Aco(AcoSelectDetail),
}

#[derive(Debug, Clone, PartialEq)]
pub struct MctSiteEstimate {
    pub site: String,
    pub finish_s: f64,
}

#[derive(Debug, Clone, PartialEq)]
pub struct MctSelectDetail {
    pub pick: String,
    pub estimates: Vec<MctSiteEstimate>,
    pub cost_s: f64,
    pub work_s: Option<f64>,
    pub fallback: bool,
    /// Full site names that missed the lookup table (`mct_lookup` only, in evaluation order).
    pub lookup_misses: Vec<String>,
}

#[derive(Debug, Clone, PartialEq)]
pub struct AcoSiteScore {
    pub site: String,
    pub finish_s: f64,
    pub tau: f64,
    pub prob: f64,
}

#[derive(Debug, Clone, PartialEq)]
pub struct AcoSelectDetail {
    pub pick: String,
    pub scores: Vec<AcoSiteScore>,
    pub cost_s: f64,
    pub work_s: Option<f64>,
    pub fallback: bool,
}

/// Structured record of one load-balancer `complete` / feedback update.
#[derive(Debug, Clone, PartialEq)]
pub struct CompleteDecision {
    pub worker_idx: usize,
    pub detail: CompleteDetail,
}

#[derive(Debug, Clone, PartialEq)]
pub enum CompleteDetail {
    /// Policies without adaptive feedback state (rr, iwrr, esce, throttled, throttled2).
    Simple {
        policy: &'static str,
    },
    Mct(MctCompleteDetail),
    Aco(AcoCompleteDetail),
}

#[derive(Debug, Clone, PartialEq)]
pub struct MctCompleteDetail {
    pub site: String,
    pub cost_s: f64,
    pub work_s: Option<f64>,
    pub t_work_s: Option<f64>,
    pub t_net_s: Option<f64>,
    pub ratio: Option<f64>,
    pub machine_f: f64,
    pub network_f: f64,
    pub makespan_s: f64,
}

#[derive(Debug, Clone, PartialEq)]
pub struct AcoCompleteDetail {
    pub site: String,
    pub show: String,
    pub cost_s: f64,
    pub actual_s: Option<f64>,
    pub reward: Option<f64>,
    pub tau: Option<f64>,
    pub machine_f: f64,
    pub network_f: f64,
    pub makespan_s: f64,
}
