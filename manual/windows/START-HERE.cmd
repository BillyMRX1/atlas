@echo off
rem Checks Atlas on this desktop and leaves one evidence file in the folder results. Details: READ-ME-FIRST.txt
setlocal
cd /d "%~dp0"
if not exist "%~dp0verify.py" (
    echo BLOCKED: this file is alone. Unpack the whole ZIP first: right-click it, Extract All. 1>&2
    set "code=3"
    goto :wait
)
rem Without this, py installs a Python for good where there is none.
set "PYTHON_MANAGER_AUTOMATIC_INSTALL=false"
set "PYLAUNCHER_ALLOW_INSTALL="
for %%v in (3.14 3.13 3.12) do (
    py -%%v -c "pass" >nul 2>nul && (
        py -%%v "%~dp0verify.py" --with-pi --out "%~dp0results" %*
        goto :end
    )
)
python -c "import sys; sys.exit(sys.version_info < (3, 12))" >nul 2>nul && (
    python "%~dp0verify.py" --with-pi --out "%~dp0results" %*
    goto :end
)
where uv >nul 2>nul && goto :uv
echo BLOCKED: Python 3.12 or later, or uv, is needed. Nothing was done. 1>&2
echo Install uv from https://docs.astral.sh/uv/getting-started/installation/ 1>&2
set "code=3"
goto :wait
:uv
rem uv keeps its Python and its downloads in a new folder of this check, which goes again at the end. mkdir fails where the name is taken.
set "own=%TEMP%\atlas-uv-%RANDOM%%RANDOM%%RANDOM%"
mkdir "%own%" || (set "code=3" & goto :wait)
set "UV_CACHE_DIR=%own%\cache"
set "UV_PYTHON_INSTALL_DIR=%own%\python"
set "UV_PYTHON_INSTALL_REGISTRY=0"
set "UV_PYTHON_INSTALL_BIN=0"
uv run --no-project --python 3.12 "%~dp0verify.py" --with-pi --out "%~dp0results" %*
set "code=%errorlevel%"
rmdir /s /q "%own%"
goto :said
:end
set "code=%errorlevel%"
:said
echo The evidence file is in the folder: %~dp0results
:wait
if not defined ATLAS_NO_PAUSE pause
exit /b %code%
