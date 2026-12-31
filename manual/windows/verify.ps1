# Checks Atlas on this computer. Installs nothing outside a temporary folder. Details: ..\verify.py --help
# If Windows does not let you run scripts, leave that setting alone and run:   py -3 verify.py   (or: uv run --no-project --python 3.12 verify.py)
$check = Join-Path (Split-Path -Parent $PSScriptRoot) 'verify.py'
foreach ($v in '-3.14', '-3.13', '-3.12') {
    if (Get-Command py -ErrorAction SilentlyContinue) {
        & py $v -c 'pass' 2>$null
        if ($LASTEXITCODE -eq 0) { & py $v $check @args; exit $LASTEXITCODE }
    }
}
if (Get-Command uv -ErrorAction SilentlyContinue) { & uv run --no-project --python 3.12 $check @args; exit $LASTEXITCODE }
if (Get-Command python -ErrorAction SilentlyContinue) {
    & python -c 'import sys; sys.exit(sys.version_info < (3, 12))' 2>$null
    if ($LASTEXITCODE -eq 0) { & python $check @args; exit $LASTEXITCODE }
}
Write-Host 'BLOCKED: Python 3.12 or later, or uv (https://docs.astral.sh/uv/), is needed.'
exit 3
