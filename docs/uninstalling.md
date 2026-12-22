# Uninstalling

Do this in order: the first step needs the program.

1. Stop the scheduler and remove the entries in your coding tools. Only entries that Atlas made are removed.

   ```sh
   atlas scheduler stop
   atlas uninstall --dry-run
   atlas uninstall --apply
   ```

2. Remove the program.

   ```sh
   uv tool uninstall atlas-core
   ```

   For managed releases, delete `~/.local/share/atlas` instead. Its files are read-only, so run `chmod -R u+w ~/.local/share/atlas` first.

Your home is still there. Install Atlas again and everything is as you left it.

3. Only if you also want to lose your agents, skills, settings and history, delete `~/.atlas` and `~/.local/state/atlas` in Finder or a terminal. This cannot be undone.
