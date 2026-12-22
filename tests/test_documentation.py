"""The documentation shows commands and settings that exist."""
import re
import shlex
from pathlib import Path

import pytest
import yaml

from atlas_core import cli, config, gateway

REPO = Path(__file__).resolve().parents[1]
PAGES = [*REPO.glob("*.md"), *(REPO / "docs").glob("*.md"), *(REPO / "examples").rglob("*.md"), *(REPO / "skills").rglob("*.md")]


def blocks(page: Path, lang: str) -> list[str]:
    found = re.finditer(r"^( *)```" + lang + r"\n(.*?)^\1```", page.read_text(), re.M | re.S)
    return [re.sub(rf"^{m[1]}", "", m[2], flags=re.M) for m in found]


def commands(page: Path) -> list[str]:
    text = "\n".join(blocks(page, "sh"))
    text = re.sub(r"<<'(\w+)'\n.*?\n\1$", "", text, flags=re.M | re.S)      # file contents
    return [ln.strip() for ln in text.splitlines() if re.match(r"\s*(atlas|bin/atlas) ", ln)]


@pytest.mark.parametrize("page", PAGES, ids=lambda p: str(p.relative_to(REPO)))
def test_every_documented_command_is_understood(page):
    parser = cli.build()
    for line in commands(page):
        argv = shlex.split(re.sub(r"<([\w -]+)>", "1", line), comments=True)
        try:
            parser.parse_args(argv[1:])
        except SystemExit as e:
            assert e.code == 0, f"{page.name}: {line}"


def test_the_check_above_finds_commands():
    assert len(commands(REPO / "docs" / "customization.md")) > 15 and len(commands(REPO / "README.md")) >= 5


def test_documented_schedules_and_profiles_fit_their_schema(atlas_env):
    seen = 0
    for page in PAGES:
        docs = blocks(page, "yaml") + [m[2] for b in blocks(page, "sh") for m in re.finditer(r"<<'(\w+)'\n(.*?)\n\1$", b, re.M | re.S) if m[2].startswith("schema_version")]
        for text in docs:
            data = yaml.safe_load(text)
            assert data is not None, page.name
            if not isinstance(data, dict) or "schema_version" not in data:
                continue
            kind = next((k for key, k in (("trigger", "schedule"), ("commands", "commands"), ("providers", "providers"), ("projects", "projects")) if key in data), None)
            if kind:
                assert config.schema_errors(atlas_env, kind, data) == [], page.name
                seen += 1
    assert seen >= 5


def test_the_gateway_documents_the_home_argument(capsys):
    with pytest.raises(SystemExit):
        gateway.main(["--help"])
    assert "--home" in capsys.readouterr().out


def test_no_command_deletes_a_fixed_shared_folder():
    for page in PAGES:
        for b in blocks(page, "sh"):
            assert not re.search(r"rm -[a-z]*r[a-z]* +(--)? *[\"']?(/tmp|/var|~|\$HOME)", b), page.name


ABSOLUTE = re.compile(r"enterprise-ready|completely secure|zero risk|universal compatibility|unlimited hardware|works with every|100% (safe|secure)", re.I)


def test_no_claims_that_cannot_be_kept():
    assert [p.name for p in PAGES if ABSOLUTE.search(p.read_text())] == []


def _anchor(heading: str) -> str:
    return re.sub(r"[^\w\- ]", "", heading.strip().lower().replace("`", "")).replace(" ", "-")


def test_links_to_headings_exist():
    for page in PAGES:
        for target, anchor in re.findall(r"\]\((?!https?:)([^)#]*)#([^)]+)\)", page.read_text()):
            text = ((page.parent / target) if target else page).read_text()
            assert anchor in {_anchor(h) for h in re.findall(r"^#+ (.+)$", text, re.M)}, f"{page.name}: {target}#{anchor}"


def test_documented_limits_match_the_schema_and_defaults():
    import json
    text = (REPO / "docs" / "configuration.md").read_text()
    shipped = yaml.safe_load((REPO / "defaults" / "policy.yaml").read_text())
    top = json.loads((REPO / "schemas" / "policy.schema.json").read_text())["properties"]
    for name in ("max_timeout_seconds", "max_delegation_depth", "max_concurrency", "approval_expiry_minutes"):
        row = re.search(rf"^\| `{name}` \| (\d+)[^|]*\| (\d+) \|", text, re.M)
        assert (int(row[1]), int(row[2])) == (shipped[name], top[name]["maximum"]), name
