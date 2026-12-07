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
    /// v1 refuses features it does not simulate (story 9): a run never silently simulates
    /// something else.
    pub fn check_supported(&self) -> Result<(), String> {
        let mut bad = vec![];
        if self.coalesce != 0 {
            bad.push("coalesce");
        }
        if self.prefetch != 0 {
            bad.push("prefetch");
        }
        if self.psc_mib != 0 {
            bad.push("psc");
        }
        if self.bin_cache_lower_mib + self.bin_cache_upper_mib != 0 {
            bad.push("bin cache");
        }
        if bad.is_empty() {
            Ok(())
        } else {
            Err(format!(
                "setup asks for unsupported feature(s): {} (rust_sim v1 supports LB policies + Slfu / Alfu caches only)",
                bad.join(", ")
            ))
        }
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
    /// Hardware class: row key of the factor table [machine, backend] (D160 Q23).
    pub machine: String,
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
    #[serde(default)]
    pub log_level: LogLevel,
    #[serde(default)]
    pub legs: Legs,
    #[serde(default)]
    pub timeouts: Timeouts,
    #[serde(default)]
    pub models: Models,
    pub site: Vec<Site>,
}

fn default_profile() -> String {
    "testbed".into()
}

impl Setting {
    pub fn validate(&self) -> Result<(), String> {
        if self.site.is_empty() {
            return Err("sim setting has no [[site]]".into());
        }
        let mut seen = std::collections::BTreeSet::new();
        for s in &self.site {
            if !seen.insert(s.name.as_str()) {
                return Err(format!("duplicate site name '{}'", s.name));
            }
            if s.rtt_ms < 0.0 {
                return Err(format!("site '{}': rtt_ms < 0", s.name));
            }
        }
        if self.beta < 0.0 {
            return Err("beta < 0".into());
        }
        Ok(())
    }
}

pub fn read_toml<T: for<'de> Deserialize<'de>>(path: &Path) -> Result<T, String> {
    let text = std::fs::read_to_string(path)
        .map_err(|e| format!("cannot read {}: {e}", path.display()))?;
    toml::from_str(&text).map_err(|e| format!("{}: {e}", path.display()))
}
