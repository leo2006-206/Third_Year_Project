#!/bin/bash
# beta sweep / calibration (ticket 04c, D166): seed-2037 mct-none real runs vs SAMPLED sim. Per beta in BETAS and case: sampled setting (sim/tools/sampled_setting.py -> sim/setting/sampled/, gitignored),
# N seeds -> sim/stat/<setting>/ (gitignored), and a CASES file per beta for sim/tools/sim_compare.py.
# Usage: BETAS="0.087 0.095 0.1 0.105 0.115" sim/tools/beta_sweep.sh [N_SEEDS=10] [CASES_DIR=temp/sim04c]
# then: python3 sim/tools/sim_compare.py CASES_DIR/cases_b<beta>.txt   (D166 chose 0.1 this way, validation.md 12-07 04c)
cd "$(dirname "$0")/../.." || exit 1
cargo build -q --release -p rust_sim || exit 1
N=${1:-10}; Q=servers_benchmark/sequences; BIN=target/release/sim
D=${2:-temp/sim04c}; mkdir -p "$D"; CASES=$D/cases_b
# tag | trace setting | real glob | seq
JOBS="
base|calib1_base|stat/calib1/base/run_a1.2_c1/mct_none_[0-9].csv|$Q/seq_a1.2_case1.csv
net0|calib1_net0|stat/calib1/net0/run_a1.2_c1/mct_none_[0-9].csv|$Q/seq_a1.2_case1.csv
net10|calib1_net10|stat/calib1/net10/run_a1.2_c1/mct_none_[0-9].csv|$Q/seq_a1.2_case1.csv
net100|calib1_net100|stat/calib1/net100/run_a1.2_c1/mct_none_[0-9].csv|$Q/seq_a1.2_case1.csv
net200|calib1_net200|stat/calib1/net200/run_a1.2_c1/mct_none_[0-9].csv|$Q/seq_a1.2_case1.csv
swap|calib1_swap|stat/calib1/swap/run_a1.2_c1/mct_none_[0-9].csv|$Q/seq_a1.2_case1.csv
c1pl_rho0.32|calib1_c1pl_rho0.32|stat/calib1/c1pl_rho0.32/run_a1.2_c1/mct_none_[0-9].csv|$Q/rho0.32/seq_a1.2_case1.csv
c2pl_rho0.6|calib1_c2pl_rho0.6|stat/calib1/c2pl_rho0.6/run_a1.2_c1/mct_none_[0-9].csv|$Q/rho0.6/seq_a1.2_case1.csv
load1.0|calib1_load1.0|stat/calib1/load1.0/run_a1.2_c1/mct_none_[0-9].csv|$Q/load1.0/seed2037/seq_a1.2_case1.csv
load2.0|calib1_load2.0|stat/calib1/load2.0/run_a1.2_c1/mct_none_[0-9].csv|$Q/load2.0/seed2037/seq_a1.2_case1.csv
long3600|calib1_long3600|stat/calib1/long3600/run_a1.2_c1/mct_none_[0-9].csv|$Q/long3600/seq_a1.2_case1.csv
sf_a0.5_c1|sitefix_2037_a0.5_c1|stat/sitefix/seed2037/run_a0.5_c1/mct_none_[0-9].csv|$Q/seq_a0.5_case1.csv
sf_a0.5_c2|sitefix_2037_a0.5_c2|stat/sitefix/seed2037/run_a0.5_c2/mct_none_[0-9].csv|$Q/seq_a0.5_case2.csv
sf_a1.2_c1|sitefix_2037_a1.2_c1|stat/sitefix/seed2037/run_a1.2_c1/mct_none_[0-9].csv|$Q/seq_a1.2_case1.csv
sf_a1.2_c2|sitefix_2037_a1.2_c2|stat/sitefix/seed2037/run_a1.2_c2/mct_none_[0-9].csv|$Q/seq_a1.2_case2.csv
"
for beta in ${BETAS:-0.115 0.087}; do
  out_cases=${CASES}${beta}.txt; : > "$out_cases"
  for job in $JOBS; do
    IFS='|' read -r tag st real seq <<< "$job"
    name=${st}_sampled_b${beta}
    python3 sim/tools/sampled_setting.py sim/setting/$st.toml sim/setting/sampled/$name.toml --beta $beta --name $name > /dev/null || exit 1
    a=$(basename "$seq" .csv | sed -E 's/seq_a([0-9.]+)_case([0-9]+)/\1 \2/')
    set -- $a; dir=sim/stat/$name/$(basename "$(dirname "$seq")")/run_a$1_c$2
    for s in $(seq 1 $N); do
      $BIN --setup sim/setup/mct_none.toml --setting sim/setting/sampled/$name.toml --seq "$seq" --seed $s --out "$dir" --log-level off > /dev/null || { echo "FAIL $name seed $s"; exit 1; }
    done
    echo "$tag | $real | $dir/mct_none_*.csv | sim/setting/$st.toml" >> "$out_cases"
  done
done
echo done
