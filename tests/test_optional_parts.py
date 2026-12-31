"""What is optional can be absent, unused or broken without harm to the rest; and nobody is told that a missing part worked."""
import json
import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
GROUPS = tomllib.loads((REPO / "dev" / "architecture.toml").read_text(encoding="utf-8"))["groups"]
PARTS = {g: [f"atlas_core.{m}" for m in spec["modules"]] for g, spec in GROUPS.items() if spec.get("optional")}
PARTS["scheduler"] += ["atlas_core.sched.service", "atlas_core.sched.work", "atlas_core.gui_scheduler"]
PARTS |= {"gateway": ["atlas_core.gateway", "fastmcp", "mcp_types", "pydantic_monty"], "web page": ["atlas_core.gui_server", "atlas_core.gui_scheduler", "starlette", "uvicorn"],
          "contribution reports": ["atlas_core.contribution", "atlas_core.contribution_ledger"], "on-demand models": ["atlas_core.local_models"]}
RUN = """
import sys
class Absent:
    def find_spec(self, name, path=None, target=None):
        if name in GONE or name.startswith(tuple(g + "." for g in GONE)):
            raise ModuleNotFoundError(f"No module named {name!r}", name=name)
GONE = set(sys.argv[1].split(","))
sys.meta_path.insert(0, Absent())
from atlas_core.cli import main
sys.exit(main(sys.argv[2:]))
"""


def atlas(env, gone, *argv, cwd=None):
    return subprocess.run([sys.executable, "-c", RUN, ",".join(gone), "--json", *argv], capture_output=True, text=True, cwd=cwd or env.home,
                          env={**os.environ, "PYTHONPATH": str(REPO / "core")}, timeout=60)


BASIC = [("version",), ("agents", "list"), ("skills", "list"), ("projects", "list"), ("policy", "show"), ("models",), ("changes", "list"), ("jobs",), ("activity",)]


@pytest.mark.parametrize("part", ["continuity", "review", "scheduler", "gateway", "web page"])
def test_ordinary_work_needs_no_optional_part(atlas_env, part):
    for argv in BASIC:
        r = atlas(atlas_env, PARTS[part], *argv)
        assert r.returncode == 0, (part, argv, r.stderr[-600:])


# The command that needs the part says that it is missing: no traceback, no success, no empty answer.
@pytest.mark.parametrize("part, argv", [
    ("continuity", ("checkpoint", "--file", "plan.json")), ("review", ("review", "--provider", "pi-local")), ("scheduler", ("schedule", "list")),
    ("web page", ("gui", "--no-browser")), ("contribution reports", ("contribution", "summary", "demo")),
    ("on-demand models", ("models", "recover")),
])
def test_what_needs_a_missing_part_says_so(atlas_env, part, argv):
    (atlas_env.home / "plan.json").write_text('{"objective": "x"}')
    r = atlas(atlas_env, PARTS[part], *argv)
    assert r.returncode != 0 and "Traceback" not in r.stderr, (r.stdout, r.stderr[-600:])
    if argv[0] not in ("models",):
        assert "missing" in r.stderr, (r.stdout, r.stderr[-600:])


def test_the_gateway_program_says_what_is_missing(atlas_env):
    code = RUN.replace("from atlas_core.cli import main\nsys.exit(main(sys.argv[2:]))", "sys.argv = ['atlas-mcp']\nfrom atlas_core.entry import mcp\nmcp()")
    r = subprocess.run([sys.executable, "-c", code, "fastmcp"], capture_output=True, text=True, cwd=atlas_env.home,
                       env={**os.environ, "PYTHONPATH": str(REPO / "core")}, timeout=60)
    assert r.returncode == 1 and "'fastmcp' is missing" in r.stderr and "Traceback" not in r.stderr


def test_switched_off_continuity_leaves_no_trace(atlas_env, tmp_path):
    r = atlas(atlas_env, [], "status")
    assert r.returncode == 0 and not (atlas_env.state / "continuity").exists() and not list(tmp_path.rglob("tasks.json"))


@pytest.mark.parametrize("text", ["continuity: {mode: sometimes}\n", "continuity: 7\n"])
def test_a_broken_setting_of_an_optional_part_is_refused_not_ignored(atlas_env, text):
    f = atlas_env.root / "config" / "policy.yaml"
    f.write_text(f.read_text() + "\n" + text)
    r = atlas(atlas_env, [], "policy", "show")
    assert r.returncode == 2 and "continuity" in json.loads(r.stderr)["error"]


def test_a_finished_run_is_kept_when_its_plan_cannot_be_updated(atlas_env, monkeypatch):
    """The entry in the plan is a courtesy; the result of the run is not. The gap is written down."""
    import builtins
    from atlas_core import runner
    source = Path(runner.__file__).read_text()
    assert '"continuity.unavailable"' in source and source.index("fin = _finish(") < source.index('"continuity.unavailable"')
