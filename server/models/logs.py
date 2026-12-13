"""Log entries, log queries and summaries, and the requests that start and stop log capture."""

from __future__ import annotations

import enum
from datetime import datetime
from typing import Any

from pydantic import (
    BaseModel,
    Field,
    SerializerFunctionWrapHandler,
    model_serializer,
)

from server.models.common import Completeness, UtcDatetime


class LogLevel(str, enum.Enum):
    """Log severity levels, ordered from least to most severe."""

    DEBUG = "debug"
    INFO = "info"
    NOTICE = "notice"
    WARNING = "warning"
    ERROR = "error"
    FAULT = "fault"

    @classmethod
    def at_least(cls, minimum: LogLevel) -> list[LogLevel]:
        """Return all levels at or above the given minimum."""
        ordered = list(cls)
        min_idx = ordered.index(minimum)
        return ordered[min_idx:]


class LogSource(str, enum.Enum):
    """Identifies which source adapter produced a log entry."""

    SYSLOG = "syslog"
    OSLOG = "oslog"
    CRASH = "crash"
    BUILD = "build"
    PROXY = "proxy"
    SIMULATOR = "simulator"
    DEVICE = "device"
    LOGCAT = "logcat"
    PLIST_WATCHER = "plist_watcher"
    SERVER = "server"


class LogEntry(BaseModel):
    """A single structured log entry. This is the core data type that flows through
    the entire system — from source adapters through processing to API responses."""

    id: str = Field(description="Unique entry identifier")
    timestamp: datetime
    device_id: str = Field(
        default="",
        description=(
            "Which device this came from, or empty when it came from no "
            "device -- build output, quern's own logging. Never a sentinel "
            "that looks like a device: the previous default of 'default' "
            "passed every truthiness check and failed every equality one, so "
            "app log lines were silently treated as belonging to a device "
            "called 'default' and matched nothing. Every consumer already "
            "reads this as 'unknown, do not filter' when it is empty."
        ),
    )
    process: str = Field(default="", description="Process name (e.g., 'MyApp')")
    subsystem: str = Field(default="", description="OSLog subsystem (e.g., 'com.myapp.networking')")
    sender: str = Field(
        default="",
        description=(
            "The library or executable that logged it (e.g. 'CFNetwork', "
            "'libboringssl.dylib'): filled for physical iOS devices, simulators "
            "and macOS os_log. Not the subsystem -- one library logs under several."
        ),
    )
    category: str = Field(
        default="",
        description=(
            "For device sources, the OSLog category (e.g. 'auth'). For quern's "
            "own entries, what quern was doing -- see server/logging_ext."
        ),
    )
    pid: int | None = Field(default=None, description="Process ID")
    level: LogLevel = LogLevel.INFO
    message: str
    source: LogSource
    raw: str = Field(default="", description="Original unparsed line, preserved for debugging")

    # --- the action log -----------------------------------------------------
    # One entry per completed quern action, so a trace is a query rather than
    # a reading exercise. Empty on every other entry, including quern's own
    # non-action logging. See docs/proposals/logging-spec.md.
    action: str = Field(
        default="",
        description="The operation that completed, e.g. 'tap_element'",
    )
    udid: str = Field(
        default="",
        description=(
            "The *resolved* target device. Deliberately separate from "
            "`device_id`, which is 'server' for every server-side entry and "
            "routes entries to buffers."
        ),
    )
    duration_ms: int | None = Field(
        default=None, description="How long the action took, once it is over",
    )
    started_monotonic: float | None = Field(
        default=None,
        description=(
            "When the action began, on time.monotonic() -- the same base as "
            "mach absolute time, which is what video capture stamps frames "
            "with. Given directly so a caller aligning against a recording "
            "needs no wall-clock conversion and inherits none of its drift. "
            "The end is this plus duration_ms, measured on the same clock."
        ),
    )
    session: str = Field(
        default="",
        description=(
            "Which caller asked for this action: the id its MCP server sent as "
            "X-Quern-Session, one per agent session. Empty for a caller that "
            "sent none (curl, the CLI) and for work nobody asked for. "
            "Attribution, not authority -- see server/session.py and #254."
        ),
    )
    outcome: str = Field(
        default="",
        description=(
            "How the action ended. 'ok' worked; 'failed' means the caller did "
            "not get what they asked for; 'suspect' means quern did it and the "
            "result should not be trusted, such as typing that reported "
            "success into a field still empty; 'cancelled' means the caller "
            "disconnected part-way; 'not_found' and 'ambiguous' are answers "
            "rather than faults; 'started' marks a begin entry, which carries "
            "no duration. The list lives in server/logging_ext.OUTCOMES."
        ),
    )
    repeat_count: int = Field(
        default=1,
        description="Number of occurrences this entry represents. "
        "Values > 1 are emitted by the deduplicator for suppressed repeats.",
    )
    step: dict[str, Any] | None = Field(
        default=None,
        description=(
            "On an action that changed the device, what it did in a form that "
            "can be run again without an agent (#813): the selector asked for "
            "and the element that matched, the point and the screen size, a "
            "typed value by name only. Absent from every other entry. See "
            "server/recording/steps.py."
        ),
    )

    # No return annotation, deliberately: pydantic takes a serializer's return
    # annotation as the serialized schema, and any annotation here (even Any)
    # replaces this model's published OpenAPI schema with that type's.
    @model_serializer(mode="wrap")
    def _omit_no_step(self, handler: SerializerFunctionWrapHandler):
        # Absent rather than null: nearly every entry has none, and a `step:
        # null` on each log line is noise in every answer that lists them.
        data = handler(self)
        if isinstance(data, dict) and data.get("step", ...) is None:
            data.pop("step")
        return data


