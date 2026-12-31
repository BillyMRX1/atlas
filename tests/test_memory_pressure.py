"""Memory pressure on every system: without it the scheduler starts no local worker."""
import sys

import pytest

from atlas_core import platforms
from atlas_core.sched import resources

CALM = "some avg10=0.00 avg60=0.12 avg300=0.40 total=123\nfull avg10=0.00 avg60=0.00 avg300=0.00 total=9\n"
GB = 2 ** 30


@pytest.mark.parametrize("some, full, level", [("0.00", "0.00", 1), ("9.99", "0.00", 1), ("10.00", "0.00", 2), ("55.00", "9.99", 2), ("60.00", "10.00", 4), ("99.00", "80.00", 4)])
def test_the_kernels_own_numbers(some, full, level):
    text = f"some avg10={some} avg60=99.00 avg300=99.00 total=1\nfull avg10={full} avg60=99.00 avg300=99.00 total=1\n"
    assert platforms.pressure_level(text, {"total": 16 * GB, "available": 8 * GB}) == level


@pytest.mark.parametrize("available, level", [(8, 1), (1.7, 1), (1.5, 2), (0.9, 2), (0.7, 4), (0, 4)])
def test_a_kernel_without_these_numbers_goes_by_free_memory(available, level):
    for text in (None, "", "rubbish", "some avg10=x\n"):
        assert platforms.pressure_level(text, {"total": 16 * GB, "available": int(available * GB)}) == level


def test_little_memory_counts_even_if_the_kernel_is_calm():
    assert platforms.pressure_level(CALM, {"total": 16 * GB, "available": int(0.5 * GB)}) == 4


@pytest.mark.parametrize("memory", [{"total": None, "available": None}, {"total": 0, "available": 0}, {"total": 16 * GB, "available": None}])
def test_nothing_known_stays_nothing_known(memory):
    """The scheduler then waits: an unknown value is never a good one."""
    assert platforms.pressure_level(None, memory) is None and platforms.pressure_level(CALM, memory) in (None, 1)


@pytest.mark.skipif(sys.platform not in ("linux", "darwin", "win32"), reason="another system")
def test_a_reading_of_this_computer(tmp_path):
    r = resources.read(tmp_path, 0.0)
    assert r.pressure in (1, 2, 4)
    assert "memory pressure could not be read" not in resources.blockers("local_llm", r, resources.settings(None))


def test_the_scheduler_asks_platforms_outside_macos(tmp_path, monkeypatch):
    monkeypatch.setattr(resources, "_run", lambda argv: None)
    monkeypatch.setattr(platforms, "NAME", "linux")
    monkeypatch.setattr(platforms, "memory_pressure", lambda: 2)
    assert resources.read(tmp_path, 0.0).pressure == 2
    monkeypatch.setattr(platforms, "NAME", "macos")
    assert resources.read(tmp_path, 0.0).pressure is None          # there a missing answer stays a missing answer
