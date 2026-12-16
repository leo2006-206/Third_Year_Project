#!/usr/bin/env python3
"""dag_nodes: the settings-DAG lattice (kb/specs/sim-dag/plan.md) - node definitions + their sim settings (ticket B1).

Settings (user 12-16): C = clients C1-C4 in the loop; D = data-centre RTT tiers 7 / 20 / 100 ms on 50 / 30 / 20 % of
sites; M = host machine factor 1.0 / 1.2 / 0.9 on 70 / 20 / 10 % of physical machines. Tiers go to sites by quota order
(site_list.quota_order: site k has the same tier for every N). Everything else = the D202 neutral baseline
(machine rs, coloc off, testbed profile). Node 'root' = the baseline itself (its settings are the committed
sim/setting/scaleup/testbed/rs_gpu_n<N>.toml; regenerating them here is byte-identical, see test_site_list).

Capacity (ticket B2): a node's capacity at N = sum over its sites of mu(class), class = (rtt_ms, factor); mu(class) =
1 / mean site busy per job (start -> site_free: asset + work + U) of ONE site of that class, measured exactly like
ticket 04's mu_1 (N = 1, mct none, 3600 s, the same 7 viewer rates 0.01..0.15 x 3 seeds of
temp/2026-12-14_scaleup04_capacity/sat/seq, sim seed = seed index, both alphas). Class (0, 1.0) = the baseline site.

Seqs (ticket B3): family = node without C (clients do not change site capacity: C -> root, CD -> D, CM -> M,
CDM -> DM). Family mu at N = MU_ROOT[alpha] x node_mu / mu(baseline class) = the ticket-04 mu_1 (0.2396 / 0.2366,
rounded as used for sim/seq/scaleup_testbed) scaled by the node's capacity ratio -> root reproduces the testbed seqs
byte for byte; k = ticket-04 K_ROOT (viewer behaviour, not sites); same generator seeds 2037-2039 = common random
numbers across nodes (same viewers, arrivals compressed by the node's capacity).

Usage: python3 sim/tools/dag_nodes.py settings [--nodes C D ...] [--ns 1 2 ...]
  -> sim/setting/scaleup/dag/<node>/n<N>.toml
       python3 sim/tools/dag_nodes.py capacity [--jobs 8]
  -> one-site class settings sim/setting/scaleup/dag/_class/r<rtt>_f<factor>.toml, runs in
     temp/2026-12-16_dag_b2/out/, table sim/seq/scaleup_dag/mu.csv (+ printed)
       python3 sim/tools/dag_nodes.py seqs [--families D M DM] [--ns ..] [--lens ..] [--out-root DIR] [--dry]
  -> sim/seq/scaleup_dag/<family>/{mu_n.csv, index.csv, a<A>/N<n>_L<len>_s<seed>/} (--out-root: <DIR>/<family>/)
"""
import argparse
import csv
import itertools
import os
import resource
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, '..', '..'))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import scaleup_load  # noqa: E402
import site_list  # noqa: E402

CLIENTS = 'sim/setting/clients/c1c4_research.toml'
DC = [(7.0, 0.5), (20.0, 0.3), (100.0, 0.2)]
FACTOR_MIX = [(1.0, 0.7), (1.2, 0.2), (0.9, 0.1)]
NS = [1, 2, 3, 4, 6, 8, 12, 16, 24, 32, 48, 64, 96, 128]
SETTINGS = 'CDM'
# lattice: every subset of C / D / M, in lattice order (root, singles, pairs, sink)
NODES = ['root'] + [''.join(c) for r in (1, 2, 3) for c in itertools.combinations(SETTINGS, r)]
SETTING_ROOT = os.path.join('sim', 'setting', 'scaleup', 'dag')
MU_CSV = os.path.join('sim', 'seq', 'scaleup_dag', 'mu.csv')
SAT_SEQ = os.path.join('temp', '2026-12-14_scaleup04_capacity', 'sat', 'seq')
CAP_OUT = os.path.join('temp', '2026-12-16_dag_b2', 'out')
SAT_VR = ['0.01', '0.02', '0.03', '0.04', '0.06', '0.09', '0.15']
SAT_SEEDS = [1, 2, 3]
ALPHAS = ['0.5', '1.2']
SIM = os.path.join('target', 'release', 'sim')
# ticket-04 load inputs exactly as used for sim/seq/scaleup_testbed (kb/project/simulation/scaleup.md SEQ SET)
MU_ROOT = {'0.5': 0.2396, '1.2': 0.2366}
K_ROOT = {'0.5': 8.0984, '1.2': 8.0794}
LENS = [600, 3600, 36000]
GEN_SEEDS = [2037, 2038, 2039]
SEQ_DAG = os.path.join('sim', 'seq', 'scaleup_dag')
FAMILIES = ['D', 'M', 'DM']
MEM_CAP = 12_000_000 * 1024


