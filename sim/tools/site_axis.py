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

Settings DAG (kb/specs/sim-dag/plan.md, ticket B4): --node NAME (dag_nodes.NODES) -> setting
dag_nodes.setting_path, seq dag_nodes.seq_root (C nodes reuse the seqs of the node without C), out
sim/fig/scaleup/dag/<node>/a<alpha>/L<len>/N<n>/; node 'root' = the testbed sweep above (same files, nothing rerun).
With clients ([clients], C nodes) latency = client_ms (end to end), srv_* = server-side latency_ms; without clients
both are latency_ms. summary --dag -> sim/fig/scaleup/dag/summary/{runs,points}.csv with a node column
(root rows = testbed runs at the DAG N <= 128).

Feature sets (launcher H95, ticket F1): --features LABEL (FEATURE_SETS, default none) -> setup
sim/setup/<policy>_<LABEL>.toml, output <policy>_<LABEL>_<i>.*, same seqs (CRN) and sites as feature none; node root
with a feature set writes to sim/fig/scaleup/dag/root/.. (the testbed sweep dir stays features none). Feature runs add to
summary.json: features, the [run] counters of resolved.toml (feature_counters) and util_all = util + pushed prefetch
jobs' busy time (prefetch_busy_s; .prefetch.csv is tfs-packed like the CSV). summary --dag --with-features ->
sim/fig/scaleup/dag/summary_feat/ with a features column (feature none rows included); plain --dag stays none only.

Subcommands:
  run [--node NAME] [--alphas ..] [--lens ..] [--ns ..] [--policies ..] [--seeds ..] [--jobs 8] [--dry]
  one --alpha A --len L --n N --policy P --seed S          (one run; used by `run`)
  summary [--dag] [--out DIR]   -> runs.csv (one row per run) + points.csv (mean over seeds + 95 % t half-width) + text table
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

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import dag_nodes  # noqa: E402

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
# real labels (stat/sitefix/..): S = segment cache 100 MiB lfu at main (fixed for every N, user 12-16 08:3x),
# A = asset cache 50 MiB lfu per site, C = coalescing, P = prefetch (window 30 s, hold 30 s); setups from real2sim.py
FEATURE_SETS = ['none', 'SlfuAlfu', 'SlfuAlfuP', 'SlfuAlfuC', 'SlfuAlfuCP']
COUNTERS = ['segment_hits', 'segment_adds', 'asset_file_hits', 'asset_file_misses', 'coalesce_leads',
            'coalesce_followers', 'pushed_jobs', 'prefetch_read', 'prefetch_readers', 'requests']
FEAT_STATS = ['util_all', 'seg_hit_share', 'asset_file_hit', 'coalesce_followers', 'pushed_jobs', 'prefetch_readers']
MEM_CAP = 12_000_000 * 1024  # ulimit -v 12000000 (KiB)
T95 = {1: 12.706, 2: 4.303, 3: 3.182, 4: 2.776, 5: 2.571, 6: 2.447, 7: 2.365, 8: 2.306, 9: 2.262}
STATS = ['mean_s', 'p50_s', 'p90_s', 'p99_s', 'util', 'pick_cv', 'pick_max_over_mean', 'little_ratio', 'n_504',
         'n_other', 'n_req']
DAG_STATS = STATS[:4] + ['srv_mean_s', 'srv_p99_s'] + STATS[4:]  # + server-side latency (C nodes differ)


