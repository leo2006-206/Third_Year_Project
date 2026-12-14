#!/usr/bin/env python3
"""sampled_setting: trace-replay setting (real2sim.py output) -> SAMPLED setting for the `sim` binary
(rust-sim-v1 ticket 04): same site list, beta = co-location slowdown, legs from sim/model/network.toml,
model slots = the trained models in sim/model/ (stat_predict/sim_train).

Co-location (D171): default = the model's coloc.csv (b_cpu per (machine, tier)) + machine_busy.csv (b_gpu, heat per
machine) + one [[host]] per site host with that machine's cores / GPUs (from machine_busy.csv); an older model with a
`beta` coloc.csv (D169) gets the legacy count model; --beta X = one scalar beta for every site instead (sensitivity
runs); a [[site]] `beta` in IN.toml always wins.
Usage: python3 sim/tools/sampled_setting.py IN.toml OUT.toml [--beta 0.1] [--name NAME] [--model-dir sim/model]
"""
import argparse, csv, os, re, sys, tomllib


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('inp')
    ap.add_argument('out')
    ap.add_argument('--beta', type=float, default=None, help='scalar beta for all sites (default: model coloc.csv)')
    ap.add_argument('--name')
    ap.add_argument('--model-dir', default='sim/model')
    ap.add_argument('--features', default='stat_predict/features.csv')
    ap.add_argument('--hit-file-ms', type=float, default=0.0, help='Alfu: cost of an asset-cache hit file (ms)')
    ap.add_argument('--psc', action='store_true', help='add the [models.psc] slot (ticket 09; psc_offset.csv + psc_sub_bytes.csv, model dir else sim/model)')
    ap.add_argument('--client-ms', type=int, default=600000, help='gateway / client timeout -> 504 (seq_bench --timeout 600)')
    ap.add_argument('--service-scale', type=float, default=None, help='optional multiplier on drawn site service (work + asset) for D184 +-1%% band')
    ap.add_argument('--asset-kind', choices=('mechanistic', 'two_phase'), default='mechanistic', help='asset model slot kind (default: mechanistic)')
    ap.add_argument('--rtt-sigma', type=float, default=None, help='optional per-request RTT noise sigma, RTT x (1 + N(0, sigma)) (D186); absent = off')
    a = ap.parse_args()
    md = a.model_dir
    with open(os.path.join(md, 'network.toml'), 'rb') as f:
        legs = tomllib.load(f)['legs']
    text = open(a.inp).read()
    # drop any [models.*] tables: everything from the first one to the next [[site]] / [legs] / [timeouts] / EOF
    text = re.sub(r'\[models\.[^\]]+\][^\[]*', '', text)
    btag = 'coloc' if a.beta is None else f'b{a.beta:g}'
    name = a.name or tomllib.loads(text)['name'] + f'_sampled_{btag}'
    text = re.sub(r'(?m)^name = .*$', f'name = "{name}"', text, count=1)
    if a.service_scale is not None:
        text = re.sub(r'(?m)^name = .*$', f'name = "{name}"\nservice_scale = {a.service_scale:g}', text, count=1)
    if a.rtt_sigma is not None:
        text = re.sub(r'(?m)^name = .*$', lambda m: m[0] + f'\nrtt_sigma = {a.rtt_sigma:g}', text, count=1)
    if a.beta is not None:
        text = re.sub(r'(?m)^beta = .*$', f'beta = {a.beta}', text, count=1)
    coloc = '' if a.beta is not None else f'coloc = "{md}/coloc.csv"\n'
    hosts = ''
    busy_p = os.path.join(md, 'machine_busy.csv')
    if a.beta is None and os.path.exists(busy_p):  # D171 busyness model
        coloc += f'busy = "{busy_p}"\n'
        mb = {r['machine']: r for r in csv.DictReader(open(busy_p))}
        host_machine = {}
        for st in tomllib.loads(text)['site']:
            host_machine.setdefault(st['host'], st['machine'])
        for h, m in host_machine.items():
            if m not in mb:
                sys.exit(f'{busy_p}: no machine {m!r} for host {h!r}')
            hosts += f'[[host]]\nname = "{h}"\ncores = {float(mb[m]["cores"]):g}\ngpus = {float(mb[m]["gpus"]):g}\n\n'
    text = re.sub(r'(?m)^req = .*$', f'req = {legs["req_rtt"]}', text, count=1)
    text = re.sub(r'(?m)^head = .*$', f'head = {legs["head_rtt"]}', text, count=1)
    text = re.sub(r'(?m)^# from (.*)$', rf'# SAMPLED (sim/tools/sampled_setting.py) from {a.inp}; sites from \1', text, count=1)
    timeouts = '' if re.search(r'(?m)^\[timeouts\]', text) else f'[timeouts]\nclient_ms = {a.client_ms}\n\n'
    asset_hit = f'hit_file_ms = {a.hit_file_ms}\n' if a.asset_kind == 'mechanistic' else ''
    slots = timeouts + f'''
[models.work]
kind = "sampled"
coef = "{md}/work_coef.csv"
features = "{a.features}"
factor = "{md}/factor.csv"
within = "{md}/residual_within.csv"
offset = "{md}/offset.csv"
offset_layout = "{md}/offset_layout.csv"
offset_view = "{md}/offset_view.csv"
{coloc}
[models.asset]
kind = "{a.asset_kind}"
network = "{md}/network.toml"
paths = "{md}/asset_paths.csv"
files = "{md}/asset_files.csv"
{asset_hit}
[models.body]
kind = "mechanistic"
network = "{md}/network.toml"
paths = "{md}/asset_paths.csv"

[models.u]
kind = "table"
table = "{md}/u_table.csv"
'''
    if a.psc:
        # PSC files: fit on the PSC runs only (ticket 08 / 09), never on the work training data -> a trainonly
        # model dir without them uses sim/model's (NOT out-of-sample for the PSC runs: say so in validation)
        pd = md if os.path.exists(os.path.join(md, 'psc_offset.csv')) else 'sim/model'
        with open(os.path.join(pd, 'psc_sub.toml'), 'rb') as f:
            ratio = tomllib.load(f)['psc']['sub_ratio']
        slots += f'''
[models.psc]
kind = "table"
offset = "{pd}/psc_offset.csv"
sub_bytes = "{pd}/psc_sub_bytes.csv"
sub_ratio = {ratio}
'''
    # slots go before the first [[site]] (TOML: plain tables must not follow the array tables' keys ambiguously)
    i = text.find('[[site]]')
    text = text[:i] + slots.lstrip('\n') + '\n' + hosts + text[i:] if i >= 0 else text + slots + hosts
    tomllib.loads(text)  # must parse
    os.makedirs(os.path.dirname(a.out) or '.', exist_ok=True)
    open(a.out, 'w').write(text)
    print(a.out)


if __name__ == '__main__':
    main()
