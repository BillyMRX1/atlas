"""Capture: bounded-memory collection of worker output, byte accounting, pi progress handling."""
import json
import random
import re
import tracemalloc

import pytest

from atlas_core.capture import ENDS, GAP, Capture


def pi(type, **fields):
    """One pi JSON line as bytes, compact separators, "type" first, newline-terminated."""
    return (json.dumps({"type": type, **fields}, separators=(",", ":")) + "\n").encode()


def feed_all(capture, data, size):
    for i in range(0, len(data), size):
        capture.feed(data[i:i + size])


def check(c):
    """The accounting rule: every received byte is stored, repeated or missing."""
    r = c.report()
    assert r["received_bytes"] == r["stored_bytes"] + r["repeated_progress_bytes"] + r["missing_bytes"]


@pytest.mark.parametrize("size", [1, 3, 7, 64, 100000])
@pytest.mark.parametrize("executor", ["mystery", "claude", "codex", "antigravity", "pi"])
def test_small_output_is_byte_exact(executor, size):
    data = b"hello\nworld\nthird line\n"
    c = Capture(executor)
    feed_all(c, data, size)
    c.close()
    assert c.log().encode() == data
    assert c.report()["missing_bytes"] == 0
    check(c)


def test_pi_drops_updates_when_message_ends():
    updates = [pi("message_update", text="u" * 40, i=i) for i in range(1000)]
    data = pi("message_start") + b"".join(updates) + pi("message_end", message={"text": "done"})
    c = Capture("pi")
    feed_all(c, data, 13)
    c.close()
    log = c.log()
    assert '{"type":"message_start"}' in log
    assert '{"type":"message_end"' in log
    assert "message_update" not in log
    assert c.report()["repeated_progress_bytes"] == sum(len(u) for u in updates)
    check(c)


def test_pi_crash_keeps_updates():
    updates = [pi("message_update", text="u", i=i) for i in range(50)]
    c = Capture("pi")
    feed_all(c, pi("message_start") + b"".join(updates), 5)
    c.close()
    lines = c.log().splitlines()
    assert lines[0] == '{"type":"message_start"}'
    assert lines[1:] == [u.decode().rstrip("\n") for u in updates]
    assert c.report()["repeated_progress_bytes"] == 0
    check(c)


def test_pi_new_start_keeps_earlier_updates():
    update = pi("message_update", text="x")
    c = Capture("pi")
    feed_all(c, pi("message_start") + update + pi("message_start"), 3)
    c.close()
    lines = c.log().splitlines()
    assert lines[0] == '{"type":"message_start"}'
    assert update.decode().rstrip("\n") in lines
    assert lines[-1] == '{"type":"message_start"}'
    check(c)


def test_pi_words_inside_other_lines_are_kept():
    line = pi("message_end", message={"text": 'said {"type":"message_update"} loudly'})
    c = Capture("pi")
    feed_all(c, pi("message_start") + line, 7)
    c.close()
    assert line.decode().rstrip("\n") in c.log().splitlines()
    check(c)


def test_last_line_without_newline_is_kept():
    for executor in (None, "pi"):
        c = Capture(executor)
        feed_all(c, b"tail without newline", 4)
        c.close()
        assert c.log() == "tail without newline"
        check(c)


def test_head_tail_gap_keeps_complete_lines():
    data = b"".join(b"line %04d\n" % i for i in range(1, 1001))
    c = Capture(None, head=100, tail=50)
    feed_all(c, data, 10)
    c.close()
    lines = c.log().splitlines()
    assert lines[0] == "line 0001"
    assert lines[-1] == "line 1000"
    gaps = [ln for ln in lines if ln.startswith('{"type":"atlas_gap"')]
    assert len(gaps) == 1
    assert json.loads(gaps[0])["bytes"] > 0
    for ln in lines:
        assert re.fullmatch(r"line \d{4}", ln) or ln == gaps[0]
    check(c)


def test_pi_final_line_is_always_last():
    final = pi("message_end", message={"text": "final answer"})
    c = Capture("pi", head=100, tail=100)
    feed_all(c, pi("tool_execution_end", result="r" * 80), 6)
    feed_all(c, final, 6)
    c.close()
    lines = c.log().splitlines()
    assert lines and lines[-1] == final.decode().rstrip("\n")
    check(c)


