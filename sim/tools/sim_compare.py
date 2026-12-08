#!/usr/bin/env python3
"""sim_compare: REAL runs (1..n) vs SAMPLED sim runs (N seeds) per case (rust-sim-v1 ticket 04c; D148 Q23).

Per case: latency mean / p50 / p90 / p99 (real = mean over real runs, sim = mean over seeds; error %), and
MECHANISM COUNTERS (trace_compare.stats): site queue mean, per-site busy share, time-averaged queue length, LB pick
share (max abs difference over sites, points). Sim spread = sd of the mean over seeds.

Usage: python3 sim/tools/sim_compare.py CASES [--per-site]
  CASES lines: label | real glob | sim glob | setting.toml   (setting = any setting with the sites' addr / rtt)
"""
import argparse, glob, os, sys
from concurrent.futures import ProcessPoolExecutor
import numpy as np, pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from trace_compare import NOSITE, read_sites, stats  # noqa: E402

KEYS = ['mean', 'p50', 'p90', 'p99']


def agg(files, sites, sim):
    tots, pers, picks = [], [], []
    for f in files:
        d = pd.read_csv(f)
        t, p = stats(d, sites, sim)
        # main wait of requests that went to the LB (followers wait for a leader, not the LB; v1: same rows)
        t['wait'] = d[(d.status == 200) & ~d.worker.isin(('coalesce', 'prefetch'))].wait_ms.mean()
        t['hit'] = (d.worker == 'cache').mean()
        tots.append(t)
        pers.append(p)
        ok = d[(d.status == 200) & ~d.worker.isin(NOSITE)]
        picks.append(ok.worker.map(lambda w: sites[w][0]).value_counts(normalize=True))
    tot = pd.DataFrame(tots)
    per = {}
    for s in sorted({s for p in pers for s in p}):
        per[s] = {k: np.mean([p.get(s, {}).get(k, 0.0) for p in pers]) for k in ('busy', 'qsite', 'qlen')}
        per[s]['pick'] = np.mean([pk.get(s, 0.0) for pk in picks])
    return tot, per


def pct(a, b):
    return 100 * (b - a) / a if a else float('nan')


def eval_case(item):
    label, rg, sg, setting = item
    rf, sf = sorted(glob.glob(rg)), sorted(glob.glob(sg))
    if not rf or not sf:
        return (None, None, None, f'{label}: missing files (real {len(rf)}, sim {len(sf)})')
    sites = read_sites(setting)
    rt, rp = agg(rf, sites, False)
    st, sp = agg(sf, sites, True)
    r, s = rt.mean(), st.mean()
    row = dict(case=label, n_real=len(rf), n_sim=len(sf), real_mean_s=r['mean'] / 1000)
    for k in KEYS:
        row[f'{k}%'] = pct(r[k], s[k])
    row['sim_sd%'] = 100 * st['mean'].std() / s['mean'] if len(sf) > 1 else float('nan')
    row['wait_s r/s'] = f"{r['wait'] / 1000:.1f}/{s['wait'] / 1000:.1f}"
    row['qsite%'] = pct(r['qsite'], s['qsite'])
    row['busy%'] = pct(sum(v['busy'] for v in rp.values()), sum(sp.get(k, {}).get('busy', 0) for k in rp))
    row['qlen%'] = pct(sum(v['qlen'] for v in rp.values()), sum(sp.get(k, {}).get('qlen', 0) for k in rp))
    row['pick_pt'] = 100 * max(abs(rp[k]['pick'] - sp.get(k, {}).get('pick', 0)) for k in rp)
    row['hit% r/s'] = f"{100 * r['hit']:.1f}/{100 * s['hit']:.1f}"
    row['504 r/s'] = f"{r['n504']:.0f}/{s['n504']:.1f}"
    return (row, rp, sp, None)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('cases')
    ap.add_argument('--per-site', action='store_true')
    ap.add_argument('--jobs', type=int, default=1, help='parallel worker processes (default: 1)')
    a = ap.parse_args()
    items = []
    for line in open(a.cases):
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        items.append(tuple(x.strip() for x in line.split('|')))
    if a.jobs > 1 and len(items) > 1:
        with ProcessPoolExecutor(a.jobs) as ex:
            results = list(ex.map(eval_case, items))
    else:
        results = [eval_case(it) for it in items]
    rows = []
    for row, rp, sp, err in results:
        if err:
            print(err, file=sys.stderr)
            continue
        rows.append(row)
        if a.per_site:
            print(f"-- {row['case']}: site  busy real/sim  qsite s real/sim  qlen real/sim  pick % real/sim")
            for k in rp:
                q = sp.get(k, {})
                print(f"   {k:6} {rp[k]['busy']:.3f}/{q.get('busy', 0):.3f}  {rp[k]['qsite']/1000:6.2f}/{q.get('qsite', 0)/1000:6.2f}"
                      f"  {rp[k]['qlen']:.2f}/{q.get('qlen', 0):.2f}  {100*rp[k]['pick']:.1f}/{100*q.get('pick', 0):.1f}")
    df = pd.DataFrame(rows)
    pd.set_option('display.width', 250)
    pd.set_option('display.max_columns', 30)
    print(df.to_string(index=False, float_format=lambda x: f'{x:+.1f}' if abs(x) < 1000 else f'{x:.0f}'))
    if len(df):
        print('MEAN |err|: ' + ' '.join(f"{k} {df[k].abs().mean():.1f}" for k in ['mean%', 'p50%', 'p90%', 'p99%', 'qsite%', 'busy%', 'qlen%']))


if __name__ == '__main__':
    main()
