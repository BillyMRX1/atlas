# Releasing (maintainers)

1. Set the version in `pyproject.toml` and `core/atlas_core/__init__.py`, run `uv lock`, and date the entry in `CHANGELOG.md`.
2. Run the tests. All must pass.
3. Build from the committed files only. A build in your working folder could pick up private files:

   ```sh
   rm -rf /tmp/atlas-build && mkdir /tmp/atlas-build
   git archive HEAD | tar x -C /tmp/atlas-build
   (cd /tmp/atlas-build && uv build)
   shasum -a 256 /tmp/atlas-build/dist/*
   ```

4. Install the wheel into a new environment with an empty `ATLAS_HOME`, and follow the [quickstart](quickstart.md).
5. List the files in both archives and look for anything that does not belong.
6. Tag the commit as `v0.1.0-alpha.1` for Python version `0.1.0a1`, and attach the two files, their checksums and the changelog entry.

The package is marked `Private :: Do Not Upload`, so PyPI refuses it. Remove that line only after the owner has decided on a license, a package name and publishing there. No workflow publishes anything.
