#!/usr/bin/env python3
"""scaleup_load: one-site capacity, viewer rate per N and the seq set for the site axis (sim-scaleup ticket 04).

Load rule (D195, D197, D206): viewer_rate(N) = rho x N x mu_1 / k, rho = 0.8,
  mu_1 = one site's capacity in req/s = 1 / mean site busy time per job (busy = start_us -> site_free_us:
         asset + work + U; the body is sent after the site is free),
  k    = population-mean requests per viewer = n_requests / (viewer_rate x duration), pooled over generator runs.
Every job the site ran counts, also 504s (the client timed out but the site still did the work).

Subcommands:
  capacity --out-glob 'DIR/*/mct_none_*.csv' --window 3600 [--sat-only-from DIR-substring...]
      busy per job (mean, 95 % CI) -> mu_1; completions inside the window / window per run (saturation throughput).
  k --meta M1 [M2 ...] --alpha A        pooled requests per viewer from generator meta.csv files.
  seqs --root sim/seq/scaleup_testbed --mu A=MU ... --k A=K ... --n 1 2 4 .. --len 600 3600 --seeds 2037 2038 2039
       [--mu-n FILE]  (CSV alpha,n_sites,mu: per-N capacity of mixed sites, sim-dag B3)
      writes <root>/a<A>/N<n>_L<len>_s<seed>/{seq_a<A>.csv, seq_a<A>_viewers.csv, meta.csv} + <root>/index.csv (skips existing).
  util --csv OUT.csv --n-sites N --window W     measured site busy share (busy clipped to the window / (N x W)).
"""
import argparse
import csv
import glob
import math
import os
import statistics as st
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, '..', '..'))
GEN = os.path.join(REPO, 'servers_benchmark', 'generate_request_seq.py')
RHO = 0.8


def viewer_rate(n_sites, mu, k, rho=RHO):
    """Viewer arrivals per s that offer rho x N x mu req/s when a viewer makes k requests on average."""
    if n_sites < 1 or mu <= 0 or k <= 0:
        raise ValueError(f'viewer_rate: bad input n={n_sites} mu={mu} k={k}')
    return rho * n_sites * mu / k


def site_jobs(csv_path):
    """(site, start_s, free_s) for every job a site ran (rows with start_us)."""
    out = []
    with open(csv_path) as f:
        for r in csv.DictReader(f):
            if r['start_us']:
                out.append((r['site'], float(r['start_us']) / 1e6, float(r['site_free_us']) / 1e6))
    return out


def mean_ci(xs):
    """Mean and 95 % normal half-width (0 for one value)."""
    m = st.mean(xs)
    return m, (1.96 * st.stdev(xs) / math.sqrt(len(xs)) if len(xs) > 1 else 0.0)


def capacity(csv_paths, window_s):
    """mu_1 from busy per job (pooled) + per-run completions inside [0, window] / window."""
    busy, thru = [], []
    for p in csv_paths:
        jobs = site_jobs(p)
        busy += [b - a for _, a, b in jobs]
        thru.append(sum(1 for _, _, b in jobs if b <= window_s) / window_s)
    mb, cb = mean_ci(busy)
    mt, ct = mean_ci(thru)
    # delta method: CI of 1 / mean busy
    return {'n_jobs': len(busy), 'busy_s': mb, 'busy_ci': cb, 'mu_busy': 1 / mb, 'mu_busy_ci': cb / mb ** 2,
            'n_runs': len(thru), 'thru': mt, 'thru_ci': ct}


def utilisation(csv_path, n_sites, window_s):
    """Share of the N x window site time spent busy (jobs clipped to the window)."""
    busy = sum(max(0.0, min(b, window_s) - min(a, window_s)) for _, a, b in site_jobs(csv_path))
    return busy / (n_sites * window_s)


def pooled_k(meta_paths, alpha):
    """Requests per viewer pooled over generator runs: sum n_requests / sum (viewer_rate x duration)."""
    req = exposure = 0.0
    for p in meta_paths:
        with open(p) as f:
            for r in csv.DictReader(f):
                if float(r['alpha']) == float(alpha):
                    req += int(r['n_requests'])
                    exposure += float(r['viewer_rate_rps']) * float(r['duration_s'])
    if exposure == 0:
        raise SystemExit(f'[Error] no meta row for alpha {alpha}')
    return req / exposure


def seq_dir(root, alpha, n, length, seed):
    return os.path.join(root, f'a{alpha}', f'N{n}_L{length}_s{seed}')


