#!/usr/bin/env python3
"""Tests for site_axis.py run_stats / point_rows on hand-made CSVs with known answers (sim-scaleup ticket 05, seam S4)."""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import site_axis as sa  # noqa: E402

COLS = 'req_idx,latency_ms,status,site,arrive_us,start_us,site_free_us,done_us'
# A: 2 sites, window 10 s. 200 latencies 1, 3, 2 s; one 504 on s2 that runs past the window.
A = [COLS,
     '0,1000,200,s1,0,0,1000000,1000000',
     '1,3000,200,s1,2000000,2000000,5000000,5000000',
     '2,600000,504,s2,4000000,4000000,12000000,12000000',
     '3,2000,200,s1,6000000,6000000,8000000,8000000']
# B: 1 site, window 10 s, two 4 s requests.
B = [COLS,
     '0,4000,200,s1,0,0,4000000,4000000',
     '1,4000,200,s1,5000000,5000000,9000000,9000000']


def write(lines):
    f = tempfile.NamedTemporaryFile('w', suffix='.csv', delete=False)
    f.write('\n'.join(lines) + '\n')
    f.close()
    return f.name


class RunStats(unittest.TestCase):
    def test_a(self):
        s = sa.run_stats(write(A), n_sites=2, window_s=10)
        self.assertEqual((s['n_req'], s['n_200'], s['n_504'], s['n_other']), (4, 3, 1, 0))
        self.assertAlmostEqual(s['mean_s'], 2.0)
        self.assertAlmostEqual(s['p50_s'], 2.0)
        self.assertAlmostEqual(s['p90_s'], 2.8)
        self.assertAlmostEqual(s['p99_s'], 2.98)
        self.assertAlmostEqual(s['util'], 0.6)            # busy s1 6 s + s2 6 s (clipped at 10) / (2 x 10)
        self.assertAlmostEqual(s['pick_cv'], 0.5)         # picks 3 / 1: pstdev 1 / mean 2
        self.assertAlmostEqual(s['pick_max_over_mean'], 1.5)
        self.assertEqual(s['sites_used'], 2)
        self.assertAlmostEqual(s['little_ratio'], 1.2 / 1.4)  # in system 12 s / 10; lambda 0.4 x W 3.5

    def test_b_unused_site_counts_zero(self):
        s = sa.run_stats(write(B), n_sites=3, window_s=10)
        self.assertAlmostEqual(s['mean_s'], 4.0)
        self.assertAlmostEqual(s['util'], 8 / 30)
        self.assertEqual(s['sites_used'], 1)
        self.assertAlmostEqual(s['pick_max_over_mean'], 3.0)  # picks 2, 0, 0


class Points(unittest.TestCase):
    def test_mean_and_t_ci_over_seeds(self):
        a = sa.run_stats(write(A), n_sites=2, window_s=10)
        b = sa.run_stats(write(B), n_sites=2, window_s=10)
        key = dict(profile='testbed', alpha='1.2', length=10, n=2, policy='rr')
        rows = sa.point_rows([dict(key, seed=1, **a), dict(key, seed=2, **b)])
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual(r['n_seeds'], 2)
        self.assertAlmostEqual(r['mean_s'], 3.0)
        self.assertAlmostEqual(r['mean_s_ci'], 12.706 * 2 ** 0.5 / 2 ** 0.5, places=3)  # t(1) x sd / sqrt 2

    def test_one_seed_has_no_ci(self):
        a = sa.run_stats(write(A), n_sites=2, window_s=10)
        r = sa.point_rows([dict(profile='testbed', alpha='1.2', length=10, n=2, policy='rr', seed=1, **a)])[0]
        self.assertEqual(r['mean_s_ci'], '')


if __name__ == '__main__':
    unittest.main()
