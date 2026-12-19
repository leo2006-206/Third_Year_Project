#!/usr/bin/env python3
"""site_axis_plot: site-axis curves from site_axis.py summary/points.csv (sim-scaleup ticket 05, story 10-11).

One figure per metric (mean / p50 / p90 / p99 latency, site utilisation, LB pick spread). Grid: rows = run length
(10 min / 1 h / 10 h), columns = Zipf alpha 0.5 | 1.2; x = N sites (log2), lines = the 11 LB policies (STYLE colours of
stat/latency_plot.py; dashed = no cost model, the hatched bars there). Absolute curves: mean over seeds, no whisker
(seed load noise +-20 % at small N swamps policy gaps; CI in stdout / points.csv). PAIRED figures site_axis_ratio_<stat>:
policy / mct on the SAME seq + sim seed (common random numbers), mean over seeds with a 95 % t whisker.
Profile = testbed only until ticket 02 (cloud) exists: the cloud column is not drawn.
Latency axes are LOG (N = 1 sits ~10x above large N), ticks as plain numbers 1 2 5 10 20 ...; utilisation / spread linear.
CLI rule (plot.md): every plotted value is printed to stdout (table per metric).
Usage: python3 sim/tools/site_axis_plot.py [--points sim/fig/scaleup/summary/points.csv] [--out sim/fig/scaleup/summary/fig]
       [--split]  per-length slide figures only (mean + p99, p50 + p90; mct_const left out; 'experiment' wording)
"""
import argparse
import csv
import math
import os
import statistics as st
import textwrap

import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.ticker import FuncFormatter, LogLocator, NullFormatter  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, '..', '..'))
SUM = os.path.join(REPO, 'sim', 'fig', 'scaleup', 'summary')
# colour by family (stat/latency_plot.py STYLE; iwrr = its iwrr331 colour), dashed = no cost model
STYLE = {'rr': ('#8a8984', '-'), 'iwrr': ('#5c5b57', '-'), 'esce': ('#0e7d55', '-'), 'throttled': ('#1baf7a', '-'),
         'throttled2': ('#6fd3ab', '-'), 'aco': ('#eb6834', '-'), 'aco_const': ('#f2a07c', '--'),
         'mct': ('#104281', '-'), 'mct_lookup': ('#2a78d6', '-'), 'mct_const': ('#6da7ec', '--'),
         'mct_const_flat': ('#9ec5f4', '--')}
ORDER = ['rr', 'iwrr', 'esce', 'throttled', 'throttled2', 'aco', 'aco_const', 'mct', 'mct_lookup', 'mct_const',
         'mct_const_flat']
METRICS = [('mean_s', 'mean latency (s)', True), ('p50_s', 'p50 latency (s)', True),
           ('p90_s', 'p90 latency (s)', True), ('p99_s', 'p99 latency (s)', True),
           ('util', 'site utilisation (busy share)', False), ('pick_cv', 'LB pick spread (CV of jobs per site)', False)]
LEN_NAME = {600: '10 min', 3600: '1 h', 36000: '10 h'}
SURF, INK, MUTED, GRID = '#fcfcfb', '#3b3a37', '#52514e', '#e4e3df'
VALIDITY = ('Validity: per-site model validated on 6 sites / 2 hosts (testbed, D184); N > 6 = extrapolation of LB + queue '
            'mechanics; identical neutral sites (RTT 0, factor 1, no co-location, D202); main server has no queue; '
            '6-show catalogue; clients off (D199). rr = iwrr here (identical sites = equal weights): lines overlap.')


def load(p):
    rows = list(csv.DictReader(open(p)))
    for r in rows:
        r['length'], r['n'] = int(r['length']), int(r['n'])
    return rows


def plain(v, _pos=None):
    """Tick label as a plain number: 0.5, 2, 10, 200 (no 10^k)."""
    return f'{v:g}' if v < 1e6 else f'{v:,.0f}'


