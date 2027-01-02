# Uninstalling

Do this in order: the first step needs the program.

1. Stop the scheduler, disable automatic upgrade checks if enabled, and remove the entries in your coding tools. Only entries that Atlas made are removed.

   ```sh
   atlas upgrade auto disable
   atlas scheduler stop
   atlas uninstall --dry-run
   atlas uninstall --apply
   ```

   If you have [several homes](homes.md), repeat this with `--home` for each one that a tool is connected to.

2. Remove the program.

   ```sh
   sh install.sh --uninstall
   ```

   Run it in the folder of the release (Windows: `.\install.cmd --uninstall`). It removes what the installer made. If you installed by hand: `uv tool uninstall atlas-core` or `pipx uninstall atlas-core`.

   For managed releases, delete `~/.local/share/atlas` instead. Its files are read-only, so run `chmod -R u+w ~/.local/share/atlas` first.

Your home is still there. Install Atlas again and your agents, skills, settings and history are there; connect your tools again with `atlas install`.

3. Only if you also want to lose your agents, skills, settings and history, delete `~/.atlas` and `~/.local/state/atlas` in Finder or a terminal. This cannot be undone.
