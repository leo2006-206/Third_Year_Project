//! Seq CSV (from generate_request_seq.py / merge_seq.py), parsed by column NAME (merged seqs have
//! extra columns; timing_model.md sec 5). Open loop: request i arrives at main at t_ms.

use crate::csvio::Table;
use std::path::Path;

#[derive(Debug, Clone)]
pub struct SeqReq {
    pub idx: u64,
    pub t_ms: f64,
    pub path: String,
    /// Sim-mode seqs only (D158 Q1): the client of the request.
    pub viewer_id: Option<u64>,
}

pub fn read_seq(path: &Path) -> Result<Vec<SeqReq>, String> {
    let t = Table::read(path)?;
    for c in ["req_idx", "t_ms", "path"] {
        t.col(c)?;
    }
    let has_viewer = t.col("viewer_id").is_ok();
    let mut out = Vec::with_capacity(t.rows.len());
    for r in 0..t.rows.len() {
        out.push(SeqReq {
            idx: t.u64(r, "req_idx")?,
            t_ms: t.f64(r, "t_ms")?,
            path: t.str(r, "path")?.trim().to_string(),
            viewer_id: if has_viewer {
                Some(t.u64(r, "viewer_id")?)
            } else {
                None
            },
        });
    }
    let mut seen = std::collections::HashSet::new();
    if let Some(r) = out.iter().find(|r| !seen.insert(r.idx)) {
        return Err(format!("{}: duplicate req_idx {}", path.display(), r.idx));
    }
    if out.is_empty() {
        return Err(format!("{}: no requests", path.display()));
    }
    Ok(out)
}