def run_stats(csv_path, n_sites, window_s):
    """Summary of one sim output CSV (see module doc)."""
    cols = ['latency_ms', 'status', 'site', 'arrive_us', 'start_us', 'site_free_us', 'done_us']
    has_client = 'client_ms' in pd.read_csv(csv_path, nrows=0).columns
    d = pd.read_csv(csv_path, usecols=cols + (['client_ms'] if has_client else []), dtype={'site': str})
    ok = d['status'] == 200
    srv = d.loc[ok, 'latency_ms'].to_numpy(float) / 1000
    lat = d.loc[ok, 'client_ms'].to_numpy(float) / 1000 if has_client else srv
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
            'srv_mean_s': float(srv.mean()) if len(srv) else float('nan'),
            'srv_p99_s': float(np.percentile(srv, 99)) if len(srv) else float('nan'),
            'util': float(busy.sum() / (n_sites * w_us)),
            'pick_cv': float(st.pstdev(picks) / pm) if pm else float('nan'),
            'pick_max_over_mean': float(max(picks) / pm) if pm else float('nan'),
            'sites_used': int(sum(1 for p in picks if p)),
            'little_ratio': float(in_sys / (lam * w_mean)) if lam and w_mean else float('nan'),
            'makespan_s': float(done.max() / 1e6)}


def feature_counters(resolved_toml):
    """[run] counters of a sim resolved.toml (missing = 0) + seg_hit_share (hits / requests) and asset_file_hit
    (hits / (hits + misses); nan when the asset cache is off)."""
    import tomllib
    with open(resolved_toml, 'rb') as f:
        run = tomllib.load(f).get('run', {})
    c = {k: int(run.get(k, 0)) for k in COUNTERS}
    c['seg_hit_share'] = c['segment_hits'] / c['requests'] if c['requests'] else float('nan')
    fa = c['asset_file_hits'] + c['asset_file_misses']
    c['asset_file_hit'] = c['asset_file_hits'] / fa if fa else float('nan')
    return c


def prefetch_busy_s(prefetch_csv, window_s):
    """Site busy seconds of pushed prefetch jobs inside [0, window]: start = select + queue, busy = asset + work."""
    d = pd.read_csv(prefetch_csv, usecols=['select_ms', 'queue_ms', 'asset_ms', 'work_ms'])
    start = (d['select_ms'] + d['queue_ms']).to_numpy(float) / 1000
    free = start + (d['asset_ms'] + d['work_ms']).to_numpy(float) / 1000
    return float((np.minimum(free, window_s) - np.minimum(start, window_s)).clip(min=0).sum())


def point_rows(runs, stats=STATS, by_node=None):
    """by_node None = group by 'node' when a run has it; False = never (old sweep summary); True = always."""
    """Group runs by (profile, alpha, length, n, policy): mean over seeds + 95 % t half-width ('' for one seed)."""
    groups = {}
    for r in runs:
        node = None if by_node is False else r.get('node')
        groups.setdefault((node, r.get('features'), r['profile'], str(r['alpha']), int(r['length']), int(r['n']),
                           r['policy']), []).append(r)
    order = {x: i for i, x in enumerate(dag_nodes.NODES)}
    out = []
    for k in sorted(groups, key=lambda k: (order.get(k[0], -1), FEATURE_SETS.index(k[1]) if k[1] else -1, k[2],
                                          float(k[3]), k[4], k[5], POLICIES.index(k[6]) if k[6] in POLICIES else 99)):
        rs = groups[k]
        row = {'node': k[0]} if (by_node is True or (by_node is None and k[0] is not None)) else {}  # old sweep summaries have no node column
        if k[1] is not None:  # feature-set summary only (summary --dag --with-features)
            row['features'] = k[1]
        row.update(zip(['profile', 'alpha', 'length', 'n', 'policy'], k[2:]), n_seeds=len(rs))
        for s in stats:
            xs = [float(r[s]) for r in rs if s in r and not math.isnan(float(r[s]))]
            row[s] = st.mean(xs) if xs else float('nan')
            row[s + '_ci'] = T95[len(xs) - 1] * st.stdev(xs) / math.sqrt(len(xs)) if len(xs) > 1 else ''
        out.append(row)
    return out


