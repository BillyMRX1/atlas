"""What a stranger reads first names the version that is really there, on every page the same."""
import re
import tomllib
from pathlib import Path

import pytest

from atlas_core import __version__, cli

REPO = Path(__file__).resolve().parents[1]
STAGE = {"a": "alpha", "b": "beta", "rc": "rc"}


def tag(version: str) -> str:
    m = re.fullmatch(r"(\d+\.\d+\.\d+)(?:(a|b|rc)(\d+))?", version)
    return f"v{m[1]}" + (f"-{STAGE[m[2]]}.{m[3]}" if m[2] else "")


def test_the_tag_of_a_version():
    assert [tag(v) for v in ("0.5.0a1", "0.5.0b2", "0.5.0rc1", "0.5.0")] == ["v0.5.0-alpha.1", "v0.5.0-beta.2", "v0.5.0-rc.1", "v0.5.0"]


_RELEASE_TARGET_RE = re.compile(
    r"(?:--branch |for release `|/releases/tag/|badge/release-)(v\d+\.\d+\.\d+(?:--[a-z]+\.\d+|-[a-z]+\.\d+)?)"
)


def _release_targets(text: str) -> set[str]:
    """Extract release tags cited as install targets, badges, or download links (not historical prose)."""
    return {m.replace("--", "-") for m in _RELEASE_TARGET_RE.findall(text)}


@pytest.mark.skipif(".dev" in __version__, reason="a development version has no tag")
@pytest.mark.parametrize("page", ["README.md", "AI-INSTALL.md", "docs/windows.md", "docs/installation.md"])
def test_pages_name_the_release_of_this_source(page):
    named = _release_targets((REPO / page).read_text(encoding="utf-8"))
    assert named == {tag(__version__)}


def test_release_target_check_allows_historical_prose_and_catches_stale_targets():
    good = (
        "[![Release](https://img.shields.io/badge/release-v0.5.0--alpha.3-blue)]"
        "(https://github.com/BillyMRX1/atlas/releases/tag/v0.5.0-alpha.3)\n"
        "git clone --branch v0.5.0-alpha.3 https://example/atlas.git\n"
        "Earlier previews (`v0.5.0-alpha.1` and `v0.5.0-alpha.2`) predated the license.\n"
    )
    assert _release_targets(good) == {"v0.5.0-alpha.3"}
    stale = good.replace("--branch v0.5.0-alpha.3", "--branch v0.5.0-alpha.2")
    assert _release_targets(stale) != {"v0.5.0-alpha.3"}


def test_one_version_everywhere():
    lock = next(p for p in tomllib.loads((REPO / "uv.lock").read_text(encoding="utf-8"))["package"] if p["name"] == "atlas-core")
    assert tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"] == lock["version"] == __version__
    assert re.search(r"^## (\S+)", (REPO / "CHANGELOG.md").read_text(encoding="utf-8"), re.M)[1] == __version__


def test_powershell_examples_are_understood_too():
    seen, parser = 0, cli.build()
    for page in (REPO / "docs").glob("windows*.md"):
        for block in re.findall(r"```powershell\n(.*?)```", page.read_text(encoding="utf-8"), re.S):
            for line in block.splitlines():
                if line.startswith("atlas "):
                    parser.parse_args(line.split()[1:])
                    seen += 1
    assert seen >= 6


def test_the_guides_can_be_found_from_the_front_page():
    text = (REPO / "README.md").read_text(encoding="utf-8")
    assert all(f"]({p}" in text for p in ("AI-INSTALL.md", "docs/windows.md", "docs/windows-evaluation.md", "docs/quickstart.md", "docs/troubleshooting.md", "SECURITY.md"))
    assert "docs/windows.md" in "\n".join(text.splitlines()[:25])


def test_the_license_is_the_same_everywhere():
    license_text = (REPO / "LICENSE").read_text(encoding="utf-8")
    notice_text = (REPO / "NOTICE").read_text(encoding="utf-8")
    pyproject = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    readme_text = (REPO / "README.md").read_text(encoding="utf-8")
    contrib_text = (REPO / "CONTRIBUTING.md").read_text(encoding="utf-8")
    assert "Apache License" in license_text and "Version 2.0, January 2004" in license_text
    assert "Copyright 2026-2027 Brilian Ade Putra" in notice_text
    assert pyproject["project"]["license"] == "Apache-2.0"
    assert pyproject["project"]["license-files"] == ["LICENSE", "NOTICE"]
    sdist_inc = pyproject["tool"]["hatch"]["build"]["targets"]["sdist"]["only-include"]
    assert "LICENSE" in sdist_inc and "NOTICE" in sdist_inc
    assert "Apache License 2.0" in readme_text
    assert "Apache License 2.0" in contrib_text
    assert "TO BE DECIDED" not in notice_text


def test_every_form_warns_that_it_is_public():
    import yaml
    forms = sorted((REPO / ".github" / "ISSUE_TEMPLATE").glob("[0-9]*.yml"))
    assert len(forms) >= 8
    for f in forms:
        d = yaml.safe_load(f.read_text(encoding="utf-8"))
        assert "This page is public" in d["body"][0]["attributes"]["value"] and all(isinstance(o, str) for b in d["body"] for o in b["attributes"].get("options", [])), f.name


def test_the_workflow_cannot_publish_or_read_secrets():
    import yaml
    for f in (REPO / ".github" / "workflows").iterdir():
        text = f.read_text(encoding="utf-8")
        assert all(re.search(r"@[0-9a-f]{40}$", u) for u in re.findall(r"uses: (\S+)", text)), f.name
        assert "permissions:\n  contents: read" in text, f.name
        assert not re.search(r"secrets\.|write-all|pull_request_target|gh release|publish\b|contents:\s*write", text.replace("nothing is published", "")), f.name
        if f.name == "release.yml":
            doc = yaml.safe_load(text)
            # YAML 1.1 loads bare `on` as boolean True.
            on_cfg = doc.get("on", doc.get(True))
            assert isinstance(on_cfg, dict) and set(on_cfg.keys()) == {"push"}, f.name
            assert set(on_cfg["push"].keys()) == {"tags"} and on_cfg["push"]["tags"] == ["v*"], f.name
            assert doc.get("permissions") == {"contents": "read"}, f.name
            jobs = doc.get("jobs") or {}
            assert jobs, f.name
            for jname, jcfg in jobs.items():
                jperm = jcfg.get("permissions") or {}
                writes = {k for k, v in jperm.items() if v == "write"}
                assert writes <= {"id-token", "attestations"}, (f.name, jname, writes)
                assert all(v in {"read", "write", "none"} for v in jperm.values()), (f.name, jname, jperm)
        else:
            assert not re.search(r": write", text), f.name
