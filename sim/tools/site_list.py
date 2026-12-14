#!/usr/bin/env python3
"""site_list: generate a sim setting TOML with N identical sites, one site per host (D195, D197).

Writes N [[host]] blocks (cores / GPUs from machine_busy.csv) and N [[site]] blocks with unique
names, hosts (host name == site's host), and addrs, all identical except name / host / addr.
Model slots, [legs], and [timeouts] are copied from --base (a sampled setting TOML) when given,
or built from --model-dir (default sim/model) matching sim/tools/sampled_setting.py.

Usage:
  python3 sim/tools/site_list.py --n 16 --template rs_gpu --rtt-ms 30 --profile testbed \\
      --base BASE.toml --name NAME --out OUT.toml
"""
import argparse
import csv
import json
import math
import os
import sys
import tomllib

TEMPLATES = {
    'rs_gpu': {
        'decode': 'gpu',
        'render': 'gpu',
        'encode': 'cpu',
        'cpus': 4,
        'machine': 'rs',
    },
    'om_gpu': {
        'decode': 'gpu',
        'render': 'gpu',
        'encode': 'cpu',
        'cpus': 4,
        'machine': 'om',
    },
}

PROFILES = ('testbed', 'cloud')


def _toml_val(v):
    if isinstance(v, bool):
        return 'true' if v else 'false'
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        if not math.isfinite(v):
            raise ValueError(f'non-finite float in TOML: {v!r}')
        return repr(v)
    if isinstance(v, str):
        return json.dumps(v)
    if isinstance(v, list):
        return '[' + ', '.join(_toml_val(x) for x in v) + ']'
    raise TypeError(f'unsupported TOML value type: {type(v).__name__}')


def _fmt_table(header, mapping):
    lines = [f'[{header}]']
    for k, v in mapping.items():
        if isinstance(v, dict):
            continue
        lines.append(f'{k} = {_toml_val(v)}')
    return '\n'.join(lines) + '\n'


def load_machine_busy(path):
    with open(path, newline='') as f:
        return {r['machine']: r for r in csv.DictReader(f)}


def default_base(model_dir='sim/model', features='stat_predict/features.csv', client_ms=600000):
    with open(os.path.join(model_dir, 'network.toml'), 'rb') as f:
        legs = tomllib.load(f)['legs']
    work = {
        'kind': 'sampled',
        'coef': f'{model_dir}/work_coef.csv',
        'features': features,
        'factor': f'{model_dir}/factor.csv',
        'within': f'{model_dir}/residual_within.csv',
        'offset': f'{model_dir}/offset.csv',
        'offset_layout': f'{model_dir}/offset_layout.csv',
        'offset_view': f'{model_dir}/offset_view.csv',
        'coloc': f'{model_dir}/coloc.csv',
    }
    busy_p = os.path.join(model_dir, 'machine_busy.csv')
    if os.path.exists(busy_p):
        work['busy'] = busy_p
    return {
        'beta': 0.0,
        'log_level': 'requests',
        'legs': {
            'req': float(legs['req_rtt']),
            'head': float(legs['head_rtt']),
        },
        'timeouts': {
            'client_ms': int(client_ms),
        },
        'models': {
            'work': work,
            'asset': {
                'kind': 'mechanistic',
                'network': f'{model_dir}/network.toml',
                'paths': f'{model_dir}/asset_paths.csv',
                'files': f'{model_dir}/asset_files.csv',
                'hit_file_ms': 0.0,
            },
            'body': {
                'kind': 'mechanistic',
                'network': f'{model_dir}/network.toml',
                'paths': f'{model_dir}/asset_paths.csv',
            },
            'u': {
                'kind': 'table',
                'table': f'{model_dir}/u_table.csv',
            },
        },
    }


def load_base(base_path=None, model_dir='sim/model'):
    if base_path is None:
        return default_base(model_dir=model_dir)
    with open(base_path, 'rb') as f:
        return tomllib.load(f)


