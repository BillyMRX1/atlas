"""docs/development/where-to-change.md can be followed: every section is complete, and what it names exists (links and symbols: dev/check.py)."""
import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
TEXT = (REPO / "docs/development/where-to-change.md").read_text(encoding="utf-8")
SECTIONS = {m[1]: m[2] for m in re.finditer(r"^## (\d+ [^\n]+)\n(.*?)(?=^## |\Z)", TEXT, re.M | re.S)}
FIELDS = ("Module", "Existing", "Call", "Tests", "Documents", "Not here", "Limits")


def test_every_section_answers_every_question():
    assert [int(s.split()[0]) for s in SECTIONS] == list(range(1, len(SECTIONS) + 1)) and len(SECTIONS) >= 25
    for name, body in SECTIONS.items():
        assert re.findall(r"^- \*\*(.+?):\*\*", body, re.M) == list(FIELDS), name


def test_the_named_tests_and_modules_exist():
    for name, body in SECTIONS.items():
        line = re.search(r"^- \*\*Tests:\*\* (.+)", body, re.M)[1]
        named = re.findall(r"`([^`]+)`", line)
        assert named and all((REPO / n).exists() for n in named), (name, named)
        for f in re.findall(r"`((?:\w+/)*\w+\.py)`", body):
            assert (REPO / f).exists() or (REPO / "core/atlas_core" / f).exists(), (name, f)


def test_the_table_of_contents_leads_to_every_section():
    anchors = set(re.findall(r"\]\(#([\w-]+)\)", TEXT))
    assert anchors == {re.sub(r"[^\w-]", "", s.lower().replace(" ", "-")) for s in SECTIONS}


def test_the_entry_page_fits_the_smallest_budget():
    """Codex reads at most 32 KiB of such files, a small model far less with profit. Claude Code reaches the page through CLAUDE.md."""
    assert len((REPO / "AGENTS.md").read_bytes()) < 6000
    assert (REPO / "CLAUDE.md").read_text(encoding="utf-8").strip() == "@AGENTS.md"
