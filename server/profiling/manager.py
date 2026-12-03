"""Profiles: one xctrace recording per device, summarised and kept on disk (#245).

A profile's life: started (xctrace launches the app and records), then either
its time limit ends it or `stop` sends SIGINT, then xctrace saves the trace,
then quern exports the tables it summarises. The trace stays for download
until the disk budget needs its room.

**xctrace outlives the server on purpose.** It saves for 13 s or more, and
`quern stop` kills the server about 5 s after asking, so a shutdown that
waited for it would lose the trace instead. xctrace runs in its own session
with its own time limit; the server only stops watching it, and the next
server re-adopts it by pid -- confirmed by its command line, never the pid
alone -- or, if it has finished meanwhile, summarises what it left.

**What xctrace says decides the state, not what is on disk.** Its bundle
exists from the moment recording starts, so a trace directory proves
nothing; "Output file saved as" in its output is what says the trace is
whole. And "Saving output file" means it is no longer recording, so it is
not signalled again: a second SIGINT into a save is a risk nobody measured.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
import uuid
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Unpack

from server import config as config_mod
from server.device.ios._xcode import needs_xcode, xcode_available
from server.profiling import android as ad
from server.profiling import symbols
from server.profiling import xctrace as xt
from server.profiling.trace_processor import TraceProcessor
from server.sources.symbolicate import Runner, SymbolFinder

logger = logging.getLogger(__name__)

TIME_LIMIT_DEFAULT_S = 30
TIME_LIMIT_MAX_S = 300
#: A windowed profile keeps only its last window_s to 2 x window_s seconds,
#: so its trace stays small and it may record far longer (#616).
WINDOWED_TIME_LIMIT_MAX_S = 1800
WINDOW_MIN_S, WINDOW_MAX_S = 5, 60
#: Until xctrace says it is recording. Launching on a device measured about
#: 4 s, and a device xctrace thinks is offline takes 30 s to say so.
START_TIMEOUT_S = 90.0
#: For the CoreDevice warm-up before a physical device. It is one devicectl
#: call, measured 0.35-0.8 s from cold; one that does not answer must not hold
#: the device's profile slot with it.
WARM_UP_TIMEOUT_S = 20.0
#: From the end of recording to a saved trace. Measured 13 s for 30 s of Time
#: Profiler on an iPhone 11; Animation Hitches traces are ten times larger.
FINALIZE_TIMEOUT_S = 180.0
#: One table's export. Measured 26 s for a table of a 192 MB trace.
EXPORT_TIMEOUT_S = 120.0
#: Allocations List is every allocation still live at the stop, with its
#: stack: measured 206 MB of XML in 62 s for 40 s recorded on a simulator, so
#: a memory profile's 120 s could take several minutes.
LEAK_STACKS_TIMEOUT_S = 600.0
LEAK_STACKS_FILE = "leak-stacks.json"
LEAK_STACKS_KEYS = {"app_binary", "leaks", "matched", "unmatched", "types"}
EXPORT_CHUNK = 1 << 20
#: Exports a summary can run: the table of contents and four tables.
EXPORTS_MAX = 5
#: How long stop() waits for the summary before answering 504 ("ask again
#: with get_profile"). Below the ~300 s a client's request waits for headers,
#: so the caller gets that answer instead of a dropped connection.
STOP_WAIT_S = 240.0
#: Hangs and hitches listed in a summary; the count says how many there were.
LIST_LIMIT = 50
#: Leaked types, and categories of memory kept and churned, in a memory
#: profile's summary (#616); the counts say how many there were.
MEMORY_LIST_LIMIT = 20
#: What a memory profile reads, beyond the tables: (track, detail, parser).
MEMORY_DETAILS = {
    "allocations": ("Allocations", "Statistics", xt.parse_allocation_stats),
    "leaks": ("Leaks", "Leaks", xt.parse_leaks),
}
OPTIONS_FILE = "recording-options.json"
#: Hangs triage reads in detail (longest first), and how many of those get
#: their main thread's stack -- each a further `xctrace show`, ~1 s.
TRIAGE_LIMIT = 10
TRIAGE_STACKS = 3
#: triage and the potential-hangs table place a hang at the same start
#: (measured, to the millisecond); this much apart is the same hang.
TRIAGE_MATCH_S = 0.05
#: How long an Android profile's summary waits for trace_processor still
#: downloading before it says what the device reported instead.
TP_WAIT_S = 30.0

ACTIVE = ("recording", "finalizing")
STATE_FILE = "profiles.json"
ID = re.compile(r"^prof_[0-9a-f]{12}$")


@dataclass
class _Naming:
    """One summary's naming of a stripped build's frames: the dSYM it was
    given, the namer once the app's image is known, and every bare address
    seen, named or not."""

    dsym_path: str | None
    namer: symbols.Namer | None = None
    bare: set[int] = field(default_factory=set)
    error: str = ""


class ProfileError(Exception):
    """A request about a profile that cannot be carried out; `status` is the
    HTTP status it should answer with."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


def _bare_app_frames(result: dict) -> bool:
    """Whether kept leak stacks have an app frame xctrace left unnamed."""
    return any(f["binary"] == result.get("app_binary") and symbols.is_bare(f["function"])
               for t in result.get("types", ()) for s in t["stacks"] for f in s["frames"])


def _now() -> str:
    return datetime.now(UTC).isoformat()



def _recorded_s(profile: Profile, recording_at: str | None = None) -> float | None:
    """How long the profile ran: from when it was recording (else its start)
    to its end, but never past its time limit -- one finished by a later
    server ended long before it was read. One nobody stopped was to run its
    whole limit: perfetto ending sooner by itself (a `perfetto --stop` from
    another shell, a crash) ends it near the trace's end, which would hide
    the cut (CodeRabbit)."""
    if profile.stop_reason == "time_limit":
        return float(profile.time_limit_s)
    try:
        span = (datetime.fromisoformat(profile.ended_at or "")
                - datetime.fromisoformat(recording_at or profile.started_at)).total_seconds()
    except ValueError:
        return None
    return min(span, profile.time_limit_s) if span > 0 else None

def window_summary(window_s: int, kept_s: float | None) -> dict:
    """What a flight-recorder profile kept, said where its times are read.
    Measured (Xcode 27.2, simulator, 30 s recordings): windows of 5 and 10 s
    kept 9.8 and 17.2 s, ending at the stop, and the trace's times start
    again from zero at the oldest part kept."""
    return {"window_s": window_s, "kept_s": kept_s,
            "note": (f"Only the end of the recording was kept: xctrace keeps the last "
                     f"{window_s} to {2 * window_s} s before the stop. Every start_s here, "
                     "and query_profile's time_start_s, counts from the start of what was "
                     "kept, not from the start of the recording.")}


def _root() -> Path:
    # Read at call time, so QUERN_STATE_DIR set by a test applies.
    return config_mod.CONFIG_DIR / "profiles"


@dataclass
class Profile:
    id: str
    udid: str
    #: The identifier xctrace's --device takes: the simulator's UDID, or a
    #: physical device's hardware UDID; an Android device's serial.
    device: str
    platform: str                     # "simulator", "device" or "android"
    bundle_id: str
    preset: str
    time_limit_s: int
    started_at: str
    principal: str = "owner"
    state: str = "recording"
    pid: int | None = None
    ended_at: str | None = None
    #: Why recording ended: "time_limit", "stopped", "session_ended",
    #: "server_restart" (finished while no server watched), or "killed".
    stop_reason: str | None = None
    error: str | None = None
    #: The pid xctrace attached to, for a profile of an app already running
    #: (`--attach`, simulators only); None when xctrace launched it.
    attached_pid: int | None = None
    #: Set for a flight-recorder profile (`xctrace record --window`): only the
    #: end of the recording is kept. None in records written before #616.
    window_s: int | None = None
    #: The names of the variables set for the launched app (`--env`). Their
    #: values are not kept: one may be a token, and the record is shown.
    env_names: list[str] | None = None
    #: The values, for the launch only: never written to the record.
    env: dict[str, str] | None = field(default=None, repr=False)
    #: Where the app's dSYM is, for a stripped build's frames (#616 item 4).
    dsym_path: str | None = None
    proc: asyncio.subprocess.Process | None = field(default=None, repr=False)
    done: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    task: asyncio.Task | None = field(default=None, repr=False)
    #: Downloads in progress: eviction leaves the profile alone meanwhile.
    readers: int = field(default=0, repr=False)

    @property
    def dir(self) -> Path:
        return _root() / self.id

    @property
    def android(self) -> bool:
        return self.platform == "android"

    @property
    def trace(self) -> Path:
        # perfetto writes one file; xctrace a bundle (a directory).
        return self.dir / ("profile.pftrace" if self.android else "profile.trace")

    @property
    def log(self) -> Path:
        return self.dir / ("perfetto.log" if self.android else "xctrace.log")

    @property
    def start_file(self) -> Path:
        """An Android profile's reading of the app when it began: what the
        summary measures CPU and frames from without trace_processor."""
        return self.dir / "start.json"

    @property
    def summary_file(self) -> Path:
        return self.dir / "summary.json"

    def record(self) -> dict:
        return {k: getattr(self, k) for k in (
            "id", "udid", "device", "platform", "bundle_id", "preset", "time_limit_s",
            "started_at", "principal", "state", "pid", "ended_at", "stop_reason", "error",
            "window_s", "env_names", "attached_pid", "dsym_path")}

    def log_text(self) -> str:
        try:
            return self.log.read_text(errors="replace")
        except OSError:
            return ""

    def saving(self) -> bool:
        """xctrace has stopped recording and is writing the trace. perfetto
        writes as it records, so an Android profile never is."""
        return not self.android and any(m in self.log_text() for m in xt.SAVING_MARKERS)

    def summary(self) -> dict | None:
        try:
            return json.loads(self.summary_file.read_text())
        except (OSError, ValueError):
            return None

    def view(self) -> dict:
        state = self.state
        if state == "recording" and self.saving():
            state = "finalizing"          # xctrace said so; the watch has not seen it exit yet
        if self.android:
            template = "perfetto"
            files = (("summary.json", self.summary_file), ("perfetto.log", self.log),
                     ("profile.pftrace", self.trace))
        else:
            preset = xt.PRESETS.get(self.preset)
            template = preset.template if preset else None
            files = (("summary.json", self.summary_file), ("xctrace.log", self.log),
                     ("profile.trace.zip", self.trace))
        return {
            **{k: v for k, v in self.record().items() if k not in ("principal", "pid", "device")},
            "state": state,
            "template": template,
            "bytes": _size(self.dir),
            "summary": self.summary() if self.state not in ACTIVE else None,
            # The trace is offered only once it is known whole.
            "files": [name for name, path in files
                      if path.exists() and (name not in ("profile.trace.zip", "profile.pftrace")
                                            or self.state == "finished")],
        }


