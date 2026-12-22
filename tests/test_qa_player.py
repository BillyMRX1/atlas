"""Standalone QA runner: pure parsing, coordinate mapping and scope checks."""
import pytest

from atlas_core import qa_player as qa


def test_parse_rects_uses_latest_line():
    log = "[QA] rects a:1,2,3,4;\n[QA] rects a:10,20,30,40;b:5,6,7,8;\n"
    assert qa.parse_rects(log) == {"a": (10, 20, 30, 40), "b": (5, 6, 7, 8)}


def test_game_pixels_map_to_display_points():
    game = qa.parse_game_screen("[QA] screen w=2000 h=1200\n")
    assert game == (2000, 1200)
    assert qa.to_points(1000, 700, game, (1000.0, 600.0)) == (500, 350)
    assert qa.to_points(5, 6, None, None) == (5, 6)


def test_keys_are_allowlisted(tmp_path):
    s = qa.Session(tmp_path, tmp_path / "log", run=lambda *a, **k: None, sleep=lambda *_: None)
    with pytest.raises(qa.QAError):
        s.key("x", 0.1)


def test_unknown_scenario_and_unregistered_build_are_refused(tmp_path):
    (tmp_path / "qa_scenarios.yaml").write_text(
        "schema_version: 1\nbuilds: {}\nscenarios:\n  s: {build: nope, steps: []}\n")
    with pytest.raises(qa.QAError) as e:
        qa.run_scenario(tmp_path, tmp_path, "missing")
    assert e.value.code == "unknown_scenario"
    with pytest.raises(qa.QAError) as e:
        qa.run_scenario(tmp_path, tmp_path, "s")
    assert e.value.code == "scope"


def test_review_packet_is_one_time_ordered_timeline_without_verdicts(tmp_path):
    from atlas_core import qa_review
    run = {"evidence_dir": str(tmp_path), "verdict": {"player_behaviour": "failed"},
           "trace": [{"t": 1.0, "op": "click", "target": "settings_right", "x": 1, "y": 2}],
           "state_lines": [{"t": 0.5, "line": "[QA] state=Settings"}, {"t": 1.2, "line": "[QA] setting volume=6"}]}
    p = qa_review.packet(run, "A")
    assert [e["t"] for e in p["timeline"]] == [0.5, 1.0, 1.2]
    assert "verdict" not in str(p) and p["build_label"] == "A"


def test_extract_verdict_takes_last_json_object():
    from atlas_core import qa_review
    txt = 'reasoning {"player_behaviour": "passed"} more\n{"build_label": "B", "player_behaviour": "failed", "citations": []}'
    assert qa_review.extract_verdict(txt)["player_behaviour"] == "failed"


def test_letterboxed_game_maps_with_uniform_scale_and_offset():
    # 1280x720 rendered inside a 1000x700-point display -> bars top and bottom
    x, y = qa.to_points(1240, 40, (1280, 720), (1000.0, 700.0))
    k = 1000 / 1280
    assert x == round(1240 * k) and y == round((700 - 720 * k) / 2 + 40 * k)


def test_clean_save_refuses_protected_and_outside_paths(tmp_path, monkeypatch):
    from pathlib import Path
    monkeypatch.setenv("HOME", str(tmp_path / "home"))      # a regression here must not reach real saves
    with pytest.raises(qa.QAError):
        qa.clean_save_dir(tmp_path)
    with pytest.raises(qa.QAError):
        qa.clean_save_dir(Path.home() / "Library/Application Support/DefaultCompany/My Protected App", ["my protected app"])


def test_type_rejects_non_alphanumeric(tmp_path):
    (tmp_path / "qa_scenarios.yaml").write_text(
        "schema_version: 1\nbuilds:\n  b: {executable: /bin/echo}\nscenarios:\n  s: {build: b, steps: [{op: type, text: 'a;rm'}]}\n")
    class S(qa.Session):
        def launch(self, *a, **k): self.trace.append({"op": "launch"})
        def stop(self): pass
    with pytest.raises(qa.QAError):
        qa.run_scenario(tmp_path, tmp_path, "s", session_factory=lambda e, l: S(e, l, run=lambda *a, **k: None, sleep=lambda *_: None))
