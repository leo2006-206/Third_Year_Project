//! Client overlay (ticket 06; D141, D143, D161 Q5; PROVISIONAL until the supervisor answers D153 Q8).
//! A separate step on a sim response CSV, so client-mix sweeps need no re-simulation:
//!   class of a viewer  = seeded draw by viewer_id over the class shares (stream "client", key = viewer_id);
//!   client RTT         = max(0, rtt_ms + jitter_ms x N(0, 1)) per request (stream "client", key = JITTER_KEY | req_idx);
//!   client_ms          = server latency_ms + client RTT + size_bytes x 8 / (bw_mbps x 1000)   (status 200 only).
//! Simple first version: one RTT for the client leg (request + first byte), no handshake, no slow start, no loss.

use crate::models::{normal, uniform};
use crate::seed::Seeds;
use crate::seq::SeqReq;
use serde::{Deserialize, Serialize};
use std::collections::HashMap;

/// Key-space split on the "client" stream: class draws use viewer_id, jitter draws JITTER_KEY | req_idx.
const JITTER_KEY: u64 = 1 << 63;

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ClientClass {
    pub name: String,
    /// Share of the viewers (shares are normalised to sum 1).
    pub share: f64,
    /// Client <-> main round trip (ms).
    pub rtt_ms: f64,
    /// Standard deviation of the per-request RTT noise (ms).
    #[serde(default)]
    pub jitter_ms: f64,
    /// Client downlink bandwidth (Mbit/s).
    pub bw_mbps: f64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ClientsConfig {
    pub name: String,
    #[serde(rename = "class")]
    pub classes: Vec<ClientClass>,
}

impl ClientsConfig {
    pub fn validate(&self) -> Result<(), String> {
        if self.classes.is_empty() {
            return Err("clients: at least one [[class]]".into());
        }
        let mut names = std::collections::HashSet::new();
        for c in &self.classes {
            if !names.insert(&c.name) {
                return Err(format!("clients: duplicate class '{}'", c.name));
            }
            let bad = |x: f64, min_ok: f64, strict: bool| {
                x.is_nan() || x < min_ok || (strict && x == min_ok)
            };
            if bad(c.share, 0.0, true)
                || bad(c.rtt_ms, 0.0, false)
                || bad(c.jitter_ms, 0.0, false)
                || bad(c.bw_mbps, 0.0, true)
            {
                return Err(format!(
                    "clients: class '{}' needs share > 0, rtt_ms >= 0, jitter_ms >= 0, bw_mbps > 0",
                    c.name
                ));
            }
        }
        Ok(())
    }

    /// Class index of a viewer (same viewer -> same class, whatever the run).
    pub fn class_of(&self, viewer_id: u64, seeds: &Seeds) -> usize {
        let total: f64 = self.classes.iter().map(|c| c.share).sum();
        let u = uniform(&mut seeds.keyed("client", viewer_id)) * total;
        let mut acc = 0.0;
        for (i, c) in self.classes.iter().enumerate() {
            acc += c.share;
            if u < acc {
                return i;
            }
        }
        self.classes.len() - 1
    }

    /// Client-side time of one request (ms): server latency + client RTT (with jitter) + transfer.
    pub fn client_ms(
        &self,
        class: usize,
        req_idx: u64,
        latency_ms: f64,
        size_bytes: f64,
        seeds: &Seeds,
    ) -> f64 {
        latency_ms + self.rtt_ms(class, req_idx, seeds) + self.transfer_ms(class, size_bytes)
    }

    /// Client RTT of one request (ms): class RTT + jitter x N(0, 1), >= 0 (one keyed draw per request).
    pub fn rtt_ms(&self, class: usize, req_idx: u64, seeds: &Seeds) -> f64 {
        let c = &self.classes[class];
        let z = normal(&mut seeds.keyed("client", JITTER_KEY | req_idx));
        (c.rtt_ms + c.jitter_ms * z).max(0.0)
    }

    /// Response transfer over the client downlink (ms).
    pub fn transfer_ms(&self, class: usize, size_bytes: f64) -> f64 {
        size_bytes * 8.0 / (self.classes[class].bw_mbps * 1000.0)
    }

    /// Clients IN THE LOOP (sim-scaleup 01, D189 / D193): per request (seq order) its class, one-way
    /// uplink / downlink (RTT draw / 2 each) and main-server arrival (ms) = max(send + up, previous
    /// arrival of the same viewer): one connection per client, so a client's requests never overtake.
    pub fn legs(&self, reqs: &[SeqReq], seeds: &Seeds) -> Result<Vec<ClientLeg>, String> {
        let mut last: HashMap<u64, f64> = HashMap::new();
        let mut order: Vec<usize> = (0..reqs.len()).collect();
        order.sort_by(|&a, &b| reqs[a].t_ms.total_cmp(&reqs[b].t_ms).then(a.cmp(&b)));
        let mut out = vec![ClientLeg::default(); reqs.len()];
        for i in order {
            let r = &reqs[i];
            let v = r.viewer_id.ok_or_else(|| {
                "clients in the loop need a sim-mode seq with a viewer_id column (generate_request_seq.py --mode sim)"
                    .to_string()
            })?;
            let class = self.class_of(v, seeds);
            let rtt = self.rtt_ms(class, r.idx, seeds);
            let mut arrive = r.t_ms + rtt / 2.0;
            if let Some(&prev) = last.get(&v) {
                arrive = arrive.max(prev);
            }
            last.insert(v, arrive);
            out[i] = ClientLeg {
                class,
                up_ms: arrive - r.t_ms,
                down_ms: rtt / 2.0,
                arrive_ms: arrive,
            };
        }
        Ok(out)
    }
}

/// One request's client legs (clients in the loop).
#[derive(Debug, Clone, Copy, Default)]
pub struct ClientLeg {
    pub class: usize,
    /// Main arrival - send (uplink one-way + any FIFO wait behind the same client's earlier request).
    pub up_ms: f64,
    pub down_ms: f64,
    pub arrive_ms: f64,
}

impl ClientsConfig {
    pub fn class_name(&self, class: usize) -> &str {
        &self.classes[class].name
    }
}

/// Mean and p50 / p90 / p99 (linear interpolation, numpy's default) of a sample.
pub fn summary(v: &[f64]) -> Option<[f64; 4]> {
    if v.is_empty() {
        return None;
    }
    let mut s = v.to_vec();
    s.sort_by(|a, b| a.total_cmp(b));
    let q = |p: f64| {
        let x = p * (s.len() - 1) as f64;
        let (lo, hi) = (x.floor() as usize, x.ceil() as usize);
        s[lo] + (s[hi] - s[lo]) * (x - lo as f64)
    };
    Some([
        s.iter().sum::<f64>() / s.len() as f64,
        q(0.5),
        q(0.9),
        q(0.99),
    ])
}

#[cfg(test)]
mod tests {
    use super::*;

    fn cfg(classes: &[(&str, f64, f64, f64, f64)]) -> ClientsConfig {
        ClientsConfig {
            name: "t".into(),
            classes: classes
                .iter()
                .map(|&(n, share, rtt_ms, jitter_ms, bw_mbps)| ClientClass {
                    name: n.into(),
                    share,
                    rtt_ms,
                    jitter_ms,
                    bw_mbps,
                })
                .collect(),
        }
    }

    #[test]
    fn client_time_without_jitter_is_exact() {
        let c = cfg(&[("a", 1.0, 40.0, 0.0, 8.0)]);
        // 1 MB at 8 Mbit/s = 1000 ms; + 40 ms RTT
        let t = c.client_ms(0, 5, 2000.0, 1_000_000.0, &Seeds::new(1));
        assert!((t - 3040.0).abs() < 1e-9);
    }

    #[test]
    fn class_draw_is_per_viewer_and_follows_shares() {
        let c = cfg(&[("a", 3.0, 0.0, 0.0, 1.0), ("b", 1.0, 0.0, 0.0, 1.0)]);
        let s = Seeds::new(9);
        assert_eq!(c.class_of(42, &s), c.class_of(42, &Seeds::new(9)));
        let n_a = (0..20_000).filter(|&v| c.class_of(v, &s) == 0).count() as f64;
        assert!(
            (n_a / 20_000.0 - 0.75).abs() < 0.015,
            "share a {}",
            n_a / 20_000.0
        );
    }

    #[test]
    fn jitter_has_the_set_spread_and_never_goes_below_zero() {
        let c = cfg(&[("a", 1.0, 50.0, 10.0, 1e9)]);
        let s = Seeds::new(3);
        let v: Vec<f64> = (0..20_000)
            .map(|i| c.client_ms(0, i, 0.0, 0.0, &s))
            .collect();
        let m = v.iter().sum::<f64>() / v.len() as f64;
        let sd = (v.iter().map(|x| (x - m).powi(2)).sum::<f64>() / v.len() as f64).sqrt();
        assert!(
            (m - 50.0).abs() < 0.3 && (sd - 10.0).abs() < 0.3,
            "mean {m} sd {sd}"
        );
        let z = cfg(&[("a", 1.0, 1.0, 100.0, 1e9)]);
        assert!((0..1000).all(|i| z.client_ms(0, i, 0.0, 0.0, &s) >= 0.0));
    }

    #[test]
    fn validate_and_summary() {
        assert!(cfg(&[]).validate().is_err());
        assert!(cfg(&[("a", 0.0, 1.0, 0.0, 1.0)]).validate().is_err());
        assert!(
            cfg(&[("a", 1.0, 1.0, 0.0, 1.0), ("a", 1.0, 1.0, 0.0, 1.0)])
                .validate()
                .is_err()
        );
        let s = summary(&[1.0, 2.0, 3.0, 4.0, 5.0]).unwrap();
        assert_eq!(s, [3.0, 3.0, 4.6, 4.96]);
    }
}
