"""What an independent review of the engine on Linux found."""
import os
import sys

import pytest

from atlas_core import owned, runner
from test_runner import env  # noqa: F401


def job(env, jid, stage):
    rec = {"job_id": jid, "status": "running", "agent": "x", "provider": "pi-local", "created_at": "2026-12-31T00:00:00+00:00", "started_at": "2026-12-31T00:00:00+00:00", "project_cwd": str(env.proj)}
    d = env.paths.jobs / jid
    d.mkdir(parents=True)
    if stage:
        (d / "stage/project").mkdir(parents=True)
        (d / "stage.json").write_text("{}")
    runner.write_json(runner._job_file(env.paths, jid), rec, 0o600)
    return d


@pytest.mark.parametrize("stage", [True, False])
def test_a_lost_worker_says_where_its_changes_are(env, stage):
    d = job(env, "j_0123456789abcdef", stage)
    rec = runner._close_job(env.paths, "j_0123456789abcdef", "lost", "lost", "no Atlas-owned process remains for this job")
    assert rec["error"].startswith("no Atlas-owned process remains for this job")
    assert (str(d / "stage/project") in rec["error"]) is stage and (("some of them may already be in the project" in rec["error"]) is stage)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux")
def test_a_number_that_went_to_a_stranger_is_not_ended(monkeypatch):
    m = owned.Marked(owned.new_mark("run"))
    child = os.fork()
    if child == 0:
        import time
        time.sleep(30)
        os._exit(0)
    try:
        asked = []

        def carriers():          # the first look saw a carrier with this number; then it ended and a stranger got the number
            asked.append(1)
            return {child}
        monkeypatch.setattr(m, "_carriers", carriers)
        assert child not in m.pids() and m.kill(2) == (0, True) and os.waitpid(child, os.WNOHANG) == (0, 0) and asked
    finally:
        os.kill(child, 9)
        os.waitpid(child, 0)
