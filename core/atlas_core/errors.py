"""The one error type that the front doors understand, and the boundary that turns every module's own errors into it."""
from __future__ import annotations

from typing import Any, NoReturn


class AtlasError(Exception):
    def __init__(self, message: str, code: str = "error", **details: Any):
        super().__init__(message)
        self.code = code
        self.details = details

    def as_dict(self) -> dict:
        return {"error": str(self), "code": self.code, **self.details}


class Refused(RuntimeError):
    """Base for a module's own error that is not a ValueError but is still an answer for the caller, not a crash."""


def fail(message: str, code: str = "invalid", **details: Any) -> NoReturn:
    raise AtlasError(message, code, **details)


def missing_part(e: ImportError) -> AtlasError:
    """What to say when a module or package that something needs is not there. It is never skipped in silence."""
    part = ".".join(x for x in (e.name, getattr(e, "name_from", None)) if x) or str(e)      # `from . import x` names x apart from the package
    return AtlasError(f"this installation is incomplete: '{part}' is missing. Install Atlas again; your home stays as it is.", "part_missing", part=part)


def operation(fn):
    """A function that the command line, the MCP gateway, the web page and the scheduler may call."""
    def inner(*a, **kw):
        try:
            return fn(*a, **kw)
        except AtlasError:
            raise
        except ImportError as e:
            raise missing_part(e) from e
        except (Refused, ValueError, FileNotFoundError) as e:
            raise AtlasError(str(e), getattr(e, "code", e.__class__.__name__.lower())) from e
    inner.__name__ = fn.__name__
    inner.__doc__ = fn.__doc__
    return inner
