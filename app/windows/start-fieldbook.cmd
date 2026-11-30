@echo off
rem Off-Grid Fieldbook for Windows: starts the local server and opens http://127.0.0.1:8700 in your browser.
rem Nothing autostarts. Close this window to stop Fieldbook (and a library reader it started).
rem   start-fieldbook.cmd          this PC only
rem   start-fieldbook.cmd -Lan     phones on the home network can open it too (they can read, not change records)
setlocal
set "HERE=%~dp0"
set "PY="
where py >nul 2>&1 && set "PY=py -3"
if not defined PY ( where python >nul 2>&1 && set "PY=python" )
if not defined PY (
  echo Python 3 was not found. Install it from python.org, then run this again.
  pause
  exit /b 1
)
%PY% -c "import socket,sys; socket.create_connection(('127.0.0.1',8700),0.5)" >nul 2>&1
if not errorlevel 1 (
  echo Fieldbook is already running. Opening it.
  start "" "http://127.0.0.1:8700/"
  exit /b 0
)
title Off-Grid Fieldbook (close this window to stop)
%PY% -I "%HERE%server.py" --open %*
if errorlevel 1 pause
endlocal
