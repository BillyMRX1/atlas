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


def test_the_security_model_and_changelog():
    model = (REPO / "docs/security-model.md").read_text(encoding="utf-8")
    assert "bubblewrap" in model and "linux.md" in model
    top = (REPO / "CHANGELOG.md").read_text(encoding="utf-8").split("\n## ")[1]
    head = top.split("\n")[0]
    assert head.startswith(atlas_core.__version__ + " ")
    if ".dev" in atlas_core.__version__:
        assert "not published" in head
    else:                                                       # a release names its tag and its day, and no longer says so
        assert "not published" not in head and re.search(r"\(tag `v[^`]+`\), \d{4}-\d\d-\d\d$", head)
    assert "Linux" in top and "bubblewrap" in top