def setting_path(node, n):
    """Repo-relative setting of a node at N (root = the committed baseline file)."""
    if node == 'root':
        return os.path.join('sim', 'setting', 'scaleup', 'testbed', f'rs_gpu_n{n}.toml')
    return os.path.join(SETTING_ROOT, node, f'n{n}.toml')


def site_classes(node, n):
    """(rtt_ms, factor) of sites 1..n of a node (the same rule that writes its setting)."""
    rtt, fac = site_list.site_tiers(n, dc=DC if 'D' in node else None,
                                    factor_mix=FACTOR_MIX if 'M' in node else None)
    return [(float(r), float(f)) for r, f in zip(rtt, fac)]


def all_classes():
    return sorted({(r, f) for r in [0.0] + [x for x, _ in DC] for f, _ in FACTOR_MIX})


def node_mu(node, n, alpha, mu):
    """Mean per-site capacity (req/s) of a node at N: mean over its sites of mu[(alpha, rtt, factor)].
    viewer_rate(N) = 0.8 x N x node_mu / k keeps rho = 0.8 of the node's own capacity."""
    return sum(mu[(alpha, r, f)] for r, f in site_classes(node, n)) / n


def load_mu(path=MU_CSV):
    with open(path) as f:
        return {(r['alpha'], float(r['rtt_ms']), float(r['factor'])): float(r['mu']) for r in csv.DictReader(f)}


def seq_family(node):
    """Seq family of a node = the node without C (clients do not change site capacity)."""
    if node not in NODES:
        raise ValueError(f'unknown node {node!r}; expected one of {NODES}')
    return node.replace('C', '') or 'root'


def seq_root(node):
    fam = seq_family(node)
    return os.path.join('sim', 'seq', 'scaleup_testbed') if fam == 'root' else os.path.join(SEQ_DAG, fam)


def family_mu(node, n, alpha, mu):
    """Per-site mu for the node's seqs at N: ticket-04 MU_ROOT scaled by node_mu / baseline class mu (root = exact)."""
    fam = seq_family(node)
    if fam == 'root':
        return MU_ROOT[alpha]
    return MU_ROOT[alpha] * node_mu(fam, n, alpha, mu) / mu[(alpha, 0.0, 1.0)]


def seqs(families=FAMILIES, ns=NS, lens=LENS, out_root=SEQ_DAG, dry=False):
    """Write mu_n.csv + generate the seqs of each family (skips finished folders); returns {family: index rows}."""
    mu = load_mu()
    out = {}
    for fam in families:
        root = os.path.join(out_root, fam)
        os.makedirs(root, exist_ok=True)
        mu_n = {(a, n): family_mu(fam, n, a, mu) for a in ALPHAS for n in ns}
        with open(os.path.join(root, 'mu_n.csv'), 'w', newline='') as fh:
            w = csv.writer(fh)
            w.writerow(['alpha', 'n_sites', 'mu', 'mu_over_root'])
            for (a, n), m in sorted(mu_n.items(), key=lambda kv: (float(kv[0][0]), kv[0][1])):
                w.writerow([a, n, repr(m), f'{m / MU_ROOT[a]:.6f}'])
        out[fam] = scaleup_load.make_seqs(root, MU_ROOT, K_ROOT, ns, lens, GEN_SEEDS, dry=dry, mu_n=mu_n)
    return out


def class_setting(r, f):
    return os.path.join(SETTING_ROOT, '_class', f'r{r:g}_f{f:g}.toml')


def _cap():
    resource.setrlimit(resource.RLIMIT_AS, (MEM_CAP, MEM_CAP))


