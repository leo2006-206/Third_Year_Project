#!/usr/bin/env python3
"""site_axis: site-axis sweep driver + per-run / per-point summary (sim-scaleup ticket 05; D190, D199, D201, D202, D212).

Grid: profile testbed (cloud = ticket 02, later) x alpha 0.5 / 1.2 x length 600 / 3600 / 36000 s x N = 1 .. 512
x 11 LB policies x 3 seq seeds (2037-2039 -> sim seed 1-3, D212); feature set none, clients off, log off.
Seqs: sim/seq/scaleup_testbed/index.csv (scaleup_load.py seqs); sites: sim/setting/scaleup/testbed/rs_gpu_n<N>.toml.

One run (subcommand `one`, started by `run` under ulimit -v 12000000):
  sim -> <out>/<lb>_none_<i>.csv -> run_stats (ALL requests, no warm-up cut, D201) -> tfs pack --verify,
  sha256 of `tfs cat` == sha256 of the raw CSV -> raw deleted (D209 / D212) -> <lb>_none_<i>.summary.json (= done marker).
  Resume: a run with its summary.json is skipped; a run without one is redone from scratch.
Outputs: sim/fig/scaleup/<profile>/a<alpha>/L<len>/N<n>/<lb>_none_<i>.{csv.tfs,resolved.toml,summary.json}.
  read a CSV back: ~/.local/bin/tfs-g0.1 cat <file>.csv.tfs

Subcommands:
  run [--alphas ..] [--lens ..] [--ns ..] [--policies ..] [--seeds ..] [--jobs 8] [--dry]
  one --alpha A --len L --n N --policy P --seed S          (one run; used by `run`)
  summary [--out DIR]   -> runs.csv (one row per run) + points.csv (mean over seeds + 95 % t half-width) + text table
Per-run stats: latency of status-200 rows (mean / p50 / p90 / p99, s); n_504 / n_other; util = site busy (start -> site_free,
clipped to [0, L]) / (N x L); picks per site (sites never picked count 0): pick_cv = pstdev / mean, pick_max_over_mean;
little_ratio = time-average in system over [0, L] / (arrivals in [0, L] / L x mean time in system) (~1; drain after L lowers it).
"""
import argparse
import csv
import glob
import hashlib
import json
import math
import os
import resource
import statistics as st
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, '..', '..'))
SIM = os.path.join(REPO, 'target', 'release', 'sim')
TFS = os.path.expanduser('~/.local/bin/tfs-g0.1')
SEQ_ROOT = os.path.join(REPO, 'sim', 'seq', 'scaleup_testbed')
OUT_ROOT = os.path.join(REPO, 'sim', 'fig', 'scaleup')
POLICIES = ['rr', 'iwrr', 'esce', 'throttled', 'throttled2', 'mct', 'mct_lookup', 'mct_const', 'mct_const_flat',
            'aco', 'aco_const']
NS = [1, 2, 3, 4, 6, 8, 12, 16, 24, 32, 48, 64, 96, 128, 256, 512]  # + midpoints 3..96 (user 12-16)
LENS = [600, 3600, 36000]
ALPHAS = ['0.5', '1.2']
SEEDS = [2037, 2038, 2039]
MEM_CAP = 12_000_000 * 1024  # ulimit -v 12000000 (KiB)
T95 = {1: 12.706, 2: 4.303, 3: 3.182, 4: 2.776, 5: 2.571, 6: 2.447, 7: 2.365, 8: 2.306, 9: 2.262}
STATS = ['mean_s', 'p50_s', 'p90_s', 'p99_s', 'util', 'pick_cv', 'pick_max_over_mean', 'little_ratio', 'n_504',
         'n_other', 'n_req']


def run_stats(csv_path, n_sites, window_s):
    """Summary of one sim output CSV (see module doc)."""
    d = pd.read_csv(csv_path, usecols=['latency_ms', 'status', 'site', 'arrive_us', 'start_us', 'site_free_us',
                                       'done_us'], dtype={'site': str})
    ok = d['status'] == 200
    lat = d.loc[ok, 'latency_ms'].to_numpy(float) / 1000
    w_us = window_s * 1e6
    ran = d['start_us'].notna()
    busy = (np.minimum(d.loc[ran, 'site_free_us'], w_us) - np.minimum(d.loc[ran, 'start_us'], w_us)).clip(lower=0)
    picks = d.loc[d['site'].notna(), 'site'].value_counts().to_list()
    picks += [0] * (n_sites - len(picks))
    pm = st.mean(picks)
    arr, done = d['arrive_us'].to_numpy(float), d['done_us'].to_numpy(float)
    in_sys = (np.minimum(done, w_us) - np.minimum(arr, w_us)).clip(min=0).sum() / w_us
    lam = (arr < w_us).sum() / window_s
    w_mean = (done - arr).mean() / 1e6
    q = np.percentile(lat, [50, 90, 99]) if len(lat) else [float('nan')] * 3
    return {'n_req': int(len(d)), 'n_200': int(ok.sum()), 'n_504': int((d['status'] == 504).sum()),
            'n_other': int((~ok & (d['status'] != 504)).sum()),
            'mean_s': float(lat.mean()) if len(lat) else float('nan'),
            'p50_s': float(q[0]), 'p90_s': float(q[1]), 'p99_s': float(q[2]),
            'util': float(busy.sum() / (n_sites * w_us)),
            'pick_cv': float(st.pstdev(picks) / pm) if pm else float('nan'),
            'pick_max_over_mean': float(max(picks) / pm) if pm else float('nan'),
            'sites_used': int(sum(1 for p in picks if p)),
            'little_ratio': float(in_sys / (lam * w_mean)) if lam and w_mean else float('nan'),
            'makespan_s': float(done.max() / 1e6)}


