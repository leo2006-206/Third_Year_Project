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


# C: clients in the loop -> client_ms = end-to-end latency (status 200 only), latency_ms stays server-side
C = ['req_idx,latency_ms,status,site,arrive_us,start_us,site_free_us,done_us,client_ms',
     '0,1000,200,s1,0,0,1000000,1000000,1500',
     '1,3000,200,s1,2000000,2000000,5000000,5000000,3500',
     '2,600000,504,s1,4000000,4000000,9000000,9000000,']


class ClientLatency(unittest.TestCase):
    def test_client_ms_is_the_latency_when_present(self):
        s = sa.run_stats(write(C), n_sites=1, window_s=10)
        self.assertAlmostEqual(s['mean_s'], 2.5)      # (1.5 + 3.5) / 2
        self.assertAlmostEqual(s['srv_mean_s'], 2.0)  # (1 + 3) / 2
        self.assertAlmostEqual(s['srv_p99_s'], 2.98)
        self.assertEqual(s['n_504'], 1)

    def test_no_clients_server_equals_end_to_end(self):
        s = sa.run_stats(write(A), n_sites=2, window_s=10)
        self.assertEqual(s['srv_mean_s'], s['mean_s'])
        self.assertEqual(s['srv_p99_s'], s['p99_s'])


class NodePaths(unittest.TestCase):
    def test_root_is_the_testbed_sweep(self):
        self.assertEqual(sa.paths('testbed', '1.2', 600, 4, 'mct', 2038, node='root'),
                         sa.paths('testbed', '1.2', 600, 4, 'mct', 2038))

    def test_node_paths(self):
        d, stem, seq, i, setting = sa.paths('testbed', '0.5', 3600, 8, 'rr', 2039, node='CD')
        self.assertEqual(d, os.path.join(sa.OUT_ROOT, 'dag', 'CD', 'a0.5', 'L3600', 'N8'))
        self.assertEqual(stem, os.path.join(d, 'rr_none_3'))
        self.assertEqual(seq, os.path.join(sa.REPO, 'sim', 'seq', 'scaleup_dag', 'D', 'a0.5', 'N8_L3600_s2039',
                                           'seq_a0.5.csv'))  # C reuses D's seqs
        self.assertEqual(setting, os.path.join(sa.REPO, 'sim', 'setting', 'scaleup', 'dag', 'CD', 'n8.toml'))
        self.assertEqual(i, 3)

    def test_points_split_by_node(self):
        a = sa.run_stats(write(A), n_sites=2, window_s=10)
        key = dict(profile='testbed', alpha='1.2', length=10, n=2, policy='rr', seed=1)
        rows = sa.point_rows([dict(key, node='root', **a), dict(key, node='D', **a)])
        self.assertEqual([r['node'] for r in rows], ['root', 'D'])
        self.assertNotIn('node', sa.point_rows([dict(key, **a)])[0])  # old sweep summary unchanged

    def test_node_run_defaults_to_the_dag_grid(self):
        # --node without --ns = the DAG N (<= 128: no N 256 / 512 settings exist); plain run = the testbed grid
        ap = sa.build_parser()
        self.assertEqual(len(sa.jobs_of(sa.resolve(ap.parse_args(['run', '--node', 'C'])))), 2772)
        self.assertEqual(len(sa.jobs_of(sa.resolve(ap.parse_args(['run'])))), 3168)
        self.assertEqual(sa.resolve(ap.parse_args(['run', '--node', 'D', '--ns', '4'])).ns, [4])


    def test_old_summary_ignores_root_node_key(self):
        # BUG 2: non-dag summary must not split points or crash if a testbed summary.json has node='root'
        import json
        with tempfile.TemporaryDirectory() as tmp:
            orig = sa.OUT_ROOT
            try:
                sa.OUT_ROOT = tmp
                a = sa.run_stats(write(A), n_sites=2, window_s=10)
                base = dict(profile='testbed', alpha='1.2', length=10, n=2, policy='rr', sim_seed=1,
                            csv_bytes=100, tfs_bytes=50, sim_s=0.1, total_s=0.2, **a)
                d = os.path.join(tmp, 'testbed', 'a1.2', 'L10', 'N2')
                os.makedirs(d)
                with open(os.path.join(d, 'rr_none_1.summary.json'), 'w') as f:
                    json.dump(dict(base, seed=2037), f)
                with open(os.path.join(d, 'rr_none_2.summary.json'), 'w') as f:
                    json.dump(dict(base, seed=2038, sim_seed=2, node='root'), f)
                out_dir = os.path.join(tmp, 'summary')
                sa.main(['summary', '--out', out_dir])
                with open(os.path.join(out_dir, 'points.csv')) as f:
                    lines = f.read().splitlines()
                self.assertEqual(len(lines), 2)  # header + 1 merged point (2 seeds)
                self.assertNotIn('node', lines[0].split(','))
            finally:
                sa.OUT_ROOT = orig

    def test_one_invokes_sim_with_repo_cwd(self):
        # BUG 3: one() must pass cwd=REPO to sim so repo-relative model paths resolve from any working dir
        from unittest import mock
        captured = {}
        def fake_run(cmd, **kw):
            captured['cmd'] = cmd
            captured['cwd'] = kw.get('cwd')
            raise RuntimeError('stop_after_sim_call')
        with tempfile.TemporaryDirectory() as tmp:
            orig_out = sa.OUT_ROOT
            try:
                sa.OUT_ROOT = tmp
                with mock.patch.object(sa.subprocess, 'run', side_effect=fake_run):
                    with self.assertRaisesRegex(RuntimeError, 'stop_after_sim_call'):
                        sa.one('1.2', 600, 4, 'mct', 2037, node='C')
                self.assertEqual(captured.get('cwd'), sa.REPO)
            finally:
                sa.OUT_ROOT = orig_out


