#!/bin/sh
# Checks Atlas on this computer. Installs nothing outside a temporary folder. Details: ../verify.py --help
here=$(cd "$(dirname "$0")/.." && pwd) || exit 3
for p in python3.14 python3.13 python3.12 python3; do
  if command -v "$p" >/dev/null 2>&1 && "$p" -c 'import sys; sys.exit(sys.version_info < (3, 12))' 2>/dev/null; then exec "$p" "$here/verify.py" "$@"; fi
done
if command -v uv >/dev/null 2>&1; then exec uv run --no-project --python 3.12 "$here/verify.py" "$@"; fi
echo "BLOCKED: Python 3.12 or later, or uv (https://docs.astral.sh/uv/), is needed." >&2
exit 3
