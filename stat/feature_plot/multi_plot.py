#!/usr/bin/env python3
"""Multi-feature overview per sequence (11-10, user): mct with no feature vs EVERY feature run in the run dir,
single and multi-feature labels together (e.g. ideal PSC show: Slfu, PSC11, SlfuAlfu, AlfuPSC11). Same layout as
the family plots (feature_breakdown.py) without the per-feature hit line.

Usage: stat/feature_plot/multi_plot.py <run dir> [--policy mct] [--out PNG] [--extra LABEL..]
  e.g. stat/feature_plot/multi_plot.py stat/psc_ideal/seed2037/run_a1.2_c2 --out stat/psc_ideal/feature_plot/multi_seed2037_run_a1.2_c2.png
  --extra LABEL.. = only these labels (default: all labels present, FEATURE_STYLE order).
Left: queue (site queue + central wait) / work / asset + net / total as % of no feature (100 %), black marker = queue per site render.
Right: mean time per request stacked + rank badges.
"""
from feature_breakdown import main

if __name__ == "__main__":
    main([], "Features", "multi", __doc__)