def plot_metric(rows, key, label, logy, out, whisker=False, title=None, note=''):
    alphas = sorted({r['alpha'] for r in rows}, key=float)
    lens = sorted({r['length'] for r in rows})
    fig, axes = plt.subplots(len(lens), len(alphas), figsize=(18, 4.2 * len(lens) + 1.4), squeeze=False,
                             facecolor=SURF)
    fig.subplots_adjust(left=0.06, right=0.99, top=1 - 1.15 / (4.2 * len(lens) + 1.4), bottom=0.9 / (4.2 * len(lens)
                        + 1.4), hspace=0.32, wspace=0.12)
    print(f'## {key} ({label}); cells = value +- 95 % CI over seeds (n seeds)')
    for i, L in enumerate(lens):
        for j, a in enumerate(alphas):
            ax = axes[i][j]
            ax.set_facecolor(SURF)
            sub = [r for r in rows if r['length'] == L and r['alpha'] == a]
            ns = sorted({r['n'] for r in sub})
            print(f'# {LEN_NAME.get(L, L)} alpha {a} | policy | ' + ' '.join(f'N{n}' for n in ns))
            for p in ORDER:
                pr = sorted((r for r in sub if r['policy'] == p), key=lambda r: r['n'])
                if not pr:
                    continue
                x = [r['n'] for r in pr]
                y = [float(r[key]) for r in pr]
                e = [float(r[key + '_ci']) if r[key + '_ci'] else 0.0 for r in pr]
                c, ls = STYLE[p]
                if whisker:
                    ax.errorbar(x, y, yerr=e, color=c, ls=ls, lw=1.8, marker='o', ms=3.5, capsize=2, elinewidth=0.8,
                                label=p)
                else:
                    ax.plot(x, y, color=c, ls=ls, lw=1.8, marker='o', ms=3.5, label=p)
                print(f'  {p} | ' + ' '.join(f'{v:.3g}+-{ci:.2g}({r["n_seeds"]})' for v, ci, r in zip(y, e, pr)))
            ax.set_xscale('log', base=2)
            ax.set_xticks(ns)
            ax.set_xticklabels([str(n) for n in ns])
            if logy:
                ax.set_yscale('log')
                # plain numbers (2, 5, 10, 20 ...) instead of 10^1 (user 12-16)
                ax.yaxis.set_major_locator(LogLocator(base=10, subs=(1, 2, 5)))
                ax.yaxis.set_major_formatter(FuncFormatter(plain))
                ax.yaxis.set_minor_formatter(NullFormatter())
            ax.set_title(f'{LEN_NAME.get(L, L)} run, Zipf alpha {a}', color=INK, fontsize=12)
            ax.set_xlabel('N offload sites (load 0.8 x N x one-site capacity)', color=MUTED)
            ax.set_ylabel(label, color=MUTED)
            ax.grid(color=GRID, lw=0.8)
            for s in ('top', 'right'):
                ax.spines[s].set_visible(False)
            ax.tick_params(colors=MUTED)
    h, lab = axes[0][0].get_legend_handles_labels()
    fig.legend(h, lab, loc='upper center', ncol=len(lab), frameon=False, fontsize=10.5,
               bbox_to_anchor=(0.5, 1 - 0.55 / (4.2 * len(lens) + 1.4)))
    if logy is None:
        for ax in axes.flat:
            ax.axhline(1.0, color=INK, lw=0.9, ls=':')
    fig.suptitle(title or f'Site axis (testbed profile): {label} vs number of sites, per LB policy', color=INK, fontsize=14,
                 y=1 - 0.12 / (4.2 * len(lens) + 1.4))
    foot = VALIDITY + ' ' + note + ' Dashed = no cost model; ' + ('log y.' if logy else 'linear y.')
    fig.text(0.06, 0.12 / (4.2 * len(lens) + 1.4), '\n'.join(textwrap.wrap(foot, 230)), color=MUTED, fontsize=9.5,
             va='bottom')
    fig.savefig(out, dpi=100, facecolor=SURF)
    plt.close(fig)
    print(f'plot -> {out}')


def paired(runs, key, base='mct'):
    """policy / base on the same (profile, alpha, length, n, seed); mean over seeds + 95 % t half-width -> point rows."""
    t95 = {1: 12.706, 2: 4.303, 3: 3.182, 4: 2.776}
    ref = {(r['alpha'], r['length'], r['n'], r['seed']): float(r[key]) for r in runs if r['policy'] == base}
    g = {}
    for r in runs:
        k = (r['alpha'], r['length'], r['n'], r['seed'])
        if k in ref and ref[k] > 0 and not math.isnan(float(r[key])):
            g.setdefault((r['alpha'], r['length'], r['n'], r['policy']), []).append(float(r[key]) / ref[k])
    out = []
    for (a, L, n, p), xs in g.items():
        ci = t95[len(xs) - 1] * st.stdev(xs) / math.sqrt(len(xs)) if len(xs) > 1 else 0.0
        out.append({'alpha': a, 'length': L, 'n': n, 'policy': p, 'n_seeds': len(xs), key: st.mean(xs),
                    key + '_ci': ci})
    return out


SPLIT_PAIRS = [(('mean_s', 'mean latency (s)'), ('p99_s', 'p99 latency (s)')),
               (('p50_s', 'p50 latency (s)'), ('p90_s', 'p90 latency (s)'))]
SPLIT_DROP = ('mct_const',)  # user 12-16: same curve as mct_const_flat on identical sites
SPLIT_VALIDITY = ('Validity: per-site model validated on the 6-site experiment (D184); N > 6 = extrapolation of LB + '
                  'queue mechanics; identical neutral sites (RTT 0, factor 1, no co-location); clients off; no '
                  'features. rr = iwrr here (identical sites = equal weights): lines overlap. mct_const left out (same '
                  'as mct_const_flat on identical sites). Mean over 3 seeds (95 % CI in stdout). Log y.')


