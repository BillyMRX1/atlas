"""Atlas core: one backend shared by the CLI, the MCP server and the optional GUI."""
SCHEMA_VERSION = 1
__version__ = "0.5.0a2.dev1"       # the same as in pyproject.toml; a test compares them
INTERFACE = 1                    # what programs outside Atlas may rely on; docs/companion-programs.md


def require_platform(program: str) -> None:
    """Atlas knows macOS, Linux and Windows. Work that needs a sandbox is refused where there is none (platforms.sandbox_refusal)."""
    import sys
    if sys.platform not in ("darwin", "linux", "win32"):
        raise SystemExit(f"{program}: Atlas runs on macOS, Linux and Windows. This system is '{sys.platform}'.")
