"""dev/evidence.py cleans test evidence for reviewers: parsed values are cleaned so the XML, JSON and JSONL
stay parseable, no case is lost, and no error message carries file content."""
import importlib.util
import json
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location("evidence", Path(__file__).resolve().parents[1] / "dev" / "evidence.py")
ev = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ev)

RULES = [[r"/Volumes/someone/project", "<WORKSPACE>"]]

JUNIT = """<?xml version="1.0"?>
<testsuites>
  <testsuite name="suite" tests="2">
    <testcase classname="a" file="/Volumes/someone/project/tests/test_a.py" name="one"/>
    <testcase classname="a" file="/Volumes/someone/project/tests/test_b.py" name="two">
      <failure message="/Volumes/someone/project failed">traceback at /Volumes/someone/project/x.py line 3</failure>
    </testcase>
  </testsuite>
</testsuites>
"""


def test_xml_cleaned_in_parsed_values_and_still_parses(tmp_path):
    out = ev.clean_xml(JUNIT.encode("utf-8"), RULES)
    root = ET.fromstring(out)                       # the file parses after cleaning
    cases = list(root.iter("testcase"))
    assert "<WORKSPACE>" in cases[0].get("file")
    assert "/Volumes/someone" not in cases[0].get("file")
    failure = cases[1].find("failure")
    assert "<WORKSPACE>" in failure.text
    assert "/Volumes/someone" not in failure.text
    target = tmp_path / "results.xml"
    target.write_bytes(out)
    ev.check_file(target)                           # and check_file agrees


def test_the_same_rules_on_raw_xml_would_break_it():
    raw = ev.clean_text(JUNIT, RULES)
    with pytest.raises(ET.ParseError):
        ET.fromstring(raw.encode("utf-8"))


def test_escaped_text_keeps_its_meaning():
    data = b'<r a="x &amp; &lt;y">t &amp; &lt;z</r>'
    out = ev.clean_xml(data, [])
    root = ET.fromstring(out)
    assert root.get("a") == "x & <y"
    assert root.text == "t & <z"
    assert b"&amp;" in out and b"&lt;" in out      # serialized again escaped


def test_windows_path_in_json_is_found_in_the_decoded_string():
    doc = {"file": "C:\\Users\\someone\\proj\\main.py"}
    rules = [[r"C:\\Users\\someone", "C:\\new place"]]   # the pattern matches one literal backslash; the replacement is plain text
    out = ev.clean_json(json.dumps(doc).encode("utf-8"), rules)
    assert json.loads(out)["file"] == "C:\\new place\\proj\\main.py"


def test_json_at_any_depth_and_keys():
    doc = {"a/b": ["/Volumes/someone/project/x", {"deep": "/Volumes/someone/project/y"}], "n": 1.5, "b": True, "z": None}
    out = ev.clean_json(json.dumps(doc).encode("utf-8"), RULES)
    cleaned = json.loads(out)
    assert "<WORKSPACE>" in cleaned["a/b"][0]
    assert "<WORKSPACE>" in cleaned["a/b"][1]["deep"]
    assert cleaned["n"] == 1.5 and cleaned["b"] is True and cleaned["z"] is None


def test_equal_keys_after_cleaning_are_an_error():
    with pytest.raises(ValueError):
        ev.clean_json(b'{"a/b": 1, "ab": 2}', [[r"/", ""]])
    assert json.loads(ev.clean_json(b'{"a/b": 1}', [[r"/", ""]])) == {"ab": 1}


def test_jsonl_is_cleaned_line_by_line():
    data = b'{"path": "/Volumes/someone/project/a"}\n\n{"path": "/Volumes/someone/project/b"}\n'
    out = ev.clean_jsonl(data, RULES)
    lines = [json.loads(x) for x in out.decode("utf-8").splitlines() if x.strip()]
    assert lines == [{"path": "<WORKSPACE>/a"}, {"path": "<WORKSPACE>/b"}]


def test_jsonl_error_names_the_line_and_not_its_content():
    data = b'{"ok": 1}\nPRIVATE-SECRET-CONTENT\n'
    with pytest.raises(ValueError) as err:
        ev.clean_jsonl(data, RULES)
    assert "line 2" in str(err.value)
    assert "PRIVATE-SECRET-CONTENT" not in str(err.value)


def junit_four(tmp_path):
    body = """<?xml version="1.0"?>
<testsuites>
  <testsuite name="suite" tests="4">
    <testcase name="ok"/>
    <testcase name="skip"><skipped message="why"/></testcase>
    <testcase name="fail"><failure>boom</failure></testcase>
    <testcase name="err"><error>boom</error></testcase>
  </testsuite>
</testsuites>
"""
    file = tmp_path / "results.xml"
    file.write_text(body, encoding="utf-8")
    return file


