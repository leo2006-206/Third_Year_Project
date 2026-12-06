//! Minimal CSV reading / writing (RFC 4180 quotes), columns by NAME (prototype lesson:
//! merged seqs have extra columns -> never parse by position; timing_model.md sec 5).

use std::path::Path;

/// Split one CSV line into fields (double quotes, "" = escaped quote).
pub fn split_line(line: &str) -> Vec<String> {
    let mut out = vec![];
    let mut cur = String::new();
    let mut quoted = false;
    let mut chars = line.chars().peekable();
    while let Some(c) = chars.next() {
        match (c, quoted) {
            ('"', true) if chars.peek() == Some(&'"') => {
                cur.push('"');
                chars.next();
            }
            ('"', _) => quoted = !quoted,
            (',', false) => out.push(std::mem::take(&mut cur)),
            _ => cur.push(c),
        }
    }
    out.push(cur);
    out
}

/// Quote a field only if it needs it.
pub fn field(s: &str) -> String {
    if s.contains([',', '"', '\n']) {
        format!("\"{}\"", s.replace('"', "\"\""))
    } else {
        s.to_string()
    }
}

/// A whole CSV in memory (run CSVs are <= a few thousand rows).
pub struct Table {
    pub name: String,
    pub header: Vec<String>,
    pub rows: Vec<Vec<String>>,
}

impl Table {
    pub fn read(path: &Path) -> Result<Table, String> {
        let text = std::fs::read_to_string(path)
            .map_err(|e| format!("cannot read {}: {e}", path.display()))?;
        let mut lines = text.lines().filter(|l| !l.trim().is_empty());
        let header = split_line(lines.next().ok_or(format!("{}: empty", path.display()))?);
        let rows: Vec<Vec<String>> = lines.map(split_line).collect();
        for (i, r) in rows.iter().enumerate() {
            if r.len() != header.len() {
                return Err(format!(
                    "{}: data line {} has {} fields, header has {}",
                    path.display(),
                    i + 1,
                    r.len(),
                    header.len()
                ));
            }
        }
        Ok(Table {
            name: path.display().to_string(),
            header,
            rows,
        })
    }

    pub fn col(&self, name: &str) -> Result<usize, String> {
        self.header
            .iter()
            .position(|h| h == name)
            .ok_or_else(|| format!("{}: no column '{name}'", self.name))
    }

    pub fn str(&self, row: usize, name: &str) -> Result<&str, String> {
        Ok(&self.rows[row][self.col(name)?])
    }

    pub fn f64(&self, row: usize, name: &str) -> Result<f64, String> {
        let s = self.str(row, name)?;
        s.trim().parse().map_err(|_| {
            format!(
                "{}: row {row} column {name}: '{s}' is not a number",
                self.name
            )
        })
    }

    pub fn u64(&self, row: usize, name: &str) -> Result<u64, String> {
        let v = self.f64(row, name)?;
        if v < 0.0 || v.fract() != 0.0 {
            return Err(format!(
                "{}: row {row} column {name}: {v} is not a count",
                self.name
            ));
        }
        Ok(v as u64)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn quotes_and_empty_fields() {
        assert_eq!(
            split_line("a,,\"b,c\",\"x\"\"y\""),
            vec!["a", "", "b,c", "x\"y"]
        );
        assert_eq!(field("b,c"), "\"b,c\"");
        assert_eq!(field("plain"), "plain");
    }
}
