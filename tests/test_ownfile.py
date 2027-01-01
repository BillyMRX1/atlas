"""own_file: a test's file, made with its own name, and removed only while it is still that file."""
import os
import re
import secrets
from pathlib import Path

import pytest

from ownfile import own_file

REPO = Path(__file__).resolve().parents[1]
HISTORY = "atlas-cage-probe.txt"


def strangers(folder):
    """Files a stranger owns in the folder: they must not change, not even their time or their number."""
    a, b = folder / HISTORY, folder / "a-file-of-the-user.txt"
    a.write_text("mine")
    b.write_text("mine")
    return a, b


def kept(pairs):
    for f, st in pairs:
        assert f.read_text() == "mine" and (f.stat().st_mtime_ns, f.stat().st_ino) == (st.st_mtime_ns, st.st_ino), f


def test_a_strangers_file_keeps_its_place(tmp_path):
    others = [(f, f.stat()) for f in strangers(tmp_path)]
    with own_file(tmp_path, "S") as own:
        assert own.name != HISTORY and own.read_text() == "S"
    assert not own.exists()
    kept(others)


def test_a_strangers_file_keeps_its_place_through_an_error(tmp_path):
    others = [(f, f.stat()) for f in strangers(tmp_path)]
    with pytest.raises(ValueError):
        with own_file(tmp_path, "S") as own:
            assert own.name != HISTORY
            raise ValueError("boom")
    assert not own.exists()
    kept(others)


def test_a_file_that_is_gone_hides_no_error(tmp_path):
    with own_file(tmp_path, "S") as own:
        own.unlink()
    with pytest.raises(ValueError, match="boom"):
        with own_file(tmp_path, "S") as own:
            own.unlink()
            raise ValueError("boom")


def test_two_blocks_at_once_have_two_names(tmp_path):
    with own_file(tmp_path, "a") as one, own_file(tmp_path, "b") as two:
        assert one != two and one.name != two.name
        assert (one.read_text(), two.read_text()) == ("a", "b")
    assert not one.exists() and not two.exists()


def test_a_taken_name_raises_and_stays(tmp_path, monkeypatch):
    taken = tmp_path / ("atlas-cage-probe-" + "0" * 32 + ".txt")
    taken.write_text("not mine")
    monkeypatch.setattr(secrets, "token_hex", lambda n: "0" * 32)
    with pytest.raises(FileExistsError):
        with own_file(tmp_path, "S"):
            pass
    assert taken.read_text() == "not mine"


def test_a_file_replaced_with_the_same_bytes_stays_and_is_named(tmp_path):
    with pytest.raises(AssertionError) as e:
        with own_file(tmp_path, "S") as own:
            other = tmp_path / "other"
            other.write_text("S")
            os.replace(other, own)         # the same bytes in another file, which was there at the same time: so it has another number
    assert str(own) in str(e.value)
    assert own.read_text() == "S"


def test_a_symbolic_link_stays_and_is_named(tmp_path):
    probe = tmp_path / "link-probe"
    try:
        probe.symlink_to(tmp_path)
    except OSError:
        pytest.skip("symbolic links cannot be made here")
    probe.unlink()
    target = tmp_path / "target.txt"
    target.write_text("S")
    with pytest.raises(AssertionError) as e:
        with own_file(tmp_path, "S") as own:
            own.unlink()
            own.symlink_to(target)
    assert str(own) in str(e.value) and own.is_symlink()
    own.unlink()


def test_a_file_changed_during_the_block_stays_and_is_named(tmp_path):
    with pytest.raises(AssertionError) as e:
        with own_file(tmp_path, "S") as own:
            own.write_text("T")
    assert str(own) in str(e.value)
    assert own.read_text() == "T"


def test_with_another_error_on_the_way_it_only_warns(tmp_path):
    with pytest.raises(ValueError), pytest.warns(UserWarning):
        with own_file(tmp_path, "S") as own:
            own.write_text("T")
            raise ValueError("boom")
    assert own.read_text() == "T"


def test_no_code_writes_the_historical_fixed_name():
    """The fixed name destroyed a stranger's file; nothing may write, open, touch or delete it again."""
    home_write = re.compile(r"""home\(\)\s*/\s*["'][^"']+["']\s*\)?\.(write|unlink|open|touch|mkdir)""")
    for folder in (REPO / "tests", REPO / "manual", REPO / "dev"):
        for f in sorted(folder.rglob("*.py")):
            if f.name in ("test_ownfile.py", "traces.py", "test_traces.py"):     # the last two plant it as a stranger's file, and only where none is
                continue
            source = f.read_text(encoding="utf-8", errors="replace")
            assert HISTORY not in source, f
            assert not home_write.search(source), f
