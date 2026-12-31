"""dev/sandbox_gate.py says whether the required sandbox tests really passed."""
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("sandbox_gate", REPO / "dev" / "sandbox_gate.py")
gate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gate)

LIST = [
    "[linux]\n"
    "required = [\"tests/test_cage.py::test_real_files\"]\n"
    "may_skip = {\"tests/test_cage.py::test_elsewhere_it_refuses\" = \"it shows the refusal on other systems\"}\n",
]


def case(name, *rest, classname="tests.test_cage"):
    for x in rest:
        if not x.startswith("<"):
            classname = x
    inner = "".join(x for x in rest if x.startswith("<"))
    return f'<testcase classname="{classname}" name="{name}" time="0.1">{inner}</testcase>'


def xml(*cases, root="testsuites"):
    return f'<{root}>{"".join(cases)}</{root}>'


def write(tmp_path, body=xml(case("test_real_files")), list_text=LIST[0]):
    results, listing = tmp_path / "results.xml", tmp_path / "sandbox-tests.toml"
    results.write_text(body, encoding="utf-8")
    listing.write_text(list_text, encoding="utf-8")
    return results, listing


def run(tmp_path, capsys, *rest, body=xml(case("test_real_files"))):
    results, listing = write(tmp_path, body)
    code = gate.main([str(results), "linux", "--list", str(listing), *rest])
    return code, capsys.readouterr().out


CASES = {
    "passed": case("test_real_files"),
    "failed": case("test_real_files", '<failure message="boom"/>'),
    "blocked": case("test_real_files", '<skipped message="blocked: no cage here"/>'),
    "unsupported": case("test_real_files", '<skipped message="unsupported: needs a sandbox"/>'),
    "skipped": case("test_real_files", '<skipped message="not running in CI"/>'),
}


def test_each_state_is_read_from_the_xml(tmp_path, capsys):
    for state, case_xml in CASES.items():
        results, listing = write(tmp_path, xml(case_xml))
        assert gate.states(ElementTree_parse(results)) == {"tests/test_cage.py::test_real_files": state}, state


def ElementTree_parse(path):
    from xml.etree import ElementTree
    return ElementTree.parse(path).getroot()


def test_a_failure_and_a_skip_together_are_failed():
    from xml.etree import ElementTree
    root = ElementTree.fromstring(xml(case("test_real_files", '<failure/>', '<skipped message="blocked: x"/>')))
    assert gate.states(root) == {"tests/test_cage.py::test_real_files": "failed"}


def test_only_the_beginning_of_the_message_gives_the_state():
    from xml.etree import ElementTree
    root = ElementTree.fromstring(xml(case("test_real_files", '<skipped message="this was blocked: x"/>')))
    assert gate.states(root) == {"tests/test_cage.py::test_real_files": "skipped"}


def test_the_worst_state_of_one_identity_counts():
    from xml.etree import ElementTree
    root = ElementTree.fromstring(xml(case("test_real_files[a.b-c/d]", '<skipped message="no"/>'),
                                      case("test_real_files[e/f]")))
    assert gate.states(root) == {"tests/test_cage.py::test_real_files": "skipped"}


def test_an_unimportable_module_is_failed_with_just_its_name():
    from xml.etree import ElementTree
    root = ElementTree.fromstring(xml(case("tests.test_cage", classname="", *['<error message="x"/>'])))
    assert gate.states(root) == {"tests.test_cage": "failed"}


def test_an_empty_xml_leaves_every_required_test_missing(tmp_path, capsys):
    code, out = run(tmp_path, capsys, "--json", str(tmp_path / "o.json"), body=xml())
    assert code == 1
    assert out == "passed       0\nskipped      0\nunsupported  0\nblocked      0\nfailed       0\nmissing      1\n" \
                  "  missing: tests/test_cage.py::test_real_files\nsandbox: NOT shown\n"
    assert json.loads((tmp_path / "o.json").read_text(encoding="utf-8")) == {
        "system": "linux", "states": {}, "problems": ["missing: tests/test_cage.py::test_real_files"], "shown": False}


def test_one_skipped_parameter_set_makes_a_required_test_skipped(tmp_path, capsys):
    code, out = run(tmp_path, capsys, xml_case := None) if False else (None, None)
    results, listing = write(tmp_path, xml(case("test_real_files[a]"), case("test_real_files[b]", "<skipped/>")))
    code = gate.main([str(results), "linux", "--list", str(listing)])
    out = capsys.readouterr().out
    assert code == 1
    assert "skipped      1\n" in out and "missing      0\n" in out
    assert "  skipped: tests/test_cage.py::test_real_files\n" in out
    assert out.splitlines()[-1] == "sandbox: NOT shown"


def test_an_import_error_case_exits_1(tmp_path, capsys):
    results, listing = write(tmp_path, xml(case("tests.test_cage", '<error message="x"/>', classname="")))
    code = gate.main([str(results), "linux", "--list", str(listing)])
    assert code == 1


def test_all_required_tests_pass(tmp_path, capsys):
    code, out = run(tmp_path, capsys)
    assert code == 0
    assert out == "passed       1\nskipped      0\nunsupported  0\nblocked      0\nfailed       0\nmissing      0\n" \
                  "sandbox: shown by 1 required tests\n"


def test_a_may_skip_test_is_allowed_to_be_skipped(tmp_path, capsys):
    results, listing = write(tmp_path, xml(case("test_real_files"), case("test_elsewhere_it_refuses", '<skipped message="no"/>')))
    assert gate.main([str(results), "linux", "--list", str(listing)]) == 0
    assert "sandbox: shown by 1 required tests" in capsys.readouterr().out.splitlines()[-1]


