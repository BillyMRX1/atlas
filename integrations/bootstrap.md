## Atlas (managed by Atlas; do not edit inside this block)
Atlas is this user's local capability layer: specialist agents, shared skills, MCP tools.
- Discover and use it through the `atlas` skill or the `atlas` MCP server; fallback: `{{atlas_cli}} --caller {{harness}} <command>`.
- `load` brings a specialist's instructions into this session; `run` delegates to an isolated worker and returns a compact result.
- Changes to agents, skills or configuration are staged plans; permission-expanding plans need the owner's approval in a terminal or the Atlas GUI.
- This block only points to Atlas; it is not a global policy and does not restore any earlier instruction set.
