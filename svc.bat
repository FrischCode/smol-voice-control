@echo off
setlocal
cd /d "%~dp0"
set SVC_ROOT=%cd%
if exist runtime\venv\Scripts\python.exe (
  runtime\venv\Scripts\python.exe svc\companion.py %*
) else (
  echo [svc] not installed yet - run install.bat first
  pause
)
