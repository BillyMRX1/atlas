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


@pytest.mark.skipif(".dev" in __version__, reason="a development version has no tag")
@pytest.mark.parametrize("page", ["README.md", "AI-INSTALL.md", "docs/windows.md", "docs/installation.md"])
def test_pages_name_the_release_of_this_source(page):
    named = set(re.findall(r"(?:--branch |release |/tag/|`)(v\d+\.\d+\.\d+[-.\w]*\w)", (REPO / page).read_text(encoding="utf-8")))
    assert named == {tag(__version__)}


def test_one_version_everywhere():
    lock = next(p for p in tomllib.loads((REPO / "uv.lock").read_text())["package"] if p["name"] == "atlas-core")
    assert tomllib.loads((REPO / "pyproject.toml").read_text())["project"]["version"] == lock["version"] == __version__
    assert re.search(r"^## (\S+)", (REPO / "CHANGELOG.md").read_text(), re.M)[1] == __version__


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


def test_nothing_claims_a_license_that_is_not_there():
    assert not list(REPO.glob("LICENSE*")) and "not open-source" in (REPO / "README.md").read_text()      # change both together, by the owner


def test_every_form_warns_that_it_is_public():
    import yaml
    forms = sorted((REPO / ".github" / "ISSUE_TEMPLATE").glob("[0-9]*.yml"))
    assert len(forms) >= 8
    for f in forms:
        d = yaml.safe_load(f.read_text(encoding="utf-8"))
        assert "This page is public" in d["body"][0]["attributes"]["value"] and all(isinstance(o, str) for b in d["body"] for o in b["attributes"].get("options", [])), f.name


def test_the_workflow_cannot_publish_or_read_secrets():
    for f in (REPO / ".github" / "workflows").iterdir():
        text = f.read_text()
        assert "permissions:\n  contents: read" in text and not re.search(r"secrets\.|write-all|: write|pull_request_target|gh release|publish\b", text.replace("nothing is published", "")), f.name
        assert all(re.search(r"@[0-9a-f]{40}$", u) for u in re.findall(r"uses: (\S+)", text)), f.name
