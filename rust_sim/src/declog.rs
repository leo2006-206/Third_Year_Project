//! Event-log records in a data-oriented layout (sim speed P2, 12-15; user design D210).
//!
//! Instead of one serde_json object per event (and one per site inside MCT / ACO decisions), each
//! kept event is ONE fixed-size record in `recs` = {common fields, kind tag, index into that
//! kind's own table}. Every kind has its own typed table; per-site lists (MCT estimates, ACO
//! scores, lookup misses) are flat columns addressed by a (start, len) range. JSON is written only
//! when a batch is flushed, by hand, in serde_json's sorted-key order, so the file is byte-identical
//! to the old Value-per-event writer.

use crate::des::Time;
use crate::engine::JobKind;
use rust_obm::mod_load_balancer::TimesFeedback;
use rust_obm::mod_load_balancer::decision::{CompleteDetail, SelectDetail};
use std::io::Write;

/// Decision detail carried by an engine event (typed: no JSON until the log is written).
#[derive(Debug, Clone)]
pub enum Detail {
    /// Rare notes (PSC / prefetch / coalescing): already JSON objects.
    Json(serde_json::Value),
    Select(SelectDetail),
    Complete(CompleteDetail, TimesFeedback),
}

#[derive(Clone, Copy)]
enum Tag {
    None,
    Json,
    Simple,
    SimpleCmp,
    MctSel,
    AcoSel,
    MctCmp,
    AcoCmp,
}

#[derive(Clone, Copy)]
struct Rec {
    t_us: Time,
    ev: &'static str,
    req: u64,
    kind: JobKind,
    site: Option<usize>,
    qlen: Option<usize>,
    tag: Tag,
    ix: u32,
}

type Range = (u32, u32);

struct MctSel {
    pick: String,
    cost_s: f64,
    work_s: Option<f64>,
    fallback: bool,
    est: Range,
    miss: Range,
}

struct AcoSel {
    pick: String,
    cost_s: f64,
    work_s: Option<f64>,
    fallback: bool,
    sc: Range,
}

struct MctCmp {
    pick: String,
    cost_s: f64,
    work_s: Option<f64>,
    t_work_s: Option<f64>,
    t_net_s: Option<f64>,
    ratio: Option<f64>,
    machine_f: f64,
    network_f: f64,
    makespan_s: f64,
    fb: TimesFeedback,
}

struct AcoCmp {
    pick: String,
    show: String,
    cost_s: f64,
    actual_s: Option<f64>,
    reward: Option<f64>,
    tau: Option<f64>,
    machine_f: f64,
    network_f: f64,
    makespan_s: f64,
    fb: TimesFeedback,
}

/// The typed tables (struct-of-arrays) of one batch.
#[derive(Default)]
pub struct DecisionStore {
    recs: Vec<Rec>,
    json: Vec<serde_json::Value>,
    simple: Vec<&'static str>,
    /// complete of rr / iwrr / esce / throttled*: policy + feedback (the log always has 'fb')
    simple_cmp: Vec<(&'static str, TimesFeedback)>,
    mct_sel: Vec<MctSel>,
    est_site: Vec<String>,
    est_finish: Vec<f64>,
    miss: Vec<String>,
    aco_sel: Vec<AcoSel>,
    sc_site: Vec<String>,
    sc_finish: Vec<f64>,
    sc_tau: Vec<f64>,
    sc_prob: Vec<f64>,
    mct_cmp: Vec<MctCmp>,
    aco_cmp: Vec<AcoCmp>,
}

/// Records per batch before they are serialised (bounded memory).
pub const BATCH: usize = 1 << 16;
/// Per-site entries (MCT estimates + ACO scores) per batch: bounds memory at large N.
pub const BATCH_CELLS: usize = 1 << 18;

fn push<T>(v: &mut Vec<T>, x: T) -> u32 {
    v.push(x);
    (v.len() - 1) as u32
}

impl DecisionStore {
    pub fn with_capacity(n: usize) -> Self {
        DecisionStore {
            recs: Vec::with_capacity(n),
            ..Default::default()
        }
    }

    pub fn len(&self) -> usize {
        self.recs.len()
    }

