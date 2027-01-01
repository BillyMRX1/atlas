"""The Linux page tells the truth of the code, in plain words."""
import re
from pathlib import Path

import atlas_core

REPO = Path(__file__).resolve().parents[1]


def test_the_page():
    text = (REPO / "docs/linux.md").read_text(encoding="utf-8")
    low = text.lower()
    for word in ("bubblewrap", "0.8", "sudo apt install bubblewrap", "sudo dnf install bubblewrap", "sudo pacman -s bubblewrap", "atlas doctor --system", "user namespaces", "codex", "wsl", "127.0.0.1",
                 "workspace_conflict", ".git", "landlock"):
        assert word in low, word
    for never in ("sysctl -w", "apparmor_restrict_unprivileged_userns=0", "--privileged", "setenforce 0", "chmod 4755", "chmod u+s", "aa-disable"):
        assert never not in low, never          # Atlas does not teach people to switch a protection off
    assert 400 < len(text.split()) < 1100 and "\u2014" not in text
    for other in ("README.md", "docs/installation.md", "docs/platforms.md"):
        assert "linux.md" in (REPO / other).read_text(encoding="utf-8"), other


def _check_changelog_sections(text: str, version: str) -> None:
    sections = text.split("\n## ")[1:]
    assert sections, "CHANGELOG.md has no version sections"
    top = sections[0]
    head = top.split("\n")[0]
    assert head.startswith(version + " "), f"top changelog entry {head!r} does not start with {version!r}"
    if ".dev" in version:
        assert "not published" in head, f"dev changelog entry {head!r} must say 'not published'"
    else:                                                       # a release names its tag and its day, and no longer says so
        assert "not published" not in head and re.search(r"\(tag `v[^`]+`\), \d{4}-\d\d-\d\d$", head), head
    alpha2 = next((s for s in sections if s.startswith("0.5.0a2 ")), None)
    assert alpha2 is not None, "historical 0.5.0a2 changelog section is missing"
    assert "Linux" in alpha2 and "bubblewrap" in alpha2, "historical 0.5.0a2 section must mention Linux and bubblewrap"


def test_the_security_model_and_changelog():
    model = (REPO / "docs/security-model.md").read_text(encoding="utf-8")
    assert "bubblewrap" in model and "linux.md" in model
    _check_changelog_sections((REPO / "CHANGELOG.md").read_text(encoding="utf-8"), atlas_core.__version__)


def test_changelog_check_rejects_broken_history_and_bad_headers():
    import pytest

    good_future = (
        "# Changelog\n\n"
        "## 0.5.0a3.dev1 (not published)\n\n"
        "- Evidence fixes.\n\n"
        "## 0.5.0a2 (tag `v0.5.0-alpha.2`), 2027-01-01\n\n"
        "- Linux workers run confined with bubblewrap.\n"
    )
    _check_changelog_sections(good_future, "0.5.0a3.dev1")

    for bad_text, ver in (
        (good_future.replace("bubblewrap", "sandbox"), "0.5.0a3.dev1"),
        (good_future.replace("Linux", "POSIX"), "0.5.0a3.dev1"),
        (good_future.replace("## 0.5.0a2 ", "## 0.5.0a9 "), "0.5.0a3.dev1"),
        (good_future.replace(" (not published)", ""), "0.5.0a3.dev1"),
        (good_future.replace("0.5.0a3.dev1 (not published)", "0.5.0a3 (not published)"), "0.5.0a3"),
        (good_future.replace("0.5.0a3.dev1 (not published)", "0.5.0a3"), "0.5.0a3"),
    ):
        with pytest.raises(AssertionError):
            _check_changelog_sections(bad_text, ver)
