#!/usr/bin/env python3
"""trace_compare: REAL run CSV vs SIM response CSV (rust-sim-v1 ticket 01 milestone; timing_model.md sec 4).

Latency mean / p50 / p90 / p99 (status 200 rows) + MECHANISM COUNTERS per site:
  busy share  = sum(asset + work + U) / run span      (U = net - (1.0 + 1.09) d, clipped at 0)
  site queue  = mean site-queue ms (queue_ms - wait_ms)
  queue len   = time-averaged number of jobs waiting at the site (site arrival -> start)
Real site arrival = send + wait + 1.0 d (send = sched + lag); sim uses its own columns.

Usage: python3 sim/tools/trace_compare.py REAL.csv SIM.csv SETTING.toml [--label L]   (one line per run + per-site table)
       python3 sim/tools/trace_compare.py --pairs FILE SETTING_DIR   (FILE lines: label real.csv sim.csv setting_name; summary table only)
"""
import argparse, re, sys
import numpy as np, pandas as pd

LEG_REQ, LEG_HEAD = 1.0, 1.09


def read_sites(setting_path):
    sites, cur = {}, None
    for line in open(setting_path):
        line = line.split('#')[0].strip()
        if line.startswith('[[site]]'):
            cur = {}
        elif cur is not None and '=' in line:
            k, v = [x.strip() for x in line.split('=', 1)]
            cur[k] = v.strip('"')
            if 'name' in cur and 'rtt_ms' in cur and 'addr' in cur:
                sites[cur['addr']] = (cur['name'], float(cur['rtt_ms']))
    return sites


# rows served without a site: cache hits, followers of a real leader / of a prefetch (v2 tickets 05 / 06)
NOSITE = ('cache', 'coalesce', 'prefetch')


def q_len(arr, start, span):
    """time-average number waiting: sum of waits / span"""
    return float(np.sum(np.maximum(start - arr, 0)) / span) if span > 0 else 0.0


def stats(df, sites, sim):
    d = df[(df.status == 200) & ~df.worker.isin(NOSITE)].copy()
    d['site'] = d.worker.map(lambda w: sites[w][0])
    d['d'] = d.worker.map(lambda w: sites[w][1])
    d['u'] = np.maximum(d.net_ms - (LEG_REQ + LEG_HEAD) * d.d, 0)
    d['busy'] = d.asset_ms + d.work_ms + d.u
    d['qsite'] = d.queue_ms - d.wait_ms
    if sim:
        arr, st = d.site_arrive_us / 1000, d.start_us / 1000
    else:
        arr = d.sched_ms + d.lag_ms + d.wait_ms + LEG_REQ * d.d
        st = arr + d.qsite
    d['arr'], d['st'] = arr, st
    t0 = (df.sched_ms + df.lag_ms).min()
    t1 = (df.sched_ms + df.lag_ms + df.latency_ms).max()
    span = t1 - t0
    lat = df[df.status == 200].latency_ms
    tot = dict(n=int((df.status == 200).sum()), n504=int((df.status != 200).sum()), mean=lat.mean(), p50=lat.quantile(.5),
               p90=lat.quantile(.9), p99=lat.quantile(.99), qsite=d.qsite.mean(), span_s=span / 1000)
    per = {}
    for s, g in d.groupby('site'):
        per[s] = dict(n=len(g), busy=g.busy.sum() / span, qsite=g.qsite.mean(), qlen=q_len(g.arr.values, g.st.values, span))
    return tot, per


def pct(a, b):
    return 100 * (b - a) / a if a else float('nan')


def compare(real_csv, sim_csv, setting, label, per_site=True):
    sites = read_sites(setting)
    rt, rp = stats(pd.read_csv(real_csv), sites, False)
    st, sp = stats(pd.read_csv(sim_csv), sites, True)
    row = dict(label=label, n=rt['n'], real_mean=rt['mean'] / 1000, sim_mean=st['mean'] / 1000, err_mean=pct(rt['mean'], st['mean']),
               err_p50=pct(rt['p50'], st['p50']), err_p90=pct(rt['p90'], st['p90']), err_p99=pct(rt['p99'], st['p99']),
               real_qsite=rt['qsite'] / 1000, sim_qsite=st['qsite'] / 1000, sim_504=st['n504'])
    if per_site:
        print(f'== {label}: real vs sim per site (busy share, mean site queue s, time-avg queue length)')
        for s in sorted(rp):
            r, m = rp[s], sp.get(s, dict(busy=0, qsite=0, qlen=0))
            print(f"  {s:5} n {r['n']:4}  busy {r['busy']:.3f} / {m['busy']:.3f}  qsite {r['qsite']/1000:6.2f} / {m['qsite']/1000:6.2f}"
                  f"  qlen {r['qlen']:.3f} / {m['qlen']:.3f}")
    return row


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('args', nargs='*')
    ap.add_argument('--label', default='run')
    ap.add_argument('--pairs')
    a = ap.parse_args()
    rows = []
    if a.pairs:
        setting_dir = a.args[0]
        for line in open(a.pairs):
            if line.strip() and not line.startswith('#'):
                label, real, sim, sname = line.split()
                rows.append(compare(real, sim, f'{setting_dir}/{sname}.toml', label, per_site=False))
    else:
        if len(a.args) != 3:
            sys.exit(__doc__)
        rows.append(compare(*a.args, a.label))
    t = pd.DataFrame(rows)
    print(t.to_string(index=False, float_format=lambda x: f'{x:.2f}'))


if __name__ == '__main__':
    main()
