@echo off
rem Start the CPQ to RCA app on this computer: http://127.0.0.1:8080
rem Everything runs through python -m ..., so it also works where Device Guard / AppLocker blocks pip.exe and
rem other launchers in .venv\Scripts. First run installs the app and the browser used for Revenue Settings.
setlocal
cd /d "%~dp0"
set PY=.venv\Scripts\python.exe
if not exist "%PY%" (
  echo Creating .venv ...
  py -3 -m venv .venv 2>nul || python -m venv .venv
)
if not exist "%PY%" (
  echo Could not create .venv: install Python 3.10+ from python.org with "Add python.exe to PATH" ticked.
  exit /b 1
)
if not exist .venv\installed.ok (
  echo Installing the app - first start only, a few minutes ...
  "%PY%" -m pip install -q --upgrade pip || goto :failed
  "%PY%" -m pip install -q -e ".[browser]" || goto :failed
  "%PY%" -m playwright install chromium || echo Note: browser install failed; switching Revenue Settings from the app will not work, everything else will.
  echo ok> .venv\installed.ok
)
where sf >nul 2>nul || echo Note: Salesforce CLI (sf) not found; "Log in with Salesforce" needs it. Pasting an SFDX auth URL works without it.
start "" http://127.0.0.1:8080
"%PY%" -m cpq2rca serve --runs runs
exit /b %errorlevel%

:failed
echo Install failed: see the message above. Run start-app.cmd again after fixing it.
exit /b 1
