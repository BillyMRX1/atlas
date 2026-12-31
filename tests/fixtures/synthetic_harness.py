"""A worker harness that does not exist, to show what adding one takes: these facts and this adapter, nothing in the engine."""
import json

from atlas_core.workers import Harness
from atlas_core.workers.contract import Adapter, Launch, answer, last_json

FACTS = Harness(binary="synth", isolation="native_sandbox", callers={"synth": "synthetic"}, keeps={"no_shell": "kernel"})
PROVIDER = {"description": "test only", "harness": "synthetic", "executor": "synthetic", "locality": "cloud", "auth": "subscription",
            "delegation_authorized": True, "isolation": "native_sandbox", "models": []}
PROGRAM = """#!/bin/sh
printf '{"said": "%s", "model": "synth-1", "args": "%s"}\\n' "$(cat | wc -c | tr -d ' ') bytes" "$*"
"""


class Synthetic(Adapter):
    def launch(self, run):
        return Launch([run.program, "--write" if run.write else "--read"], run.prompt(), stdin=True, env={"SYNTH": "1"})

    def parse(self, stdout, *, context_dir=None, cwd=None):
        obj = last_json(stdout)
        return answer(obj["said"], obj["model"], "reported by synth", None) if obj else answer(None, None, "", None, parsed=False)


ADAPTER = Synthetic()
