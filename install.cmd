@echo off
rem Finds a Python that can run scripts\install.py, which explains itself: install.cmd --help
setlocal
for %%v in (3.14 3.13 3.12) do (
    py -%%v -c "pass" >nul 2>nul && (
        py -%%v "%~dp0scripts\install.py" %*
        goto :end
    )
)
python -c "import sys; sys.exit(sys.version_info < (3, 12))" >nul 2>nul && (
    python "%~dp0scripts\install.py" %*
    goto :end
)
where uv >nul 2>nul && (
    uv run --no-project --python 3.12 "%~dp0scripts\install.py" %*
    goto :end
)
echo Python 3.12 or later, or uv, is needed. Nothing was done. 1>&2
echo uv: https://docs.astral.sh/uv/getting-started/installation/   Python: https://www.python.org/downloads/ 1>&2
exit /b 3
:end
exit /b %errorlevel%