def plot_split(rows, length, pair, out):
    """One run length, 2 metrics (rows) x 2 alphas (columns); slide figure (user 12-16, w10_2)."""
    alphas = sorted({r['alpha'] for r in rows}, key=float)
    h = 9.6
    fig, axes = plt.subplots(2, len(alphas), figsize=(18, h), squeeze=False, facecolor=SURF)
    fig.subplots_adjust(left=0.055, right=0.99, top=1 - 1.15 / h, bottom=1.0 / h, hspace=0.3, wspace=0.12)
    pols = [p for p in ORDER if p not in SPLIT_DROP]
    for i, (key, label) in enumerate(pair):
        for j, a in enumerate(alphas):
            ax = axes[i][j]
            ax.set_facecolor(SURF)
            sub = [r for r in rows if r['length'] == length and r['alpha'] == a]
            ns = sorted({r['n'] for r in sub})
            print(f'# {LEN_NAME.get(length, length)} {key} alpha {a} | policy | ' + ' '.join(f'N{n}' for n in ns))
            for p in pols:
                pr = sorted((r for r in sub if r['policy'] == p), key=lambda r: r['n'])
                if not pr:
                    continue
                y = [float(r[key]) for r in pr]
                c, ls = STYLE[p]
                ax.plot([r['n'] for r in pr], y, color=c, ls=ls, lw=1.8, marker='o', ms=3.5, label=p)
                print(f'  {p} | ' + ' '.join(f'{v:.3g}+-{float(r[key + "_ci"] or 0):.2g}' for v, r in zip(y, pr)))
            ax.set_xscale('log', base=2)
            ax.set_xticks(ns)
            ax.set_xticklabels([str(n) for n in ns])
            ax.set_yscale('log')
            ax.yaxis.set_major_locator(LogLocator(base=10, subs=(1, 2, 5)))
            ax.yaxis.set_major_formatter(FuncFormatter(plain))
            ax.yaxis.set_minor_formatter(NullFormatter())
            ax.set_title(f'{label.split(" (")[0]}, Zipf alpha {a}', color=INK, fontsize=12)
            ax.set_xlabel('N offload sites (load 0.8 x N x one-site capacity)', color=MUTED)
            ax.set_ylabel(label, color=MUTED)
            ax.grid(color=GRID, lw=0.8)
            for sp in ('top', 'right'):
                ax.spines[sp].set_visible(False)
            ax.tick_params(colors=MUTED)
    hh, lab = axes[0][0].get_legend_handles_labels()
    fig.legend(hh, lab, loc='upper center', ncol=len(lab), frameon=False, fontsize=10.5, bbox_to_anchor=(0.5, 1 - 0.5 / h))
    names = ' and '.join(lbl.split(' (')[0].split(' ')[0] for _, lbl in pair)
    fig.suptitle(f'Site axis baseline (experiment profile), {LEN_NAME.get(length, length)} runs: {names} latency vs '
                 f'number of sites', color=INK, fontsize=14, y=1 - 0.1 / h)
    fig.text(0.055, 0.08 / h, '\n'.join(textwrap.wrap(SPLIT_VALIDITY, 230)), color=MUTED, fontsize=9.5, va='bottom')
    fig.savefig(out, dpi=100, facecolor=SURF)
    plt.close(fig)
    print(f'plot -> {out}')


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument('--points', default=os.path.join(SUM, 'points.csv'))
    ap.add_argument('--runs', default=None, help='runs.csv (default: next to --points)')
    ap.add_argument('--out', default=os.path.join(SUM, 'fig'))
    ap.add_argument('--split', action='store_true',
                    help='ONLY the per-length slide figures: site_axis_<len>_{mean_p99,p50_p90}.png (no mct_const)')
    a = ap.parse_args()
    rows = [r for r in load(a.points) if r['profile'] == 'testbed']
    os.makedirs(a.out, exist_ok=True)
    if a.split:
        for L in sorted({r['length'] for r in rows}):
            for pair in SPLIT_PAIRS:
                tag = '_'.join(k[:-2] for k, _ in pair)
                plot_split(rows, L, pair, os.path.join(a.out, f'site_axis_{LEN_NAME[L].replace(" ", "")}_{tag}.png'))
        return
    for key, label, logy in METRICS:
        plot_metric(rows, key, label, logy, os.path.join(a.out, f'site_axis_{key}.png'),
                    note='Mean over 3 seeds; 95 % CI per point in stdout / points.csv (seed load noise is large at small N).')
    runs = [r for r in load(a.runs or os.path.join(os.path.dirname(a.points), 'runs.csv')) if r['profile'] == 'testbed']
    for key in ('mean_s', 'p99_s'):
        name = key[:-2]
        plot_metric(paired(runs, key), key, f'{name} latency / mct {name} (same seed)', None,
                    os.path.join(a.out, f'site_axis_ratio_{name}.png'), whisker=True,
                    title=f'Site axis (testbed): {name} latency of each policy relative to mct on the same seed '
                          f'(< 1 = faster than mct)',
                    note='Paired over 3 seeds (same seq + sim seed for every policy); whisker = 95 % t half-width.')


if __name__ == '__main__':
    main()