def paths(profile, alpha, length, n, policy, seed, node=None, features='none'):
    """(out dir, output stem, seq, sim seed, setting) of one run; node None / 'root' = the testbed sweep
    (root with a feature set: same seqs / sites, output under dag/root/)."""
    i = SEEDS.index(seed) + 1
    if node in (None, 'root'):
        d = os.path.join(OUT_ROOT, profile, f'a{alpha}', f'L{length}', f'N{n}')
        if features != 'none':
            if profile != 'testbed':
                raise ValueError('feature sets run on the testbed-profile DAG only')
            d = os.path.join(OUT_ROOT, 'dag', 'root', f'a{alpha}', f'L{length}', f'N{n}')
        seq_root = SEQ_ROOT
        setting = os.path.join(REPO, 'sim', 'setting', 'scaleup', profile, f'rs_gpu_n{n}.toml')
    else:
        if profile != 'testbed':
            raise ValueError('the settings DAG is testbed-profile only')
        d = os.path.join(OUT_ROOT, 'dag', node, f'a{alpha}', f'L{length}', f'N{n}')
        seq_root = os.path.join(REPO, dag_nodes.seq_root(node))
        setting = os.path.join(REPO, dag_nodes.setting_path(node, n))
    stem = os.path.join(d, f'{policy}_{features}_{i}')
    seq = os.path.join(seq_root, f'a{alpha}', f'N{n}_L{length}_s{seed}', f'seq_a{alpha}.csv')
    return d, stem, seq, i, setting


def sha256_file(p):
    h = hashlib.sha256()
    with open(p, 'rb') as f:
        for b in iter(lambda: f.read(1 << 22), b''):
            h.update(b)
    return h.hexdigest()


def tfs_pack_verified(raw):
    """tfs pack raw -> raw.tfs, check sha256(tfs cat) == sha256(raw), delete raw. Returns (sha, raw bytes, tfs path)."""
    raw_sha, raw_bytes, tfs_p = sha256_file(raw), os.path.getsize(raw), raw + '.tfs'
    subprocess.run([TFS, 'pack', raw, '-o', tfs_p, '--verify'], check=True, stdout=subprocess.DEVNULL)
    h = hashlib.sha256()
    with subprocess.Popen([TFS, 'cat', tfs_p], stdout=subprocess.PIPE) as p:
        for b in iter(lambda: p.stdout.read(1 << 22), b''):
            h.update(b)
    if p.returncode != 0 or h.hexdigest() != raw_sha:
        raise RuntimeError(f'tfs round trip mismatch {tfs_p}')
    os.remove(raw)
    return raw_sha, raw_bytes, tfs_p


