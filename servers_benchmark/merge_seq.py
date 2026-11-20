#!/usr/bin/env python3
"""
Merge request sequences into one higher-load sequence (load-scaling study, D129 / D130).

The first --part is the BASE set (e.g. servers_benchmark/sequences = seed 2037 at rho 0.8, already replayed);
each further --part is a PARTNER set from another seed (rho 0.8 or 0.4). For every (alpha, case) present in
all parts, the requests are interleaved by t_ms and renumbered, so the merged load ~ sum of the parts' loads
and the BASE requests appear unchanged (same t_ms, same path) inside the merged file.
Two independent viewer populations superposed = one population arriving at the summed rate.

Usage:
  servers_benchmark/merge_seq.py --out-dir servers_benchmark/sequences/load1.6/seed2037 \
      --part servers_benchmark/sequences --part servers_benchmark/sequences/seed2043

Outputs (--out-dir):
  seq_a<alpha>_case<n>.csv  req_idx, t_ms, path (what seq_bench reads) + src (part index, 0 = base), src_idx
                            (req_idx in that part) -> join a merged run back to the base run per request
  meta.csv                  per (alpha, case): parts, requests per part, load_est = sum of the parts' real_rho
                            (each against the capacity under its OWN window mix -> an estimate, not refitted)
Ties in t_ms keep part order (base first). Parts must have the same window length (checked via max t_ms).
"""
import argparse
import csv
import re
import sys
from pathlib import Path

SEQ_RE = re.compile(r"seq_a([0-9.]+)_case(\d+)\.csv")


def read_meta(part: Path) -> dict:
    """[Dishonest I/O] meta.csv of a sequence set -> {(alpha, case_name): row}."""
    with open(part / "meta.csv", newline="") as f:
        return {(r["alpha"], r["cluster"]): r for r in csv.DictReader(f)}


def read_seq(path: Path) -> list[dict]:
    """[Dishonest I/O] One replay sequence (req_idx, t_ms, path)."""
    with open(path, newline="") as f:
        return list(csv.DictReader(f))


def merge(parts: list[list[dict]]) -> list[list]:
    """[Honest] Interleave the parts by t_ms (stable: base first on ties) and renumber req_idx."""
    tagged = [(int(r["t_ms"]), src, int(r["req_idx"]), r["path"]) for src, rows in enumerate(parts) for r in rows]
    tagged.sort(key=lambda x: (x[0], x[1], x[2]))
    return [[i, t, path, src, idx] for i, (t, src, idx, path) in enumerate(tagged)]


def main():
    ap = argparse.ArgumentParser(description="merge sequence sets into a higher-load set")
    ap.add_argument("--part", type=Path, action="append", required=True,
                    help="sequence set folder (with meta.csv); first = base, rest = partners")
    ap.add_argument("--out-dir", type=Path, required=True)
    args = ap.parse_args()
    if len(args.part) < 2:
        ap.error("need a base and at least one partner --part")
    if any(args.out_dir.resolve() == p.resolve() for p in args.part):
        ap.error("--out-dir must not be one of the parts")

    metas = [read_meta(p) for p in args.part]
    names = sorted(set.intersection(*({f.name for f in p.glob("seq_a*_case*.csv") if SEQ_RE.fullmatch(f.name)}
                                      for p in args.part)))
    if not names:
        sys.exit("[Error] no seq_a<alpha>_case<n>.csv common to all parts")
    args.out_dir.mkdir(parents=True, exist_ok=True)
    meta_rows = []
    for name in names:
        alpha, case = SEQ_RE.fullmatch(name).groups()
        key = (alpha, f"case{case}")
        parts = [read_seq(p / name) for p in args.part]
        ends = [max(int(r["t_ms"]) for r in rows) for rows in parts]
        if max(ends) > 1.1 * min(ends) + 10_000:
            sys.exit(f"[Error] {name}: window lengths differ (last t_ms {ends}) - parts must share --duration")
        rhos = [float(m[key]["real_rho"]) for m in metas]
        merged = merge(parts)
        with open(args.out_dir / name, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["req_idx", "t_ms", "path", "src", "src_idx"])
            w.writerows(merged)
        meta_rows.append([alpha, f"case{case}", " + ".join(str(p) for p in args.part),
                          " + ".join(str(len(r)) for r in parts), len(merged),
                          " + ".join(f"{x:.3f}" for x in rhos), f"{sum(rhos):.3f}"])
        print(f"{name}: {' + '.join(str(len(r)) for r in parts)} = {len(merged)} requests, "
              f"load_est {' + '.join(f'{x:.3f}' for x in rhos)} = {sum(rhos):.3f}")
    with open(args.out_dir / "meta.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["alpha", "cluster", "parts", "n_per_part", "n_total", "real_rho_per_part", "load_est"])
        w.writerows(meta_rows)
    print(f"[Done] merged sequences written to {args.out_dir}")


if __name__ == "__main__":
    main()
