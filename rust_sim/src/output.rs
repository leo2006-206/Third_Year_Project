//! Outputs (D152 Q5 / Q7, D154 Q6 / Q16, D157 Q28):
//! `--out` = the exact run folder; the sim names only the files <lb>_<features>_<seed>.{csv,
//! events.jsonl, resolved.toml}. Response CSV = the experiment CSV columns first (so analysis /
//! plot scripts work unchanged), sim-only columns at the end. Seeds go to resolved.toml and the
//! event-log header (not the CSV: a comment line would break the existing readers).

use crate::config::{LogLevel, Setting, Setup};
use crate::csvio::field;
use crate::des::{Time, to_ms};
use crate::engine::{Job, Outcome, Trace};
use crate::seed::Seeds;
use serde::Serialize;
use std::collections::BTreeMap;
use std::fs::File;
use std::io::{BufWriter, Write};
use std::path::{Path, PathBuf};

/// Per-request facts that are not engine times.
#[derive(Debug, Clone)]
pub struct ReqInfo {
    pub idx: u64,
    pub sched_ms: f64,
    pub lag_ms: f64,
    pub path: String,
    pub size_bytes: u64,
    /// decode / render / encode share of work (to split the sim work into the 3 columns).
    pub stage_frac: [f64; 3],
    /// main -> client part (real latency - ttfb, ~4 ms): inside the body time, so
    /// ttfb = latency - tail.
    pub ttfb_tail: Time,
}

pub const EXPERIMENT_COLS: &str = "req_idx,sched_ms,lag_ms,ttfb_ms,latency_ms,status,size_bytes,worker,net_ms,queue_ms,wait_ms,asset_ms,work_ms,decode_ms,render_ms,encode_ms,client_net_ms,send_epoch_ms,error,path";
pub const SIM_COLS: &str = "site,host,arrive_us,site_arrive_us,start_us,asset_done_us,work_done_us,site_free_us,done_us,u_ms,k_eff,heat";

pub struct RunFiles {
    pub csv: PathBuf,
    pub events: PathBuf,
    pub resolved: PathBuf,
}

impl RunFiles {
    pub fn new(out: &Path, setup: &Setup, seed: u64) -> Self {
        let stem = format!("{}_{}_{}", setup.lb, setup.features, seed);
        RunFiles {
            csv: out.join(format!("{stem}.csv")),
            events: out.join(format!("{stem}.events.jsonl")),
            resolved: out.join(format!("{stem}.resolved.toml")),
        }
    }
}

fn r0(ms: f64) -> i64 {
    ms.round() as i64
}

/// Write the response CSV. Returns (n_200, n_504).
pub fn write_csv(
    path: &Path,
    setting: &Setting,
    jobs: &[Job],
    info: &[ReqInfo],
    out: &[Outcome],
    cap: Time,
) -> Result<(usize, usize), String> {
    let f = File::create(path).map_err(|e| format!("cannot create {}: {e}", path.display()))?;
    let mut w = BufWriter::with_capacity(1 << 20, f);
    let timeout = setting.timeouts.client_ms.map(|ms| ms as f64);
    let (mut ok, mut bad) = (0, 0);
    let io = |e: std::io::Error| e.to_string();
    writeln!(w, "{EXPERIMENT_COLS},{SIM_COLS}").map_err(io)?;
    for ((job, inf), o) in jobs.iter().zip(info).zip(out) {
        let arrive_ms = to_ms(job.arrive);
        let tail = to_ms(inf.ttfb_tail);
        let (mut status, mut error) = (200, String::new());
        let mut latency = if o.finished {
            to_ms(o.done) - arrive_ms
        } else {
            status = 504;
            error = "cap".into();
            to_ms(cap) - arrive_ms
        };
        if let Some(t) = timeout
            && latency > t
        {
            status = 504;
            error = "timeout".into();
            latency = t;
        }
        if status == 200 {
            ok += 1;
        } else {
            bad += 1;
        }
        let wait = if job.hit || job.site.is_none() {
            0.0
        } else {
            to_ms(o.select.saturating_sub(job.arrive))
        };
        let (worker, site_name, host, net, queue, asset, work, body, u) = match job.site {
            None => (
                if job.hit { "cache" } else { "" }.to_string(),
                String::new(),
                String::new(),
                0.0,
                0.0,
                0.0,
                0.0,
                0.0,
                0.0,
            ),
            Some(s) => {
                let site = &setting.site[s];
                let u = to_ms(job.times.u);
                let d = site.rtt_ms;
                (
                    site.addr().to_string(),
                    site.name.clone(),
                    site.host.clone(),
                    (setting.legs.req + setting.legs.head) * d + u,
                    // experiment schema (seq_bench.py): queue_ms = main wait + site queue
                    wait + to_ms(o.start.saturating_sub(o.site_arrive)),
                    to_ms(o.asset_done.saturating_sub(o.start)),
                    to_ms(o.work_done.saturating_sub(o.asset_done)),
                    to_ms(job.times.body),
                    u,
                )
            }
        };
        let f = inf.stage_frac;
        writeln!(
            w,
            "{},{},{},{},{},{},{},{},{},{},{},{},{},{},{},{},{},{},{},{},{},{},{},{},{},{},{},{},{},{:.3},{:.4},{:.4}",
            inf.idx,
            r0(inf.sched_ms),
            r0(inf.lag_ms),
            r0(latency - tail),
            r0(latency),
            status,
            inf.size_bytes,
            field(&worker),
            r0(net),
            r0(queue),
            r0(wait),
            r0(asset),
            r0(work),
            r0(work * f[0]),
            r0(work * f[1]),
            r0(work * f[2]),
            r0(body),
            r0(arrive_ms),
            error,
            field(&inf.path),
            field(&site_name),
            field(&host),
            job.arrive,
            o.site_arrive,
            o.start,
            o.asset_done,
            o.work_done,
            o.site_free,
            o.done,
            u,
            o.k_eff(),
            o.heat,
        )
        .map_err(io)?;
    }
    w.flush().map_err(io)?;
    Ok((ok, bad))
}