def render_setting(
    n,
    template='rs_gpu',
    rtt_ms=0.0,
    profile='testbed',
    base=None,
    name=None,
    model_dir='sim/model',
    busy_path=None,
    base_label=None,
    factor=1.0,
    coloc='off',
):
    if not isinstance(n, int) or isinstance(n, bool) or n < 1:
        raise ValueError(f'--n must be an integer >= 1, got {n!r}')
    if template not in TEMPLATES:
        raise ValueError(f'unknown template {template!r}; expected one of {tuple(TEMPLATES)}')
    if profile not in PROFILES:
        raise ValueError(f'unknown profile {profile!r}; expected one of {PROFILES}')
    rtt_ms = float(rtt_ms)
    if not math.isfinite(rtt_ms) or rtt_ms < 0.0:
        raise ValueError(f'--rtt-ms must be finite and >= 0, got {rtt_ms!r}')

    if factor is not None:
        factor = float(factor)
        if not math.isfinite(factor) or factor <= 0.0:
            raise ValueError(f'--factor must be > 0 or "table", got {factor!r}')
    if coloc not in ('off', 'table'):
        raise ValueError(f'--coloc must be off or table, got {coloc!r}')
    # D202 ablation: neutral site = factor override (None = machine table) + co-location / heat off
    overrides = ''
    if factor is not None:
        overrides += f'factor = {_toml_val(factor)}\n'
    if coloc == 'off':
        overrides += 'b_cpu = 0.0\nb_gpu = 0.0\nheat_g = 0.0\n'

    base_doc = default_base(model_dir=model_dir) if base is None else base
    tpl = TEMPLATES[template]
    machine = tpl['machine']

    if busy_path is None:
        busy_path = base_doc.get('models', {}).get('work', {}).get('busy') or os.path.join(
            model_dir, 'machine_busy.csv'
        )
    mb = load_machine_busy(busy_path)
    if machine not in mb:
        raise ValueError(f'{busy_path}: no machine {machine!r}')
    host_cores = float(mb[machine]['cores'])
    host_gpus = float(mb[machine]['gpus'])

    setting_name = name or f'scaleup_{profile}_{template}_n{n}'
    beta = float(base_doc.get('beta', 0.0))
    log_level = base_doc.get('log_level', 'requests')
    service_scale = base_doc.get('service_scale')
    legs = base_doc.get('legs', {'req': 1.0, 'head': 1.09})
    timeouts = base_doc.get('timeouts')
    models = base_doc.get('models', {})

    src = base_label or f'default({model_dir})'
    parts = [
        f'# generated by sim/tools/site_list.py: n={n} template={template} rtt_ms={rtt_ms:g} factor={factor if factor is not None else "table"} coloc={coloc} profile={profile} base={src}\n',
        f'name = {_toml_val(setting_name)}\n',
        f'profile = {_toml_val(profile)}\n',
        f'beta = {_toml_val(beta)}\n',
    ]
    if service_scale is not None:
        parts.append(f'service_scale = {_toml_val(float(service_scale))}\n')
    parts.append(f'log_level = {_toml_val(log_level)}\n\n')

    if legs:
        parts.append(_fmt_table('legs', legs) + '\n')
    if timeouts:
        parts.append(_fmt_table('timeouts', timeouts) + '\n')

    # Emit [models.<slot>] in stable order (standard slots first, then any extras)
    std_slots = ('work', 'asset', 'body', 'u', 'hit', 'psc')
    ordered_slots = [s for s in std_slots if s in models] + [
        s for s in models if s not in std_slots
    ]
    for slot_name in ordered_slots:
        parts.append(_fmt_table(f'models.{slot_name}', models[slot_name]) + '\n')

    cores_str = f'{host_cores:g}'
    gpus_str = f'{host_gpus:g}'
    for i in range(1, n + 1):
        host_name = f'host_{machine}{i}'
        parts.append(
            f'[[host]]\n'
            f'name = {_toml_val(host_name)}\n'
            f'cores = {cores_str}\n'
            f'gpus = {gpus_str}\n\n'
        )

    for i in range(1, n + 1):
        site_name = f'{machine}{i}'
        host_name = f'host_{machine}{i}'
        addr = f'obm-offload-{machine}{i}:7010'
        parts.append(
            f'[[site]]\n'
            f'name = {_toml_val(site_name)}\n'
            f'host = {_toml_val(host_name)}\n'
            f'addr = {_toml_val(addr)}\n'
            f'rtt_ms = {_toml_val(rtt_ms)}\n'
            f'decode = {_toml_val(tpl["decode"])}\n'
            f'render = {_toml_val(tpl["render"])}\n'
            f'encode = {_toml_val(tpl["encode"])}\n'
            f'cpus = {tpl["cpus"]}\n'
            f'machine = {_toml_val(machine)}\n'
            f'{overrides}\n'
        )

    text = ''.join(parts)
    tomllib.loads(text)  # must round-trip parse cleanly
    return text


def main(argv=None):
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument('--n', type=int, required=True, help='number of sites (and hosts, 1 site per host)')
    ap.add_argument(
        '--template',
        choices=tuple(TEMPLATES),
        default='rs_gpu',
        help='site hardware/tier template (default: rs_gpu)',
    )
    ap.add_argument('--rtt-ms', type=float, default=0.0, help='site RTT in ms (default: 0 = D202 ablation baseline)')
    ap.add_argument('--factor', default='1.0',
                    help='machine factor for every work stage (default 1.0 = neutral, D202); "table" = factor.csv of the machine')
    ap.add_argument('--coloc', choices=('off', 'table'), default='off',
                    help='co-location / heat: off (default, b_cpu = b_gpu = heat_g = 0, D202) or the machine tables')
    ap.add_argument(
        '--profile',
        choices=PROFILES,
        default='testbed',
        help='setting profile (default: testbed; cloud sets profile = "cloud" only for now)',
    )
    ap.add_argument(
        '--base',
        default=None,
        help='base sampled setting TOML to copy models / legs / timeouts from (default: build from --model-dir)',
    )
    ap.add_argument('--name', default=None, help='setting name in TOML')
    ap.add_argument('--out', required=True, help='output TOML path')
    ap.add_argument(
        '--model-dir',
        default='sim/model',
        help='model directory for machine_busy.csv and default slots when --base is omitted',
    )
    a = ap.parse_args(argv)
    try:
        base_doc = load_base(a.base, model_dir=a.model_dir)
        text = render_setting(
            n=a.n,
            template=a.template,
            rtt_ms=a.rtt_ms,
            profile=a.profile,
            base=base_doc,
            name=a.name,
            model_dir=a.model_dir,
            base_label=a.base,
            factor=None if a.factor == 'table' else a.factor,
            coloc=a.coloc,
        )
    except ValueError as e:
        sys.exit(f'site_list: {e}')

    os.makedirs(os.path.dirname(a.out) or '.', exist_ok=True)
    with open(a.out, 'w') as f:
        f.write(text)
    print(a.out)


if __name__ == '__main__':
    main()
