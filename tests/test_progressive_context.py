"""Progressive context: verified read-only support, safe relative paths, a locked-down job context directory,
read resolution inside it, and the delivery report that fills it without losing approved text."""
import hashlib
import json
import os
import stat
from pathlib import Path

import pytest

from atlas_core.context_bundle import (
    CONTEXT_DIRNAME,
    INDEX_FILENAME,
    MANIFEST_FILENAME,
    MAX_CONTEXT_BYTES,
    MAX_CONTEXT_FILES,
    MAX_REL_PATH_LEN,
    ContextBundleError,
    cleanup,
    format_pointer_block,
    materialize,
    resolve_context_read,
    validate_rel_path,
)
from atlas_core.workers import pi, progressive_support
from atlas_core.delivery import collect, manifest, render_manifest_md


def _row(parts, kind=None, id_=None):
    for r in parts:
        if (kind is None or r["kind"] == kind) and (id_ is None or r["id"] == id_):
            return r
    raise KeyError(f"kind={kind} id={id_}")


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _item(path, text, *, kind="reference", id_=None, required=False):
    return {"path": path, "kind": kind, "id": id_ or path, "text": text,
            "sha256": _sha(text), "required": required}


# ------------------------------------------------------------------ progressive support

@pytest.mark.parametrize("executor,sandbox,mode", [
    ("pi", False, "kernel_sandbox_readonly"),
    ("codex", True, "native_sandbox_readonly"),
])
def test_supported_executors_are_verified(executor, sandbox, mode):
    r = progressive_support(executor, ["read_project_only"] if sandbox else [])
    assert (r["supported"], r["mode"], r["verified"]) == (True, mode, True) and r["reason"]


@pytest.mark.parametrize("executor,sandbox", [("codex", False), ("claude", False), ("antigravity", False),
                                              ("opencode", False), ("unknown", False), ("", False)])
def test_everything_else_is_unsupported_honestly(executor, sandbox):
    r = progressive_support(executor, ["read_project_only"] if sandbox else [])
    assert (r["supported"], r["mode"], r["verified"]) == (False, "unsupported", False) and r["reason"]


# ------------------------------------------------------------------ validate_rel_path

def test_valid_paths_are_accepted_and_returned_canonical():
    for p in ("notes.md", "notes.txt", "skills/own-one/SKILL.md", "references/a/b.txt", "refs.v1/one-two_3.md"):
        assert validate_rel_path(p) == p


@pytest.mark.parametrize("p", ["", "/etc/passwd", "C:foo.md", "c:\\x.md", "a\\b.md", "../x.md", "a/../b.md",
                               "./a.md", "a/./b.md", ".secret.md", "sub/.hidden.md", "a b.md", "a;rm -rf.md",
                               "a$(x).md", "a|b.md", "a`b.md", "a.py", "a.sh", "a.bin", "a.yaml", "a.json",
                               "noext", "a\x00.md", "x" * (MAX_REL_PATH_LEN + 1)])
def test_unsafe_paths_are_rejected(p):
    with pytest.raises(ContextBundleError):
        validate_rel_path(p)


@pytest.mark.parametrize("p", ["INDEX.md", "index.md"])
def test_reserved_top_level_names_are_rejected(p):
    with pytest.raises(ContextBundleError) as e:
        validate_rel_path(p)
    assert e.value.code == "reserved"


def test_reserved_manifest_name_and_nested_index():
    with pytest.raises(ContextBundleError):
        validate_rel_path("manifest.json")          # rejected (not a text extension) before the reserved check
    assert validate_rel_path("sub/INDEX.md") == "sub/INDEX.md"   # the reservation applies to the top level only


def test_non_string_path_is_rejected():
    with pytest.raises(ContextBundleError):
        validate_rel_path(None)  # type: ignore[arg-type]


# ------------------------------------------------------------------ materialize + cleanup

def _report(*items):
    return {"progressive_items": list(items)}