class Features(unittest.TestCase):
    """Feature-set runs on the settings DAG (launcher H95, ticket F1)."""

    def test_feature_sets(self):
        self.assertEqual(sa.FEATURE_SETS, ['none', 'SlfuAlfu', 'SlfuAlfuP', 'SlfuAlfuC', 'SlfuAlfuCP'])

    def test_none_paths_unchanged(self):
        self.assertEqual(sa.paths('testbed', '1.2', 600, 4, 'mct', 2038, node='CDM', features='none'),
                         sa.paths('testbed', '1.2', 600, 4, 'mct', 2038, node='CDM'))

    def test_feature_paths_node(self):
        d, stem, seq, i, setting = sa.paths('testbed', '1.2', 600, 4, 'mct', 2038, node='CDM', features='SlfuAlfuC')
        d0, _, seq0, _, setting0 = sa.paths('testbed', '1.2', 600, 4, 'mct', 2038, node='CDM')
        self.assertEqual((d, seq, setting), (d0, seq0, setting0))  # same seqs (CRN) and sites as feature none
        self.assertEqual(stem, os.path.join(d, 'mct_SlfuAlfuC_2'))

    def test_feature_root_goes_to_dag_root_not_the_testbed_sweep(self):
        d, stem, seq, _, setting = sa.paths('testbed', '0.5', 3600, 8, 'esce', 2037, node='root', features='SlfuAlfu')
        d0, _, seq0, _, setting0 = sa.paths('testbed', '0.5', 3600, 8, 'esce', 2037, node='root')
        self.assertEqual(d, os.path.join(sa.OUT_ROOT, 'dag', 'root', 'a0.5', 'L3600', 'N8'))
        self.assertEqual(stem, os.path.join(d, 'esce_SlfuAlfu_1'))
        self.assertEqual((seq, setting), (seq0, setting0))

    def test_feature_counters_from_resolved(self):
        f = tempfile.NamedTemporaryFile('w', suffix='.toml', delete=False)
        f.write('[run]\nasset_file_hits = "30"\nasset_file_misses = "10"\ncoalesce_followers = "2"\n'
                'pushed_jobs = "7"\nprefetch_read = "5"\nrequests = "40"\nsegment_hits = "8"\nsegment_adds = "20"\n'
                'bin = "sim"\n\n[setup]\nlb = "mct"\n')
        f.close()
        c = sa.feature_counters(f.name)
        self.assertEqual((c['segment_hits'], c['asset_file_hits'], c['coalesce_followers'], c['pushed_jobs']),
                         (8, 30, 2, 7))
        self.assertEqual(c['prefetch_readers'], 0)  # missing counter = 0 (feature off)
        self.assertAlmostEqual(c['seg_hit_share'], 8 / 40)
        self.assertAlmostEqual(c['asset_file_hit'], 30 / 40)

    def test_prefetch_busy_clipped_to_window(self):
        # pushed jobs: start = select + queue, busy = asset + work; window 10 s
        lines = ['target,trigger,issue_ms,select_ms,site,queue_ms,asset_ms,work_ms,publish_ms,readers,outcome',
                 'a,1,1000,1000,s1,0,500,1500,3000,1,cache added',      # 2 s
                 'b,2,8000,8000,s2,1000,1000,2000,12000,0,not read']    # starts 9 s, 3 s busy -> 1 s in window
        self.assertAlmostEqual(sa.prefetch_busy_s(write(lines), window_s=10), 3.0)

    def test_feature_run_cli(self):
        ap = sa.build_parser()
        a = sa.resolve(ap.parse_args(['run', '--node', 'CDM', '--features', 'SlfuAlfuCP']))
        self.assertEqual(a.features, 'SlfuAlfuCP')
        self.assertEqual(sa.resolve(ap.parse_args(['run', '--node', 'C'])).features, 'none')
        with self.assertRaises(SystemExit):
            ap.parse_args(['run', '--features', 'Slfu'])

    def test_one_uses_the_feature_setup(self):
        from unittest import mock
        captured = {}
        def fake_run(cmd, **kw):
            captured['cmd'] = cmd
            raise RuntimeError('stop')
        with tempfile.TemporaryDirectory() as tmp:
            orig = sa.OUT_ROOT
            try:
                sa.OUT_ROOT = tmp
                with mock.patch.object(sa.subprocess, 'run', side_effect=fake_run):
                    with self.assertRaisesRegex(RuntimeError, 'stop'):
                        sa.one('1.2', 600, 4, 'throttled2', 2037, node='CDM', features='SlfuAlfuP')
            finally:
                sa.OUT_ROOT = orig
        setup = captured['cmd'][captured['cmd'].index('--setup') + 1]
        self.assertEqual(setup, os.path.join(sa.REPO, 'sim', 'setup', 'throttled2_SlfuAlfuP.toml'))

    def test_points_split_by_features(self):
        a = sa.run_stats(write(A), n_sites=2, window_s=10)
        key = dict(profile='testbed', alpha='1.2', length=10, n=2, policy='rr', seed=1, node='D')
        rows = sa.point_rows([dict(key, features='SlfuAlfu', **a), dict(key, features='none', **a)])
        self.assertEqual([r['features'] for r in rows], ['none', 'SlfuAlfu'])  # FEATURE_SETS order
        self.assertNotIn('features', sa.point_rows([dict(key, **a)])[0])  # DAG summary (none) unchanged


if __name__ == '__main__':
    unittest.main()
