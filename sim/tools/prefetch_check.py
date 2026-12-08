#!/usr/bin/env python3
"""prefetch_check: prefetch mechanism real vs sim per case (rust-sim-v2 ticket 06).

Real: main log [PREFETCH] lines (rust_server lib_segment.rs prefetch_task + main_server.rs serve_offload_coalesce):
  'issue' = issued, 'skip: cached' / 'skip: in flight', 'done', 'expire | R readers | outcome' (read = R > 0),
  'hit | .. | in flight' / '| held' = joins. Sim: resolved.toml prefetch_* counters, mean over seeds.
All as % of the run's requests (real: CSV rows; sim: requests).

Usage: python3 sim/tools/prefetch_check.py CASES   (run_cases.py cases.txt: tag | real glob | sim glob | setting)
"""
import glob, re, sys

KEYS = ['issued', 'skip_cached', 'skip_inflight', 'done', 'read', 'readers', 'join_inflight', 'join_held']


def real_counts(run_csv):
    n = sum(1 for _ in open(run_csv)) - 1
    log = open(run_csv[:-4] + '_main.log', errors='replace').read()
    c = dict.fromkeys(KEYS, 0)
    c['issued'] = len(re.findall(r'\[PREFETCH\] issue \|', log))
    c['skip_cached'] = len(re.findall(r'\[PREFETCH\] skip: cached', log))
    c['skip_inflight'] = len(re.findall(r'\[PREFETCH\] skip: in flight', log))
    c['done'] = len(re.findall(r'\[PREFETCH\] done \|', log))
    readers = [int(x) for x in re.findall(r'\[PREFETCH\] expire \| (\d+) readers', log)]
    c['read'] = sum(r > 0 for r in readers)
    c['readers'] = sum(readers)
    c['join_inflight'] = len(re.findall(r'\[PREFETCH\] hit \|[^|]*\| in flight', log))
    c['join_held'] = len(re.findall(r'\[PREFETCH\] hit \|[^|]*\| held', log))
    return n, c


def sim_counts(resolved):
    v = {}
    for line in open(resolved):
        m = re.match(r'(requests|prefetch_\w+) = "?(\d+)', line)
        if m:
            v[m[1]] = int(m[2])
    return v['requests'], {k: v.get(f'prefetch_{k}', 0) for k in KEYS}


def main():
    print(f'{"case":30s} ' + ' '.join(f'{k:>13s}' for k in KEYS) + '   (% of requests, real/sim)')
    tot = {k: [0.0, 0.0] for k in KEYS}
    n_case = 0
    for line in open(sys.argv[1]):
        tag, rg, sg, _ = [x.strip() for x in line.split('|')]
        real = [real_counts(f) for f in sorted(glob.glob(rg))]
        sims = [sim_counts(f[:-4] + '.resolved.toml') for f in sorted(glob.glob(sg))]
        if not any(c['issued'] for _, c in real) and not any(c['issued'] for _, c in sims):
            continue
        n_case += 1
        cells = []
        for k in KEYS:
            r = 100 * sum(c[k] for _, c in real) / sum(n for n, _ in real)
            s = 100 * sum(c[k] for _, c in sims) / sum(n for n, _ in sims)
            tot[k][0] += r
            tot[k][1] += s
            cells.append(f'{r:5.1f}/{s:5.1f}')
        print(f'{tag:30s} ' + ' '.join(f'{c:>13s}' for c in cells))
    if n_case:
        print(f'{"MEAN over " + str(n_case):30s} ' + ' '.join(f'{tot[k][0] / n_case:5.1f}/{tot[k][1] / n_case:5.1f}'.rjust(13) for k in KEYS))


if __name__ == '__main__':
    main()
