# The same Atlas on every system

`dev/capabilities.toml` lists what Atlas can do on macOS, Linux and Windows, and how that is known. `python3 dev/check.py` compares it with the commands, the MCP tools, the harness table and the page for users. A new command without an entry fails.

## Rules

1. Say for all three systems what your change does there, in the same change. "Not there" is a valid answer; silence is not.
2. Claim only what ran. `native`: on an ordinary computer of that system. `ci`: on a virtual machine of that system. A container on another processor, or a simulated system, is neither.
3. A claim names its test. A test that was skipped shows nothing.
4. A demand that a system cannot keep is refused there with its name. It never becomes a warning.
5. Ask `platforms` what is possible, or let a backend refuse. Do not write a second engine or repeat a rule for one system.
6. Raise a class only after you saw the test pass there. Lower it as soon as it fails.

After a change of the list: `python3 dev/check.py --write-parity` writes the table in [platforms.md](../platforms.md).

## A sandbox test

It has two parts, and both must show:

- **The control:** the same program, with the right that is tested, works. Otherwise a missing program or a crash would look like protection.
- **The refusal:** without the right it fails, and the file, port or process outside is unchanged.
