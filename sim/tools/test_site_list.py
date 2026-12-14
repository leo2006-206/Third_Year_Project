#!/usr/bin/env python3
"""Known-answer unit tests for sim/tools/site_list.py."""
import csv
import os
import subprocess
import sys
import tempfile
import tomllib
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.abspath(os.path.join(HERE, '..', '..'))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import site_list  # noqa: E402


class TestSiteList(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.machine_busy = {}
        with open(os.path.join(REPO_ROOT, 'sim/model/machine_busy.csv')) as f:
            for row in csv.DictReader(f):
                cls.machine_busy[row['machine']] = {
                    'cores': float(row['cores']),
                    'gpus': float(row['gpus']),
                }

    def _make_base_toml(self, tmpdir):
        base_path = os.path.join(tmpdir, 'base_sampled.toml')
        subprocess.run(
            [
                sys.executable,
                os.path.join(HERE, 'sampled_setting.py'),
                os.path.join(REPO_ROOT, 'sim/setting/calib1_base.toml'),
                base_path,
                '--name',
                'test_base',
            ],
            cwd=REPO_ROOT,
            check=True,
            capture_output=True,
            text=True,
        )
        return base_path

    def test_rs_gpu_n1_round_trip_and_template_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            base_path = self._make_base_toml(tmp)
            out_path = os.path.join(tmp, 'n1.toml')
            r = subprocess.run(
                [
                    sys.executable,
                    os.path.join(HERE, 'site_list.py'),
                    '--n', '1',
                    '--template', 'rs_gpu',
                    '--rtt-ms', '30',
                    '--profile', 'testbed',
                    '--base', base_path,
                    '--name', 'rs_n1',
                    '--out', out_path,
                ],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
            )
            self.assertEqual(r.returncode, 0, r.stderr)

            with open(base_path, 'rb') as f:
                base_doc = tomllib.load(f)
            with open(out_path, 'rb') as f:
                doc = tomllib.load(f)

            self.assertEqual(doc['name'], 'rs_n1')
            self.assertEqual(doc['profile'], 'testbed')
            self.assertEqual(doc['legs'], base_doc['legs'])
            self.assertEqual(doc['timeouts'], base_doc['timeouts'])
            self.assertEqual(doc['models'], base_doc['models'])

            self.assertEqual(len(doc['site']), 1)
            self.assertEqual(len(doc['host']), 1)

            s = doc['site'][0]
            h = doc['host'][0]
            self.assertEqual(s['host'], h['name'])
            self.assertEqual(s['decode'], 'gpu')
            self.assertEqual(s['render'], 'gpu')
            self.assertEqual(s['encode'], 'cpu')
            self.assertEqual(s['cpus'], 4)
            self.assertEqual(s['machine'], 'rs')
            self.assertEqual(s['rtt_ms'], 30.0)
            self.assertTrue(s['name'].startswith('rs'))
            self.assertTrue(s['addr'])

            self.assertEqual(float(h['cores']), self.machine_busy['rs']['cores'])
            self.assertEqual(float(h['gpus']), self.machine_busy['rs']['gpus'])

    def test_n512_unique_names_hosts_addrs_and_identical_template(self):
        with tempfile.TemporaryDirectory() as tmp:
            base_path = self._make_base_toml(tmp)
            out_path = os.path.join(tmp, 'n512.toml')
            r = subprocess.run(
                [
                    sys.executable,
                    os.path.join(HERE, 'site_list.py'),
                    '--n', '512',
                    '--template', 'rs_gpu',
                    '--rtt-ms', '45.5',
                    '--profile', 'cloud',
                    '--base', base_path,
                    '--name', 'cloud_n512',
                    '--out', out_path,
                ],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
            )
            self.assertEqual(r.returncode, 0, r.stderr)

            with open(out_path, 'rb') as f:
                doc = tomllib.load(f)

            self.assertEqual(doc['name'], 'cloud_n512')
            self.assertEqual(doc['profile'], 'cloud')
            self.assertEqual(len(doc['site']), 512)
            self.assertEqual(len(doc['host']), 512)

            site_names = [s['name'] for s in doc['site']]
            site_hosts = [s['host'] for s in doc['site']]
            site_addrs = [s['addr'] for s in doc['site']]
            host_names = [h['name'] for h in doc['host']]

            self.assertEqual(len(set(site_names)), 512)
            self.assertEqual(len(set(site_hosts)), 512)
            self.assertEqual(len(set(site_addrs)), 512)
            self.assertEqual(len(set(host_names)), 512)
            # One site per host, host name == site's host
            self.assertEqual(site_hosts, host_names)

            # All sites identical except name / host / addr
            expected_common = {
                'rtt_ms': 45.5,
                'decode': 'gpu',
                'render': 'gpu',
                'encode': 'cpu',
                'cpus': 4,
                'machine': 'rs',
                # D202 ablation defaults: neutral machine, no co-location / heat
                'factor': 1.0,
                'b_cpu': 0.0,
                'b_gpu': 0.0,
                'heat_g': 0.0,
            }
            for s in doc['site']:
                stripped = {k: v for k, v in s.items() if k not in ('name', 'host', 'addr')}
                self.assertEqual(stripped, expected_common)

            for h in doc['host']:
                self.assertEqual(float(h['cores']), 32.0)
                self.assertEqual(float(h['gpus']), 1.0)

    def test_om_gpu_template_and_default_base(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_path = os.path.join(tmp, 'om_n4.toml')
            r = subprocess.run(
                [
                    sys.executable,
                    os.path.join(HERE, 'site_list.py'),
                    '--n', '4',
                    '--template', 'om_gpu',
                    '--out', out_path,
                ],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
            )
            self.assertEqual(r.returncode, 0, r.stderr)

            with open(out_path, 'rb') as f:
                doc = tomllib.load(f)

            self.assertEqual(doc['profile'], 'testbed')
            self.assertEqual(len(doc['site']), 4)
            self.assertEqual(len(doc['host']), 4)
            for s, h in zip(doc['site'], doc['host']):
                self.assertTrue(s['name'].startswith('om'))
                self.assertEqual(s['host'], h['name'])
                self.assertEqual(s['machine'], 'om')
                self.assertEqual(s['decode'], 'gpu')
                self.assertEqual(s['render'], 'gpu')
                self.assertEqual(s['encode'], 'cpu')
                self.assertEqual(s['cpus'], 4)
                self.assertEqual(s['rtt_ms'], 0.0)  # D202 default: site RTT 0
                self.assertEqual(s['factor'], 1.0)
                self.assertEqual(float(h['cores']), self.machine_busy['om']['cores'])
                self.assertEqual(float(h['gpus']), self.machine_busy['om']['gpus'])

            self.assertIn('work', doc['models'])
            self.assertIn('asset', doc['models'])
            self.assertIn('body', doc['models'])
            self.assertIn('u', doc['models'])
            self.assertIn('legs', doc)
            self.assertIn('timeouts', doc)

    def test_table_keeps_the_machine_terms(self):
        # --factor table --coloc table: no override keys -> machine factor / co-location / heat from the tables
        with tempfile.TemporaryDirectory() as tmp:
            out_path = os.path.join(tmp, 'rs_table.toml')
            r = subprocess.run(
                [sys.executable, os.path.join(HERE, 'site_list.py'), '--n', '2', '--rtt-ms', '60',
                 '--factor', 'table', '--coloc', 'table', '--out', out_path],
                cwd=REPO_ROOT, capture_output=True, text=True,
            )
            self.assertEqual(r.returncode, 0, r.stderr)
            with open(out_path, 'rb') as f:
                doc = tomllib.load(f)
            for s in doc['site']:
                self.assertEqual(s['rtt_ms'], 60.0)
                for k in ('factor', 'b_cpu', 'b_gpu', 'heat_g'):
                    self.assertNotIn(k, s)

    def test_rejects_invalid_args(self):
        with self.assertRaises(ValueError):
            site_list.render_setting(n=0)
        with self.assertRaises(ValueError):
            site_list.render_setting(n=1, rtt_ms=-1.0)
        with self.assertRaises(ValueError):
            site_list.render_setting(n=1, template='bad_tpl')
        with self.assertRaises(ValueError):
            site_list.render_setting(n=1, profile='bad_prof')

    def test_generated_scaleup_settings_parse(self):
        for prof in ('testbed', 'cloud'):
            for n in (1, 2, 4, 8, 16, 32, 64, 128, 256, 512):
                p = os.path.join(REPO_ROOT, 'sim/setting/scaleup', prof, f'rs_gpu_n{n}.toml')
                self.assertTrue(os.path.exists(p), f'missing {p}')
                with open(p, 'rb') as f:
                    doc = tomllib.load(f)
                self.assertEqual(doc['profile'], prof)
                self.assertEqual(len(doc['site']), n)
                self.assertEqual(len(doc['host']), n)
                self.assertEqual([s['host'] for s in doc['site']], [h['name'] for h in doc['host']])


if __name__ == '__main__':
    unittest.main()
