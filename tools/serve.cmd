@echo off
rem Start the local console as a detached process (survives this shell).
rem Usage: tools\serve.cmd   -- log: %TEMP%\agent_core_serve.log
rem The access token comes from .env (CONSOLE_TOKEN).
setlocal
cd /d "%~dp0.."
start "agent-core-serve" /min python main.py serve >> "%TEMP%\agent_core_serve.log" 2>&1
endlocal
