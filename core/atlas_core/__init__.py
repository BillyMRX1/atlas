"""Atlas core: one backend shared by the CLI, the MCP server and the optional GUI."""
SCHEMA_VERSION = 1
__version__ = "0.1.0a1"          # the same as in pyproject.toml; a test compares them
INTERFACE = 1                    # what programs outside Atlas may rely on; docs/companion-programs.md


def require_platform(program: str) -> None:
    """Isolation relies on the macOS sandbox. Elsewhere Atlas stops; it never runs a worker without that protection."""
    import sys
    if sys.platform != "darwin":
        raise SystemExit(f"{program}: Atlas runs only on macOS, because it isolates workers with the macOS sandbox. This system is '{sys.platform}'.")
