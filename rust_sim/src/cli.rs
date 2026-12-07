//! Shared bits of the binaries: `--key value` arguments, engine sites, the hard cap.

use crate::config::{LogLevel, Setting};
use crate::des::{MS, Time, from_ms};
use crate::engine::EngineSite;
use std::collections::BTreeMap;

/// `--key value` pairs; every key in `need` must be there, `opt` keys may be; nothing else.
pub fn parse_args(
    args: impl Iterator<Item = String>,
    need: &[&str],
    opt: &[&str],
    usage: &str,
) -> Result<BTreeMap<String, String>, String> {
    let mut m: BTreeMap<String, String> = BTreeMap::new();
    let mut it = args;
    while let Some(k) = it.next() {
        let Some(key) = k.strip_prefix("--") else {
            return Err(format!("unexpected argument '{k}'\n{usage}"));
        };
        if !need.contains(&key) && !opt.contains(&key) {
            return Err(format!("unknown option --{key}\n{usage}"));
        }
        let v = it.next().ok_or(format!("--{key} needs a value\n{usage}"))?;
        m.insert(key.to_string(), v);
    }
    for k in need {
        if !m.contains_key(*k) {
            return Err(format!("missing --{k}\n{usage}"));
        }
    }
    Ok(m)
}

pub fn parse_seed(s: &str) -> Result<u64, String> {
    s.parse().map_err(|_| "--seed must be an integer".into())
}

pub fn parse_log_level(s: Option<&String>) -> Result<Option<LogLevel>, String> {
    match s {
        None => Ok(None),
        Some(s) => toml::Value::String(s.clone())
            .try_into()
            .map(Some)
            .map_err(|_| format!("bad --log-level '{s}'")),
    }
}

/// Engine sites: hosts numbered by first appearance, legs = multiples of the site RTT.
pub fn engine_sites(setting: &Setting) -> Vec<EngineSite> {
    let mut hosts: Vec<&str> = vec![];
    setting
        .site
        .iter()
        .map(|s| {
            let h = hosts.iter().position(|h| *h == s.host).unwrap_or_else(|| {
                hosts.push(&s.host);
                hosts.len() - 1
            });
            EngineSite {
                host: h,
                leg_req: from_ms(setting.legs.req * s.rtt_ms),
                leg_head: from_ms(setting.legs.head * s.rtt_ms),
            }
        })
        .collect()
}

/// Hard sim-time cap from the setting (none = run to the last event).
pub fn cap(setting: &Setting) -> Time {
    match setting.timeouts.cap_s {
        Some(s) => s * 1000 * MS,
        None => Time::MAX,
    }
}
