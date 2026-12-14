#!/usr/bin/env python3
"""real2sim: REAL run -> sim setup TOML + sim-setting TOML (rust-sim-v1 ticket 01, story 8).

Reads the run's names and logs next to the CSV:
  <lb>_<features>_<n>.csv, <..>_main.log ('Offload site:' lines, 'Segment cache ON: N MiB, pol', MCT fallback),
  <..>_site_<name>.log ('Asset cache ON: N MiB, pol').
Writes:
  <setup_dir>/<lb>_<features>.toml          (env vars 1:1: lower-case, no OBM_, *_DIR dropped)
  <setting_dir>/<setting_name>.toml         (explicit site list; host = machine = om | rs)

Usage: python3 sim/tools/real2sim.py RUN.csv --setting-name NAME [--setup-dir sim/setup] [--setting-dir sim/setting]
"""
import argparse, os, re, sys

SITE_RE = re.compile(r'^Offload site: (\S+) \((.*)\)\s*$')


def parse_site(addr, desc):
    # id=om1_ip=obm-offload-om1_port=7010_decoding=gpu_composition=gpu_encoding=cpu_cpu=4_memory=2_delay_ms=30_jitter_ms=3
    kv = dict(re.findall(r'(id|ip|port|decoding|composition|encoding|cpu|memory|delay_ms|jitter_ms)=([^_]+(?:-[^_]+)*)', desc))
    name = kv['id']
    machine = re.match(r'[a-z]+', name).group(0)
    return dict(name=name, host=machine, addr=addr, rtt_ms=float(kv['delay_ms']), decode=kv['decoding'],
                render=kv['composition'], encode=kv['encoding'], cpus=int(kv['cpu']), machine=machine,
                jitter_ms=float(kv.get('jitter_ms', 0)))


def toml_val(v):
    if isinstance(v, str):
        return '"' + v.replace('\\', '\\\\').replace('"', '\\"') + '"'
    if isinstance(v, bool):
        return 'true' if v else 'false'
    return repr(v)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('run_csv')
    ap.add_argument('--setting-name', required=True)
    ap.add_argument('--setup-dir', default='sim/setup')
    ap.add_argument('--setting-dir', default='sim/setting')
    a = ap.parse_args()

    base = a.run_csv[:-4] if a.run_csv.endswith('.csv') else sys.exit('run_csv must end in .csv')
    m = re.match(r'(.+)_([^_]+)_(\d+)$', os.path.basename(base))
    if not m:
        sys.exit(f'cannot parse <lb>_<features>_<n> from {base}')
    lb, features, _ = m.groups()
    main_log = base + '_main.log'
    # file label -> policy arg: iwrr331 = policy 'iwrr' (lb_policies.md; 3:3:1 is the label, weights come from the sites)
    sites, setup = [], {'lb': {'iwrr331': 'iwrr'}.get(lb, lb), 'features': features}
    with open(main_log) as f:
        for i, line in enumerate(f):
            if i > 400:  # settings are printed at start
                break
            s = SITE_RE.match(line)
            if s:
                sites.append(parse_site(*s.groups()))
            elif line.startswith('Segment cache ON: bins'):  # v2 ticket 03 ('MB' = old label of MiB)
                lo, hi, thr, pol = re.match(r'Segment cache ON: bins lower (\d+) Mi?B, upper (\d+) Mi?B, threshold ([0-9.]+) s, (\w+)', line).groups()
                setup.update(bin_cache_lower_mib=int(lo), bin_cache_upper_mib=int(hi), bin_cache_threshold_s=float(thr), bin_cache_policy=pol)
            elif line.startswith('Segment cache ON:'):
                mib, pol = re.match(r'Segment cache ON: (\d+) Mi?B, (\w+)', line).groups()
                setup['segment_cache_mib'] = int(mib)
                setup['segment_cache_policy'] = pol
            elif line.startswith('MCT:') and 'fallback on' in line:
                setup['mct_fallback'] = 1
            elif re.match(r'(Coalescing|Prefetch|PSC) ON', line):
                key = {'Coalescing': 'coalesce', 'Prefetch': 'prefetch', 'PSC': 'psc_mib'}[line.split()[0]]
                setup[key] = 1
                pm = re.match(r'Prefetch ON: window ([0-9.]+) s, hold ([0-9.]+) s', line)
                if pm:  # v2 ticket 06 (OBM_PREFETCH_WINDOW_S / _HOLD_S)
                    setup.update(prefetch_window_s=float(pm[1]), prefetch_hold_s=float(pm[2]))
                ps = re.match(r'PSC ON: (\d+) Mi?B (\w+), step rule start ([0-9.]+) s step ([0-9.]+) s, thr (\d+), window ([0-9.]+) s', line)
                if line.startswith('PSC ON'):  # v2 ticket 09 (OBM_PSC_*; cuts / cost model = image defaults)
                    if not ps:
                        sys.exit(f'{main_log}: cannot parse PSC settings (old pick rule? D108): {line.strip()}')
                    setup.update(psc_mib=int(ps[1]), psc_policy=ps[2], psc_heavy_s=float(ps[3]), psc_step_s=float(ps[4]),
                                 psc_thr=int(ps[5]), psc_window_s=float(ps[6]))
    if not sites:
        sys.exit(f'no "Offload site:" lines in {main_log}')
    site_log = f"{base}_site_{sites[0]['name']}.log"
    if os.path.exists(site_log):
        with open(site_log) as f:
            for i, line in enumerate(f):
                if i > 200:
                    break
                mm = re.match(r'Asset cache ON: (\d+) Mi?B, (\w+)', line)
                if mm:
                    setup['asset_cache_mib'] = int(mm.group(1))
                    setup['asset_cache_policy'] = mm.group(2)

    os.makedirs(a.setup_dir, exist_ok=True)
    os.makedirs(a.setting_dir, exist_ok=True)
    setup_path = os.path.join(a.setup_dir, f'{lb}_{features}.toml')
    with open(setup_path, 'w') as f:
        f.write(f'# from {a.run_csv} (real2sim.py)\n')
        for k, v in setup.items():
            f.write(f'{k} = {toml_val(v)}\n')
    setting_path = os.path.join(a.setting_dir, f'{a.setting_name}.toml')
    with open(setting_path, 'w') as f:
        f.write(f'# from {main_log} (real2sim.py); legs / U per calib.md TURNAROUND GAP; beta OFF for trace replay\n')
        f.write(f'name = "{a.setting_name}"\nprofile = "testbed"\nbeta = 0.0\nlog_level = "requests"\n\n')
        f.write('[legs]\nreq = 1.0\nhead = 1.09\n\n')
        for s in sites:
            jitter = s.pop('jitter_ms')
            f.write(f'[[site]]  # netem jitter {jitter} ms (not modelled)\n')
            for k, v in s.items():
                f.write(f'{k} = {toml_val(v)}\n')
            f.write('\n')
    print(setup_path)
    print(setting_path)


if __name__ == '__main__':
    main()
