"""Core data models for log entries and API schemas."""

from __future__ import annotations

import enum
import re
from datetime import UTC, date, datetime
from typing import Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictFloat,
    StrictInt,
    StrictStr,
    StringConstraints,
    field_validator,
    model_serializer,
    model_validator,
)


def _as_utc(value: datetime | None) -> datetime | None:
    """Read a naive datetime as UTC.

    `?since=2026-09-21T12:00:00` is valid ISO 8601 and FastAPI parses it to a
    *naive* datetime. Everything it is compared against here is UTC-aware, so
    the comparison raises `TypeError: can't compare offset-naive and
    offset-aware datetimes` and a well-formed request comes back as HTTP 500.

    **`replace`, not `astimezone`.** `replace(tzinfo=UTC)` reads the wall
    clock the caller sent as UTC. `astimezone(UTC)` would read it as the
    *server's* local time and convert -- silently shifting the window by the
    machine's offset and returning the wrong rows rather than an error. The
    two are identical when the server runs in UTC, which is what CI does, so
    the wrong one passes every test unless the timezone is pinned to
    something else. See #259, where that cost an hour twice in one sitting.

    Naive is accepted rather than rejected because it is valid ISO 8601 and
    every hand-typed query omits the offset. Refusing it would turn a
    500 into a 422 without helping anyone.
    """
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value


#: A datetime query parameter or field that tolerates a missing offset.
#:
#: Use this for **every** new datetime input. The per-handler
#: `if x.tzinfo is None` is what left six endpoints returning 500 on a
#: well-formed request while three others had been fixed one at a time --
#: the eighth would have been missed too. Annotating the type means a new
#: endpoint inherits the behaviour instead of having to remember it.
UtcDatetime = Annotated[datetime, AfterValidator(_as_utc)]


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

    @model_serializer(mode="wrap")
    def _omit_no_step(self, handler):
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


# ---------------------------------------------------------------------------
# Summary / errors response models (Phase 1b)
# ---------------------------------------------------------------------------


class TopIssue(BaseModel):
    """A grouped error pattern with occurrence count."""

    pattern: str
    count: int
    first_seen: datetime
    last_seen: datetime
    resolved: bool = False


class SimulatorTlsNote(BaseModel):
    """Mixin for flow results that can be filtered to one simulator (#354)."""

    simulator_tls_note: str | None = None
    """Set when the result is filtered to a simulator whose TLS local capture
    passes through undecrypted, because it does not trust the CA. Its HTTPS
    requests are not in this result, and this says why and how to see them.
    Present even when there are no flows -- that is when it matters, since a
    passed-through simulator otherwise reads exactly like an app making no
    requests."""


class Completeness(BaseModel):
    """Whether an answer drawn from a fixed-size store can be trusted whole.

    The log buffers and the flow store evict their oldest entries at
    capacity, so "nothing matched" and "everything that matched is gone" used
    to come back identical: `total: 0` either way. An agent reading the first
    concluded the second -- confidently, and wrongly -- which is the failure
    #255, #313 and #318 describe. These fields separate them, on every log
    and flow answer that can be cut short.
    """

    truncated: bool = Field(
        default=False,
        description=(
            "True when entries stamped inside the requested window were "
            "evicted before this call, so the result -- including any count "
            "-- may be missing some. It says 'may', not 'is': the evicted "
            "entries are not known to match this query's other filters. False "
            "is a guarantee that nothing in the window was lost, with one "
            "exception: for a log tail (the newest N), false means only that "
            "the entries returned really are the newest N. Removals made by a "
            "filter change are not evictions; the call that changed the filter "
            "reports them as `purged`. To get a clean answer, ask about a "
            "window that starts after `complete_after`, or capture less (a "
            "narrower filter at the source) so the store turns over less often. "
            "On a summary delta (`since_cursor`) the window is \"arrived since "
            "the cursor\": true means something that arrived after it was "
            "evicted before this call."
        ),
    )
    complete_after: datetime | None = Field(
        default=None,
        description=(
            "Nothing stamped after this time has been evicted, so a window "
            "starting later is complete. Null only when nothing relevant was "
            "ever evicted."
        ),
    )
    eviction_note: str | None = Field(
        default=None,
        description=(
            "Set when `truncated` is: which process and library (or subsystem) "
            "the recent evictions mostly came from, with its share, and the "
            "set_log_filter call that keeps it out of the buffer (#797)."
        ),
    )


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


# ---------------------------------------------------------------------------
# Crash report models (Phase 1c)
# ---------------------------------------------------------------------------


class CrashFrame(BaseModel):
    """One frame of the crashing thread, as structured as the report allows."""

    image: str = Field(
        default="", description="The binary: 'MyApp.debug.dylib', 'UIKitCore', 'libc.so'",
    )
    offset: int | None = Field(
        default=None,
        description="Offset into the image (iOS imageOffset; Android pc). With the image's "
                    "load address, what a symbolicator needs.",
    )
    symbol: str = Field(default="", description="Function, where the report names it")
    symbol_offset: int | None = Field(default=None, description="Bytes into `symbol`")
    file: str = Field(default="", description="Source file, where the report has it")
    line: int | None = Field(default=None, description="Source line, where the report has it")
    app: bool = Field(default=False, description="In the app's own code, not the OS's")
    build_id: str = Field(
        default="",
        description="Android native: the library's BuildId. With `image`, which of `images` "
                    "this is: two libraries can share a name.",
    )
    #: Java: the exception line this frame's block began with (the thrown
    #: exception, or its `Caused by:`), on the block's first frame. retrace
    #: needs it in front of the frames it rewrites (#326).
    thrown: str = Field(default="", exclude=True)


class ImageSymbols(BaseModel):
    """How one image's frames in a crash were symbolicated (#326)."""

    image: str
    uuid: str = ""
    source: str = Field(
        default="",
        description="'build_record' (a build quern made), 'spotlight' (a dSYM Spotlight "
                    "indexed: DerivedData, Xcode archives), or '' when none was found",
    )
    build_id: str = Field(default="", description="The build record, when it came from one")
    dwarf: str = Field(default="", description="The DWARF file atos read")
    frames_resolved: int = 0
    frames_total: int = 0
    note: str = Field(default="", description="Why it was not symbolicated, or only partly")
    #: atos has answered for it: a later read keeps this entry, not asks again.
    settled: bool = Field(default=False, exclude=True)


class CrashImage(BaseModel):
    """A binary a crash frame points into: what symbolicating it needs."""

    name: str
    uuid: str = ""
    base: int | None = Field(default=None, description="Load address")
    path: str = ""
    arch: str = ""


class CrashReport(BaseModel):
    """A parsed crash report."""

    crash_id: str = Field(description="Unique crash identifier")
    timestamp: datetime
    #: Empty, never `"default"`. A sentinel that is not a udid compares
    #: unequal to every real one, so `owns()` reads it as FOREIGN and the
    #: trace silently discards the entry; empty reads as UNKNOWN_WORK, which
    #: is attributed on time with a caveat. Wrong-and-silent vs honest.
    device_id: str = ""
    process: str = Field(default="", description="Crashed process name")
    pid: int | None = Field(
        default=None, description="Crashed process ID, where the report gives it",
    )
    kind: str = Field(
        default="crash",
        description=(
            "What failed: 'crash' (an iOS crash, or an Android Java crash), "
            "'native_crash' (an Android native crash), or 'anr' (an Android app "
            "that stopped responding -- not a crash strictly, but the app dying "
            "from the user's point of view)."
        ),
    )
    exception_type: str = Field(default="", description="e.g. EXC_BAD_ACCESS")
    exception_codes: str = Field(default="", description="e.g. KERN_INVALID_ADDRESS at 0x0")
    signal: str = Field(default="", description="e.g. SIGSEGV")
    top_frames: list[str] = Field(
        default_factory=list,
        description="Top stack frames from crashing thread",
    )
    file_path: str = Field(default="", description="Path to the raw crash file on disk")
    raw_text: str = Field(
        default="",
        description=(
            "First portion of raw crash content. In get_latest_crash only with include_raw."
        ),
    )
    app_frame: CrashFrame | None = Field(
        default=None,
        description=(
            "Where in the app's own code it happened: the first app frame of the "
            "exception's backtrace or the crashing thread, not counting a crash "
            "reporter's signal handler or the app's entry point. None when the "
            "crash never reached the app's code, or when another process ended the "
            "app (see killed_by)."
        ),
    )
    reason: str = Field(
        default="",
        description=(
            "The report's own words for why: iOS's application-specific information "
            "(an uncaught exception's reason), Android's abort message or root "
            "cause. A Swift fatalError's message is in the app's log, not here."
        ),
    )
    killed_by: str = Field(
        default="",
        description=(
            "The process that sent the signal that ended the app, when it was not "
            "the app itself (a kill from a shell, or devicectl). Its frames then say "
            "where it was waiting, not what went wrong, and app_frame is null. A "
            "watchdog or memory termination is not counted: its frames are where it "
            "hung, and its explanation is in reason. .ips reports only."
        ),
    )
    frames_from: str = Field(
        default="",
        description=(
            "What `frames` is: 'exception' (an uncaught exception's backtrace; a Java "
            "crash's trace and its causes), 'crashing_thread', or 'main_thread' (an ANR)"
        ),
    )
    frames: list[CrashFrame] = Field(
        default_factory=list,
        description="The frames, innermost first. In get_latest_crash only with detail=true.",
    )
    images: list[CrashImage] = Field(
        default_factory=list,
        description=(
            "The binaries those frames point into: UUID (Android: BuildId) and load "
            "address (iOS). In get_latest_crash only with detail=true."
        ),
    )
    bundle_id: str = ""
    app_version: str = ""
    build_version: str = ""
    mac_process: bool = Field(
        default=False,
        description=(
            "A crash of one of this Mac's own processes, not a simulator's or a "
            "device's. Listed only when get_latest_crash is not given a udid."
        ),
    )
    symbols: list[ImageSymbols] = Field(
        default_factory=list,
        description=(
            "Where the app's frames were symbolicated from, per image, or why they "
            "could not be: a device report names the app's code by UUID and offset, "
            "and only the matching build's dSYM turns that into function and line."
        ),
    )
    #: Set once symbolication has run, so a report is not handed to atos again.
    symbolicated: bool = Field(default=False, exclude=True)
    #: Android: every frame the record's trace gave, of which `frames` is the
    #: first MAX_FRAMES (the same objects). Symbolication works over the whole
    #: trace and re-chooses `app_frame` from it, as parsing did (#326).
    trace: list[CrashFrame] = Field(default_factory=list, exclude=True)


class OpenCrashDialog(BaseModel):
    process: str
    kind: Literal["crash", "anr"]


class CrashPullStatus(BaseModel):
    """What happened when `get_latest_crash` was asked to pull from a device.

    Said on the response because a pull that could not be made used to look
    exactly like one that found nothing: the iOS pull returned an empty list
    for a missing tool, a timeout or a phone on Wi-Fi only, and Android had no
    pull at all (#316).
    """

    udid: str
    platform: Literal["ios", "android"] | None = Field(
        default=None, description="Which pull was used; null if none could be chosen.",
    )
    status: Literal["pulled", "skipped", "failed"] = Field(
        description=(
            "'pulled': the device was asked and answered (it may have had "
            "nothing new). 'skipped': it could not be asked, for the stated "
            "reason. 'failed': it was asked and the pull went wrong. Only "
            "'pulled' means the crash list reflects the device."
        ),
    )
    new_reports: int = Field(default=0, description="Reports this pull added.")
    reason: str | None = Field(default=None, description="Why it was skipped or failed.")
    window_days: int | None = Field(
        default=None,
        description="iPhone only: how far back the pull reached, in days.",
    )
    older_on_device: int | None = Field(
        default=None,
        description=(
            "iPhone only: reports on the phone older than the window, not "
            "pulled. Pass a larger `days` to include them, or clear them from "
            "the phone with clear_device_crashes."
        ),
    )
    oldest_on_device: date | None = Field(
        default=None, description="iPhone only: the oldest report date on the phone.",
    )
    note: str | None = Field(
        default=None,
        description="What the pull left behind, when that is worth knowing.",
    )
    open_dialogs: list[OpenCrashDialog] | None = Field(
        default=None,
        description=(
            "Android only: processes showing a crash ('keeps stopping') dialog "
            "right now (kind 'crash'), or that Android is treating as not "
            "responding (kind 'anr') -- from the moment it notices, about 13s "
            "before the ANR dialog and its report appear (measured, API 32), "
            "until the dialog is answered. While a crash dialog is open, Android drops "
            "every further crash of that process -- no report, no log line -- "
            "so 'no new reports' does not mean it stopped crashing; dismiss "
            "the dialog or force-stop the app. [] means none; null means it "
            "was not checked (iOS, or a pull that could not run at all) or could "
            "not be read. A pull that failed on some DropBox tags still checks."
        ),
    )


class ClearCrashesResponse(BaseModel):
    udid: str | None = Field(default=None, description="The device cleared; null for all.")
    files_removed: int = Field(description="Report files deleted from the Mac.")
    reports_removed: int = Field(description="Reports dropped from quern's list.")
    errors: list[str] = Field(
        default_factory=list, description="Files that could not be deleted, and why.",
    )


class ClearDeviceCrashesRequest(BaseModel):
    udid: str = Field(min_length=1, description="The iPhone to clear.")


class ClearDeviceCrashesResponse(BaseModel):
    udid: str
    removed: int = Field(description="Crash reports deleted from the phone.")
    remaining: int = Field(description="Crash reports still on the phone afterwards.")
    failed: list[str] = Field(
        default_factory=list, description="Reports the phone would not delete.",
    )


class CrashLatestResponse(BaseModel):
    """Response from GET /api/v1/crashes/latest."""

    crashes: list[CrashReport]
    total: int
    #: Present when a `udid` was given: whether its crashes were actually
    #: fetched, and if not, why. Null when no pull was asked for.
    pull: CrashPullStatus | None = None


# ---------------------------------------------------------------------------
# Build result models (Phase 1c)
# ---------------------------------------------------------------------------


class BuildDiagnostic(BaseModel):
    """A single build error or warning."""

    file: str = ""
    line: int | None = None
    column: int | None = None
    severity: str = "error"  # "error" or "warning"
    message: str = ""


class TestFailure(BaseModel):
    """A single failing test case."""

    class_name: str = ""
    method: str = ""
    duration: float = 0.0
    message: str = ""


class TestSummary(BaseModel):
    """Summary of test execution."""

    passed: int = 0
    failed: int = 0
    total: int = 0
    duration: float = 0.0
    failures: list[TestFailure] = Field(default_factory=list)


class WarningGroup(BaseModel):
    """Warnings grouped by message pattern."""

    message: str
    count: int
    files: list[str] = Field(default_factory=list)


class BuildBinary(BaseModel):
    """One Mach-O file in a built app, as a crash report would name it."""

    path: str = Field(
        description="Relative to the .app: 'MyApp.debug.dylib', 'Frameworks/X.framework/X'",
    )
    uuids: dict[str, str] = Field(
        default_factory=dict, description="UUID per architecture, as crash reports print it",
    )
    built_here: bool = Field(
        default=False,
        description="Compiled by this build: its debug map names object files on this Mac. "
                    "A vendored framework's names its vendor's build machine.",
    )
    dsym: str = Field(default="", description="The dSYM kept for it (device builds)")
    dwarf: str = Field(
        default="",
        description="The DWARF file inside `dsym` that is this binary's: what `atos -o` takes. "
                    "One dSYM can cover several binaries, and atos given the bundle may read "
                    "the wrong one and resolve nothing.",
    )
    dsym_error: str = Field(default="", description="Why a dSYM could not be made")
    dsym_warnings: list[str] = Field(
        default_factory=list,
        description="dsymutil's warnings: the dSYM was kept but may be incomplete",
    )


class BuildRecord(BaseModel):
    """A build quern made, kept after the next build overwrites DerivedData (#326)."""

    build_id: str
    created_at: datetime
    project_path: str
    scheme: str
    configuration: str
    platform: str = Field(description="'iphoneos' or 'iphonesimulator'")
    app_path: str = Field(description="Where the .app was built; the next build replaces it")
    bundle_id: str = ""
    executable: str = Field(default="", description="CFBundleExecutable")
    version: str = Field(default="", description="CFBundleShortVersionString")
    build_number: str = Field(default="", description="CFBundleVersion")
    binaries: list[BuildBinary] = Field(default_factory=list)
    installed_on: list[str] = Field(default_factory=list)
    dsyms_expired: bool = Field(
        default=False,
        description="Its dSYMs were removed: only the newest device builds of a scheme keep them",
    )
    error: str = Field(default="", description="The record could not be written")
    notes: list[str] = Field(default_factory=list)
    mapping: str = Field(
        default="",
        description="Android: the R8 mapping.txt kept for it, which retraces its Java frames",
    )
    mapping_id: str = Field(
        default="", description="Android: the mapping's pg_map_id, which R8 stamps into the app",
    )
    version_codes: list[str] = Field(
        default_factory=list,
        description="Android: every APK's versionCode; ABI splits give each APK its own",
    )
    minified: bool | None = Field(
        default=None,
        description="Android: whether R8 built the APK (its marker in the dex); null if unknown",
    )

    @field_validator("created_at")
    @classmethod
    def _aware(cls, value: datetime) -> datetime:
        # A record without an offset read as naive, and comparing it with the
        # aware ones raised TypeError in retention -- on every build after.
        return value if value.tzinfo else value.replace(tzinfo=UTC)


