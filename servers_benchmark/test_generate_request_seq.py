"""Seam S3 (rust_sim spec): generate_request_seq.py CLI output.
- experiment mode stays BYTE-IDENTICAL to the committed sequences/ set (D158 Q3, D161 Q24 guard);
- sim mode (ticket 05): deterministic per seed, req_idx / t_ms / path / viewer_id, viewers prefix-stable across rates.
Run: python3 -m unittest servers_benchmark/test_generate_request_seq.py -v   (~15 s; reads stat/ for experiment mode)"""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import pandas as pd

HERE = Path(__file__).resolve().parent
GEN = HERE / "generate_request_seq.py"


def gen(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(GEN), *args], capture_output=True, text=True)


class TestExperimentModeGuard(unittest.TestCase):
    def test_default_set_byte_identical(self):
        with tempfile.TemporaryDirectory() as t:
            r = gen("--out-dir", t)
            self.assertEqual(r.returncode, 0, r.stderr)
            for f in sorted((HERE / "sequences").glob("*.csv")):
                self.assertEqual((Path(t) / f.name).read_bytes(), f.read_bytes(), f.name)


class TestSimMode(unittest.TestCase):
    def test_deterministic_schema_and_window(self):
        with tempfile.TemporaryDirectory() as t:
            a, b = Path(t) / "a", Path(t) / "b"
            for d in (a, b):
                r = gen("--mode", "sim", "--viewer-rate", "0.05", "--duration", "300", "--alpha", "1.2", "--out-dir", str(d))
                self.assertEqual(r.returncode, 0, r.stderr)
            for name in ("seq_a1.2.csv", "seq_a1.2_viewers.csv", "meta.csv"):
                self.assertEqual((a / name).read_bytes(), (b / name).read_bytes(), name)
            s = pd.read_csv(a / "seq_a1.2.csv")
            self.assertEqual(list(s.columns), ["req_idx", "t_ms", "path", "viewer_id"])
            self.assertEqual(list(s.req_idx), list(range(len(s))))
            self.assertTrue(s.t_ms.is_monotonic_increasing and s.t_ms.min() >= 0 and s.t_ms.max() < 300_000)
            m = pd.read_csv(a / "meta.csv")
            self.assertEqual(int(m.n_requests[0]), len(s))
            self.assertEqual(int(m.viewers_in_window[0]), s.viewer_id.nunique())
            self.assertFalse((a / "seq_a0.5.csv").exists())  # only the asked alpha

    def test_same_viewers_at_a_higher_rate(self):
        """Common random numbers across rates: viewer v has the same path; a higher rate only packs them closer."""
        with tempfile.TemporaryDirectory() as t:
            lo, hi = Path(t) / "lo", Path(t) / "hi"
            for d, rate in ((lo, "0.05"), (hi, "0.15")):
                r = gen("--mode", "sim", "--viewer-rate", rate, "--duration", "300", "--alpha", "0.5", "--out-dir", str(d))
                self.assertEqual(r.returncode, 0, r.stderr)
            vl, vh = pd.read_csv(lo / "seq_a0.5_viewers.csv"), pd.read_csv(hi / "seq_a0.5_viewers.csv")
            self.assertGreater(vh.user_id.max(), vl.user_id.max())
            pd.testing.assert_frame_equal(vh[vh.user_id <= vl.user_id.max()].reset_index(drop=True), vl)
            sl, sh = pd.read_csv(lo / "seq_a0.5.csv"), pd.read_csv(hi / "seq_a0.5.csv")
            self.assertGreater(len(sh), 2 * len(sl))

    def test_cli_refusals(self):
        self.assertNotEqual(gen("--mode", "sim", "--tag", "x").returncode, 0)  # no --viewer-rate
        self.assertNotEqual(gen("--mode", "sim", "--viewer-rate", "0.1", "--rho", "0.6", "--tag", "x").returncode, 0)
        self.assertNotEqual(gen("--mode", "sim", "--viewer-rate", "0.1").returncode, 0)  # no --tag / --out-dir
        self.assertNotEqual(gen("--viewer-rate", "0.1", "--out-dir", "/nonexistent/x").returncode, 0)  # experiment mode


if __name__ == "__main__":
    unittest.main()
