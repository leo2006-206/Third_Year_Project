#!/usr/bin/env python3
"""Known-answer tests for sim/tools/dag_nodes.py (sim-dag B1 / B2)."""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import dag_nodes  # noqa: E402


class TestDagNodes(unittest.TestCase):
    def test_lattice(self):
        self.assertEqual(dag_nodes.NODES, ['root', 'C', 'D', 'M', 'CD', 'CM', 'DM', 'CDM'])

    def test_site_classes_follow_the_setting(self):
        # (rtt_ms, factor) per site, same rules as the written settings
        self.assertEqual(dag_nodes.site_classes('root', 3), [(0.0, 1.0)] * 3)
        self.assertEqual(dag_nodes.site_classes('C', 2), [(0.0, 1.0)] * 2)
        self.assertEqual(dag_nodes.site_classes('D', 3), [(7.0, 1.0), (20.0, 1.0), (100.0, 1.0)])
        self.assertEqual(dag_nodes.site_classes('M', 3), [(0.0, 1.0), (0.0, 1.0), (0.0, 1.2)])
        self.assertEqual(dag_nodes.site_classes('CDM', 6)[4], (7.0, 1.2))  # 3rd near site = 3rd factor in order

    def test_node_mu_is_the_mean_class_capacity(self):
        mu = {('1.2', 0.0, 1.0): 0.25, ('1.2', 0.0, 1.2): 0.20, ('1.2', 7.0, 1.0): 0.24,
              ('1.2', 20.0, 1.0): 0.22, ('1.2', 100.0, 1.0): 0.10}
        self.assertAlmostEqual(dag_nodes.node_mu('root', 4, '1.2', mu), 0.25)
        self.assertAlmostEqual(dag_nodes.node_mu('M', 3, '1.2', mu), (0.25 + 0.25 + 0.20) / 3)
        self.assertAlmostEqual(dag_nodes.node_mu('D', 3, '1.2', mu), (0.24 + 0.22 + 0.10) / 3)
        with self.assertRaises(KeyError):
            dag_nodes.node_mu('D', 3, '0.5', mu)  # a missing class is an error, never a default

    def test_classes_needed(self):
        self.assertEqual(sorted(dag_nodes.all_classes()),
                         sorted((r, f) for r in (0.0, 7.0, 20.0, 100.0) for f in (1.0, 1.2, 0.9)))

    def test_seq_family(self):
        # C does not change site capacity -> C nodes reuse the seqs of the node without C
        self.assertEqual({n: dag_nodes.seq_family(n) for n in dag_nodes.NODES},
                         {'root': 'root', 'C': 'root', 'D': 'D', 'M': 'M', 'CD': 'D', 'CM': 'M', 'DM': 'DM',
                          'CDM': 'DM'})

    def test_family_mu_scales_the_root_mu(self):
        # family mu = ticket-04 root mu x node_mu / baseline class mu -> root is EXACTLY the ticket-04 value
        mu = {('1.2', 0.0, 1.0): 0.25, ('1.2', 7.0, 1.0): 0.20, ('1.2', 20.0, 1.0): 0.15, ('1.2', 100.0, 1.0): 0.10}
        root = dag_nodes.MU_ROOT['1.2']
        self.assertEqual(dag_nodes.family_mu('root', 64, '1.2', mu), root)
        self.assertAlmostEqual(dag_nodes.family_mu('D', 1, '1.2', mu), root * 0.20 / 0.25)
        self.assertAlmostEqual(dag_nodes.family_mu('D', 3, '1.2', mu), root * (0.20 + 0.15 + 0.10) / 3 / 0.25)

    def test_seq_root(self):
        self.assertEqual(dag_nodes.seq_root('root'), os.path.join('sim', 'seq', 'scaleup_testbed'))
        self.assertEqual(dag_nodes.seq_root('CDM'), os.path.join('sim', 'seq', 'scaleup_dag', 'DM'))


if __name__ == '__main__':
    unittest.main()