class EnvironmentProblem(BaseModel):
    """Something about the machine, not the code, that stops a build (#347).

    Reported rather than fixed: an agent can act on an option itself (pass a
    JDK it was shown, add a Gradle argument) or put the choice to the user --
    installing a JDK or editing their settings is theirs to decide.
    """

    kind: str = Field(description="'jdk', 'toolchain_jdk', 'android_sdk', 'sdk_packages', "
                                  "'ndk', 'gradle_wrapper', 'gradle_distribution' or 'signing'")
    summary: str
    found: list[str] = Field(default_factory=list,
                             description="What was found while looking, e.g. each JDK")
    options: list[str] = Field(default_factory=list,
                               description="Ways to fix it, most direct first")


class BuildResult(BaseModel):
    """Parsed result from an xcodebuild invocation."""

    succeeded: bool = False
    errors: list[BuildDiagnostic] = Field(default_factory=list)
    warnings: list[BuildDiagnostic] = Field(default_factory=list)
    warning_groups: list[WarningGroup] = Field(default_factory=list)
    warning_count: int = 0
    tests: TestSummary | None = None
    raw_line_count: int = 0
    summary: str = ""

    def generate_summary(self) -> str:
        """Generate a concise text summary of the build result."""
        if not self.succeeded:
            parts = [f"Build failed. {len(self.errors)} error(s)."]
            for err in self.errors[:5]:
                loc = err.file
                if err.line:
                    loc += f":{err.line}"
                parts.append(f"  {loc}: {err.message}" if loc else f"  {err.message}")
            if len(self.errors) > 5:
                parts.append(f"  ... and {len(self.errors) - 5} more")
            return "\n".join(parts)

        parts = ["Build succeeded."]
        if self.warning_count == 0:
            parts.append(f"Clean build, {self.raw_line_count} lines parsed.")
        elif self.warning_groups and len(self.warning_groups) < self.warning_count:
            parts.append(
                f"{self.warning_count} warnings "
                f"({len(self.warning_groups)} unique groups), "
                f"{self.raw_line_count} lines parsed."
            )
        else:
            parts.append(f"{self.warning_count} warning(s), {self.raw_line_count} lines parsed.")

        if self.tests:
            t = self.tests
            parts.append(f"Tests: {t.passed} passed, {t.failed} failed ({t.duration:.1f}s).")
            for f in t.failures[:3]:
                parts.append(f"  FAIL: {f.class_name}.{f.method}: {f.message}")
            if len(t.failures) > 3:
                parts.append(f"  ... and {len(t.failures) - 3} more failures")

        return " ".join(parts)


# ---------------------------------------------------------------------------
# Network proxy flow models (Phase 2)
# ---------------------------------------------------------------------------


class FlowRequest(BaseModel):
    """HTTP request captured by the proxy."""

    method: str
    url: str
    host: str
    path: str
    headers: dict[str, str] = Field(default_factory=dict)
    body: str | None = None
    body_size: int = 0
    body_truncated: bool = False
    body_encoding: str = "utf-8"


class FlowResponse(BaseModel):
    """HTTP response captured by the proxy."""

    status_code: int
    reason: str = ""
    headers: dict[str, str] = Field(default_factory=dict)
    body: str | None = None
    body_size: int = 0
    body_truncated: bool = False
    body_encoding: str = "utf-8"


class FlowTiming(BaseModel):
    """Timing breakdown for a captured flow."""

    dns_ms: float | None = None
    connect_ms: float | None = None
    tls_ms: float | None = None
    request_ms: float | None = None
    response_ms: float | None = None
    total_ms: float | None = None


class Redaction(BaseModel):
    """What a flow answer hid, and what it was asked to show (#742)."""

    #: The secret header and query-parameter names redacted in this answer.
    redacted: list[str] | None = None
    #: What `reveal` asked to be shown: names, or ["*"] for everything.
    revealed: list[str] | None = None
    #: Said when anything was redacted -- how to see it -- and when a body that
    #: could hold a secret (not JSON or form) was shown as captured (#749).
    redaction_note: str | None = None


class FlowRecord(Redaction):
    """A complete HTTP flow (request + response) captured by the proxy."""

    id: str = Field(description="Unique flow identifier")
    timestamp: datetime
    #: Empty, never `"default"`. A sentinel that is not a udid compares
    #: unequal to every real one, so `owns()` reads it as FOREIGN and the
    #: trace silently discards the entry; empty reads as UNKNOWN_WORK, which
    #: is attributed on time with a caveat. Wrong-and-silent vs honest.
    device_id: str = ""
    request: FlowRequest
    response: FlowResponse | None = None
    timing: FlowTiming = Field(default_factory=FlowTiming)
    tls: dict[str, str] | None = None
    error: str | None = None
    tags: list[str] = Field(default_factory=list)
    source_process: str | None = Field(
        default=None,
        description="Process that originated the request (e.g. nsurlsessiond)",
    )
    source_pid: int | None = Field(
        default=None,
        description="PID of the originating process",
    )
    simulator_udid: str | None = Field(
        default=None,
        description="Simulator UDID if traffic came from a simulator",
    )
    started_monotonic: float | None = Field(
        default=None,
        description=(
            "When the request started, on the host's monotonic clock (Python's "
            "time.monotonic(), mach absolute time): the clock recorded video "
            "frames are stamped with, so a flow is placed against a frame with "
            "no conversion (#290, #364)."
        ),
    )
    device_serial: str | None = Field(
        default=None,
        description=(
            "Android emulator serial (e.g. emulator-5554), resolved from the "
            "process that opened the connection. Exact, like simulator_udid, "
            "and for the same reason -- an emulator's flows carry the host's "
            "address, so client_ip cannot tell two of them apart (#262)."
        ),
    )
    client_ip: str | None = Field(
        default=None,
        description="Client IP address (for physical device identification)",
    )
    mock_rule_id: str | None = Field(
        default=None,
        description=(
            "Set when a mock rule supplied this response rather than the real "
            "server; names the rule. The flow is also tagged `mocked`, so "
            "stored traffic can tell synthetic responses from real ones."
        ),
    )


class FlowQueryParams(BaseModel):
    """Parameters for querying captured flows."""

    host: str | None = None
    hosts: list[str] | None = None
    exclude_hosts: list[str] | None = None
    path_contains: str | None = None
    method: str | None = None
    status_min: int | None = None
    status_max: int | None = None
    has_error: bool | None = None
    scheme: FlowScheme | None = None
    since: UtcDatetime | None = None
    until: UtcDatetime | None = None
    #: Empty, never `"default"`. A sentinel that is not a udid compares
    #: unequal to every real one, so `owns()` reads it as FOREIGN and the
    #: trace silently discards the entry; empty reads as UNKNOWN_WORK, which
    #: is attributed on time with a caveat. Wrong-and-silent vs honest.
    device_id: str = ""
    simulator_udid: str | None = None
    #: An Android emulator's exact identity. Filtering by `client_ip` cannot
    #: narrow to one emulator -- they all arrive as the host (#262).
    device_serial: str | None = None
    client_ip: str | None = None
    detail: Literal["full", "summary"] = "full"
    limit: int = Field(default=100, ge=1, le=1000)
    offset: int = Field(default=0, ge=0)


class FlowSummaryItem(BaseModel):
    """Lightweight flow representation for detail='summary' responses."""

    id: str
    timestamp: datetime
    method: str
    url: str
    host: str
    path: str
    status_code: int | None = None
    error: str | None = None
    total_ms: float | None = None


class FlowQueryResponse(Completeness, SimulatorTlsNote, Redaction):
    """Response from flow query endpoint."""

    flows: list[FlowRecord] = []
    flow_summaries: list[FlowSummaryItem] | None = None
    total: int
    has_more: bool


class RecordingStartRequest(BaseModel):
    """Start recording one device's actions, flows and logs to disk (#364)."""

    udid: str = Field(min_length=1, description=(
        "The device: a simulator UDID, an Android serial, or a physical device's UDID "
        "(either of its two spellings)."))
    output_dir: str | None = Field(default=None, description=(
        "Absolute directory to write manifest.json and events.jsonl into; created if "
        "missing, refused if it already holds a recording. Default "
        "~/.quern/recordings/<id>."))
    hosts: list[str] | None = Field(default=None, description=(
        "Only flows to these hosts (and their subdomains), or matching a glob over "
        "the whole host such as `*.s3.*.amazonaws.com`."))
    exclude_hosts: list[str] | None = Field(default=None, description=(
        "Drop flows to these hosts (and their subdomains), e.g. analytics, or matching "
        "a glob over the whole host such as `*.s3.*.amazonaws.com`."))
    kinds: list[Literal["actions", "flows", "logs"]] | None = Field(default=None, description=(
        "What to collect: any of actions (quern's own), flows (full detail) and logs "
        "(the app's log lines and crash reports). Default all three."))
    include_unattributed: bool = Field(default=False, description=(
        "Also record flows and log lines quern cannot tie to any device, as the live "
        "trace does. Off by default: on a shared machine that is other processes' "
        "traffic, and it would land in every device's recording."))
    video: bool = Field(default=False, description=(
        "Also record the simulator's screen to <output_dir>/video-<n>.mp4, one movie per "
        "quern run, with a keyframe at each action's start and at requests (see "
        "`keyframes`). Simulators only. Refused, "
        "rather than recorded without video, if video cannot start."))
    viewer: bool = Field(default=False, description=(
        "Also issue a LAN viewer link for this recording (#449): the response's "
        "`viewer_url` plays the simulator live in a browser on another machine. View-only, "
        "for this recording, and expires 10 minutes after it stops. Needs `video` and the "
        "viewer enabled in config.json (`viewer.enabled`); when it is off the recording "
        "still starts, with `viewer_url` null and the reason in `warnings`."))
    allow_passthrough: bool = Field(default=False, description=(
        "Start even if this simulator does not trust quern's CA. Under local capture "
        "its apps work and its HTTPS is not recorded; under the system proxy its HTTPS "
        "requests fail for the whole run. Without it such a start is refused (428) unless "
        "auto_install_cert installs the CA first: recording flows that cannot be "
        "captured is a run that looks fine and holds nothing."))
    keyframes: list[Literal["actions", "requests"]] | None = Field(default=None, description=(
        "With video, what asks for a keyframe, so it is a seek point in the movie: "
        "quern's actions, and each request the device starts, unless a keyframe was asked "
        "for in the last second: a burst adds one, and the requests an action sets off "
        "add none. "
        "Default both; a run quern does not drive, such as an XCUITest suite, has no "
        "actions, and requests are its only seek points. Request keyframes need "
        "`flows` in `kinds`. An empty list asks for none."))
    bodies: Literal["all", "errors", "none"] = Field(default="all", description=(
        "Which flow bodies to keep. Every flow's request and response metadata is kept "
        "either way. `errors` keeps response bodies only for a response that is not 2xx "
        "and a request that never got one -- what a failure needs. A request's own body "
        "is kept on the line written when it starts, before anyone knows whether it "
        "will be answered; `max_body_bytes` bounds it."))
    max_body_bytes: int | None = Field(default=None, ge=0, description=(
        "Keep at most this many bytes of each kept body (for a binary body, this many "
        "base64 characters); `body_size` still says the full size and "
        "`body_truncated` that it was cut."))
    exclude_content_types: list[str] | None = Field(default=None, description=(
        "Drop bodies whose Content-Type starts with any of these, e.g. `image/`, "
        "`text/html`. The flow itself is kept."))
    redact: bool = Field(default=True, description=(
        "Redact secret headers, query-string parameters and JSON or form body fields "
        "in the recorded flows (#742, #749), as every flow answer does: a recording is "
        "often shared, and a redacted one cannot be un-redacted later. `false` records "
        "the real values, and the manifest says so (`filters.redact`)."))
    #: Stripped before its length is checked, as the recorder stores it.
    requested_by: Annotated[
        str, StringConstraints(strip_whitespace=True, max_length=200),
    ] | None = Field(default=None, description=(
        "Who is asking -- a CI job, an agent, a person -- e.g. `ci-ui-tests`. Kept "
        "with the recording, in its summary, manifest and first line, and "
        "`list_recordings` filters by it, so subsystems sharing a server can tell "
        "their runs apart. A label, not ownership: any caller can still stop any "
        "recording."))
    gauges: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_.-]+$", description=(
        "Also sample this app's CPU, memory and threads -- and frames on Android, display "
        "FPS on a physical iPhone -- every `gauge_interval_s`, by bundle id or package "
        "(#245). Written as `gauge` lines; `get_trace` gives each action the peaks of "
        "the samples over it. An app not running is sampled as not running until it "
        "starts. One recording with gauges per device."))
    gauge_interval_s: float = Field(default=1.0, ge=0.5, le=10.0, description=(
        "Seconds per gauge sample. Each sample's CPU is an average over its whole "
        "interval, so a shorter one resolves a short action better and asks more of "
        "the device."))


class PathReplayRequest(BaseModel):
    """Run a #813 path again on a device, with no agent (phase 2)."""

    recording_id: str | None = Field(None, description=(
        "Replay this recording's path, with the values in its params.json"))
    path: dict[str, Any] | None = Field(None, description=(
        "Or a path as get_recording_path returned it, such as one committed "
        "with a test"))
    params: dict[str, str] | None = Field(None, description=(
        "Values by name (TEXT_1, URL_1, ENV_1). With recording_id they replace "
        "the recording's own"))
    params_file: str | None = Field(None, description=(
        "A params.json on the Mac to take values from, with path"))
    udid: str | None = None
    allow_gaps: bool = Field(False, description=(
        "Run a path that is not complete; each gap is reported where the "
        "replay passed it"))
    wait_s: float = Field(10.0, ge=0, le=60, allow_inf_nan=False, description=(
        "How long each step waits for its element to appear before it is "
        "tapped or typed into"))

    @model_validator(mode="after")
    def _one_source(self) -> PathReplayRequest:
        if (self.recording_id is None) == (self.path is None):
            raise ValueError("give recording_id or path, not both or neither")
        if self.params_file is not None and self.path is None:
            raise ValueError("params_file goes with path; a recording's values "
                             "are in its own params.json")
        return self


class PathReplayResult(BaseModel):
    """What a replay did, and where it stopped if it diverged."""

    replay_id: str
    udid: str
    outcome: Literal["passed", "diverged"]
    verdict: Literal["bug", "fixed", "inconclusive"] | None = Field(None, description=(
        "From the path's bug checks: bug when one held, fixed when every one "
        "was read and none held, inconclusive when the replay stopped before "
        "one or one could not tell. Null for a path with no bug check"))
    checks: list[dict[str, Any]] = Field(default_factory=list, description=(
        "One per check read: n, check, condition, means, held (null: could "
        "not tell), says, and what was seen"))
    steps_total: int
    steps_run: int = Field(description="Steps that ran as recorded")
    results: list[dict[str, Any]] = Field(description=(
        "One per step reached: n, kind, status, duration_ms, and a warning "
        "when the step's own answer carried one"))
    gaps_passed: list[dict[str, Any]] = Field(default_factory=list, description=(
        "With allow_gaps: each gap, with the step it came before"))
    divergence: dict[str, Any] | None = Field(None, description=(
        "Where it stopped: the step, why, the screen, the app in front, what "
        "is now at the recorded point, and a screenshot"))
    screenshot_url: str | None = None


class RecordingPathParams(BaseModel):
    """Where a path's kept values are, and which it names -- never what they are."""

    file: str | None = Field(None, description=(
        "The recording's params.json, readable only by its owner; null when "
        "it holds nothing"))
    names: list[str] = Field(default_factory=list, description=(
        "The kept values the steps name, such as TEXT_1, URL_1, ENV_1"))


class RecordingPath(BaseModel):
    """A recording's steps as one path a replay can run (#813).

    A step's fields depend on its `kind`, so steps and gaps are objects;
    `server/recording/path.py` is where their shapes are documented.
    """

    recording_id: str
    format: Literal["quern-path"]
    version: int = Field(description="The version of this shape")
    udid: str | None = Field(None, description="The device the recording followed")
    steps: list[dict[str, Any]] = Field(description=(
        "In the order the actions began: n, at, outcome, kind and the "
        "step's own fields, with kept values by name (text, url, env)"))
    gaps: list[dict[str, Any]] = Field(description=(
        "Actions that changed the device and have no step, and spans the "
        "recording does not cover; each says why"))
    missing_values: list[dict[str, Any]] = Field(description=(
        "Steps whose kept value params.json does not hold: step and kind"))
    params: RecordingPathParams
    complete: bool = Field(description=(
        "True only with no gaps or missing values, on a recording that "
        "stopped cleanly"))
    incomplete_because: list[str] = Field(description="Why complete is false")


