@echo off
setlocal
cd /d "%~dp0"
if not exist runtime\companion.pid (
  echo [svc] no runtime\companion.pid - the companion is not running
  exit /b 0
)
set /p PID=<runtime\companion.pid
taskkill /F /T /PID %PID%
del runtime\companion.pid 2>nul
echo [svc] stopped (pid %PID%)
