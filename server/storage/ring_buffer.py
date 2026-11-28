"""In-memory ring buffer for log entry storage.

Provides fast append and query operations over a fixed-size circular buffer.
When the buffer is full, oldest entries are overwritten -- and counted, so a
reader can tell an empty answer from one whose entries were evicted (#255).

The storage interface is designed to be swappable — a SQLite implementation
can replace this later without changing the API layer.
"""

from __future__ import annotations

import asyncio
from collections import Counter, deque
from collections.abc import Callable, Iterable
from datetime import datetime
from typing import NamedTuple

from server.models import LogEntry, LogLevel, LogQueryParams, LogSource
from server.storage.arrival import ArrivalClock
from server.storage.fanout import Fanout, Missed


def _source_key(source: LogSource | str) -> str:
    """`syslog`, not `LogSource.SYSLOG`.

    `LogSource` is a `(str, Enum)`, and on 3.11+ `str()` of one returns the
    qualified member name rather than its value -- so keying on `str()` would
    report `evicted_by_source` in a spelling no query parameter accepts.
    """
    return source.value if isinstance(source, LogSource) else str(source)



#: How many recent evictions are kept to say who caused them (#797). Enough to
#: name a cause with some confidence, small next to the buffer itself.
RECENT_EVICTIONS = 5000


class Eviction(NamedTuple):
    """What is kept of an evicted entry: enough to name its cause, and to
    judge, as the entry itself would be judged, who may be told of it."""

    source: str
    level: LogLevel
    process: str
    name: str
    device_id: str
    udid: str
    session: str
    timestamp: datetime

