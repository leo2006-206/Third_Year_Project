#!/usr/bin/env python3
"""v1_guard: the 182 v1 cases must stay BYTE-IDENTICAL to the committed v7 outputs (rust-sim-v2 guard, D175 Q4).

Reruns every spec line with run_cases.py into suffix _<tag>{trainonly,all} (train-only + all-data model, 10 seeds), then
compares every sim CSV with its _v7{trainonly,all} twin byte for byte, and every resolved.toml after mapping the
generated-file paths (out dir / suffix) back. Prints counts; exit 1 on any difference.

Usage: python3 sim/tools/v1_guard.py --tag v2g [--specs temp/sim04g/spec_train.txt temp/sim04g/spec_holdout.txt] [--out-dir temp/v1_guard]
"""
import argparse, filecmp, glob, os, subprocess, sys

HERE = os.path.dirname(os.path.abspath(__file__))
V7_OUT = {'trainonly': 'temp/2026-12-07_sim_mct/v7_{}_trainonly', 'all': 'temp/2026-12-07_sim_mct/v7_{}_all'}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--tag', required=True)
    ap.add_argument('--specs', nargs='+', default=['temp/sim04g/spec_train.txt', 'temp/sim04g/spec_holdout.txt'])
    ap.add_argument('--out-dir', default='temp/v1_guard')
    ap.add_argument('--jobs', type=int, default=16)
    a = ap.parse_args()
    for model, mdir in (('trainonly', 'sim/model_trainonly'), ('all', 'sim/model')):
        for spec in a.specs:
            part = 'holdout' if 'holdout' in spec else 'train'
            out = os.path.join(a.out_dir, f'{a.tag}_{part}_{model}')
            r = subprocess.run(['python3', f'{HERE}/run_cases.py', spec, '--out-dir', out, '--model-dir', mdir,
                                '--suffix', f'_{a.tag}{model}', '--jobs', str(a.jobs)], capture_output=True, text=True)
            if r.returncode != 0:
                sys.exit(f'run_cases failed: {spec} {model}\n{r.stderr[-2000:]}')
    n = {'csv': 0, 'toml': 0}
    bad = []
    for model in ('trainonly', 'all'):
        for new in sorted(glob.glob(f'sim/stat/*_sampled_coloc_{a.tag}{model}/*/*/*')):
            old = new.replace(f'_{a.tag}{model}/', f'_v7{model}/')
            if not os.path.exists(old):
                bad.append(f'no v7 twin: {new}')
                continue
            if new.endswith('.csv'):
                n['csv'] += 1
                if not filecmp.cmp(new, old, shallow=False):
                    bad.append(new)
            elif new.endswith('.resolved.toml'):
                n['toml'] += 1
                t = open(new).read().replace(f'_{a.tag}{model}', f'_v7{model}')
                for part in ('train', 'holdout'):
                    t = t.replace(os.path.join(a.out_dir, f'{a.tag}_{part}_{model}'), V7_OUT[model].format(part))
                if t != open(old).read():
                    bad.append(new)
    print(f'v1 guard {a.tag}: {n["csv"]} CSVs + {n["toml"]} resolved.toml compared with v7, {len(bad)} different')
    for b in bad[:20]:
        print('  DIFF', b)
    sys.exit(1 if bad or not n['csv'] else 0)


if __name__ == '__main__':
    main()
