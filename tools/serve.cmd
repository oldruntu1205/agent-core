@echo off
rem Start the local console as a detached process (idempotent).
rem Usage: tools\serve.cmd   -- log: %TEMP%\agent_core_serve.log
rem Access host/port/token: env CONSOLE_HOST / CONSOLE_PORT / .env CONSOLE_TOKEN, else config.yaml
setlocal
cd /d "%~dp0.."
netstat -an | findstr ":8787" | findstr "LISTENING" >nul 2>&1
if not errorlevel 1 (
  echo [serve] already listening on 8787, nothing to do
  exit /b 0
)
wscript //nologo "%~dp0serve-hidden.vbs"
echo [serve] started, log: %TEMP%\agent_core_serve.log
endlocal
