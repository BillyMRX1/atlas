"""Everyday Windows: names, deep folders, drive letters, files that are open or read-only. Whole Atlas runs in the real sandbox; a small script plays Pi."""
import json
import os
import stat
import sys
import time
from pathlib import Path

import pytest

from atlas_core import api, platforms
from test_runner import code_of, env, make_agent, pin, set_yaml, wait_status  # noqa: F401
from test_windows_worker import box, sleep_js  # noqa: F401

pytestmark = pytest.mark.skipif(sys.platform != "win32" or platforms.sandbox_refusal() is not None, reason="needs Windows with a working sandbox")


def project(box, path: Path):
    path.mkdir(parents=True)
    set_yaml(box.paths.config / "projects.yaml", lambda d: d["projects"].append({"id": "daily", "path": str(path), "access": "write"}))
    return path


def write(box, where, code, **kw):
    return api.run("writer", "CODE:" + code, cwd=str(where), readonly=False, **kw)


def test_real_spaces_and_letters_of_any_alphabet(box):
    p = project(box, box.tmp / "Meine Spiele & Co (neu) ä 日本 🎮")
    (p / "grüße 1.txt").write_text("hallo", encoding="utf-8")
    r = write(box, p, "const fs=require('fs');fs.writeFileSync('日本 é.txt',fs.readFileSync('grüße 1.txt','utf8')+' ✓');fs.writeFileSync(\"it's 100% & done!.txt\",'x')")
    assert r["status"] == "succeeded", r
    assert (p / "日本 é.txt").read_text(encoding="utf-8") == "hallo ✓" and (p / "it's 100% & done!.txt").exists(), r


def test_real_deep_folders(box):
    p = project(box, box.tmp / "deep")
    rel = Path(*["a_rather_long_folder_name"] * 5)
    (p / rel).mkdir(parents=True)
    (p / rel / "old.txt").write_text("old")
    r = write(box, p, f"const fs=require('fs');const d={json.dumps(rel.as_posix())};fs.writeFileSync(d+'/new.txt',fs.readFileSync(d+'/old.txt','utf8')+'+')")
    assert r["status"] == "succeeded" and (p / rel / "new.txt").read_text() == "old+", r


def test_real_a_path_beyond_260_characters_is_handled_or_refused_in_words(box):
    p = project(box, box.tmp / "verydeep")
    far = "\\\\?\\" + str(p / Path(*["a_rather_long_folder_name"] * 11))
    os.makedirs(far)
    with open(far + "\\old.txt", "w") as f:
        f.write("old")
    try:
        r = write(box, p, "require('fs').writeFileSync('near.txt','n')")
    except Exception as e:
        assert code_of(e) and "Traceback" not in str(e), e
        print("refused:", e)
        return
    print("status:", r["status"], r.get("error"))
    with open(far + "\\old.txt") as f:
        assert f.read() == "old"
    assert r["status"] != "succeeded" or (p / "near.txt").exists(), r


def test_real_the_drive_letter_may_be_small(box):
    other = str(box.proj)
    other = (other[0].lower() if other[0].isupper() else other[0].upper()) + other[1:]
    r = api.run("writer", "CODE:require('fs').writeFileSync('a.txt','same')", cwd=other, readonly=False)
    assert r["status"] == "succeeded" and (box.proj / "a.txt").read_text() == "same", r
    r = api.run("reader", "CODE:out.write('x')", cwd=other.upper(), readonly=True)
    assert r["status"] == "succeeded", r


def test_real_a_file_that_another_program_has_open(box):
    """Windows refuses to replace it. The run must say so in words and keep the worker's version."""
    with open(box.proj / "a.txt", "r+"):
        r = box.run("writer", "const fs=require('fs');fs.writeFileSync('a.txt','new');fs.writeFileSync('b.txt','b')")
    print("status:", r["status"], r.get("error_category"), r.get("error"))
    assert (box.proj / "a.txt").read_text() == "a", r
    assert r["status"] == "failed" and "a.txt" in str(r["error"]) and "Traceback" not in str(r["error"]), r
    assert (box.paths.jobs / r["job_id"] / "stage/project/a.txt").read_text() == "new", r


def test_real_a_read_only_file_in_the_project(box):
    f = box.proj / "fixed.txt"
    f.write_text("fixed")
    f.chmod(stat.S_IREAD)
    try:
        r = box.run("writer", "const fs=require('fs');out.write(fs.readFileSync('fixed.txt','utf8'));try{fs.writeFileSync('fixed.txt','no')}catch(e){out.write(e.code)};fs.writeFileSync('b.txt','b')")
        assert r["status"] == "succeeded" and f.read_text() == "fixed" and (box.proj / "b.txt").read_text() == "b", r
        assert not (box.paths.jobs / r["job_id"] / "stage").exists(), "the copy of a read-only file stays behind"
    finally:
        f.chmod(stat.S_IWRITE | stat.S_IREAD)


def test_real_a_read_only_project(box):
    with pytest.raises(Exception) as e:
        api.run("writer", "CODE:out.write('x')", cwd=str(box.ro), readonly=False)
    assert "read" in str(e.value).lower() and "Traceback" not in str(e.value), e.value
    (box.ro / "a.txt").write_text("a")
    r = api.run("reader", "CODE:out.write(require('fs').readFileSync('a.txt','utf8'))", cwd=str(box.ro), readonly=True)
    assert r["status"] == "succeeded" and r["result"]["compact"].startswith("a"), r


def test_real_nothing_stays_in_the_temporary_folder(box):
    import tempfile
    before = set(os.listdir(tempfile.gettempdir()))
    for _ in range(2):
        assert box.run("writer", "require('fs').writeFileSync('b.txt','b'+Date.now())")["status"] == "succeeded"
    assert {n for n in set(os.listdir(tempfile.gettempdir())) - before if n.lower().startswith("atlas")} == set()
    assert not list(box.paths.jobs.glob("j_*/stage"))
    end = time.time() + 30                     # the result comes first, the cleaning after it
    while list(box.paths.jobs.glob("j_*/box")) and time.time() < end:
        time.sleep(0.1)
    assert not list(box.paths.jobs.glob("j_*/box"))


def test_real_start_and_cancel_times(box):
    times = []
    for _ in range(3):
        t = time.time()
        assert box.run("reader", "out.write('x')")["status"] == "succeeded"
        times.append(round(time.time() - t, 2))
    j = box.run("writer", sleep_js(30000), wait=False)
    wait_status(j["job_id"], ("running",), 60)
    time.sleep(1)
    t = time.time()
    api.cancel(j["job_id"])
    wait_status(j["job_id"], ("cancelled",), 30)
    print("TIMES", json.dumps({"three short runs": times, "cancel": round(time.time() - t, 2)}))
    assert time.time() - t < 20