def point_rows(runs):
    """Group runs by (profile, alpha, length, n, policy): mean over seeds + 95 % t half-width ('' for one seed)."""
    groups = {}
    for r in runs:
        groups.setdefault((r['profile'], str(r['alpha']), int(r['length']), int(r['n']), r['policy']), []).append(r)
    out = []
    for k in sorted(groups, key=lambda k: (k[0], float(k[1]), k[2], k[3], POLICIES.index(k[4]) if k[4] in POLICIES
                                          else 99)):
        rs = groups[k]
        row = dict(zip(['profile', 'alpha', 'length', 'n', 'policy'], k), n_seeds=len(rs))
        for s in STATS:
            xs = [float(r[s]) for r in rs if not math.isnan(float(r[s]))]
            row[s] = st.mean(xs) if xs else float('nan')
            row[s + '_ci'] = T95[len(xs) - 1] * st.stdev(xs) / math.sqrt(len(xs)) if len(xs) > 1 else ''
        out.append(row)
    return out


def paths(profile, alpha, length, n, policy, seed):
    i = SEEDS.index(seed) + 1
    d = os.path.join(OUT_ROOT, profile, f'a{alpha}', f'L{length}', f'N{n}')
    stem = os.path.join(d, f'{policy}_none_{i}')
    seq = os.path.join(SEQ_ROOT, f'a{alpha}', f'N{n}_L{length}_s{seed}', f'seq_a{alpha}.csv')
    return d, stem, seq, i


def sha256_file(p):
    h = hashlib.sha256()
    with open(p, 'rb') as f:
        for b in iter(lambda: f.read(1 << 22), b''):
            h.update(b)
    return h.hexdigest()