def test_materialize_writes_locked_files_index_and_manifest(tmp_path):
    job = tmp_path / "job"
    job.mkdir()
    items = [_item("notes.md", "alpha text", kind="reference"),
             _item("skills/own/SKILL.md", "beta text", kind="skill", id_="own", required=True)]
    out = materialize(job, _report(*items), job_id="job-1", agent="atlas")

    ctx = job / CONTEXT_DIRNAME
    assert out["context_dir"] == str(ctx.resolve()) and out["file_count"] == 2
    assert out["total_bytes"] == len("alpha text") + len("beta text")
    assert out["files"] == {"notes.md": _sha("alpha text"), "skills/own/SKILL.md": _sha("beta text")}
    assert (ctx / "notes.md").read_text() == "alpha text"
    assert (ctx / "skills" / "own" / "SKILL.md").read_text() == "beta text"

    index = (ctx / INDEX_FILENAME).read_text()
    assert "notes.md" in index and "skills/own/SKILL.md" in index and "job-1" in index and "atlas" in index
    man = json.loads((ctx / MANIFEST_FILENAME).read_text())
    assert (man["job_id"], man["agent"], man["file_count"], man["total_bytes"]) == ("job-1", "atlas", 2, out["total_bytes"])
    assert {i["path"]: i["sha256"] for i in man["items"]} == out["files"]
    assert _row(man["items"], id_="own")["required"] is True

    mode = lambda p: stat.S_IMODE(p.stat().st_mode)
    for f in (ctx / "notes.md", ctx / "skills" / "own" / "SKILL.md", ctx / INDEX_FILENAME, ctx / MANIFEST_FILENAME):
        assert mode(f) == 0o444
    for d in (ctx, ctx / "skills", ctx / "skills" / "own"):
        assert mode(d) == 0o555


def test_materialize_uses_a_given_manifest_verbatim(tmp_path):
    job = tmp_path / "job"
    job.mkdir()
    out = materialize(job, _report(_item("a.md", "x")), job_id="j", agent="a", manifest_data={"custom": True})
    assert json.loads(Path(out["manifest_path"]).read_text()) == {"custom": True}


@pytest.mark.parametrize("code,items", [
    ("duplicate_path", [_item("a.md", "x"), _item("A.md", "y")]),          # case-insensitive duplicate
    ("hash_mismatch", [{**_item("a.md", "x"), "sha256": _sha("different text")}]),
    ("invalid_hash", [{**_item("a.md", "x"), "sha256": "not-a-sha"}]),
    ("invalid", ["not-a-dict"]),
    ("invalid", [_item("a.md", "x", kind="", id_="x")]),
    ("too_many_files", [_item(f"f{i:03d}.md", "x") for i in range(MAX_CONTEXT_FILES + 1)]),
    ("too_many_bytes", [_item("big.md", "x" * (MAX_CONTEXT_BYTES + 1))]),
])
def test_materialize_rejects_unsafe_reports(tmp_path, code, items):
    job = tmp_path / "job"
    job.mkdir()
    with pytest.raises(ContextBundleError) as e:
        materialize(job, {"progressive_items": items}, job_id="j", agent="a")
    assert e.value.code == code
    assert not (job / CONTEXT_DIRNAME).exists()


