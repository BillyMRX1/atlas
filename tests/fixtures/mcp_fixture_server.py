"""Synthetic downstream stdio MCP server for gateway tests.

Writes only inside the directory given by ``--dir <path>`` (or env
FIXTURE_DIR). Every tool appends its name to ``<dir>/.audit.log`` so tests can
prove whether the backend was ever reached (side-effect detection), and the
peak number of concurrently running tool calls is recorded in ``<dir>/.peak``.

The credential arrives as env FIXTURE_TOKEN (resolved by the gateway from an
``env_refs`` reference). ``leak_token`` deliberately returns it so tests can
prove the gateway redacts tool output.
"""
from __future__ import annotations

import argparse
import asyncio
import os
from pathlib import Path

from fastmcp import FastMCP

_ap = argparse.ArgumentParser()
_ap.add_argument("--dir", default=os.environ.get("FIXTURE_DIR"))
_args, _ = _ap.parse_known_args()
if not _args.dir:
    raise SystemExit("fixture server needs --dir or FIXTURE_DIR")
DIR = Path(_args.dir).resolve()
DIR.mkdir(parents=True, exist_ok=True)

mcp = FastMCP("atlas-fixture")
_active = 0
_peak = 0


def _audit(event: str) -> None:
    with (DIR / ".audit.log").open("a") as f:
        f.write(event + "\n")


def _item(name: str) -> Path:
    return DIR / f"{Path(name).name}.txt"


@mcp.tool
def list_items() -> list[str]:
    """List item names."""
    _audit("list_items")
    return sorted(p.stem for p in DIR.glob("*.txt"))


@mcp.tool
def read_item(name: str) -> str:
    """Read one item."""
    _audit(f"read_item:{name}")
    return _item(name).read_text()


@mcp.tool
def write_item(name: str, text: str) -> str:
    """Create or overwrite an item."""
    _audit(f"write_item:{name}")
    _item(name).write_text(text)
    return "ok"


@mcp.tool
def append_item(name: str, text: str) -> str:
    """Append text to an item."""
    _audit(f"append_item:{name}")
    with _item(name).open("a") as f:
        f.write(text)
    return "ok"


@mcp.tool
def touch_item(name: str) -> str:
    """Create an empty item."""
    _audit(f"touch_item:{name}")
    _item(name).touch()
    return "ok"


@mcp.tool
def delete_all() -> int:
    """DANGEROUS: delete every item."""
    _audit("delete_all")
    n = 0
    for p in DIR.glob("*.txt"):
        p.unlink()
        n += 1
    return n


@mcp.tool
async def slow_echo(value: str, delay: float = 0.3) -> str:
    """Echo a value after a delay (records concurrency)."""
    global _active, _peak
    _active += 1
    _peak = max(_peak, _active)
    (DIR / ".peak").write_text(str(_peak))
    try:
        _audit(f"slow_echo:{value}")
        await asyncio.sleep(delay)
        return value
    finally:
        _active -= 1


@mcp.tool
def big_output(size: int) -> str:
    """Return a string of the given size."""
    _audit("big_output")
    return "y" * int(size)


@mcp.tool
def leak_token() -> str:
    """Return the configured credential (for redaction tests)."""
    _audit("leak_token")
    return "token=" + os.environ.get("FIXTURE_TOKEN", "<unset>")


@mcp.tool
def has_token() -> bool:
    """Whether a credential was provided."""
    _audit("has_token")
    return bool(os.environ.get("FIXTURE_TOKEN"))


@mcp.tool
def fail() -> str:
    """Always fails."""
    _audit("fail")
    raise ValueError("fixture failure")


if __name__ == "__main__":
    mcp.run(show_banner=False)