def _size(path: Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            with contextlib.suppress(OSError):
                total += os.lstat(os.path.join(root, name)).st_size
    return total


def _tail(path: Path, lines: int = 6) -> str:
    try:
        text = path.read_text(errors="replace")
    except OSError:
        return ""
    return " / ".join(ln.strip() for ln in text.splitlines()[-lines:] if ln.strip())


def _command_of(pid: int) -> str | None:
    """`ps`'s command line for `pid`: "" when there is no such process, and
    None when ps could not be asked -- not the same answer, so not the same
    value.

    `-ww`, for the whole line: procps cuts it to 80 columns when its output is
    not a terminal, which drops the --output path the match depends on (the
    Linux CI job caught it; macOS ps does not cut)."""
    try:
        r = subprocess.run(["ps", "-ww", "-p", str(pid), "-o", "command="],
                           capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode == 0:
        return r.stdout.strip()
    # ps exits 1, printing nothing, for a pid that is not running.
    return "" if r.returncode == 1 and not r.stdout.strip() and not r.stderr.strip() else None


def _records_into(command: str | None, trace: Path) -> bool:
    """Whether `command` is an xctrace recording into exactly `trace`, so a
    reused pid never passes for the profile's process."""
    return bool(command) and "xctrace" in command and f" --output {trace} " in f" {command} "



#: How to ask a smaller question of a trace (#616).
NARROW = ("Narrow it: a time window (time_start_s, duration_s), filters or minimum_values, "
          "and for a call tree max_depth, min_weight_percent, or functions such as "
          "hide-system-libraries.")
# For a query xctrace was too slow over: only what xctrace itself is asked
# changes its work. max_depth and min_weight_percent cut the answer after it
# returns, so retrying with them would time out the same way.
NARROW_SLOW = ("Ask xctrace for less: a time window (time_start_s, duration_s), filters or "
               "minimum_values, or functions such as hide-system-libraries. max_depth and "
               "min_weight_percent cut the answer afterwards, so they would not make it faster.")


def _why(e: BaseException) -> str:
    """An exception in words; a timeout's own str() is empty."""
    if isinstance(e, TimeoutError):
        return f"xctrace did not answer within {EXPORT_TIMEOUT_S:.0f} s"
    return str(e) or type(e).__name__

class ProfileManager:
    def __init__(self, xctrace: tuple[str, ...] = ("xcrun", "xctrace"),
                 warm_up: Callable[[str], Awaitable[None]] | None = None,
                 settings: Callable[[], dict] = config_mod.profile_settings,
                 adb: ad.Runner | None = None,
                 trace_processor: TraceProcessor | None = None,
                 logged_hangs: Callable[[str, str, str, str, float],
                                        Awaitable[tuple[list[dict] | None, str | None]]]
                 | None = None) -> None:
        self.xctrace = xctrace
        #: Runs adb for Android profiles (`android.adb_runner`); None where
        #: this server cannot.
        self.adb = adb
        self.trace_processor = trace_processor or TraceProcessor()
        #: InputDispatcher's hang reports from the crash buffer, for an
        #: Android summary without trace_processor: (serial, package, from,
        #: to) -> (hangs, or None and why there are none to read).
        self.logged_hangs = logged_hangs
        #: Called before recording a physical device: CoreDevice's tunnel is
        #: up only while something holds it, and xctrace waits for it instead
        #: of asking ("Waiting for device to boot", then a timeout).
        self.warm_up = warm_up
        self.settings = settings
        #: Finds a stripped build's dSYM by UUID (#614's lookup), and runs
        #: atos and mdfind: tests inject the runner.
        self.symbol_finder: SymbolFinder | None = SymbolFinder()
        self.symbol_run: Runner | None = None
        self._profiles: dict[str, Profile] = {}
        #: An Android profile's perfetto session, one per profile.
        self._devices: dict[str, ad.Device] = {}
        #: One leak_stacks read at a time per profile: a second waits for the
        #: first's answer rather than exporting the same slow detail again.
        self._leak_locks: dict[str, asyncio.Lock] = {}
        #: udid -> profile id, taken before any await so two starts cannot both pass.
        self._active: dict[str, str] = {}
        self._save_lock = asyncio.Lock()

    # -- reading ---------------------------------------------------------------

    def list(self) -> list[Profile]:
        return sorted(self._profiles.values(), key=lambda p: p.started_at)

    def get(self, profile_id: str) -> Profile:
        try:
            return self._profiles[profile_id]
        except KeyError:
            raise ProfileError(f"no profile {profile_id!r}", 404) from None

    # -- starting --------------------------------------------------------------

    async def start(self, *, udid: str, platform: str, device: str, bundle_id: str,
                    preset: str, time_limit_s: int, principal: str = "owner",
                    window_s: int | None = None, env: dict[str, str] | None = None,
                    warm_up: Callable[[str], Awaitable[None]] | None = None,
                    attach: bool = False,
                    find_pid: Callable[[str, str], Awaitable[int | None]] | None = None,
                    dsym_path: str | None = None,
                    ) -> tuple[Profile, dict]:
        """Start recording; returns the profile and what was done to make room."""
        presets = ad.PRESETS if platform == "android" else xt.PRESETS
        chosen = presets.get(preset)
        if chosen is None:
            raise ProfileError(f"the {preset!r} preset is not available on "
                               f"{'Android' if platform == 'android' else 'iOS'}; one of "
                               f"{', '.join(presets)}")
        if platform != "android" and not await asyncio.to_thread(xcode_available):
            # Refused before anything runs: the warm-up's `devicectl` and the
            # recording's `xctrace` both come with Xcode, and with no developer
            # tools `xcrun` shows the install dialog, twice an attempt (#738).
            raise ProfileError(needs_xcode("Profiling an iOS app (xctrace)"), 503)
        if platform == "android" and self.adb is None:
            raise ProfileError("Android profiles cannot be recorded on this server: adb is "
                               "not available", 503)
        if platform == "simulator" and not chosen.on_simulator:
            raise ProfileError(
                f"the {preset} preset ({chosen.template}) does not run on simulators: "
                "xctrace refuses it there. Use a physical device, or hangs or cpu.")
        if env and platform == "android":
            raise ProfileError(
                "env is iOS only: perfetto does not launch the app, so there is no launch to "
                "set variables for. Leave env out, or profile an iOS app.", 422)
        if attach:
            if platform == "android":
                raise ProfileError(
                    "attach is for iOS simulators: an Android profile never relaunches the app, "
                    "so leave attach out.", 422)
            if platform == "device":
                raise ProfileError(
                    "attach works on iOS simulators only: on an iPhone xctrace answers \"Cannot "
                    "find process\" for a running app, by pid and by name alike (measured on "
                    "iOS 27.2). Leave attach out, and xctrace launches the app.", 422)
            if preset == "launch":
                raise ProfileError(
                    "attach does not go with the launch preset: an app already running has "
                    "launched. Leave attach out to record its launch.")
            if env:
                # xctrace takes --env only with --launch (its own help says so).
                raise ProfileError(
                    "env does not go with attach: the variables are set for a launch, and an "
                    "attached app was launched already. Leave one out.")
        if window_s is not None:
            if platform == "android":
                raise ProfileError(
                    "window_s is iOS only: perfetto's ring buffer is not offered here. "
                    "Leave window_s out, or profile an iOS app.", 422)
            if not WINDOW_MIN_S <= window_s <= WINDOW_MAX_S:
                raise ProfileError(f"window_s must be {WINDOW_MIN_S} to {WINDOW_MAX_S}")
            if not getattr(chosen, "windowable", True):
                raise ProfileError(
                    f"window_s does not go with the {preset} preset: --window does not shorten "
                    f"a {chosen.template} recording (measured: {chosen.window_why}). Leave "
                    "window_s out, and keep time_limit_s short.")
            if preset == "launch":
                # The launch happens at the start of the recording, and a
                # window keeps only its end: the summary would say the app
                # recorded no launch phases when the window dropped them.
                raise ProfileError(
                    "window_s does not go with the launch preset: the launch is at the start "
                    "of the recording, and a window keeps only its end. Leave window_s out.")
            if window_s >= time_limit_s:
                raise ProfileError(
                    f"window_s ({window_s}) must be shorter than time_limit_s ({time_limit_s}): "
                    "a window that long keeps the whole recording. Leave window_s out.")
        preset_limit = getattr(chosen, "max_time_limit_s", None)
        if preset_limit is not None and not 1 <= time_limit_s <= preset_limit:
            raise ProfileError(
                f"time_limit_s must be 1 to {preset_limit} for the {preset} preset: its trace "
                f"grows fast (measured: {chosen.limit_why})")
        limit = TIME_LIMIT_MAX_S if window_s is None else WINDOWED_TIME_LIMIT_MAX_S
        if not 1 <= time_limit_s <= limit:
            raise ProfileError(
                f"time_limit_s must be 1 to {limit}"
                + (f"; up to {WINDOWED_TIME_LIMIT_MAX_S} with window_s, which keeps only "
                   "the end of the recording" if window_s is None
                   and time_limit_s <= WINDOWED_TIME_LIMIT_MAX_S else ""))
        if dsym_path is not None:
            if platform == "android":
                raise ProfileError("dsym_path is iOS only: it names a stripped iOS build's "
                                   "frames from its dSYM", 422)
            if not await asyncio.to_thread(Path(dsym_path).expanduser().exists):
                raise ProfileError(f"dsym_path {dsym_path} does not exist")
        if udid in self._active:
            raise ProfileError(
                f"{udid} is already being profiled ({self._active[udid]}); stop that first", 409)
        profile_id = f"prof_{uuid.uuid4().hex[:12]}"
        attached_pid = None
        if attach:
            if find_pid is None:
                raise ProfileError("attach is not available on this server", 503)
            # Claimed before the lookup awaits, so two attaches to one
            # simulator cannot both pass the check above (review).
            self._active[udid] = profile_id
            try:
                attached_pid = await find_pid(udid, bundle_id)
            except BaseException as e:
                self._active.pop(udid, None)
                if not isinstance(e, Exception):
                    raise
                raise ProfileError(f"could not tell whether {bundle_id} is running on "
                                   f"{udid}: {_why(e)}", 502) from e
            if attached_pid is None:
                self._active.pop(udid, None)
                raise ProfileError(
                    f"{bundle_id} is not running on {udid}, so there is nothing to attach to. "
                    "Launch it first (launch_app), or leave attach out and xctrace launches it.",
                    409)
        profile = Profile(id=profile_id, udid=udid, device=device,
                          platform=platform, bundle_id=bundle_id, preset=preset,
                          time_limit_s=time_limit_s, started_at=_now(), principal=principal,
                          window_s=window_s, env_names=sorted(env) if env else None,
                          env=dict(env) if env else None, attached_pid=attached_pid,
                          dsym_path=dsym_path)
        self._active[udid] = profile.id
        try:
            room = await self._make_room()
            profile.dir.mkdir(parents=True, exist_ok=False)
            if platform == "android":
                await self._start_android(profile, chosen)
            else:
                warm_up = warm_up or self.warm_up
                if platform == "device" and warm_up is not None:
                    try:
                        await asyncio.wait_for(warm_up(udid), WARM_UP_TIMEOUT_S)
                    except Exception as e:  # noqa: BLE001 -- xctrace's own answer says more
                        logger.info("Warming up %s before profiling failed: %r", udid[:8], e)
                await self._spawn(profile, chosen)
            profile.task = asyncio.create_task(self._watch(profile))
        except BaseException:
            # Cancelled or failed before it was watched: end what was spawned,
            # or it records on, into a directory removed under it.
            if profile.proc is not None:
                await asyncio.shield(_end(profile.proc))
            if profile.android and self.adb is not None:
                # Whether or not it was confirmed: a session may exist anyway,
                # and stopping one that does not is a harmless "gone". Then its
                # file, which nothing would ever remove (review). Their own
                # failures must not replace the reason the start failed (live).
                device = self._devices.pop(profile.id, None) or self._device(profile)
                self._devices.pop(profile.id, None)
                with contextlib.suppress(Exception):
                    await asyncio.shield(device.stop(profile.id))
                with contextlib.suppress(Exception):
                    await asyncio.shield(device.remove(profile.id))
            if self._active.get(udid) == profile.id:  # not another profile's claim
                del self._active[udid]
            self._profiles.pop(profile.id, None)
            if profile.dir.exists():
                await asyncio.shield(asyncio.to_thread(shutil.rmtree, profile.dir, True))
            await asyncio.shield(self._save())
            raise
        return profile, room

    def _device(self, profile: Profile) -> ad.Device:
        """One per profile, so its calls to perfetto take turns (see Device)."""
        device = self._devices.get(profile.id)
        if device is None:
            device = self._devices[profile.id] = ad.Device(self.adb, profile.device)
        return device

    async def _start_android(self, profile: Profile, preset: ad.Preset) -> None:
        """perfetto on the device, detached; the app read first, so a summary
        without trace_processor has something to measure from. Fetching
        trace_processor starts here, while it records, not at the stop."""
        device = self._device(profile)
        first = await device.snapshot(profile.bundle_id)
        # Recorded with the start, so the summary judges the trace by the
        # limit it was written under, not by today's config.
        settings = self.settings()
        trace_bytes = settings.get("android_max_trace_bytes", ad.MAX_TRACE_BYTES)
        # Never past the whole store's budget: one trace over it is kept, and
        # the store stays over until the next start (CodeRabbit). Which one
        # binds is kept too, so the summary names the setting that raises it.
        if settings["max_bytes"] < trace_bytes:
            first["max_trace_bytes"], first["max_trace_setting"] = (
                settings["max_bytes"], "profiles.max_mb")
        elif settings["max_bytes"] == trace_bytes:
            # Both bind: raising either alone leaves the limit where it is.
            first["max_trace_bytes"], first["max_trace_setting"] = (
                trace_bytes, "profiles.max_mb and profiles.android_max_trace_mb")
        else:
            first["max_trace_bytes"], first["max_trace_setting"] = (
                trace_bytes, "profiles.android_max_trace_mb")
        await asyncio.to_thread(_write_json_atomic, profile.start_file, first)
        self.trace_processor.ensure()
        # Recorded before perfetto is asked, as an xctrace is at spawn: a
        # server killed between the two would otherwise leave a session
        # nothing knows about (review). A failed start removes the record.
        self._profiles[profile.id] = profile
        await self._save()
        try:
            await device.start(profile.id, profile.bundle_id, preset, profile.time_limit_s,
                               profile.log, first["max_trace_bytes"])
        except ad.StartFailed as e:
            raise ProfileError(str(e), 502) from e
        except (OSError, TimeoutError) as e:
            raise ProfileError(f"perfetto could not be started on {profile.device}: {e!r}",
                               502) from e
        # When perfetto said it was recording: what a trace's span is held to,
        # not started_at, which is before the snapshot and the device's start
        # (CodeRabbit). Without it only a stop at the time limit is judged.
        first["recording_at"] = _now()
        with contextlib.suppress(OSError):
            await asyncio.to_thread(_write_json_atomic, profile.start_file, first)

    async def _recording_options(self, profile: Profile, preset: xt.Preset) -> Path | None:
        """The template's own options with the preset's changes, written for
        `--recording-options`. Read from this Xcode each time rather than kept:
        xctrace takes only whole sections, and a section's keys are Xcode's."""
        if preset.options is None:
            return None
        try:
            shown = await self._run_xctrace(xt.options_command(self.xctrace, preset))
            text = xt.patch_options(shown, preset.options)
        except asyncio.CancelledError:
            raise
        except (ProfileError, ValueError, TimeoutError) as e:
            # TimeoutError: _run_xctrace's wait gave up. Recording without
            # them is not offered instead: the template as
            # shipped wrote 1.2 GB a minute (measured).
            raise ProfileError(f"the {profile.preset} preset's recording options could not be "
                               f"set: {_why(e)}", 502) from e
        path = profile.dir / OPTIONS_FILE
        try:
            path.write_text(text)
        except OSError as e:
            raise ProfileError(f"could not write {profile.id}'s recording options: {e}",
                               500) from e
        return path

    async def _spawn(self, profile: Profile, preset: xt.Preset) -> None:
        options = await self._recording_options(profile, preset)
        cmd = xt.record_command(self.xctrace, profile.device, preset, profile.time_limit_s,
                                profile.trace, profile.bundle_id, profile.window_s, options,
                                profile.env, attach_pid=profile.attached_pid)
        # Output to a file, never a pipe: a pipe would tie xctrace's life to
        # this process's, and it must outlive a server restart.
        try:
            log = open(profile.log, "wb")
        except OSError as e:
            raise ProfileError(f"could not write {profile.id}'s log: {e}", 500) from e
        with log:
            try:
                proc = await asyncio.create_subprocess_exec(
                    *cmd, stdin=asyncio.subprocess.DEVNULL, stdout=log,
                    stderr=asyncio.subprocess.STDOUT, start_new_session=True)
            except OSError as e:
                raise ProfileError(f"xctrace could not be run: {e}", 500) from e
        profile.proc, profile.pid = proc, proc.pid
        # Recorded at once: a server killed while xctrace starts would leave a
        # recording nothing knows about, with a directory the budget never counts.
        self._profiles[profile.id] = profile
        await self._save()
        deadline = time.monotonic() + START_TIMEOUT_S
        while True:
            text = profile.log_text()
            if xt.STARTED_MARKER in text:
                return
            failed = next((m for m in xt.FAILURE_MARKERS if m in text), None)
            if failed or proc.returncode is not None or time.monotonic() > deadline:
                if proc.returncode is None:
                    await _end(proc)
                # The line that said it failed comes first: what follows it
                # (xctrace saving, or exiting) can push it out of the tail.
                said = next((ln.strip() for ln in text.splitlines() if failed and failed in ln),
                            None)
                tail = _tail(profile.log)
                parts = [said] if said else []
                if tail and not (said and said in tail):
                    parts.append(tail)
                why = " / ".join(parts) or f"no answer within {START_TIMEOUT_S:g}s"
                hint = ""
                if profile.platform == "device" and "Waiting for device to boot" in text:
                    hint = (" (xctrace saw the device as offline: its CoreDevice tunnel was "
                            "down. Check the device is connected, unlocked and trusted.)")
                raise ProfileError(f"xctrace did not start recording: {why}{hint}", 502)
            await asyncio.sleep(0.25)

    # -- stopping --------------------------------------------------------------

    async def request_stop(self, profile_id: str, reason: str = "stopped") -> Profile:
        """Ask xctrace to stop, without waiting for it: for callers that must
        not be held while a trace saves (a session ending)."""
        profile = self.get(profile_id)
        if profile.state == "recording" and profile.stop_reason in (None, "resumed") \
                and not profile.saving():
            # Once, and never into a save: the reason is the first one given.
            sent = await self._signal(profile, signal.SIGINT)
            if sent == "sent":
                profile.stop_reason = reason
            elif sent == "unknown":
                raise ProfileError(
                    f"could not tell whether perfetto on {profile.device} is still recording "
                    f"{profile_id} (the device did not answer); ask again" if profile.android
                    else f"could not tell whether xctrace for {profile_id} is still running "
                         "(ps did not answer); ask again", 503)
            # "gone": it has ended by itself, and the watch is finishing it.
        return profile

    async def stop(self, profile_id: str, reason: str = "stopped") -> Profile:
        """Stop recording early and wait for the summary."""
        profile = await self.request_stop(profile_id, reason)
        if profile.state in ACTIVE:
            try:
                await asyncio.wait_for(asyncio.shield(profile.done.wait()), STOP_WAIT_S)
            except TimeoutError:
                raise ProfileError(
                    f"{profile_id} has not finished; it is {profile.state}. Ask again later.",
                    504) from None
        return profile

    async def _signal(self, profile: Profile, sig: int) -> str:
        """Signal this profile's xctrace. "sent"; "gone" when it is no longer
        running (or the pid is now another process's); "unknown" when ps
        could not say, so nothing was sent. An Android profile is stopped by
        perfetto itself: the shell may not signal it (measured)."""
        if profile.android:
            return await self._device(profile).stop(profile.id)
        try:
            if profile.proc is not None:
                if profile.proc.returncode is not None:
                    return "gone"
                profile.proc.send_signal(sig)
                return "sent"
            if not profile.pid:
                return "gone"
            command = await asyncio.to_thread(_command_of, profile.pid)
            if command is None:
                return "unknown"
            if not _records_into(command, profile.trace):
                return "gone"
            os.kill(profile.pid, sig)
            return "sent"
        except ProcessLookupError:
            return "gone"

    async def _watch(self, profile: Profile) -> None:
        """Wait for xctrace to finish, however that happens, then summarise."""
        try:
            await self._wait_out(profile)
            await self._finalize(profile)
        except asyncio.CancelledError:
            raise                        # shutdown: the next server picks it up
        except Exception as e:  # noqa: BLE001 -- a profile must never take the server down
            logger.exception("Profile %s failed while finishing", profile.id)
            profile.state, profile.error = "failed", f"quern could not finish it: {e}"
            await self._close(profile)

    async def _wait_out(self, profile: Profile) -> None:
        # Past its time limit plus saving, it is stuck: ask, then insist.
        budget = profile.time_limit_s + FINALIZE_TIMEOUT_S
        started = time.monotonic()
        resumed = profile.stop_reason == "resumed"
        if resumed:
            profile.stop_reason = None
        while (running := await self._alive_state(profile)) is not False:
            if running:
                resumed = False             # seen recording: it did not end unwatched
            if time.monotonic() - started > budget:
                logger.warning("xctrace for %s overran %gs; stopping it", profile.id, budget)
                profile.stop_reason = "killed"
                sent = await self._signal(profile, signal.SIGINT)
                if profile.android:
                    # perfetto's stop is its only lever; and "killed" only if
                    # it landed (review).
                    if sent != "sent":
                        profile.stop_reason = "overran"
                    break
                await asyncio.sleep(10)
                await self._signal(profile, signal.SIGKILL)
                if profile.proc is not None:              # reaped, not left a zombie
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(profile.proc.wait(), 5.0)
                break
            if profile.proc is not None:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(profile.proc.wait(), 1.0)
            else:
                await asyncio.sleep(1.0)
        profile.state = "finalizing"
        # Over at the first answer after a restart: it ended while no server
        # watched -- a device that could not be asked at resume, or a dead pid.
        # Otherwise it ended by itself: at its time limit, or because the app
        # exited, which xctrace says -- an app that quit or crashed mid-profile
        # read as time_limit before (measured on an iPhone 11).
        if profile.stop_reason is None:
            if resumed:
                profile.stop_reason = "server_restart"
            elif not profile.android and xt.APP_EXITED_MARKER in profile.log_text():
                profile.stop_reason = "app_exited"
            else:
                profile.stop_reason = "time_limit"

    async def _alive_state(self, profile: Profile) -> bool | None:
        """True running, False over, None could not ask (Android only)."""
        if profile.android:
            return await self._device(profile).alive(profile.id)
        return await self._alive(profile)

    async def _alive(self, profile: Profile) -> bool:
        if profile.android:
            # Could not ask is not over: keep waiting, inside the overrun budget.
            return await self._device(profile).alive(profile.id) is not False
        if profile.proc is not None:
            return profile.proc.returncode is None
        if not profile.pid:
            return False
        command = await asyncio.to_thread(_command_of, profile.pid)
        # Could not ask is not gone: keep waiting, inside the overrun budget.
        return command is None or _records_into(command, profile.trace)

    async def _finalize(self, profile: Profile) -> None:
        if profile.android:
            await self._finalize_android(profile)
            await self._make_room(keep=profile.id)
            await self._close(profile)
            return
        text = profile.log_text()
        if xt.SAVED_MARKER not in text:
            # Killed, crashed, or stopped before saving: a bundle may exist,
            # but nothing says it is whole, so it is not offered as a result.
            profile.state = "failed"
            profile.error = ("xctrace did not finish saving the trace"
                             + (" (quern stopped it after it overran)"
                                if profile.stop_reason == "killed" else "")
                             + f": {_tail(profile.log) or 'no output'}")
        else:
            summary = await self.summarize(profile)
            _write_json_atomic(profile.summary_file, summary)
            if "trace" in summary["unavailable"]:
                profile.state = "failed"
                profile.error = summary["unavailable"]["trace"]
            else:
                profile.state = "finished"
        # Trimmed before it is announced done, so whoever was waiting on it
        # sees the store within its budget.
        await self._make_room(keep=profile.id)
        await self._close(profile)

    async def _finalize_android(self, profile: Profile) -> None:
        """Read the app again, copy the trace off the device, and summarise.
        A trace that could not be copied is a failed profile: the device's
        readings alone are not what was asked for."""
        device = self._device(profile)
        profile.ended_at = profile.ended_at or _now()
        last = await device.snapshot(profile.bundle_id)
        # Already here means a finish cut off after the pull (a restart): the
        # device's copy is gone, and pulling again would fail a whole trace.
        if not (profile.trace.is_file() and profile.trace.stat().st_size > 0):
            try:
                await device.pull(profile.id, profile.trace)
            except (ad.PullFailed, OSError, TimeoutError) as e:
                profile.state, profile.error = "failed", str(e)
                return
        try:
            first = json.loads(profile.start_file.read_text())
        except (OSError, ValueError):
            first = {"unavailable": {"cpu": "the reading at the start was lost",
                                     "frames": "the reading at the start was lost"}}
        # Without when perfetto began -- the record unreadable, or its second
        # write lost -- a stop's time runs from the request, setup and all,
        # and could read as a trace ended early: only a profile that ran its
        # limit is still held to it (CodeRabbit).
        recording_at = first.get("recording_at")
        expected_s = (_recorded_s(profile, recording_at)
                      if recording_at or profile.stop_reason == "time_limit" else None)
        status = await self.trace_processor.wait(TP_WAIT_S)
        logged: tuple[list[dict] | None, str | None] = (
            None, "InputDispatcher's reports are read from logcat, which this server cannot")
        if self.logged_hangs is not None:
            try:
                logged = await self.logged_hangs(profile.device, profile.bundle_id,
                                                 profile.started_at, profile.ended_at,
                                                 first.get("clock_offset_s") or 0.0)
            except Exception as e:  # noqa: BLE001 -- said in the summary
                logged = (None, f"the logged hangs could not be read: {e}")
        summary = await ad.summarize(
            preset=profile.preset, package=profile.bundle_id, trace=profile.trace,
            first=first, last=last, tp=self.trace_processor, tp_status=status.as_dict(),
            logged_hangs=logged, expected_s=expected_s)
        await asyncio.to_thread(_write_json_atomic, profile.summary_file, summary)
        profile.state = "finished"

    async def _close(self, profile: Profile) -> None:
        profile.ended_at = profile.ended_at or _now()
        profile.proc = None
        self._devices.pop(profile.id, None)
        if self._active.get(profile.udid) == profile.id:  # not another profile's claim
            del self._active[profile.udid]
        profile.done.set()
        await self._save()

    # -- summarising -----------------------------------------------------------

    async def _export(self, trace: Path, schema: str | None) -> str:
        return await self._run_xctrace(xt.export_command(self.xctrace, trace, schema))

    async def _run_xctrace(self, cmd: list[str], refused_status: int = 500) -> str:
        """One xctrace reading command: its output, or ProfileError with its words.
        `refused_status` is the status when xctrace answers with an error: a
        server fault for quern's own reads, the caller's for a query it wrote."""
        verb = f"xctrace {cmd[len(self.xctrace)]}"
        if not await asyncio.to_thread(xcode_available):
            # A profile resumed at start-up, recorded before Xcode went, is
            # read here too: refused, so it ends failed saying why, without
            # `xcrun` showing the install dialog (CodeRabbit on #740).
            raise ProfileError(needs_xcode(f"Reading an iOS profile ({verb})"), 503)
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        except OSError as e:
            raise ProfileError(f"{verb} could not be run: {e}", 500) from e
        try:
            out, err = await asyncio.wait_for(proc.communicate(), EXPORT_TIMEOUT_S)
        except BaseException:
            await asyncio.shield(_end(proc))
            raise
        if proc.returncode != 0:
            raise ProfileError(f"{verb} failed: {err.decode(errors='replace').strip()}"
                               f" (exit {proc.returncode})", refused_status)
        return out.decode(errors="replace")

    async def summarize(self, profile: Profile) -> dict:
        """What the trace says, section by section. A section that could not
        be read is null with its reason in `unavailable`, never empty: no
        hangs found and hangs not read are different answers."""
        preset = xt.PRESETS.get(profile.preset)
        summary: dict = {"preset": profile.preset, "hangs": None, "hitches": None,
                         "time_profile": None, "unavailable": {}}
        if profile.preset == "launch":
            summary["launch"] = None
        memory = profile.preset == "memory"
        if memory:
            # A Leaks template records no CPU, hangs or hitches, so its
            # summary has its own sections rather than three nulls.
            for key in ("hangs", "hitches", "time_profile"):
                del summary[key]
            summary.update(allocations=None, leaks=None)
        shown = preset.details if preset else ()
        for read in shown:
            summary[read.section] = None
        try:
            toc = xt.parse_toc(await self._export(profile.trace, None))
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 -- reported in the summary
            summary["unavailable"]["trace"] = f"the trace's contents could not be read: {e}"
            return summary
        summary.update({k: toc[k] for k in ("template", "end_reason", "duration_s",
                                             "device", "process")})
        if profile.window_s is not None:
            summary["window"] = window_summary(profile.window_s, toc.get("duration_s"))
        process = (toc.get("process") or {}).get("name")
        naming = _Naming(profile.dsym_path)
        readers = {
            "potential-hangs": ("hangs", xt.parse_hangs),
            "hitches": ("hitches", xt.parse_hitches),
            "time-profile": ("time_profile", lambda text: xt.parse_time_profile(text, process)),
        }
        if profile.preset == "launch":
            # Every Time Profiler trace carries this table, empty: only a
            # launch profile is about it.
            readers["life-cycle-period"] = ("launch", xt.parse_launch_phases)
        if memory:
            await self._memory(profile, toc, summary)
            readers = {}
        if shown:
            # A template quern has no table reader for: its summary is what
            # `show` prints, plus the usual sections its template was measured
            # to record (Swift Concurrency carries Hangs and Time Profiler;
            # Logging neither, and three "not recorded" would be noise). One
            # it records but this trace lacks stays, said as not recorded.
            for schema, (section, _parse) in list(readers.items()):
                if section not in preset.records:
                    del readers[schema]
                    summary.pop(section, None)
            await self._details(profile, shown, summary)
        for schema, (section, parse) in readers.items():
            if schema not in toc["tables"]:
                summary["unavailable"][section] = (
                    f"not recorded by the {toc.get('template') or preset.template} template")
                continue
            try:
                text = await self._export(profile.trace, schema)
                if schema == "time-profile":
                    text = await self._name_xml(naming, text)
                value = parse(text)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 -- one table never sinks the others
                summary["unavailable"][section] = f"the {schema} table could not be read: {e}"
                continue
            if isinstance(value, list):
                summary[f"{section}_count"] = len(value)
                if section != "hangs":              # cut after triage has read them
                    value = value[:LIST_LIMIT]
            if section == "launch" and not value["phases"]:
                summary["unavailable"]["launch"] = (
                    "the trace recorded no launch phases" + (
                        " (simulators record none, measured)"
                        if profile.platform == "simulator" else ""))
                continue
            if section == "time_profile" and not value["samples"]:
                value["note"] = (f"no CPU samples from {process or 'the app'}: Time Profiler "
                                 "samples running threads only, so an idle or blocked app has none")
            summary[section] = value
        # triage needs both tables, and has something to say only about hangs.
        if summary.get("hangs") and {"potential-hangs", "time-profile"} <= set(toc["tables"]):
            await self._triage(profile, summary, process, naming)
        if summary.get("hangs") and len(summary["hangs"]) > LIST_LIMIT:
            # triage reads the longest, which can be anywhere in the trace:
            # keep those, then the earliest of the rest, in the trace's order.
            hangs = summary["hangs"]
            kept = {i for i, h in enumerate(hangs) if "tier" in h}
            for i in range(len(hangs)):
                if len(kept) >= LIST_LIMIT:
                    break
                kept.add(i)
            summary["hangs"] = [h for i, h in enumerate(hangs) if i in kept]
        if naming.bare and naming.namer is not None:
            summary["symbols"] = naming.namer.report(naming.bare)
            if naming.error:
                summary["symbols"]["note"] += f" Naming them failed part way: {naming.error}."
        return summary

    def _namer(self, image: symbols.AppImage, dsym_path: str | None) -> symbols.Namer:
        return symbols.Namer(image, self.symbol_finder, dsym_path, self.symbol_run)

    async def _name_xml(self, naming: _Naming, text: str) -> str:
        """An export with the app's bare frames named, when the app's binary
        had no symbols and a dSYM is found; as it was otherwise."""
        image, ids = symbols.app_image(text)
        if image is None:
            return text
        # Known now, so a hang stack's bare frames are named even when none
        # of the CPU samples' were (review); the dSYM is looked for only once
        # there is something to name.
        naming.namer = naming.namer or self._namer(image, naming.dsym_path)
        bare = symbols.bare_in_xml(text, ids)
        if not bare:
            return text
        naming.bare |= bare
        try:
            names = await naming.namer.names(bare)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 -- the frames stay bare, said in symbols
            naming.error = _why(e)
            return text
        return symbols.name_xml(text, ids, names) if names else text

    async def _name_strings(self, naming: _Naming, strings: list[str]) -> list[str]:
        if naming.namer is None:
            return strings
        image = naming.namer.image
        bare = set().union(*(symbols.bare_in_text(s, image) for s in strings))
        if not bare:
            return strings
        naming.bare |= bare
        try:
            names = await naming.namer.names(bare)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 -- the frames stay bare, said in symbols
            naming.error = _why(e)
            return strings
        return [symbols.name_text(s, image, names) for s in strings]

    async def _details(self, profile: Profile, reads: tuple[xt.DetailRead, ...],
                       summary: dict) -> None:
        """Each detail a preset reads with `xctrace show`, on its own: one that
        cannot be read is null with xctrace's reason, which names the tracks
        there are when it is not recorded."""
        for read in reads:
            try:
                text = await self._run_xctrace(xt.show_command(
                    self.xctrace, profile.trace, track=read.track, detail=read.kind,
                    name=read.name))
                summary[read.section] = await asyncio.to_thread(xt.read_detail, read, text)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 -- one detail never sinks the others
                summary["unavailable"][read.section] = (
                    f"the {read.track} {read.name} could not be read: {_why(e)}")
        summary["details_note"] = (
            f"Each section is the first {xt.DETAIL_ROWS} rows of one detail, values cut at "
            f"{xt.DETAIL_VALUE_CHARS} characters; rows_count is how many there were. Its "
            "query is the query_profile call for all of it, with xctrace's filters and time "
            "window; what=toc lists every detail this trace has.")

    async def _memory(self, profile: Profile, toc: dict, summary: dict) -> None:
        """Allocations' Statistics and the Leaks list, each read on its own:
        one that cannot be read is null with its reason, never empty."""
        for section, (track, detail, parse) in MEMORY_DETAILS.items():
            if detail not in toc.get("details", {}).get(track, ()):
                summary["unavailable"][section] = (
                    f"not recorded: the trace has no {track} {detail}")
                continue
            try:
                value = parse(await self._run_xctrace(xt.detail_export_command(
                    self.xctrace, profile.trace, track, detail)), MEMORY_LIST_LIMIT)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 -- one detail never sinks the other
                summary["unavailable"][section] = (
                    f"the {track} {detail} could not be read: {_why(e)}")
                continue
            summary[section] = value
        if summary["leaks"] is not None:
            summary["leaks"]["note"] = (
                "Leaks checks the heap every 10 s, and not when the recording stops: a leak "
                "made in the last 10 s is missed (measured), so stop 10 s or more after it. "
                "A leak is memory nothing refers to any more, and the count can be below "
                "what leaked (measured: 160 of 200). A Swift object's responsible frame is "
                "the allocator (swift_slowAlloc): query_profile with what=\"leak_stacks\" "
                "gives where each type was allocated in the app's own code (slow the first "
                "time: about a minute per 40 s recorded).")
        if summary["allocations"] is not None:
            summary["allocations"]["note"] = (
                "persistent is what was still allocated when the recording stopped, which is "
                "what keeps growing but is not leaked; churn is what was allocated and freed. "
                "Bytes are the app's heap and anonymous VM.")

    async def _triage(self, profile: Profile, summary: dict, process: str | None,
                      naming: _Naming | None = None) -> None:
        """Apple's reading of each hang, onto the hangs already listed:
        `xctrace triage --style hangs` (Xcode 27.2) for its tier, the main
        thread's CPU and the system calls it made; then, for the longest
        few, the main thread's heaviest stack over the hang -- of its system
        calls when it was blocked, of its CPU samples when it was busy.

        Blocked or busy is the first thing to know about a hang (Apple's
        xctrace skill says to establish it before anything else): a busy
        hang is in the CPU profile, a blocked one is not -- the thread is
        not running, so Time Profiler has nothing -- and is in the system
        call it waited in. Measured on the probe: CPU 0.0%, and
        `DiagViewController.hang()` -> `sleepForTimeInterval:` ->
        `__semwait_signal`, 12.00 s."""
        try:
            triage = xt.parse_triage(await self._run_xctrace(
                xt.triage_command(self.xctrace, profile.trace, TRIAGE_LIMIT)))
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 -- the hangs above stand without it
            summary["unavailable"]["triage"] = (
                f"xctrace triage could not read the hangs: {_why(e)}. triage is in Xcode 27.2 "
                "and later; the hangs above are Instruments' own list")
            return
        summary["hang_tiers"] = triage["tiers"]
        stacks = matched = 0
        for read in triage["hangs"]:
            hang = next((h for h in summary["hangs"]
                         if h.get("start_s") is not None and read["start_s"] is not None
                         and abs(h["start_s"] - read["start_s"]) < TRIAGE_MATCH_S), None)
            if hang is None:
                continue
            matched += 1
            hang["tier"] = read["tier"]
            hang["main_thread_cpu"] = read["main_thread_cpu"]
            hang["nature"] = xt.nature(read["main_thread_cpu"])
            # Whether there are system calls to read is triage's to say, per
            # hang, not the TOC's: an iPhone hitches trace has a syscall table
            # and triage reads "N/A" for every one of its hangs (measured).
            syscalls_recorded = read["system_calls"] is not None
            if syscalls_recorded:
                hang["system_calls"] = read["system_calls"][:5]
            else:
                hang["system_calls"] = None
                hang["system_calls_note"] = (
                    "triage had no system calls to read for it: the profile did not record "
                    "System Call Trace (the hangs preset records it now)")
            if stacks >= TRIAGE_STACKS or not read["window"]:
                continue
            if hang["nature"] == "blocked" and not syscalls_recorded:
                # Its CPU samples are from the moments around the hang when
                # the thread did run: a stack from them reads as an answer and
                # is noise (measured -- the run loop, not the sleep).
                hang["stack_note"] = ("blocked, so its CPU samples cannot show where it waited; "
                                      "System Call Trace would (the hangs preset records it now)")
                continue
            stacks += 1
            blocked = hang["nature"] in ("blocked", "mixed") and syscalls_recorded
            calltree = "Profile: System Calls" if blocked else "Profile"
            window = read["window"]
            try:
                stack = xt.parse_heaviest(await self._run_xctrace(xt.calltree_command(
                    self.xctrace, profile.trace, window["track"], calltree,
                    window["start_ns"], window["duration_ns"])), process)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 -- one hang's stack never sinks the rest
                hang["stack_note"] = f"its {calltree} call tree could not be read: {_why(e)}"
                continue
            if stack is None:
                hang["stack_note"] = (
                    "no CPU samples on the main thread over the hang: it was not running"
                    if calltree == "Profile" else "no system calls on the main thread over it")
            else:
                hang["stack"] = await self._name_strings(naming, stack) if naming else stack
                hang["stack_from"] = "system calls" if blocked else "CPU samples"
        summary["hangs_triaged"] = matched
        if not matched:
            # Output it could not parse reads as no hangs at all: say so,
            # rather than leave it looking like triage had nothing to add.
            summary["unavailable"]["triage"] = (
                f"xctrace triage read {len(triage['hangs'])} hangs, and none of them is one "
                "listed above")

    # -- disk ------------------------------------------------------------------

    def _orphans(self) -> list[Path]:
        """Profile directories no record knows: a server killed before it
        could save one, or a profiles.json that was lost. Counted against the
        budget, and the first to go. A start still warming up has a directory
        and no record yet, and is not one."""
        root = _root()
        try:
            entries = list(root.iterdir())
        except OSError:
            return []
        starting = set(self._active.values())
        return [p for p in entries if ID.fullmatch(p.name) and p.is_dir()
                and not p.is_symlink() and p.name not in self._profiles
                and p.name not in starting]

    async def usage(self) -> int:
        dirs = [p.dir for p in self._profiles.values()] + self._orphans()
        return await asyncio.to_thread(lambda: sum(_size(d) for d in dirs))

    async def _make_room(self, keep: str | None = None) -> dict:
        """Remove the oldest finished profiles until the kept ones fit the
        budget. Nothing is removed unless that is enough: a start refused
        because profiles still recording fill the budget removes nothing.
        Sizes and removals run off the event loop: a trace bundle can be
        hundreds of files."""
        limit = self.settings()["max_bytes"]
        orphans = self._orphans()
        removable = [p for p in self.list()
                     if p.state not in ACTIVE and p.id != keep and p.readers == 0]
        dirs = {p.id: p.dir for p in self._profiles.values()} | {o.name: o for o in orphans}
        sizes = await asyncio.to_thread(lambda: {i: _size(d) for i, d in dirs.items()})
        used = sum(sizes.values())
        if keep is None and used >= limit:
            freeable = sum(sizes[o.name] for o in orphans) + sum(sizes[p.id] for p in removable)
            if used - freeable >= limit:
                raise ProfileError(
                    f"the kept profiles take {used // 2**20} MB of the {limit // 2**20} MB "
                    "allowed (config.json profiles.max_mb), and those still recording or being "
                    "downloaded cannot be removed", 507)
        evicted: list[dict] = []
        candidates = [(o.name, o, None) for o in sorted(orphans, key=_mtime)] + \
                     [(p.id, p.dir, p.principal) for p in removable]
        for name, directory, owner in candidates:
            if used < limit:
                break
            # Asked again here, not from the list above: a download can begin
            # while the sizes are read. With no await between this check and
            # the pop, zip_trace either sees the record gone or is seen here.
            current = self._profiles.get(name)
            if current is not None and current.readers:
                continue
            self._profiles.pop(name, None)
            self._leak_locks.pop(name, None)
            await asyncio.to_thread(shutil.rmtree, directory, True)
            used -= sizes[name]
            evicted.append({"id": name, "principal": owner})
        if evicted:
            await self._save()
        return {"evicted": evicted, "used_bytes": used, "budget_bytes": limit}

    # -- files -----------------------------------------------------------------

    async def query(self, profile: Profile, *, what: str, max_chars: int,
                    track_type: str | None = None, max_depth: int | None = None,
                    min_weight_percent: float | None = None,
                    dsym_path: str | None = None,
                    **show: Unpack[xt.ShowArgs]) -> dict:
        """Ask xctrace about a finished iOS profile's own trace (#616): its
        table of contents, the tracks of one dynamic type, or one detail.
        The answer is capped at `max_chars`, and says how much was left out."""
        if self._profiles.get(profile.id) is not profile:
            raise ProfileError(f"{profile.id} was removed to make room", 404)
        if profile.android:
            raise ProfileError(
                f"{profile.id} is an Android profile: its perfetto trace is read with "
                "trace_processor or ui.perfetto.dev, not xctrace. download_profile fetches it.",
                422)
        if profile.state != "finished":
            raise ProfileError(
                f"{profile.id} is {profile.state}: its trace can be queried once finished", 409)
        if not profile.trace.is_dir() or profile.trace.is_symlink():
            raise ProfileError(f"{profile.id} has no trace bundle to query", 404)
        if what == "leak_stacks":
            return await self._query_leak_stacks(profile, max_chars, dsym_path)
        if what == "toc":
            cmd = xt.toc_command(self.xctrace, profile.trace)
        elif what == "tracks":
            cmd = xt.tracks_command(self.xctrace, profile.trace, track_type or "")
        else:
            cmd = xt.show_command(self.xctrace, profile.trace, **show)
        profile.readers += 1
        try:
            out = await self._run_xctrace(cmd, refused_status=422)
        except TimeoutError as e:
            # A bare TimeoutError reached the route as a 500 with no words
            # (review). The likeliest cause is a whole call tree, and the
            # same question asked again times out again, so say how to narrow.
            raise ProfileError(f"{_why(e)}. {NARROW_SLOW}", 504) from e
        finally:
            profile.readers -= 1
        dropped, ignored = 0, []
        if what == "show" and show.get("detail") == "calltree":
            # Off the event loop: a whole call tree is ~1.8 MB, 17,000 rows.
            out, dropped, ignored = await asyncio.to_thread(
                xt.cut_calltree, out, max_depth=max_depth,
                min_weight_percent=min_weight_percent)
        # Held while naming: an older summary's fallback reads the trace again,
        # and a profile with no readers may be removed to make room (review).
        profile.readers += 1
        try:
            out, named = await self._name_answer(profile, out, dsym_path)
        finally:
            profile.readers -= 1
        text, truncated = xt.cap(out, max_chars)
        answer = {"profile_id": profile.id, "what": what, "output": text,
                  "chars": len(text), "total_chars": len(out), "truncated": truncated}
        if named is not None:
            answer["symbols"] = named
        notes = []
        if dropped:
            # Rows dropped by a cut are not a truncation: total_chars counts
            # what was left, so say so whether or not the cap cut too.
            answer["rows_dropped"] = dropped
            applied = [name for name, value in (("max_depth", max_depth),
                                                ("min_weight_percent", min_weight_percent))
                       if value is not None and name not in ignored]
            notes.append(f"{dropped:,} call tree rows were left out by {' and '.join(applied)}; "
                         "total_chars counts what was left.")
        if ignored:
            answer["ignored"] = ignored
            notes.append(f"{' and '.join(ignored)} could not be applied: this call tree has "
                         "no column for it (tree level for max_depth, Weight or Duration for "
                         "min_weight_percent).")
        if truncated:
            notes.append(f"Cut at {len(text):,} of {len(out):,} characters. {NARROW}")
        if notes:
            answer["note"] = " ".join(notes)
        return answer

    async def _name_answer(self, profile: Profile, out: str,
                           dsym_path: str | None) -> tuple[str, dict | None]:
        """A query's output with a stripped build's frames named, and what
        was done (the summary's `symbols`); as it was when the summary found
        the app's frames named already."""
        summary = await asyncio.to_thread(profile.summary)
        image = symbols.AppImage.from_dict((summary or {}).get("symbols"))
        if image is None:
            if not symbols.has_bare_frames(out):
                return out, None
            # A summary from before quern named frames, or one whose CPU
            # samples had none bare: the trace says where the app was loaded
            # (review). Only for an answer with a bare frame in it.
            try:
                image, _ids = symbols.app_image(await self._export(profile.trace, "time-profile"))
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 -- the answer stands, said in symbols
                return out, {"named": 0, "note": (
                    f"The answer has bare addresses, and where the app was loaded could not "
                    f"be read from the trace's time profile to name them: {_why(e)}")}
            if image is None:
                return out, None
        bare = symbols.bare_in_text(out, image)
        if not bare:
            return out, None
        namer = self._namer(image, dsym_path or profile.dsym_path)
        names = await namer.names(bare)
        return symbols.name_text(out, image, names), namer.report(bare)

    async def _name_leak_stacks(self, profile: Profile, result: dict,
                                dsym_path: str | None) -> tuple[dict, dict | None]:
        image = symbols.AppImage.from_dict(result.get("app_image"))
        if image is None:
            if _bare_app_frames(result):
                return result, {"named": 0, "note": (
                    f"The app's frames are bare addresses, and this trace's Allocations List "
                    f"records no installed app binary for {result['app_binary']}, so where it "
                    f"was loaded is not known and they cannot be named.")}
            return result, None
        frames = [f for t in result["types"] for s in t["stacks"] for f in s["frames"]]
        bare = {int(f["function"], 16) for f in frames
                if f["binary"] == image.name and symbols.is_bare(f["function"])}
        if not bare:
            return result, None
        namer = self._namer(image, dsym_path or profile.dsym_path)
        names = await namer.names(bare)
        # This copy only: the kept one, already written, is read afresh each ask.
        for t in result["types"]:
            for s in t["stacks"]:
                for f in s["frames"]:
                    if f["binary"] == image.name and symbols.is_bare(f["function"]):
                        f["function"] = names.get(int(f["function"], 16), f["function"])
        return result, namer.report(bare)

    async def _query_leak_stacks(self, profile: Profile, max_chars: int,
                                 dsym_path: str | None = None) -> dict:
        """Each type a memory profile found leaked, with the stacks it was
        allocated from: the Leaks detail's addresses, found in Allocations
        List, which records every live allocation's backtrace. Read once and
        kept beside the trace, since the second detail is slow to export."""
        cached = profile.dir / LEAK_STACKS_FILE
        lock = self._leak_locks.setdefault(profile.id, asyncio.Lock())
        profile.readers += 1
        try:
            async with lock:
                result = await asyncio.to_thread(_read_json, cached)
                if (result is None or not LEAK_STACKS_KEYS <= result.keys()
                        # Kept before quern named frames: read once more, for
                        # where the app was loaded (review).
                        or ("app_image" not in result and _bare_app_frames(result))):
                    result = await self._read_leak_stacks(profile)
                    try:
                        await asyncio.to_thread(_write_json_atomic, cached, result)
                    except OSError as e:
                        # Not kept means read again next time, not a failed answer.
                        logger.warning("Could not keep %s's leak stacks: %s", profile.id, e)
        finally:
            profile.readers -= 1
        result, named = await self._name_leak_stacks(profile, result, dsym_path)
        out = xt.render_leak_stacks(result) or "No leaks were found."
        text, truncated = xt.cap(out, max_chars)
        answer = {"profile_id": profile.id, "what": "leak_stacks", "output": text,
                  "chars": len(text), "total_chars": len(out), "truncated": truncated,
                  **{k: result[k] for k in ("app_binary", "leaks", "matched", "unmatched")}}
        if named is not None:
            answer["symbols"] = named
        notes = [f"Each stack starts at the first frame in the app's own binary "
                 f"({result['app_binary'] or 'not known'}): the frames above it are the "
                 f"allocator's. Up to {xt.LEAK_STACK_FRAMES} frames, and the "
                 f"{xt.LEAK_STACKS_PER_TYPE} commonest stacks of each type."]
        if result["unmatched"]:
            notes.append(f"{result['unmatched']} of {result['leaks']} leaks had no allocation "
                         "in Allocations List, so no stack.")
        if truncated:
            notes.append(f"Cut at {len(text):,} of {len(out):,} characters: raise max_chars.")
        answer["note"] = " ".join(notes)
        return answer

    async def _read_leak_stacks(self, profile: Profile) -> dict:
        try:
            toc = xt.parse_toc(await self._export(profile.trace, None))
        except TimeoutError as e:
            raise ProfileError(f"the trace's contents could not be read: {_why(e)}", 504) from e
        except (ProfileError, ValueError, ET.ParseError) as e:
            raise ProfileError(f"the trace's contents could not be read: {_why(e)}",
                               503 if getattr(e, "status", 0) == 503 else 502) from e
        details = toc.get("details", {})
        if ("Leaks" not in details.get("Leaks", ())
                or "Allocations List" not in details.get("Allocations", ())):
            raise ProfileError(
                f"{profile.id} has no Leaks and Allocations List to read: leak_stacks is for a "
                "profile recorded with the memory preset", 422)
        try:
            leaks = xt.leak_addresses(await self._run_xctrace(
                xt.detail_export_command(self.xctrace, profile.trace, "Leaks", "Leaks")))
        except TimeoutError as e:
            raise ProfileError(f"the Leaks detail could not be read: {_why(e)}", 504) from e
        except (ProfileError, ValueError, ET.ParseError) as e:
            # 503 stays itself (no Xcode); anything else xctrace said is its fault.
            raise ProfileError(f"the Leaks detail could not be read: {_why(e)}",
                               503 if getattr(e, "status", 0) == 503 else 502) from e
        stacks: dict = {}
        if leaks:
            parser = xt.AllocationBacktraces(set(leaks))
            await self._stream_xctrace(xt.detail_export_command(
                self.xctrace, profile.trace, "Allocations", "Allocations List"), parser,
                LEAK_STACKS_TIMEOUT_S)
            if not parser.saw_node:
                raise ProfileError("the Allocations List could not be read: the export "
                                   "returned no detail", 502)
            stacks = parser.stacks
        app = (toc.get("process") or {}).get("name")
        result = xt.leak_stacks(leaks, stacks, app)
        # Null when the detail recorded no installed app binary: kept, so the
        # slow detail is not read again for it.
        result["app_image"] = (parser.app_image.as_dict()
                               if leaks and parser.app_image is not None else None)
        return result

    async def _stream_xctrace(self, cmd: list[str], parser: xt.AllocationBacktraces,
                              timeout: float) -> None:
        """An export too large to hold, fed to `parser` as it arrives, off the
        event loop. Its stderr goes to a file: a pipe nobody reads while
        stdout is drained could fill and stall it."""
        verb = f"xctrace {cmd[len(self.xctrace)]}"
        if not await asyncio.to_thread(xcode_available):
            raise ProfileError(needs_xcode(f"Reading an iOS profile ({verb})"), 503)
        with tempfile.TemporaryFile() as err:
            try:
                proc = await asyncio.create_subprocess_exec(
                    *cmd, stdout=asyncio.subprocess.PIPE, stderr=err)
            except OSError as e:
                raise ProfileError(f"{verb} could not be run: {e}", 500) from e
            try:
                async with asyncio.timeout(timeout):
                    while chunk := await proc.stdout.read(EXPORT_CHUNK):
                        await asyncio.to_thread(parser.feed, chunk)
                    await proc.wait()
            except TimeoutError as e:
                await asyncio.shield(_end_draining(proc))
                raise ProfileError(
                    f"{verb} did not finish within {timeout:.0f} s: this trace's Allocations "
                    "List is too large to read here. download_profile and open it in "
                    "Instruments.", 504) from e
            except ET.ParseError as e:
                # Fed as it arrives, a fault in the middle surfaces here, not
                # at close (review): xctrace's fault, said as one.
                await asyncio.shield(_end_draining(proc))
                raise ProfileError(f"{verb} wrote what is not XML: {e}", 502) from e
            except BaseException:
                await asyncio.shield(_end_draining(proc))
                raise
            if proc.returncode != 0:
                err.seek(0)
                words = err.read().decode(errors="replace").strip()
                raise ProfileError(f"{verb} failed: {words} (exit {proc.returncode})", 502)
            try:
                await asyncio.to_thread(parser.close)
            except ET.ParseError as e:
                raise ProfileError(f"{verb} wrote what is not XML: {e}", 502) from e

    async def zip_trace(self, profile: Profile) -> Path:
        """A temporary zip of the trace bundle; the caller removes it."""
        if self._profiles.get(profile.id) is not profile:
            raise ProfileError(f"{profile.id} was removed to make room", 404)
        if profile.state != "finished":
            raise ProfileError(
                f"{profile.id} is {profile.state}: its trace is offered once finished", 409)
        if profile.android or not profile.trace.is_dir() or profile.trace.is_symlink():
            raise ProfileError(f"{profile.id} has no trace bundle to zip", 404)
        tmp = _root() / f".{profile.id}.{uuid.uuid4().hex[:8]}.zip"
        profile.readers += 1
        try:
            await asyncio.to_thread(_zip_dir, profile.trace, tmp)
        except FileNotFoundError as e:
            raise ProfileError(f"{profile.id}'s trace was removed while zipping it", 409) from e
        except OSError as e:
            full = e.errno in (errno.ENOSPC, errno.EDQUOT)
            raise ProfileError(f"could not zip {profile.id}'s trace: {e}",
                               507 if full else 500) from e
        finally:
            profile.readers -= 1
        return tmp

    # -- persistence -----------------------------------------------------------

    async def _save(self) -> bool:
        async with self._save_lock:
            try:
                _root().mkdir(parents=True, exist_ok=True)
                _write_json_atomic(_root() / STATE_FILE,
                                   {"profiles": [p.record() for p in self.list()]})
                return True
            except OSError as e:
                logger.warning("Could not save the profiles: %s", e)
                return False

    async def resume(self) -> list[str]:
        """Pick up the profiles a previous server left: re-adopt an xctrace
        still recording, and summarise any that finished unwatched."""
        root = _root()
        for stale in root.glob(".prof_*.zip") if root.is_dir() else []:
            with contextlib.suppress(OSError):
                stale.unlink()           # a download's temporary zip, cut off by the restart
        state = root / STATE_FILE
        try:
            raw = json.loads(state.read_text())
        except FileNotFoundError:
            return []
        except (OSError, ValueError) as e:
            # Kept aside rather than overwritten by the next save; the
            # directories it named are still counted and evicted as orphans.
            aside = state.with_name(f"{STATE_FILE}.unreadable-{int(time.time())}")
            with contextlib.suppress(OSError):
                state.rename(aside)
            logger.warning("Could not read %s (%s); kept it as %s", state, e, aside.name)
            return []
        adopted = []
        for entry in raw.get("profiles", []) if isinstance(raw, dict) else []:
            if not isinstance(entry, dict) or not ID.fullmatch(str(entry.get("id", ""))):
                continue
            try:
                profile = Profile(**{k: entry[k] for k in Profile.__dataclass_fields__
                                     if k in entry and k not in ("proc", "done", "task",
                                                                 "readers")})
            except TypeError:
                continue
            if not profile.dir.is_dir() or profile.dir.is_symlink():
                continue
            self._profiles[profile.id] = profile
            if profile.state in ACTIVE:
                self._active[profile.udid] = profile.id
                if profile.android:
                    if not ad.PACKAGE_OK.fullmatch(profile.bundle_id):
                        # A hand-edited record must not reach a device shell
                        # or the summary's SQL (review).
                        self._active.pop(profile.udid, None)
                        profile.state, profile.error = "failed", "its record is not valid"
                        continue
                    self.trace_processor.ensure()
                    if profile.state == "recording" and profile.stop_reason is None:
                        # Asked by the watch, which can wait for a device the
                        # server cannot reach yet (its controller comes later).
                        profile.stop_reason = "resumed"
                elif profile.state == "recording" and not await self._alive(profile):
                    profile.stop_reason = profile.stop_reason or "server_restart"
                profile.task = asyncio.create_task(self._watch(profile))
                adopted.append(profile.id)
        await self._save()
        return adopted

    async def shutdown(self) -> None:
        """Stop watching; xctrace itself keeps going (see the module docstring)."""
        tasks = [p.task for p in self._profiles.values() if p.task and not p.task.done()]
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(BaseException):
                await task
        await self._save()


def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


async def _end(proc: asyncio.subprocess.Process) -> None:
    """Ask a process to stop, then make it."""
    if proc.returncode is not None:
        return
    with contextlib.suppress(ProcessLookupError):
        proc.send_signal(signal.SIGINT)
    try:
        await asyncio.wait_for(asyncio.shield(proc.wait()), 5.0)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        with contextlib.suppress(Exception):
            await asyncio.shield(proc.wait())


async def _end_draining(proc: asyncio.subprocess.Process) -> None:
    """End a process whose stdout quern was reading, then read what is left
    to its end: a pipe with output unread keeps its transport open after the
    process exits (measured: "unclosed transport" when an export failed)."""
    await _end(proc)
    with contextlib.suppress(Exception):
        async with asyncio.timeout(10):
            while await proc.stdout.read(EXPORT_CHUNK):
                pass


def _raise(e: OSError) -> None:
    raise e


def _zip_dir(source: Path, dest: Path) -> None:
    try:
        with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as z:
            # A directory that vanishes mid-walk is an error, not a smaller
            # zip: os.walk skips what it cannot list unless told otherwise.
            for root, _dirs, files in os.walk(source, onerror=_raise):
                for name in files:
                    path = Path(root) / name
                    if not path.is_symlink():
                        z.write(path, Path(source.name) / path.relative_to(source))
    except BaseException:
        with contextlib.suppress(OSError):
            dest.unlink()
        raise


def _read_json(path: Path) -> dict | None:
    """A file quern wrote, or None if it is not there or not whole: a read
    that cannot use it does the work again rather than answering from it."""
    try:
        body = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return body if isinstance(body, dict) else None


def _write_json_atomic(path: Path, body: dict) -> None:
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp.write_text(json.dumps(body, indent=2, default=str))
        os.replace(tmp, path)
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink()