def test_materialize_refuses_a_symlinked_job_dir_and_an_existing_context_dir(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "job-link"
    link.symlink_to(real)
    with pytest.raises(ContextBundleError) as e:
        materialize(link, _report(_item("a.md", "x")), job_id="j", agent="a")
    assert e.value.code == "bad_job_dir"

    job = tmp_path / "job"
    job.mkdir()
    (job / CONTEXT_DIRNAME).mkdir()
    with pytest.raises(ContextBundleError) as e:
        materialize(job, _report(_item("a.md", "x")), job_id="j", agent="a")
    assert e.value.code == "exists"


def test_materialize_removes_a_half_built_tree_on_error(tmp_path, monkeypatch):
    import atlas_core.context_bundle as cb
    real_write = cb._write_locked
    calls = {"n": 0}

    def flaky(path, data):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("disk on fire")
        real_write(path, data)

    monkeypatch.setattr(cb, "_write_locked", flaky)
    job = tmp_path / "job"
    job.mkdir()
    with pytest.raises(OSError):
        materialize(job, _report(_item("a.md", "x"), _item("b.md", "y")), job_id="j", agent="a")
    assert not (job / CONTEXT_DIRNAME).exists()          # nothing half-written is left behind


def test_cleanup_removes_the_locked_tree_and_says_when_nothing_was_there(tmp_path):
    job = tmp_path / "job"
    job.mkdir()
    materialize(job, _report(_item("notes.md", "x"), _item("sub/deep/other.txt", "y")), job_id="j", agent="a")
    ctx = job / CONTEXT_DIRNAME
    assert (ctx / "notes.md").is_file()
    assert cleanup(job) is True
    assert not ctx.exists()
    assert cleanup(job) is False                          # absent: honest False, no error


def test_cleanup_refuses_a_symlinked_context_path(tmp_path):
    job = tmp_path / "job"
    job.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (job / CONTEXT_DIRNAME).symlink_to(elsewhere)
    with pytest.raises(ContextBundleError) as e:
        cleanup(job)
    assert e.value.code == "symlink" and elsewhere.is_dir()


# ------------------------------------------------------------------ resolve_context_read

@pytest.fixture
def ctx(tmp_path):
    d = tmp_path / "job" / CONTEXT_DIRNAME
    (d / "skills" / "own").mkdir(parents=True)
    (d / "notes.md").write_text("alpha")
    (d / "skills" / "own" / "SKILL.md").write_text("beta")
    (tmp_path / "outside.md").write_text("secret")
    return d


def test_resolve_accepts_paths_strictly_inside(ctx):
    assert resolve_context_read(ctx, str(ctx / "notes.md")) == "notes.md"
    assert resolve_context_read(ctx, str(ctx / "skills" / "own" / "SKILL.md")) == "skills/own/SKILL.md"


def test_resolve_relative_against_a_cwd_inside(ctx):
    assert resolve_context_read(ctx, "SKILL.md", cwd=ctx / "skills" / "own") == "skills/own/SKILL.md"


def test_resolve_rejects_unsafe_or_outside_paths(ctx, tmp_path):
    assert resolve_context_read(ctx, str(ctx)) is None                     # the context dir itself
    assert resolve_context_read(ctx, str(tmp_path / "outside.md")) is None  # outside
    assert resolve_context_read(ctx, str(ctx / ".." / "outside.md")) is None  # traversal out
    assert resolve_context_read(ctx, "notes.md") is None                    # relative, no cwd: never guessed
    assert resolve_context_read(ctx, "INDEX.md", cwd=tmp_path) is None      # relative to a cwd outside
    assert resolve_context_read(ctx, "a\x00.md") is None                    # NUL byte
    assert resolve_context_read(ctx, str(ctx / "missing.md")) is None       # does not exist
    assert resolve_context_read(ctx, str(ctx / "skills")) is None           # a directory is not a readable file


def test_resolve_follows_only_symlinks_that_stay_inside(ctx, tmp_path):
    inside = ctx / "alias.md"
    inside.symlink_to(ctx / "notes.md")
    assert resolve_context_read(ctx, str(inside)) == "notes.md"
    escaping = ctx / "escape.md"
    escaping.symlink_to(tmp_path / "outside.md")
    assert resolve_context_read(ctx, str(escaping)) is None


# ------------------------------------------------------------------ delivery: progressive items

def _shared(base, sid, *, text="skill body", refs=None):
    d = base / sid
    (d / "references").mkdir(parents=True, exist_ok=True)
    (d / "SKILL.md").write_text(text)
    for name, content in (refs or {}).items():
        (d / "references" / name).write_text(content)
    return d


def _sf(base):
    def fn(sid):
        f = base / sid
        return {"path": str(f), "valid": True, "enabled": True} if f.is_dir() else None
    return fn


def test_overflowing_optional_refs_become_progressive_items_with_exact_hashes(tmp_path):
    ad, sd = tmp_path / "agent", tmp_path / "shared"
    ad.mkdir()
    _shared(sd, "one", refs={"a.md": "A" * 200, "b.md": "B" * 50})
    r = collect({"skills": ["one"]}, ad, _sf(sd), max_bytes=50, progressive=True)

    row = _row(r["parts"], "skill_reference", "one/references/a.md")
    assert (row["state"], row["availability"], row["delivery_method"]) == (
        "available_on_demand", "available_on_demand", "progressive_file")
    assert row["sha256"] == _sha("A" * 200) and row["progressive_path"] == "skills/one/references/a.md"
    item = next(i for i in r["progressive_items"] if i["path"] == "skills/one/references/a.md")
    assert item["text"] == "A" * 200 and item["sha256"] == _sha("A" * 200) and item["bytes"] == 200
    assert item["required"] is False and r["progressive_count"] == 2
    assert r["progressive_bytes"] == 250
    assert {p["path"] for p in r["progressive_items"]} == {"skills/one/references/a.md", "skills/one/references/b.md"}


def test_unselected_optional_skills_are_never_padded_into_progressive_items(tmp_path):
    ad, sd = tmp_path / "agent", tmp_path / "shared"
    ad.mkdir()
    _shared(sd, "one", refs={"a.md": "A" * 200})
    _shared(sd, "two", refs={"b.md": "B" * 200})
    r = collect({"skills": ["one", "two"]}, ad, _sf(sd), max_bytes=50, select=[], progressive=True)
    assert _row(r["parts"], "skill", "one")["state"] == "not_selected"
    assert _row(r["parts"], "skill", "two")["state"] == "not_selected"
    assert r.get("progressive_items") == [] and r["progressive_count"] == 0


def test_required_skill_references_rank_ahead_of_optional_skills(tmp_path):
    ad, sd = tmp_path / "agent", tmp_path / "shared"
    ad.mkdir()
    _shared(sd, "req", refs={"a.md": "x" * 10})
    _shared(sd, "opt", refs={"b.md": "y" * 10})
    prof = {"skills": ["req", "opt"], "required": {"references": ["req/references/a.md"]}}
    r = collect(prof, ad, _sf(sd))
    ids = [p["id"] for p in r["parts"] if p["kind"] == "skill_reference"]
    assert ids.index("req/references/a.md") < ids.index("opt/references/b.md")
    assert _row(r["parts"], "skill_reference", "req/references/a.md")["required"] is True


def test_identical_optional_text_is_deduplicated_without_double_counting(tmp_path):
    ad, sd = tmp_path / "agent", tmp_path / "shared"
    ad.mkdir()
    dup = "D" * 100
    _shared(sd, "one", text="One.", refs={"dup.md": dup})
    _shared(sd, "two", text="Two.", refs={"dup.md": dup})
    r = collect({"skills": ["one", "two"]}, ad, _sf(sd))
    first = _row(r["parts"], "skill_reference", "one/references/dup.md")
    second = _row(r["parts"], "skill_reference", "two/references/dup.md")
    assert first["state"] == "delivered" and first["bytes"] == 100
    assert second["deduplicated_of"] == "one/references/dup.md" and second["bytes"] == 0
    assert sum(p["bytes"] for p in r["parts"] if p["kind"] != "role") == r["bytes"]


def test_mandatory_overflow_fails_closed_with_actionable_totals(tmp_path):
    ad = tmp_path / "agent"
    (ad / "references").mkdir(parents=True)
    (ad / "references" / "big.md").write_text("X" * 200)
    r = collect({"required": {"references": ["big.md"]}}, ad, lambda _: None, max_bytes=50, progressive=True)
    assert r["state"] == "blocked" and r["mandatory_complete"] is False
    assert r["progressive_items"] == [] and r["progressive_count"] == 0
    assert r["blocked"][0] == "mandatory context totals 200 bytes, exceeding delivery limit of 50 bytes"
    assert any("big.md" in b and "200 bytes" in b for b in r["blocked"])


def test_non_text_assets_are_excluded_without_breaking_text_completeness(tmp_path):
    ad, sd = tmp_path / "agent", tmp_path / "shared"
    ad.mkdir()
    _shared(sd, "s", refs={"r.md": "text part"})
    (sd / "s" / "scripts").mkdir()
    (sd / "s" / "scripts" / "check.py").write_text("print(1)")
    (sd / "s" / "agents").mkdir()
    (sd / "s" / "agents" / "openai.yaml").write_text("model: x")
    r = collect({"skills": ["s"]}, ad, _sf(sd))
    assert r["non_text_omitted_count"] == 1
    assert r["text_complete"] is True and r["mandatory_complete"] is True
    assert _row(r["parts"], "skill_files", "s")["state"] == "unsupported"


# ------------------------------------------------------------------ NDY-like fixture: 7 skills, tight budget

_SKILL_SIZE, _REF_SIZE, _REFS_PER_SKILL = 7800, 2134, 3   # 7 skills ≈ 54.6 KB + ≈ 44.8 KB of refs


def _ndy_ref_text(skill_name: str, idx: int) -> str:
    prefix = f"[{skill_name}#r{idx}] "
    return prefix + "R" * (_REF_SIZE - len(prefix))


def _ndy(tmp_path):
    ad, sd = tmp_path / "agent", tmp_path / "shared"
    ad.mkdir()
    (ad / "AGENT.md").write_text("role text\n")
    names = ["primary-skill"] + [f"extra-skill-{i}" for i in range(1, 7)]
    for name in names:
        prefix = f"[{name}] "
        _shared(sd, name, text=prefix + "S" * (_SKILL_SIZE - len(prefix)),
                refs={f"r{j}.md": _ndy_ref_text(name, j) for j in range(_REFS_PER_SKILL)})
    return {"instructions": "AGENT.md", "skills": names}, ad, _sf(sd)


def test_ndy_without_progressive_omits_the_overflowing_references(tmp_path):
    prof, ad, fn = _ndy(tmp_path)
    r = collect(prof, ad, fn, max_bytes=60000)
    assert "progressive_items" not in r
    assert all(_row(r["parts"], "skill", n)["state"] == "delivered" for n in prof["skills"])
    refs = [p for p in r["parts"] if p["kind"] == "skill_reference"]
    assert len(refs) == 7 * _REFS_PER_SKILL
    assert all(p["state"] == "omitted" for p in refs)
    assert r["state"] == "partial" and r["bytes"] == 7 * _SKILL_SIZE
    remaining = 60000 - 7 * _SKILL_SIZE
    total = _REFS_PER_SKILL * _REF_SIZE
    assert _row(r["parts"], id_="primary-skill/references/r0.md")["reason"] == (
        f"{_REFS_PER_SKILL} extra file(s) of this skill are {total} bytes together, "
        f"{remaining} left of 60000; choose the ones you need by name")


def test_ndy_with_progressive_moves_every_overflowing_reference_on_demand(tmp_path):
    prof, ad, fn = _ndy(tmp_path)
    r = collect(prof, ad, fn, max_bytes=60000, progressive=True)
    refs = [p for p in r["parts"] if p["kind"] == "skill_reference"]
    assert all(p["state"] == "available_on_demand" for p in refs)          # zero silent loss
    assert r["progressive_count"] == 7 * _REFS_PER_SKILL
    assert r["progressive_bytes"] == 7 * _REFS_PER_SKILL * _REF_SIZE
    assert {i["path"] for i in r["progressive_items"]} == {
        f"skills/{n}/references/r{j}.md" for n in prof["skills"] for j in range(_REFS_PER_SKILL)}
    for i in r["progressive_items"]:
        skill_name = i["id"].split("/")[0]
        idx = int(i["id"].split("/")[-1][1:-3])
        expected = _ndy_ref_text(skill_name, idx)
        assert i["sha256"] == _sha(expected) and i["text"] == expected
        assert i["bytes"] == _REF_SIZE and i["required"] is False
    assert r["bytes"] == 7 * _SKILL_SIZE and r["state"] == "complete"


def test_ndy_with_an_explicit_selection_delivers_only_the_chosen_skill(tmp_path):
    prof, ad, fn = _ndy(tmp_path)
    r = collect(prof, ad, fn, max_bytes=60000, select=["primary-skill"])
    assert _row(r["parts"], "skill", "primary-skill")["state"] == "delivered"
    primary_refs = [p for p in r["parts"] if p["kind"] == "skill_reference"]
    assert len(primary_refs) == _REFS_PER_SKILL and all(p["state"] == "delivered" for p in primary_refs)
    assert all(_row(r["parts"], "skill", n)["state"] == "not_selected" for n in prof["skills"][1:])
    assert not any(p["state"] in ("omitted", "missing", "invalid", "disabled", "unapproved", "denied") for p in r["parts"])
    assert r["state"] == "complete" and r["bytes"] == _SKILL_SIZE + _REFS_PER_SKILL * _REF_SIZE


# ------------------------------------------------------------------ manifest, rendering, pointer block

def test_manifest_strips_text_and_keeps_the_estimate_method(tmp_path):
    ad, sd = tmp_path / "agent", tmp_path / "shared"
    ad.mkdir()
    _shared(sd, "one", refs={"a.md": "A" * 200})
    r = collect({"skills": ["one"]}, ad, _sf(sd), max_bytes=50, progressive=True)
    m = manifest(r)
    assert "text" not in m and all("text" not in p for p in m["parts"])
    assert m["estimate_method"] == "bytes_div_4_approx"
    assert (m["state"], m["mandatory_complete"], m["text_complete"]) == (r["state"], r["mandatory_complete"], r["text_complete"])
    assert m["progressive_count"] == r["progressive_count"] and m["progressive_bytes"] == r["progressive_bytes"]
    assert "A" * 200 not in json.dumps(m)


def test_render_manifest_md_summarises_state_and_gaps(tmp_path):
    ad, sd = tmp_path / "agent", tmp_path / "shared"
    ad.mkdir()
    _shared(sd, "one", refs={"a.md": "A" * 200})
    r = collect({"skills": ["one"]}, ad, _sf(sd), max_bytes=50, progressive=True)
    md = render_manifest_md(r)
    assert "Context delivery:" in md and "**complete**" in md and "bytes_div_4_approx" in md
    assert "| Kind | ID | Req | Sel | Method | State | Bytes | Reason |" in md
    assert "On-demand progressive items: `1` (200 B)" in md
    assert "available_on_demand" in md and "progressive_file" in md


def test_render_manifest_md_lists_blocked_reasons():
    md = render_manifest_md({"state": "blocked", "blocked": ["mandatory context totals 200 bytes"],
                             "parts": [], "bytes": 0, "max_bytes": 50})
    assert "**Blocked:**" in md and "- mandatory context totals 200 bytes" in md


def test_format_pointer_block_lists_the_catalog_and_truncates_cleanly():
    bundle = {"index_path": "/job/context/INDEX.md", "file_count": 3, "total_bytes": 300}
    items = [{"path": p} for p in ("notes.md", "skills/own/SKILL.md", "refs/b.txt")]
    block = format_pointer_block(bundle, items)
    assert "/job/context/INDEX.md" in block and "3 approved" in block and "300 bytes total" in block
    assert all(f"`{p}`" in block for p in ("notes.md", "skills/own/SKILL.md", "refs/b.txt"))
    assert "more" not in block

    many = [{"path": f"refs/f{i:02d}.md"} for i in range(15)]
    block = format_pointer_block({"index_path": "/job/context/INDEX.md", "file_count": 15, "total_bytes": 1500}, many)
    assert "and 3 more" in block
    assert "`refs/f11.md`" in block and "`refs/f12.md`" not in block and "`refs/f14.md`" not in block


def test_materialized_bundle_feeds_the_pointer_block(tmp_path):
    job = tmp_path / "job"
    job.mkdir()
    out = materialize(job, _report(_item("notes.md", "x")), job_id="j", agent="a")
    block = format_pointer_block(out, [{"path": "notes.md"}])
    assert INDEX_FILENAME in out["index_path"] and "1 approved" in block and "`notes.md`" in block
    assert os.access(job / CONTEXT_DIRNAME, os.R_OK | os.X_OK) and not os.access(job / CONTEXT_DIRNAME, os.W_OK)


# ------------------------------------------------------------------ real macOS Seatbelt kernel enforcement

def test_seatbelt_context_dir_is_readonly_nonexec_and_isolated(tmp_path):
    import shutil, subprocess
    if not shutil.which("sandbox-exec"):
        pytest.skip("sandbox-exec not available")
    from atlas_core import runner
    repo = Path(__file__).resolve().parents[1]
    atlas_root = tmp_path / "atlas_home"
    (atlas_root / "state" / "jobs").mkdir(parents=True)
    (atlas_root / "skills" / "other-skill").mkdir(parents=True)
    secret_skill = atlas_root / "skills" / "other-skill" / "SKILL.md"
    secret_skill.write_text("SECRET-SKILL-CANARY")
    job_dir = atlas_root / "state" / "jobs" / "j_0000000000000001"
    (job_dir / "work").mkdir(parents=True)
    sibling = atlas_root / "state" / "jobs" / "j_0000000000000002" / "other.txt"
    sibling.parent.mkdir(parents=True)
    sibling.write_text("SIBLING-CANARY")
    agent_dir = tmp_path / "agent"
    agent_dir.mkdir()
    proj = tmp_path / "proj"
    proj.mkdir()

    body = "# Approved Ref\nPROGRESSIVE_KERNEL_OK\n"
    bundle = materialize(
        job_dir,
        {"progressive_items": [{"path": "skills/demo/references/g.md", "kind": "skill_reference", "id": "demo/references/g.md", "text": body, "sha256": _sha(body)}]},
        job_id="j_0000000000000001",
        agent="demo",
    )
    ctx_dir = Path(bundle["context_dir"])
    guide = ctx_dir / "skills/demo/references/g.md"
    rules = (
        (repo / "sandbox/local-worker.sb").read_text()
        + '\n(deny mach-lookup (global-name (param "MARK")))'
        + '\n(allow file-read* file-read-data (subpath (param "CONTEXT_DIR")))'
        + '\n(deny file-write* (subpath (param "CONTEXT_DIR")))'
        + '\n(deny process-exec* (subpath (param "CONTEXT_DIR")))'
    )

    def sb(*cmd):
        return subprocess.run(
            ["/usr/bin/sandbox-exec", "-p", rules,
             "-D", f"HOME={Path.home().resolve()}",
             "-D", f"WORK_DIR={proj.resolve()}",
             "-D", f"PROJECT_READ={proj.resolve()}",
             "-D", "PI_BIN=/bin/cat", "-D", "PI_INSTALL=/bin",
             "-D", "PI_NODE=/usr/bin", "-D", "PATH_NODE=/usr/bin/true",
             "-D", f"JOB_DIR={job_dir.resolve()}",
             "-D", f"AGENT_DIR={agent_dir.resolve()}",
             "-D", f"AGENT_DIR_RE={pi.regex_escape(str(agent_dir.resolve()))}",
             "-D", f"ATLAS_ROOT={atlas_root.resolve()}",
             "-D", f"ATLAS_SOURCE={repo.resolve()}",
             "-D", f"WORK_DIR_RE={pi.regex_escape(str(proj.resolve()))}",
             "-D", "LLM=localhost:1", "-D", "MARK=com.atlas.test.sbctx",
             "-D", f"CONTEXT_DIR={ctx_dir.resolve()}",
             *cmd],
            capture_output=True, text=True, timeout=10,
        )

    assert sb("/bin/cat", bundle["index_path"]).returncode == 0
    assert "PROGRESSIVE_KERNEL_OK" in sb("/bin/cat", str(guide)).stdout
    assert sb("/bin/sh", "-c", f"echo x > '{ctx_dir}/evil.md'").returncode != 0
    assert sb("/bin/rm", "-f", str(guide)).returncode != 0
    assert sb(str(guide)).returncode != 0
    assert "SECRET-SKILL-CANARY" not in sb("/bin/cat", str(secret_skill)).stdout
    assert "SIBLING-CANARY" not in sb("/bin/cat", str(sibling)).stdout
    assert cleanup(job_dir) is True and not ctx_dir.exists()