/// JSON Lines event log with a header line; buffered batch writes (bounded memory).
pub struct EventLog {
    level: LogLevel,
    w: Option<BufWriter<File>>,
    names: Vec<String>,
    idx: Vec<u64>,
    err: Option<String>,
}

impl EventLog {
    pub fn open(
        path: &Path,
        level: LogLevel,
        header: serde_json::Value,
        site_names: Vec<String>,
        idx: Vec<u64>,
    ) -> Result<Self, String> {
        let w = if level == LogLevel::Off {
            None
        } else {
            let f =
                File::create(path).map_err(|e| format!("cannot create {}: {e}", path.display()))?;
            let mut w = BufWriter::with_capacity(1 << 20, f);
            writeln!(w, "{header}").map_err(|e| e.to_string())?;
            Some(w)
        };
        Ok(EventLog {
            level,
            w,
            names: site_names,
            idx,
            err: None,
        })
    }

    fn line(&mut self, v: serde_json::Value) {
        if let Some(w) = self.w.as_mut()
            && let Err(e) = writeln!(w, "{v}")
        {
            self.err.get_or_insert(e.to_string());
        }
    }

    /// Engine events: level full = every event; level requests = only the policy's decisions
    /// (select / complete with a decision record) and parks. A decision record's fields are
    /// merged into the line; `site` is always the setting's short site name.
    pub fn event(&mut self, t: &Trace) {
        let keep = match self.level {
            LogLevel::Off => false,
            LogLevel::Full => true,
            LogLevel::Requests => t.detail.is_some() || t.event == "park",
        };
        if !keep {
            return;
        }
        let mut v = match &t.detail {
            Some(serde_json::Value::Object(m)) => m.clone(),
            _ => serde_json::Map::new(),
        };
        v.insert("t_us".into(), t.t.into());
        v.insert("ev".into(), t.event.into());
        v.insert("req".into(), self.idx[t.job].into());
        v.insert("site".into(), t.site.map(|s| self.names[s].clone()).into());
        v.insert("qlen".into(), t.queue_len.into());
        self.line(serde_json::Value::Object(v));
    }

    /// One line per request (levels requests + full).
    pub fn requests(&mut self, jobs: &[Job], out: &[Outcome]) {
        if self.level == LogLevel::Off {
            return;
        }
        for (j, o) in jobs.iter().zip(out) {
            let v = serde_json::json!({
                "ev": "request",
                "req": j.idx,
                "site": j.site.map(|s| self.names[s].clone()),
                "arrive_us": j.arrive,
                "site_arrive_us": o.site_arrive,
                "start_us": o.start,
                "asset_done_us": o.asset_done,
                "work_done_us": o.work_done,
                "site_free_us": o.site_free,
                "done_us": o.done,
                "finished": o.finished,
                "k_eff": o.k_eff(),
                "heat": o.heat,
            });
            self.line(v);
        }
    }

    pub fn close(mut self) -> Result<(), String> {
        if let Some(mut w) = self.w.take() {
            w.flush().map_err(|e| e.to_string())?;
        }
        match self.err {
            Some(e) => Err(e),
            None => Ok(()),
        }
    }
}

/// Seeds as hex strings (TOML integers are i64; u64 seeds may not fit).
pub fn seeds_map(seeds: &Seeds) -> BTreeMap<String, String> {
    let mut m: BTreeMap<String, String> = seeds
        .children
        .iter()
        .map(|(k, v)| (k.clone(), format!("{v:#018x}")))
        .collect();
    m.insert("master".into(), seeds.master.to_string());
    m
}

#[derive(Serialize)]
pub struct Resolved<'a> {
    pub run: BTreeMap<String, String>,
    pub seeds: BTreeMap<String, String>,
    pub setup: &'a Setup,
    pub setting: &'a Setting,
}

pub fn write_resolved(path: &Path, r: &Resolved) -> Result<(), String> {
    let text = toml::to_string(r).map_err(|e| format!("resolved.toml: {e}"))?;
    std::fs::write(path, text).map_err(|e| format!("cannot write {}: {e}", path.display()))
}
