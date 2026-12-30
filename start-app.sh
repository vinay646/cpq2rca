#!/usr/bin/env bash
# Start the CPQ to RCA app on this computer: http://127.0.0.1:8080
# First run: creates .venv, installs the app and the browser used for Revenue Settings.
set -euo pipefail
cd "$(dirname "$0")"
if [ ! -d .venv ]; then
  python3 -m venv .venv
  .venv/bin/python -m pip install -q --upgrade pip
  .venv/bin/python -m pip install -q -e '.[browser]'
  .venv/bin/python -m playwright install chromium
fi
command -v sf >/dev/null || echo "Note: Salesforce CLI (sf) not found; 'Log in with Salesforce' needs it. Pasting an SFDX auth URL works without it."
( sleep 2; (command -v open >/dev/null && open http://127.0.0.1:8080) || (command -v xdg-open >/dev/null && xdg-open http://127.0.0.1:8080) || true ) &
exec .venv/bin/python -m cpq2rca serve --runs runs
