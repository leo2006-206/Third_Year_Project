#!/usr/bin/env python3
"""psc_check: PSC mechanism counters, REAL main logs vs SIM resolved.toml (rust-sim-v2 ticket 09).

Per case of a run_cases cases.txt (tag | real glob | sim glob | setting) whose setup has PSC on:
real = mean over the real runs of the '[PSC] ...' line counts in <run>_main.log; sim = mean over the
seeds of the psc_* counters in <run>.resolved.toml. Counters: create (pair rendered), stored (sub in
the store), rebuild, plain by reason (not popular / not heavy / creating / no cost), sub evicted,
failed (create / rebuild failed; sim: 0, only the cap fails a job).

Usage: python3 sim/tools/psc_check.py CASES.txt [--out FILE]
"""
import argparse, glob, re, sys

KEYS = ['create', 'stored', 'rebuild', 'plain_not_popular', 'plain_not_heavy', 'plain_creating', 'plain_no_cost',
        'sub_evicted', 'failed']
REAL_RE = {
    'create': r'\[PSC\] create k=',
    'stored': r'\[PSC\] stored ',
    'rebuild': r'\[PSC\] rebuild k=',
    'plain_not_popular': r'\[PSC\] plain \| not popular \|',
    'plain_not_heavy': r'\[PSC\] plain \| not heavy \|',
    'plain_creating': r'\[PSC\] plain \| creating \|',
    'plain_no_cost': r'\[PSC\] plain \| no cost \|',
    'sub_evicted': r'\[PSC\] plain \| sub (evicted|read failed)',
    'failed': r'\[PSC\] (create|rebuild) failed|\[PSC\] create: no sub|\[PSC\] store failed',
}


def real_counts(csv_path):
    c = dict.fromkeys(KEYS, 0)
    pats = {k: re.compile(v) for k, v in REAL_RE.items()}
    with open(csv_path[:-4] + '_main.log', errors='replace') as f:
        for line in f:
            if '[PSC]' not in line:
                continue
            for k, p in pats.items():
                if p.search(line):
                    c[k] += 1
    return c


def sim_counts(csv_path):
    text = open(csv_path[:-4] + '.resolved.toml').read()
    def v(k):
        m = re.search(rf'(?m)^psc_{k} = "?(\d+)"?$', text)
        return int(m[1]) if m else None
    c = {k: v(k) for k in KEYS if k != 'failed'}
    c['failed'] = (v('store_failed') or 0)
    return c


def mean(rows):
    return {k: sum(r[k] for r in rows) / len(rows) for k in KEYS} if rows else None


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('cases')
    ap.add_argument('--out')
    a = ap.parse_args()
    short = {'create': 'create', 'stored': 'stored', 'rebuild': 'rebuild', 'plain_not_popular': 'n_pop',
             'plain_not_heavy': 'n_heavy', 'plain_creating': 'creating', 'plain_no_cost': 'no_cost',
             'sub_evicted': 'evicted', 'failed': 'failed'}
    lines = [f'{"case":<34}' + ''.join(f'{short[k]:>17}' for k in KEYS), f'{"":<34}' + ''.join(f'{"real/sim":>17}' for k in KEYS)]
    tot_r, tot_s = dict.fromkeys(KEYS, 0.0), dict.fromkeys(KEYS, 0.0)
    for line in open(a.cases):
        if not line.strip():
            continue
        tag, rg, sg, _ = [x.strip() for x in line.split('|')]
        real = sorted(glob.glob(rg))
        sims = sorted(glob.glob(sg))
        if not real or 'PSC' not in rg:
            continue
        r = mean([real_counts(p) for p in real])
        s = mean([c for c in (sim_counts(p) for p in sims) if c['create'] is not None])
        if s is None:
            sys.exit(f'{tag}: no sim resolved.toml with psc counters ({sg})')
        for k in KEYS:
            tot_r[k] += r[k]
            tot_s[k] += s[k]
        lines.append(f'{tag:<34}' + ''.join(f'{r[k]:>8.1f}/{s[k]:<8.1f}' for k in KEYS))
    lines.append(f'{"TOTAL":<34}' + ''.join(f'{tot_r[k]:>8.0f}/{tot_s[k]:<8.0f}' for k in KEYS))
    out = '\n'.join(lines) + '\n'
    if a.out:
        open(a.out, 'w').write(out)
    print(out, end='')


if __name__ == '__main__':
    main()
