"""Entry points of the installed package. The platform check comes first: other modules import macOS/Unix-only parts."""
import sys

from . import require_platform


def cli() -> None:
    require_platform("atlas")
    from .cli import main
    sys.exit(main())


def mcp() -> None:
    require_platform("atlas-mcp")
    from .gateway import main
    sys.exit(main())
