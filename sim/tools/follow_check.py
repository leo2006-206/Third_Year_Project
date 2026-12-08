#!/usr/bin/env python3
"""follow_check: followers real vs sim per case (rust-sim-v2 tickets 05 / 06).

Followers = CSV rows with worker 'coalesce' (joined a real leader) or 'prefetch' (joined a prefetch). Real and sim
CSVs have the same worker column, so both sides are counted the same way. Per case: follower share (% of requests)
and mean follower latency (= wait for the leader + send), real / sim; sim = all seeds pooled.

Usage: python3 sim/tools/follow_check.py CASES   (run_cases.py cases.txt: tag | real glob | sim glob | setting)
"""
import csv, glob, sys


def counts(files):
    n, fol = 0, {'coalesce': [], 'prefetch': []}
    for f in files:
        for r in csv.DictReader(open(f)):
            n += 1
            if r['worker'] in fol:
                fol[r['worker']].append(float(r['latency_ms']))
    return n, fol


def main():
    print(f'{"case":30s} {"coal% r/s":>12s} {"coal lat ms r/s":>16s} {"pref% r/s":>12s} {"pref lat ms r/s":>16s}')
    tot = {}
    for line in open(sys.argv[1]):
        tag, rg, sg, _ = [x.strip() for x in line.split('|')]
        (nr, fr), (ns, fs) = counts(sorted(glob.glob(rg))), counts(sorted(glob.glob(sg)))
        if not (fr['coalesce'] or fr['prefetch'] or fs['coalesce'] or fs['prefetch']):
            continue
        cells = []
        for k in ('coalesce', 'prefetch'):
            mean = lambda v: sum(v) / len(v) if v else 0.0
            cells += [f'{100 * len(fr[k]) / nr:5.2f}/{100 * len(fs[k]) / ns:5.2f}', f'{mean(fr[k]):7.0f}/{mean(fs[k]):7.0f}']
            t = tot.setdefault(k, [0, 0, 0, 0])
            t[0] += len(fr[k]) / nr; t[1] += len(fs[k]) / ns; t[2] += 1
        print(f'{tag:30s} {cells[0]:>12s} {cells[1]:>16s} {cells[2]:>12s} {cells[3]:>16s}')
    for k, (r, s, n, _) in tot.items():
        if r or s:
            print(f'MEAN {k} share over {n} cases: real {100 * r / n:.2f} % sim {100 * s / n:.2f} %')


if __name__ == '__main__':
    main()
