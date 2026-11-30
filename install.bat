@echo off
setlocal
cd /d "%~dp0"
set "PY="
where py >nul 2>nul && for /f "delims=" %%v in ('py -3 -c "import sys;print(sys.executable)"') do set "PY=py -3"
if not defined PY (where python >nul 2>nul && set "PY=python")
if not defined PY (where python3 >nul 2>nul && set "PY=python3")
if not defined PY (
  echo [svc] no Python 3.10+ found on PATH. Install one from python.org and re-run.
  pause & exit /b 1
)
%PY% svc\install.py %*
echo.
pause
