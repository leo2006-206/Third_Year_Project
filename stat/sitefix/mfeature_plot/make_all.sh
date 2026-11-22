#!/usr/bin/env bash
# Regenerate every multi-feature figure in stat/sitefix/mfeature_plot/<group>/ (11-21, D134 / D135).
# Per group: compare_plot.py (<group>_ratio / _where + stdout.txt), study_plot.py (D117 / policy / load figures +
# stdout_<mode>.txt), multi_plot.py per seq for the a1.2 c1 + a1.2 c2 seqs of both seeds (multi_seed<S>_run_<seq>.png,
# stdout in logs/). Ideal_PSC is kept as made on 11-10 (not rebuilt here).
# Usage: stat/sitefix/mfeature_plot/make_all.sh   (from the repo root)
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
M=stat/sitefix/mfeature_plot
FP=stat/feature_plot
SETS16="Slfu Alfu C P SlfuAlfu SlfuC SlfuP AlfuC AlfuP CP SlfuAlfuC SlfuAlfuP SlfuCP AlfuCP SlfuAlfuCP"

cmp() {  # group root base title where_title foot labels...
  local g=$1 root=$2 base=$3 title=$4 wt=$5 foot=$6; shift 6
  mkdir -p "$M/$g"
  python3 $FP/compare_plot.py --root "$root" --seeds 2037 2042 --base "$base" --labels "$@" --name "$g" \
    --title "$title" --where-title "$wt" --foot "$foot" --out "$M/$g" > "$M/$g/stdout.txt"
}

multi() {  # group root multi_plot args (--extra LABEL.. [--hits])
  local g=$1 root=$2; shift 2
  mkdir -p "$M/$g/logs"
  for s in 2037 2042; do for q in a1.2_c1 a1.2_c2; do
    python3 $FP/multi_plot.py "$root/seed$s/run_$q" "$@" --out "$M/$g/multi_seed${s}_run_$q.png" \
      > "$M/$g/logs/multi_seed${s}_run_$q.txt"
  done; done
}

# best set: all 16 S / A / C / P subsets (reuse style) + 4x4 pair grid (D117)
cmp best_set stat/sitefix none "Best feature set: all 16 S / A / C / P subsets vs mct none (below 1 = faster)" \
  "Where the time goes: all 16 feature subsets (mean of 8 seqs)" \
  "S = Slfu 100 MiB, A = Alfu 50 MiB / site, C = coalescing, P = prefetch 30 s; SlfuAlfu / SlfuAlfuC = mean of 2 runs." $SETS16
python3 $FP/study_plot.py grid --out $M/best_set > $M/best_set/stdout_grid.txt
multi best_set stat/sitefix --extra SlfuAlfu SlfuAlfuC SlfuAlfuP SlfuAlfuCP  # top contenders only: 16 bars per seq are unreadable

# best effort: greedy add-one path (reuse style) + add-one curve (D117)
cmp best_effort stat/sitefix none "Best-effort set: none -> S -> SA -> SAP -> SACP (below 1 = faster)" \
  "Where the time goes along the add-one path (mean of 8 seqs)" \
  "Path = at each step add the feature that cuts the geomean mean most (study_plot.py addone)." Slfu SlfuAlfu SlfuAlfuP SlfuAlfuCP
python3 $FP/study_plot.py addone --out $M/best_effort > $M/best_effort/stdout_addone.txt
multi best_effort stat/sitefix --extra Slfu SlfuAlfu SlfuAlfuP SlfuAlfuCP

# C vs P on top of the two caches (replaces P_low_load)
cmp c_vs_p stat/sitefix SlfuAlfu "C vs P on top of SlfuAlfu: which one gives the SlfuAlfuCP gain? (below 1 = faster)" \
  "Where the time goes: SlfuAlfu + C / + P / + CP (mean of 8 seqs)" \
  "SlfuAlfuC = mean of 2 runs; SlfuAlfuP / SlfuAlfuCP 1 run." SlfuAlfuC SlfuAlfuP SlfuAlfuCP
multi c_vs_p stat/sitefix --extra SlfuAlfu SlfuAlfuC SlfuAlfuP SlfuAlfuCP

# memory: same total memory as ONE segment cache (SlfuEq), parts alone, bin-cache base (B8lfuAlfu)
cmp memory stat/sitefix SlfuAlfu "Memory control: is SlfuAlfu's gain just more memory? (vs SlfuAlfu, below 1 = faster)" \
  "Where the time goes: SlfuAlfu vs its parts, equal-memory S, bin-cache base (mean of 8 seqs)" \
  "SlfuEq = one segment cache with SlfuAlfu's total memory (c1 400 MiB, c2 300 MiB), 2 runs; B8lfuAlfu = bin cache 50+50 MiB thr 8 s lfu + Alfu." \
  Slfu Alfu SlfuEq B8lfuAlfu
multi memory stat/sitefix --hits --extra Slfu Alfu SlfuAlfu SlfuEq B8lfuAlfu