class AddCheckRequest(BaseModel):
    """Body for POST /api/v1/recordings/{id}/check (#813, phase 3): a check
    written into the recording now, as a step its path will carry."""

    check: Literal["element", "screen", "app", "flow"] = Field(description=(
        "element: an element's condition; screen: which screen this is, by the "
        "knowledge base; app: whether the app is running; flow: whether a "
        "matching request went out"))
    condition: str = Field(description=(
        "element: exists, not_exists, visible, enabled, disabled, value_equals, "
        "value_contains; screen: is, is_not; app: running, not_running; flow: "
        "seen, not_seen"))
    label: str | None = None
    label_contains: str | None = None
    label_prefix: str | None = None
    identifier: str | None = None
    element_type: str | None = None
    value: str | None = Field(None, description="For value_equals and value_contains")
    screen_name: str | None = Field(None, description="For a screen check")
    app: str | None = Field(None, description=(
        "For a screen check: the knowledge base to identify against"))
    bundle_id: str | None = Field(None, description="For an app check")
    flow: dict[str, Any] | None = Field(None, description=(
        "For a flow check: any of host, path_contains, method, status_min, "
        "status_max, has_error, scheme (http or https). A simulator whose HTTPS "
        "is passed through can show a request's absence only when scheme is http"))
    means: Literal["bug", "reached"] = Field("bug", description=(
        "bug: the condition holding is the bug showing, so a replay says bug "
        "while it holds and fixed once it does not. reached: a checkpoint; a "
        "replay that finds it not holding stops there as diverged"))
    timeout: float = Field(5.0, ge=0, le=60, allow_inf_nan=False, description=(
        "How long the check waits for its condition, now and in a replay"))
    record_anyway: bool = Field(False, description=(
        "Write the check even though it does not read as the bug (or the "
        "checkpoint) now. Without it such a check is refused: a check that "
        "cannot show the bug on the screen it was written for can only ever "
        "say fixed"))


class AddCheckResult(BaseModel):
    """A check written into a recording, and how it read when written."""

    recording_id: str
    step: dict[str, Any] = Field(description="The check step, as the path will carry it")
    reading: dict[str, Any] = Field(description=(
        "How it read now: held (null: could not tell), says, and what was seen"))
    recordings: list[str] = Field(description=(
        "Every recording taking this device's actions now: each carries the check"))


class RecordingKeyframeRequest(BaseModel):
    """Optional body for POST /api/v1/recordings/{id}/keyframe (#415)."""

    label: str | None = Field(default=None, max_length=500, description=(
        "What this moment is, e.g. a test's name and step: written into the "
        "recording's `mark` line."))


class CaptureStartRequest(BaseModel):
    """Request body for POST /api/v1/proxy/capture/start."""

    id: str | None = None
    hosts: list[str] | None = None
    exclude_hosts: list[str] | None = None
    simulator_udid: str | None = None
    #: An Android emulator's exact identity, for the same reason as on
    #: `FlowQueryParams`: every emulator on a host arrives as the host (#262).
    device_serial: str | None = None
    client_ip: str | None = None
    detail: Literal["full", "summary"] = "full"
    #: As on `RecordingStartRequest`: start even if `simulator_udid` does not
    #: trust the CA, accepting that its HTTPS is passed through, not captured --
    #: or, under the system proxy, fails.
    allow_passthrough: bool = False


class CaptureStartResponse(SimulatorTlsNote):
    """Response from POST /api/v1/proxy/capture/start.

    Carries the passed-through note too, and here it is worth the most: an
    agent told at the start that a simulator's HTTPS will not be decrypted can
    install the CA before driving the app, instead of finding the capture empty
    when it stops.
    """

    session_id: str
    start_time: datetime


class CaptureStopRequest(BaseModel):
    """Request body for POST /api/v1/proxy/capture/stop."""

    session_id: str
    #: Secret headers and query parameters are redacted in the flows returned
    #: (#742): names to show, or true for all.
    reveal: bool | list[str] | None = None


class CaptureStopResponse(Completeness, SimulatorTlsNote, Redaction):
    """Response from POST /api/v1/proxy/capture/stop."""

    session_id: str
    duration_seconds: float
    total_flows: int
    flows: list[FlowRecord] = []
    flow_summaries: list[FlowSummaryItem] | None = None
    by_host: list[HostSummary] = []


#: A flow filter's scheme (#850). `http` matters beyond narrowing: a simulator
#: whose HTTPS is passed through still shows its plain-http requests, so an
#: answer filtered to `http` carries no `simulator_tls_note`.
FlowScheme = Literal["http", "https"]


class WaitForFlowRequest(BaseModel):
    """Request body for POST /api/v1/proxy/flows/wait."""

    #: Secret headers and query parameters are redacted in the flow returned
    #: (#742): names to show, or true for all.
    reveal: bool | list[str] | None = None

    host: str | None = None
    path_contains: str | None = None
    method: str | None = None
    status_min: int | None = None
    status_max: int | None = None
    has_error: bool | None = None
    scheme: FlowScheme | None = None
    simulator_udid: str | None = None
    #: An Android emulator's exact identity (#262).
    device_serial: str | None = None
    client_ip: str | None = None
    timeout: float = Field(default=10, ge=0.1, le=60)
    interval: float = Field(default=0.5, ge=0.1, le=5)
    since: UtcDatetime | None = None  # defaults to now - 5s if omitted


class WaitForFlowResponse(Completeness, SimulatorTlsNote, Redaction):
    """Response from POST /api/v1/proxy/flows/wait."""

    matched: bool
    flow: FlowRecord | None = None
    elapsed_seconds: float
    polls: int


# ---------------------------------------------------------------------------
# Proxy status & flow summary models (Phase 2b)
# ---------------------------------------------------------------------------


class InterfaceInfo(BaseModel):
    """One active Mac network interface with its IPv4 address.

    Returned in ``ProxyStatusResponse.local_ips`` to disambiguate which Mac
    IP to advertise when the host has multiple interfaces on different
    subnets (Wi-Fi + Ethernet to different networks). The default-route
    interface — what ``local_ip`` reflects — is correct for outbound
    traffic but not necessarily reachable from a physical device on the
    *other* interface's subnet.
    """

    interface: str  # BSD device name (e.g. "en0", "en10")
    ip: str  # IPv4 address
    subnet: str | None = None  # /24 containing `ip`, e.g. "192.168.31.0/24"
    is_default_route: bool = False  # OS default-route interface (matches `local_ip`)
    ssid: str | None = None  # Wi-Fi SSID when the interface is associated, else None


class LocalCaptureRequest(BaseModel):
    """Body for ``POST /proxy/local-capture``."""

    processes: list[str]
    """Process names to capture. Empty list disables local capture.

    `MobileSafari` and `com.apple.WebKit.Networking` are added automatically
    unless ``only`` is set, because naming just an app captures none of its
    web traffic and none of an OAuth hand-off to Safari.
    """
    only: bool = False
    """Capture exactly ``processes``, without adding the usual minimum.

    For a caller who means a narrow list. Phrased as what they want rather
    than as an opinion about our defaults -- ``only: true`` states an intent,
    where a ``no_defaults`` flag would state a complaint.
    """
    whole_mac: bool = False
    """Allow a list that starts with an exclusion.

    Such a list captures every process on the Mac except those excluded,
    because mitmproxy takes its starting point from the first entry. That is
    refused unless asked for by name: it is far larger than any list of
    includes, and ``["!12345"]`` reads like a narrowing rather than a widening.
    """
    skip_cert_check: bool = Field(default=False, json_schema_extra={"deprecated": True})
    """Deprecated (#414; see `SKIP_CERT_CHECK_DEPRECATION`). Widens decryption
    to simulators the trust check could not vouch for -- never one known not
    to trust the CA, which is always passed through.

    A model rather than a raw dict because this field relaxes a safety gate,
    and ``bool("false")`` is ``True`` -- an untyped body let the string
    ``"false"`` switch the check off, meaning the opposite of what was sent.
    """


class StartProxyRequest(BaseModel):
    """Body for ``POST /proxy/start``.

    A model rather than a raw dict because `system_proxy` begins routing the
    machine's traffic through us and `skip_cert_check` disables a safety gate.
    An untyped body read either with `bool(...)`, and `bool("false")` is True --
    the defect #152 had to fix on the local-capture path for the same reason.
    """

    port: int | None = None
    listen_host: str | None = None
    system_proxy: bool | None = None
    """Configure the macOS system proxy as part of starting.

    Optional rather than defaulted so an explicit ``null`` keeps meaning "not
    requested". The untyped body this replaced read it with
    ``body.get("system_proxy") is not None``, so a client sending null got a
    listener and no system proxy; a plain ``bool`` turns that into a 422.

    Starting the listener alone routes nothing, which is why this endpoint was
    never gated. With this flag it calls the same `detect_and_configure` that
    `configure_system` does, so it is the same routing boundary and takes the
    same cert preflight.
    """
    skip_cert_check: bool = Field(default=False, json_schema_extra={"deprecated": True})
    """Deprecated (#414; see `SKIP_CERT_CHECK_DEPRECATION`). Starts and
    configures the system proxy even when a booted simulator does not trust
    the CA, whose HTTPS then fails."""


class ConfigureSystemProxyRequest(BaseModel):
    """Body for ``POST /proxy/configure-system``."""

    interface: str | None = None
    """Network service to configure. Auto-detected when omitted."""
    skip_cert_check: bool = Field(default=False, json_schema_extra={"deprecated": True})
    """Deprecated (#414; see `SKIP_CERT_CHECK_DEPRECATION`). Configures the
    proxy even when a booted simulator does not trust the mitmproxy CA, whose
    HTTPS then fails; without it the request is refused with 428 and the
    devices are named.

    Typed rather than read off a raw dict: ``bool("false")`` is True, so a
    caller sending the string would have silently skipped the check."""


class TlsRejection(BaseModel):
    """A client refused the certificate we offered it.

    An observation, not a verdict. It records that a handshake was refused, by
    whom and for which host -- not what any device's recorded trust should
    become. `tls_failed_client` fires for *every* client-side rejection, and an
    untrusted CA is only one of the reasons.

    `alert` is kept verbatim rather than interpreted, because the reason
    matters: a certificate-pinned app on a device that trusts the CA perfectly
    well refuses too, and reporting that as "this device does not trust the
    CA" sends someone to reinstall a certificate that was never the problem.
    Pinning is L3 in docs/proposals/cert-trust-model.md and produces the
    identical symptom.

    **The alert does not separate those two on Android, and an earlier version
    of this docstring said it did.** Measured 2026-09-28 across two emulators:
    113 rejections, every one of them `certificate unknown` -- not `unknown
    ca` -- while the CA was simply not installed. Installing it turned those
    same endpoints into captured, decrypted flows, which is what proves they
    were trust failures rather than pinning. Two endpoints kept refusing
    afterwards (`accounts.google.com`, and one of two connections to
    `update.googleapis.com` -- two clients in one emulator, one pinning and
    one not), and they said `certificate unknown` as well.

    So on Android both causes produce the same alert, and the thing that
    separates them is whether the refusal survives the CA being trusted. The
    iOS side is unmeasured; the old claim may well hold there. Do not branch
    on the alert text to decide which cause it was.
    """

    sni: str | None = None
    """The host the client was trying to reach."""
    client_ip: str | None = None
    """The peer address. `127.0.0.1` for a simulator, which shares the host's
    network stack -- so this alone often cannot say which device refused."""
    source_process: str | None = None
    source_pid: int | None = None
    simulator_udid: str | None = None
    #: Android emulator serial. Without it a rejection from an
    #: emulator reads "Client <host ip>", naming the machine
    #: rather than the device, and two emulators fold together.
    device_serial: str | None = None
    """Resolved the way flows are, and the only fields that name a simulator."""
    alert: str | None = None
    """The TLS alert, verbatim and uninterpreted.

    Not a cause. On Android an untrusted CA and a pinned client both say
    `certificate unknown` -- measured -- so this narrows the possibilities
    without deciding between them.
    """
    count: int = 1
    """Handshakes refused for this (host, device) pair."""
    first_at: str | None = None
    last_at: str | None = None


class TraceFlow(BaseModel):
    """A request attributed to an action."""

    id: str
    timestamp: str
    method: str
    url: str
    status: int | None = None
    #: Why there is no `status`: a request still in flight, or one a
    #: recording has a start for and no end (#364).
    error: str | None = None
    #: When it started, on the clock video frames are stamped with (#290).
    started_monotonic: float | None = None
    #: In a trace over a recording with video: `{path, offset_s}` in the
    #: movie of the same quern run, or null.
    video: dict | None = None
    source_process: str | None = None
    #: Set when a mock rule supplied this response rather than the real
    #: server, naming the rule (#374): a trace exported for analysis must
    #: tell synthetic responses from real ones.
    mock_rule_id: str | None = None
    #: How this flow's device was established: "process" (exact, resolved from
    #: the client pid), "client_ip" (a recorded address, still trusted),
    #: "client_ip_expired" (recorded too long ago to vouch for), or
    #: "unidentified" (only time connects it to the action).
    #:
    #: Said positively rather than left to be inferred from a missing
    #: `source_process`, which already means both "not a simulator" and "could
    #: not be resolved". Those deserve different amounts of trust.
    identified_by: str


class TraceLogLine(BaseModel):
    """A log line attributed to an action."""

    timestamp: str
    level: str
    process: str
    message: str
    #: "adapter" when the capturing adapter named the device, "unidentified"
    #: when it did not and only time connects this line to the action.
    identified_by: str


class TracedAction(BaseModel):
    """One action, and what it caused."""

    action: str
    udid: str
    #: The agent session that asked for it (X-Quern-Session), or "" (#254).
    #: Declared here as well as serialised: this is the route's response
    #: model, and FastAPI drops any field it does not name -- which is how the
    #: first version filtered by session correctly and returned none.
    session: str = ""
    outcome: str
    duration_ms: int | None = None
    category: str
    started_at: str
    finished_at: str
    started_monotonic: float | None = None
    detail: str
    #: In a trace over a recording with video: `{path, offset_s}` -- the
    #: movie, and the offset to seek to for this action's start -- or null.
    video: dict | None = None
    #: The app's CPU, memory and frames over this action, from a recording
    #: sampling its device's gauges (#245): see `server/gauges.py`. Null when
    #: nothing samples that device -- `gauges` on the response says what does.
    gauges: dict | None = None
    flows: list[TraceFlow] = []
    logs: list[TraceLogLine] = []
    overlaps: list[str] = []
    caveats: list[str] = []


class ClockAnchor(BaseModel):
    """Wall and monotonic read together, so a recording made alongside this
    trace can be aligned against it."""

    wall: str
    monotonic: float


class TraceResponse(BaseModel):
    """Response from GET /api/v1/trace.

    The four `*_over_limit` / `*_truncated` fields are the point of having a
    model at all: they are how a caller tells an incomplete answer from a
    quiet one, and leaving them to an untyped dict is how one of them would
    quietly stop being returned.
    """

    since: str
    udid: str | None = None
    clock_anchor: ClockAnchor
    actions: list[TracedAction] = []
    #: Null for a trace read from a recording: whether capture was on then is
    #: not something this server can say now.
    proxy_running: bool | None
    log_window_truncated: bool
    logs_over_limit: bool
    actions_over_limit: bool
    action_window_truncated: bool
    flows_over_limit: bool
    flow_window_truncated: bool
    #: Set for a trace read from a recording (#364): where it was read from,
    #: whether it was stopped cleanly, and the spans it says it does not cover.
    recording: dict | None = None
    #: What sampled gauges for the actions above (#245): per device, the app,
    #: the interval and the recording. Empty when nothing did -- the reason
    #: every action's `gauges` is null, said once rather than per action.
    gauges: dict[str, dict] = {}


class SimulatorTls(BaseModel):
    """Whether local capture decrypts a simulator's TLS or passes it through.

    Local capture spans every simulator, and a simulator that does not trust
    the mitmproxy CA would fail every HTTPS request we terminate -- so its TLS
    is passed through untouched instead (#354). Its network works; its HTTPS
    is invisible to quern. That reads exactly like an app making no requests,
    which is why each simulator's state is reported where an agent looks
    rather than only logged.
    """

    udid: str
    name: str | None = None
    tls: Literal["decrypted", "passed_through"]
    reason: str | None = None
    """Why it is passed through, or a caveat on why it is decrypted."""
    fix: str | None = None
    """How to start decrypting it, when there is a way."""
    connections_passed_through: int = 0
    """TLS connections passed through since the proxy started."""
    last_host: str | None = None


class ProxyRestart(BaseModel):
    """What restarting mitmdump did, on a response that caused it (#562).

    Changing local capture restarts the proxy. Mock rules, bypass patterns and
    the intercept come across; open connections cannot, and held flows are
    released unmodified by the old process as it exits.
    """

    connections_reset: bool = True
    held_flows_released: int = 0
    #: What was re-sent to the new process: counts of mock rules and bypass
    #: patterns, the every-device intercept's pattern and how many intercepts.
    #: Sent, not confirmed by the addon.
    #: None when the proxy did not come back up or could not be sent them --
    #: the server keeps them and sends them at the next start, and
    #: `status`/`error` say why.
    restored: dict[str, Any] | None = None
    #: The new process said it was serving and echoed every re-sent rule
    #: before the response. False when that did not happen within 5 s:
    #: traffic may not be captured or mocked yet.
    confirmed: bool = False


