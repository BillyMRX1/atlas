# Other people's work

Atlas's repository and packages contain no code, fonts, pictures or models of others. The example agents and skills were written for Atlas.

The installer downloads these packages from PyPI; they are not part of what Atlas distributes. Direct dependencies:

| Package | For | License |
|---|---|---|
| PyYAML | settings | MIT |
| jsonschema | checking settings | MIT |
| fastmcp, with pydantic-monty; mcp-types | MCP server | Apache-2.0; MIT |
| starlette, uvicorn | local web page | BSD-3-Clause |
| croniter | times of schedules | MIT |
| tzdata (Windows) | time zones | Apache-2.0 |

They bring further packages; [`scripts/constraints.txt`](../scripts/constraints.txt) lists all of them with versions. Each carries its own license file. Whoever passes on an environment with these packages installed must keep those files.

Claude Code, Codex, Antigravity, Pi, OpenCode, Cursor, Ollama, LM Studio and llama.cpp belong to their owners. Atlas is not connected with them and does not contain them.
