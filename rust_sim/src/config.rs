//! Input files (D152-D155, D158 Q6, D160 Q23):
//! - SETUP TOML = the experiment's env vars 1:1 (lower-case, no `OBM_` prefix, `*_DIR` dropped)
//!   + `lb` (policy) and `features` (the driver's FEATURES label).
//! - SIM-SETTING TOML = explicit site list, model slots, legs, co-location beta, timeouts, log level.

use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;
use std::path::Path;

/// Experiment setup (what the real run's env vars said).
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Setup {
    /// LB policy name as in the run file name (mct, throttled2, esce, ...).
    pub lb: String,
    /// FEATURES label as in the run file name (none, SlfuAlfu, ...).
    #[serde(default = "default_features")]
    pub features: String,
    #[serde(default)]
    pub segment_cache_mib: u64,
    #[serde(default)]
    pub segment_cache_policy: Option<String>,
    #[serde(default)]
    pub asset_cache_mib: u64,
    #[serde(default)]
    pub asset_cache_policy: Option<String>,
    #[serde(default)]
    pub bin_cache_lower_mib: u64,
    #[serde(default)]
    pub bin_cache_upper_mib: u64,
    /// OBM_BIN_CACHE_THRESHOLD_S (real default 6.0).
    #[serde(default)]
    pub bin_cache_threshold_s: Option<f64>,
    /// OBM_BIN_CACHE_POLICY lru | lfu (real default lru).
    #[serde(default)]
    pub bin_cache_policy: Option<String>,
    #[serde(default)]
    pub coalesce: u8,
    #[serde(default)]
    pub prefetch: u8,
    #[serde(default)]
    pub psc_mib: u64,
    #[serde(default)]
    pub mct_fallback: u8,
    /// Every other env var (cost_coef, aco_seed, ...): kept and echoed into resolved.toml.
    #[serde(flatten)]
    pub other: BTreeMap<String, toml::Value>,
}

fn default_features() -> String {
    "none".into()
}

impl Setup {
    /// Trace replays measured rows: request-sharing features (coalesce / prefetch / psc) have no
    /// site row to replay, so the trace binary refuses them (and everything `sim` refuses).
    pub fn check_trace_supported(&self) -> Result<(), String> {
        if self.coalesce != 0 {
            return Err(
                "setup asks for coalesce: the trace binary replays site rows only (use sim)".into(),
            );
        }
        if self.psc_mib != 0 {
            return Err(
                "setup asks for psc: the trace binary replays site rows only (use sim)".into(),
            );
        }
        self.check_supported()
    }

    /// Setup checks the sim makes before a run (every v2 feature is simulated since ticket 09;
    /// settings the real server refuses are refused here too).
    pub fn check_supported(&self) -> Result<(), String> {
        if self.segment_cache_mib > 0 && self.bin_cache_lower_mib + self.bin_cache_upper_mib > 0 {
            // real lib_main_state.rs refuses both too: they are the same cache (SegmentCache enum)
            return Err("setup sets segment_cache_mib and bin_cache_*_mib: they are the same cache, pick one".into());
        }
        Ok(())
    }
}

#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum LogLevel {
    Off,
    #[default]
    Requests,
    Full,
}

/// Network legs as multiples of the site RTT d (calib.md TURNAROUND GAP: 1.0 d + 1.09 d).
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Legs {
    pub req: f64,
    pub head: f64,
}

impl Default for Legs {
    fn default() -> Self {
        Legs {
            req: 1.0,
            head: 1.09,
        }
    }
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct Timeouts {
    /// Client / gateway timeout: a request slower than this is answered 504 (D157 Q27).
    pub client_ms: Option<u64>,
    /// Hard sim-time cap in seconds; requests not done by then are written as 504 'cap'.
    pub cap_s: Option<u64>,
}

/// One offload site (explicit list only, D158 Q6).
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Site {
    pub name: String,
    /// Physical host: sites on the same host slow each other (co-location beta).
    pub host: String,
    /// Address as written in the experiment CSV `worker` column (default = name).
    #[serde(default)]
    pub addr: Option<String>,
    pub rtt_ms: f64,
    pub decode: String,
    pub render: String,
    pub encode: String,
    pub cpus: u32,
    /// Hardware class: row key of the factor table [machine, backend] (D160 Q23) and of the
    /// co-location table [machine, tier] (D169).
    pub machine: String,
    /// Explicit co-location beta of this site (D169 legacy count model): wins over the coloc table; the way to
    /// run an unmeasured machine (state a range, run both ends = sensitivity band).
    #[serde(default)]
    pub beta: Option<f64>,
    /// D171 explicit overrides (win over coloc.csv / machine_busy.csv): b_cpu, b_gpu, heat_g.
    #[serde(default)]
    pub b_cpu: Option<f64>,
    #[serde(default)]
    pub b_gpu: Option<f64>,
    #[serde(default)]
    pub heat_g: Option<f64>,
    /// Explicit machine factor for every work stage (D202 ablation: 1.0 = neutral machine); wins over
    /// the factor table [machine, stage, backend]. Absent = table (byte-identical).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub factor: Option<f64>,
}

/// One physical machine (D171): the `host` of the sites; a modelling abstraction, not a hardware target.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Host {
    pub name: String,
    /// Hardware threads the containers share (container cores / host cores = busyness).
    pub cores: f64,
    #[serde(default = "one")]
    pub gpus: f64,
    /// Placeholder (D170): container cores may add up to overcommit x cores. Only 1 (no overcommit) for now.
    #[serde(default = "one")]
    pub overcommit: f64,
}

fn one() -> f64 {
    1.0
}

impl Site {
    pub fn addr(&self) -> &str {
        self.addr.as_deref().unwrap_or(&self.name)
    }
}