class SessionCaptureRequest(BaseModel):
    """Body for ``POST /proxy/session-capture`` (#558)."""

    simulator_udid: str
    """The simulator the capture is for. The caller must hold it."""
    processes: list[str]
    """Process names to capture, as for local capture. A client may not use
    exclusions (``!name``) or PIDs."""
    only: bool = False
    """Capture exactly ``processes``, without the web-view minimum."""
    allow_passthrough: bool = False
    """Capture a simulator that does not trust the CA, its HTTPS passed through."""


class SessionCaptureReleaseRequest(BaseModel):
    """Body for ``DELETE /proxy/session-capture``. Empty releases everything the
    caller's session asked for."""

    simulator_udid: str | None = None
    processes: list[str] | None = None


class SessionCaptureResponse(BaseModel):
    """What a session capture request did (#558)."""

    simulator_udid: str
    processes: list[str]
    #: The web-view minimum added to `processes`, unless `only` was set.
    capture_added: list[str] | None = None
    #: Already captured by the main proxy: nothing was started for these.
    main_proxy: list[str] = []
    #: Already captured by a session proxy another request started.
    shared: list[str] = []
    #: Captured by a session proxy this request started.
    started: list[str] = []
    #: Whether the started proxy said it was capturing with the proxy's rules
    #: applied; None when none was started.
    confirmed: bool | None = None
    simulator_tls: SimulatorTls | None = None
    warnings: list[str] = []


class InterceptRuleInfo(BaseModel):
    """One intercept that is set."""

    rule_id: str
    pattern: str
    simulator_udid: str | None = None
    """The device it holds requests from; None for every device."""
    owner: str | None = None
    """Who set it (#650): a client key's label, or "owner"; None when unknown."""
    session: str | None = None
    """The held session that set it, whose end ends it; None for one set with
    no session (curl, a script), which stays until cleared."""
    session_opened: str | None = None
    """When that session was opened (ISO 8601): one opening of a session name
    from the next, since a name can be opened again after it ended (#656)."""


class ProxyStatusResponse(BaseModel):
    """Response from GET /api/v1/proxy/status."""

    status: str  # "running", "stopped", "error"
    #: Deprecated options the request that produced this used (`skip_cert_check`).
    deprecations: list[str] | None = None
    #: What `POST /proxy/local-capture` just changed, and nothing on the
    #: plain status read. The caller who made the change is the one who needs
    #: to see it, and a server log entry is not where they are looking: an
    #: agent reads the response body and nothing else.
    capture_added: list[str] | None = None
    capture_removed: list[str] | None = None
    port: int = 9101
    listen_host: str = "0.0.0.0"
    started_at: datetime | None = None
    #: Flows held right now -- what survived, not what arrived. On a busy
    #: proxy the store turns over and this stays at capacity while traffic is
    #: lost; `flow_store` says how much.
    flows_captured: int = 0
    #: The flow store's capacity, intake, evictions and the span it still
    #: holds, so capture outrunning the store is visible rather than inferred
    #: from queries coming back short (#318).
    flow_store: dict[str, Any] | None = None
    active_filter: str | None = None
    active_intercept: str | None = None
    """The first every-device intercept's pattern, or None; every intercept,
    scoped ones and any further every-device ones included, is in
    `intercepts` (#646)."""
    intercepts: list[InterceptRuleInfo] = Field(default_factory=list)
    held_flows_count: int = 0
    tls_rejections: list[TlsRejection] = Field(default_factory=list)
    """Clients that refused our certificate since the proxy started."""
    simulator_tls: list[SimulatorTls] | None = None
    """Per booted simulator, whether local capture decrypts its TLS or passes
    it through because it does not trust the CA. None when local capture is
    off. A passed-through simulator's HTTPS never appears as flows."""
    mock_rules_count: int = 0
    bypass_patterns: list[str] = Field(default_factory=list)
    error: str | None = None
    local_capture: list[str] = Field(default_factory=list)
    #: Set on a response that restarted mitmdump: what came across (#562).
    restart: ProxyRestart | None = None
    #: Session proxies running beside this one (#558), on `GET /proxy/status`
    #: only: the processes each captures, for which simulators and how many
    #: sessions. A client sees those its own capture uses.
    session_proxies: list[dict[str, Any]] | None = None
    local_ip: str | None = None
    """OS default-route IP — one entry from ``local_ips``. Convenient when
    there's only one interface; misleading in dual-interface setups. Prefer
    ``local_ips`` and per-device subnet matching when configuring a
    physical device's manual proxy."""
    local_ips: list[InterfaceInfo] = Field(default_factory=list)
    """Every active non-loopback IPv4 interface on the Mac. Pick the entry
    whose ``subnet`` matches the device's LAN IP when configuring a
    physical device's Wi-Fi proxy — the device must be on the same subnet
    as the Mac IP it talks to."""
    warnings: list[str] = Field(default_factory=list)
    """Network-state warnings the agent should surface. Currently:
    ``"multi_interface_active"`` — more than one interface is on a distinct
    /24, so ``local_ip`` is not the right answer for every device.
    ``"capture_without_cert"`` — a booted simulator does not trust the
    mitmproxy CA. Under the system proxy HTTPS from it fails with nothing
    pointing at the proxy; under local capture its TLS is passed through
    undecrypted instead -- see ``simulator_tls``.
    ``"simulator_trust_check_failed"`` — the last check could not list
    simulators, so every simulator's TLS is being passed through and
    ``simulator_tls`` may be empty for that reason, not because none are
    booted."""
    auto_install_cert: bool = False
    """Whether Quern will install the CA by itself when capture needs it.
    Reported because a persistent, silent CA-install policy would be worse
    than the failure it prevents — see ``server/config.py``."""
    system_proxy: SystemProxyInfo | None = None
    cert_setup: dict[str, DeviceCertState] | None = None  # Per-device cert status
    network_state: dict | None = None
    """Snapshot of the Mac's network identity from the background monitor —
    current SSID, current Mac IP, last-changed timestamp, and a small
    history of recent changes. When the laptop moves between networks, the
    monitor notices within ~15 seconds and updates this field; combined
    with the per-device wifi_proxy_stale flag in cert_setup, an agent
    reading this response sees both *what changed* and *which devices
    need their proxy reconfigured*."""


class SystemProxyInfo(BaseModel):
    """System proxy configuration status in API responses."""

    configured: bool
    interface: str | None = None
    original_state: str | None = None  # "enabled" or "disabled"
    #: Deprecated options this request used, each with what to use instead.
    deprecations: list[str] | None = None


class SystemProxyRestoreInfo(BaseModel):
    """System proxy restore status in API responses."""

    restored: bool
    interface: str | None = None
    restored_to: str | None = None  # "enabled" or "disabled"


class HostSummary(BaseModel):
    """Traffic summary for a single host."""

    host: str
    total: int
    success: int = 0
    client_error: int = 0
    server_error: int = 0
    connection_errors: int = 0
    avg_latency_ms: float | None = None


class FlowErrorPattern(BaseModel):
    """A grouped error pattern with occurrence count."""

    pattern: str
    count: int
    first_seen: datetime
    last_seen: datetime


class SlowRequest(BaseModel):
    """A request that exceeded the slow threshold."""

    method: str
    url: str
    total_ms: float
    status_code: int | None = None


class FlowSummaryResponse(Completeness, SimulatorTlsNote):
    """Response from GET /api/v1/proxy/flows/summary."""

    cursor_reset: bool = Field(
        default=False,
        description=(
            "True when the `since_cursor` passed in could not be honoured -- "
            "it came from before a server restart, or is ahead of anything "
            "this server has numbered -- so this summary covers the requested "
            "window instead of the delta. Flows between the old cursor and "
            "that window are not in it. A string that is not a cursor at all "
            "is refused with 400 rather than reset."
        ),
    )

    window: str
    generated_at: datetime
    cursor: str
    summary: str
    total_flows: int
    by_host: list[HostSummary]
    errors: list[FlowErrorPattern]
    slow_requests: list[SlowRequest]


class FlowEvent(BaseModel):
    """Lightweight flow event for SSE streaming.

    Contains enough to render a list item in a UI. Clients fetch
    full details via GET /proxy/flows/{id} when needed.
    """

    id: str
    timestamp: datetime
    method: str
    url: str
    host: str
    path: str
    status_code: int | None = None
    error: str | None = None
    duration_ms: float | None = None
    request_size: int = 0
    response_size: int = 0
    #: Empty, never `"default"`. A sentinel that is not a udid compares
    #: unequal to every real one, so `owns()` reads it as FOREIGN and the
    #: trace silently discards the entry; empty reads as UNKNOWN_WORK, which
    #: is attributed on time with a caveat. Wrong-and-silent vs honest.
    device_id: str = ""
    simulator_udid: str | None = None
    source_process: str | None = None

    @classmethod
    def from_flow(cls, flow: FlowRecord) -> FlowEvent:
        return cls(
            id=flow.id,
            timestamp=flow.timestamp,
            method=flow.request.method,
            url=flow.request.url,
            host=flow.request.host,
            path=flow.request.path,
            status_code=(
                flow.response.status_code if flow.response else None
            ),
            error=flow.error,
            duration_ms=flow.timing.total_ms,
            request_size=flow.request.body_size,
            response_size=(
                flow.response.body_size if flow.response else 0
            ),
            device_id=flow.device_id,
            simulator_udid=flow.simulator_udid,
            source_process=flow.source_process,
        )


# ---------------------------------------------------------------------------
# Intercept models (Phase 2c)
# ---------------------------------------------------------------------------


class InterceptSetRequest(BaseModel):
    """Request body for POST /api/v1/proxy/intercept."""

    pattern: str
    simulator_udid: str | None = None
    """Hold only this device's matching requests: a simulator's UDID, or an
    Android emulator's or phone's serial, told apart as for a scoped mock
    (#646). A request whose device cannot be determined is not held -- the
    intercept fails closed. Omit to hold every device's (owner key only)."""

    @field_validator("simulator_udid")
    @classmethod
    def _check_scope(cls, value: str | None) -> str | None:
        return _normalise_mock_scope(value)


class HeldFlow(BaseModel):
    """A flow currently held by an intercept."""

    id: str
    held_at: datetime
    age_seconds: float
    request: FlowRequest
    rule_id: str | None = None
    """The intercept that held it."""


class InterceptStatusResponse(Redaction):
    """Response from GET /api/v1/proxy/intercept/held."""

    pattern: str | None = None
    """The every-device intercept's pattern, or None. Scoped ones are in
    `intercepts`."""
    intercepts: list[InterceptRuleInfo] = Field(default_factory=list)
    held_flows: list[HeldFlow] = Field(default_factory=list)
    total_held: int = 0


class ReleaseFlowRequest(BaseModel):
    """Request body for POST /api/v1/proxy/intercept/release."""

    flow_id: str
    # {headers?, body?, body_encoding?, url?, method?}. `body_encoding`
    # "base64" sends `body` as the bytes it encodes (#755); "utf-8" is text.
    modifications: dict | None = None


# ---------------------------------------------------------------------------
# Replay models (Phase 2c)
# ---------------------------------------------------------------------------


class ReplayRequest(BaseModel):
    """Request body for POST /api/v1/proxy/replay/{flow_id}."""

    modify_headers: dict[str, str] | None = None
    modify_body: str | None = None
    #: How `modify_body` is written (#755): "utf-8" text, or "base64" for a
    #: binary body -- a protobuf, an image -- as a flow shows one
    #: (`body_encoding: "base64"`). Sent as the bytes it encodes.
    modify_body_encoding: Literal["utf-8", "base64"] = "utf-8"


class ReplayResponse(BaseModel):
    """Response from POST /api/v1/proxy/replay/{flow_id}."""

    status: str  # "success" or "error"
    original_flow_id: str
    status_code: int | None = None
    error: str | None = None
    #: Headers whose redacted placeholders were put back to their real values
    #: before the replay went out (#742), and the note saying so.
    restored: list[str] | None = None
    note: str | None = None


# ---------------------------------------------------------------------------
# Mock models (Phase 2c)
# ---------------------------------------------------------------------------


_SIMULATOR_UDID_RE = re.compile(
    r"^[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}$",
)

#: An adb serial: `emulator-5554`, a phone's `8BAY0WCL7`, `192.168.1.9:5555`.
_ANDROID_SERIAL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{1,127}$")


def is_simulator_scope(scope: str) -> bool:
    return bool(_SIMULATOR_UDID_RE.match(scope))


def _normalise_mock_scope(value: str | None) -> str | None:
    """A simulator UDID, upper-cased; an Android serial as adb spells it
    (#582); or None for an unscoped rule. The name stays `simulator_udid`.

    Refused rather than stored when malformed: a scoped rule matches only its
    device's requests and fails closed, so a typo would be a mock that
    silently never fires -- success and broken looking identical. Whether a
    serial names an Android device quern knows is checked by the route.
    """
    if value is None:
        return None
    text = value.strip() if isinstance(value, str) else ""
    if _SIMULATOR_UDID_RE.match(text):
        return text.upper()
    if _ANDROID_SERIAL_RE.match(text):
        return text
    raise ValueError(
        "simulator_udid must be a simulator UDID such as "
        "'32593887-01F3-47B8-AF34-B2D444DB37FA' or an Android serial such as "
        "'emulator-5554'; omit it to mock every device"
    )


class MockResponseSpec(BaseModel):
    """Specification for a mock HTTP response."""

    status_code: int = 200
    headers: dict[str, str] = Field(default_factory=lambda: {"content-type": "application/json"})
    body: str = ""


class SetMockRequest(BaseModel):
    """Request body for POST /api/v1/proxy/mocks.

    Accepts both nested and flat shapes:
      Nested: {"pattern": "...", "response": {"status_code": 200, "body": "..."}}
      Flat:   {"pattern": "...", "status_code": 200, "body": "..."}
    """

    pattern: str
    response: MockResponseSpec | None = None
    status_code: int | None = None
    headers: dict[str, str] | None = None
    body: str | None = None
    return_restored: bool = False
    """Also answer with `restored_response`: the real header and body values
    any redacted placeholders in `response` stood for (#751). The MCP asks,
    to keep a copy it can set on another server after a session switch,
    where the placeholders would be refused, and strips the field before
    showing the answer. The values are ones the caller could see with reveal."""
    simulator_udid: str | None = None
    """Apply the mock only to requests from this device: a simulator's UDID,
    or an Android emulator's or phone's serial (#582).

    Every other device's matching requests go through untouched, and are
    captured as usual. A request whose device cannot be determined is not
    mocked -- the rule fails closed. Omit to mock every device, as before."""

    @field_validator("simulator_udid")
    @classmethod
    def _check_scope(cls, value: str | None) -> str | None:
        return _normalise_mock_scope(value)

    @model_validator(mode="after")
    def wrap_flat_fields(self) -> SetMockRequest:
        if self.response is None:
            self.response = MockResponseSpec(
                status_code=self.status_code if self.status_code is not None else 200,
                headers=self.headers or {"content-type": "application/json"},
                body=self.body or "",
            )
        self.status_code = None
        self.headers = None
        self.body = None
        return self


class UpdateMockRequest(BaseModel):
    """Request body for PATCH /api/v1/proxy/mocks/{rule_id}.

    Accepts both nested and flat shapes, same as SetMockRequest.
    """

    pattern: str | None = None
    response: MockResponseSpec | None = None
    status_code: int | None = None
    headers: dict[str, str] | None = None
    body: str | None = None
    return_restored: bool = False
    """Also answer with `restored_response`: the real header and body values
    any redacted placeholders in `response` stood for (#751). The MCP asks,
    to keep a copy it can set on another server after a session switch,
    where the placeholders would be refused, and strips the field before
    showing the answer. The values are ones the caller could see with reveal."""
    simulator_udid: str | None = None
    """Omit to keep the rule's scope; a UDID to scope it; null to unscope it.

    Omission preserves and naming overwrites, even with null -- the repo's
    rule for partial updates. Whether it was named is read from
    `model_fields_set`, because None alone cannot tell the two apart."""

    @field_validator("simulator_udid")
    @classmethod
    def _check_scope(cls, value: str | None) -> str | None:
        return _normalise_mock_scope(value)

    @model_validator(mode="after")
    def wrap_flat_fields(self) -> UpdateMockRequest:
        # Named, not merely non-null: omission preserves and naming overwrites,
        # even with null, which clears the field to the spec's value for it
        # (CodeRabbit). Only what was named, so the update leaves the rest of
        # the rule's response as it is (#574): filling in the defaults here
        # reset a 503 to 200 on a body-only update.
        named = [f for f in ("status_code", "headers", "body") if f in self.model_fields_set]
        if self.response is None and named:
            cleared = MockResponseSpec()
            self.response = MockResponseSpec(**{
                f: getattr(self, f) if getattr(self, f) is not None else getattr(cleared, f)
                for f in named})
        self.status_code = None
        self.headers = None
        self.body = None
        return self


