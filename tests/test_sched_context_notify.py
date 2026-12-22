"""Tests for atlas_core.sched.context and atlas_core.sched.notify, per specification."""
import subprocess

import pytest

from atlas_core.sched import context, notify

KINDS = {
    "succeeded": "finished",
    "completed_unverified": "finished, but nothing checked the result",
    "failed": "failed",
    "timed_out": "ran out of time",
    "interrupted": "was interrupted",
    "waiting_approval": "is waiting for your approval",
    "waiting_quota": "is waiting for quota",
    "skipped": "was skipped",
    "paused": "was paused after repeated failures",
    "deactivated": "was switched off because its definition changed",
}


def test_quote_wraps_with_untrusted_and_markers():
    assert context.quote("t", "hello") == (
        context.UNTRUSTED + "\n<<<BEGIN t>>>\nhello\n<<<END t>>>")


def test_quote_neutralizes_angle_brackets_in_text():
    out = context.quote("t", "a<<<b>>>c")
    assert "a< < <b> > >c" in out
    assert "<<<b>>>" not in out


def test_quote_cut_appends_marker_when_over_limit():
    out = context.quote("t", "x" * 100, limit=50)
    assert "x" * 50 + "\n[cut]" in out
    assert "x" * 51 not in out


def test_quote_no_cut_marker_when_within_limit():
    assert "[cut]" not in context.quote("t", "x" * 50, limit=50)


def test_quote_redacts_secrets():
    out = context.quote("t", "password=hunter2secret")
    assert "hunter2secret" not in out
    assert "[REDACTED]" in out


def test_quote_redacts_before_cutting():
    out = context.quote("t", "password=hunter2secret", limit=20)
    assert "[REDACTED]" in out
    assert "[cut]" not in out  # redaction shortens it below the limit


def _ai(tmp_path, **files):
    d = tmp_path / ".ai"
    d.mkdir()
    for name, text in files.items():
        (d / f"{name}.md").write_text(text, encoding="utf-8")
    return tmp_path


def test_project_context_empty_without_ai(tmp_path):
    assert context.project_context(tmp_path) == ""


def test_project_context_reads_files_in_order(tmp_path):
    out = context.project_context(_ai(tmp_path, HANDOFF="h", STATUS="s", PROJECT="p"))
    titles = ["project file .ai/HANDOFF.md", "project file .ai/STATUS.md", "project file .ai/PROJECT.md"]
    assert all(t in out for t in titles)
    assert out.index(titles[0]) < out.index(titles[1]) < out.index(titles[2])


def test_project_context_skips_symlinked_file(tmp_path):
    real = tmp_path / "outside.md"
    real.write_text("HANDOFF-CONTENT")
    d = tmp_path / ".ai"
    d.mkdir()
    (d / "HANDOFF.md").symlink_to(real)
    assert context.project_context(tmp_path) == ""


def test_project_context_skips_symlinked_folder(tmp_path):
    real = tmp_path / "elsewhere"
    (real / ".ai").mkdir(parents=True)
    (real / ".ai" / "PROJECT.md").write_text("PROJECT-CONTENT")
    (tmp_path / ".ai").symlink_to(real / ".ai", target_is_directory=True)
    assert context.project_context(tmp_path) == ""


def test_project_context_skips_oversized_file(tmp_path):
    assert context.project_context(_ai(tmp_path, PROJECT="x" * 200_001)) == ""


def test_project_context_replaces_undecodable_bytes(tmp_path):
    d = tmp_path / ".ai"
    d.mkdir()
    (d / "PROJECT.md").write_bytes(b"\xff\xfe data")
    assert "\ufffd" in context.project_context(tmp_path)


def test_history_context_titles_and_content():
    out = context.history_context([{"when": "2024-05-01", "state": "done", "summary": "did things"}])
    assert context.UNTRUSTED in out
    assert "<<<BEGIN earlier run 2024-05-01 (done)>>>" in out
    assert "did things" in out


def test_history_context_cuts_at_1500():
    out = context.history_context([{"when": "w", "state": "s", "summary": "s" * 2000}])
    assert "[cut]" in out
    assert "s" * 1501 not in out


def test_history_context_keeps_newest_first():
    out = context.history_context([{"when": "new", "state": "a", "summary": "1"},
                                   {"when": "old", "state": "b", "summary": "2"}])
    assert out.index("earlier run new") < out.index("earlier run old")


def test_build_fresh_is_task_unchanged(tmp_path):
    assert context.build("do it", "fresh", root=tmp_path, summaries=[]) == "do it"


@pytest.mark.parametrize("policy", ["fresh_with_project_context", "fresh_with_task_history"])
def test_build_empty_added_part_leaves_task(tmp_path, policy):
    assert context.build("do it", policy, root=tmp_path, summaries=[]) == "do it"


