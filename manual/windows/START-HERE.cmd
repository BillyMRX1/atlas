@echo off
rem Checks Atlas on this desktop and leaves one evidence file in the folder results. Details: READ-ME-FIRST.txt
setlocal
cd /d "%~dp0"
if not exist "%~dp0verify.py" (
    echo BLOCKED: this file is alone. Unpack the whole ZIP first: right-click it, Extract All. 1>&2
    set "code=3"
    goto :wait
)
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
where uv >nul 2>nul && (
    uv run --no-project --python 3.12 "%~dp0verify.py" --with-pi --out "%~dp0results" %*
    goto :end
)
echo BLOCKED: Python 3.12 or later, or uv, is needed. Nothing was done. 1>&2
echo Install uv from https://docs.astral.sh/uv/getting-started/installation/ 1>&2
set "code=3"
goto :wait
:end
set "code=%errorlevel%"
echo The evidence file is in the folder: %~dp0results
:wait
if not defined ATLAS_NO_PAUSE pause
exit /b %code%