class MockRuleInfo(BaseModel):
    """Info about an active mock rule."""

    rule_id: str
    pattern: str
    response: MockResponseSpec
    simulator_udid: str | None = None
    """The one device this rule applies to -- a simulator's UDID or an
    Android serial -- or None for every device."""
    client_ip: str | None = None
    """For a rule scoped to a physical Android phone: the Wi-Fi address its
    requests are matched by, as it was when the rule was set (#582). A phone
    that moves to another address needs the rule re-scoped (update_mock
    naming its serial again), which reads the address afresh."""
    owner: str | None = None
    """Who set it (#650): a client key's label, or "owner"; None when unknown."""
    session: str | None = None
    """The held session that set it, whose end ends it; None for one set with
    no session (curl, a script), which stays until cleared."""
    session_opened: str | None = None
    """When that session was opened (ISO 8601): one opening of a session name
    from the next, since a name can be opened again after it ended (#656)."""


class MockListResponse(BaseModel):
    """Response from GET /api/v1/proxy/mocks."""

    rules: list[MockRuleInfo] = Field(default_factory=list)
    total: int = 0


# ---------------------------------------------------------------------------
# Device management models (Phase 3)
# ---------------------------------------------------------------------------


class DeviceType(str, enum.Enum):
    """Type of device."""

    SIMULATOR = "simulator"
    DEVICE = "device"
    ANDROID_EMULATOR = "android_emulator"
    ANDROID_DEVICE = "android_device"


class DeviceState(str, enum.Enum):
    """State of a device."""

    BOOTED = "booted"
    SHUTDOWN = "shutdown"
    BOOTING = "booting"
    UNAUTHORIZED = "unauthorized"


class DeviceInfo(BaseModel):
    """Information about a simulator or device."""

    udid: str
    name: str
    state: DeviceState
    device_type: DeviceType = DeviceType.SIMULATOR
    os_version: str = ""
    runtime: str = ""
    is_available: bool = True
    #: How quern reaches this device. iOS: "usb" or "wifi". Android:
    #: "usb", "emulator" (the local console) or "tcp" (`adb connect`).
    #: Empty for simulators and for devices that are not attached.
    connection_type: str = ""
    #: "native" while this server reaches the phone through the tunnel macOS
    #: keeps to it itself -- a phone on Wi-Fi only, which quern's tunneld
    #: (USB only) has no tunnel to (#781). Empty otherwise -- which is either
    #: tunneld or no tunnel at all; `via` tells them apart.
    tunnel: str = ""
    #: The route quern reaches a physical iPhone by, in the order it uses
    #: them (#826): "tunneld" (quern's own, over USB), "native" (the tunnel
    #: macOS keeps to a phone on Wi-Fi, #781), "none" (no tunnel to it is
    #: known -- tunneld answered with none, or is not running -- and no native
    #: one is held: one opens on first use), or "unknown" (tunneld could not
    #: be asked for another reason, so this says nothing).
    #: `via_note` says why for the last two. Empty for every other device.
    via: str = ""
    via_note: str = ""
    device_family: str = ""  # "iPhone", "iPad", "Apple Watch", "Apple TV", or ""
    #: The hardware model, as Apple names it ("iPhone 15 Pro", "iPad Pro
    #: 11-inch (M4)"), or "" when unknown. A simulator's `name` is only its
    #: default and can be renamed; this is what it is. A physical device's
    #: marketing name, or its product type ("iPhone16,1") when that is all
    #: devicectl gives.
    model: str = ""
    #: An Android emulator's AVD, running or not: a running one is listed by
    #: its serial, so this is how `avd:<name>` still finds it (#582). "" when
    #: unknown, and for every other kind of device.
    avd_name: str = ""
    #: How an Android device comes to trust quern's CA (#582): "automatic" on
    #: a rootable build, which install_proxy_cert can do; "manual" on one that
    #: cannot be rooted (a Google Play image, a phone), where only apps that
    #: trust user certificates can be decrypted, after a person installs it;
    #: "unknown" when quern could not tell. "" for every other device.
    ca_install: str = ""
    # True for simulators; physical devices: True when
    # reachable (tunnel not "unavailable")
    is_connected: bool = True


class AppInfo(BaseModel):
    """Information about an installed app."""

    bundle_id: str
    name: str = ""
    app_type: str = ""  # "User" or "System"
    architecture: str = ""
    install_type: str = ""
    process_state: str = ""


class FrameStats(BaseModel):
    """Android frame timings from `dumpsys gfxinfo`, since the app started or
    since its stats were last reset."""

    total_frames: int
    janky_frames: int | None = None
    janky_percent: float | None = None
    #: Which jank count `janky_frames` is. Android 12+ prints two: "deadline"
    #: (a frame that missed its deadline) and "legacy" (a fixed threshold). On
    #: an API 34 emulator the legacy one read 21% and 94% janky in two runs
    #: where the deadline one read 8% and 9%. Before Android 12 there is only
    #: the legacy one.
    janky_method: Literal["deadline", "legacy"] | None = None
    p50_ms: int | None = None
    p90_ms: int | None = None
    p95_ms: int | None = None
    p99_ms: int | None = None


class PerformanceSnapshot(BaseModel):
    """One app's CPU, memory and threads at one moment (#245)."""

    udid: str
    bundle_id: str
    platform: Literal["ios_simulator", "ios_device", "android"]
    running: bool
    pid: int | None = None
    #: How long CPU use was actually measured over, in seconds: timed by the
    #: device on Android and physical iOS, by the Mac for simulators. Close
    #: to what was asked for, not equal to it.
    sample_seconds: float
    #: Percent of one core over the sample, so several busy threads read
    #: above 100.
    cpu_percent: float | None = None
    memory_bytes: int | None = None
    #: What `memory_bytes` measures: `phys_footprint` on iOS (the number Xcode
    #: and Activity Monitor show) or `pss` on Android (Android Studio's) --
    #: `rss` in a recording's gauges, which read the kernel's figure rather
    #: than ask the app every second.
    memory_kind: Literal["phys_footprint", "pss", "rss"] | None = None
    threads: int | None = None
    #: Android only.
    frames: FrameStats | None = None
    #: iOS physical devices only: Core Animation frames per second for the
    #: whole display, not this app, read once just after the CPU sample.
    display_fps: float | None = None
    #: Every metric that is null, with why. A null is never a zero.
    unavailable: dict[str, str] = Field(default_factory=dict)


class StackThread(BaseModel):
    """One thread of an app, innermost frame first (#245, phase 5)."""

    id: int
    name: str = ""
    #: The libdispatch queue it was serving, where the source says:
    #: `com.apple.main-thread` for the main thread.
    queue: str = ""
    main: bool = False
    frames: list[CrashFrame] = Field(default_factory=list)
    #: The thread's stack was deeper than `frames`: the outermost were cut.
    frames_cut: int = 0
    #: Simulator only: `sample` reads every thread about once a millisecond,
    #: and `frames` is the path it was on most. These say how often it was
    #: there out of all its samples -- a hung thread is on one path in all of
    #: them, a busy one splits its time.
    samples_on_stack: int | None = None
    samples: int | None = None


class ThreadStacks(BaseModel):
    """What an app's threads are doing right now (#245, phase 5)."""

    udid: str
    bundle_id: str
    platform: Literal["ios_simulator", "ios_device", "android"]
    #: Null when it was not checked (Android, which cannot be read anyway).
    running: bool | None
    pid: int | None = None
    #: `sample` (a simulator app is a Mac process, read for ~1 s) or
    #: `stackshot` (one instant, through the device's Instruments channel).
    source: Literal["sample", "stackshot"] | None = None
    #: The main thread first; only it unless all threads were asked for.
    #: Null with the reason in `unavailable` when they could not be read.
    threads: list[StackThread] | None = None
    thread_count: int | None = None
    #: How each image's frames were symbolicated, as for a crash.
    symbols: list[ImageSymbols] = Field(default_factory=list)
    unavailable: dict[str, str] = Field(default_factory=dict)
class DeviceCondition(BaseModel):
    """One condition a physical iPhone can be put in (#245, phase 6)."""

    #: What set_device_condition takes: `SlowNetwork3G`, `ThermalFair`.
    profile: str
    #: The device's group for it: `SlowNetworkCondition`, `ThermalCondition`,
    #: `GPUPerformanceState`.
    group: str
    kind: Literal["network", "thermal", "gpu", "other"]
    name: str = ""
    description: str = ""
    #: On an active one: `quern` when quern set it (and when), `other` when
    #: something else did -- Xcode's Devices window, say.
    set_by: Literal["quern", "other"] | None = None
    set_at: str | None = None


class DeviceConditions(BaseModel):
    """A physical iPhone's induced condition, as the device reports it."""

    udid: str
    #: Null when none is active: the device was asked, and said so.
    active: DeviceCondition | None = None
    available: list[DeviceCondition] = Field(default_factory=list)
    #: On a set that replaced another: what was active before.
    replaced: DeviceCondition | None = None
    #: Why the condition quern set ended, or may have, without a clear: the
    #: connection holding it dropped, or it was cleared elsewhere.
    note: str | None = None


class SetDeviceConditionRequest(BaseModel):
    """Request body for POST /api/v1/device/condition (#245, phase 6)."""

    profile: str = Field(min_length=1, pattern=r"^[A-Za-z0-9_.-]+$")
    udid: str | None = None
    #: Thermal and GPU states change how the whole phone performs, not only
    #: its network: set only when asked for.
    allow_performance: bool = False


#: What `start_profile`'s env takes: a name a shell could export, a bounded
#: count, and values that fit an argument.
ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
PROFILE_ENV_MAX = 32
_NAME_PART = re.compile(r"[A-Za-z0-9_]*")


def env_name_shown(name: str) -> str:
    """A refused env name as it may be shown: up to its first character no
    name holds. Written as one string, `TOKEN=secret` is the obvious mistake,
    and quoting it whole would hand the value back (review on #839)."""
    head = _NAME_PART.match(name).group()
    return head if head == name else head + "…"
PROFILE_ENV_VALUE_MAX = 4096


class StartProfileRequest(BaseModel):
    """Request body for POST /api/v1/profiles (#245)."""

    bundle_id: str = Field(min_length=1, pattern=r"^[A-Za-z0-9_.-]+$")
    udid: str | None = None
    #: hitches, launch, memory, swiftui, concurrency, signposts, files,
    #: coredata and power are iOS's (Instruments templates), frames Android's.
    preset: Literal["hangs", "cpu", "hitches", "launch", "memory", "swiftui", "concurrency",
                    "signposts", "files", "coredata", "power", "frames"] = "hangs"
    #: Up to 300 s, or 1800 with window_s: a windowed trace stays small.
    time_limit_s: int = Field(default=30, ge=1, le=1800)
    #: iOS only (#616): keep just the last window_s to 2 x window_s seconds
    #: before the stop, as a flight recorder (`xctrace record --window`).
    window_s: int | None = Field(default=None, ge=5, le=60)
    #: iOS simulators only (#616): record the app as it is running, without
    #: relaunching it (`xctrace record --attach`), and leave it running.
    attach: bool = False
    #: iOS only (#616): environment variables for the launched app
    #: (`xctrace record --env`), such as a feature flag.
    env: dict[str, str] | None = Field(default=None, max_length=PROFILE_ENV_MAX)
    #: iOS only (#616): the app's dSYM (a .dSYM, its DWARF file, or a folder
    #: of dSYMs), to name a stripped build's frames in the summary. Owner key
    #: only: it is a path on the server's Mac.
    dsym_path: str | None = Field(default=None, min_length=1, max_length=4096)

    @field_validator("env")
    @classmethod
    def _env_names(cls, env: dict[str, str] | None) -> dict[str, str] | None:
        for name, value in (env or {}).items():
            if not ENV_NAME.fullmatch(name):
                raise ValueError(f"env name {env_name_shown(name)!r} must be letters, digits "
                                 "and _, not starting with a digit, with its value apart")
            if "\0" in value or len(value) > PROFILE_ENV_VALUE_MAX:
                raise ValueError(f"env {name}'s value must be at most "
                                 f"{PROFILE_ENV_VALUE_MAX} characters, with no NUL")
        return env

    @model_validator(mode="after")
    def _long_needs_window(self) -> StartProfileRequest:
        if self.window_s is None and self.time_limit_s > 300:
            raise ValueError("time_limit_s above 300 needs window_s (5 to 60), which keeps "
                             "only the end of the recording")
        return self


class QueryProfileRequest(BaseModel):
    """Query parameters for GET /api/v1/profiles/{id}/query (#616): one question
    of a finished iOS profile's trace, asked of xctrace itself. A list is
    repeated keys: `functions=a&functions=b`."""

    model_config = ConfigDict(populate_by_name=True)

    #: toc: the trace's tracks and the details each offers. tracks: the tracks
    #: of one dynamic type (`type`, e.g. "Process/Thread"). show: one detail.
    #: leak_stacks: a memory profile's leaks, each with where it was allocated.
    what: Literal["toc", "tracks", "show", "leak_stacks"] = "toc"
    type: str | None = Field(default=None, min_length=1)
    #: For show: a track path from toc or tracks, and exactly one detail name.
    track: str | None = Field(default=None, min_length=1)
    calltree: str | None = Field(default=None, min_length=1)
    summary: str | None = Field(default=None, min_length=1)
    #: `list` on the wire; renamed here so it does not shadow the builtin.
    list_: str | None = Field(default=None, min_length=1, alias="list")
    #: Finite and at most a day, so the nanoseconds xctrace is given stay an
    #: int: 1e300 or inf overflowed in the conversion to a bare 500 (review).
    time_start_s: float | None = Field(default=None, ge=0, le=86_400, allow_inf_nan=False)
    duration_s: float | None = Field(default=None, gt=0, le=86_400, allow_inf_nan=False)
    #: xctrace's call tree functions, e.g. invert-calltree, hide-system-libraries.
    functions: list[str] = Field(default_factory=list, max_length=16)
    #: "Column=value", as xctrace's --filter and --minimum-value take them.
    filters: list[str] = Field(default_factory=list, max_length=16)
    minimum_values: list[str] = Field(default_factory=list, max_length=16)
    sort: str | None = Field(default=None, min_length=1)
    ascending: bool = False
    #: A summary row's node id, and which focus action to follow.
    focus: str | None = Field(default=None, min_length=1)
    title: str | None = Field(default=None, min_length=1)
    #: Cut a call tree here, from xctrace's rows: deeper, or lighter, rows go.
    max_depth: int | None = Field(default=None, ge=1)
    min_weight_percent: float | None = Field(default=None, gt=0, le=100)
    max_chars: int = Field(default=20_000, ge=500, le=200_000)
    #: A stripped build's dSYM, to name its frames in a show or leak_stacks
    #: answer (#616). Owner key only: it is a path on the server's Mac.
    dsym_path: str | None = Field(default=None, min_length=1, max_length=4096)

    @model_validator(mode="after")
    def _one_question(self) -> QueryProfileRequest:
        details = [d for d in ("calltree", "summary", "list_") if getattr(self, d)]
        if self.what == "tracks" and not self.type:
            raise ValueError('what="tracks" needs type, a dynamic track shape from toc '
                             '(e.g. "Process/Thread")')
        if self.what == "show":
            if not self.track:
                raise ValueError('what="show" needs track, a path from toc or tracks')
            if len(details) != 1:
                raise ValueError('what="show" needs exactly one of calltree, summary or list')
        elif details or self.track:
            raise ValueError(f'track and a detail name go with what="show", not "{self.what}"')
        if self.what == "leak_stacks":
            # quern reads these itself, from two whole details: xctrace is
            # asked nothing a show's options would narrow.
            given = [n.rstrip("_") for n in ("type", "time_start_s", "duration_s", "sort",
                                             "focus", "title")
                     if getattr(self, n) is not None]
            given += [n for n in ("functions", "filters", "minimum_values") if getattr(self, n)]
            if given:
                raise ValueError(f'what="leak_stacks" takes only max_chars and dsym_path, not '
                                 f'{", ".join(given)}')
        calltree_only = [n for n in ("max_depth", "min_weight_percent") if getattr(self, n)]
        if calltree_only and not self.calltree:
            raise ValueError(f"{' and '.join(calltree_only)} cut a call tree: give calltree")
        if self.functions and not self.calltree:
            raise ValueError("functions apply to a call tree: give calltree")
        if self.title and not self.focus:
            raise ValueError("title picks a focus action: give focus too")
        if self.dsym_path and self.what not in ("show", "leak_stacks"):
            raise ValueError('dsym_path names frames in a show or leak_stacks answer, not '
                             f'in what="{self.what}"')
        # Each value goes to xctrace as an argument of its own option, so a
        # value that looks like an option is refused rather than handed over.
        for name in ("type", "track", "calltree", "summary", "list_", "sort", "focus", "title"):
            value = getattr(self, name)
            if value is not None and value.startswith("-"):
                raise ValueError(f"{name.rstrip('_')} may not start with '-'")
        for name in ("functions", "filters", "minimum_values"):
            if any(v.startswith("-") or not v for v in getattr(self, name)):
                raise ValueError(f"{name} entries may not be empty or start with '-'")
        return self