/// One model slot: a kind + its params (D153 Q10). Ticket 01 knows only kind 'trace'.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Slot {
    pub kind: String,
    #[serde(flatten)]
    pub params: BTreeMap<String, toml::Value>,
}

impl Default for Slot {
    fn default() -> Self {
        Slot {
            kind: "trace".into(),
            params: BTreeMap::new(),
        }
    }
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct Models {
    #[serde(default)]
    pub asset: Slot,
    #[serde(default)]
    pub work: Slot,
    #[serde(default)]
    pub u: Slot,
    #[serde(default)]
    pub body: Slot,
    /// Segment-cache hit time at main (sim only; unset = fixed 4 ms, measured mean 4.05 ms over
    /// 4105 sitefix 2037 Slfu hits).
    #[serde(default)]
    pub hit: Option<Slot>,
    /// PSC pair / rebuild model (v2 ticket 09, required when the setup has psc_mib > 0): `fixed`
    /// (`sub_bytes`, offset 1) or `table` (`offset` = psc_offset.csv, `sub_bytes` = psc_sub_bytes.csv).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub psc: Option<Slot>,
}

/// Sim setting (where / how the setup runs).
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Setting {
    pub name: String,
    #[serde(default = "default_profile")]
    pub profile: String,
    /// Co-location slowdown per OTHER same-host site in its work phase (0 = off).
    #[serde(default)]
    pub beta: f64,
    /// Optional multiplier on drawn site service (work and asset; U excluded) for sensitivity bands
    /// (D184: +-1% service band). Absent = 1.0 (unscaled, byte-identical to v1).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub service_scale: Option<f64>,
    /// Optional per-request RTT noise (D186): RTT_eff = RTT x (1 + sigma x z), z ~ N(0, 1) clipped to
    /// [-3, 3], multiplier >= 0.05; ONE draw per (request, site) shared by asset, legs, body, PSC sub;
    /// the U table lookup keeps the exact RTT. Absent / 0 = off (byte-identical).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub rtt_sigma: Option<f64>,
    #[serde(default)]
    pub log_level: LogLevel,
    #[serde(default)]
    pub legs: Legs,
    #[serde(default)]
    pub timeouts: Timeouts,
    #[serde(default)]
    pub models: Models,
    /// Physical machines (D171); required when the work model has the busyness tables.
    #[serde(default)]
    pub host: Vec<Host>,
    pub site: Vec<Site>,
    /// Clients IN THE LOOP (sim-scaleup 01, D189 / D193): class table; absent = off (seq t_ms = main
    /// arrival, byte-identical to before). Needs a sim-mode seq (viewer_id).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub clients: Option<crate::clients::ClientsConfig>,
}

fn default_profile() -> String {
    "testbed".into()
}

impl Setting {
    pub fn validate(&self) -> Result<(), String> {
        if self.site.is_empty() {
            return Err("sim setting has no [[site]]".into());
        }
        if let Some(c) = &self.clients {
            c.validate()?;
        }
        let mut seen = std::collections::BTreeSet::new();
        for s in &self.site {
            if !seen.insert(s.name.as_str()) {
                return Err(format!("duplicate site name '{}'", s.name));
            }
            if s.rtt_ms < 0.0 {
                return Err(format!("site '{}': rtt_ms < 0", s.name));
            }
            if s.beta.is_some_and(|b| b < 0.0) {
                return Err(format!("site '{}': beta < 0", s.name));
            }
            if s.factor.is_some_and(|f| f <= 0.0 || !f.is_finite()) {
                return Err(format!("site '{}': factor must be > 0", s.name));
            }
            for (k, v) in [("b_cpu", s.b_cpu), ("b_gpu", s.b_gpu), ("heat_g", s.heat_g)] {
                if v.is_some_and(|b| b < 0.0 || !b.is_finite()) {
                    return Err(format!("site '{}': {k} must be >= 0", s.name));
                }
            }
        }
        let mut hosts = std::collections::BTreeSet::new();
        for h in &self.host {
            if !hosts.insert(h.name.as_str()) {
                return Err(format!("duplicate host name '{}'", h.name));
            }
            if !(h.cores > 0.0 && h.gpus > 0.0) {
                return Err(format!("host '{}': cores and gpus must be > 0", h.name));
            }
            if h.overcommit != 1.0 {
                return Err(format!(
                    "host '{}': overcommit {} not supported yet (placeholder, D170: 1 to 1)",
                    h.name, h.overcommit
                ));
            }
            let used: f64 = self
                .site
                .iter()
                .filter(|s| s.host == h.name)
                .map(|s| s.cpus as f64)
                .sum();
            if used > h.cores * h.overcommit {
                return Err(format!(
                    "host '{}': its sites use {used} cores > {} x overcommit {}",
                    h.name, h.cores, h.overcommit
                ));
            }
        }
        if self.beta < 0.0 {
            return Err("beta < 0".into());
        }
        if let Some(s) = self.service_scale
            && !(s > 0.0 && s.is_finite())
        {
            return Err(format!("service_scale {s} must be > 0 and finite"));
        }
        if let Some(s) = self.rtt_sigma
            && !(s >= 0.0 && s.is_finite())
        {
            return Err(format!("rtt_sigma {s} must be >= 0 and finite"));
        }
        Ok(())
    }
}

pub fn read_toml<T: for<'de> Deserialize<'de>>(path: &Path) -> Result<T, String> {
    let text = std::fs::read_to_string(path)
        .map_err(|e| format!("cannot read {}: {e}", path.display()))?;
    toml::from_str(&text).map_err(|e| format!("{}: {e}", path.display()))
}
