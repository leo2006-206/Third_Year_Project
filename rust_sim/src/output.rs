//! Outputs (D152 Q5 / Q7, D154 Q6 / Q16, D157 Q28):
//! `--out` = the exact run folder; the sim names only the files <lb>_<features>_<seed>.{csv,
//! events.jsonl, resolved.toml}. Response CSV = the experiment CSV columns first (so analysis /
//! plot scripts work unchanged), sim-only columns at the end. Seeds go to resolved.toml and the
//! event-log header (not the CSV: a comment line would break the existing readers).

use crate::clients::{ClientLeg, ClientsConfig};
use crate::config::{LogLevel, Setting, Setup};
use crate::csvio::field;
use crate::des::{Time, to_ms};
use crate::engine::{Job, JobKind, Outcome, Trace};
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
    pub path: std::sync::Arc<str>,
    pub size_bytes: u64,
    /// decode / render / encode share of work (to split the sim work into the 3 columns).
    pub stage_frac: [f64; 3],
    /// main -> client part (real latency - ttfb, ~4 ms): inside the body time, so
    /// ttfb = latency - tail.
    pub ttfb_tail: Time,
}

pub const EXPERIMENT_COLS: &str = "req_idx,sched_ms,lag_ms,ttfb_ms,latency_ms,status,size_bytes,worker,net_ms,queue_ms,wait_ms,asset_ms,work_ms,decode_ms,render_ms,encode_ms,client_net_ms,send_epoch_ms,error,path";
/// Clients in the loop only (sim-scaleup 01): appended after the sim (and leader) columns.
pub const CLIENT_COLS: &str = ",client_class,client_up_ms,client_down_ms,client_ms";
pub const SIM_COLS: &str = "site,host,arrive_us,site_arrive_us,start_us,asset_done_us,work_done_us,site_free_us,done_us,u_ms,k_eff,heat";

pub struct RunFiles {
    pub csv: PathBuf,
    pub events: PathBuf,
    pub resolved: PathBuf,
    /// Sidecar of prefetch renders (written only when prefetch is on, D175 Q2).
    pub prefetch: PathBuf,
}

impl RunFiles {
    pub fn new(out: &Path, setup: &Setup, seed: u64) -> Self {
        let stem = format!("{}_{}_{}", setup.lb, setup.features, seed);
        RunFiles {
            csv: out.join(format!("{stem}.csv")),
            events: out.join(format!("{stem}.events.jsonl")),
            resolved: out.join(format!("{stem}.resolved.toml")),
            prefetch: out.join(format!("{stem}.prefetch.csv")),
        }
    }
}

fn r0(ms: f64) -> i64 {
    ms.round() as i64
}

/// Status of job j as its client sees it: Ok, or failed at `t` (cap / gateway timeout) -> 504.
fn failure(job: &Job, o: &Outcome, timeout: Option<f64>, cap: Time) -> Option<(f64, &'static str)> {
    if !o.finished {
        return Some((to_ms(cap), "cap"));
    }
    match timeout {
        // a pushed job has no client: only the cap fails it
        Some(t) if job.kind == JobKind::Real && to_ms(o.done) - to_ms(job.arrive) > t => {
            Some((to_ms(job.arrive) + t, "timeout"))
        }
        _ => None,
    }
}

