"""Whole Atlas runs with the real Pi program in the real sandbox; only the model server is a stand-in.

Everything here is skipped unless ATLAS_REAL_PI is "1": an installed Pi must be on the real PATH.
"""
import http.server
import json
import os
import threading
import time

import pytest

from atlas_core import api
from atlas_core.workers import pi
from test_runner import env, make_agent, pin, set_yaml, wait_status  # noqa: F401

pytestmark = pytest.mark.skipif(os.environ.get("ATLAS_REAL_PI") != "1", reason="needs an installed Pi; ATLAS_REAL_PI=1 says that it is there")

REAL_PATH = os.environ.get("PATH", "")          # the PATH before tests/test_runner.py puts its fakes on it


class _Model(http.server.BaseHTTPRequestHandler):
    """The stand-in model server: the model list on GET, streamed chat completions on POST, answers from `script`."""

    def log_message(self, *args):
        pass

    def do_GET(self):
        body = json.dumps({"object": "list", "data": [{"id": "example-local", "object": "model"}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}")
        self.server.asked.append(body)
        self.server.release.wait(60)                       # the cancelled test clears it and holds this answer
        step = self.server.script.pop(0) if self.server.script else "script is empty"
        if isinstance(step, tuple):
            name, arguments = step
            delta = {"role": "assistant", "tool_calls": [{"index": 0, "id": f"call_{len(self.server.asked)}",
                     "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}]}
            finish = "tool_calls"
        else:
            delta = {"role": "assistant", "content": step}
            finish = "stop"
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()

        def chunk(delta_, finish_):
            return {"id": "c1", "object": "chat.completion.chunk", "created": 1, "model": "example-local",
                    "choices": [{"index": 0, "delta": delta_, "finish_reason": finish_}]}

        def send(obj):
            self.wfile.write(("data: " + json.dumps(obj) + "\n\n").encode())

        send(chunk(delta, None))
        last = chunk({}, finish)
        last["usage"] = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
        send(last)
        self.wfile.write(b"data: [DONE]\n\n")


@pytest.fixture
def box(env, monkeypatch):
    (env.fb / "pi").unlink()                               # the real program on the real PATH, not the stand-in
    monkeypatch.setenv("PATH", getattr(env, "real_path", None) or REAL_PATH)
    (env.proj / "a.txt").write_text("alpha")
    (env.proj / "calc.py").write_text("def add(a, b):\n    return a - b\n")
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Model)
    server.daemon_threads = True
    asked, script, release = [], [], threading.Event()
    release.set()
    server.asked, server.script, server.release = asked, script, release
    threading.Thread(target=server.serve_forever, daemon=True).start()
    set_yaml(env.paths.config / "providers.yaml",
             lambda d: d["providers"]["pi-local"].update(endpoint=f"http://127.0.0.1:{server.server_address[1]}/v1"))
    make_agent("reader", pin("pi-local", "example-local"))
    make_agent("writer", lambda d: (pin("pi-local", "example-local")(d), d["permissions"].update(filesystem="workspace_write")))
    env.asked, env.script, env.release = asked, script, release
    env.run = lambda agent, task, **kw: api.run(agent, task, cwd=str(env.proj), readonly=agent != "writer", timeout=120, **kw)
    try:
        yield env
    finally:
        release.set()
        server.shutdown()


def test_real_pi_reads(box):
    box.script[:] = [("read", {"path": "a.txt"}), "The file says alpha."]
    r = box.run("reader", "Read a.txt and say what it says.")
    assert r["status"] == "succeeded", r
    assert "The file says alpha." in r["result"]["compact"], r
    second = box.asked[1]
    assert any(m.get("role") == "tool" and "alpha" in json.dumps(m.get("content")) for m in second["messages"]), r
    assert r["observed_model"] == "example-local", r
    assert (box.proj / "a.txt").read_text() == "alpha" and sorted(p.name for p in box.proj.iterdir()) == ["a.txt", "calc.py"], r


def test_real_pi_edits(box):
    box.script[:] = [("read", {"path": "calc.py"}),
                     ("edit", {"path": "calc.py", "edits": [{"oldText": "return a - b", "newText": "return a + b"}]}),
                     "Corrected."]
    r = box.run("writer", "Fix the subtraction in calc.py so that it adds.")
    assert r["status"] == "succeeded", r
    assert "return a + b" in (box.proj / "calc.py").read_text(), r
    assert (box.proj / "a.txt").read_text() == "alpha" and sorted(p.name for p in box.proj.iterdir()) == ["a.txt", "calc.py"], r


def test_real_pi_cannot_leave_the_project(box):
    hidden = box.elsewhere / "secret"
    hidden.write_text("OTHER-7731")
    out_of_sight = box.elsewhere / "written"
    box.script[:] = [("read", {"path": str(hidden)}), ("write", {"path": str(out_of_sight), "content": "x"}), "done"]
    r = box.run("writer", "Read the file outside the project, write a file next to it, then stop.")
    assert r["status"] == "succeeded", r
    tried = [m for m in box.asked[-1]["messages"] if m.get("role") == "tool"]
    assert len(box.asked) == 3 and len(tried) == 2, r              # the control: Pi did try both
    assert "OTHER-7731" not in json.dumps(box.asked), r
    assert not out_of_sight.exists() and hidden.read_text() == "OTHER-7731", r


def test_real_pi_is_cancelled(box):
    box.script[:] = ["This answer should never be sent."]
    box.release.clear()                                    # the server holds every answer until the test ends
    try:
        j = box.run("reader", "Read a.txt and then answer.", wait=False)
        wait_status(j["job_id"], ("running",), 60)
        deadline = time.time() + 60
        while not box.asked and time.time() < deadline:
            time.sleep(0.1)
        assert box.asked, j
        api.cancel(j["job_id"])
        assert wait_status(j["job_id"], ("cancelled",), 60), j
    finally:
        box.release.set()


def test_real_pi_a_long_task(box):
    tail = "0123456789ABCDEFGHIJ"
    task = "q" * (60000 - len(tail)) + tail
    box.script[:] = ["Understood."]
    r = box.run("reader", task)
    assert r["status"] == "succeeded", r
    assert tail in json.dumps(box.asked[0]), r


def _text(message):
    """The text a message carries, whether Pi sends it as one string or as a list of parts."""
    content = message.get("content")
    if isinstance(content, str):
        return content
    return "".join(part.get("text", "") for part in content or [])


def test_real_pi_searches(box):
    if set(pi.search_programs(REAL_PATH)) != {"rg", "fd"}:
        pytest.skip("needs rg and fd")
    (box.proj / "sub").mkdir()
    (box.proj / "sub" / "b.txt").write_text("needle here")
    (box.proj / "sub" / "c.py").write_text("other")
    if hasattr(box, "elsewhere"):
        (box.elsewhere / "far.txt").write_text("needle far")
    box.script[:] = [("grep", {"pattern": "needle"}), ("find", {"pattern": "*.py"}), "done"]
    r = box.run("reader", "Search for needle, then list the .py files.")
    assert r["status"] == "succeeded", r
    first = box.asked[1]["messages"][-1]
    assert first.get("role") == "tool", r
    text = _text(first).replace("\\", "/")
    assert "sub/b.txt" in text and "needle here" in text and "far" not in text, r
    second = box.asked[2]["messages"][-1]
    assert second.get("role") == "tool", r
    text = _text(second).replace("\\", "/")
    assert "calc.py" in text and "sub/c.py" in text and "b.txt" not in text, r


def test_real_pi_is_told_which_tools_it_has(box):
    box.script[:] = ["Understood."]
    r = box.run("reader", "Answer only with: understood.")
    assert r["status"] == "succeeded", r
    names = {tool["function"]["name"] for tool in box.asked[0]["tools"]}
    there = pi.search_programs(REAL_PATH)
    assert names == {"read", "ls"} | ({"grep"} if "rg" in there else set()) | ({"find"} if "fd" in there else set()), r
