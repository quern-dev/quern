"""API routes for log streaming, querying, and source management."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sse_starlette.sse import EventSourceResponse

from server import visibility
from server.api.actions import logged_action
from server.models import (
    Completeness,
    LogEntry,
    LogErrorsResponse,
    LogLevel,
    LogQueryParams,
    LogSource,
    LogStreamParams,
    LogSummaryResponse,
    StartOslogRequest,
    UtcDatetime,
)
from server.processing import log_gaps
from server.processing.ingestion_filter import _LEVEL_ORDER, IngestionFilter
from server.processing.summarizer import (
    WINDOW_DURATIONS,
    generate_summary,
)
from server.storage.arrival import (
    ArrivalCursor,
    TimestampCursor,
    make_arrival_cursor,
    parse_any_cursor,
)
from server.storage.fanout import DropNotice, Missed
from server.storage.ring_buffer import RECENT_EVICTIONS, RingBuffer

router = APIRouter(prefix="/api/v1/logs", tags=["logs"])


def _get_buffers(request: Request, source: LogSource | None) -> list[RingBuffer]:
    """Return the buffer(s) to query based on source filter.

    Server logs and crash reports each live in a dedicated buffer, so device
    syslog can evict neither.
    """
    if source == LogSource.SERVER:
        return [request.app.state.server_buffer]
    if source == LogSource.CRASH:
        return [request.app.state.crash_buffer]
    if source is not None:
        return [request.app.state.ring_buffer]
    # No source filter — merge them all
    return [
        request.app.state.ring_buffer,
        request.app.state.server_buffer,
        request.app.state.crash_buffer,
    ]


def _filters(request: Request) -> IngestionFilter | None:
    """The ingestion filter, for the call an eviction note suggests."""
    return getattr(request.app.state, "ingestion_filter", None)


def _completeness(
    buffers: list[RingBuffer],
    since: datetime | None,
    *,
    source: LogSource | None = None,
    min_level: LogLevel | None = None,
    filters: IngestionFilter | None = None,
) -> dict[str, Any]:
    """`truncated` and `complete_after` for an answer drawn from `buffers`.

    Narrowed by the same source and level the query used, so a search for
    errors is not reported incomplete because debug lines were shed -- a flag
    that is always on tells the reader nothing.
    """
    sources = [source] if source is not None else None
    truncated = not all(
        b.is_complete_since(since, sources, min_level) for b in buffers
    )
    stamps = [
        at for b in buffers
        if (at := b.evicted_through(sources, min_level)) is not None
    ]
    return {"truncated": truncated, "complete_after": max(stamps) if stamps else None,
            "eviction_note": (eviction_note(buffers, sources, min_level, filters=filters)
                              if truncated else None)}


#: Below this share, no one source is "the" cause, and naming one would send
#: the reader to filter something that is not why their window is gone.
_CAUSE_SHARE = 0.25


def eviction_note(
    buffers: list[RingBuffer],
    sources: list[LogSource] | None,
    min_level: LogLevel | None,
    *,
    filters: IngestionFilter | None = None,
) -> str:
    """Who the recent evictions came from, and how to keep them out (#797).
    From a real session: backboardd's CoreBrightness lines, several every
    ~100 ms, filled the buffer and evicted its own TouchEvents lines within
    seconds. The answer said `truncated`, rightly, and nothing about why.

    Called only for an answer that is truncated, so it always says something:
    an empty note beside `truncated` reads as "no idea", which is not what
    happened."""
    from collections import Counter

    view = visibility.data_view()
    visible = None if view.everything else (lambda e: visibility.entry_visible(view, e))
    causes: Counter[tuple[str, str, str, str]] = Counter()
    for b in buffers:
        causes.update(b.eviction_causes(sources, min_level, visible))
    total = sum(causes.values())
    if not total:
        # The record holds only the most recent evictions. What this answer
        # lost went earlier -- an error, say, behind thousands of debug lines
        # since -- or belongs to devices the caller may not see.
        return ("Entries this answer covers were evicted, but none of the most recent "
                f"evictions (quern keeps the last {RECENT_EVICTIONS:,}) "
                + ("is one this caller may see" if visible else "matches this query")
                + ", so the cause cannot be named.")
    by_cause: Counter[tuple[str, str]] = Counter()
    for (_, _, process, name), count in causes.items():
        by_cause[(process, name)] += count
    (process, name), count = by_cause.most_common(1)[0]
    share = count / total
    if share < _CAUSE_SHARE:
        # Unnamed: naming the largest would send the reader to filter
        # something that is not why their window is gone (review).
        return (f"No one source caused the eviction: the largest single source accounts for "
                f"{share:.0%} of the last {total:,} entries evicted. Narrow what is captured "
                "(set_log_filter, or a preset such as device-quiet).")
    who = f"{process} ({name})" if process and name else (process or name or "an unnamed source")
    # Where most of the cause's evictions came from: the filter to change is
    # the one those entries met.
    (source, device_id), _ = Counter({
        (src, dev): n for (src, dev, p, nm), n in causes.items() if (p, nm) == (process, name)
    }).most_common(1)[0]
    return (f"Evicted mostly by {who}: {share:.0%} of the last {total:,} entries evicted. "
            + _keep_out(process, name, source, device_id, filters))


def _keep_out(process: str, name: str, source: str, device_id: str,
              filters: IngestionFilter | None) -> str:
    """The set_log_filter call that keeps the cause out, written whole.

    set_log_filter replaces the config at its scope, every field at once, so
    a call naming only the new exclude would drop whatever the capture had --
    a preset applied at start, say -- and one without a scope sets the global
    config, which a source's own config outranks: it would do nothing at all
    (review). So the call carries the scope the entries met and that scope's
    current fields, with the cause added."""
    from server.processing.ingestion_filter import PRESETS, FilterConfig

    try:
        log_source = LogSource(source)
    except ValueError:
        log_source = None
    current = (filters.config_for(source=log_source, device_id=device_id)
               if filters is not None and log_source is not None else FilterConfig())
    device_scoped = filters is not None and filters.has_device_config(device_id)
    fields = current.to_dict()
    key, value = ("exclude_subsystems", name) if name else ("exclude_processes", process)
    fields[key] = sorted({*fields.get(key, []), value})
    scope = ({"device_id": device_id} if device_scoped
             else {"source": source} if log_source is not None else {})
    args = ", ".join(f"{k}: {json.dumps(v)}" for k, v in {**scope, **fields}.items())
    out = f"To keep it out of the buffer: set_log_filter({args})."
    # The preset, when the capture is not already using it, and only for what
    # it really does: an exclude keeps every level out, a quiet rule only the
    # lines below its level. Read from the preset so the two cannot disagree.
    quiet = PRESETS["device-quiet"]
    if current.quiet_subsystems == quiet.quiet_subsystems:
        return out
    if (name and name in quiet.exclude_subsystems) or (
            not name and process in quiet.exclude_processes):
        return (out + " The device-quiet preset keeps it out too, with Apple's other "
                "framework chatter below error.")
    if name and name.startswith(quiet.quiet_subsystems):
        return (out + " The device-quiet preset keeps out its lines below "
                f"{quiet.quiet_level.value}, with Apple's other framework chatter.")
    return out


class LogQueryResponse(Completeness):
    entries: list[LogEntry]
    total: int
    has_more: bool
    #: Why a process-filtered answer is empty (#619); see LogSummaryResponse.note.
    note: str | None = None


class SourcesResponse(BaseModel):
    sources: list[dict[str, Any]]
    #: Per buffer: capacity, size, intake, evictions by source, and the span it
    #: still holds. `entries_captured` on a source is intake; this is what
    #: survived it. A source can report 870,000 captured while its buffer holds
    #: the last 3.5 seconds, and only this says so.
    buffers: dict[str, dict[str, Any]] = {}


def stream_matches(params: LogStreamParams, min_levels: set[LogLevel] | None,
                   entry: LogEntry) -> bool:
    """Whether a streamed entry is one the client asked for. A subsystem
    names the os_log subsystem or the sending library, as filters do."""
    if params.device_id and entry.device_id != params.device_id:
        return False
    if min_levels and entry.level not in min_levels:
        return False
    if params.process and entry.process != params.process:
        return False
    if params.subsystem and params.subsystem not in (entry.subsystem, entry.sender):
        return False
    if params.category and entry.category != params.category:
        return False
    if params.source and entry.source != params.source:
        return False
    if params.match and params.match.lower() not in entry.message.lower():
        return False
    if params.exclude and params.exclude.lower() in entry.message.lower():
        return False
    return True


class FilterRequest(BaseModel):
    source: str | None = None
    device_id: str | None = None
    process: str | None = None
    processes: list[str] | None = None
    subsystems: list[str] | None = None
    exclude_processes: list[str] | None = None
    exclude_subsystems: list[str] | None = None
    exclude_messages: list[str] | None = None
    min_level: str | None = None
    #: Subsystem prefixes kept only at `quiet_below` and above (default
    #: error): their chatter dropped, their problems kept.
    quiet_subsystems: list[str] | None = None
    quiet_below: str | None = None
    preset: str | None = None
    flush: bool = True


# ---------------------------------------------------------------------------
# SSE Streaming
# ---------------------------------------------------------------------------


@router.get("/stream")
async def stream_logs(
    request: Request,
    level: LogLevel | None = None,
    process: str | None = None,
    subsystem: str | None = None,
    category: str | None = None,
    source: LogSource | None = None,
    match: str | None = None,
    exclude: str | None = None,
    device_id: str | None = None,
) -> EventSourceResponse:
    """Stream log entries in real time via Server-Sent Events."""
    buffers = _get_buffers(request, source)
    params = LogStreamParams(
        level=level,
        process=process,
        subsystem=subsystem,
        category=category,
        source=source,
        match=match,
        exclude=exclude,
        device_id=device_id,
    )

    min_levels: set[LogLevel] | None = None
    if params.level is not None:
        min_levels = set(LogLevel.at_least(params.level))

    # Blind (#254): judged per entry against the caller's devices as they are
    # now -- a device reserved mid-stream starts appearing, one released stops.
    caller = visibility.current_caller()
    seen = visibility.Refreshing(caller) if visibility.blind_for(caller) else None

    def matches_filter(entry: LogEntry) -> bool:
        if not stream_matches(params, min_levels, entry):
            return False
        return seen is None or seen.entry(entry)

    async def event_generator():
        # Subscribe to all relevant buffers and merge into one queue
        merged: asyncio.Queue[LogEntry] = asyncio.Queue(maxsize=1000)
        # Subscribed with the client's filter, so entries it did not ask for
        # never take a slot and are never counted as missed.
        subscriptions = [(buf, buf.subscribe(matches_filter)) for buf in buffers]
        merge_missed = Missed()

        async def forward(queue: asyncio.Queue[LogEntry]) -> None:
            while True:
                entry = await queue.get()
                try:
                    merged.put_nowait(entry)
                except asyncio.QueueFull:
                    merge_missed.add(entry)

        def missed() -> list[Missed]:
            return [merge_missed, *(buf.missed(q) for buf, q in subscriptions)]

        notice = DropNotice()
        tasks = [asyncio.create_task(forward(q)) for _, q in subscriptions]
        try:
            while True:
                if await request.is_disconnected():
                    break
                # Said in the stream, as it happens. A client that falls behind
                # loses entries at two points -- the buffer's queue for it and
                # the merge queue here -- and both dropped silently; in practice
                # it was the merge queue, which the forwarder above fills as fast
                # as the buffer does. A gap the client is told about is one it
                # can fill with `query_logs`; one it is not reads as quiet (#255).
                if (due := notice.due(*missed())) is not None:
                    yield {"event": "dropped", "data": json.dumps(due)}
                try:
                    entry = await asyncio.wait_for(merged.get(), timeout=15.0)
                    if matches_filter(entry):
                        yield {
                            "event": "log",
                            "data": entry.model_dump_json(),
                        }
                except TimeoutError:
                    yield {
                        "event": "heartbeat",
                        # Blind: no buffer size, which counts everyone's entries.
                        "data": json.dumps({
                            "time": datetime.now(UTC).isoformat(),
                            **({} if seen is not None else {"buffer_size": buffers[0].size}),
                            "total_dropped": sum(m.count for m in missed()),
                        }),
                    }
        finally:
            for task in tasks:
                task.cancel()
            for buf, queue in subscriptions:
                buf.unsubscribe(queue)

    return EventSourceResponse(event_generator())


# ---------------------------------------------------------------------------
# Historical Query
# ---------------------------------------------------------------------------


@router.get("/query", response_model=LogQueryResponse)
async def query_logs(
    request: Request,
    since: UtcDatetime | None = None,
    until: UtcDatetime | None = None,
    level: LogLevel | None = None,
    process: str | None = None,
    category: str | None = Query(
        default=None,
        description=(
            "What quern was doing, e.g. 'device.action'. Distinct from "
            "`source`, which is who produced the entry -- both a 'proxy' "
            "category and a LogSource.PROXY exist and they mean different "
            "things. See server/logging_ext.CATEGORIES."
        ),
    ),
    source: LogSource | None = None,
    search: str | None = None,
    device_id: str | None = None,
    limit: int = Query(default=100, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
    tail: bool = Query(default=False, description="If true, return the last N matching entries"),
    include_raw: bool = Query(
        default=False,
        description=(
            "Include each entry's `raw`, the original unparsed line. Off by "
            "default: for simulator and oslog entries it is the whole JSON "
            "record, several times `message` (#630)."
        ),
    ),
) -> LogQueryResponse | JSONResponse:
    """Query historical log entries with filters and pagination."""
    params = LogQueryParams(
        since=since,
        until=until,
        level=level,
        process=process,
        category=category,
        source=source,
        search=search,
        device_id=device_id,
        limit=limit,
        offset=offset,
        tail=tail,
    )

    buffers = _get_buffers(request, source)
    view = visibility.data_view()
    if len(buffers) == 1 and view.everything:
        entries, total = await buffers[0].query(params)
    else:
        # Merge results from multiple buffers, sorted by timestamp
        all_entries: list[LogEntry] = []
        for buf in buffers:
            buf_entries = await buf.filter_entries(params)
            all_entries.extend(buf_entries)
        # Blind (#254): only the caller's own devices' entries, filtered before
        # paging so `total` and `has_more` count what it may see.
        all_entries = [e for e in all_entries if visibility.entry_visible(view, e)]
        all_entries.sort(key=lambda e: e.timestamp)
        total = len(all_entries)
        if tail:
            entries = all_entries[-limit:]
        else:
            entries = all_entries[offset : offset + limit]

    entries.reverse()

    completeness = _completeness(buffers, since, source=source, min_level=level,
                                 filters=_filters(request))
    # A tail asks for the newest N, not for a window, so older entries being
    # gone does not make it incomplete. Without this, `tail_logs` on any busy
    # server would say "truncated" on every call, and a flag that is always
    # on is ignored. Two cases, because "newest" means two different things:
    #
    # - From one buffer, a tail is ranked by *arrival*, and a buffer evicts in
    #   arrival order, so a tail that got its N is always whole. Timestamps do
    #   not enter into it -- which matters, because a physical iPhone's lines
    #   arrive out of timestamp order, and comparing timestamps here reported
    #   a full tail as truncated. Measured on an iPhone 12 before this rule.
    # - Merged across buffers, the result is ranked by *timestamp*, so it is
    #   whole only if everything returned is newer than anything evicted.
    through = completeness["complete_after"]
    if tail and completeness["truncated"] and len(entries) == limit and (
        len(buffers) == 1
        or (through is not None and min(e.timestamp for e in entries) > through)
    ):
        completeness["truncated"] = False
        completeness["eviction_note"] = None

    note = None
    if total == 0 and source in (LogSource.SIMULATOR, None):
        note = await _gap_note(request, process, level=level, device_id=device_id, view=view)
    return _entries_answer(LogQueryResponse(
        entries=entries,
        total=total,
        has_more=(offset + limit) < total,
        note=note,
        **completeness,
    ), include_raw)


def _entries_answer(answer: BaseModel, include_raw: bool) -> BaseModel | JSONResponse:
    """`answer` as sent, without each entry's `raw` unless it was asked for.

    Omitted rather than sent empty, so "not asked for" never reads as "the
    line was empty". Serialised the way FastAPI would serialise the model.
    """
    if include_raw:
        return answer
    return JSONResponse(answer.model_dump(
        mode="json", by_alias=True, exclude={"entries": {"__all__": {"raw"}}},
    ))


async def _gap_note(request: Request, process: str | None, *, level: LogLevel | None,
                    device_id: str | None, view: visibility.View) -> str | None:
    """The note for an empty answer filtered to `process` (#619), or None.

    Decided from the app's whole history in the buffer, not from this
    answer: a search or a window that matched nothing says nothing about
    whether the app logs (review). Only for simulators whose logs quern is
    streaming and the caller may see, and narrowed to `device_id` when the
    query named one."""
    if not process:
        return None
    adapters = getattr(request.app.state, "sim_log_adapters", None) or {}
    udids = [u for u in list(adapters)
             if view.allows(u) and (not device_id or u == device_id)]
    running = await log_gaps.running_on_simulators(process, udids)
    if not running:
        return None
    buffer = request.app.state.ring_buffer
    history = await buffer.filter_entries(
        LogQueryParams(process=process, source=LogSource.SIMULATOR))
    ingestion = getattr(request.app.state, "ingestion_filter", None)
    filtered, below, silent = [], [], []
    for udid, started in running.items():
        seen = [e for e in history if e.device_id == udid]
        if seen:
            # It does log, and its lines got past any filter, so neither the
            # filter nor print() is the gap (CodeRabbit). Only the caller's
            # level can be.
            if level is not None and all(
                    _LEVEL_ORDER[e.level] < _LEVEL_ORDER[level] for e in seen):
                below.append(udid)
            continue
        if ingestion is not None and _filter_may_drop(ingestion, process, udid):
            filtered.append(udid)
            continue
        # Nothing at all from it: silence only if the buffer has kept
        # everything since it started, else its lines may have been evicted.
        if not _completeness([buffer], started, source=LogSource.SIMULATOR)["truncated"]:
            silent.append(udid)
    return log_gaps.gap_note(process, filtered=filtered, below=below, silent=silent,
                             level=level.value if level else None)


def _filter_may_drop(ingestion: IngestionFilter, process: str, udid: str) -> bool:
    """Whether the log filter on `udid`'s simulator lines could drop the
    app's. A debug line from it with no subsystem meets every level and
    process rule; and a subsystem rule naming anything outside Apple's
    frameworks may be the app's own. simulator-quiet's com.apple.* rules
    never touch it, so the preset alone is not named."""
    probe = LogEntry(id="gap-probe", timestamp=datetime.now(UTC), device_id=udid,
                     process=process, level=LogLevel.DEBUG, message="",
                     source=LogSource.SIMULATOR)
    if not ingestion.should_admit(probe):
        return True
    config = ingestion.config_for(source=LogSource.SIMULATOR, device_id=udid)
    named = set(config.subsystems) | set(config.exclude_subsystems)
    return any(not name.startswith("com.apple.") for name in named)


# ---------------------------------------------------------------------------
# Summary
# ---------------------------------------------------------------------------


@router.get("/summary", response_model=LogSummaryResponse)
async def get_summary(
    request: Request,
    window: str = Query(default="5m", pattern=r"^(30s|1m|5m|15m|1h)$"),
    process: str | None = None,
    since_cursor: str | None = None,
) -> LogSummaryResponse:
    """Get an LLM-optimized summary of recent log activity.

    The response includes a `cursor` field. Pass it back as `since_cursor`
    on the next call to get only new entries since the last summary.
    """
    # Summary always reads from every buffer (no source filter)
    buffers = _get_buffers(request, None)
    clock = buffers[0].clock
    # Snapshot before reading, and read only up to it. Defensive today: no
    # buffer holds its lock across an await, so an append cannot land between
    # two buffers' reads. If that changes, this is what keeps the delta exact
    # -- an entry arriving mid-read goes to the next delta, not to both.
    upto = clock.now

    all_entries: list[LogEntry] = []
    cursor = parse_any_cursor(since_cursor) if since_cursor else None
    # Unhonourable: not a cursor, a cursor from another run, or one ahead of
    # anything this server has numbered. That last can only be mangled or
    # invented, and read as-is it answered "nothing new" with every flag clean.
    cursor_reset = bool(since_cursor) and (
        cursor is None
        or (isinstance(cursor, ArrivalCursor) and (
            cursor.boot != clock.boot or cursor.seq > upto
        ))
    )
    # What the answer covers, for the completeness check.
    covers_since: datetime | None = None
    arrival_after: int | None = None
    if isinstance(cursor, ArrivalCursor) and not cursor_reset:
        # Everything that *arrived* since the last summary, whatever its
        # timestamp. The timestamp cursor this replaces skipped any entry that
        # arrived late with an earlier stamp -- a device clock ahead of the
        # host, a crash report stamped when the crash happened (#317).
        arrival_after = cursor.seq
        for buf in buffers:
            all_entries.extend(await buf.entries_between(cursor.seq, upto))
    elif isinstance(cursor, TimestampCursor):
        # An old cursor, from a client that has not taken a new one yet. Read
        # the way it always was; the response carries an arrival cursor, so
        # the next call is exact.
        covers_since = cursor.at
        for buf in buffers:
            all_entries.extend(await buf.get_after(cursor.at, upto))
    else:
        duration = WINDOW_DURATIONS[window]
        covers_since = datetime.now(UTC) - duration
        for buf in buffers:
            all_entries.extend(await buf.get_since(covers_since, upto))

    view = visibility.data_view()
    all_entries = [e for e in all_entries if visibility.entry_visible(view, e)]
    all_entries.sort(key=lambda e: e.timestamp)
    summary = generate_summary(all_entries, window=window, process=process)
    if summary.total_count == 0 and not since_cursor:
        # A delta summary that is empty says nothing new arrived, not that the
        # app is silent -- whichever kind of cursor -- so only a whole-window
        # summary gets the note.
        summary.note = await _gap_note(request, process, level=None, device_id=None, view=view)
    summary.cursor = make_arrival_cursor(clock, upto)
    summary.cursor_reset = cursor_reset
    filters = _filters(request)
    completeness = _completeness(buffers, covers_since, filters=filters)
    if arrival_after is not None:
        # Eviction is in arrival order, so this is exact: something that
        # arrived after the cursor is gone iff the latest eviction did.
        completeness["truncated"] = any(b.last_evicted_seq > arrival_after for b in buffers)
        completeness["eviction_note"] = (eviction_note(buffers, None, None, filters=filters)
                                         if completeness["truncated"] else None)
    summary.truncated = completeness["truncated"]
    summary.complete_after = completeness["complete_after"]
    summary.eviction_note = completeness["eviction_note"]
    if summary.truncated:
        # In the prose as well as the field. The prose is what a reader takes
        # in first, and counts presented as whole when they are not are the
        # exact misreading this exists to stop.
        summary.summary = (
            "Entries that arrived since the last summary were evicted before "
            "this summary, so the counts below may be low. "
            if arrival_after is not None else
            "Entries in this window were evicted before this summary, so the "
            "counts below may be low. "
        ) + summary.summary
    return summary


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


@router.get("/errors", response_model=LogErrorsResponse)
async def get_errors(
    request: Request,
    since: UtcDatetime | None = None,
    limit: int = Query(default=50, ge=1, le=1000),
    include_crashes: bool = True,
    include_raw: bool = Query(
        default=False,
        description=(
            "Include each entry's `raw`, the original unparsed line. Off by "
            "default: for simulator and oslog entries it is the whole JSON "
            "record, several times `message` (#630)."
        ),
    ),
) -> LogErrorsResponse | JSONResponse:
    """Get error-level entries and crash reports."""
    # Errors endpoint reads from both buffers (server errors are important!)
    buffers = _get_buffers(request, None)
    error_levels = set(LogLevel.at_least(LogLevel.ERROR))

    candidates: list[LogEntry] = []
    for buf in buffers:
        if since:
            candidates.extend(await buf.get_since(since))
        else:
            candidates.extend(await buf.get_recent(buf.max_size))

    candidates.sort(key=lambda e: e.timestamp)
    view = visibility.data_view()
    all_entries = [e for e in candidates
                   if e.level in error_levels and visibility.entry_visible(view, e)]

    if not include_crashes:
        all_entries = [e for e in all_entries if e.source != LogSource.CRASH]

    total = len(all_entries)
    # The newest, newest first -- as `query_logs` and `tail_logs` return them.
    # This sliced from the front of an oldest-first list, so with more errors
    # than `limit` it kept the stale ones and cut the error that just
    # happened: the one a caller asking "what is going wrong" came for.
    limited = all_entries[-limit:][::-1]

    return _entries_answer(LogErrorsResponse(
        entries=limited,
        total=total,
        # Error-level evictions only: a busy buffer sheds debug lines all the
        # time, and that loses no errors.
        **_completeness(buffers, since, min_level=LogLevel.ERROR, filters=_filters(request)),
    ), include_raw)


# ---------------------------------------------------------------------------
# Source Management
# ---------------------------------------------------------------------------


@router.get("/sources")
async def list_sources(request: Request) -> SourcesResponse:
    """List all active log source adapters and their status."""
    adapters = request.app.state.source_adapters
    view = visibility.data_view()
    sources = [adapter.status().model_dump() for adapter in adapters.values()]
    if not view.everything:
        # Blind (#254): the caller's own devices' sources, and no buffer
        # totals, which count everyone's entries.
        sources = [s for s in sources if view.allows(s.get("device_id"))]
        return SourcesResponse(sources=sources, buffers={})
    return SourcesResponse(
        sources=sources,
        buffers={
            "logs": request.app.state.ring_buffer.stats(),
            "server": request.app.state.server_buffer.stats(),
            "crashes": request.app.state.crash_buffer.stats(),
        },
    )


@router.post("/filter")
async def set_filter(request: Request, filter_req: FilterRequest) -> dict:
    """Configure the ingestion filter to drop noisy entries before the ring buffer.

    Supports presets (e.g. "device-quiet") and per-field overrides.
    Filters can be scoped globally, per-source, or per-device.
    """
    from fastapi import HTTPException

    from server.processing.ingestion_filter import PRESETS, build_config

    ingestion_filter = request.app.state.ingestion_filter
    if ingestion_filter is None:
        raise HTTPException(status_code=503, detail="Server not fully started")

    # Validate preset
    if filter_req.preset and filter_req.preset not in PRESETS:
        raise HTTPException(
            status_code=422,
            detail=f"Unknown preset: {filter_req.preset!r}. Available: {sorted(PRESETS)}",
        )

    # Validate source
    source = None
    if filter_req.source:
        try:
            source = LogSource(filter_req.source)
        except ValueError:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"Unknown source: {filter_req.source!r}. "
                    f"Available: {[s.value for s in LogSource]}"
                ),
            )

    # Validate the levels
    def level(name: str | None) -> LogLevel | None:
        if not name:
            return None
        try:
            return LogLevel(name)
        except ValueError:
            raise HTTPException(
                status_code=422,
                detail=f"Unknown level: {name!r}. Available: {[lv.value for lv in LogLevel]}",
            ) from None
    min_level = level(filter_req.min_level)
    quiet_below = level(filter_req.quiet_below)

    # Build config from preset + overrides
    overrides = {}
    if filter_req.process is not None:
        overrides["process"] = filter_req.process
    if filter_req.processes is not None:
        overrides["processes"] = filter_req.processes
    if filter_req.subsystems is not None:
        overrides["subsystems"] = filter_req.subsystems
    if filter_req.exclude_processes is not None:
        overrides["exclude_processes"] = filter_req.exclude_processes
    if filter_req.exclude_subsystems is not None:
        overrides["exclude_subsystems"] = filter_req.exclude_subsystems
    if filter_req.exclude_messages is not None:
        overrides["exclude_messages"] = filter_req.exclude_messages
    if min_level is not None:
        overrides["min_level"] = min_level
    if filter_req.quiet_subsystems is not None:
        overrides["quiet_subsystems"] = filter_req.quiet_subsystems
    if quiet_below is not None:
        overrides["quiet_below"] = quiet_below

    try:
        config = build_config(preset=filter_req.preset, **overrides)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    ingestion_filter.update_filter(config, source=source, device_id=filter_req.device_id)

    # Purge pre-filter entries from the buffer so tail_logs sees clean results
    purged = 0
    if filter_req.flush:
        buffer: RingBuffer = request.app.state.ring_buffer
        purged = await buffer.purge(lambda e: ingestion_filter.should_admit(e))

    # Restart adapters with subprocess-level filters when a process include is set
    adapter_restarted = False
    restart_errors: list[dict] = []
    if config.process and source in (LogSource.DEVICE, LogSource.SIMULATOR, None):
        from server.api.device import _logging_lock

        registries = []
        if source in (LogSource.DEVICE, None):
            registries.append(request.app.state.device_log_adapters)
        if source in (LogSource.SIMULATOR, None):
            registries.append(request.app.state.sim_log_adapters)
        for registry in registries:
            for udid, adapter in list(registry.items()):
                # A device-scoped filter is that device's alone: restarting
                # every capture narrowed the other devices' to its process
                # too (review).
                if filter_req.device_id and udid != filter_req.device_id:
                    continue
                # Under the same per-device lock as start and stop: unlocked, a
                # stop arriving mid-restart deregistered the adapter this had
                # just restarted, leaving a capture nothing could stop.
                async with _logging_lock(request, udid):
                    if registry.get(udid) is not adapter or not adapter.is_running:
                        continue
                    try:
                        await adapter.reconfigure(process_filter=config.process)
                    except Exception as e:
                        # A start can raise before its own handling (building
                        # the physical-device command, say); that is this
                        # capture's failure, not the whole request's.
                        restart_errors.append({
                            "adapter_id": adapter.adapter_id,
                            "error": adapter._error or f"restart raised {type(e).__name__}: {e}",
                        })
                        continue
                if adapter.is_running:
                    adapter_restarted = True
                else:
                    # The restart failed -- a simulator shut down since, a
                    # filter the tool rejects. Reported, not "applied": the
                    # capture is dead.
                    restart_errors.append({
                        "adapter_id": adapter.adapter_id,
                        "error": adapter._error or "the capture did not restart",
                    })

    return {
        "status": "applied" if not restart_errors else "applied_capture_failed",
        "restart_errors": restart_errors,
        "filter": config.to_dict(),
        "scope": (
            f"device:{filter_req.device_id}" if filter_req.device_id
            else f"source:{source.value}" if source
            else "global"
        ),
        "purged": purged,
        "adapter_restarted": adapter_restarted,
    }


@router.get("/filter")
async def get_filter(request: Request) -> dict:
    """Return the current ingestion filter configuration at all scopes."""
    from fastapi import HTTPException

    ingestion_filter = request.app.state.ingestion_filter
    if ingestion_filter is None:
        raise HTTPException(status_code=503, detail="Server not fully started")

    return ingestion_filter.get_all_configs()


# ---------------------------------------------------------------------------
# Host OSLog streaming (on-demand)
# ---------------------------------------------------------------------------


@router.post("/oslog/start")
@logged_action("start_oslog_streaming", category="logs")
async def start_oslog_streaming(request: Request, body: StartOslogRequest):
    """Start streaming logs from the host Mac's unified logging system.

    Creates an on-demand oslog adapter filtered by subsystem and/or process.
    Logs appear in tail_logs/query_logs with source="oslog".
    """
    from fastapi import HTTPException

    from server.sources.oslog import OslogAdapter

    # Check if already running
    existing = getattr(request.app.state, "oslog_adapter", None)
    if existing is not None and existing.is_running:
        return {
            "status": "already_running",
            "adapter_id": existing.adapter_id,
        }

    dedup = request.app.state.deduplicator

    adapter = OslogAdapter(
        on_entry=dedup.process,
        subsystem_filter=body.subsystem,
        process_filter=body.process,
    )

    await adapter.start()

    if adapter._error:
        raise HTTPException(status_code=500, detail=adapter._error)

    # Register so it appears in list_log_sources
    request.app.state.oslog_adapter = adapter
    request.app.state.source_adapters[adapter.adapter_id] = adapter

    return {
        "status": "started",
        "adapter_id": adapter.adapter_id,
    }


@router.post("/oslog/stop")
@logged_action("stop_oslog_streaming", category="logs")
async def stop_oslog_streaming(request: Request):
    """Stop the on-demand host oslog streaming adapter."""
    from fastapi import HTTPException

    adapter = getattr(request.app.state, "oslog_adapter", None)
    if adapter is None or not adapter.is_running:
        raise HTTPException(status_code=404, detail="No oslog streaming active")

    await adapter.stop()

    # Remove from registries
    request.app.state.source_adapters.pop(adapter.adapter_id, None)
    request.app.state.oslog_adapter = None

    return {"status": "stopped"}
