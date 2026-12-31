"""Claude Code as a worker: `claude -p`, with nothing of the user's settings that could widen its rights."""
from __future__ import annotations

from pathlib import Path

from ..fsutil import write_json
from .contract import Adapter, Launch, Run, answer, last_json

READ, WRITE = "Read,Grep,Glob", "Read,Grep,Glob,Edit,Write"


class Claude(Adapter):
    def launch(self, run: Run) -> Launch:
        mcp = run.job_dir / "mcp.json"
        write_json(mcp, {"mcpServers": {}}, 0o600)
        tools = "" if run.filesystem == "none" else WRITE if run.write else READ
        argv = [run.program, "-p", "--output-format", "json", "--no-session-persistence", "--restricted",
                "--strict-mcp-config", "--mcp-config", str(mcp), "--tools", tools]
        if tools:
            argv += ["--allowedTools", tools]
        argv += ["--permission-mode", "dontAsk", "--permission-prompts", "none"]
        if run.model:
            argv += ["--model", run.model]
        if run.instructions:
            argv += ["--append-system-prompt", run.instructions]
        return Launch(argv, run.task, stdin=True)

    def parse(self, stdout: str, *, context_dir: Path | None = None, cwd: Path | None = None) -> dict:
        obj = last_json(stdout, "result")
        if obj is None:
            return answer(None, None, "", None, parsed=False)
        used = obj.get("modelUsage")
        failed = obj.get("is_error") or obj.get("subtype") not in (None, "success")
        return answer(obj.get("result") if isinstance(obj.get("result"), str) else None,
                      ",".join(sorted(used)) if isinstance(used, dict) and used else None, "observed (modelUsage)",
                      str(obj.get("result") or obj.get("subtype") or "error") if failed else None)


ADAPTER = Claude()
