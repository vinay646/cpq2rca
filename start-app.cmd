@echo off
rem Start the CPQ to RCA app on this computer: http://127.0.0.1:8080
rem First run: creates .venv, installs the app and the browser used for Revenue Settings.
cd /d "%~dp0"
if not exist .venv (
  py -3 -m venv .venv || python -m venv .venv
  .venv\Scripts\python -m pip install -q --upgrade pip
  .venv\Scripts\pip install -q -e ".[browser]"
  .venv\Scripts\python -m playwright install chromium
)
where sf >nul 2>nul || echo Note: Salesforce CLI (sf) not found; "Log in with Salesforce" needs it. Pasting an SFDX auth URL works without it.
start "" http://127.0.0.1:8080
.venv\Scripts\cpq2rca serve --runs runs