class DeviceError(Exception):
    """Raised when a device operation fails."""

    def __init__(self, message: str, tool: str = "unknown"):
        self.tool = tool
        super().__init__(message)


class NoTunnelError(DeviceError):
    """There is no CoreDevice tunnel to this phone, so nothing that needs one
    can reach it -- WebDriverAgent included.

    On iOS 17 and later WDA is reached at the tunnel's address, so a read or a
    tap the tunnel could not carry is not rescued by falling back to WDA: the
    fallback started a runner on the phone that quern then could not talk to,
    took 9 s, and replaced this reason with "WDA did not become responsive".
    Measured on an iPhone 11 on Wi-Fi only, where quern's tunneld has no tunnel
    to it. Typed so the fallbacks can tell it apart from a read that failed.
    """


class DeviceOperationUnsupportedError(DeviceError):
    """This device cannot do what was asked, and no retry will change that.

    A refusal, not a failure: the request was understood and the device is
    healthy. Typed so `_handle_device_error` can answer 400 without matching
    message text -- the refusals it already recognised by string were the ones
    whose wording happened to contain "only supported on simulators", and an
    accurately worded refusal ("not possible on a physical Android device")
    fell through to a 500 that reads as quern having broken (#356).
    """


class InvalidDeviceRequestError(DeviceError):
    """The request cannot be carried out as given: a 400, not a fault.

    A malformed argument, or one the device turns down for what it says --
    a gesture whose fingers would leave the screen. Typed for the same reason
    as `DeviceOperationUnsupportedError`: without it a bad argument fell through
    to a 500 that reads as quern having broken.
    """


class WdaRunnerBusyError(DeviceError):
    """WDA's runner is alive and not answering, and was found so moments ago
    (#769): refused at once rather than probed again. Transient, like a
    saturated bridge, so a 503."""


class WdaNotSetUpError(DeviceOperationUnsupportedError):
    """WDA has not been built for physical devices on this Mac yet.

    A refusal with a remedy, so it carries the remedy. It was a RuntimeError
    that escaped `launch_app` and every other WDA-backed route as a bare
    `500 Internal Server Error`, swallowing the one sentence that said what to
    do (F34).
    """



class WdaNotAutoStartedError(WdaNotSetUpError):
    """On an iPhone the accessibility push serves (iOS 27+), quern does not
    start WebDriverAgent behind a call that did not ask for it (#780).

    A refusal with a remedy, as its parent: `start_driver` for the phone, or
    `wda_fallback` in config.json for the Mac. Every implicit WDA launch went
    through the auto-start this refuses -- a read the push could not make, an
    input HID could not send -- and each was found only after it had run.
    """

class AppStateNotFoundError(DeviceError):
    """A checkpoint, container, plist or key that the request named is not there.

    Typed so the app-state routes answer 404 by what happened rather than by
    what the message says. They used to match "not found" plus "container" in
    the text, and every simulator container path contains `Containers` -- so a
    plutil failure whose stderr said "Key path not found" was reported as a
    404 for a container that existed.
    """


class InvalidAppStatePathError(DeviceError):
    """A bundle id, label, container or plist path that would leave its root.

    Checkpoints are directories named after the bundle id and label, and
    delete is an `rmtree` of that directory -- so `bundle_id="../.."` once
    reached a directory beside `~/.quern`. Refused with a 400 before any path
    is touched.
    """


class RebootRequiredError(DeviceError):
    """A change needs the simulator rebooted, and the caller did not allow it.

    409 rather than a silent restart: a reboot ends whatever app is running,
    and a setting changed in the middle of a test would otherwise take the
    test's app state with it. The caller passes `reboot: true` to allow it.
    """


class BootIncompleteError(DeviceError):
    """An emulator came up -- adb lists it -- but Android did not finish starting.

    Carries the serial, because the emulator *exists*: a caller that only saw
    a plain error concluded it never came back. Erase did exactly that once the
    boot-completed wait moved inside `boot_emulator`, clearing the active device
    and reporting "did not come back" for an emulator that was running (review
    of #361).
    """

    def __init__(self, message: str, *, serial: str, tool: str = "adb"):
        super().__init__(message, tool=tool)
        self.serial = serial


class EraseIncompleteError(DeviceError):
    """An erase destroyed the running device and did not get it back.

    Distinct from a refusal and from an ordinary failure, because the caller's
    device is now *gone* -- shut down, and possibly already wiped -- and a
    message that only names the step that failed ("timed out waiting for
    emulator to boot") does not say so. Carries both serials so the route can
    withdraw the certificate-trust record for either: once the `-wipe-data`
    launch has started, the data is gone whether or not the boot finished.
    """

    def __init__(
        self, message: str, *, previous_udid: str, udid: str | None,
        tool: str = "emulator",
    ):
        super().__init__(message, tool=tool)
        self.previous_udid = previous_udid
        self.udid = udid


class SimBridgeSaturatedError(DeviceError):
    """Raised when sim-bridge has more queued work than it can usefully serve.

    sim-bridge serialises every command through one lock, and an abandoned HTTP
    request is not cancelled — it keeps its place in the queue and runs to
    completion long after the caller has gone. Without a bound, a retry loop
    turns into a multi-minute outage in which the device looks hung while
    returning correct results minutes late (see #68).

    Distinct from a timeout on purpose: the device is fine and the work would
    have succeeded, there is simply too much of it queued to be worth doing.
    """

    def __init__(self, message: str, queued: int = 0):
        self.queued = queued
        super().__init__(message, tool="sim-bridge")


class CommandOutcomeUnknownError(DeviceError):
    """A command was sent and no answer came, so it may or may not have run (#74).

    The opposite of `SimBridgeSaturatedError`, which is raised before anything
    is written and so provably did nothing. Here the command was already out:
    sim-bridge timed out on it or exited while running it. Retrying a read is
    harmless; retrying a tap may tap twice, and a double tap rarely looks like
    a failure -- a row opened and closed, a toggle back where it started.

    `changes_state` says which, so a caller decides by type rather than by
    message text: never retry one that is True. Nothing in quern does. Still a
    500, since the bridge did fail.
    """

    def __init__(self, message: str, *, command: str | None, changes_state: bool,
                 tool: str):
        self.command = command
        self.changes_state = changes_state
        super().__init__(message, tool=tool)


class WdaError(DeviceError):
    """Base for all WDA-specific errors. Carries the W3C error code."""

    def __init__(self, message: str, wda_error: str = "", wda_message: str = ""):
        self.wda_error = wda_error
        self.wda_message = wda_message
        super().__init__(message, tool="wda")


class WdaInvalidSessionError(WdaError): ...
class WdaElementNotFoundError(WdaError): ...
class WdaStaleElementError(WdaError): ...
class WdaKeyboardNotPresentError(WdaError): ...
class WdaElementNotInteractableError(WdaError): ...
class WdaAppCrashedError(WdaError): ...


class BootDeviceRequest(BaseModel):
    """Request body for POST /device/boot."""

    udid: str | None = None
    name: str | None = None
    headless: bool = False


class ShutdownDeviceRequest(BaseModel):
    """Request body for POST /device/shutdown."""

    udid: str


class InstallAppRequest(BaseModel):
    """Request body for POST /device/app/install: a path on the server's disk
    (the owner's), or an app sent to POST /api/v1/uploads."""

    app_path: str | None = None
    upload_id: str | None = None
    udid: str | None = None

    @model_validator(mode="after")
    def _one_source(self) -> InstallAppRequest:
        if bool(self.app_path) == bool(self.upload_id):
            raise ValueError("give app_path (a path on the server) or upload_id (from "
                             "POST /api/v1/uploads), not both or neither")
        return self


class LaunchAppRequest(BaseModel):
    """Request body for POST /device/app/launch."""

    bundle_id: str
    udid: str | None = None
    env: dict[str, str] | None = None

    @field_validator("env")
    @classmethod
    def _env_names_are_names(cls, env: dict[str, str] | None) -> dict[str, str] | None:
        # Refused here, as a 422, rather than by the process spawn: an `=` or
        # NUL in a name raised ValueError there, which reached the caller as
        # a bare 500 on a simulator and went through unchecked on a device.
        for name, value in (env or {}).items():
            if not name or "=" in name or "\0" in name or "\0" in value:
                raise ValueError(
                    f"invalid environment variable {env_name_shown(name)!r}: names must be "
                    "non-empty "
                    "and contain no '=' or NUL, and values no NUL")
        return env
    include_screen_context: bool = False
    capture_screenshots: bool = False
    settle_delay: float = Field(default=1.0, ge=0, le=10)


class TerminateAppRequest(BaseModel):
    """Request body for POST /device/app/terminate."""

    bundle_id: str
    udid: str | None = None


class UninstallAppRequest(BaseModel):
    """Request body for POST /device/app/uninstall."""

    bundle_id: str
    udid: str | None = None



# ---------------------------------------------------------------------------
# UI inspection models (Phase 3b)
# ---------------------------------------------------------------------------


class UIElement(BaseModel):
    """A single UI accessibility element from idb describe-all."""

    type: str  # "Button", "StaticText", "Slider", etc.
    xcui_type: str | None = None
    """XCUITest's own type for this element -- ``XCUIElementTypeButton`` --
    present only when WebDriverAgent served the read, which is XCUITest's view
    of the screen (#336). ``type`` stays in quern's vocabulary for every
    backend, so nothing that reads it changes; this is the field to write an
    XCUITest selector from. The two genuinely disagree: a tab-bar item the
    accessibility tree calls ``RadioButton`` is ``XCUIElementTypeButton`` here,
    and ``app.radioButtons[...]`` finds nothing. None from sim-bridge and idb,
    which never see XCUITest's vocabulary -- not "no XCUITest type"."""
    label: str = ""  # from AXLabel
    identifier: str | None = None  # from AXUniqueId
    value: str | None = None  # from AXValue
    frame: dict[str, float] | None = None  # {"x", "y", "width", "height"}
    enabled: bool = True
    role: str = ""  # "AXButton", "AXSlider", etc.
    role_description: str = ""  # "button", "slider", etc.
    help: str | None = None
    custom_actions: list[str] = Field(default_factory=list)
    extra_attrs: dict[str, str] | None = None
    #: Whether the element's centre is inside the screen. Set only on reads
    #: through WDA, which -- unlike the accessibility tree -- reports every cell
    #: of a table whether it is visible or not: measured, `row_199` at y=10450
    #: on an 896-point screen. Absent from the output when unset, so the other
    #: backends' elements carry no new key (F32).
    on_screen: bool | None = None
    #: How deep the element sat in the tree it was read from (0 at the top),
    #: for the text form of the UI tree to indent by (#636). None where the
    #: read has no nesting to give: the accessibility push is flat, and an
    #: element found by probing a container or read from web content is not
    #: placed in the tree. Never serialised, so every JSON answer is unchanged.
    depth: int | None = Field(default=None, exclude=True)
    #: Whether something else would take a tap at the element's tap point
    #: (#816): True or False where it was checked, by hit-testing that point
    #: and placing the answer in the tree, and absent where it was not --
    #: never checked, or the check could not tell, so an absence is no pass.
    #: Set only when asked for (`get_ui_tree occlusion=true`).
    occluded: bool | None = None
    #: What covers it, when `occluded`: {"type", "label", "identifier"}, or
    #: "off_screen" when its tap point is outside the app's frame.
    occluded_by: dict[str, str | None] | str | None = None
    #: True for an element the tree walk did not list, found by hit-testing a
    #: container it reported as childless (#817) -- a tab bar's tabs, a nav
    #: bar's buttons. Absent otherwise.
    probed: bool | None = None
    #: True for an element of a web page on a simulator, which the tree walk
    #: never reaches: found by hit test and added under the app, with the page
    #: itself (#817). An ordinary element otherwise -- tapped and found by
    #: label like any other, and read fresh with the tree, unlike the elements
    #: `get_web_content` keeps. Absent otherwise.
    web_page: bool | None = None

    @model_serializer(mode="wrap")
    def _omit_unset_on_screen(self, handler):
        data = handler(self)
        if isinstance(data, dict):
            for key in ("on_screen", "occluded", "occluded_by", "probed", "web_page"):
                if key in data and data[key] is None:
                    data.pop(key)
        return data
    """Raw source attributes from the underlying accessibility provider, kept
    verbatim before the per-platform normalizer collapses them. Useful for
    debugging the normalizer itself — e.g., checking whether an Android node
    has selected="true" without reaching for adb shell uiautomator dump.
    Populated for Android (uiautomator2 XML attributes), and on iOS for web
    elements read by get_web_content, which carry source="web-inspector" plus
    their DOM identity (dom_id, tag, href, page_id) -- none of which the native
    accessibility tree can supply. Otherwise None: idb output on iOS is already
    in our canonical shape. Stripped from API responses unless include_raw=true
    is passed, to keep payloads small in the common case."""


# ---------------------------------------------------------------------------
# Screen landmarks
# ---------------------------------------------------------------------------


class WebContentAnchor(BaseModel):
    """Where a page sat on screen when it was last measured.

    A hypothesis, never a fact. The origin depends on the device size, the iOS
    version and the accessibility text size, so a recorded one is offered as the
    first candidate and confirmed by a single probe like any other. Right, it
    turns a 17-probe sweep into one probe; wrong, it costs that one probe and
    the usual search proceeds.
    """

    origin: list[float]           # [x, y] of the page's top-left, in points
    viewport: list[float] | None = None      # [width, height] it was measured at
    measured_on: str | None = None           # e.g. "iPhone 16 Pro - iOS 18.6"


class WebContentHint(BaseModel):
    """What is already known about one web view on a screen.

    Recorded so an agent does not have to rediscover it. The costly things to
    find out are which process hosts the view and whether the Web Inspector can
    see it at all -- both stable properties of the app's code, unlike the
    geometry.
    """

    screen: str | None = None
    host: str | None = None
    """The class presenting it: WKWebView, SFSafariViewController,
    ASWebAuthenticationSession."""

    process: str | None = None
    """Bundle id to pass as `bundle_id`. An out-of-process view is hosted by
    com.apple.SafariViewService, not by the app."""

    reachable_by: list[str] = Field(default_factory=list)
    """Which routes actually work: "inspector", "hit_test". An
    ASWebAuthenticationSession is hit_test only -- the inspector reports no
    connected application at all while one is presented."""

    url: str | None = None
    """Used to match this hint to a live page, so no screen identification is
    needed before the page can be located."""

    anchor: WebContentAnchor | None = None


class Landmark(BaseModel):
    """A single element selector for screen identification.

    Identifier is the primary match field (locale-independent).
    Label is a fallback for elements without stable identifiers.
    """

    element: str | None = None
    """Element type, e.g. "navigationBar" or "Button". Required unless the
    landmark identifies the screen by its web page instead."""

    web_url_contains: str | None = None
    """Match a substring of the URL of a web page on screen.

    For screens whose identity is entirely web: an SFSafariViewController on a
    settings page reports one element to the accessibility tree, the
    Application, so there is nothing native to name. The URL is read from the
    Web Inspector's page listing, which costs no probes.

    It asserts the page is *loaded*, not that it is on screen -- an app can hold
    an inspectable page in the background, and telling those apart would need
    the probes this avoids. Not available for an ASWebAuthenticationSession,
    which no process publishes."""

    web_process: str | None = None
    """Restrict the URL match to pages hosted by this bundle id.

    Several applications can be connected at once -- the app under test and
    com.apple.SafariViewService, which hosts its out-of-process web views -- and
    without this a page in one satisfies a landmark meant for the other. The
    value is the same one `web_content.process` records for the screen."""
    identifier: str | None = None  # primary: exact match, case-sensitive
    label: str | None = None  # fallback: exact match, case-insensitive
    label_contains: str | None = None  # fallback: substring match, case-insensitive
    absent: bool = False  # if True, element must NOT be present
    selected: bool | None = None
    """Selection state for selectable elements (RadioButton, Switch, CheckBox,
    Tab). When set, the element's selection state must match — useful for
    distinguishing "the Timelines tab is the selected one" from "the
    Timelines tab is just present." Both iOS and Android backends normalize
    selection state into UIElement.value as "1" (selected) / "0" (not).
    Omit to ignore selection state."""


    @model_validator(mode="after")
    def check_selector(self) -> Landmark:
        if self.web_url_contains is not None:
            if not self.web_url_contains.strip():
                # An empty substring is in every URL, so this would match any
                # page at all -- and silently, since it looks like a selector.
                raise ValueError("web_url_contains cannot be blank")
            if self.element or self.identifier or self.label or self.label_contains:
                # The URL branch is taken whole; an element field alongside it
                # would be quietly ignored rather than narrowing anything. Two
                # landmarks express the conjunction, and are evaluated as one.
                raise ValueError(
                    "web_url_contains cannot be combined with element selectors; "
                    "use a separate landmark entry for each"
                )
        elif self.web_process is not None:
            raise ValueError("web_process only applies alongside web_url_contains")
        elif not self.element:
            raise ValueError("a landmark needs either element or web_url_contains")
        return self