class LogQueryParams(BaseModel):
    """Parameters for historical log queries."""

    since: UtcDatetime | None = None
    until: UtcDatetime | None = None
    level: LogLevel | None = None
    process: str | None = None
    category: str | None = None
    source: LogSource | None = None
    search: str | None = None
    device_id: str | None = None
    limit: int = Field(default=100, ge=1, le=1000)
    offset: int = Field(default=0, ge=0)
    tail: bool = Field(
        default=False,
        description=(
            "If true, return the last N matching entries "
            "instead of paginating from offset"
        ),
    )


class LogStreamParams(BaseModel):
    """Parameters for SSE log streaming."""

    level: LogLevel | None = None
    process: str | None = None
    subsystem: str | None = None
    category: str | None = None
    source: LogSource | None = None
    match: str | None = None
    exclude: str | None = None
    device_id: str | None = None


class SourceStatus(BaseModel):
    """Status of a log source adapter."""

    id: str
    type: str
    status: str  # "streaming", "watching", "stopped", "error"
    #: Empty, never `"default"`. A sentinel that is not a udid compares
    #: unequal to every real one, so `owns()` reads it as FOREIGN and the
    #: trace silently discards the entry; empty reads as UNKNOWN_WORK, which
    #: is attributed on time with a caveat. Wrong-and-silent vs honest.
    device_id: str = ""
    entries_captured: int = 0
    started_at: datetime | None = None
    error: str | None = None
    #: What changes how this source's entries read, said where a caller looks:
    #: a device capture without os_log subsystems, for one.
    note: str | None = None


class TopIssue(BaseModel):
    """A grouped error pattern with occurrence count."""

    pattern: str
    count: int
    first_seen: datetime
    last_seen: datetime
    resolved: bool = False


class LogSummaryResponse(Completeness):
    """Response from GET /api/v1/logs/summary."""

    cursor_reset: bool = Field(
        default=False,
        description=(
            "True when the `since_cursor` passed in could not be honoured -- "
            "it came from before a server restart, is ahead of anything this "
            "server has numbered, or is not a cursor -- so this summary covers "
            "the requested window instead of the delta. Entries between the "
            "old cursor and that window are not in it."
        ),
    )

    window: str
    generated_at: datetime
    cursor: str
    summary: str
    error_count: int
    warning_count: int
    total_count: int
    top_issues: list[TopIssue]
    note: str | None = Field(
        default=None,
        description=(
            "Why an answer filtered to one process is empty although that "
            "process is running on a simulator whose logs quern is streaming "
            "(#619): a log filter that drops it, a level it logs below, or "
            "print() output, which quern never sees. Absent when quern could "
            "not tell."
        ),
    )


class LogErrorsResponse(Completeness):
    """Response from GET /api/v1/logs/errors."""

    entries: list[LogEntry]
    total: int


class StartSimLogRequest(BaseModel):
    """Request body for POST /api/v1/device/logging/start."""

    udid: str | None = None
    process: str | None = None
    subsystem: str | None = None
    level: str = "debug"
    preset: str | None = None


class StopSimLogRequest(BaseModel):
    """Request body for POST /api/v1/device/logging/stop."""

    udid: str | None = None


class StartDeviceLogRequest(BaseModel):
    """Request body for POST /api/v1/device/logging/device/start."""

    udid: str | None = None
    process: str | None = None
    match: str | None = None
    preset: str | None = None
    #: Ingestion-filter fields applied with the capture (#797), as
    #: set_log_filter's: each matched against the os_log subsystem and the
    #: sending library, and a named list replaces the preset's.
    subsystems: list[str] | None = None
    exclude_subsystems: list[str] | None = None


class StopDeviceLogRequest(BaseModel):
    """Request body for POST /api/v1/device/logging/device/stop."""

    udid: str | None = None


class StartOslogRequest(BaseModel):
    """Request body for POST /api/v1/logs/oslog/start."""

    subsystem: str | None = None
    process: str | None = None
