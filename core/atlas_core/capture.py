"""Collects a worker's output with bounded memory, without losing its end, and accounts for every byte.

A worker's final answer is the last thing it writes, so a limit must never cut the end. The beginning (HEAD) and the
end (TAIL) are kept; if something between them had to go, the stored log says how much and where.

Pi reports every few characters of a message as an own event and then repeats the finished message in full. Those
progress events are most of its output. They are kept until the finished message has arrived and dropped then; if it
never arrives (crash, timeout), they are stored, because they are the only trace of that message."""
from __future__ import annotations

import threading
from collections import deque

HEAD, TAIL, PENDING, MAX_LINE = 16 << 20, 8 << 20, 16 << 20, 16 << 20
PROGRESS = {"pi": b'{"type":"message_update"'}
STARTS, ENDS = b'{"type":"message_start"', b'{"type":"message_end"'
GAP = '{"type":"atlas_gap","bytes":%d}\n'


class Capture:
    def __init__(self, executor: str | None = None, *, head: int = HEAD, tail: int = TAIL, pending: int = PENDING, max_line: int = MAX_LINE):
        self.progress = PROGRESS.get(executor or "")
        self._head_cap, self._tail_cap, self._pending_cap, self._max_line = head, tail, pending, max_line
        self._head: list[bytes] = []
        self._tail: deque[bytes] = deque()
        self._pending: list[bytes] = []
        self._line = bytearray()
        self._in_long_line = self._closed = False
        self._lock = threading.Lock()
        self._head_size = self._tail_size = self._pending_size = 0
        self.received = self.repeats = self.gap = 0

    def feed(self, chunk: bytes) -> None:
        with self._lock:
            if not self._closed:              # a leftover process may still hold the pipe after the job has ended
                self._feed(chunk)

    def _feed(self, chunk: bytes) -> None:
        self.received += len(chunk)
        if self.progress is None:
            return self._store(chunk)
        start = 0
        while start < len(chunk):
            end = chunk.find(b"\n", start) + 1 or len(chunk)
            piece, start = chunk[start:end], end
            if self._in_long_line:                      # already being stored piece by piece
                self._store(piece)
            else:
                self._line += piece
                if not piece.endswith(b"\n") and len(self._line) <= self._max_line:
                    continue
                self._take(bytes(self._line))
                self._line.clear()
            self._in_long_line = not piece.endswith(b"\n")

    def close(self) -> "Capture":
        """The stream has ended: whatever is unfinished is all there will ever be, so it is stored."""
        with self._lock:
            if self._line:
                self._take(bytes(self._line))
                self._line.clear()
            self._flush()
            self._closed = True
        return self

    def _take(self, line: bytes) -> None:
        if line.startswith(self.progress):
            if self._pending_size + len(line) > self._pending_cap:
                self._flush()
            self._pending.append(line)
            self._pending_size += len(line)
            return
        if line.startswith(ENDS) and line.endswith(b"\n"):      # the finished message holds everything the pieces did
            self.repeats += self._pending_size
            self._pending, self._pending_size = [], 0
        elif line.startswith(STARTS):
            self._flush()
        self._store(line)

    def _flush(self) -> None:
        for line in self._pending:
            self._store(line)
        self._pending, self._pending_size = [], 0

    def _store(self, data: bytes) -> None:
        if not self._tail and self._head_size + len(data) <= self._head_cap:
            self._head.append(data)
            self._head_size += len(data)
            return
        self._tail.append(data)
        self._tail_size += len(data)
        while self._tail_size > self._tail_cap and len(self._tail) > 1:
            self.gap += len(old := self._tail.popleft())
            self._tail_size -= len(old)
        if self._tail_size > self._tail_cap:                    # one piece larger than everything we keep
            cut = self._tail_size - self._tail_cap
            self._tail[0] = self._tail[0][cut:]
            self._tail_size -= cut
            self.gap += cut

    def parts(self) -> tuple[str, str]:
        """(beginning, end) as text. The end is empty unless something between them is missing."""
        head, tail = b"".join(self._head), b"".join(self._tail)
        if not self.gap:
            return (head + tail).decode("utf-8", "replace"), ""
        first = tail.find(b"\n") + 1                            # the end starts at a whole line when there is one
        if 0 < first < len(tail):
            self.gap, tail = self.gap + first, tail[first:]
            self._tail, self._tail_size = deque([tail]), len(tail)
        if head and not head.endswith(b"\n"):
            head += b"\n"
        return head.decode("utf-8", "replace"), tail.decode("utf-8", "replace")

    def log(self) -> str:
        head, tail = self.parts()
        return head + (GAP % self.gap) + tail if self.gap else head

    def report(self) -> dict:
        """received = stored + repeats + gap, always."""
        return {"received_bytes": self.received, "stored_bytes": self._head_size + self._tail_size, "repeated_progress_bytes": self.repeats, "missing_bytes": self.gap}