def make_seqs(root, mus, ks, ns, lengths, seeds, dry=False, mu_n=None):
    """Generate every (alpha, N, length, seed) seq (skips a folder with meta.csv); rewrite index.csv.
    mu_n: optional {(alpha, N): mu} = per-N site capacity (sites differ, sim-dag B3); missing (alpha, N) -> mus[alpha]."""
    mu_n = mu_n or {}
    for a, _ in mu_n:
        if a not in mus:
            raise KeyError(f'mu_n has alpha {a!r} that is not generated ({sorted(mus)})')
    rows = []
    for alpha in sorted(mus):
        for n in ns:
            mu = mu_n.get((alpha, n), mus[alpha])
            vr = viewer_rate(n, mu, ks[alpha])
            for length in lengths:
                for seed in seeds:
                    d = seq_dir(root, alpha, n, length, seed)
                    meta = os.path.join(d, 'meta.csv')
                    if not dry and not os.path.exists(meta):
                        subprocess.run([sys.executable, GEN, '--mode', 'sim', '--viewer-rate', repr(vr),
                                        '--duration', str(length), '--seed', str(seed), '--alpha', str(alpha),
                                        '--out-dir', d], check=True, stdout=subprocess.DEVNULL)
                    m = next(csv.DictReader(open(meta))) if os.path.exists(meta) else {}
                    target = RHO * n * mu
                    got = float(m['lambda_req_rps']) if m else float('nan')
                    rows.append([alpha, n, length, seed, f'{vr:.6f}', f'{target:.4f}', m.get('n_requests', ''),
                                 f'{got:.4f}', f'{got / target:.3f}',
                                 os.path.relpath(os.path.join(d, f'seq_a{alpha}.csv'), REPO)])
    os.makedirs(root, exist_ok=True)
    index = os.path.join(root, 'index.csv')
    header = ['alpha', 'n_sites', 'duration_s', 'seed', 'viewer_rate_rps', 'target_req_rps', 'n_requests',
              'lambda_req_rps', 'offered_over_target', 'seq']
    merged = {}  # keep rows of earlier calls (other N / lengths); this call's rows win
    if os.path.exists(index):
        with open(index) as f:
            for r in csv.reader(f):
                if r and r[0] != 'alpha':
                    merged[(r[0], int(r[1]), int(r[2]), int(r[3]))] = r
    for r in rows:
        merged[(str(r[0]), int(r[1]), int(r[2]), int(r[3]))] = [str(x) for x in r]
    with open(index, 'w', newline='') as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(merged[k] for k in sorted(merged, key=lambda k: (float(k[0]), k[1], k[2], k[3])))
    return rows


def _kv(items):
    out = {}
    for it in items:
        a, v = it.split('=')
        out[a] = float(v)
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest='cmd', required=True)
    c = sub.add_parser('capacity')
    c.add_argument('--csv', nargs='+', required=True, help='sim output CSVs of one-site runs')
    c.add_argument('--window', type=float, required=True)
    kp = sub.add_parser('k')
    kp.add_argument('--meta', nargs='+', required=True)
    kp.add_argument('--alpha', required=True)
    s = sub.add_parser('seqs')
    s.add_argument('--root', required=True)
    s.add_argument('--mu', nargs='+', required=True, help='ALPHA=MU req/s')
    s.add_argument('--k', nargs='+', required=True, help='ALPHA=K requests per viewer')
    s.add_argument('--mu-n', help='CSV alpha,n_sites,mu: per-N capacity, overrides --mu at those (alpha, N)')
    s.add_argument('--n', nargs='+', type=int, required=True)
    s.add_argument('--len', nargs='+', type=int, required=True)
    s.add_argument('--seeds', nargs='+', type=int, required=True)
    s.add_argument('--dry', action='store_true', help='index only, no generation')
    u = sub.add_parser('util')
    u.add_argument('--csv', required=True)
    u.add_argument('--n-sites', type=int, required=True)
    u.add_argument('--window', type=float, required=True)
    a = ap.parse_args(argv)
    if a.cmd == 'capacity':
        r = capacity(sorted(set(p for g in a.csv for p in glob.glob(g))), a.window)
        print(f"jobs {r['n_jobs']} busy/job {r['busy_s']:.4f} +- {r['busy_ci']:.4f} s -> mu_1 {r['mu_busy']:.4f} "
              f"+- {r['mu_busy_ci']:.4f} req/s | runs {r['n_runs']} throughput {r['thru']:.4f} +- {r['thru_ci']:.4f} req/s")
    elif a.cmd == 'k':
        print(f'{pooled_k(a.meta, a.alpha):.4f}')
    elif a.cmd == 'seqs':
        mus, ks = _kv(a.mu), _kv(a.k)
        if set(mus) != set(ks):
            ap.error('--mu and --k need the same alphas')
        mu_n = {}
        if a.mu_n:
            with open(a.mu_n) as f:
                mu_n = {(r['alpha'], int(r['n_sites'])): float(r['mu']) for r in csv.DictReader(f)}
        for r in make_seqs(a.root, mus, ks, a.n, a.len, a.seeds, a.dry, mu_n):
            print(','.join(map(str, r)))
    else:
        print(f'{utilisation(a.csv, a.n_sites, a.window):.4f}')


if __name__ == '__main__':
    main()