def one(alpha, length, n, policy, seed, profile='testbed', node=None, features='none'):
    """One run end to end (see module doc). Returns the summary dict."""
    d, stem, seq, i, setting = paths(profile, alpha, length, n, policy, seed, node, features)
    csv_p, tfs_p, js = stem + '.csv', stem + '.csv.tfs', stem + '.summary.json'
    if os.path.exists(js):
        return json.load(open(js))
    os.makedirs(d, exist_ok=True)
    pf_p = stem + '.prefetch.csv'
    for p in (csv_p, tfs_p, js + '.tmp', pf_p, pf_p + '.tfs'):
        if os.path.exists(p):
            os.remove(p)
    setup = os.path.join(REPO, 'sim', 'setup', f'{policy}_{features}.toml')
    t0 = time.time()
    r = subprocess.run([SIM, '--setup', setup, '--setting', setting, '--seq', seq, '--seed', str(i), '--out', d,
                        '--log-level', 'off'], cwd=REPO, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    if r.returncode != 0:
        raise RuntimeError(f'sim failed ({r.returncode}) {stem}: {r.stderr[-500:]}')
    t_sim = time.time() - t0
    s = run_stats(csv_p, n, length)
    if features != 'none':
        s.update(feature_counters(stem + '.resolved.toml'), features=features)
        pf_busy = prefetch_busy_s(pf_p, length) if os.path.exists(pf_p) else 0.0
        s['util_all'] = s['util'] + pf_busy / (n * length)
        if os.path.exists(pf_p):
            s['prefetch_sha256'] = tfs_pack_verified(pf_p)[0]
    raw_sha, raw_bytes, _ = tfs_pack_verified(csv_p)
    if node not in (None, 'root') or features != 'none':  # root none runs ARE the testbed sweep: keep them pre-B4 shaped
        s['node'] = node or 'root'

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
    todo = [j for j in jobs if not os.path.exists(paths('testbed', *j, node=a.node, features=a.features)[1]
                                                    + '.summary.json')]
    # longest first: cost ~ requests (length x N) x policy weight (mct / aco grow with N)
    heavy = {'mct': 20, 'mct_lookup': 25, 'aco': 20, 'mct_const': 4, 'mct_const_flat': 4, 'aco_const': 5}
    todo.sort(key=lambda j: -j[1] * j[2] * (1 + heavy.get(j[3], 0) * j[2] / 512))
    print(f'{len(jobs)} runs, {len(jobs) - len(todo)} done, {len(todo)} to do, jobs {a.jobs}', flush=True)
    if a.dry or not todo:
        return
    fails = []

    def go(j):
        args = [sys.executable, os.path.abspath(__file__), 'one', '--alpha', j[0], '--len', str(j[1]), '--n',
                str(j[2]), '--policy', j[3], '--seed', str(j[4])] + (['--node', a.node] if a.node else []) + \
            (['--features', a.features] if a.features != 'none' else [])
        t = time.time()
        r = subprocess.run(args, preexec_fn=_cap, capture_output=True, text=True)
        tag = f'{a.node + " " if a.node else ""}{a.features + " " if a.features != "none" else ""}a{j[0]} L{j[1]} N{j[2]} {j[3]} s{j[4]}'
        if r.returncode:
            fails.append(tag)
            print(f'[{time.strftime("%H:%M:%S")}] FAIL {tag}: {r.stderr.strip()[-300:]}', flush=True)
        else:
            print(f'[{time.strftime("%H:%M:%S")}] ok {tag} {time.time() - t:.1f} s {r.stdout.strip()}', flush=True)

    with ThreadPoolExecutor(a.jobs) as ex:
        list(ex.map(go, todo))
    print(f'[{time.strftime("%H:%M:%S")}] RUN DONE: {len(todo) - len(fails)} ok, {len(fails)} FAIL', flush=True)


def cmd_one(a):
    s = one(a.alpha, a.len, a.n, a.policy, a.seed, node=a.node, features=a.features)
    print(f"mean {s['mean_s']:.2f} p99 {s['p99_s']:.2f} util {s['util']:.3f} 504 {s['n_504']} sim {s['sim_s']} s")


def cmd_summary(a):
    if a.dag:
        runs = []
        for p in sorted(glob.glob(os.path.join(OUT_ROOT, 'testbed', '*', '*', '*', '*.summary.json'))):
            r = json.load(open(p))
            if int(r['n']) in dag_nodes.NS:  # no clients: server latency = end to end (pre-B4 runs lack srv_*)
                runs.append(dict(r, node='root', srv_mean_s=r.get('srv_mean_s', r['mean_s']),
                                 srv_p99_s=r.get('srv_p99_s', r['p99_s'])))
        runs += [json.load(open(p)) for p in
                 sorted(glob.glob(os.path.join(OUT_ROOT, 'dag', '*', '*', '*', '*', '*.summary.json')))]
        if a.with_features:
            runs = [dict(r, features=r.get('features', 'none')) for r in runs]
        else:  # plain DAG summary = feature none only (unchanged by the feature runs)
            runs = [r for r in runs if r.get('features', 'none') == 'none']
        out = a.out or os.path.join(OUT_ROOT, 'dag', 'summary_feat' if a.with_features else 'summary')
    else:
        runs = [json.load(open(p)) for p in
                sorted(glob.glob(os.path.join(OUT_ROOT, '*', '*', '*', '*', '*.summary.json')))]
        out = a.out or os.path.join(OUT_ROOT, 'summary')
    a.out = out
    os.makedirs(a.out, exist_ok=True)
    feat = a.dag and a.with_features
    stats = (DAG_STATS + FEAT_STATS if feat else DAG_STATS) if a.dag else STATS
    cols = (['node'] if a.dag else []) + (['features'] if feat else []) + \
        ['profile', 'alpha', 'length', 'n', 'policy', 'seed', 'sim_seed'] + stats + \
        ['n_200', 'sites_used', 'makespan_s', 'csv_bytes', 'tfs_bytes', 'sim_s', 'total_s'] + \
        ([c for c in COUNTERS if c not in FEAT_STATS] if feat else [])
    with open(os.path.join(a.out, 'runs.csv'), 'w', newline='') as f:
        w = csv.DictWriter(f, cols, extrasaction='ignore')
        w.writeheader()
        w.writerows(runs)
    pts = point_rows(runs, stats, by_node=a.dag)
    if not pts:
        raise SystemExit(f'[Error] no summary.json found under {OUT_ROOT}')
    with open(os.path.join(a.out, 'points.csv'), 'w', newline='') as f:
        w = csv.DictWriter(f, list(pts[0]))
        w.writeheader()
        w.writerows(pts)
    print(f'{len(runs)} runs -> {len(pts)} points: {a.out}/runs.csv, points.csv')
    print(('node ' if a.dag else '') + ('features ' if feat else '') + 'profile alpha len N policy seeds | mean_s +-ci | p50_s | p90_s | p99_s +-ci | util | pick_cv | 504 | little')
    for p in pts:
        ci = (lambda k: f"{p[k]:.2f}" if p[k] != '' else '-')
        print(f"{p['node'] + ' ' if 'node' in p else ''}{p['features'] + ' ' if 'features' in p else ''}{p['profile']} {p['alpha']} {p['length']} {p['n']} {p['policy']} {p['n_seeds']} | {p['mean_s']:.2f} "
              f"+-{ci('mean_s_ci')} | {p['p50_s']:.2f} | {p['p90_s']:.2f} | {p['p99_s']:.2f} +-{ci('p99_s_ci')} | "
              f"{p['util']:.3f} | {p['pick_cv']:.3f} | {p['n_504']:.1f} | {p['little_ratio']:.3f}")


def resolve(a):
    """Fill run defaults that depend on --node: the DAG grid stops at N 128 (dag_nodes.NS)."""
    if getattr(a, 'ns', 'x') is None:
        a.ns = dag_nodes.NS if a.node else NS
    return a


def build_parser():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest='cmd', required=True)
    r = sub.add_parser('run')
    r.add_argument('--node', choices=dag_nodes.NODES, help='settings-DAG node (B4); default = the testbed sweep')
    r.add_argument('--alphas', nargs='+', default=ALPHAS)
    r.add_argument('--lens', nargs='+', type=int, default=LENS)
    r.add_argument('--ns', nargs='+', type=int, default=None, help='default: NS, or dag_nodes.NS with --node')
    r.add_argument('--policies', nargs='+', default=POLICIES)
    r.add_argument('--seeds', nargs='+', type=int, default=SEEDS)
    r.add_argument('--jobs', type=int, default=8)
    r.add_argument('--dry', action='store_true')
    r.add_argument('--features', choices=FEATURE_SETS, default='none', help='feature set (F1); default none')
    o = sub.add_parser('one')
    o.add_argument('--node', choices=dag_nodes.NODES)
    o.add_argument('--alpha', required=True)
    o.add_argument('--len', type=int, required=True)
    o.add_argument('--n', type=int, required=True)
    o.add_argument('--policy', required=True, choices=POLICIES)
    o.add_argument('--seed', type=int, required=True, choices=SEEDS)
    o.add_argument('--features', choices=FEATURE_SETS, default='none')
    s = sub.add_parser('summary')
    s.add_argument('--out', default=None, help='default sim/fig/scaleup/summary (or dag/summary with --dag)')
    s.add_argument('--dag', action='store_true', help='settings-DAG summary with a node column')
    s.add_argument('--with-features', action='store_true',
                   help='with --dag: all feature sets + a features column -> dag/summary_feat/')
    return ap


def main(argv=None):
    a = resolve(build_parser().parse_args(argv))
    {'run': cmd_run, 'one': cmd_one, 'summary': cmd_summary}[a.cmd](a)


if __name__ == '__main__':
    main()
