# Releasing (maintainers)

1. Set the version in `pyproject.toml` and `core/atlas_core/__init__.py`, run `uv lock`, and date the entry in `CHANGELOG.md`.
2. Run the tests. All must pass.
3. Build from the committed files only. A build in your working folder could pick up private files:

   ```sh
   build=$(mktemp -d)
   git archive HEAD | tar x -C "$build"
   (cd "$build" && uv build)
   (cd "$build/dist" && shasum -a 256 *)
   echo "$build/dist"
   ```

   `mktemp` makes a new, empty folder, so nothing existing is deleted or reused. When you have copied the files, remove it in the same terminal with `rm -r -- "${build:?}"`.

4. Install the wheel into a new environment with an empty `ATLAS_HOME`, and follow the [quickstart](quickstart.md).
5. List the files in both archives and look for anything that does not belong.
6. Tag the commit as `v0.1.0-alpha.1` for Python version `0.1.0a1`, and attach the two files, their checksums and the changelog entry.

The package is marked `Private :: Do Not Upload`, so PyPI refuses it. Remove that line only after the owner has decided on a license, a package name and publishing there. No workflow publishes anything.
