"""Every key of a check profile is kept, refused or without meaning on Linux; and no empty folder stays."""
import sys

import pytest

from atlas_core import platforms, vsandbox
from test_linux_checks import box  # noqa: F401

LINUX = pytest.mark.skipif(sys.platform != "linux" or platforms.sandbox_refusal() is not None, reason="needs Linux with a working bubblewrap")


def test_no_key_is_forgotten():
    """A new key of a profile must be put into one of the three sets, on purpose."""
    sets = (vsandbox.LINUX_KEEPS, vsandbox.LINUX_REFUSES, vsandbox.LINUX_WITHOUT_MEANING)
    assert set().union(*sets) == set(vsandbox.KEYS) and sum(map(len, sets)) == len(vsandbox.KEYS)
    assert {"gui", "gpu", "broker", "socket_prefixes", "list_folders", "list_parents", "shared_writes"} <= vsandbox.LINUX_REFUSES
    assert {"mach", "xpc", "own_mach_services"} <= vsandbox.LINUX_WITHOUT_MEANING


@LINUX
def test_declared_ports_work_inside(box):
    r = box.py("import socket; s = socket.create_server(('127.0.0.1', 18999)); socket.create_connection(('127.0.0.1', 18999), 3); print('fine')", network="ports", loopback_ports=[18999])
    assert r.stdout == "fine\n", r


@LINUX
@pytest.mark.parametrize("writes", [["out", "out/cache"], ["out/cache", "out"], ["a/b/c", "a/b", "a"]])
def test_folders_that_were_not_used_go_again(box, writes):
    r = box.py("print('nothing')", project_writes=writes)
    assert r.returncode == 0 and [q.name for q in box.project.iterdir()] == ["t.py"], r
