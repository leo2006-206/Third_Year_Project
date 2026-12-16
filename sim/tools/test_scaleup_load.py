#!/usr/bin/env python3
"""Known-answer tests for sim/tools/scaleup_load.py (seam S4): a hand-made 1-site setting with fixed asset 500 /
work 1000 / U 100 / body 200 ms -> busy per job 1.6 s, mu_1 = 1 / 1.6 = 0.625 req/s."""
import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, '..', '..'))
sys.path.insert(0, HERE)

import scaleup_load as sl  # noqa: E402

SIM = os.path.join(REPO, 'target', 'release', 'sim')
SETTING = """name = "cap_test"
[models.asset]
kind = "fixed"
ms = 500.0
[models.work]
kind = "fixed"
ms = 1000.0
[models.u]
kind = "fixed"
ms = 100.0
[models.body]
kind = "fixed"
ms = 200.0
[[site]]
name = "s1"
host = "h1"
rtt_ms = 0.0
decode = "gpu"
render = "gpu"
encode = "cpu"
cpus = 4
machine = "h1"
"""


def run_sim(d, times_ms):
    with open(os.path.join(d, 'setting.toml'), 'w') as f:
        f.write(SETTING)
    with open(os.path.join(d, 'setup.toml'), 'w') as f:
        f.write('lb = "rr"\nfeatures = "none"\n')  # one site: policy irrelevant (mct needs path predictions)
    with open(os.path.join(d, 'seq.csv'), 'w') as f:
        f.write('req_idx,t_ms,path\n' + ''.join(f'{i},{t},/p/{i}\n' for i, t in enumerate(times_ms)))
    out = os.path.join(d, 'out')
    subprocess.run([SIM, '--setup', f'{d}/setup.toml', '--setting', f'{d}/setting.toml', '--seq', f'{d}/seq.csv',
                    '--seed', '1', '--out', out, '--log-level', 'off'], check=True, capture_output=True)
    return os.path.join(out, 'rr_none_1.csv')


@unittest.skipUnless(os.path.exists(SIM), 'build first: cargo build --release -p rust_sim')
class TestCapacity(unittest.TestCase):
    def test_saturated_fixed_site(self):
        # one request every 100 ms for 60 s: offered 10 req/s >> 0.625 -> site busy the whole window
        with tempfile.TemporaryDirectory() as d:
            p = run_sim(d, range(0, 60000, 100))
            r = sl.capacity([p], 60.0)
            self.assertAlmostEqual(r['busy_s'], 1.6, places=6)
            self.assertAlmostEqual(r['mu_busy'], 0.625, places=6)
            self.assertEqual(r['thru'], 37 / 60)  # 37 jobs end by 59.2 s (37 x 1.6), the 38th at 60.8 s
            self.assertAlmostEqual(sl.utilisation(p, 1, 60.0), 1.0, places=6)

    def test_light_load_utilisation(self):
        # one request every 4 s for 60 s: 15 jobs x 1.6 s = 24 s busy -> 0.4
        with tempfile.TemporaryDirectory() as d:
            p = run_sim(d, range(0, 60000, 4000))
            self.assertAlmostEqual(sl.utilisation(p, 1, 60.0), 0.4, places=6)
            self.assertAlmostEqual(sl.utilisation(p, 4, 60.0), 0.1, places=6)


class TestRate(unittest.TestCase):
    def test_viewer_rate(self):
        self.assertAlmostEqual(sl.viewer_rate(1, 0.625, 8.0), 0.0625)
        self.assertAlmostEqual(sl.viewer_rate(512, 0.25, 8.0, rho=0.5), 8.0)
        with self.assertRaises(ValueError):
            sl.viewer_rate(0, 0.25, 8.0)

    def test_pooled_k(self):
        with tempfile.TemporaryDirectory() as d:
            m = os.path.join(d, 'meta.csv')
            with open(m, 'w') as f:
                f.write('alpha,seed,viewer_rate_rps,duration_s,n_requests\n0.5,1,1.0,100,800\n1.2,1,1.0,100,700\n')
            m2 = os.path.join(d, 'meta2.csv')
            with open(m2, 'w') as f:
                f.write('alpha,seed,viewer_rate_rps,duration_s,n_requests\n0.5,2,2.0,100,1000\n')
            self.assertAlmostEqual(sl.pooled_k([m, m2], '0.5'), 1800 / 300)
            self.assertAlmostEqual(sl.pooled_k([m, m2], '1.2'), 7.0)

    def test_make_seqs_per_n_mu(self):
        # mu_n (alpha, N) -> mu overrides the flat mu: viewer rate + index target follow the per-N capacity
        with tempfile.TemporaryDirectory() as d:
            rows = sl.make_seqs(d, {'1.2': 0.25}, {'1.2': 8.0}, [1, 4], [600], [2037], dry=True,
                                mu_n={('1.2', 4): 0.20})
            by_n = {r[1]: r for r in rows}
            self.assertEqual(by_n[1][4], f'{0.8 * 1 * 0.25 / 8:.6f}')  # no override -> flat mu
            self.assertEqual(by_n[4][4], f'{0.8 * 4 * 0.20 / 8:.6f}')
            self.assertEqual(by_n[4][5], f'{0.8 * 4 * 0.20:.4f}')
            with self.assertRaises(KeyError):  # an override for an alpha that is not generated = caller error
                sl.make_seqs(d, {'1.2': 0.25}, {'1.2': 8.0}, [1], [600], [2037], dry=True, mu_n={('0.5', 1): 0.2})


if __name__ == '__main__':
    unittest.main()
