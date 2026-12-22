#!/usr/bin/env bash
# Run the whole project on synthetic data with one command. No Kaggle download.
#
#   1. .env with random passwords (only if there is no .env yet)
#   2. the Oracle container and the Python venv
#   3. synthetic loans -> schema -> PD model -> seven monthly batches
#   4. validation and backtest reports
#
# Usage: scripts/demo.sh [--reset]
#   --reset   allow the demo to replace a schema and processed data that already
#             exist. Everything loaded from the real data would be lost.
#
# Needs Docker, Python 3.11+ and bash. The first run also downloads the Oracle
# image. Exit codes: 0 success, 1 a step failed, 2 bad arguments.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

reset=()
case "${1:-}" in
  "") ;;
  --reset) reset=(--reset) ;;
  -h | --help) sed -n '2,15p' "$0"; exit 0 ;;
  *) echo "unknown option '$1' (usage: scripts/demo.sh [--reset])" >&2; exit 2 ;;
esac

# Everything below, child scripts included, writes to the demo folders.
export ECL_PROFILE=demo

if [[ ! -f .env ]]; then
  # A fixed prefix keeps the password valid for Oracle (it must start with a letter).
  secret() { od -An -N12 -tx1 /dev/urandom | tr -d ' \n'; }
  sed -e "s/^ORACLE_PASSWORD=.*/ORACLE_PASSWORD=Sys_$(secret)/" \
      -e "s/^APP_USER_PASSWORD=.*/APP_USER_PASSWORD=Ecl_$(secret)/" .env.example >.env
  echo "created .env with random passwords"
fi

if [[ ! -d .venv ]]; then
  if command -v python3 >/dev/null 2>&1; then python3 -m venv .venv; else python -m venv .venv; fi
fi

# common.sh finds the venv's Python, so it is sourced only once the venv exists.
# shellcheck source=lib/common.sh
source scripts/lib/common.sh

log "Python packages"
"$PYTHON" -m pip install --quiet --disable-pip-version-check -r python/requirements.txt

log "Oracle container (the first start sets up the database and takes a few minutes)"
docker compose up -d
wait_for_db 900

if ((${#reset[@]} == 0)); then
  tables=$(sql_value ECL "SELECT COUNT(*) FROM user_tables")
  if ((tables > 0)) || [[ -f data/processed/loans_dev.csv ]]; then
    die "there is already a schema or processed data here; scripts/demo.sh --reset replaces both with the synthetic demo"
  fi
fi

log "synthetic loans"
"$PYTHON" python/make_demo_data.py
"$PYTHON" python/prepare_data.py --raw data/raw/demo_accepted_loans.csv
rm -f data/incoming/*.csv data/archive/*.csv.gz

bash scripts/setup_db.sh "${reset[@]}"
bash scripts/load_history.sh
"$PYTHON" python/train_pd_model.py
"$PYTHON" python/simulate_months.py
bash scripts/run_all_months.sh
"$PYTHON" python/validate_model.py
"$PYTHON" python/arrears_backtest.py

latest=$(find reports -maxdepth 1 -type d -name '20*' | sort | tail -n 1)
log "demo finished. Everything in it is synthetic."
log "  monthly report      $latest/ecl_report.html"
log "  model and backtest  reports/demo_docs/"
log "  tests               ECL_PROFILE=demo python -m pytest"