# PSC on BBC: alone (vs none, Slfu / C as reference) and on top of SlfuAlfu (2 runs each) - not in the 2^4 factorial
cmp_named() {  # group name root base title where_title foot labels...
  local g=$1 n=$2 root=$3 base=$4 title=$5 wt=$6 foot=$7; shift 7
  mkdir -p "$M/$g"
  python3 $FP/compare_plot.py --root "$root" --seeds 2037 2042 --base "$base" --labels "$@" --name "$n" \
    --title "$title" --where-title "$wt" --foot "$foot" --out "$M/$g" > "$M/$g/stdout_$n.txt"
}
cmp_named psc psc_alone stat/sitefix none "PSC alone vs mct none, next to Slfu and C (below 1 = faster)" \
  "Where the time goes: PSC alone vs Slfu / C (mean of 8 seqs)" \
  "PSC11 = partial segment cache 50 MiB, start 1 s step 1 s (D108); PSC0.5-0.5 = start 0.5 s step 0.5 s (tuning)." \
  Slfu C PSC11 PSC0.5-0.5
cmp_named psc psc_on_SlfuAlfu stat/sitefix SlfuAlfu "PSC on top of SlfuAlfu: does it add anything? (below 1 = faster)" \
  "Where the time goes: SlfuAlfu vs SlfuAlfu + PSC11 (mean of 8 seqs)" \
  "SlfuAlfuPSC11 = 2 runs per seq (mean); S catches the repeats first -> few PSC creates / rebuilds." SlfuAlfuPSC11
multi psc stat/sitefix --hits --extra Slfu C PSC11 PSC0.5-0.5 SlfuAlfu SlfuAlfuPSC11

# Ideal PSC show (FAKE, seed 2037 only, all 4 seqs; D107 + D137 SlfuAlfuPSC11 / Alfu 11-22)
mkdir -p $M/Ideal_PSC/logs
python3 $FP/compare_plot.py --root stat/psc_ideal --seeds 2037 --base none --fake --name Ideal_PSC \
  --labels Slfu Alfu PSC11 AlfuPSC11 SlfuAlfu SlfuAlfuPSC11 \
  --title "Ideal-world PSC show: features vs mct none (below 1 = faster)" \
  --where-title "Where the time goes on the ideal PSC show (mean of 4 seqs)" \
  --foot "Seed 2037 only, show-only seqs (temp/psc_ideal/gen_seq.py); SlfuAlfuPSC11 + Alfu added 11-22 (D137)." \
  --out $M/Ideal_PSC > $M/Ideal_PSC/stdout.txt
for q in a0.5_c1 a0.5_c2 a1.2_c1 a1.2_c2; do
  python3 $FP/multi_plot.py stat/psc_ideal/seed2037/run_$q --hits --extra Slfu Alfu PSC11 AlfuPSC11 SlfuAlfu SlfuAlfuPSC11 \
    --out $M/Ideal_PSC/multi_seed2037_run_$q.png > $M/Ideal_PSC/logs/multi_seed2037_run_$q.txt
done

# policy x features (study_plot only: compare_plot / multi_plot are mct-only)
python3 $FP/study_plot.py policy --out $M/policy_feature > $M/policy_feature/stdout_policy.txt

# low load rho 0.6: 0.6 vs 0.8 (study_plot) + rho 0.6 alone in the reuse style
python3 $FP/study_plot.py lowload --out $M/low_load > $M/low_load/stdout_lowload.txt
cmp low_load stat/sitefix_rho0.6 none "Low load (rho 0.6): features vs mct none (below 1 = faster)" \
  "Where the time goes at rho 0.6 (mean of 8 seqs)" "rho 0.6 seqs (D118), none = 2 runs." Slfu Alfu C P SlfuAlfu SlfuAlfuCP
multi low_load stat/sitefix_rho0.6 --extra Slfu Alfu C P SlfuAlfu SlfuAlfuCP

# high load 0.8 / 1.2 / 1.6 (study_plot only: no none run per load to be a base)
python3 $FP/study_plot.py highload --out $M/high_load > $M/high_load/stdout_highload.txt
# 1 h long runs (D125 / D127; one seq seed 2037 c1 a1.2): over time + whole-run stats + breakdown with hit lines (mct runs)
mkdir -p $M/long_run
python3 $FP/study_plot.py long --out $M/long_run > $M/long_run/stdout_long.txt
mkdir -p $M/long_run/logs
for c in c1 c2; do  # c2 + c1 SlfuAlfuC / SlfuAlfuP added 11-22 (D138)
  python3 $FP/multi_plot.py stat/long3600/seed2037/run_a1.2_$c --hits --extra SlfuAlfu SlfuAlfuC SlfuAlfuP SlfuAlfuCP SlfuAlfuPSC11 \
    --out $M/long_run/multi_seed2037_run_a1.2_$c.png > $M/long_run/logs/multi_seed2037_run_a1.2_$c.txt
done
python3 servers_benchmark/sequences/plot_seq.py servers_benchmark/sequences/long3600/seq_a1.2_case1.csv \
  servers_benchmark/sequences/long3600/seq_a1.2_case2.csv --duration 3600 --bin 30 --out-dir $M/long_run > $M/long_run/stdout_seq.txt
echo "done -> $M"
