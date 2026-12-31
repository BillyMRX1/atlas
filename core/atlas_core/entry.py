"""Entry points of the installed package. The platform check comes first."""
import sys
from contextlib import contextmanager

from . import platforms, require_platform
from .errors import missing_part


@contextmanager
def _complete(program: str):
    """A package that is missing means a damaged installation, not a fault to debug."""
    try:
        yield
    except ImportError as e:
        raise SystemExit(f"{program}: {missing_part(e)}") from None


def cli() -> None:
    require_platform("atlas")
    platforms.utf8_streams()
    with _complete("atlas"):
        from .cli import main
        sys.exit(main())


def mcp() -> None:
    require_platform("atlas-mcp")
    platforms.utf8_streams()
    with _complete("atlas-mcp"):
        from .gateway import main
        sys.exit(main())
