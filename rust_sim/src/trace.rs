//! Trace kind (story 1, ticket 01): per-request MEASURED times from a real run CSV.
//! arrival = sched_ms + lag_ms (real send time), site = the real worker (forced),
//! asset = asset_ms, work = work_ms, U = net_ms - (legs.req + legs.head) x d (clipped at 0),
//! body = client_net_ms. In the real CSV latency = net + queue + asset + work + client_net
//! exactly [measured 12-06 on every calib1 mct-none tag], so a replay can only differ by the
//! site queue that emerges in the sim (and the U clip).

use crate::config::Setting;
use crate::csvio::Table;
use crate::des::{Time, from_ms};
use crate::engine::{Job, JobTimes};
use crate::output::ReqInfo;
use std::path::Path;

/// Real-run rows that the trace replays, plus the rows it had to leave out.
pub struct TraceInput {
    pub jobs: Vec<Job>,
    pub info: Vec<ReqInfo>,
    /// (req_idx, reason) of rows not replayed (non-200 rows).
    pub skipped: Vec<(u64, String)>,
    /// Rows whose U came out negative and was clipped at 0.
    pub u_clipped: usize,
}

pub fn read_trace(path: &Path, setting: &Setting) -> Result<TraceInput, String> {
    let t = Table::read(path)?;
    let need = [
        "req_idx",
        "sched_ms",
        "lag_ms",
        "ttfb_ms",
        "latency_ms",
        "status",
        "size_bytes",
        "worker",
        "net_ms",
        "asset_ms",
        "work_ms",
        "decode_ms",
        "render_ms",
        "encode_ms",
        "client_net_ms",
        "path",
    ];
    for c in need {
        t.col(c)?;
    }
    let legs = setting.legs.req + setting.legs.head;
    let mut out = TraceInput {
        jobs: vec![],
        info: vec![],
        skipped: vec![],
        u_clipped: 0,
    };
    for r in 0..t.rows.len() {
        let idx = t.u64(r, "req_idx")?;
        let status = t.u64(r, "status")?;
        if status != 200 {
            out.skipped.push((idx, format!("status {status}")));
            continue;
        }
        let worker = t.str(r, "worker")?;
        let sched = t.f64(r, "sched_ms")?;
        let lag = t.f64(r, "lag_ms")?;
        let latency = t.f64(r, "latency_ms")?;
        let tail = (latency - t.f64(r, "ttfb_ms")?).max(0.0);
        let (site, times) = if worker == "cache" {
            (
                None,
                JobTimes {
                    hit: from_ms(latency),
                    ..Default::default()
                },
            )
        } else {
            let s = setting
                .site
                .iter()
                .position(|s| s.addr() == worker)
                .ok_or_else(|| {
                    format!("row req_idx {idx}: worker '{worker}' is not a site of the setting")
                })?;
            let d = setting.site[s].rtt_ms;
            let mut u = t.f64(r, "net_ms")? - legs * d;
            if u < 0.0 {
                out.u_clipped += 1;
                u = 0.0;
            }
            (
                Some(s),
                JobTimes {
                    asset: from_ms(t.f64(r, "asset_ms")?),
                    work: from_ms(t.f64(r, "work_ms")?),
                    u: from_ms(u),
                    body: from_ms(t.f64(r, "client_net_ms")?),
                    hit: 0,
                    push: 0,
                    rtt_mult: None,
                },
            )
        };
        let work = t.f64(r, "work_ms")?;
        let frac = if work > 0.0 {
            [
                t.f64(r, "decode_ms")? / work,
                t.f64(r, "render_ms")? / work,
                t.f64(r, "encode_ms")? / work,
            ]
        } else {
            [0.0; 3]
        };
        out.jobs.push(Job {
            idx,
            arrive: from_ms(sched + lag),
            hit: site.is_none(),
            site,
            times,
            ..Default::default()
        });
        out.info.push(ReqInfo {
            idx,
            sched_ms: sched,
            lag_ms: lag,
            path: t.str(r, "path")?.to_string(),
            size_bytes: t.u64(r, "size_bytes")?,
            stage_frac: frac,
            ttfb_tail: from_ms(tail),
        });
    }
    if out.jobs.is_empty() {
        return Err(format!("{}: no status-200 rows to replay", path.display()));
    }
    Ok(out)
}

/// Arrival of the last request (for the default hard cap).
pub fn last_arrival(jobs: &[Job]) -> Time {
    jobs.iter().map(|j| j.arrive).max().unwrap_or(0)
}