class NavEdge(BaseModel):
    """One `leads_to` entry: a `tap_element` call and the screen it reaches.

    The selector fields are the action's own arguments, so an edge matches a
    tap by the same rules `tap_element` finds an element by.
    """

    #: The screen this tap leads to, by name.
    target: str
    label: str | None = None
    identifier: str | None = None
    label_contains: str | None = None
    label_prefix: str | None = None
    element_type: str | None = None
    #: When the edge exists only in some states. A conditional edge can
    #: confirm an arrival, but never reports a missed one: the condition may
    #: simply not have held.
    condition: str | None = None
    #: Seconds to wait for the target, for a screen that is slow to arrive (a
    #: sign-in waiting on the network). None means the default.
    timeout: float | None = None
    #: Declared once in `app.md`'s `global_leads_to` and applied to this
    #: screen, rather than written in its own `leads_to` (#503).
    from_global: bool = False


class ScreenLandmarks(BaseModel):
    """Named screen with its identifying landmarks."""

    screen: str  # screen name
    landmarks: list[Landmark]
    #: Whether this screen can scroll. `None` means nobody has said.
    #:
    #: Recorded rather than detected because it cannot be detected: the
    #: accessibility tree quern reads exposes interactive leaves, not
    #: containers. Measured on a simulator, Settings and Safari both scroll
    #: and both report zero scroll containers in `type` and in `role`. So
    #: `tap_element` had to *swipe* to find out, which is two real gestures on
    #: a screen that cannot scroll -- and the second of them is the
    #: pull-to-refresh and sheet-dismiss gesture. See #274.
    #:
    #: Tri-state on purpose. `False` is not a synonym for unknown: it lets a
    #: miss say "this screen does not scroll, the element is not here" instead
    #: of suggesting a retry that cannot help.
    #:
    #: A hint, never a gate -- an explicit `scroll_to_find=True` overrides it,
    #: so a wrong entry costs a slowdown rather than making an element
    #: unreachable.
    scrollable: bool | None = None
    #: The documented navigation out of this screen: which tap leads where.
    #: Read from `leads_to`, so `tap_element` can check that a documented tap
    #: actually arrived (#491). Only `tap_element` actions become edges.
    leads_to: list[NavEdge] = Field(default_factory=list)



class LoadLandmarksRequest(BaseModel):
    """Request body for POST /landmarks/load."""

    #: App identifier (e.g. bundle ID). May be omitted with a `source` inside
    #: a project's `.quern/`: its config.json names the app.
    app: str | None = None
    source: str | None = None  # path to knowledge base directory
    #: A knowledge base uploaded as `<name>.knowledge.tar.gz` (#560), loaded
    #: for the caller's held session only, in place of the server-wide set for
    #: `app`. Used alone, with `app`.
    upload_id: str | None = None
    #: Load this knowledge base again at every server start (~/.quern/config.json
    #: `knowledge_bases`). Only for a `source` path, and only once it loaded.
    remember: bool = False
    #: Inline knowledge: screen_name -> landmarks.
    #:
    #: Either a bare list of landmarks, or a mapping carrying the screen's own
    #: properties alongside them:
    #:
    #:     {"Home": [{"element": "Button", "label": "OK"}]}
    #:     {"Home": {"scrollable": true, "landmarks": [...]}}
    #:
    #: The second form exists because a screen has properties that are not
    #: landmarks -- `scrollable` first -- and the list form has nowhere to put
    #: them. Both are accepted: the list form is what every existing caller
    #: sends, and a knowledge base that could express scrollability in a file
    #: but not inline would be an asymmetry found later and by surprise.
    landmarks: dict[str, list[dict] | dict] | None = None
    #: Inline only: edges that apply from every screen, as `app.md`'s
    #: `global_leads_to` does for a knowledge base on disk (#503).
    #: Any items, not only mappings: one malformed entry is reported, as it is
    #: in a file, rather than refusing the whole load with a 422.
    global_leads_to: list[Any] | None = None


class IdentifyRequest(BaseModel):
    """Request body for POST /landmarks/identify."""

    app: str | None = None  # scope to specific app (omit = match all)
    udid: str | None = None
    mode: str | None = None
    snapshot_depth: int | None = None
    source_timeout: float | None = None


class TapRequest(BaseModel):
    """Request body for POST /device/ui/tap."""

    x: float
    y: float
    udid: str | None = None
    duration: float | None = Field(default=None, gt=0, le=10, allow_inf_nan=False, description=(
        "Hold the touch this many seconds: a long press (#251). Omit for an ordinary "
        "tap. Above an app's long-press threshold -- 0.5s on iOS, ~0.4s on Android "
        "-- so 1.0 is a safe long press."))
    skip_settle: bool = Field(default=False, description=(
        "Do not wait for the screen to settle when an action changed it moments "
        "ago (iOS simulators). For a screen that never stops moving."))
    verify_changed: bool = Field(default=False, description=(
        "Answer whether the tap changed the screen: a frame before the tap and "
        "one 1 s after, compared as a later miss compares them (#502). The answer "
        "carries `screen_changed` -- true, false, or null when a frame could not be "
        "taken -- and `screen_change` with the measured fraction, and a note when "
        "false. Costs ~1.1 s per tap; for taps that must navigate or open "
        "something. A tap meant to change nothing reads false too."))


class HingeRequest(BaseModel):
    """Request body for POST /device/hinge: fold or turn a foldable simulator (#537)."""

    udid: str | None = None
    pose: Literal["closed", "open", "flat"] | None = Field(default=None, description=(
        "Device Hub's poses: closed (0 degrees, the cover lit), open (130, the inner "
        "panel lit, landscape), flat (180)."))
    angle: float | None = Field(default=None, ge=0, le=180, description=(
        "Any hinge angle in degrees, instead of a pose. Which panel lights depends on "
        "how the hinge got there, so the response says which did."))
    duration: float | None = Field(default=None, ge=0, le=5, description=(
        "Seconds to sweep over, from the angle the hinge reads now; Device Hub's 0.8 "
        "by default, 0 to set it at once."))
    orientation: Literal["portrait", "pud", "landscape-left", "landscape-right"] | None = Field(
        default=None, description=(
            "The physical orientation, as Device Hub's picker names it, applied after any "
            "move. Unfolded, `portrait` is the inner panel's landscape interface."))


class OrientationRequest(BaseModel):
    """Request body for POST /device/orientation: turn a simulator (#243)."""

    udid: str | None = None
    orientation: Literal["portrait", "pud", "landscape-left", "landscape-right",
                         "face-up", "face-down"] = Field(
        description=(
            "How the device is held: portrait, pud (portrait upside down), landscape-left, "
            "landscape-right, face-up or face-down, as devicectl names them. The app in "
            "front decides whether its interface follows."))


class StandbyRequest(BaseModel):
    """Request body for POST /device/standby: show or hide StandBy (#680)."""

    udid: str | None = None
    show: bool = Field(description=(
        "True to show StandBy, false to hide it. StandBy presents only on the lock screen, "
        "so a show on an unlocked simulator locks it first and says so."))


class RestoreInputRequest(BaseModel):
    """Request body for POST /device/ui/restore-input."""

    udid: str | None = None


class TapElementRequest(BaseModel):
    """Request body for POST /device/ui/tap-element."""

    label: str | None = None
    label_contains: str | None = None
    label_prefix: str | None = None
    identifier: str | None = None
    element_type: str | None = None
    udid: str | None = None
    skip_stability_check: bool = False  # Skip for static elements (tab bars, nav bars)
    source_timeout: float | None = None  # Override WDA /source timeout (1-60s)
    value: str | None = None  # For switches: "0"=off, "1"=on. Skips tap if matched.
    #: Tri-state. `True` always sweeps, `False` never, and unset (the default)
    #: asks the knowledge base and sweeps only on a screen recorded as
    #: `scrollable: true`. Previously defaulted to `True`, which swiped screens
    #: that cannot scroll -- see #274 and `ScreenLandmarks.scrollable`.
    duration: float | None = Field(default=None, gt=0, le=10, allow_inf_nan=False, description=(
        "Hold the touch this many seconds: a long press (#251). Omit for an ordinary "
        "tap. Above an app's long-press threshold -- 0.5s on iOS, ~0.4s on Android "
        "-- so 1.0 is a safe long press."))
    scroll_to_find: bool | None = None
    snapshot_depth: int | None = Field(
        default=None, ge=1, le=50,
        description=(
            "WDA snapshot depth for this read (a physical device, or a simulator "
            "after start_driver). Default 12: deep enough for tab bars, controls "
            "and list rows, and nine times faster than the full walk on a long "
            "list. Pass more if the element is nested deeper."
        ),
    )
    deepen: bool = Field(
        default=True,
        description=(
            "Through WDA, a miss at snapshot_depth (a floor, not a ceiling) looks once "
            "more at the full depth, bounded and only after a quick shallow read (#494). "
            "false keeps the read at exactly snapshot_depth."
        ),
    )
    verify_navigation: bool = Field(
        default=False,
        description=(
            "Check, at the tap, that a documented navigation arrived: when a loaded "
            "knowledge base documents this tap as a leads_to edge from the current "
            "screen, wait for the screen it leads to and report `navigation` (#491). "
            "Costs a screen read before the tap and at least one after. Off by "
            "default: without it, a documented tap that did not register is reported "
            "for free as `previous_tap` on the next miss."
        ),
    )
    navigation_timeout: float | None = Field(
        default=None, gt=0, le=60, allow_inf_nan=False,
        description=(
            "Seconds the navigation check waits for the documented screen, for one "
            "that is slow to arrive. Default: the edge's own `timeout:`, else 3."
        ),
    )
    note_unchanged: bool = Field(
        default=True,
        description=(
            "Capture a frame of the screen before the tap, so that a later miss can "
            "say when the screen has not changed since (`screen_unchanged_since_tap`, "
            "#502). Costs one capture per tap: ~90ms on a simulator, ~60ms on "
            "Android, ~200ms on an iPhone. false skips it for speed-sensitive loops."
        ),
    )
    verify_changed: bool = Field(default=False, description=(
        "Answer whether the tap changed the screen: a frame before the tap and "
        "one 1 s after, compared as a later miss compares them (#502). The answer "
        "carries `screen_changed` -- true, false, or null when a frame could not be "
        "taken -- and `screen_change` with the measured fraction, and a note when "
        "false. Costs ~1.1 s per tap; for taps that must navigate or open "
        "something. A tap meant to change nothing reads false too."))
    include_screen_context: bool = False
    capture_screenshots: bool = False
    settle_delay: float = Field(default=1.0, ge=0, le=10)

    @model_validator(mode="after")
    def check_label_exclusivity(self):
        label_params = [
            p for p in (self.label, self.label_contains, self.label_prefix)
            if p is not None
        ]
        if len(label_params) > 1:
            raise ValueError("Only one of label, label_contains, or label_prefix may be provided")
        return self


class SwipeRequest(BaseModel):
    """Request body for POST /device/ui/swipe."""

    start_x: float
    start_y: float
    end_x: float
    end_y: float
    duration: float = 0.5
    udid: str | None = None
    press: float = Field(default=0.0, ge=0, le=10, allow_inf_nan=False, description=(
        "Hold the finger down at the start this many seconds before moving: a "
        "press-then-drag, for drag-and-drop, reordering a row by its handle, or "
        "moving an icon or a pin. 0, the default, is an ordinary swipe. Not on idb."))
    hold: float = Field(default=0.0, ge=0, le=10, allow_inf_nan=False, description=(
        "Rest the finger still at the end this many seconds before lifting: with "
        "`press`, a drag held at the screen edge turns the page under it (an icon "
        "to another home-screen page); alone, a scroll that stops where the finger "
        "does instead of flinging on. 0, the default, lifts at once. Not on idb."))
    edge: Literal["left", "right", "top", "bottom"] | None = Field(default=None, description=(
        "A swipe from this screen edge, which the system takes: back from the left, "
        "home from the bottom, Control Centre or the notification shade from the top "
        "(#251). The swipe must start at the edge -- within 3% of the screen across "
        "that axis. On a simulator it needs sim-bridge, the default backend, which "
        "flags the touch as an edge swipe; idb, or WDA after start_driver, answers 400. "
        "Physical iPhones and Android need no flag."))


class GestureRequest(BaseModel):
    """Request body for POST /device/ui/gesture (#252).

    Centred on `x`/`y`, or on the element `label` or `identifier` names -- one
    of the two. Which other fields apply depends on `type`; the rest are
    ignored.
    """

    type: Literal["pinch", "rotate", "pan", "double_tap", "two_finger_tap"]
    x: float | None = Field(default=None, allow_inf_nan=False)
    y: float | None = Field(default=None, allow_inf_nan=False)
    label: str | None = None
    identifier: str | None = None
    element_type: str | None = None
    scale: float | None = Field(default=None, gt=0, allow_inf_nan=False, description=(
        "pinch: end separation over start separation, as a pinch recogniser "
        "reports it. Above 1 spreads the fingers (zoom in), below 1 squeezes."))
    degrees: float | None = Field(default=None, ge=-3600, le=3600, allow_inf_nan=False,
                                  description="rotate: how far to turn, positive clockwise.")
    dx: float | None = Field(default=None, allow_inf_nan=False,
                             description=(
                                 "pan: how far to move right, in the screen's coordinates "
                                 "(points on iOS, pixels on Android)."))
    dy: float | None = Field(default=None, allow_inf_nan=False,
                             description=(
                                 "pan: how far to move down, in the screen's coordinates "
                                 "(points on iOS, pixels on Android)."))
    distance: float | None = Field(default=None, gt=0, allow_inf_nan=False, description=(
        "pinch: separation at the narrow end (default 60). rotate: radius "
        "(default 80). pan, two_finger_tap: separation of the fingers (default 40)."))
    angle: float | None = Field(default=None, allow_inf_nan=False, description=(
        "pinch: the line the fingers move along, in degrees from horizontal. "
        "rotate: where the fingers start, likewise."))
    duration: float | None = Field(default=None, gt=0, le=10, description=(
        "pinch, rotate, pan: seconds from touch-down to lift (default 0.6)."))
    count: int | None = Field(default=None, ge=1, le=10, description=(
        "double_tap: taps (default 2; 3 is a triple tap). two_finger_tap: "
        "taps (default 1)."))
    interval: float | None = Field(default=None, gt=0, le=1, description=(
        "double_tap, two_finger_tap: seconds between taps (default 0.08, inside "
        "the double-tap interval)."))
    udid: str | None = None


class WebContentRequest(BaseModel):
    """Request body for POST /device/ui/web-content."""

    udid: str | None = None
    bundle_id: str | None = None
    """Which connected app to read. Optional when only one app is connected to
    the Web Inspector, which is the usual case."""


class EvaluateWebJsRequest(BaseModel):
    """Request body for POST /device/ui/web-js (#713)."""

    script: str = Field(min_length=1, max_length=100_000, description=(
        "JavaScript to run in the page. Its value is the value of the last "
        "expression statement, as in a console; a Promise is awaited."))
    udid: str | None = None
    bundle_id: str | None = None
    """The app whose page to run in, as get_web_content names it."""
    page_id: int | None = None
    """The page, as get_web_content lists it under `pages`. Optional when one
    page is on screen."""
    timeout: float = Field(default=10.0, gt=0, le=60, description=(
        "Seconds the script, and a Promise it returns, have to finish."))


class WebConsoleRequest(BaseModel):
    """Request body for POST /device/ui/web-console (#714)."""

    udid: str | None = None
    bundle_id: str | None = None
    """The app whose page to read, as get_web_content names it."""
    page_id: int | None = None
    """The page, as get_web_content lists it under `pages`. Optional when one
    page is on screen."""
    levels: list[str] | None = None
    """Only messages at these levels: log, info, debug, warning, error."""
    timeout: float = Field(default=10.0, gt=0, le=60)


class ScrollToElementRequest(BaseModel):
    """Request body for POST /device/ui/scroll-to-element."""

    label: str | None = None
    identifier: str | None = None
    udid: str | None = None
    max_swipes: int | None = Field(default=None, ge=1, le=50, description=(
        "Swipe budget. Default 10 on iOS, whose swipes cover about 17 rows, and "
        "30 on Android, whose cover about 7.5 (#232); an Android direction also "
        "stops at the list's end."))
    snapshot_depth: int | None = Field(
        default=None, ge=1, le=50,
        description=(
            "WDA snapshot depth for the sweep's reads. Default 12 through WDA, as "
            "for tap_element; pass more if the element is nested deeper."
        ),
    )
    deepen: bool = Field(
        default=True,
        description=(
            "Through WDA, a miss at snapshot_depth (a floor, not a ceiling) looks once "
            "more at the full depth, bounded and only after a quick shallow read (#494). "
            "false keeps the read at exactly snapshot_depth."
        ),
    )

    @model_validator(mode="after")
    def check_target(self):
        if not self.label and not self.identifier:
            raise ValueError("Either label or identifier is required")
        return self


