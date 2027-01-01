"""A file a test owns: it makes it with a name of its own and removes it at the end, but only while it is still that file."""
import contextlib
import os
import secrets
import stat
import sys
import warnings
from pathlib import Path


@contextlib.contextmanager
def own_file(folder: Path, text: str, prefix: str = "atlas-cage-probe-"):
    """Make a new file in folder and yield its path. A taken name raises FileExistsError and nothing is touched.
    At the end, also after an error inside the block, the file is unlinked only when it is still a regular file
    with the same device, inode and bytes; anything else is left and named in an AssertionError, or in a warning
    when another exception is already on its way."""
    path = folder / (prefix + secrets.token_hex(16) + ".txt")
    data = text.encode("utf-8")
    data = text.encode("utf-8")
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600), "wb") as f:
        who = os.fstat(f.fileno())
        f.write(data)
    try:
        yield path
    finally:
        failing = sys.exc_info()[0] is not None
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            st = None                                    # gone already: nothing to do. No `return` here: it would swallow an error on its way
        if st is None:
            pass
        elif stat.S_ISREG(st.st_mode) and (st.st_dev, st.st_ino) == (who.st_dev, who.st_ino) and path.read_bytes() == data:
            path.unlink()
        elif failing:
            warnings.warn(f"{path} is no longer the file this test made, so it stays")
        else:
            raise AssertionError(f"{path} is no longer the file this test made, so it stays")