/// Write the response CSV: one row per seq request (`info`; jobs[..info.len()]), pushed jobs
/// have no row. Followers (D175 Q2): worker coalesce / prefetch (by leader kind), timing
/// columns 0, wait_ms = leader publish - arrive; a failed (504) leader gives its followers 502.
/// `leader_col` adds the sim-only column leader_req at the end (runs with coalesce / prefetch;
/// off = v1 columns byte-identical): leader's req_idx, 'p<issuing req>' for a prefetch leader.
/// `clients` (sim-scaleup 01): appends CLIENT_COLS; None = v1 columns byte-identical.
/// Returns (n_200, n_not_200).
#[allow(clippy::too_many_arguments)] // one row = jobs + info + outcomes + 2 optional column groups
pub fn write_csv(
    path: &Path,
    setting: &Setting,
    jobs: &[Job],
    info: &[ReqInfo],
    out: &[Outcome],
    cap: Time,
    leader_col: bool,
    clients: Option<(&ClientsConfig, &[ClientLeg])>,
) -> Result<(usize, usize), String> {
    let f = File::create(path).map_err(|e| format!("cannot create {}: {e}", path.display()))?;
    let mut w = BufWriter::with_capacity(1 << 20, f);
    let timeout = setting.timeouts.client_ms.map(|ms| ms as f64);
    let (mut ok, mut bad) = (0, 0);
    let io = |e: std::io::Error| e.to_string();
    let extra = if leader_col { ",leader_req" } else { "" };
    let client_cols = if clients.is_some() { CLIENT_COLS } else { "" };
    writeln!(w, "{EXPERIMENT_COLS},{SIM_COLS}{extra}{client_cols}").map_err(io)?;
    assert!(jobs.len() >= info.len() && out.len() == jobs.len());
    for (row, ((job, inf), o)) in jobs.iter().zip(info).zip(out).enumerate() {
        let arrive_ms = to_ms(job.arrive);
        let tail = to_ms(inf.ttfb_tail);
        let (mut status, mut error) = (200, String::new());
        let leader = job.leader.map(|l| (&jobs[l], &out[l]));
        let leader_failed = leader.and_then(|(lj, lo)| failure(lj, lo, timeout, cap));
        let mut latency = if let Some((t, _)) = leader_failed {
            status = 502;
            error = "leader".into();
            (t - arrive_ms).max(0.0)
        } else if o.finished {
            to_ms(o.done) - arrive_ms
        } else {
            status = 504;
            error = "cap".into();
            to_ms(cap) - arrive_ms
        };
        if let Some(t) = timeout
            && status != 502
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
        let wait = if job.kind == JobKind::Follower {
            if o.publish > 0 {
                to_ms(o.publish.saturating_sub(job.arrive))
            } else {
                0.0
            }
        } else if job.hit || job.site.is_none() {
            0.0
        } else {
            to_ms(o.select.saturating_sub(job.arrive))
        };
        let (worker, site_name, host, net, queue, asset, work, body, u) = match job.site {
            None => (
                match (job.hit, leader.map(|(lj, _)| lj.kind)) {
                    (true, _) => "cache",
                    (false, Some(JobKind::Prefetch)) => "prefetch",
                    (false, Some(_)) => "coalesce",
                    (false, None) => "",
                }
                .to_string(),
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
                    (setting.legs.req + setting.legs.head) * d + u + to_ms(job.times.push),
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
        write!(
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
        if leader_col {
            let l = match leader {
                Some((lj, _)) if lj.kind == JobKind::Prefetch => format!(",p{}", lj.idx),
                Some((lj, _)) => format!(",{}", lj.idx),
                None => ",".into(),
            };
            w.write_all(l.as_bytes()).map_err(io)?;
        }
        if let Some((cfg, legs)) = clients {
            // clients in the loop (sim-scaleup 01): client time = up + server latency + down (+ transfer if 200)
            let leg = &legs[row];
            let transfer = if status == 200 {
                cfg.transfer_ms(leg.class, inf.size_bytes as f64)
            } else {
                0.0
            };
            write!(
                w,
                ",{},{:.3},{:.3},{:.3}",
                field(cfg.class_name(leg.class)),
                leg.up_ms,
                leg.down_ms,
                leg.up_ms + latency + leg.down_ms + transfer
            )
            .map_err(io)?;
        }
        writeln!(w).map_err(io)?;
    }
    w.flush().map_err(io)?;
    Ok((ok, bad))
}

/// One prefetch render (sidecar <lb>_<features>_<seed>.prefetch.csv, D175 Q2 / story 10).
/// Times in ms from the run start; `site` = setting site name; `outcome` e.g. read / expired / failed.
#[derive(Debug, Clone, Default)]
pub struct PrefetchRow {
    pub target: String,
    /// req_idx of the request whose arrival triggered it.
    pub trigger: u64,
    pub issue_ms: f64,
    pub select_ms: f64,
    pub site: String,
    pub queue_ms: f64,
    pub asset_ms: f64,
    pub work_ms: f64,
    pub publish_ms: f64,
    /// Real requests that got this render (joined in flight or during the hold).
    pub readers: u32,
    pub outcome: String,
}

pub const PREFETCH_COLS: &str =
    "target,trigger,issue_ms,select_ms,site,queue_ms,asset_ms,work_ms,publish_ms,readers,outcome";

pub fn write_prefetch_csv(path: &Path, rows: &[PrefetchRow]) -> Result<(), String> {
    let f = File::create(path).map_err(|e| format!("cannot create {}: {e}", path.display()))?;
    let mut w = BufWriter::new(f);
    let io = |e: std::io::Error| e.to_string();
    writeln!(w, "{PREFETCH_COLS}").map_err(io)?;
    for r in rows {
        writeln!(
            w,
            "{},{},{},{},{},{},{},{},{},{},{}",
            field(&r.target),
            r.trigger,
            r0(r.issue_ms),
            r0(r.select_ms),
            field(&r.site),
            r0(r.queue_ms),
            r0(r.asset_ms),
            r0(r.work_ms),
            r0(r.publish_ms),
            r.readers,
            field(&r.outcome),
        )
        .map_err(io)?;
    }
    w.flush().map_err(io)
}

/// JSON Lines event log with a header line; buffered batch writes (bounded memory).
pub struct EventLog {
    level: LogLevel,
    w: Option<BufWriter<File>>,
    names: Vec<String>,
    err: Option<String>,
    /// Kept events as typed records, serialised a batch at a time (P2, declog.rs).
    store: crate::declog::DecisionStore,
}

impl EventLog {
    pub fn open(
        path: &Path,
        level: LogLevel,
        header: serde_json::Value,
        site_names: Vec<String>,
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
            err: None,
            store: crate::declog::DecisionStore::with_capacity(if level == LogLevel::Off {
                0
            } else {
                crate::declog::BATCH
            }),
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
        self.store.add(
            t.t,
            t.event,
            t.req,
            t.kind,
            t.site,
            t.queue_len,
            t.detail.as_ref(),
        );
        if self.store.full() {
            self.flush_store();
        }
    }

    fn flush_store(&mut self) {
        if let Some(w) = self.w.as_mut()
            && let Err(e) = self.store.flush(w, &self.names)
        {
            self.err.get_or_insert(e.to_string());
        }
    }

    /// One line per request (levels requests + full).
    pub fn requests(&mut self, jobs: &[Job], out: &[Outcome]) {
        if self.level == LogLevel::Off {
            return;
        }
        self.flush_store();
        for (j, o) in jobs.iter().zip(out) {
            let mut v = serde_json::json!({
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
            if j.kind != JobKind::Real {
                v["kind"] = j.kind.name().into();
                v["leader"] = j.leader.into();
            }
            self.line(v);
        }
    }

    pub fn close(mut self) -> Result<(), String> {
        self.flush_store();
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

#[cfg(test)]
mod tests {
    use super::*;
    use crate::des::MS;

    fn setting(client_ms: Option<u64>) -> Setting {
        let t = client_ms.map_or(String::new(), |c| format!("[timeouts]\nclient_ms = {c}\n"));
        toml::from_str(&format!(
            "name = \"t\"\n{t}[[site]]\nname = \"s1\"\nhost = \"h\"\nrtt_ms = 10.0\ndecode = \"gpu\"\nrender = \"gpu\"\nencode = \"cpu\"\ncpus = 4\nmachine = \"om\"\n"
        ))
        .unwrap()
    }

    fn info(idx: u64) -> ReqInfo {
        ReqInfo {
            idx,
            sched_ms: 0.0,
            lag_ms: 0.0,
            path: "/p".into(),
            size_bytes: 0,
            stage_frac: [0.0; 3],
            ttfb_tail: 0,
        }
    }

    fn done(t_ms: u64) -> Outcome {
        Outcome {
            done: t_ms * MS,
            finished: true,
            ..Default::default()
        }
    }

    /// Rows of a run: 0 = real leader on s1 (done at `leader_done`), 1 = its follower (arrive 100,
    /// released at leader + 4), 2 = follower of a pushed prefetch (job 3, idx 7, done 300).
    fn rows(client_ms: Option<u64>, leader_done: u64, leader_col: bool) -> Vec<Vec<String>> {
        let jobs = vec![
            Job {
                site: Some(0),
                ..Job::real(0, 0)
            },
            Job {
                kind: JobKind::Follower,
                leader: Some(0),
                ..Job::real(1, 100 * MS)
            },
            Job {
                kind: JobKind::Follower,
                leader: Some(3),
                ..Job::real(2, 200 * MS)
            },
            Job {
                kind: JobKind::Prefetch,
                site: Some(0),
                ..Job::real(7, 0)
            },
        ];
        let out = vec![
            done(leader_done),
            Outcome {
                publish: leader_done * MS,
                ..done(leader_done + 4)
            },
            Outcome {
                publish: 300 * MS,
                ..done(304)
            },
            done(300),
        ];
        let dir = std::env::temp_dir().join(format!(
            "rust_sim_out_{}_{leader_done}_{leader_col}_{client_ms:?}",
            std::process::id()
        ));
        std::fs::create_dir_all(&dir).unwrap();
        let p = dir.join("x.csv");
        let infos = [info(0), info(1), info(2)];
        write_csv(
            &p,
            &setting(client_ms),
            &jobs,
            &infos,
            &out,
            10_000 * MS,
            leader_col,
            None,
        )
        .unwrap();
        let text = std::fs::read_to_string(&p).unwrap();
        let _ = std::fs::remove_dir_all(&dir);
        text.lines()
            .map(|l| l.split(',').map(String::from).collect())
            .collect()
    }

    fn col(r: &[Vec<String>], name: &str) -> Vec<String> {
        let i = r[0].iter().position(|c| c == name).unwrap();
        r[1..].iter().map(|row| row[i].clone()).collect()
    }

    #[test]
    fn follower_rows_like_real_with_leader_column() {
        let r = rows(None, 1000, true);
        assert_eq!(r.len(), 4, "pushed job has no row");
        assert_eq!(r[0].last().unwrap(), "leader_req");
        assert_eq!(col(&r, "worker"), ["s1", "coalesce", "prefetch"]);
        assert_eq!(col(&r, "status"), ["200", "200", "200"]);
        assert_eq!(col(&r, "latency_ms"), ["1000", "904", "104"]);
        assert_eq!(col(&r, "wait_ms")[1..], ["900", "100"]);
        assert_eq!(col(&r, "work_ms")[1..], ["0", "0"]);
        assert_eq!(col(&r, "leader_req"), ["", "0", "p7"]);
    }

    #[test]
    fn failed_leader_gives_followers_502() {
        // gateway timeout 500 ms: leader (done 1000) -> 504 at 500; its follower -> 502 at 500 - 100
        let r = rows(Some(500), 1000, true);
        assert_eq!(col(&r, "status"), ["504", "502", "200"]);
        assert_eq!(col(&r, "error"), ["timeout", "leader", ""]);
        assert_eq!(col(&r, "latency_ms")[..2], ["500", "400"]);
    }

    #[test]
    fn v1_columns_unchanged_without_followers() {
        let r = rows(None, 1000, false);
        assert_eq!(r[0].join(","), format!("{EXPERIMENT_COLS},{SIM_COLS}"));
        assert_eq!(r[1].len(), r[0].len());
    }

    #[test]
    fn prefetch_sidecar_columns() {
        let dir = std::env::temp_dir().join(format!("rust_sim_pf_{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let p = dir.join("x.prefetch.csv");
        let row = PrefetchRow {
            target: "/p,q".into(),
            trigger: 3,
            readers: 2,
            outcome: "read".into(),
            publish_ms: 12.4,
            ..Default::default()
        };
        write_prefetch_csv(&p, &[row]).unwrap();
        let t = std::fs::read_to_string(&p).unwrap();
        let _ = std::fs::remove_dir_all(&dir);
        let mut l = t.lines();
        assert_eq!(l.next().unwrap(), PREFETCH_COLS);
        assert_eq!(l.next().unwrap(), "\"/p,q\",3,0,0,,0,0,0,12,2,read");
    }
}
