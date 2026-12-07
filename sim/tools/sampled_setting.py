#!/usr/bin/env python3
"""sampled_setting: trace-replay setting (real2sim.py output) -> SAMPLED setting for the `sim` binary
(rust-sim-v1 ticket 04): same site list, beta = co-location slowdown, legs from sim/model/network.toml,
model slots = the trained models in sim/model/ (stat_predict/sim_train).

Usage: python3 sim/tools/sampled_setting.py IN.toml OUT.toml --beta 0.087 [--name NAME] [--model-dir sim/model]
"""
import argparse, os, re, tomllib


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('inp')
    ap.add_argument('out')
    ap.add_argument('--beta', type=float, required=True)
    ap.add_argument('--name')
    ap.add_argument('--model-dir', default='sim/model')
    ap.add_argument('--features', default='stat_predict/features.csv')
    ap.add_argument('--hit-file-ms', type=float, default=0.0, help='Alfu: cost of an asset-cache hit file (ms)')
    ap.add_argument('--client-ms', type=int, default=600000, help='gateway / client timeout -> 504 (seq_bench --timeout 600)')
    a = ap.parse_args()
    md = a.model_dir
    with open(os.path.join(md, 'network.toml'), 'rb') as f:
        legs = tomllib.load(f)['legs']
    text = open(a.inp).read()
    # drop any [models.*] tables: everything from the first one to the next [[site]] / [legs] / [timeouts] / EOF
    text = re.sub(r'\[models\.[^\]]+\][^\[]*', '', text)
    name = a.name or tomllib.loads(text)['name'] + f'_sampled_b{a.beta:g}'
    text = re.sub(r'(?m)^name = .*$', f'name = "{name}"', text, count=1)
    text = re.sub(r'(?m)^beta = .*$', f'beta = {a.beta}', text, count=1)
    text = re.sub(r'(?m)^req = .*$', f'req = {legs["req_rtt"]}', text, count=1)
    text = re.sub(r'(?m)^head = .*$', f'head = {legs["head_rtt"]}', text, count=1)
    text = re.sub(r'(?m)^# from (.*)$', rf'# SAMPLED (sim/tools/sampled_setting.py) from {a.inp}; sites from \1', text, count=1)
    timeouts = '' if re.search(r'(?m)^\[timeouts\]', text) else f'[timeouts]\nclient_ms = {a.client_ms}\n\n'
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

[models.asset]
kind = "mechanistic"
network = "{md}/network.toml"
paths = "{md}/asset_paths.csv"
files = "{md}/asset_files.csv"
hit_file_ms = {a.hit_file_ms}

[models.body]
kind = "mechanistic"
network = "{md}/network.toml"
paths = "{md}/asset_paths.csv"

[models.u]
kind = "table"
table = "{md}/u_table.csv"
'''
    # slots go before the first [[site]] (TOML: plain tables must not follow the array tables' keys ambiguously)
    i = text.find('[[site]]')
    text = text[:i] + slots.lstrip('\n') + '\n' + text[i:] if i >= 0 else text + slots
    tomllib.loads(text)  # must parse
    os.makedirs(os.path.dirname(a.out) or '.', exist_ok=True)
    open(a.out, 'w').write(text)
    print(a.out)


if __name__ == '__main__':
    main()