def capacity(jobs=8):
    """Run every (class, alpha, viewer rate, seed) one-site case (skip finished), write MU_CSV."""
    todo = []
    for r, f in all_classes():
        p = class_setting(r, f)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, 'w') as fh:
            fh.write(site_list.render_setting(n=1, rtt_ms=r, factor=f, name=f'dag_class_r{r:g}_f{f:g}'))
        for a in ALPHAS:
            for vr in SAT_VR:
                for sd in SAT_SEEDS:
                    o = os.path.join(CAP_OUT, f'r{r:g}_f{f:g}', f'vr{vr}_s{sd}_a{a}')
                    seq = os.path.join(SAT_SEQ, f'vr{vr}_s{sd}', f'seq_a{a}.csv')
                    if not os.path.exists(seq):
                        raise SystemExit(f'[Error] missing saturation seq {seq} (regenerate: '
                                         'temp/2026-12-14_scaleup04_capacity/sat/run_sat.sh)')
                    todo.append((r, f, a, o, seq, sd, p))

    def one(t):
        r, f, a, o, seq, sd, p = t
        out = os.path.join(o, f'mct_none_{sd}.csv')  # the sim names its output by --seed
        if not os.path.exists(out):
            os.makedirs(o, exist_ok=True)
            subprocess.run([SIM, '--setup', os.path.join('sim', 'setup', 'mct_none.toml'), '--setting', p,
                            '--seq', seq, '--seed', str(sd), '--out', o, '--log-level', 'off'],
                           check=True, stdout=subprocess.DEVNULL, preexec_fn=_cap)
        return t, out

    done = {}
    with ThreadPoolExecutor(jobs) as ex:
        for t, out in ex.map(one, todo):
            done.setdefault((t[2], t[0], t[1]), []).append(out)
    rows = []
    for (a, r, f), outs in sorted(done.items()):
        c = scaleup_load.capacity(outs, 3600)
        rows.append({'alpha': a, 'rtt_ms': r, 'factor': f, 'n_runs': c['n_runs'], 'n_jobs': c['n_jobs'],
                     'busy_s': round(c['busy_s'], 6), 'busy_ci': round(c['busy_ci'], 6), 'mu': round(c['mu_busy'], 6),
                     'mu_ci': round(c['mu_busy_ci'], 6), 'thru_sat': round(c['thru'], 6)})
    os.makedirs(os.path.dirname(MU_CSV), exist_ok=True)
    with open(MU_CSV, 'w', newline='') as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    return rows


def render(node, n):
    if node not in NODES:
        raise ValueError(f'unknown node {node!r}; expected one of {NODES}')
    name = f'scaleup_testbed_rs_gpu_n{n}' if node == 'root' else f'dag_{node}_n{n}'
    return site_list.render_setting(
        n=n, name=name,
        dc=DC if 'D' in node else None,
        factor_mix=FACTOR_MIX if 'M' in node else None,
        clients=CLIENTS if 'C' in node else None)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest='cmd', required=True)
    s = sub.add_parser('settings')
    s.add_argument('--nodes', nargs='+', default=[x for x in NODES if x != 'root'])
    s.add_argument('--ns', nargs='+', type=int, default=NS)
    c = sub.add_parser('capacity')
    c.add_argument('--jobs', type=int, default=8)
    q = sub.add_parser('seqs')
    q.add_argument('--families', nargs='+', default=FAMILIES, choices=['root'] + FAMILIES)
    q.add_argument('--ns', nargs='+', type=int, default=NS)
    q.add_argument('--lens', nargs='+', type=int, default=LENS)
    q.add_argument('--out-root', default=SEQ_DAG, help='write <DIR>/<family>/ (guard: root family into temp)')
    q.add_argument('--dry', action='store_true', help='mu_n + index only, no generation')
    a = ap.parse_args(argv)
    os.chdir(REPO)  # model paths in the settings are repo-relative
    if a.cmd == 'capacity':
        print('alpha rtt_ms factor runs jobs busy_s +-ci mu +-ci')
        for r in capacity(a.jobs):
            print(f"{r['alpha']} {r['rtt_ms']:g} {r['factor']:g} {r['n_runs']} {r['n_jobs']} {r['busy_s']:.4f} "
                  f"{r['busy_ci']:.4f} {r['mu']:.5f} {r['mu_ci']:.5f}")
        return
    if a.cmd == 'seqs':
        for fam, rows in seqs(a.families, a.ns, a.lens, a.out_root, a.dry).items():
            print(f'{fam}: {len(rows)} seqs -> {os.path.join(a.out_root, fam)}/')
        return
    for node in a.nodes:
        for n in a.ns:
            p = setting_path(node, n)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, 'w') as f:
                f.write(render(node, n))
    print(f'{len(a.nodes)} nodes x {len(a.ns)} N -> {SETTING_ROOT}/')


if __name__ == '__main__':
    main()