    /// True when the batch should be serialised (records or per-site entries at the cap).
    pub fn full(&self) -> bool {
        self.recs.len() >= BATCH || self.est_site.len() + self.sc_site.len() >= BATCH_CELLS
    }

    pub fn is_empty(&self) -> bool {
        self.recs.is_empty()
    }

    #[allow(clippy::too_many_arguments)]
    pub fn add(
        &mut self,
        t_us: Time,
        ev: &'static str,
        req: u64,
        kind: JobKind,
        site: Option<usize>,
        qlen: Option<usize>,
        detail: Option<&Detail>,
    ) {
        let (tag, ix) = match detail {
            None => (Tag::None, 0),
            Some(Detail::Json(v)) => (Tag::Json, push(&mut self.json, v.clone())),
            Some(Detail::Select(SelectDetail::Simple { policy })) => {
                (Tag::Simple, push(&mut self.simple, *policy))
            }
            Some(Detail::Complete(CompleteDetail::Simple { policy }, fb)) => {
                (Tag::SimpleCmp, push(&mut self.simple_cmp, (*policy, *fb)))
            }
            Some(Detail::Select(SelectDetail::Mct(m))) => {
                let e0 = self.est_site.len() as u32;
                self.est_site
                    .extend(m.estimates.iter().map(|e| e.site.clone()));
                self.est_finish
                    .extend(m.estimates.iter().map(|e| e.finish_s));
                let m0 = self.miss.len() as u32;
                self.miss.extend(m.lookup_misses.iter().cloned());
                let row = MctSel {
                    pick: m.pick.clone(),
                    cost_s: m.cost_s,
                    work_s: m.work_s,
                    fallback: m.fallback,
                    est: (e0, m.estimates.len() as u32),
                    miss: (m0, m.lookup_misses.len() as u32),
                };
                (Tag::MctSel, push(&mut self.mct_sel, row))
            }
            Some(Detail::Select(SelectDetail::Aco(a))) => {
                let s0 = self.sc_site.len() as u32;
                self.sc_site.extend(a.scores.iter().map(|s| s.site.clone()));
                self.sc_finish.extend(a.scores.iter().map(|s| s.finish_s));
                self.sc_tau.extend(a.scores.iter().map(|s| s.tau));
                self.sc_prob.extend(a.scores.iter().map(|s| s.prob));
                let row = AcoSel {
                    pick: a.pick.clone(),
                    cost_s: a.cost_s,
                    work_s: a.work_s,
                    fallback: a.fallback,
                    sc: (s0, a.scores.len() as u32),
                };
                (Tag::AcoSel, push(&mut self.aco_sel, row))
            }
            Some(Detail::Complete(CompleteDetail::Mct(m), fb)) => {
                let row = MctCmp {
                    pick: m.site.clone(),
                    cost_s: m.cost_s,
                    work_s: m.work_s,
                    t_work_s: m.t_work_s,
                    t_net_s: m.t_net_s,
                    ratio: m.ratio,
                    machine_f: m.machine_f,
                    network_f: m.network_f,
                    makespan_s: m.makespan_s,
                    fb: *fb,
                };
                (Tag::MctCmp, push(&mut self.mct_cmp, row))
            }
            Some(Detail::Complete(CompleteDetail::Aco(a), fb)) => {
                let row = AcoCmp {
                    pick: a.site.clone(),
                    show: a.show.clone(),
                    cost_s: a.cost_s,
                    actual_s: a.actual_s,
                    reward: a.reward,
                    tau: a.tau,
                    machine_f: a.machine_f,
                    network_f: a.network_f,
                    makespan_s: a.makespan_s,
                    fb: *fb,
                };
                (Tag::AcoCmp, push(&mut self.aco_cmp, row))
            }
        };
        self.recs.push(Rec {
            t_us,
            ev,
            req,
            kind,
            site,
            qlen,
            tag,
            ix,
        });
    }