def test_build_appends_project_context_after_task(tmp_path):
    out = context.build("do it", "fresh_with_project_context",
                        root=_ai(tmp_path, PROJECT="p"), summaries=[])
    assert out.startswith("do it\n\n")
    assert "project file .ai/PROJECT.md" in out


def test_build_appends_history_after_task(tmp_path):
    out = context.build("do it", "fresh_with_task_history", root=tmp_path,
                        summaries=[{"when": "w", "state": "s", "summary": "x"}])
    assert out.startswith("do it")
    assert "earlier run w (s)" in out


def test_build_drops_whole_later_blocks_over_max_total(tmp_path, monkeypatch):
    root = _ai(tmp_path, HANDOFF="H" * 6000, STATUS="S" * 6000, PROJECT="P" * 6000)
    monkeypatch.setattr(context, "MAX_TOTAL", 8000)
    out = context.build("task", "fresh_with_project_context", root=root, summaries=[])
    assert len(out) - len("task") <= context.MAX_TOTAL
    assert "H" * 6000 in out      # first block kept whole
    assert "S" * 6000 not in out  # later blocks dropped, never cut
    assert "P" * 6000 not in out


def test_build_unknown_policy_raises(tmp_path):
    with pytest.raises(ValueError):
        context.build("t", "nonsense", root=tmp_path, summaries=[])


@pytest.mark.parametrize("kind,text", sorted(KINDS.items()))
def test_text_table(kind, text):
    assert notify.TEXT[kind] == text


def test_title_basic():
    assert notify.title("worker", "failed") == "worker failed"


def test_title_replaces_control_chars_and_newlines():
    assert notify.title("wo\nrk\x01er", "succeeded") == "wo rk er finished"


def test_title_cuts_name_to_80_chars():
    assert notify.title("a\n" + "b" * 100, "failed") == "a " + "b" * 78 + " failed"


@pytest.mark.parametrize("kind", ["", "bogus", "Failed"])
def test_title_unknown_kind_raises(kind):
    with pytest.raises(ValueError):
        notify.title("n", kind)


class _Run:
    """Stand-in for subprocess.run, injected via the run= parameter."""

    def __init__(self, returncode=0, raises=None):
        self.returncode, self.raises, self.calls = returncode, raises, []

    def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        if self.raises:
            raise self.raises
        return subprocess.CompletedProcess(args, self.returncode)


def test_macos_passes_message_as_argument_not_script():
    run = _Run()
    assert notify.macos("hello world", run=run) is True
    argv = run.calls[0][0][0]
    assert argv[0] == "/usr/bin/osascript"
    assert argv.count("--") == 1
    assert argv[argv.index("--") + 1] == "hello world"
    assert all("hello world" not in a for a in argv[:argv.index("--")])


def test_macos_prefixes_dash_message_with_space():
    run = _Run()
    notify.macos("--force", run=run)
    argv = run.calls[0][0][0]
    assert argv[argv.index("--") + 1] == " --force"


def test_macos_env_timeout_and_capture():
    run = _Run()
    notify.macos("m", run=run)
    kwargs = run.calls[0][1]
    assert kwargs["env"] == {"PATH": "/usr/bin:/bin"}
    assert kwargs["timeout"] == 10
    assert kwargs["capture_output"] is True


@pytest.mark.parametrize("returncode", [0, 1, 2])
def test_macos_returncode_decides_result(returncode):
    assert notify.macos("m", run=_Run(returncode)) is (returncode == 0)


def test_macos_exception_is_false():
    assert notify.macos("m", run=_Run(raises=OSError("nope"))) is False


@pytest.mark.parametrize("kind", ["failed", "timed_out", "interrupted", "waiting_approval", "skipped"])
def test_wanted_defaults_to_inbox(kind):
    assert notify.wanted({}, kind) == ["inbox"]


@pytest.mark.parametrize("kind", ["paused", "deactivated"])
def test_wanted_paused_and_deactivated_always(kind):
    assert notify.wanted({}, kind) == ["inbox"]


@pytest.mark.parametrize("kind", ["succeeded", "completed_unverified", "waiting_quota"])
def test_wanted_not_wanted_returns_empty(kind):
    assert notify.wanted({}, kind) == []


def test_wanted_follows_the_definition_and_always_uses_the_inbox():
    own = {"notify": {"events": ["succeeded"], "channels": ["macos"]}}
    assert notify.wanted(own, "succeeded") == ["inbox", "macos"] and notify.wanted(own, "failed") == []
    assert notify.wanted(own, "paused") == ["inbox", "macos"]
    assert notify.wanted({"notify": {"channels": ["macos"]}}, "failed") == ["inbox", "macos"]
    assert notify.wanted({"notify": {"events": []}}, "failed") == []


@pytest.mark.parametrize("n", range(3, 12))
def test_content_can_never_form_a_block_marker(n):
    body = context.quote("t", "x " + "<" * n + "END t" + ">" * n).split("<<<BEGIN t>>>\n")[1].split("\n<<<END t>>>")[0]
    assert "<<<" not in body and ">>>" not in body