@pytest.mark.parametrize("wanted, found, expects", [
    ({}, {}, ["the list names no required test"]),
    ({"required": []}, {}, ["the list names no required test"]),
    ({"required": ["tests/a.py::test_b"]}, {}, ["missing: tests/a.py::test_b"]),
    ({"required": ["tests/a.py::test_b"]}, {"tests/a.py::test_b": "passed"}, []),
    ({"required": ["tests/a.py::test_b"]}, {"tests/a.py::test_b": "failed"}, ["failed: tests/a.py::test_b"]),
    ({"required": ["tests/a.py::test_b"]}, {"tests/a.py::test_b": "blocked"}, ["blocked: tests/a.py::test_b"]),
    ({"required": ["tests/a.py::test_b"]}, {"tests/a.py::test_b": "unsupported"}, ["unsupported: tests/a.py::test_b"]),
    ({"required": ["tests/a.py::test_b"]}, {"tests/a.py::test_b": "skipped"}, ["skipped: tests/a.py::test_b"]),
    ({"required": []}, {"tests/a.py::test_b": "failed"}, ["failed: tests/a.py::test_b"]),
    ({"required": []}, {"tests/a.py::test_b": "blocked"}, ["blocked, and not on the list: tests/a.py::test_b"]),
    ({"required": []}, {"tests/a.py::test_b": "unsupported"}, ["unsupported, and not on the list: tests/a.py::test_b"]),
    ({"required": []}, {"tests/a.py::test_b": "skipped"}, ["skipped, and not on the list: tests/a.py::test_b"]),
    ({"required": []}, {"tests/a.py::test_b": "skipped"}, ["skipped, and not on the list: tests/a.py::test_b"]),
    ({"required": ["tests/a.py::test_b"], "may_skip": {"tests/a.py::test_b": "x"}},
     {"tests/a.py::test_b": "skipped"}, ["both required and allowed to be skipped: tests/a.py::test_b"]),
])
def test_verdict_names_each_problem_once(wanted, found, expects):
    assert gate.verdict(found, wanted) == expects


def test_problems_are_sorted():
    found = {"tests/b.py::test_z": "failed", "tests/a.py::test_m": "skipped", "tests/a.py::test_a": "blocked"}
    assert gate.verdict(found, {}) == [
        "blocked, and not on the list: tests/a.py::test_a",
        "failed: tests/b.py::test_z",
        "skipped, and not on the list: tests/a.py::test_m"]


def test_the_counts_and_problems_print_in_order(tmp_path, capsys):
    results, listing = write(tmp_path, xml(case("test_real_files"), case("test_elsewhere_it_refuses", '<skipped message="no"/>'),
                                           case("test_other", "tests.test_other", '<failure/>')))
    code = gate.main([str(results), "linux", "--list", str(listing)])
    out = capsys.readouterr().out.splitlines()
    assert code == 1
    assert out[:6] == ["passed       1", "skipped      1", "unsupported  0", "blocked      0", "failed       1", "missing      0"]
    assert out[6:] == ["  failed: tests/test_other.py::test_other", "sandbox: NOT shown"]


def test_no_table_for_the_system_is_exit_2(tmp_path, capsys):
    results, listing = write(tmp_path, list_text="[windows]\nrequired = [\"x\"]\n")
    code = gate.main([str(results), "linux", "--list", str(listing)])
    err = capsys.readouterr()
    assert code == 2
    assert err.out == "" and err.err.startswith("sandbox gate: ") and "shown by" not in err.err


def test_a_broken_xml_is_exit_2(tmp_path, capsys):
    results, listing = write(tmp_path, "<testsuites>")
    code = gate.main([str(results), "linux", "--list", str(listing)])
    err = capsys.readouterr()
    assert code == 2
    assert err.out == "" and err.err.startswith("sandbox gate: ") and "shown by" not in err.err


def test_a_missing_list_is_exit_2(tmp_path, capsys):
    results, _ = write(tmp_path)
    code = gate.main([str(results), "linux", "--list", str(tmp_path / "nowhere.toml")])
    err = capsys.readouterr()
    assert code == 2
    assert err.out == "" and err.err.startswith("sandbox gate: ") and "shown by" not in err.err


def test_json_is_written_with_problems_too(tmp_path, capsys):
    code, _ = run(tmp_path, capsys, "--json", str(tmp_path / "o.json"), body=xml())
    assert code == 1
    data = json.loads((tmp_path / "o.json").read_text(encoding="utf-8"))
    assert list(data) == ["problems", "shown", "states", "system"]
    assert data == {"system": "linux", "states": {},
                    "problems": ["missing: tests/test_cage.py::test_real_files"], "shown": False}


def test_the_program_runs_as_a_real_program(tmp_path):
    results, listing = write(tmp_path)
    done = subprocess.run([sys.executable, str(REPO / "dev" / "sandbox_gate.py"),
                           str(results), "linux", "--list", str(listing)], capture_output=True, text=True)
    assert done.returncode == 0
    assert done.stdout == "passed       1\nskipped      0\nunsupported  0\nblocked      0\nfailed       0\nmissing      0\n" \
                          "sandbox: shown by 1 required tests\n"
    assert done.stderr == ""


def test_the_program_exits_2_as_a_real_program(tmp_path):
    results, listing = write(tmp_path)
    done = subprocess.run([sys.executable, str(REPO / "dev" / "sandbox_gate.py"),
                           str(results), "linux", "--list", str(tmp_path / "nowhere.toml")],
                          capture_output=True, text=True)
    assert done.returncode == 2
    assert done.stdout == "" and done.stderr.startswith("sandbox gate: ") and "shown by" not in done.stderr
