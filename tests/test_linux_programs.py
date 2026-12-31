"""Linux: a check whose profile does not allow project executables cannot start one, however it tries."""
import sys
from pathlib import Path

import pytest

from atlas_core import bubble, fence, platforms, vsandbox
from test_linux_checks import CAPS, box  # noqa: F401

pytestmark = pytest.mark.skipif(sys.platform != "linux" or platforms.sandbox_refusal() is not None, reason="needs Linux with a working bubblewrap")
START = """
    import os, subprocess
    p = os.path.abspath('tool'); here = os.environ['TMPDIR'] + '/own'
    open(here, 'w').write('#!/bin/sh\\necho own\\n'); os.chmod(here, 0o755)
    for cmd in ([p], ['/bin/sh', '-c', p], ['/usr/bin/env', p], [here], ['/bin/echo', 'system']):
        try: print(subprocess.run(cmd, capture_output=True, text=True).stdout.strip() or 'refused')
        except PermissionError: print('refused')
"""


@pytest.mark.parametrize("allowed, seen", [(True, ["ran", "ran", "ran", "own", "system"]), (False, ["refused"] * 3 + ["own", "system"])])
def test_project_programs(box, allowed, seen):
    (box.project / "tool").write_text("#!/bin/sh\necho ran\n")
    (box.project / "tool").chmod(0o755)
    r = box.py(START, project_executables=allowed)
    assert r.returncode == 0 and r.stdout.split() == seen, r


def test_a_toolchain_may_be_started(box, tmp_path):
    t = tmp_path / "chain/bin"
    t.mkdir(parents=True)
    (t / "tool").write_text("#!/bin/sh\necho chain\n")
    (t / "tool").chmod(0o755)
    r = box.py(f"import subprocess; print(subprocess.run([{str(t / 'tool')!r}], capture_output=True, text=True).stdout)", project_executables=False, toolchains=[str(t.parent)])
    assert r.stdout.strip() == "chain", r


def test_a_computer_without_landlock_refuses(box, monkeypatch, tmp_path):
    broken = tmp_path / "onlyrun.py"
    broken.write_text("import sys; sys.stderr.write('onlyrun: cannot limit programs: no Landlock\\n'); sys.exit(126)")
    monkeypatch.setattr(bubble, "_ONLYRUN", str(broken))
    with pytest.raises(vsandbox.SandboxUnavailable, match="cannot limit programs"):
        box.py("print(1)", project_executables=False)
    assert box.py("print(1)", project_executables=True).stdout == "1\n"


def test_the_field(tmp_path):
    f = fence.Fence(mark="atlas.run.0123456789", cwd=tmp_path, read=(tmp_path,))
    assert f.programs is None and "onlyrun" not in " ".join(bubble.command(f, ["true"]))
    g = fence.Fence(mark="atlas.run.0123456789", cwd=tmp_path, read=(tmp_path,), programs=(tmp_path,))
    c = bubble.command(g, ["true"])
    i = next(k for k, x in enumerate(c) if x.endswith("onlyrun.py") and "--" in c[:k])
    assert str(tmp_path) in c[i:] and c[-2:] == ["--", "true"] and "/usr" in c[i:]
    assert Path(c[i]).name == "onlyrun.py"