def test_single_oversized_line_stays_bounded():
    c = Capture(None, head=100, tail=50)
    c.feed(b"z" * 500)
    c.close()
    assert c.report()["stored_bytes"] <= 100 + 50
    assert c.log().endswith("z" * 50)
    check(c)


def test_pi_pending_limit_flushes_and_keeps_end():
    c = Capture("pi", pending=1000)
    end = pi("message_end", message={"text": "done"})
    feed_all(c, b"".join(pi("message_update", text="u" * 40) for _ in range(80)) + end, 9)
    c.close()
    lines = c.log().splitlines()
    assert lines[-1] == end.decode().rstrip("\n")
    assert any("message_update" in ln for ln in lines)  # flushed ones are kept
    check(c)


def test_pi_line_longer_than_max_line_does_not_break_following():
    end = pi("message_end", message={"text": "ok"})
    c = Capture("pi", max_line=100)
    feed_all(c, pi("message_update", text="L" * 300) + end, 7)
    c.close()
    lines = c.log().splitlines()
    assert lines and lines[-1] == end.decode().rstrip("\n")
    check(c)


def test_bounded_memory_over_200mb():
    line = pi("tool_execution_end", result="y" * 190)
    block = line * (65536 // len(line))
    final = pi("tool_execution_end", result="LAST")
    tracemalloc.start()
    try:
        c = Capture("pi")
        for _ in range(3200):                      # 3200 * 64 kB = 200 MB
            c.feed(block)
        c.feed(final)
        c.close()
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 80 << 20
    assert c.log().splitlines()[-1] == final.decode().rstrip("\n")
    check(c)


def test_invalid_utf8_does_not_raise():
    c = Capture(None)
    feed_all(c, b"ok \xff\xfe bad\nend\n", 3)
    c.close()
    text = c.log()
    assert isinstance(text, str)
    assert text.startswith("ok ")
    assert "end\n" in text
    check(c)


def test_random_streams():
    for seed in range(300):
        rng = random.Random(seed)
        head, tail, pending = (rng.randint(200, 2000) for _ in range(3))
        c = Capture("pi", head=head, tail=tail, pending=pending)
        types = ["message_start", "message_update", "tool_execution_end", "message_end"]
        lines = []
        for _ in range(rng.randint(5, 60)):
            t = rng.choice(types)
            fields = {}
            if t == "message_end":
                fields["message"] = {"text": "r" * rng.randint(0, 300)}
            elif t == "message_update":
                fields["text"] = "u" * rng.randint(0, 200)
            elif t == "tool_execution_end":
                fields["result"] = "t" * rng.randint(0, 400)
            lines.append(pi(t, **fields))
        feed_all(c, b"".join(lines), rng.randint(1, 40))
        c.close()
        check(c)
        last = lines[-1]
        if last.startswith(ENDS) and last.endswith(b"\n") and len(last) <= tail:
            got = c.log().splitlines()
            assert got and got[-1] == last.decode().rstrip("\n")


def test_accounting_with_oversized_events_of_every_kind():
    """Events longer than max_line, in every position and mixed with progress events: no byte is counted twice or lost."""
    for seed in range(400):
        rng = random.Random(1000 + seed)
        c = Capture("pi", head=rng.randint(50, 3000), tail=rng.randint(50, 3000), pending=rng.randint(50, 3000), max_line=rng.randint(30, 400))
        data = b"".join(pi(rng.choice(["message_start", "message_update", "message_end", "tool_execution_end"]), x="z" * rng.choice([0, 5, 100, 399, 400, 401, 2500]))
                        for _ in range(rng.randint(1, 40)))
        data = data[:len(data) - rng.choice([0, 0, 1, 7])]                       # sometimes cut in the middle of the last event
        feed_all(c, data, rng.choice([1, 13, 400, 4096]))
        c.close()
        check(c)
        assert c.report()["received_bytes"] == len(data)
        log = c.log()
        check(c)
        gap = c.report()["missing_bytes"]
        assert len(log.encode()) - (len(GAP % gap) if gap else 0) in (c.report()["stored_bytes"], c.report()["stored_bytes"] + 1)
