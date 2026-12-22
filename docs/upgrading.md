# Upgrading

An update replaces the program. It does not touch your home: agents, skills, settings and history stay as they are, including agents you copied from the starter set. If a new version changes a sandbox, Atlas may ask you to approve a check's extra access again.

Before updating, wait for running jobs (`atlas jobs`) and stop the scheduler (`atlas scheduler stop`).

## Package

```sh
uv tool install --force dist/atlas_core-<version>-py3-none-any.whl
atlas doctor
atlas sync --dry-run
atlas sync --apply
```

The last two show and repair harness entries. That is needed when the program's folder or the form of the entries changed; `atlas doctor` then says that an entry is out of date. With [several homes](homes.md), run them for each home that a tool is connected to. To go back, install the earlier wheel the same way.

## Managed releases

```sh
atlas runtime install <repository> --ref <tag>
atlas runtime activate <release-id>
atlas runtime rollback
atlas runtime remove <release-id>
```

`install` checks nothing out in your repository and leaves the active release alone. `activate` verifies every file first.

## Your home

The home has a format number. A program that is older than the home refuses to use it, and says so. During the alpha, read the changelog before updating and keep a copy:

```sh
cp -Rp ~/.atlas ~/atlas-backup
```