class TypeTextRequest(BaseModel):
    """Request body for POST /device/ui/type."""

    text: str
    snapshot_depth: int | None = Field(
        default=None, ge=1, le=50,
        description=(
            "WDA snapshot depth for the field lookup (a physical device, or a "
            "simulator after start_driver). Default: the full depth, 25. Pass "
            "less to make the read faster on a long list (#470)."
        ),
    )
    udid: str | None = None
    label: str | None = None
    identifier: str | None = None
    """Which field to type into. Naming one makes the call verify itself: the
    field is located, tapped and read back afterwards. Without one the text goes
    wherever the keyboard is pointed, and whether that was anywhere cannot be
    known."""

    include_screen_context: bool = False
    capture_screenshots: bool = False
    settle_delay: float = Field(default=1.0, ge=0, le=10)


    @model_validator(mode="after")
    def check_selectors(self) -> TypeTextRequest:
        # An empty string is falsy, so it would slip past the targeting check
        # and type untargeted -- the caller having asked for the opposite.
        for name in ("label", "identifier"):
            value = getattr(self, name)
            if value is not None and not value.strip():
                raise ValueError(f"{name} cannot be blank")
        return self

class ToolSiteInfo(BaseModel):
    """One place a tool is installed, and what quern uses it for."""

    name: str
    role: str
    available: bool
    version: str | None = None
    path: str | None = None
    source: str = "unknown"
    detail: str | None = None
    volatile_path: bool = False
    requested: bool | None = None
    required_by: list[str] = Field(default_factory=list)
    upgrade_note: str | None = None
    diagnostic: str | None = None
    """Something the tool complained about while still answering correctly."""


class ToolSitesResponse(BaseModel):
    """Every install site quern uses.

    Authenticated: `path` exposes account names and filesystem layout, which is
    why this is not on the public /tools endpoint beside the availability flags.
    """

    sites: list[ToolSiteInfo]


class WaitSettledRequest(BaseModel):
    """Request body for POST /device/ui/wait-settled."""

    udid: str | None = None
    timeout: float = Field(default=10.0, gt=0, le=120)


class ClearTextRequest(BaseModel):
    """Request body for POST /device/ui/clear."""

    snapshot_depth: int | None = Field(
        default=None, ge=1, le=50,
        description=(
            "WDA snapshot depth for the field lookup (a physical device, or a "
            "simulator after start_driver). Default: the full depth, 25. Pass "
            "less to make the read faster on a long list (#470)."
        ),
    )
    udid: str | None = None
    label: str | None = None
    identifier: str | None = None
    """Which field to clear. Needed on any screen with more than one: without a
    selector the first field holding a value is chosen, which on a sign-in form
    is the email field rather than the password one you just tapped."""


class PressButtonRequest(BaseModel):
    """Request body for POST /device/ui/press."""

    button: str
    udid: str | None = None


class SetLocationRequest(BaseModel):
    """Request body for POST /device/location."""

    #: Bounded, so a coordinate off the globe is refused here rather than
    #: handed to simctl or the emulator console to fail -- or not -- in its own
    #: way. Both answered `ok` for latitude 91 (F29).
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    udid: str | None = None


class OpenUrlRequest(BaseModel):
    """Request body for POST /device/open-url."""

    url: str
    udid: str | None = None
    bundle_id: str | None = None
    #: Android only: deliver to `bundle_id` instead of the system's routing.
    direct: bool = False
    include_screen_context: bool = False
    capture_screenshots: bool = False
    settle_delay: float = Field(default=1.0, ge=0, le=10)


class GrantPermissionRequest(BaseModel):
    """Request body for POST /device/permission."""

    bundle_id: str
    permission: str
    udid: str | None = None


class SetLocaleRequest(BaseModel):
    """Request body for POST /device/locale."""

    lang: str
    country: str = ""
    udid: str | None = None


class SetSimulatorAppearanceRequest(BaseModel):
    """Request body for POST /device/appearance (#811). Each field left out is
    left as it is; "default" restores a stock simulator's value."""

    appearance: Literal["light", "dark", "default"] | None = None
    text_size: Literal[
        "extra-small", "small", "medium", "large", "extra-large", "extra-extra-large",
        "extra-extra-extra-large", "accessibility-medium", "accessibility-large",
        "accessibility-extra-large", "accessibility-extra-extra-large",
        "accessibility-extra-extra-extra-large", "default"] | None = None
    increase_contrast: Literal["on", "off", "default"] | None = None
    reduce_motion: Literal["on", "off", "default"] | None = None
    udid: str | None = None


class SetSimulatorSettingRequest(BaseModel):
    """Request body for POST /device/settings."""

    name: str = Field(min_length=1)
    value: Literal["on", "off"]
    #: Allow rebooting a booted simulator to apply the change. A reboot ends
    #: whatever app is running, so it is never done without this.
    reboot: bool = False
    udid: str | None = None


class SetHardwareKeyboardRequest(BaseModel):
    """Request body for POST /device/keyboard."""

    enabled: bool
    udid: str | None = None


class SetFontScaleRequest(BaseModel):
    """Request body for POST /device/font-scale."""

    scale: float
    udid: str | None = None


class SetDisplayDensityRequest(BaseModel):
    """Request body for POST /device/display-density."""

    dpi: int | None = None  # None = reset to default
    udid: str | None = None


class WaitCondition(str, enum.Enum):
    """Condition to wait for when polling an element."""

    EXISTS = "exists"
    NOT_EXISTS = "not_exists"
    VISIBLE = "visible"
    ENABLED = "enabled"
    DISABLED = "disabled"
    VALUE_EQUALS = "value_equals"
    VALUE_CONTAINS = "value_contains"


class WaitForElementRequest(BaseModel):
    """Request body for POST /device/ui/wait-for-element."""

    label: str | None = None
    label_contains: str | None = None
    label_prefix: str | None = None
    identifier: str | None = None
    element_type: str | None = Field(default=None, alias="type")
    condition: WaitCondition
    value: str | None = None  # Required for value_* conditions
    timeout: float = Field(default=10, ge=0, le=60)  # ge=0 allows instant checks
    interval: float = Field(default=0.5, ge=0.1, le=5)
    udid: str | None = None
    mode: str | None = None  # "flat" for custom companion flat mode
    snapshot_depth: int | None = Field(
        default=None, ge=1, le=50,
        description=(
            "WDA snapshot depth for this read (a physical device, or a simulator "
            "after start_driver). Default 12: deep enough for tab bars, controls "
            "and list rows, and nine times faster than the full walk on a long "
            "list. Pass more if the element is nested deeper."
        ),
    )
    deepen: bool = Field(
        default=True,
        description=(
            "Through WDA, a miss at snapshot_depth (a floor, not a ceiling) looks once "
            "more at the full depth, bounded and only after a quick shallow read (#494). "
            "false keeps the read at exactly snapshot_depth."
        ),
    )

    @model_validator(mode="after")
    def check_label_exclusivity(self):
        label_params = [
            p for p in (self.label, self.label_contains, self.label_prefix)
            if p is not None
        ]
        if len(label_params) > 1:
            raise ValueError("Only one of label, label_contains, or label_prefix may be provided")
        return self


# ---------------------------------------------------------------------------
# Device pool models (Phase 4b)
# ---------------------------------------------------------------------------


class DevicePoolEntry(BaseModel):
    """Single device in the pool."""

    udid: str
    name: str
    state: DeviceState
    device_type: DeviceType
    os_version: str
    runtime: str
    device_family: str = ""  # "iPhone", "iPad", "Apple Watch", "Apple TV", or ""
    model: str = ""  # as DeviceInfo.model: what the device is, whatever it is called
    avd_name: str = ""  # as DeviceInfo.avd_name
    ca_install: str = ""  # as DeviceInfo.ca_install

    last_used: datetime
    is_available: bool


class DevicePoolState(BaseModel):
    """Complete pool state for persistence."""

    version: str = "1.0"
    updated_at: datetime
    devices: dict[str, DevicePoolEntry]


# ---------------------------------------------------------------------------
# Resolution protocol models (Phase 4b-gamma)
# ---------------------------------------------------------------------------


#: iOS or Android (#582). With no ``platform_source`` (or "request") it
#: restricts the pick; with one -- "knowledge_base", "project", what the MCP
#: read it from -- it is a default the request's own matches can override.
#: See `server/device/platform.py`.
Platform = Literal["ios", "android"]
#: Where a platform came from: "request" (or none) restricts; the others are
#: the MCP's reading of the agent's project, and make it a default.
PlatformSource = Literal["request", "knowledge_base", "project"]


class ResolveDeviceRequest(BaseModel):
    """Request body for POST /api/v1/devices/resolve."""

    udid: str | None = None
    name: str | None = None
    os_version: str | None = None
    device_family: str | None = None
    #: None: a simulator, unless a platform says Android -- see PlatformChoice.
    device_type: str | None = None
    auto_boot: bool = True
    platform: Platform | None = None
    platform_source: PlatformSource | None = None


class EnsureDevicesRequest(BaseModel):
    """Request body for POST /api/v1/devices/ensure."""

    count: int = Field(ge=1, le=10)
    name: str | None = None
    os_version: str | None = None
    device_family: str | None = None
    device_type: str | None = None
    auto_boot: bool = True
    platform: Platform | None = None
    platform_source: PlatformSource | None = None


# ---------------------------------------------------------------------------
# Certificate management models (Phase 2 cert verification)
# ---------------------------------------------------------------------------


class WifiProxyNetworkConfig(BaseModel):
    """Proxy config recorded for a single Wi-Fi network (keyed by SSID)."""

    proxy_host: str
    proxy_port: int
    client_ip: str | None = None
    set_at: str | None = None


class DeviceCertState(BaseModel):
    """State of mitmproxy CA certificate installation for a device."""

    #: Optional, because a writer that does not know the name omits it.
    #:
    #: Required until 0.18.1, which made a recorded Wi-Fi proxy config
    #: invisible. `record_device_proxy_config` writes the config and nothing
    #: else -- it has no device name to hand -- so building this model raised,
    #: `_get_proxy_status` caught it, and the device vanished from `cert_setup`
    #: entirely. Everything that record exists to feed went with it:
    #: `wifi_proxy_stale`, `active_wifi_network`, and the host/port/client_ip a
    #: user set up by hand. The only trace was a log line calling the entry
    #: "invalid stored fields", which points at corruption rather than at a
    #: field nobody wrote.
    #:
    #: It also contradicted the rule 4b7bbf0 established on the write side:
    #: omit a name you do not know rather than assert "Unknown Device". This is
    #: the read side catching up.
    name: str | None = None
    cert_installed: bool = False
    fingerprint: str | None = None
    installed_at: str | None = None  # ISO 8601 timestamp
    verified_at: str | None = None  # Last SQLite check timestamp
    # Per-network proxy config (keyed by SSID)
    wifi_proxy_configs: dict[str, WifiProxyNetworkConfig] | None = None
    # Computed at read time
    wifi_proxy_stale: bool = False
    active_wifi_network: str | None = None  # SSID whose config is currently active
    #: Recorded as installed, but the device does not currently trust the CA.
    #:
    #: The usual cause is an erase: it recreates the TrustStore empty and leaves
    #: this record untouched, so `cert_installed` keeps saying true. A field
    #: report had one 10.5 hours out of date, read `cert_installed: true`, and
    #: reasonably moved on -- then spent the next hour concluding that staging
    #: authentication was down, because every HTTPS request from that simulator
    #: failed with nothing pointing at the proxy.
    #:
    #: Only ever set for a device that was actually checked and found wanting.
    #: A shutdown simulator is not checked, and absence of this flag therefore
    #: means "not contradicted" rather than "verified".
    cert_trust_stale: bool = False


class CertStatusResponse(BaseModel):
    """Response from GET /api/v1/proxy/cert/status."""

    cert_exists: bool
    cert_path: str
    fingerprint: str | None = None
    devices: dict[str, DeviceCertState] = Field(default_factory=dict)


class CertVerifyRequest(BaseModel):
    """Request body for POST /api/v1/proxy/cert/verify."""

    udid: str | None = None  # If None, verify all simulators (booted + shutdown)
    state: str | None = "booted"  # "booted", "shutdown", or None for all
    device_type: str | None = "simulator"  # "simulator", "device", or None for all


class DeviceCertInstallStatus(BaseModel):
    """Installation status for a single device."""

    udid: str
    name: str
    cert_installed: bool
    fingerprint: str | None = None
    verified_at: str  # ISO 8601 timestamp
    status: str = "unknown"  # "installed", "not_installed", "never_booted", "error"


class CertVerifyResponse(BaseModel):
    """Response from POST /api/v1/proxy/cert/verify."""

    verified: bool
    devices: list[DeviceCertInstallStatus]
    erased_devices: list[str] = Field(default_factory=list)  # UDIDs where erase was detected


class CertInstallRequest(BaseModel):
    """Request body for POST /api/v1/proxy/cert/install."""

    udid: str | None = None  # If None, install on all booted devices
    force: bool = False  # Force reinstall even if already installed


# ---------------------------------------------------------------------------
# Simulator logging models
# ---------------------------------------------------------------------------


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


# ---------------------------------------------------------------------------
# Host oslog streaming models
# ---------------------------------------------------------------------------


class StartOslogRequest(BaseModel):
    """Request body for POST /api/v1/logs/oslog/start."""

    subsystem: str | None = None
    process: str | None = None


class PreviewStartRequest(BaseModel):
    """Request body for POST /api/v1/device/preview/start."""

    udid: str | None = None


class PreviewStopRequest(BaseModel):
    """Request body for POST /api/v1/device/preview/stop."""

    udid: str | None = None


class SetupWdaRequest(BaseModel):
    """Request body for POST /api/v1/device/wda/setup."""

    udid: str
    team_id: str | None = None
    force: bool = False


class StartDriverRequest(BaseModel):
    """Request body for POST /api/v1/device/wda/start."""

    udid: str


class StopDriverRequest(BaseModel):
    """Request body for POST /api/v1/device/wda/stop."""

    udid: str


# ---------------------------------------------------------------------------
# App state checkpoint + plist models
# ---------------------------------------------------------------------------


class SaveAppStateRequest(BaseModel):
    """Request body for POST /api/v1/device/app/state/save."""

    bundle_id: str
    label: str
    description: str | None = None
    udid: str | None = None
    include_keychain: bool = False


class RestoreAppStateRequest(BaseModel):
    """Request body for POST /api/v1/device/app/state/restore."""

    bundle_id: str
    label: str
    udid: str | None = None
    include_keychain: bool | None = None


class ReadAppPlistRequest(BaseModel):
    """Request body for GET /api/v1/device/app/state/plist (query params only)."""

    bundle_id: str
    container: str
    plist_path: str
    key: str | None = None
    udid: str | None = None


#: A value the plist tools can store. Strict, so `true` stays a boolean and
#: `"1"` stays a string rather than being coerced to the other's type.
PlistScalar = StrictBool | StrictInt | StrictFloat | StrictStr


class SetAppPlistValueRequest(BaseModel):
    """Request body for POST /api/v1/device/app/state/plist."""

    bundle_id: str
    container: str
    plist_path: str
    key: str
    #: Scalars only, each kept as its own type. `object` let a list or null
    #: through to be stored as its Python repr -- "[1, 2]", "None" -- with a
    #: 200, which is a failure that reads as success.
    value: PlistScalar
    udid: str | None = None


class SetAppPlistValuesRequest(BaseModel):
    """Request body for POST /api/v1/device/app/state/plist/batch."""

    bundle_id: str
    container: str
    plist_path: str
    values: dict[str, PlistScalar]
    udid: str | None = None


class StartPlistWatchRequest(BaseModel):
    """Request body for POST /api/v1/device/app/state/plist/watch/start."""

    bundle_id: str
    container: str
    plist_path: str
    udid: str | None = None
    poll_interval: float = Field(default=1.0, ge=0.2, le=30.0)
    ignore_prefixes: list[str] = Field(default_factory=list)


class StopPlistWatchRequest(BaseModel):
    """Request body for POST /api/v1/device/app/state/plist/watch/stop."""

    bundle_id: str
    container: str
    plist_path: str
    udid: str | None = None


class PlistWatchTarget(BaseModel):
    """A single plist to watch."""

    container: str
    plist_path: str
    ignore_prefixes: list[str] = Field(default_factory=list)


class ConfigurePlistWatchRequest(BaseModel):
    """Request body for POST /api/v1/device/app/state/plist/watch/configure."""

    bundle_id: str
    watches: list[PlistWatchTarget]


class ClearPlistWatchConfigRequest(BaseModel):
    """Request body for DELETE /api/v1/device/app/state/plist/watch/configure."""

    bundle_id: str


class DeleteAppPlistKeyRequest(BaseModel):
    """Request body for DELETE /api/v1/device/app/state/plist/key."""

    bundle_id: str
    container: str
    plist_path: str
    key: str
    udid: str | None = None