def one(alpha, length, n, policy, seed, profile='testbed'):
    """One run end to end (see module doc). Returns the summary dict."""
    d, stem, seq, i = paths(profile, alpha, length, n, policy, seed)
    csv_p, tfs_p, js = stem + '.csv', stem + '.csv.tfs', stem + '.summary.json'
    if os.path.exists(js):
        return json.load(open(js))
    os.makedirs(d, exist_ok=True)
    for p in (csv_p, tfs_p, js + '.tmp'):
        if os.path.exists(p):
            os.remove(p)
    setup = os.path.join(REPO, 'sim', 'setup', f'{policy}_none.toml')
    setting = os.path.join(REPO, 'sim', 'setting', 'scaleup', profile, f'rs_gpu_n{n}.toml')
    t0 = time.time()
    r = subprocess.run([SIM, '--setup', setup, '--setting', setting, '--seq', seq, '--seed', str(i), '--out', d,
                        '--log-level', 'off'], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    if r.returncode != 0:
        raise RuntimeError(f'sim failed ({r.returncode}) {stem}: {r.stderr[-500:]}')
    t_sim = time.time() - t0
    s = run_stats(csv_p, n, length)
    raw_sha, raw_bytes = sha256_file(csv_p), os.path.getsize(csv_p)
    subprocess.run([TFS, 'pack', csv_p, '-o', tfs_p, '--verify'], check=True, stdout=subprocess.DEVNULL)
    h = hashlib.sha256()
    with subprocess.Popen([TFS, 'cat', tfs_p], stdout=subprocess.PIPE) as p:
        for b in iter(lambda: p.stdout.read(1 << 22), b''):
            h.update(b)
    if p.returncode != 0 or h.hexdigest() != raw_sha:
        raise RuntimeError(f'tfs round trip mismatch {tfs_p}')
    os.remove(csv_p)
    s.update(profile=profile, alpha=alpha, length=length, n=n, policy=policy, seed=seed, sim_seed=i,
             csv_sha256=raw_sha, csv_bytes=raw_bytes, tfs_bytes=os.path.getsize(tfs_p), sim_s=round(t_sim, 2),
             total_s=round(time.time() - t0, 2))
    with open(js + '.tmp', 'w') as f:
        json.dump(s, f, indent=1, sort_keys=True)
    os.replace(js + '.tmp', js)
    return s


def _cap():
    resource.setrlimit(resource.RLIMIT_AS, (MEM_CAP, MEM_CAP))


def jobs_of(a):
    out = []
    for alpha in a.alphas:
        for length in a.lens:
            for n in a.ns:
                for p in a.policies:
                    for seed in a.seeds:
                        out.append((alpha, length, n, p, seed))
    return out


def cmd_run(a):
    jobs = jobs_of(a)
    todo = [j for j in jobs if not os.path.exists(paths('testbed', *j)[1] + '.summary.json')]
    # longest first: cost ~ requests (length x N) x policy weight (mct / aco grow with N)
    heavy = {'mct': 20, 'mct_lookup': 25, 'aco': 20, 'mct_const': 4, 'mct_const_flat': 4, 'aco_const': 5}
    todo.sort(key=lambda j: -j[1] * j[2] * (1 + heavy.get(j[3], 0) * j[2] / 512))
    print(f'{len(jobs)} runs, {len(jobs) - len(todo)} done, {len(todo)} to do, jobs {a.jobs}', flush=True)
    if a.dry or not todo:
        return
    fails = []

    def go(j):
        args = [sys.executable, os.path.abspath(__file__), 'one', '--alpha', j[0], '--len', str(j[1]), '--n',
                str(j[2]), '--policy', j[3], '--seed', str(j[4])]
        t = time.time()
        r = subprocess.run(args, preexec_fn=_cap, capture_output=True, text=True)
        tag = f'a{j[0]} L{j[1]} N{j[2]} {j[3]} s{j[4]}'
        if r.returncode:
            fails.append(tag)
            print(f'[{time.strftime("%H:%M:%S")}] FAIL {tag}: {r.stderr.strip()[-300:]}', flush=True)
        else:
            print(f'[{time.strftime("%H:%M:%S")}] ok {tag} {time.time() - t:.1f} s {r.stdout.strip()}', flush=True)

    with ThreadPoolExecutor(a.jobs) as ex:
        list(ex.map(go, todo))
    print(f'[{time.strftime("%H:%M:%S")}] RUN DONE: {len(todo) - len(fails)} ok, {len(fails)} FAIL', flush=True)


def cmd_one(a):
    s = one(a.alpha, a.len, a.n, a.policy, a.seed)
    print(f"mean {s['mean_s']:.2f} p99 {s['p99_s']:.2f} util {s['util']:.3f} 504 {s['n_504']} sim {s['sim_s']} s")


def cmd_summary(a):
    runs = [json.load(open(p)) for p in sorted(glob.glob(os.path.join(OUT_ROOT, '*', '*', '*', '*', '*.summary.json')))]
    os.makedirs(a.out, exist_ok=True)
    cols = ['profile', 'alpha', 'length', 'n', 'policy', 'seed', 'sim_seed'] + STATS + \
        ['n_200', 'sites_used', 'makespan_s', 'csv_bytes', 'tfs_bytes', 'sim_s', 'total_s']
    with open(os.path.join(a.out, 'runs.csv'), 'w', newline='') as f:
        w = csv.DictWriter(f, cols, extrasaction='ignore')
        w.writeheader()
        w.writerows(runs)
    pts = point_rows(runs)
    with open(os.path.join(a.out, 'points.csv'), 'w', newline='') as f:
        w = csv.DictWriter(f, list(pts[0]))
        w.writeheader()
        w.writerows(pts)
    print(f'{len(runs)} runs -> {len(pts)} points: {a.out}/runs.csv, points.csv')
    print('profile alpha len N policy seeds | mean_s +-ci | p50_s | p90_s | p99_s +-ci | util | pick_cv | 504 | little')
    for p in pts:
        ci = (lambda k: f"{p[k]:.2f}" if p[k] != '' else '-')
        print(f"{p['profile']} {p['alpha']} {p['length']} {p['n']} {p['policy']} {p['n_seeds']} | {p['mean_s']:.2f} "
              f"+-{ci('mean_s_ci')} | {p['p50_s']:.2f} | {p['p90_s']:.2f} | {p['p99_s']:.2f} +-{ci('p99_s_ci')} | "
              f"{p['util']:.3f} | {p['pick_cv']:.3f} | {p['n_504']:.1f} | {p['little_ratio']:.3f}")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest='cmd', required=True)
    r = sub.add_parser('run')
    r.add_argument('--alphas', nargs='+', default=ALPHAS)
    r.add_argument('--lens', nargs='+', type=int, default=LENS)
    r.add_argument('--ns', nargs='+', type=int, default=NS)
    r.add_argument('--policies', nargs='+', default=POLICIES)
    r.add_argument('--seeds', nargs='+', type=int, default=SEEDS)
    r.add_argument('--jobs', type=int, default=8)
    r.add_argument('--dry', action='store_true')
    o = sub.add_parser('one')
    o.add_argument('--alpha', required=True)
    o.add_argument('--len', type=int, required=True)
    o.add_argument('--n', type=int, required=True)
    o.add_argument('--policy', required=True, choices=POLICIES)
    o.add_argument('--seed', type=int, required=True, choices=SEEDS)
    s = sub.add_parser('summary')
    s.add_argument('--out', default=os.path.join(OUT_ROOT, 'summary'))
    a = ap.parse_args(argv)
    {'run': cmd_run, 'one': cmd_one, 'summary': cmd_summary}[a.cmd](a)


if __name__ == '__main__':
    main()
