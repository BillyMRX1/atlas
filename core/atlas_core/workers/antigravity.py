"""Google Antigravity as a worker: `agy -p`. The shape of its JSON answer is not verified (no real run), so common keys are accepted."""
from __future__ import annotations

from pathlib import Path

from .contract import Adapter, Launch, Run, answer, last_json


class Antigravity(Adapter):
    def launch(self, run: Run) -> Launch:
        argv = [run.program, "--output-format", "json", "--mode", "accept-edits" if run.write else "plan"]
        if run.model:
            argv += ["--model", run.model]
        return Launch([*argv, "-p"], run.prompt(), stdin=False)

    def parse(self, stdout: str, *, context_dir: Path | None = None, cwd: Path | None = None) -> dict:
        obj = last_json(stdout)
        if obj is None:
            return answer(None, None, "", None, parsed=False)
        return answer(next((obj[k] for k in ("result", "response", "text", "output") if isinstance(obj.get(k), str)), None),
                      obj["model"] if isinstance(obj.get("model"), str) else None, "reported in agy JSON", str(obj["error"]) if obj.get("error") else None)


ADAPTER = Antigravity()