def test_summary_counts_from_the_testcase_elements(tmp_path):
    assert ev.summary([junit_four(tmp_path)]) == {"files": 1, "cases": 4, "passed": 1, "skipped": 1, "failed": 1, "errors": 1}


def test_summary_rejects_a_wrong_tests_number(tmp_path):
    file = tmp_path / "results.xml"
    file.write_text(JUNIT.replace('tests="2"', 'tests="99"'), encoding="utf-8")
    with pytest.raises(ValueError, match="testsuite"):
        ev.summary([file])


def test_check_file(tmp_path):
    good = tmp_path / "good.xml"
    good.write_text(JUNIT, encoding="utf-8")
    ev.check_file(good)                            # nothing raised
    other = tmp_path / "notes.txt"
    other.write_text("<not xml at all", encoding="utf-8")
    ev.check_file(other)                           # other files pass
    broken = tmp_path / "broken.xml"
    broken.write_text("<testsuite>", encoding="utf-8")
    with pytest.raises(ValueError, match="broken.xml"):
        ev.check_file(broken)
    broken_json = tmp_path / "broken.json"
    broken_json.write_text("{", encoding="utf-8")
    with pytest.raises(ValueError, match="broken.json"):
        ev.check_file(broken_json)
    broken_jsonl = tmp_path / "broken.jsonl"
    broken_jsonl.write_text("{\n", encoding="utf-8")
    with pytest.raises(ValueError, match="broken.jsonl"):
        ev.check_file(broken_jsonl)


def test_clean_command(tmp_path, capsys):
    source, target = tmp_path / "source", tmp_path / "target"
    (source / "sub").mkdir(parents=True)
    (source / "sub" / "file.xml").write_text(JUNIT, encoding="utf-8")
    (source / "someone-report.txt").write_text("ran at /Volumes/someone/project", encoding="utf-8")
    (source / "link.xml").symlink_to(source / "sub" / "file.xml")
    rules = tmp_path / "rules.json"
    rules.write_text(json.dumps([["/Volumes/someone/project", "<WORKSPACE>"], ["someone", "reviewer"]]), encoding="utf-8")
    assert ev.main(["clean", str(rules), str(source), str(target)]) == 0
    cleaned = ET.fromstring((target / "sub" / "file.xml").read_bytes())
    assert "<WORKSPACE>" in next(cleaned.iter("testcase")).get("file")
    assert "ran at <WORKSPACE>" in (target / "reviewer-report.txt").read_text(encoding="utf-8")
    assert not (target / "link.xml").exists()      # links are skipped
    assert ev.main(["clean", str(rules), str(source), str(target)]) == 1     # the target exists now


def test_check_command(tmp_path, capsys):
    folder = tmp_path / "folder"
    folder.mkdir()
    (folder / "good.xml").write_text(JUNIT, encoding="utf-8")
    (folder / "notes.txt").write_text("<broken", encoding="utf-8")
    assert ev.main(["check", str(folder)]) == 0
    (folder / "bad.xml").write_text("<testsuite>", encoding="utf-8")
    assert ev.main(["check", str(folder)]) == 1
    assert "bad.xml" in capsys.readouterr().err


def test_count_command(tmp_path, capsys):
    file = junit_four(tmp_path)
    assert ev.main(["count", str(file)]) == 0
    assert json.loads(capsys.readouterr().out) == {"files": 1, "cases": 4, "passed": 1, "skipped": 1, "failed": 1, "errors": 1}


def test_leftovers(tmp_path):
    file = tmp_path / "cleaned.xml"
    file.write_bytes(ev.clean_xml(JUNIT.encode("utf-8"), RULES))
    assert ev.leftovers(file, [r"/Volumes/someone", r"<WORKSPACE>"]) == [r"<WORKSPACE>"]
    plain = tmp_path / "plain.txt"
    plain.write_text("nothing here", encoding="utf-8")
    assert ev.leftovers(plain, [r"/Volumes/someone"]) == []


def test_a_line_separator_inside_a_string_does_not_end_a_json_line():
    data = '{"path": "a\u2028/Volumes/someone/project"}\n'.encode()
    assert json.loads(ev.clean_jsonl(data, RULES)) == {"path": "a\u2028<WORKSPACE>"}


def test_broken_xml_is_one_sentence_and_no_traceback(tmp_path, capsys):
    (tmp_path / "x.xml").write_text("<a><WORKSPACE></a>")
    assert ev.main(["count", str(tmp_path / "x.xml")]) == 1
    assert capsys.readouterr().err.startswith("evidence: ")
