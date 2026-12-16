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


def _mix_str(mix):
    return ','.join(f'{v:g}:{sh:g}' for v, sh in mix)


def parse_mix(text):
    """'v1:share1,v2:share2,...' -> [(v1, share1), ...]; shares > 0 and summing to 1 (sim-dag B1)."""
    out = []
    for part in (text or '').split(','):
        try:
            v, sh = part.split(':')
            v, sh = float(v), float(sh)
        except ValueError:
            raise ValueError(f'mix {text!r}: expected value:share pairs like 7:0.5,20:0.5')
        if not (math.isfinite(v) and math.isfinite(sh)) or v < 0 or sh <= 0:
            raise ValueError(f'mix {text!r}: values must be >= 0 and shares > 0')
        out.append((v, sh))
    if abs(sum(sh for _, sh in out) - 1.0) > 1e-9:
        raise ValueError(f'mix {text!r}: shares must sum to 1')
    return out


def quota_order(n, shares):
    """Class value of sites 1..n (sim-dag B1, 'quota order'): site k takes the class furthest below its quota
    (deficit = share x k - count so far; ties -> listed order). Site k gets the same class for every N (prefix
    property), so N = 1 is the first listed class and each count stays close to share x N."""
    counts = [0] * len(shares)
    out = []
    for k in range(1, n + 1):
        d = [round(sh * k - c, 9) for (_, sh), c in zip(shares, counts)]  # round: float ties stay ties
        i = max(range(len(shares)), key=lambda j: (d[j], -j))
        counts[i] += 1
        out.append(shares[i][0])
    return out


def site_tiers(n, rtt_ms=0.0, factor=1.0, dc=None, factor_mix=None):
    """(rtt_ms per site, factor per site) for sites 1..n (sim-dag B1 rules; used by render_setting + dag_nodes)."""
    site_rtt = quota_order(n, dc) if dc is not None else [rtt_ms] * n
    if factor_mix is None:
        site_factor = [factor] * n
    elif dc is None:
        site_factor = quota_order(n, factor_mix)
    else:  # machine classes live INSIDE each data centre (3-level site model): quota order per DC, so D and M stay
        seen, order = {}, quota_order(n, factor_mix)  # independent (one shared index would tie a tier to a DC)
        site_factor = []
        for r in site_rtt:
            seen[r] = seen.get(r, 0) + 1
            site_factor.append(order[seen[r] - 1])
    return site_rtt, site_factor


def clients_block(path):
    """[clients] + [[clients.class]] text from a sim/setting/clients/*.toml class table (ticket 01 format)."""
    with open(path, 'rb') as f:
        doc = tomllib.load(f)
    parts = ['[clients]\n' + f'name = {_toml_val(doc["name"])}\n\n']
    for c in doc['class']:
        parts.append('[[clients.class]]\n' + ''.join(f'{k} = {_toml_val(v)}\n' for k, v in c.items()) + '\n')
    return ''.join(parts)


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
    dc=None,
    factor_mix=None,
    clients=None,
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
    if dc is not None and rtt_ms != 0.0:
        raise ValueError('--dc and --rtt-ms are exclusive (the data-centre tiers set every site RTT)')
    if factor_mix is not None and factor != 1.0:
        raise ValueError('--factor-mix and --factor are exclusive (the mix sets every host factor)')
    site_rtt, site_factor = site_tiers(n, rtt_ms, factor, dc, factor_mix)
    # D202 ablation: neutral site = factor override (None = machine table) + co-location / heat off
    coloc_lines = 'b_cpu = 0.0\nb_gpu = 0.0\nheat_g = 0.0\n' if coloc == 'off' else ''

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
        f'# generated by sim/tools/site_list.py: n={n} template={template} rtt_ms={rtt_ms:g} factor={factor if factor is not None else "table"} coloc={coloc} profile={profile} base={src}'
        + (f' dc={_mix_str(dc)}' if dc is not None else '')
        + (f' factor_mix={_mix_str(factor_mix)} (per host, quota order)' if factor_mix is not None else '')
        + (f' clients={clients}' if clients is not None else '') + '\n',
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
            f'rtt_ms = {_toml_val(float(site_rtt[i - 1]))}\n'
            f'decode = {_toml_val(tpl["decode"])}\n'
            f'render = {_toml_val(tpl["render"])}\n'
            f'encode = {_toml_val(tpl["encode"])}\n'
            f'cpus = {tpl["cpus"]}\n'
            f'machine = {_toml_val(machine)}\n'
            + (f'factor = {_toml_val(float(site_factor[i - 1]))}\n' if site_factor[i - 1] is not None else '')
            + f'{coloc_lines}\n'
        )

    if clients is not None:
        parts.append(clients_block(clients))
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
    ap.add_argument('--dc', default=None,
                    help='data-centre RTT tiers "rtt_ms:share,..." (sim-dag D; quota order per site; excludes --rtt-ms)')
    ap.add_argument('--factor-mix', default=None,
                    help='host machine-factor tiers "factor:share,..." (sim-dag M; quota order per host; excludes --factor)')
    ap.add_argument('--clients', default=None,
                    help='client class table (sim/setting/clients/*.toml) embedded as [clients] (sim-dag C)')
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
            dc=parse_mix(a.dc) if a.dc else None,
            factor_mix=parse_mix(a.factor_mix) if a.factor_mix else None,
            clients=a.clients,
        )
    except ValueError as e:
        sys.exit(f'site_list: {e}')

    os.makedirs(os.path.dirname(a.out) or '.', exist_ok=True)
    with open(a.out, 'w') as f:
        f.write(text)
    print(a.out)


if __name__ == '__main__':
    main()
