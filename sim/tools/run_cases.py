#!/usr/bin/env python3
"""run_cases: real runs -> SAMPLED sim replays (N seeds) -> sim_compare table (rust-sim-v1 ticket 04d-g).

SPEC lines: tag | real run glob | seq csv     ('#' = comment). Per case:
  1. sim/tools/real2sim.py on the first real run -> setup (lb, features, caches from the logs) + trace setting, into
     GEN_DIR/<tag>/ (scratch: regenerated every time);
  2. sim/tools/sampled_setting.py -> sim/setting/sampled/<tag>_sampled_<coloc|b<beta>>.toml (gitignored);
  3. target/release/sim, seeds 1..N -> sim/stat/<tag>_sampled_<coloc|b<beta>>/<seq dir>/run_a<a>_c<c>/ (gitignored);
  4. CASES file line for sim/tools/sim_compare.py; the table is printed and written to OUT_DIR/compare.txt.

Usage: python3 sim/tools/run_cases.py SPEC --out-dir DIR [--beta 0.1 (default: coloc table)] [--seeds 10] [--jobs 8]
"""
import argparse, glob, os, re, subprocess, sys
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))


def sh(args):
    r = subprocess.run(args, capture_output=True, text=True)
    if r.returncode != 0:
        sys.exit(f'FAILED: {" ".join(args)}\n{r.stderr}')
    return r.stdout


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('spec')
    ap.add_argument('--out-dir', required=True)
    ap.add_argument('--beta', type=float, default=None, help='scalar beta for all sites (default: model coloc.csv, D169)')  # D169 (was D166 scalar 0.1)
    ap.add_argument('--seeds', type=int, default=10)
    ap.add_argument('--jobs', type=int, default=8)
    ap.add_argument('--hit-file-ms', type=float, default=0.0, help='Alfu hit cost per file (ms), sampled_setting.py')
    ap.add_argument('--suffix', default='', help='appended to the sim setting name (variants)')
    ap.add_argument('--model-dir', default='sim/model', help='trained models (sim/model = all-data, sim/model_trainonly = validation fit)')
    a = ap.parse_args()
    os.makedirs(a.out_dir, exist_ok=True)
    gen = os.path.join(a.out_dir, 'gen')
    sh(['cargo', 'build', '-q', '--release', '-p', 'rust_sim'])
    cases = []
    for line in open(a.spec):
        line = line.split('#')[0].strip()
        if not line:
            continue
        tag, rg, seq = [x.strip() for x in line.split('|')]
        real = sorted(glob.glob(rg))
        if not real:
            sys.exit(f'{tag}: no real runs match {rg}')
        if not os.path.exists(seq):
            sys.exit(f'{tag}: no seq {seq}')
        g = os.path.join(gen, tag)
        out = sh(['python3', f'{HERE}/real2sim.py', real[0], '--setting-name', tag, '--setup-dir', g, '--setting-dir', g]).split()
        setup, trace_setting = out[0], out[1]
        btag = 'coloc' if a.beta is None else f'b{a.beta:g}'
        name = f'{tag}_sampled_{btag}{a.suffix}'
        sampled = f'sim/setting/sampled/{name}.toml'
        psc = ['--psc'] if re.search(r'(?m)^psc_mib = [1-9]', open(setup).read()) else []
        sh(['python3', f'{HERE}/sampled_setting.py', trace_setting, sampled, *([] if a.beta is None else ['--beta', str(a.beta)]), '--name', name,
            '--hit-file-ms', str(a.hit_file_ms), '--model-dir', a.model_dir, *psc])
        m = re.match(r'seq_a([0-9.]+)_case([0-9]+)\.csv$', os.path.basename(seq))
        if not m:
            sys.exit(f'{tag}: seq name must be seq_a<alpha>_case<n>.csv')
        d = f'sim/stat/{name}/{os.path.basename(os.path.dirname(seq))}/run_a{m[1]}_c{m[2]}'
        lbf = os.path.basename(setup)[:-5]  # <lb>_<features>

        def one(s):
            sh(['target/release/sim', '--setup', setup, '--setting', sampled, '--seq', seq, '--seed', str(s), '--out', d,
                '--log-level', 'off'])

        with ThreadPoolExecutor(a.jobs) as ex:
            list(ex.map(one, range(1, a.seeds + 1)))
        cases.append(f'{tag} | {rg} | {d}/{lbf}_*[0-9].csv | {trace_setting}')
        print(f'{tag}: {len(real)} real, {a.seeds} seeds -> {d}', file=sys.stderr)
    cf = os.path.join(a.out_dir, 'cases.txt')
    open(cf, 'w').write('\n'.join(cases) + '\n')
    table = sh(['python3', f'{HERE}/sim_compare.py', cf])
    open(os.path.join(a.out_dir, 'compare.txt'), 'w').write(table)
    print(table)


if __name__ == '__main__':
    main()
