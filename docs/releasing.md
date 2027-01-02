# Releasing (maintainers)

A release is a decision of the owner. Commits do not need one, and no workflow publishes anything.

## Versions

[Semantic Versioning](https://semver.org/) for tags, the matching [Python form](https://packaging.python.org/en/latest/specifications/version-specifiers/) for the package.

| Stage | Package | Tag | For | GitHub |
|---|---|---|---|---|
| Development | `0.5.0.dev4` | none | the branch where work happens | nothing |
| Alpha | `0.5.0a1` | `v0.5.0-alpha.1` | evaluation; things may change or go | prerelease |
| Beta | `0.5.0b1` | `v0.5.0-beta.1` | wider use; the features are complete | prerelease |
| Candidate | `0.5.0rc1` | `v0.5.0-rc.1` | becomes the release if nobody finds a fault | prerelease |
| Stable | `0.5.0` | `v0.5.0` | everyday use | release |

- **Patch** (`0.5.1`): corrections only. **Minor** (`0.6.0`): new abilities; before 1.0 also incompatible changes, with a way over in the notes. **Major**: after 1.0, incompatible changes.
- Release when a user gains something: a milestone, or a correction that people wait for. Never one for each commit.
- A published version is final. If a file or the tag is wrong, make the next version. Never move a tag, replace a file or force a push.
- Finished work is not promoted by itself. Stable needs: the kit passed on real computers with each system that the notes call supported, a time of daily use without a serious fault, a chosen license, and the owner's yes.

## Release steps

1. Confirm target repository identity, **visibility**, branch protection, and license decision.
2. Create a branch `release/<tag>` from `main`. Only what may be public goes into it: every commit that becomes reachable is published, not only the last one.
3. Set the version in `pyproject.toml` and `core/atlas_core/__init__.py` and `uv.lock`, date the entry in `CHANGELOG.md`, and change the tag in `README.md`, `AI-INSTALL.md`, `docs/windows.md` and `docs/installation.md`. `tests/test_release_documents.py` compares them.
4. Run the full test suite, and upgrade from and back to the previous release. All must pass. Open a pull request: the workflow `tests` installs, uses and removes Atlas on Windows, Linux and macOS.
5. Build from committed files only. A build in your working folder could pick up private files:

   ```sh
   build=$(mktemp -d)
   git archive HEAD | tar x -C "$build"
   (cd "$build" && uv build)
   (cd "$build/dist" && shasum -a 256 *)
   echo "$build/dist"
   ```

   `mktemp` makes a new, empty folder, so nothing existing is deleted or reused. When you have copied the files, remove it in the same terminal with `rm -r -- "${build:?}"`.

6. Install the wheel into a new environment with an empty `ATLAS_HOME`, and follow the [quickstart](quickstart.md).
   Build the system checks with `python3 manual/make_kits.py OUT --previous <last released wheel>` and run the kit on a real computer of each system that the notes call *native*.
7. List the files in both archives and scan the complete release diff for personal paths, usernames, emails, secrets, tokens, or anything that does not belong.
8. Confirm CI workflows do not deploy to production or publish externally.
9. Record explicit verification labels (`native`, `assisted`, `simulated`, `untested`) and explicit exclusions in release notes.
10. Tag the exact tested commit with an annotated tag (`git tag -a <tag>`), push it, and make the GitHub release from it, marked as a prerelease until it is stable. Attach the wheel, the source archive and `SHA256SUMS`; use the changelog entry and the known limits as text.
11. Afterwards, as a stranger: open the page, follow the README from a new clone, compare the checksums of the downloaded files.

The package is marked `Private :: Do Not Upload`, so PyPI refuses it. Remove that line only after the owner has decided on a package name and PyPI publishing (license selected for candidate: Apache-2.0, see [decision 0016](decisions/0016-apache-2-0-license.md)).

## Release-side provenance (GitHub Artifact Attestations)

Unattended self-upgrades require independent cryptographic publisher authenticity — `SHA256SUMS` uploaded alongside a release proves transfer integrity only, not who built the asset. Starting with `v0.5.0-alpha.4`, `.github/workflows/release.yml` provides least-privilege GitHub Artifact Attestations backed by Sigstore:

- **Least-privilege permissions:** `.github/workflows/release.yml` triggers **only** on `push: tags: ["v*"]` (never on pull requests or branch pushes), sets `permissions: contents: read` at the top level, and grants `id-token: write` and `attestations: write` **only** to the `attest-release` job. It reads no repository secrets, has no `contents: write`, and never publishes to GitHub Releases or PyPI.
- **Trusted workflow identity:** all third-party actions (including `actions/attest-build-provenance`) are pinned to full 40-character commit SHAs and verified against `--repo BillyMRX1/atlas --signer-workflow BillyMRX1/atlas/.github/workflows/release.yml --deny-self-hosted-runners`.
- **Tag and source commit binding:** `upgrade_versions.resolve_tag_commit()` resolves the annotated Git tag to its exact 40-character commit SHA via the GitHub Git Refs/Tags API instead of trusting `target_commitish` alone. The workflow builds wheel, source archive, and `SHA256SUMS` exclusively from `git archive HEAD` at that tag.
- **Artifact identity:** each published wheel, source archive, and `SHA256SUMS` file is attested so downloaded bytes are cryptographically bound to the release workflow and commit.
- **Verification without an Atlas account:** users and updaters verify with `gh attestation verify <file> --repo BillyMRX1/atlas --signer-workflow BillyMRX1/atlas/.github/workflows/release.yml --deny-self-hosted-runners` (Sigstore/Fulcio public transparency log, zero Atlas account required).
- **Failure behavior:** missing attestations, unavailable verifiers (`unverified_no_verifier`), verification errors, or mismatched signer/repository identity fail closed and block unattended activation.
- **Bootstrap trust:** `v0.5.0-alpha.4` is the first release built with `.github/workflows/release.yml`; verify its downloaded assets with `gh attestation verify` and install/stage it manually. Only releases carrying verified attestations become eligible for unattended activation.
- **Compatibility:** preserves the existing manual release steps 1–11 above; after the tag workflow succeeds, download the attested workflow artifacts (`gh run download`), verify them with `gh attestation verify`, and attach those exact files to the GitHub prerelease.
