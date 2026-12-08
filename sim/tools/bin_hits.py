#!/usr/bin/env python3
"""bin_hits: per-bin segment cache counters, real vs sim (rust-sim-v2 ticket 03).

Real: main log '[CACHE] added .. to <bin>' lines = adds per bin; a hit (CSV worker 'cache') is charged to the bin of
the last add of its path logged before the hit (log time <= sched_ms + latency_ms). Sim: resolved.toml
segment_{hits,adds}_{lower,upper}, mean over seeds. Shares = % of requests.

Usage: python3 sim/tools/bin_hits.py CASES   (run_cases.py cases.txt: tag | real glob | sim glob | setting)
"""
import csv, glob, re, sys
from urllib.parse import unquote

ADD = re.compile(r'\[(\d+):(\d+):(\d+)\.(\d+)\]\s+\[CACHE\] added \d+ B to (lower|upper) .*\| (\S+)')


def real_counts(run_csv):
    adds, hist = {'lower': 0, 'upper': 0}, {}
    for line in open(run_csv[:-4] + '_main.log', errors='replace'):
        m = ADD.search(line)
        if m:
            h, mi, s, ms, b, path = m.groups()
            t = ((int(h) * 60 + int(mi)) * 60 + int(s)) * 1000 + int(ms)
            adds[b] += 1
            hist.setdefault(unquote(path), []).append((t, b))
    hits, n = {'lower': 0, 'upper': 0, '?': 0}, 0
    for r in csv.DictReader(open(run_csv)):
        n += 1
        if r['worker'] != 'cache':
            continue
        t = float(r['sched_ms']) + float(r['latency_ms'])
        before = [b for tt, b in hist.get(r['path'], []) if tt <= t]
        hits[before[-1] if before else '?'] += 1
    return n, hits, adds


def sim_counts(resolved):
    v = {}
    for line in open(resolved):
        m = re.match(r'(requests|segment_(?:hits|adds)_(?:lower|upper)) = "?(\d+)', line)
        if m:
            v[m[1]] = int(m[2])
    return v['requests'], {b: v[f'segment_hits_{b}'] for b in ('lower', 'upper')}, {b: v[f'segment_adds_{b}'] for b in ('lower', 'upper')}


def main():
    print(f'{"case":30s} {"hit lower r/s":>14s} {"hit upper r/s":>14s} {"add lower r/s":>14s} {"add upper r/s":>14s}  (% of requests)')
    for line in open(sys.argv[1]):
        tag, rg, sg, _ = [x.strip() for x in line.split('|')]
        real = [real_counts(f) for f in sorted(glob.glob(rg))]
        sims = [sim_counts(f[:-4] + '.resolved.toml') for f in sorted(glob.glob(sg))]
        if not real or not sims or 'hit_lower' in tag:
            continue

        def share(rows, i, b):
            return 100 * sum(r[i][b] for r in rows) / sum(r[0] for r in rows)

        cols = [f'{share(real, i, b):5.1f}/{share(sims, i, b):5.1f}' for i, b in ((1, 'lower'), (1, 'upper'), (2, 'lower'), (2, 'upper'))]
        unk = sum(r[1]['?'] for r in real)
        print(f'{tag:30s} ' + ' '.join(f'{c:>14s}' for c in cols) + (f'  ({unk} real hits with no add seen)' if unk else ''))


if __name__ == '__main__':
    main()
