"""SimBridge — native simulator control via Apple private frameworks.

Uses a long-running sim-bridge Swift subprocess communicating via JSON
Lines on stdin/stdout. Replaces idb for simulator UI automation:
accessibility tree queries, tap/swipe/type gestures, button presses,
and IOSurface screenshots.

Follows the same subprocess management pattern as preview.py.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import shutil
import time
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from pathlib import Path

from server.config import CONFIG_DIR
from server.device import probing
from server.device.gestures import Plan, press_then_drag
from server.device.ios import ax_recovery
from server.models import (
    CommandOutcomeUnknownError,
    DeviceError,
    InvalidDeviceRequestError,
    SimBridgeSaturatedError,
)
from server.tooling.tool_probe import probe_stdout

logger = logging.getLogger(__name__)

#: One spelling of this backend's name, shared by the manager (which raises
#: before any backend exists) and `SimBridgeBackend.TOOL_NAME`. Two literals
#: would let an error name a tool that no dispatcher would ever select.
_TOOL = "sim-bridge"

#: Commands that only read (#74): one sent with no answer is safe to send
#: again. Every other command is taken to change the simulator -- including
#: one added later and not listed here, so forgetting this list errs toward
#: "do not retry" rather than toward a double tap.
READ_ONLY_COMMANDS = frozenset({
    "describe-ui", "list", "panels", "probe-point", "screenshot", "selftest-panels",
})


def changes_state(cmd: dict) -> bool:
    """Whether a bridge command may change the simulator, so that one with no
    answer must not be sent again. `orientation` reads unless it sets."""
    name = cmd.get("cmd")
    if name == "orientation":
        return "set" in cmd
    return name not in READ_ONLY_COMMANDS


def _outcome_unknown(cmd: dict, what: str) -> CommandOutcomeUnknownError:
    """The error for a command that was sent and never answered."""
    name = cmd.get("cmd")
    mutating = changes_state(cmd)
    advice = (
        "The command was already sent, so it may have executed -- this outcome is "
        "ambiguous and must not be retried automatically: a second tap, swipe, "
        "keystroke or button press would act twice."
        if mutating else
        "It only reads, so reading again is safe."
    )
    return CommandOutcomeUnknownError(
        f"sim-bridge {what}: {name}. {advice} The subprocess was stopped and is "
        f"restarted on next use, so a late response cannot be matched to the next "
        f"command.",
        command=name, changes_state=mutating, tool=_TOOL,
    )


QUERN_BIN_DIR = CONFIG_DIR / "bin"
BINARY_NAME = "sim-bridge"

#: Hit tests one read may spend filling childless containers (#817). The
#: Photos spike used 32; a screen of plain childless groups could ask for
#: hundreds, each of which a leaf answers in one.
MAX_FILL_PROBES = 96
_SOURCE_CANDIDATES = [
    Path(__file__).resolve().parents[3] / "tools" / "sim-bridge.swift",
]

# Max length of one stdout JSON line from the subprocess. asyncio's default
# StreamReader limit is 64 KiB; a describe-ui response for a dense screen
# (e.g. a map with hundreds of annotations) easily exceeds that, which made
# readline() raise LimitOverrunError and killed the reader task.
STREAM_LIMIT = 32 * 1024 * 1024

# sim-bridge serialises every command through a single lock, and an abandoned
# HTTP request is not cancelled by uvicorn — it keeps its slot and runs to
# completion. Without a bound a retry loop becomes a multi-minute outage (#68).
#
# The bound is on concurrent *operations*, not commands. One describe_all can
# legitimately fan out into a describe-ui plus one probe-point per empty
# container, dispatched concurrently via asyncio.gather — bounding commands
# rejects a request's own continuation work, which is both wrong and confusing.
# Global, deliberately: there is one SimBridgeManager (controller.py:38) driving
# one subprocess behind one lock, serving every booted simulator — commands carry
# `udid` per call rather than there being a bridge per device. A per-UDID budget
# would look fairer and be worse: six devices at six operations each is 36 queued
# against a single serialised subprocess, which is the pile-up this bound exists
# to prevent, reached by a longer path.
#
# The number follows from LOCK_WAIT_TIMEOUT rather than being picked: at roughly
# 2s per operation, ~10 is as deep as a queue can get before the head of it is
# describing a screen that has since moved, and the wait timeout rejects beyond
# that anyway. 16 leaves room for a real device pool — `ensure_devices` makes a
# six-simulator workflow a supported thing — while staying an order of magnitude
# below a runaway retry loop, which produced 40+ concurrent in the #68 repro.
MAX_CONCURRENT_OPERATIONS = 16

# Backstop for the few-but-slow case: a caller that has waited this long behind
# other commands would receive a tree describing a screen that has since moved.
LOCK_WAIT_TIMEOUT = 20.0

# Marks that we are already inside an admitted operation, so follow-on commands
# are not re-admitted. Task contexts inherit this, which is what makes the
# gather-based probe fan-out exempt.
_in_operation: ContextVar[bool] = ContextVar("sim_bridge_in_operation", default=False)


def _find_source() -> Path | None:
    for p in _SOURCE_CANDIDATES:
        if p.exists():
            return p
    return None


#: Where the SimulatorKit framework sits, relative to a developer directory.
#:
#: Xcode 27 moved it out of the developer directory altogether::
#:
#:     <= 26   Xcode.app/Contents/Developer/Library/PrivateFrameworks/SimulatorKit.framework
#:     27+     Xcode.app/Contents/SharedFrameworks/SimulatorKit.framework
#:
#: The second is a *sibling* of ``Developer`` rather than a relocation within
#: it, so no search rooted at the developer directory reaches it. Both are
#: checked rather than switching on a version: it costs one ``stat``, and it
#: keeps working whichever layout the next Xcode ships.
#:
#: Kept in step with ``simulatorKitRelativePaths`` in ``tools/sim-bridge.swift``
#: -- the Swift side dlopens the binary and this side decides whether to offer
#: the backend at all, so the two disagreeing means advertising a backend that
#: cannot load, which is exactly the state this fixes.
SIMULATOR_KIT_RELATIVE_PATHS = (
    "Library/PrivateFrameworks/SimulatorKit.framework",
    "../SharedFrameworks/SimulatorKit.framework",
)


def find_simulator_kit(developer_dir: str | Path) -> Path | None:
    """Return the SimulatorKit framework under *developer_dir*, or None.

    Returns the path rather than a boolean so a caller can report *which*
    layout it found, and so the answer cannot drift from the file that will
    actually be loaded.
    """
    base = Path(developer_dir)
    for relative in SIMULATOR_KIT_RELATIVE_PATHS:
        # `resolve`, not `normpath`. The Swift half uses
        # `NSString.standardizingPath`, which follows symlinks, and a lexical
        # `..` disagrees with it whenever the developer directory *is* a
        # symlink -- `xcode-select -s` pointing at one is enough. Python then
        # walks up from the link's parent instead of the real Contents/, finds
        # nothing, and reports sim-bridge unavailable for an Xcode the Swift
        # binary loads happily. The two halves must answer the same question.
        candidate = (base / relative).resolve()
        if candidate.exists():
            return candidate
    return None


def _source_digest() -> str | None:
    """The digest of the sim-bridge source, which names the binary built from it."""
    source = _find_source()
    if source is None:
        return None
    try:
        return hashlib.sha256(source.read_bytes()).hexdigest()
    except OSError:
        return None


def load_problem(report: dict | None) -> str | None:
    """Why a started bridge cannot drive simulators, or None if it can.

    From the ready message (#748). A bridge used to report ready whatever
    `loadFrameworks()` managed, so one that could resolve no touch input passed
    the handshake and every gesture was routed to it.

    A report without the fields is a failure, not a pass. The binary is always
    rebuilt from the current source (`ensure_binary` keys on its digest), so a
    bridge that does not say what loaded is not one this server built, and
    "could not tell" must not read as "works".
    """
    if not isinstance(report, dict):
        return "sim-bridge cannot drive simulators: it sent no ready report."
    failures = report.get("load_failures")
    hid = report.get("hid")
    if not isinstance(failures, dict) or not isinstance(hid, bool):
        return ("sim-bridge cannot drive simulators: its ready message did not say "
                "what loaded.")
    if not failures and hid:
        return None
    parts = [f"{name}: {why}" for name, why in sorted(failures.items())]
    if not hid and not failures:
        parts.append("the touch-input symbols in SimulatorKit did not resolve")
    return (
        "sim-bridge cannot drive simulators on this Mac ("
        + "; ".join(parts)
        + "). Simulators use idb instead where it is installed (`quern setup` "
        "installs it); without it, simulator gestures fail until this is fixed. "
        "Check the selected Xcode with `xcode-select -p`."
    )


class SimBridgeManager:
    """Manages the sim-bridge subprocess lifecycle and communication."""

    def __init__(self) -> None:
        self._process: asyncio.subprocess.Process | None = None
        self._ready = asyncio.Event()
        self._reader_task: asyncio.Task | None = None
        self._stderr_task: asyncio.Task | None = None
        self._lock = asyncio.Lock()
        self._binary_path = QUERN_BIN_DIR / BINARY_NAME
        #: Digest of the source the cached binary was built from. Beside the
        #: binary rather than inside it so a partially-written binary and a
        #: missing stamp both read as "rebuild".
        self._stamp_path = QUERN_BIN_DIR / f"{BINARY_NAME}.sha256"
        self._pending_response: asyncio.Future | None = None
        self._operations = 0
        #: The ready message's own account of what loaded (#748), or None
        #: before a bridge has started.
        self._load_report: dict | None = None
        #: Set when a bridge started but reported it cannot drive simulators:
        #: ``(source digest, developer dir, message)``. `is_available` answers
        #: False while both still match, so routing moves to idb instead of
        #: sending every gesture to a bridge known not to work. Either one
        #: changing -- a new quern, `xcode-select -s` -- is worth trying again.
        self._load_failure: tuple[str, str, str] | None = None
        #: Called with the message when a started bridge reports it cannot
        #: drive simulators. The controller adopts "unavailable" at once, so
        #: the very next call routes to idb rather than the next refresh.
        self.on_load_failure = None

    async def is_available(self) -> bool:
        """Check if sim-bridge can be compiled and used."""
        if shutil.which("swiftc") is None:
            return False
        if _find_source() is None:
            return False
        # Check for Xcode (need private frameworks). Bounded: `xcode-select`
        # is normally instant, but every probe in check_tools() shares one
        # budget now and an unbounded one holds up the whole set (#180).
        out = await probe_stdout("xcode-select", "-p", tool="xcode-select")
        if out is None:
            return False
        dev_dir = out.strip()
        if not dev_dir:
            return False
        if find_simulator_kit(dev_dir) is None:
            return False
        if self._load_failure is not None:
            digest, failed_dir, _ = self._load_failure
            if failed_dir == dev_dir and digest == _source_digest():
                return False
            # Something moved since the failure. Clear it and let the next
            # start report afresh rather than carry a stale verdict.
            self._load_failure = None
        return True

    @property
    def load_failure(self) -> str | None:
        """Why the last bridge started could not drive simulators, if it couldn't."""
        return self._load_failure[2] if self._load_failure else None

    async def ensure_binary(self) -> Path:
        """Lazy-compile sim-bridge if needed. Returns path to binary."""
        source = _find_source()
        if source is None:
            raise DeviceError(
                "sim-bridge.swift source not found. "
                "Expected at tools/sim-bridge.swift relative to the project root.",
                tool=_TOOL,
            )

        # Keyed on the source's content, not its mtime. An mtime check is
        # defeated by the normal upgrade path: release tarballs are produced by
        # `git archive`, which stamps files with the *commit* time, and both
        # `tar -xzf` and `shutil.move` preserve it -- so an extracted source can
        # be older than a binary compiled last week, and nothing in the update
        # path deletes the cached binary.
        #
        # The result was worse than a missed rebuild. A pre-fix binary still
        # completes the readiness handshake and logs its dlopen failure only to
        # stderr, so `_sim_bridge_ok` goes True and every gesture is routed to a
        # bridge that cannot resolve HID. Before the SimulatorKit fix those
        # users at least got an honest `sim_bridge: false` and fell back to idb.
        digest = hashlib.sha256(source.read_bytes()).hexdigest()
        if self._binary_path.exists() and self._cached_digest() == digest:
            return self._binary_path

        swiftc = shutil.which("swiftc")
        if swiftc is None:
            raise DeviceError("swiftc not found. Install Xcode: xcode-select --install", tool=_TOOL)

        QUERN_BIN_DIR.mkdir(parents=True, exist_ok=True)
        logger.info("Compiling sim-bridge: %s → %s", source, self._binary_path)

        proc = await asyncio.create_subprocess_exec(
            swiftc,
            "-o",
            str(self._binary_path),
            str(source),
            "-framework",
            "Foundation",
            "-framework",
            "IOSurface",
            "-framework",
            "CoreGraphics",
            "-framework",
            "ImageIO",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await proc.communicate()

        if proc.returncode != 0:
            err = stderr.decode().strip() or stdout.decode().strip()
            raise DeviceError(f"Failed to compile sim-bridge:\n{err}", tool=_TOOL)

        # After the compile, never before: a stamp written up front would mark
        # a failed build as current and skip the retry.
        try:
            self._stamp_path.write_text(digest)
        except OSError:
            # A stamp that cannot be written costs a rebuild next time, which
            # is the safe direction. It must not fail the compile that worked.
            logger.debug("Could not write the sim-bridge stamp", exc_info=True)

        logger.info("sim-bridge compiled successfully")
        return self._binary_path

    def _cached_digest(self) -> str | None:
        """The source digest the cached binary was built from, if recorded."""
        try:
            return self._stamp_path.read_text().strip()
        except OSError:
            return None

    # ------------------------------------------------------------------
    # Process lifecycle
    # ------------------------------------------------------------------

    async def _ensure_process(self) -> None:
        """Launch the subprocess if not running."""
        if self._process is not None and self._process.returncode is None:
            return

        self._cleanup_state()

        binary = await self.ensure_binary()
        # The toolchain this bridge is started on, taken now rather than once
        # it has failed: a failure must be recorded against the Xcode that
        # produced it, not whichever one is selected by the time it is
        # recorded, or switching to a working Xcode mid-failure would block
        # that one (CodeRabbit on #807).
        identity = (_source_digest() or "", await self._developer_dir())
        logger.info("Starting sim-bridge")

        self._ready.clear()
        self._process = await asyncio.create_subprocess_exec(
            str(binary),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=STREAM_LIMIT,
        )
        self._reader_task = asyncio.create_task(self._stdout_reader())
        self._stderr_task = asyncio.create_task(self._stderr_reader())

        try:
            await asyncio.wait_for(self._ready.wait(), timeout=15.0)
        except TimeoutError:
            logger.error("sim-bridge did not become ready in 15s")
            await self._kill_process()
            raise DeviceError("sim-bridge failed to start (timeout)", tool=_TOOL)

        problem = load_problem(self._load_report)
        if problem is not None:
            await self._record_load_failure(problem, identity)
            raise DeviceError(problem, tool=_TOOL)

    async def _developer_dir(self) -> str:
        """`xcode-select -p`, or "" when it cannot be read."""
        try:
            out = await probe_stdout("xcode-select", "-p", tool="xcode-select")
        except Exception:
            logger.debug("xcode-select probe failed", exc_info=True)
            return ""
        return (out or "").strip()

    async def _record_load_failure(self, problem: str, identity: tuple[str, str]) -> None:
        """Stop a bridge that cannot drive simulators, and say so where it counts.

        Logged at error, not left on stderr at debug where the failures used to
        go. Recorded against the source and developer directory, so routing
        does not come back here until one of them changes.
        """
        logger.error("%s", problem)
        await self._kill_process()
        digest, dev_dir = identity
        self._load_failure = (digest, dev_dir, problem)
        callback = self.on_load_failure
        if callback is not None:
            try:
                callback(problem)
            except Exception:
                logger.exception("sim-bridge load-failure handler raised")

    async def _stdout_reader(self) -> None:
        """Background task: reads JSON lines from subprocess stdout."""
        proc = self._process
        if proc is None or proc.stdout is None:
            return

        try:
            while True:
                line = await proc.stdout.readline()
                if not line:
                    break
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    logger.warning("sim-bridge: non-JSON output: %s", line[:200])
                    continue

                self._dispatch(msg)
        except Exception:
            logger.exception("sim-bridge stdout reader error")
        finally:
            # The subprocess itself is usually still healthy when the reader
            # dies (e.g. an oversized line). Kill it before dropping our
            # reference — otherwise each respawn leaks an orphaned binary.
            await self._kill_process()
            self._cleanup_state()

    async def _stderr_reader(self) -> None:
        """Background task: drains subprocess stderr into the debug log.

        The Swift helper writes [PERF]/[ax]/[hid] diagnostics to stderr; if
        nobody reads the pipe, the 64 KiB buffer eventually fills and the
        subprocess blocks mid-write, hanging every subsequent command.
        """
        proc = self._process
        if proc is None or proc.stderr is None:
            return

        try:
            while True:
                line = await proc.stderr.readline()
                if not line:
                    break
                text = line.decode(errors="replace").rstrip()
                if text.startswith("[sim-bridge] "):
                    text = text[len("[sim-bridge] ") :]
                logger.debug("sim-bridge stderr: %s", text)
        except Exception:
            logger.debug("sim-bridge stderr reader stopped", exc_info=True)

    def _dispatch(self, msg: dict) -> None:
        """Route a parsed JSON message from the subprocess."""
        if "event" in msg:
            event = msg["event"]
            if event == "ready":
                self._load_report = msg
                logger.info("sim-bridge ready")
                self._ready.set()
            return

        # It's a command response — resolve the pending future
        if self._pending_response is not None and not self._pending_response.done():
            self._pending_response.set_result(msg)

    @asynccontextmanager
    async def admit(self) -> AsyncGenerator[None, None]:
        """Admission gate for one logical operation.

        Re-entrant by design: an operation that fans out into further commands
        (describe_all probing empty containers) is admitted once, at the top.
        Bounding individual commands instead would reject a request's own
        continuation work — observed live, where one describe_all's probe
        fan-out filled an 8-command queue by itself.
        """
        if _in_operation.get():
            yield
            return

        if self._operations >= MAX_CONCURRENT_OPERATIONS:
            raise SimBridgeSaturatedError(
                f"sim-bridge is saturated: {self._operations} operations already in "
                f"flight (limit {MAX_CONCURRENT_OPERATIONS}, shared across all booted "
                f"devices — one subprocess serves them all). Devices are responsive; "
                f"there is simply more queued than is useful. Stop retrying and let it drain.",
                queued=self._operations,
            )

        self._operations += 1
        token = _in_operation.set(True)
        try:
            yield
        finally:
            self._operations -= 1
            _in_operation.reset(token)

    async def send(self, cmd: dict) -> dict:
        """Send a command and wait for the response. Serialised via lock.

        The lock is load bearing rather than merely tidy: the wire protocol
        carries no request IDs, so two in-flight commands would resolve each
        other's futures. It cannot be removed without changing both sides.
        """
        try:
            await asyncio.wait_for(self._lock.acquire(), timeout=LOCK_WAIT_TIMEOUT)
        except TimeoutError:
            raise SimBridgeSaturatedError(
                f"sim-bridge did not become available within {LOCK_WAIT_TIMEOUT:.0f}s. "
                f"Any result would describe a screen that has since changed.",
                queued=self._operations,
            ) from None
        try:
            return await self._send_locked(cmd)
        finally:
            self._lock.release()

    async def _send_locked(self, cmd: dict) -> dict:
        """Body of send(), with the lock already held."""
        await self._ensure_process()

        if self._process is None or self._process.stdin is None:
            raise DeviceError("sim-bridge process not available", tool=_TOOL)

        loop = asyncio.get_event_loop()
        self._pending_response = loop.create_future()

        line = json.dumps(cmd, separators=(",", ":")) + "\n"
        self._process.stdin.write(line.encode())
        await self._process.stdin.drain()

        try:
            result = await asyncio.wait_for(self._pending_response, timeout=30.0)
        except (TimeoutError, asyncio.CancelledError) as exc:
            # The command was already written, so a response may still be in
            # flight. There is no correlation between request and response --
            # _dispatch resolves whatever future is current -- so if we simply
            # released the lock, the next command would set its own future and
            # then receive THIS command's payload. Not an error: a well-formed
            # response for a different request, which the caller cannot detect.
            #
            # Killing the subprocess is the only sound remedy while the protocol
            # carries no request ids: it guarantees the stale response can never
            # arrive. _ensure_process respawns lazily on the next command. The
            # cost is bounded because this path requires 30s of silence, which
            # already means something is wrong.
            self._pending_response = None
            await self._kill_process()
            self._cleanup_state()

            # A CancelledError here has two sources, and they need different
            # exits. The cleanup is identical for both, so it runs first.
            #
            # 1. *This task* was cancelled -- `_run_until_client_leaves` does
            #    that when a client disconnects. Swallowing it into a
            #    RuntimeError hid the cancellation from the caller that asked
            #    for it, and the error claimed a timeout that had not happened.
            #    Re-raise.
            #
            # 2. The *future* was cancelled under us. `_stdout_reader` calls
            #    `_cleanup_state()` when the subprocess exits, and that cancels
            #    `_pending_response` -- so a bridge that crashes mid-command
            #    also arrives here as CancelledError, though nobody cancelled
            #    anything. Re-raising that turned a crash into a cancellation,
            #    which skips every `except Exception` fallback above this call.
            #    That is still a failed command. Report it as one.
            #
            # `Task.cancelling()` counts outstanding cancellation requests
            # against the current task, so it tells the two apart exactly.
            # Available from 3.11, which is this project's floor.
            if isinstance(exc, asyncio.CancelledError):
                task = asyncio.current_task()
                if task is not None and task.cancelling():
                    raise
                raise _outcome_unknown(cmd, "exited while running a command") from None

            raise _outcome_unknown(cmd, "command timed out") from None

        return result

    async def stop(self) -> None:
        """Stop the subprocess."""
        if self._process is None:
            return
        if self._process.returncode is None:
            if self._process.stdin:
                try:
                    self._process.stdin.close()
                except Exception:
                    pass
            try:
                await asyncio.wait_for(self._process.wait(), timeout=5.0)
            except TimeoutError:
                await self._kill_process()
        self._cleanup_state()

    async def _kill_process(self) -> None:
        if self._process is None:
            return
        if self._process.returncode is None:
            self._process.terminate()
            try:
                await asyncio.wait_for(self._process.wait(), timeout=3.0)
            except TimeoutError:
                self._process.kill()

    def _cleanup_state(self) -> None:
        if self._reader_task and not self._reader_task.done():
            self._reader_task.cancel()
        self._reader_task = None
        if self._stderr_task and not self._stderr_task.done():
            self._stderr_task.cancel()
        self._stderr_task = None
        self._process = None
        self._ready.clear()
        if self._pending_response and not self._pending_response.done():
            self._pending_response.cancel()
        self._pending_response = None


class SimBridgeBackend:
    """Simulator UI backend using the sim-bridge Swift helper.

    Implements the same interface as IdbBackend for use by controller_ui.py.
    """

    #: What this backend calls itself in an error. The dispatcher reads it
    #: off whichever backend it selected, so an error can no longer name a
    #: tool that was never involved (#186).
    TOOL_NAME = _TOOL

    #: Moves several contacts at once (#252): pinch, rotate, two-finger pan,
    #: and the taps that need the system's timing. The controller refuses
    #: those on a backend without it rather than sending one finger.
    multitouch = True

    #: Swipes from a screen edge, by Indigo's edge flag on every event (#251).
    edge_swipes = True
    #: The flag a simulator needs before it treats a swipe as an edge swipe.
    #: A real device decides from the start position; a simulator does not.
    edge_flag = True
    #: A press-then-drag as a one-finger touch path (#769).
    press_drag = True

    def __init__(self, manager: SimBridgeManager) -> None:
        self._mgr = manager

    async def _send(self, cmd: dict) -> dict:
        async with self._mgr.admit():
            return await self._send_admitted(cmd)

    async def _send_admitted(self, cmd: dict) -> dict:
        result = await self._mgr.send(cmd)
        if not result.get("ok", False):
            error = result.get("error", "unknown error")
            # The bridge marks a request it turned down for what it asked --
            # a gesture point off the screen -- so it reads as a 400, not as
            # the bridge failing.
            cls = InvalidDeviceRequestError if result.get("code") == "bad_request" else DeviceError
            raise cls(f"sim-bridge: {error}", tool=_TOOL)
        return result

    async def describe_all(
        self,
        udid: str,
        *,
        snapshot_depth: int | None = None,
        source_timeout: float | None = None,
        probe: bool = True,
        web_pages: bool = False,
        _recovered: bool = False,
    ) -> list[dict]:
        """Return flat list of UI elements.

        With `probe`, sim-bridge fills the containers its walk reports as
        childless -- tab bars, nav bars, toolbars, and any visible childless
        Group or TabGroup -- by hit-testing along them inside the bridge, in
        the same command as the read (#817). Their items come back as the
        containers' children, marked ``probed``, and the bridge's report of
        the pass is left in `probing.FILL_REPORT`.

        Before #817 the server probed, one `describe_point` request per hit
        test, each waiting its turn behind the bridge's lock: measured on an
        8-tab app, probing was 92% of the call (#196), and 2.2 s of a Photos
        read. In the bridge a hit test is about 3 ms. It is capped
        (`MAX_FILL_PROBES`) and has its own deadline; a pass stopped by either
        says so in the report.

        `probe=False` reads the tree alone, and the report's candidate count
        becomes `SKIPPED_CONTAINERS`, so a lookup that missed knows to read
        again with probing. Skip it when the caller knows its target is in the
        static tree; defaulting to True keeps every existing caller's answer.

        A probing read also adds the web pages on screen where one is likely
        (#817): in Safari, and in an app where the last such pass found one.
        `web_pages` asks for the pass whatever is in front -- a lookup that
        missed. Page nodes come back as the root's children, marked
        ``web_page``, and the report is left in `probing.WEB_REPORT`.
        """
        async with self._mgr.admit():
            start = time.perf_counter()

            web = "force" if web_pages else ("auto" if probe else "off")
            nested, fill, web_report = await self._fetch_nested(udid, fill=probe, web=web)
            candidates = fill.get("candidates") if fill else None
            if not isinstance(candidates, int):
                # The bridge is built from this tree's source, so a read with
                # no count is one it could not make whole -- counted by the
                # server's rule rather than read as nothing left out.
                logger.warning("sim-bridge sent no fill report; counting containers itself")
                candidates = len(probing.find_empty_containers(nested))
                fill = None
            flat = probing.flatten_nested(nested)

            # What this read left out, for a lookup deciding whether a miss is
            # final (#196): every candidate when nothing filled them, which a
            # probing read without a report is too.
            filled = probe and fill is not None
            probing.SKIPPED_CONTAINERS.set(0 if filled else candidates)
            probing.FILL_REPORT.set(fill if filled else None)
            probing.WEB_REPORT.set(web_report)

            now = time.perf_counter()
            logger.info(
                "[PERF] sim-bridge.describe_all COMPLETE: total=%.1fms elements=%d fill=%s",
                (now - start) * 1000, len(flat), fill,
            )

            # An XCUITest or WDA run leaves this simulator's accessibility
            # bridge with a stale port cache, after which every app reports a
            # single bare Application element (#66). Recovery is a kill away and
            # the respawn is automatic, so heal it rather than handing back an
            # empty tree that reads as mass landmark drift.
            #
            # Once only. If the tree still looks poisoned after a reset, the
            # cause is something else and retrying would just be a slower way to
            # return the same answer.
            if _recovered:
                return flat
            # Inside `admit()` deliberately. The bound is re-entrant by design
            # (see `admit`), so the re-read passes straight through rather than
            # queueing for a fresh slot. Recovering from outside would re-admit
            # and could raise `SimBridgeSaturatedError` on a read that has
            # never been able to -- a new failure mode in exchange for nothing
            # (review of #337).
            return await ax_recovery.reread_after_recovery(
                udid, flat,
                lambda: self.describe_all(
                    udid,
                    snapshot_depth=snapshot_depth,
                    source_timeout=source_timeout,
                    probe=probe,
                    web_pages=web_pages,
                    _recovered=True,
                ),
            )

    async def describe_all_nested(
        self,
        udid: str,
        *,
        snapshot_depth: int | None = None,
        _recovered: bool = False,
    ) -> list[dict]:
        """Return nested tree with children arrays preserved (no probing)."""
        async with self._mgr.admit():
            nested, _, _ = await self._fetch_nested(udid)
            # A wedge reaches this read as readily as the flat one -- same
            # bridge, same stale cache. Inside `admit()` for the same reason as
            # `describe_all` above: the bound is re-entrant, so the re-read
            # does not queue for a second slot.
            if _recovered:
                return nested
            return await ax_recovery.reread_after_recovery(
                udid, nested,
                lambda: self.describe_all_nested(
                    udid, snapshot_depth=snapshot_depth, _recovered=True,
                ),
            )

    async def _fetch_nested(
        self, udid: str, *, fill: bool = False, web: str = "off",
    ) -> tuple[list[dict], dict | None, dict | None]:
        """The nested tree, and the bridge's reports of filling its childless
        containers and of adding web pages (#817): None for one it sent none
        of. `web` is "off", "auto" or "force"."""
        cmd: dict = {"cmd": "describe-ui", "udid": udid, "nested": True}
        if fill:
            cmd["fill"] = True
            cmd["max_fill_probes"] = MAX_FILL_PROBES
        if web != "off":
            cmd["web"] = web
        result = await self._send(cmd)
        report = result.get("fill")
        report = report if isinstance(report, dict) else None
        web_report = result.get("web")
        web_report = web_report if isinstance(web_report, dict) else None
        tree = result.get("tree")
        if isinstance(tree, dict):
            return [tree], report, web_report
        if isinstance(tree, list):
            return tree, report, web_report
        return [], report, web_report

    async def describe_all_flat(
        self,
        udid: str,
        *,
        snapshot_depth: int | None = None,
        source_timeout: float | None = None,
    ) -> list[dict]:
        """Same as describe_all — sim-bridge has only one tree-fetch path."""
        async with self._mgr.admit():
            return await self.describe_all(
                udid, snapshot_depth=snapshot_depth, source_timeout=source_timeout
            )

    async def panels(self, udid: str) -> tuple[dict | None, int]:
        """The lit panel of a device with several built-in panels, and how many
        built-in panels it has (#536).

        iPhone Duo has a cover and an inner panel, and only one is lit; taps,
        reads and screenshots have to follow it. The lit panel is None for a
        device with one panel -- every other simulator -- which keeps every
        caller on its single-screen path; it is a dict with ``screen_id``,
        ``orientation`` (UIDeviceOrientation), ``size`` (points as the
        interface is turned) and ``native_size``. The count is 0 for a device
        that reported no screens, which a booting one does.
        """
        async with self._mgr.admit():
            result = await self._mgr.send({"cmd": "panels", "udid": udid})
        if not result.get("ok"):
            raise DeviceError(f"sim-bridge could not read the panels: {result.get('error')}",
                              tool=_TOOL)
        lit = result.get("lit")
        count = result.get("count")
        return (lit if isinstance(lit, dict) else None,
                count if isinstance(count, int) else 0)

    async def describe_point(
        self,
        udid: str,
        x: float,
        y: float,
    ) -> dict | None:
        """Server-side hit-test via AXPTranslator's objectAtPoint.

        Returns the deepest accessibility element at the given device-point
        coordinate. Unlike a client-side tree hit-test, this can return
        elements that the tree walk missed (the SwiftUI tab-bar case), so
        it's the foundation for `probing.probe_container`.

        Misses (no element under the point) return None rather than raising.
        """
        # Admitted like any other operation. Re-entrant, so the probe fan-out
        # inside describe_all is unaffected — but controller_ui calls this
        # directly on the hit-test fast path, and that route would otherwise
        # bypass the bound entirely and queue on the lock until it times out.
        async with self._mgr.admit():
            result = await self._mgr.send(
                {
                    "cmd": "probe-point",
                    "udid": udid,
                    "x": float(x),
                    "y": float(y),
                    "nested": False,
                }
            )
        if not result.get("ok"):
            return None
        tree = result.get("tree")
        # nested=false yields a flat list whose first entry is the hit element.
        if isinstance(tree, list):
            return tree[0] if tree else None
        if isinstance(tree, dict):
            return tree
        return None

    async def tap(self, udid: str, x: float, y: float, hold: float | None = None) -> None:
        """Tap, or with `hold` press for that many seconds: a long press (#251).

        The bridge has read `hold` off the wire all along; nothing sent it.
        """
        cmd: dict = {"cmd": "tap", "udid": udid, "x": x, "y": y}
        if hold is not None:
            cmd["hold"] = float(hold)
        await self._send(cmd)

    async def swipe(
        self,
        udid: str,
        start_x: float,
        start_y: float,
        end_x: float,
        end_y: float,
        duration: float = 0.3,
        hold: float = 0.0,
        edge: str | None = None,
        press: float = 0.0,
    ) -> None:
        """Swipe, optionally holding at the end so the list does not fling.

        See `doSwipe` in sim-bridge.swift for the measurements behind `hold`.

        With `press`, a one-finger touch path that stays at the start that
        long before it moves (#769): the bridge's swipe moves at once.
        """
        if press:
            if edge is not None:
                raise InvalidDeviceRequestError(
                    "an edge swipe cannot press first: the system takes it from the "
                    "edge as it moves", tool="sim-bridge")
            await self.perform_gesture(udid, press_then_drag(
                (start_x, start_y), (end_x, end_y), press, duration, hold))
            return
        cmd = {
                "cmd": "swipe",
                "udid": udid,
                "x1": start_x,
                "y1": start_y,
                "x2": end_x,
                "y2": end_y,
                "duration": duration,
                "hold": hold,
            }
        if edge is not None:
            # The bridge checks the start is at the edge: only it knows the
            # simulator's screen size.
            cmd["edge"] = edge
        await self._send(cmd)

    async def perform_gesture(self, udid: str, plan: Plan) -> None:
        """Send a gesture `server.device.gestures` has already laid out."""
        if plan.paths is not None:
            await self._send({
                "cmd": "touch-paths", "udid": udid, "duration": plan.duration,
                "paths": [[[px, py] for px, py in path] for path in plan.paths],
            })
        else:
            await self._send({
                "cmd": "multi-tap", "udid": udid, "count": plan.count,
                "interval": plan.interval, "points": [[px, py] for px, py in plan.points or []],
            })

    async def type_text(self, udid: str, text: str) -> None:
        await self._send({"cmd": "type", "udid": udid, "text": text})

    async def press_button(self, udid: str, button: str) -> None:
        await self._send({"cmd": "button", "udid": udid, "name": button})

    async def orientation(self, udid: str, set_to: int | None = None) -> tuple[int | None, int]:
        """The interface orientation the screen reports now (UIDeviceOrientation,
        1-4, or None when it cannot be read) and how many built-in panels the
        device has, after turning a one-panel device to `set_to` when given
        (#243). The guest plays the turn out after this answers, so a caller
        that set it polls until the read-back changes."""
        cmd: dict = {"cmd": "orientation", "udid": udid}
        if set_to is not None:
            cmd["set"] = set_to
        result = await self._send(cmd)
        read = result.get("orientation")
        panels = result.get("panels")
        return (read if isinstance(read, int) else None,
                panels if isinstance(panels, int) else 0)

    async def set_hardware_keyboard(self, udid: str, enabled: bool) -> None:
        await self._send(
            {
                "cmd": "set-hardware-keyboard",
                "udid": udid,
                "enabled": enabled,
            }
        )

    async def select_all_and_delete(
        self,
        udid: str,
        x: float,
        y: float,
        element_type: str | None = None,
        identifier: str | None = None,  # unused: this backend clears at (x, y)
    ) -> None:
        """Select all text and delete it. Triple-tap to select, then backspace.

        Reliable in a native text view. A web input frequently does not honour
        the triple-tap as a select-all, and the single backspace then removes
        exactly one character -- measured on a form inside an
        SFSafariViewController, at every tap spacing tried. Callers that need
        the field actually empty should follow with `delete_backwards`.
        """
        # Triple-tap to select all
        for _ in range(3):
            await self._send({"cmd": "tap", "udid": udid, "x": x, "y": y})
            await asyncio.sleep(0.05)
        await asyncio.sleep(0.1)
        # Send backspace (HID usage 0x2A on page 7)
        await self._send({"cmd": "type", "udid": udid, "text": "\x08"})

    async def delete_backwards(self, udid: str, count: int) -> None:
        """Delete `count` characters behind the caret.

        Depends on nothing but the backspace key, so it works where a
        selection-based clear does not. Measured at ~63ms per character, which
        is the bridge's own keystroke cadence; sending more than the field holds
        is harmless, since backspace on an empty field does nothing.
        """
        if count > 0:
            await self._send({"cmd": "type", "udid": udid, "text": "\x08" * count})

    async def screenshot(
        self,
        udid: str,
        quality: float = 0.8,
        scale: int = 1,
    ) -> bytes:
        """Capture a screenshot via IOSurface. Returns raw JPEG bytes."""
        result = await self._send(
            {
                "cmd": "screenshot",
                "udid": udid,
                "quality": quality,
                "scale": scale,
            }
        )
        b64 = result.get("data", "")
        return base64.b64decode(b64)