    /// Serialise every record (one JSON line each, keys sorted like serde_json's Map) and clear.
    pub fn flush<W: Write>(&mut self, w: &mut W, names: &[String]) -> std::io::Result<()> {
        let mut f: Vec<(&'static str, Val)> = Vec::with_capacity(24);
        for r in &self.recs {
            if let Tag::Json = r.tag {
                // rare notes: the old Map path
                let mut v = match &self.json[r.ix as usize] {
                    serde_json::Value::Object(m) => m.clone(),
                    _ => serde_json::Map::new(),
                };
                common_map(&mut v, r, names);
                writeln!(w, "{}", serde_json::Value::Object(v))?;
                continue;
            }
            f.clear();
            f.push(("t_us", Val::U(r.t_us)));
            f.push(("ev", Val::S(r.ev)));
            f.push(("req", Val::U(r.req)));
            if r.kind != JobKind::Real {
                f.push(("kind", Val::S(r.kind.name())));
            }
            f.push(("site", Val::OS(r.site.map(|s| names[s].as_str()))));
            f.push(("qlen", Val::OU(r.qlen.map(|q| q as u64))));
            let i = r.ix as usize;
            match r.tag {
                Tag::None | Tag::Json => {}
                Tag::Simple => f.push(("policy", Val::S(self.simple[i]))),
                Tag::SimpleCmp => {
                    let (policy, fb) = self.simple_cmp[i];
                    f.push(("policy", Val::S(policy)));
                    f.push(("fb", Val::Fb(fb)));
                }
                Tag::MctSel => {
                    let m = &self.mct_sel[i];
                    f.push(("policy", Val::S("mct")));
                    f.push(("pick", Val::S(&m.pick)));
                    f.push(("estimates", Val::Est(m.est)));
                    f.push(("cost_s", Val::F(m.cost_s)));
                    f.push(("work_s", Val::OF(m.work_s)));
                    f.push(("fallback", Val::B(m.fallback)));
                    f.push(("lookup_misses", Val::Miss(m.miss)));
                }
                Tag::AcoSel => {
                    let a = &self.aco_sel[i];
                    f.push(("policy", Val::S("aco")));
                    f.push(("pick", Val::S(&a.pick)));
                    f.push(("scores", Val::Sc(a.sc)));
                    f.push(("cost_s", Val::F(a.cost_s)));
                    f.push(("work_s", Val::OF(a.work_s)));
                    f.push(("fallback", Val::B(a.fallback)));
                }
                Tag::MctCmp => {
                    let m = &self.mct_cmp[i];
                    f.push(("policy", Val::S("mct")));
                    f.push(("pick", Val::S(&m.pick)));
                    f.push(("cost_s", Val::F(m.cost_s)));
                    f.push(("work_s", Val::OF(m.work_s)));
                    f.push(("t_work_s", Val::OF(m.t_work_s)));
                    f.push(("t_net_s", Val::OF(m.t_net_s)));
                    f.push(("ratio", Val::OF(m.ratio)));
                    f.push(("machine_f", Val::F(m.machine_f)));
                    f.push(("network_f", Val::F(m.network_f)));
                    f.push(("makespan_s", Val::F(m.makespan_s)));
                    f.push(("fb", Val::Fb(m.fb)));
                }
                Tag::AcoCmp => {
                    let a = &self.aco_cmp[i];
                    f.push(("policy", Val::S("aco")));
                    f.push(("pick", Val::S(&a.pick)));
                    f.push(("show", Val::S(&a.show)));
                    f.push(("cost_s", Val::F(a.cost_s)));
                    f.push(("actual_s", Val::OF(a.actual_s)));
                    f.push(("reward", Val::OF(a.reward)));
                    f.push(("tau", Val::OF(a.tau)));
                    f.push(("machine_f", Val::F(a.machine_f)));
                    f.push(("network_f", Val::F(a.network_f)));
                    f.push(("makespan_s", Val::F(a.makespan_s)));
                    f.push(("fb", Val::Fb(a.fb)));
                }
            }
            // serde_json's Map is a BTreeMap: keys in byte order
            f.sort_unstable_by_key(|(k, _)| *k);
            w.write_all(b"{")?;
            for (n, (k, v)) in f.iter().enumerate() {
                if n > 0 {
                    w.write_all(b",")?;
                }
                serde_json::to_writer(&mut *w, k)?;
                w.write_all(b":")?;
                self.val(w, v)?;
            }
            w.write_all(b"}\n")?;
        }
        self.recs.clear();
        self.json.clear();
        self.simple.clear();
        self.simple_cmp.clear();
        self.mct_sel.clear();
        self.est_site.clear();
        self.est_finish.clear();
        self.miss.clear();
        self.aco_sel.clear();
        self.sc_site.clear();
        self.sc_finish.clear();
        self.sc_tau.clear();
        self.sc_prob.clear();
        self.mct_cmp.clear();
        self.aco_cmp.clear();
        Ok(())
    }

    fn val<W: Write>(&self, w: &mut W, v: &Val) -> std::io::Result<()> {
        let j = |w: &mut W, x: &dyn erased::Ser| x.write(w);
        match v {
            Val::U(x) => j(w, x),
            Val::OU(x) => j(w, x),
            Val::F(x) => j(w, x),
            Val::OF(x) => j(w, x),
            Val::B(x) => j(w, x),
            Val::S(x) => j(w, x),
            Val::OS(x) => j(w, x),
            Val::Fb(fb) => write!(
                w,
                "{{\"t_asset\":{},\"t_net\":{},\"t_queue\":{},\"t_work\":{}}}",
                fb.t_asset, fb.t_net, fb.t_queue, fb.t_work
            ),
            Val::Est((s, n)) => {
                w.write_all(b"[")?;
                for k in *s as usize..(*s + *n) as usize {
                    if k > *s as usize {
                        w.write_all(b",")?;
                    }
                    w.write_all(b"{\"finish_s\":")?;
                    j(w, &self.est_finish[k])?;
                    w.write_all(b",\"site\":")?;
                    j(w, &&*self.est_site[k])?;
                    w.write_all(b"}")?;
                }
                w.write_all(b"]")
            }
            Val::Sc((s, n)) => {
                w.write_all(b"[")?;
                for k in *s as usize..(*s + *n) as usize {
                    if k > *s as usize {
                        w.write_all(b",")?;
                    }
                    w.write_all(b"{\"finish_s\":")?;
                    j(w, &self.sc_finish[k])?;
                    w.write_all(b",\"prob\":")?;
                    j(w, &self.sc_prob[k])?;
                    w.write_all(b",\"site\":")?;
                    j(w, &&*self.sc_site[k])?;
                    w.write_all(b",\"tau\":")?;
                    j(w, &self.sc_tau[k])?;
                    w.write_all(b"}")?;
                }
                w.write_all(b"]")
            }
            Val::Miss((s, n)) => {
                w.write_all(b"[")?;
                for k in *s as usize..(*s + *n) as usize {
                    if k > *s as usize {
                        w.write_all(b",")?;
                    }
                    j(w, &self.miss[k].as_str())?;
                }
                w.write_all(b"]")
            }
        }
    }
}

enum Val<'a> {
    U(u64),
    OU(Option<u64>),
    F(f64),
    OF(Option<f64>),
    B(bool),
    S(&'a str),
    OS(Option<&'a str>),
    Fb(TimesFeedback),
    Est(Range),
    Sc(Range),
    Miss(Range),
}

/// serde_json scalar writing behind one object-safe trait (same formatting as Value's Display).
mod erased {
    pub trait Ser {
        fn write(&self, w: &mut dyn std::io::Write) -> std::io::Result<()>;
    }
    impl<T: serde::Serialize> Ser for T {
        fn write(&self, w: &mut dyn std::io::Write) -> std::io::Result<()> {
            serde_json::to_writer(w, self).map_err(std::io::Error::other)
        }
    }
}

fn common_map(v: &mut serde_json::Map<String, serde_json::Value>, r: &Rec, names: &[String]) {
    v.insert("t_us".into(), r.t_us.into());
    v.insert("ev".into(), r.ev.into());
    v.insert("req".into(), r.req.into());
    if r.kind != JobKind::Real {
        v.insert("kind".into(), r.kind.name().into());
    }
    v.insert("site".into(), r.site.map(|s| names[s].clone()).into());
    v.insert("qlen".into(), r.qlen.into());
}
