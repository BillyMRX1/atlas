@echo off
rem Atlas MCP gateway (stdio) for Windows. ROOT is the parent of this script's own folder; your data is in
rem %ATLAS_HOME%, so it works from any cwd. The Unix launcher is bin/atlas-mcp; this file must stay ASCII only.
setlocal
set "ROOT=%~dp0.."
if not exist "%ROOT%\.venv\Scripts\python.exe" goto :empty
rem -P and a fixed PYTHONPATH keep files in the cwd from being imported; no bytecode in a read-only version
set "PYTHONPATH=%ROOT%\core"
set PYTHONDONTWRITEBYTECODE=1
"%ROOT%\.venv\Scripts\python.exe" -P -m atlas_core.gateway %*
exit /b %errorlevel%
:empty
echo atlas-mcp: this copy has no Python environment yet; run `uv sync --frozen` in "%ROOT%" 1>&2
exit /b 1
