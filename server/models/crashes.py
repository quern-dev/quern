"""Crash reports, their symbols, and crash pull/clear requests."""

from __future__ import annotations

from datetime import date, datetime
from typing import Literal

from pydantic import (
    BaseModel,
    Field,
)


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
