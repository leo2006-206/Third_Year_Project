//! Seq CSV (from generate_request_seq.py / merge_seq.py), parsed by column NAME (merged seqs have
//! extra columns; timing_model.md sec 5). Open loop: request i arrives at main at t_ms.
//!
//! Memory (sim-scaleup 06, 12-15): the file is read line by line (no whole-file text, no table of
//! cell strings) and every distinct path is stored once (`Arc<str>`, shared by all requests on it):
//! a 10 h N = 512 seq has 3.5 M requests but only ~1.3 k distinct paths. Parsing rules and error
//! messages are the ones of `csvio::Table` (split_line, blank lines skipped, numbers via f64).

use crate::csvio::split_line;
use std::collections::HashSet;
use std::io::{BufRead, BufReader};
use std::path::Path;
use std::sync::Arc;

#[derive(Debug, Clone)]
pub struct SeqReq {
    pub idx: u64,
    pub t_ms: f64,
    /// Shared with every other request on the same path.
    pub path: Arc<str>,
    /// Sim-mode seqs only (D158 Q1): the client of the request.
    pub viewer_id: Option<u64>,
}

fn num(name: &str, row: usize, col: &str, s: &str) -> Result<f64, String> {
    s.trim()
        .parse()
        .map_err(|_| format!("{name}: row {row} column {col}: '{s}' is not a number"))
}

fn count(name: &str, row: usize, col: &str, s: &str) -> Result<u64, String> {
    let v = num(name, row, col, s)?;
    if v < 0.0 || v.fract() != 0.0 {
        return Err(format!(
            "{name}: row {row} column {col}: {v} is not a count"
        ));
    }
    Ok(v as u64)
}

pub fn read_seq(path: &Path) -> Result<Vec<SeqReq>, String> {
    let name = path.display().to_string();
    let file = std::fs::File::open(path).map_err(|e| format!("cannot read {name}: {e}"))?;
    let mut lines = BufReader::new(file).lines();
    let mut next_line = || -> Result<Option<String>, String> {
        for l in lines.by_ref() {
            let l = l.map_err(|e| format!("cannot read {name}: {e}"))?;
            if !l.trim().is_empty() {
                return Ok(Some(l));
            }
        }
        Ok(None)
    };
    let header = split_line(&next_line()?.ok_or(format!("{name}: empty"))?);
    let col = |c: &str| {
        header
            .iter()
            .position(|h| h == c)
            .ok_or_else(|| format!("{name}: no column '{c}'"))
    };
    let (c_idx, c_t, c_path) = (col("req_idx")?, col("t_ms")?, col("path")?);
    let c_viewer = col("viewer_id").ok();

    let mut paths: HashSet<Arc<str>> = HashSet::new();
    let mut out = Vec::new();
    let mut row = 0;
    while let Some(line) = next_line()? {
        let f = split_line(&line);
        if f.len() != header.len() {
            return Err(format!(
                "{name}: data line {} has {} fields, header has {}",
                row + 1,
                f.len(),
                header.len()
            ));
        }
        let p = f[c_path].trim();
        let shared = match paths.get(p) {
            Some(a) => a.clone(),
            None => {
                let a: Arc<str> = Arc::from(p);
                paths.insert(a.clone());
                a
            }
        };
        out.push(SeqReq {
            idx: count(&name, row, "req_idx", &f[c_idx])?,
            t_ms: num(&name, row, "t_ms", &f[c_t])?,
            path: shared,
            viewer_id: match c_viewer {
                Some(c) => Some(count(&name, row, "viewer_id", &f[c])?),
                None => None,
            },
        });
        row += 1;
    }
    out.shrink_to_fit();
    let mut seen = std::collections::HashSet::new();
    if let Some(r) = out.iter().find(|r| !seen.insert(r.idx)) {
        return Err(format!("{name}: duplicate req_idx {}", r.idx));
    }
    if out.is_empty() {
        return Err(format!("{name}: no requests"));
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn write(name: &str, text: &str) -> std::path::PathBuf {
        let d = std::env::temp_dir().join(format!("rust_sim_seq_{}_{name}", std::process::id()));
        std::fs::write(&d, text).unwrap();
        d
    }

    #[test]
    fn parses_by_name_and_shares_paths() {
        // extra column, blank line, CRLF, quoted path with a comma, path padding trimmed
        let p = write(
            "ok",
            "extra,req_idx,t_ms,path,viewer_id\r\nx,0,10, /a/b ,3\r\n\r\ny,1,20.0,/a/b,4\nz,2,30,\"/c,d\",3\n",
        );
        let r = read_seq(&p).unwrap();
        assert_eq!(r.len(), 3);
        assert_eq!(
            (r[0].idx, r[0].t_ms, &*r[0].path, r[0].viewer_id),
            (0, 10.0, "/a/b", Some(3))
        );
        assert_eq!((r[1].idx, r[1].t_ms, r[1].viewer_id), (1, 20.0, Some(4)));
        assert_eq!(&*r[2].path, "/c,d");
        assert!(
            Arc::ptr_eq(&r[0].path, &r[1].path),
            "same path must be one allocation"
        );
        assert!(!Arc::ptr_eq(&r[0].path, &r[2].path));
    }

    #[test]
    fn no_viewer_column_is_none() {
        let p = write("nov", "req_idx,t_ms,path\n0,0,/p\n");
        assert_eq!(read_seq(&p).unwrap()[0].viewer_id, None);
    }

    #[test]
    fn errors_match_the_table_reader() {
        let e = |n: &str, t: &str| read_seq(&write(n, t)).unwrap_err();
        assert!(e("nocol", "req_idx,path\n0,/p\n").ends_with("no column 't_ms'"));
        assert!(
            e("fields", "req_idx,t_ms,path\n0,1\n")
                .ends_with("data line 1 has 2 fields, header has 3")
        );
        assert!(e("dup", "req_idx,t_ms,path\n0,1,/p\n0,2,/q\n").ends_with("duplicate req_idx 0"));
        assert!(
            e("nan", "req_idx,t_ms,path\n0,x,/p\n")
                .ends_with("row 0 column t_ms: 'x' is not a number")
        );
        assert!(
            e("frac", "req_idx,t_ms,path\n1.5,0,/p\n")
                .ends_with("row 0 column req_idx: 1.5 is not a count")
        );
        assert!(e("none", "req_idx,t_ms,path\n\n").ends_with("no requests"));
        assert!(e("empty", "\n\n").ends_with("empty"));
    }
}