class RingBuffer:
    """Thread-safe ring buffer for log entries with query support."""

    def __init__(self, max_size: int = 10_000, clock: ArrivalClock | None = None) -> None:
        self._buffer: deque[LogEntry] = deque(maxlen=max_size)
        # Arrival numbers, one per entry, in step with `_buffer` (#317). The
        # clock is shared by every buffer a summary cursor spans, so one
        # number orders an entry against all of them.
        self.clock = clock or ArrivalClock()
        self._seqs: deque[int] = deque(maxlen=max_size)
        # The arrival number of the most recently evicted entry. Eviction is
        # in arrival order, so "was anything evicted since cursor N" is
        # exactly "is this greater than N".
        self._last_evicted_seq = 0
        self._lock = asyncio.Lock()
        self._fanout: Fanout[LogEntry] = Fanout(maxsize=1000)
        # Eviction bookkeeping. A `deque(maxlen=)` drops the oldest entry
        # without a word, so for as long as this buffer existed a query that
        # found nothing could not say whether nothing happened or everything
        # that happened was gone -- and at the ~2,900 entries/sec an
        # unfiltered simulator produces, 10,000 entries is about 3.5 seconds.
        self._appended = 0
        self._evicted = 0
        self._evicted_by_source: Counter[str] = Counter()
        # The newest *timestamp* among evicted entries, overall and per
        # source. Not the most recent eviction: entries do not arrive in
        # timestamp order -- a crash is stamped with the time it happened,
        # a physical device with its own clock -- so the oldest entry by
        # position is not the oldest by time. The maximum is what makes the
        # guarantee exact: nothing stamped after it was ever evicted.
        #
        # Kept per (source, level) rather than overall, because a busy buffer
        # evicts debug lines constantly: an overall mark would make every
        # `get_errors` call report "may be incomplete" when no error was ever
        # lost, and a signal that is always on carries no information.
        # A dozen sources by six levels bounds this at a few dozen keys.
        self._evicted_through: dict[tuple[str, LogLevel], datetime] = {}
        # Who the most recent evictions were (#797): (source, level, process,
        # name), the name being the sending library where there is one, else
        # the os_log subsystem -- what `exclude_subsystems` matches. Bounded,
        # so a truncated answer can say which one chatty subsystem is pushing
        # everything else out, rather than only that something was.
        self._recent_evictions: deque[Eviction] = deque(maxlen=RECENT_EVICTIONS)
        # Deliberate removals, counted apart from overflow. A purge follows a
        # filter change, and every call that purges reports the count in its
        # response (`set_log_filter`, and the two logging-start calls when a
        # preset is applied) -- that response is the only place a purge can
        # be seen, because it is not eviction and no `truncated` flag will
        # mention it. An entry the caller's own filter excluded is not a lost
        # answer; it is an answer to a different question.
        self._purged = 0

    @property
    def size(self) -> int:
        return len(self._buffer)

    @property
    def max_size(self) -> int:
        return self._buffer.maxlen  # type: ignore[return-value]

    async def append(self, entry: LogEntry) -> None:
        """Add an entry to the buffer and notify all subscribers."""
        async with self._lock:
            seq = self.clock.tick()
            if len(self._buffer) == self._buffer.maxlen:
                # With a capacity of zero (`--buffer-size 0`) the entry being
                # appended is the one that is lost; there is no [0] to read,
                # and indexing it raised into every adapter.
                self._record_eviction(self._buffer[0] if self._buffer else entry)
                self._last_evicted_seq = self._seqs[0] if self._seqs else seq
            self._buffer.append(entry)
            self._seqs.append(seq)
            self._appended += 1

        # Notify SSE subscribers (non-blocking). A slow one loses this entry,
        # and the loss is counted -- see server/storage/fanout.py.
        self._fanout.publish(entry)

    async def purge(self, keep: Callable[[LogEntry], bool]) -> int:
        """Remove entries that don't match the predicate. Returns count removed."""
        async with self._lock:
            before = len(self._buffer)
            kept = [(e, n) for e, n in zip(self._buffer, self._seqs, strict=True) if keep(e)]
            self._buffer = deque((e for e, _ in kept), maxlen=self._buffer.maxlen)
            self._seqs = deque((n for _, n in kept), maxlen=self._seqs.maxlen)
            removed = before - len(self._buffer)
            self._purged += removed
            return removed

    # --- what has been lost --------------------------------------------------

    def _record_eviction(self, entry: LogEntry) -> None:
        """Note an entry about to be overwritten. Must be called under lock."""
        self._evicted += 1
        source = _source_key(entry.source)
        self._evicted_by_source[source] += 1
        self._recent_evictions.append(Eviction(
            source, entry.level, entry.process or "", entry.sender or entry.subsystem or "",
            entry.device_id or "", entry.udid or "", entry.session or "", entry.timestamp))
        key = (source, entry.level)
        previous = self._evicted_through.get(key)
        if previous is None or entry.timestamp > previous:
            self._evicted_through[key] = entry.timestamp

    def eviction_causes(
        self,
        sources: Iterable[LogSource] | None = None,
        min_level: LogLevel | None = None,
        visible: Callable[[Eviction], bool] | None = None,
    ) -> Counter[tuple[str, str, str, str]]:
        """How many of the most recent evictions (up to `RECENT_EVICTIONS`)
        each (source, device, process, library-or-subsystem) caused, narrowed
        by `sources` and `min_level` as `evicted_through` is (#797), and to
        what `visible` lets the caller see: a blind caller is not told another
        device's process names by way of what it evicted (review)."""
        wanted_sources = (
            None if sources is None else {_source_key(s) for s in sources}
        )
        wanted_levels = (
            None if min_level is None else set(LogLevel.at_least(min_level))
        )
        return Counter(
            (e.source, e.device_id, e.process, e.name) for e in self._recent_evictions
            if (wanted_sources is None or e.source in wanted_sources)
            and (wanted_levels is None or e.level in wanted_levels)
            and (visible is None or visible(e))
        )

    def evicted_through(
        self,
        sources: Iterable[LogSource] | None = None,
        min_level: LogLevel | None = None,
    ) -> datetime | None:
        """The newest timestamp of any entry evicted, or None if none were.

        Everything stamped *after* this is still here. `sources` and
        `min_level` narrow which evictions count, the way the same filters
        narrow a query: a search for simulator errors is not made incomplete
        by syslog having shed debug lines.
        """
        wanted_sources = (
            None if sources is None else {_source_key(s) for s in sources}
        )
        wanted_levels = (
            None if min_level is None else set(LogLevel.at_least(min_level))
        )
        stamps = [
            at for (source, level), at in self._evicted_through.items()
            if (wanted_sources is None or source in wanted_sources)
            and (wanted_levels is None or level in wanted_levels)
        ]
        return max(stamps) if stamps else None

    def is_complete_since(
        self,
        since: datetime | None,
        sources: Iterable[LogSource] | None = None,
        min_level: LogLevel | None = None,
    ) -> bool:
        """Does this buffer still hold everything stamped at or after `since`?

        Exact in one direction and conservative in the other. True is a
        guarantee: nothing from the window was evicted. False means something
        stamped inside it was, though not necessarily something the caller's
        other filters would have matched -- so it says "may be missing
        entries", never "is missing these".

        `since=None` asks about all time, which is complete only if nothing
        has ever been evicted.
        """
        through = self.evicted_through(sources, min_level)
        if through is None:
            return True
        return since is not None and since > through

    def stats(self) -> dict:
        """What this buffer holds, what it has taken in, and what it lost."""
        timestamps = [e.timestamp for e in self._buffer]
        through = self.evicted_through()
        return {
            "capacity": self.max_size,
            "size": len(self._buffer),
            "appended": self._appended,
            "evicted": self._evicted,
            "evicted_by_source": dict(self._evicted_by_source),
            "evicted_through": through.isoformat() if through else None,
            "purged": self._purged,
            # By timestamp, not position, for the reason `_evicted_through`
            # gives. This is the span a reader can actually query.
            "oldest": min(timestamps).isoformat() if timestamps else None,
            "newest": max(timestamps).isoformat() if timestamps else None,
        }

    async def query(self, params: LogQueryParams) -> tuple[list[LogEntry], int]:
        """Query the buffer with filters. Returns (entries, total_matching).

        If params.tail is True, returns the LAST N matching entries instead of
        paginating from the start.
        """
        async with self._lock:
            results = self._filter(params)
            total = len(results)
            if params.tail:
                paginated = results[-params.limit:]
            else:
                paginated = results[params.offset : params.offset + params.limit]
            return paginated, total

    async def filter_entries(self, params: LogQueryParams) -> list[LogEntry]:
        """Apply query filters and return ALL matching entries (no pagination).

        Use when merging results across buffers — caller handles pagination.
        """
        async with self._lock:
            return self._filter(params)

    @property
    def last_evicted_seq(self) -> int:
        """Arrival number of the latest evicted entry; 0 if none ever were."""
        return self._last_evicted_seq

    async def entries_between(self, after: int, upto: int) -> list[LogEntry]:
        """Entries that arrived after `after` and no later than `upto`.

        `upto` is a snapshot of the clock taken before reading, so an entry
        arriving while several buffers are read one after another is left for
        the next cursor rather than returned now and again then.
        """
        async with self._lock:
            return [
                e for e, n in zip(self._buffer, self._seqs, strict=True)
                if after < n <= upto
            ]

    async def get_since(self, since: datetime, upto: int | None = None) -> list[LogEntry]:
        """Get all entries at or after a given timestamp.

        `upto` bounds the read by arrival as well, for a summary: its response
        cursor is a snapshot taken before reading, and anything arriving after
        it belongs to the next delta, not to this answer and that one too.
        """
        async with self._lock:
            return [
                e for e, n in zip(self._buffer, self._seqs, strict=True)
                if e.timestamp >= since and (upto is None or n <= upto)
            ]

    async def get_after(self, after: datetime, upto: int | None = None) -> list[LogEntry]:
        """Get all entries strictly after a given timestamp, bounded like get_since."""
        async with self._lock:
            return [
                e for e, n in zip(self._buffer, self._seqs, strict=True)
                if e.timestamp > after and (upto is None or n <= upto)
            ]

    async def get_recent(self, count: int = 100) -> list[LogEntry]:
        """Get the N most recent entries."""
        async with self._lock:
            items = list(self._buffer)
            return items[-count:]

    def subscribe(
        self, accept: Callable[[LogEntry], bool] | None = None,
    ) -> asyncio.Queue[LogEntry]:
        """Create a subscription queue for real-time SSE streaming.

        Returns a queue that will receive new entries as they arrive.
        Caller must call unsubscribe() when done.
        """
        return self._fanout.subscribe(accept)

    def unsubscribe(self, queue: asyncio.Queue[LogEntry]) -> None:
        """Remove a subscription queue."""
        self._fanout.unsubscribe(queue)

    def dropped(self, queue: asyncio.Queue[LogEntry]) -> int:
        """Entries this subscriber missed because its queue was full."""
        return self._fanout.dropped(queue)

    def missed(self, queue: asyncio.Queue[LogEntry]) -> Missed:
        """What this subscriber missed: the count and the span of timestamps."""
        return self._fanout.missed(queue)

    def _filter(self, params: LogQueryParams) -> list[LogEntry]:
        """Apply query filters to the buffer. Must be called under lock."""
        results: list[LogEntry] = []

        min_levels: set[LogLevel] | None = None
        if params.level is not None:
            min_levels = set(LogLevel.at_least(params.level))

        for entry in self._buffer:
            if params.device_id and entry.device_id != params.device_id:
                continue
            if params.since and entry.timestamp < params.since:
                continue
            if params.until and entry.timestamp > params.until:
                continue
            if min_levels and entry.level not in min_levels:
                continue
            if params.process and entry.process != params.process:
                continue
            if params.category and entry.category != params.category:
                continue
            if params.source and entry.source != params.source:
                continue
            if params.search and params.search.lower() not in entry.message.lower():
                continue
            results.append(entry)

        return results

    async def clear(self) -> None:
        """Clear all entries from the buffer."""
        async with self._lock:
            self._buffer.clear()
            self._seqs.clear()
