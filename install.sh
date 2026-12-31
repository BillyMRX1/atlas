#!/bin/sh
# Finds a Python that can run scripts/install.py, which explains itself: sh install.sh --help
here=$(cd "$(dirname "$0")" && pwd)
for p in python3.14 python3.13 python3.12 python3; do
    if command -v "$p" >/dev/null 2>&1 && "$p" -c 'import sys; sys.exit(sys.version_info < (3, 12))' 2>/dev/null; then
        exec "$p" "$here/scripts/install.py" "$@"
    fi
done
if command -v uv >/dev/null 2>&1; then
    exec uv run --no-project --python 3.12 "$here/scripts/install.py" "$@"
fi
echo "Python 3.12 or later, or uv, is needed. Nothing was done." >&2
echo "uv: https://docs.astral.sh/uv/getting-started/installation/   Python: https://www.python.org/downloads/" >&2
exit 3
