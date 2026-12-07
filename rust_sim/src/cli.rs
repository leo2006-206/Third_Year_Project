//! Shared bits of the binaries: `--key value` arguments, engine sites, the hard cap.

use crate::config::{LogLevel, Setting};
use crate::des::{MS, Time, from_ms};
use crate::engine::{EngineHost, EngineSite, SiteColoc};
use crate::models::MachineBusy;
use std::collections::{BTreeMap, HashMap};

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

/// Host index of every site: hosts numbered by first appearance in the site list.
fn host_index(setting: &Setting) -> (Vec<usize>, Vec<String>) {
    let mut hosts: Vec<String> = vec![];
    let idx = setting
        .site
        .iter()
        .map(|s| {
            hosts.iter().position(|h| *h == s.host).unwrap_or_else(|| {
                hosts.push(s.host.clone());
                hosts.len() - 1
            })
        })
        .collect();
    (idx, hosts)
}

/// Engine sites: legs = multiples of the site RTT, co-location terms per site from `coloc`
/// (sim: Models::site_coloc; trace: [[site]] beta or the setting beta), cores + GPU rendering from the site.
pub fn engine_sites(setting: &Setting, coloc: &[SiteColoc]) -> Vec<EngineSite> {
    let (idx, _) = host_index(setting);
    setting
        .site
        .iter()
        .zip(coloc)
        .zip(idx)
        .map(|((s, c), h)| EngineSite {
            host: h,
            coloc: c.clone(),
            cores: s.cpus as f64,
            gpu_render: s.render == "gpu",
            leg_req: from_ms(setting.legs.req * s.rtt_ms),
            leg_head: from_ms(setting.legs.head * s.rtt_ms),
        })
        .collect()
}

/// Engine hosts (D171), same numbering as engine_sites. With the busyness tables (`busy` = machine_busy.csv) every
/// host needs a [[host]] entry (cores, gpus); heat window / threshold = the host's machine row (all its sites must
/// share one machine class). Without them (legacy / trace): [[host]] values if given, else defaults (unused).
pub fn engine_hosts(
    setting: &Setting,
    busy: Option<&HashMap<String, MachineBusy>>,
) -> Result<Vec<EngineHost>, String> {
    let (idx, names) = host_index(setting);
    names
        .iter()
        .enumerate()
        .map(|(h, name)| {
            let mut eh = EngineHost::default();
            let cfg = setting.host.iter().find(|x| &x.name == name);
            if let Some(c) = cfg {
                eh.cores = c.cores;
                eh.gpus = c.gpus;
            }
            if let Some(bm) = busy {
                if cfg.is_none() {
                    return Err(format!(
                        "host '{name}': no [[host]] entry (cores, gpus): the D171 busyness model needs it"
                    ));
                }
                let machines: Vec<&str> = setting
                    .site
                    .iter()
                    .zip(&idx)
                    .filter(|(_, i)| **i == h)
                    .map(|(s, _)| s.machine.as_str())
                    .collect();
                if machines.iter().any(|m| *m != machines[0]) {
                    return Err(format!("host '{name}': sites of different machine classes {machines:?}"));
                }
                let row = bm.get(machines[0]).or_else(|| bm.values().next());
                if let Some(r) = row {
                    eh.heat_window = (r.heat_window_s * 1000.0) as Time * MS;
                    eh.heat_threshold = r.heat_threshold;
                }
            }
            Ok(eh)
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
