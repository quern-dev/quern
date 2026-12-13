"""WdaBackend — HTTP client for WebDriverAgent on physical iOS devices.

Provides the same interface as IdbBackend (describe_all, tap, swipe, etc.)
but communicates with WDA's HTTP API instead of the idb CLI.

Connection strategy:
- iOS 17+ (tunneld devices): Connect directly via tunnel IPv6 address on port 8100
- iOS 16- (usbmuxd devices): Use pymobiledevice3 usbmux forward to create
  a local port → device:8100 tunnel, then connect to localhost:PORT
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import enum
import logging
import re
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import httpx

from server.device.gestures import Plan, check_edge_start, w3c_actions
from server.device.ios.wda_selector import ElementSelector
from server.models import (
    DeviceError,
    InvalidDeviceRequestError,
    WdaAppCrashedError,
    WdaElementNotFoundError,
    WdaElementNotInteractableError,
    WdaError,
    WdaInvalidSessionError,
    WdaKeyboardNotPresentError,
    WdaStaleElementError,
)

logger = logging.getLogger(__name__)

WDA_PORT = 8100

#: The snapshot depth this request last set, per device (#880). WDA's
#: snapshotMaxDepth is one setting on the session, shared by every request
#: on the device, and a query walks at whatever it holds when it runs. A
#: request that set a depth and then queried could be overtaken in between:
#: a deep hit's follow-up lookups ran at another request's shallow depth and
#: missed the element, and a shallow read could walk the full tree. So each
#: query re-applies its own request's depth under the device's depth lock
#: (`_own_depth`). A context variable, so it is the request's -- the
#: deep-hit handoff (`_DEEPENED`) already travels the same way.
_WANTED_DEPTH: contextvars.ContextVar[dict[str, int] | None] = contextvars.ContextVar(
    "_wda_wanted_depth", default=None)
def _want_depth(udid: str, depth: int) -> None:
    """Record `depth` as this request's own on `udid` (#880)."""
    _WANTED_DEPTH.set({**(_WANTED_DEPTH.get() or {}), udid: depth})


#: Devices whose depth lock this context holds, so a section inside a
#: section (`element_attribute`'s query) does not wait on itself.
_DEPTH_HELD: contextvars.ContextVar[frozenset[str]] = contextvars.ContextVar(
    "_wda_depth_held", default=frozenset())
WDA_TIMEOUT = 10.0  # seconds for HTTP requests
# seconds for tap/swipe/type — WDA serializes requests,
# so actions queue behind slow queries
ACTION_TIMEOUT = 25.0
#: XCUIApplication.launch waits for the app to start, and a cold start of a
#: large app on an older phone is measured in seconds, not milliseconds.
LAUNCH_TIMEOUT = 60.0
#: A front-app read is a status check made while waiting on an open; a
#: healthy WDA answers it in about 0.1s (measured on an iPhone 12).
ACTIVE_APP_TIMEOUT = 3.0
# seconds, for everything newer than A13. Measured on an iPhone 15 Pro (A17 Pro,
# iOS 26), WDA built with Xcode 27: 5.15-5.34s across four samples on the home
# screen -- a *denser* tree than the iPhone 11's, 714KB against 448KB, in half
# the time -- and 4.37-4.58s across eight on a 150KB screen.
#
# So the 5.0 this replaces did not fail outright on a modern device; it
# straddled one. Which screen you were on decided whether you got a tree, and
# `element_count: 0` on the busiest screens was the normal outcome. Confirmed by
# asking for the old budget explicitly on the dense screen and getting an empty
# tree, then 641 elements at this one.
#
# Note what those two ranges say about the cost: 4.75x less markup bought 15%
# less time. /source is dominated by a fixed serialization cost on the device,
# so tree size moves it only at the margin -- and transport not at all. The same
# device answered in 4.37s mean over a USB forward and 4.51s over Wi-Fi,
# interleaved against one screen, which is noise.
SOURCE_TIMEOUT = 10.0
# seconds, for A13 and older devices.
#
# The budget is not a latency knob. A timeout here is treated as evidence that
# WDA is hung, and the response is to restart the driver, which reinstalls the
# runner -- so a value set too low does not produce a slow call, it produces an
# empty tree with no error, on every call, permanently. See #170; the rest of
# that cascade is still open and this only stops it firing on ordinary hardware.
#
# Both values have now been wrong twice, and the second time is the interesting
# one. 0.18.0 raised them to 5/10 from a measured 7.52s on an iPhone 11 (iOS
# 26.6.2) on its home screen. Rebuilding WDA under Xcode 27 -- same device, same
# screen, same quern -- moved that to 10.19-10.35s across three samples, so the
# 10.0 floor was under water again within a day. The *toolchain* changed, not
# the device or the tree.
#
# Doubled rather than nudged past the new measurement, because a margin sized to
# the last observation is what produced this situation twice. The real fix is to
# derive the budget from the first successful /source per device and delete
# these constants, which is the open half of #170.
SOURCE_TIMEOUT_SLOW = 20.0

#: How many times to ask `/status` after a `/source` timeout. Not what
#: decides hung-versus-busy -- `WdaLiveness` does that -- but enough that a
#: runner recovering from a restart, which can refuse one ping and answer
#: the next, is not judged on a single sample.
SOURCE_TIMEOUT_PING_ATTEMPTS = 4

#: Seconds between those pings. A constant so a test can drive the retry
#: without paying for it.
SOURCE_TIMEOUT_PING_GAP = 1.0

class WdaLiveness(enum.Enum):
    """What a liveness probe established about a runner.

    Three states rather than a boolean, because the restart decision needs
    to tell "did not answer" from "is not there". WDA serialises, so a
    `/source` big enough to outlast the probe window queues every `/status`
    behind it -- a runner that answers nothing can be perfectly healthy.

    Returned rather than stored. An earlier version kept the evidence in a
    `dict[udid, bool]` on the client and review found three faults in it at
    once: an early return skipped the per-call reset so a later probe
    inherited an older one's verdict, nothing ever cleared it -- not
    `close()`, not `_drop_connection`, not `_restart_wda` -- and the name
    said "last ping" while the value meant "any of four". None of those are
    possible for a value that is computed and handed back.
    """

    #: Answered 200. Healthy.
    ALIVE = "alive"
    #: Accepted the connection but did not finish in time. Busy, not dead --
    #: and busy is what a long tree read looks like from outside.
    BUSY = "busy"
    #: Nothing usable is listening: refused, reset, never completed a
    #: handshake, or answering something other than 200 every time.
    GONE = "gone"


#: `(udid, seconds)` for the tree read on this task, or None if it succeeded.
#:
#: Per-task rather than per-device: two callers can read one device at once,
#: and a device-keyed record belongs to whichever finished last. See
#: `WdaBackend._note_source_timeout`.
_LAST_SOURCE_READ: contextvars.ContextVar[tuple[str, float] | None] = (
    contextvars.ContextVar("quern_last_source_read", default=None)
)
# WDA default is 50 — 25 resolves most screens;
# skeleton fallback handles dense maps
SNAPSHOT_MAX_DEPTH = 25

#: The depth reads made on a caller's behalf use -- tap_element, get_element,
#: wait_for_element -- unless they ask for more. Measured on an iPhone 11 on a
#: 200-row table: 12 reads in 3.9s and holds the tab bar, the controls and
#: every row's identifier; past it the read walks each cell's insides, 1,055
#: elements in 34.5s, and the next tap times out (F35). 11 loses the rows and
#: 10 the tab bar. Deeper nesting is the caller's to ask for.
ACTION_SNAPSHOT_DEPTH = 12
FORWARD_START_PORT = 18100  # base port for usbmux forwards
FORWARD_KILL_GRACE = 3  # seconds to wait for SIGTERM before SIGKILL
IDLE_TIMEOUT = 15 * 60  # 15 minutes
IDLE_CHECK_INTERVAL = 60  # check every 60 seconds


async def _kill_forward(proc: asyncio.subprocess.Process | None) -> None:
    """Stop a usbmux forward subprocess, escalating to SIGKILL.

    SIGTERM alone is not enough and cannot be relied on: measured on eleven
    leaked forwards, every one survived `kill` and needed `kill -9` (#296).
    So a bare `terminate()` is a cleanup that reports success and leaves the
    process running -- this repo's recurring shape, in a teardown path.

    One definition, used by both the failure path in `_start_usbmux_forward`
    and by `close()`, because the two drifted once already: the second had
    the escalation and the first did not.
    """
    if proc is None or proc.returncode is not None:
        return
    proc.terminate()
    try:
        await asyncio.wait_for(proc.wait(), timeout=FORWARD_KILL_GRACE)
        return
    except TimeoutError:
        pass
    except BaseException:
        # Cancelled while waiting out the grace period. SIGTERM has been
        # sent and these children ignore it, so leaving now strands exactly
        # the orphan this function exists to prevent. Escalate first, then
        # let the cancellation through. Reachable on a second Ctrl-C, or
        # from a TaskGroup cancelled while a sibling's cleanup runs.
        proc.kill()
        raise
    proc.kill()
    # Reap it, so the child does not sit as a zombie for the server's life.
    # Bounded: a process that ignores SIGKILL is not ours to fix, and
    # blocking teardown on it would be worse than the leak.
    try:
        await asyncio.wait_for(proc.wait(), timeout=FORWARD_KILL_GRACE)
    except TimeoutError:
        logger.warning("usbmux forward %s survived SIGKILL", proc.pid)

# Class chain queries for the skeleton fallback (when /source times out).
# These use XCTest's native lazy query API and bypass WDA's snapshot mechanism,
# making them safe on screens with 300+ map pins where /source hangs.
_SKELETON_CONTAINER_TYPES = [
    "**/XCUIElementTypeTabBar",
    "**/XCUIElementTypeNavigationBar",
    "**/XCUIElementTypeToolbar",
    "**/XCUIElementTypeAlert",
    "**/XCUIElementTypeSheet",
]
SKELETON_QUERY_TIMEOUT = 8.0  # seconds — busy map: container ~1.6s + children ~4.7s
_ELEMENT_RESPONSE_ATTRIBUTES = "type,label,name,rect,enabled,value"

# iPhone models with A13 chip or older (slower WDA /source).
# A14+ (iPhone 12 and later) are fast enough for the default timeout.
_SLOW_DEVICE_PREFIXES = (
    "iPhone 11", "iPhone XS", "iPhone XR", "iPhone X ",  # trailing space to avoid "XS"/"XR"
    "iPhone SE",  # SE 1st/2nd gen both have A13 or older
    "iPhone 8", "iPhone 7", "iPhone 6",
    "iPad Air 2", "iPad Air (3", "iPad Air (4",  # A14 is iPad Air 4th gen, but borderline
    "iPad mini", "iPad (", "iPad Pro (9", "iPad Pro (10", "iPad Pro (11",
    "iPod",
)


def _is_slow_device(name: str) -> bool:
    """Check if a device name corresponds to an A13 or older chip."""
    # iPhone X (no suffix) needs special handling — "iPhone X" without S/R
    if name == "iPhone X":
        return True
    return name.startswith(_SLOW_DEVICE_PREFIXES)


@dataclass
class _WdaConnection:
    """Cached connection info for a device."""

    base_url: str
    # For usbmux-forwarded connections, track the subprocess so we can kill it
    forward_proc: asyncio.subprocess.Process | None = None
    local_port: int | None = None
    session_id: str | None = None


# W3C error code → WdaError subclass mapping
_W3C_ERROR_MAP: dict[str, type[WdaError]] = {
    "invalid session id": WdaInvalidSessionError,
    "no such element": WdaElementNotFoundError,
    "stale element reference": WdaStaleElementError,
    "element not interactable": WdaElementNotInteractableError,
}


def _parse_wda_error(resp: httpx.Response, udid: str) -> WdaError | None:
    """Inspect an httpx.Response and return a WdaError subclass, or None for 200."""
    if resp.status_code == 200:
        return None

    try:
        body = resp.json()
    except Exception:
        return WdaError(
            f"WDA request failed on {udid[:8]} (HTTP {resp.status_code}): {resp.text[:200]}",
        )

    value = body.get("value", {})
    if isinstance(value, str):
        # Some WDA responses have value as a plain string
        return WdaError(
            f"WDA error on {udid[:8]}: {value[:200]}",
            wda_error="unknown",
            wda_message=value,
        )

    wda_error = value.get("error", "")
    wda_message = value.get("message", "")
    error_lower = wda_error.lower()
    message_lower = wda_message.lower()

    # Direct mapping for known W3C error codes
    for code, cls in _W3C_ERROR_MAP.items():
        if code in error_lower:
            return cls(
                f"WDA error on {udid[:8]}: {wda_message[:200]}",
                wda_error=wda_error,
                wda_message=wda_message,
            )

    # Special cases for "invalid element state"
    if "invalid element state" in error_lower:
        if "keyboard" in message_lower:
            return WdaKeyboardNotPresentError(
                f"WDA error on {udid[:8]}: {wda_message[:200]}",
                wda_error=wda_error,
                wda_message=wda_message,
            )
        return WdaElementNotInteractableError(
            f"WDA error on {udid[:8]}: {wda_message[:200]}",
            wda_error=wda_error,
            wda_message=wda_message,
        )

    # Crash detection
    if "unknown error" in error_lower and "crash" in message_lower:
        return WdaAppCrashedError(
            f"WDA error on {udid[:8]}: {wda_message[:200]}",
            wda_error=wda_error,
            wda_message=wda_message,
        )

    # Anything else non-200
    return WdaError(
        f"WDA error on {udid[:8]} ({wda_error}): {wda_message[:200]}",
        wda_error=wda_error,
        wda_message=wda_message,
    )


class QueryTimedOut(Exception):
    """A bounded element query (`no_resend=True`) ran out of time: it found
    nothing because it did not finish, not because nothing is there (#470)."""


#: How long a runner found alive and not answering is not asked again (#769).
WDA_UNSERVING_S = 60.0

#: Set for a request whose caller asked for WDA (`snapshot_depth`): on an
#: iPhone the push serves, only such a request may start it (#780).
_WDA_ASKED: contextvars.ContextVar[bool] = contextvars.ContextVar("_wda_asked", default=False)


def _runner_alive(udid: str) -> bool:
    """Whether a WDA runner recorded for this device is still running."""
    from server.device.ios.wda import _is_process_alive, read_wda_state

    pid = (read_wda_state().get("runners", {}).get(udid) or {}).get("pid")
    return bool(pid) and _is_process_alive(pid)


def ask_for_wda(asked: bool) -> None:
    """Mark this request as one that asked for WDA, when `asked`. Each request
    runs in a context of its own, so the mark ends with it."""
    if asked:
        _WDA_ASKED.set(True)
#: Seconds a runner that was started, never answered, and was stopped again
#: is not started again behind a read: without it every read on that phone
#: started and stopped one more, 8 s at a time (CodeRabbit on #779).
WDA_FAILED_START_S = 60.0
#: Inside that window, the one quick look that lets a recovered runner be used.
WDA_RECOVERED_PROBE_S = 1.0


class WdaBackend:
    """Speaks WDA's HTTP API for UI automation on physical iOS devices."""

    #: What this backend calls itself in an error. The dispatcher reads it
    #: off whichever backend it selected, so an error can no longer name a
    #: tool that was never involved (#186).
    TOOL_NAME = "wda"

    #: A WDA swipe returns once the app is idle, so a read straight after it
    #: is at rest. Measured on an iPhone 11, including at the end of a list.
    swipe_returns_at_rest = True

    #: W3C pointer actions carry one touch source per finger (#252).
    multitouch = True

    #: A swipe from the screen edge is the system's on a real device (#251).
    edge_swipes = True
    #: Its drag is XCUITest's press-for-duration-then-drag already (#769).
    press_drag = True

    def __init__(self) -> None:
        self._connections: dict[str, _WdaConnection] = {}
        #: Simulators whose UI this backend serves, by the port their WDA
        #: listens on (#336). A simulator shares the Mac's network, so it is
        #: reached on 127.0.0.1 -- none of the tunnel, usbmux or auto-start
        #: machinery below applies.
        self._simulator_ports: dict[str, int] = {}
        self._next_port = FORWARD_START_PORT
        # os_version cache for auto-start — populated by controller
        self._device_os_versions: dict[str, str] = {}
        # device name cache for timeout tuning — populated by controller
        self._device_names: dict[str, str] = {}
        # Idle timeout tracking
        self._last_interaction: dict[str, float] = {}
        self._idle_task: asyncio.Task | None = None
        # Track active snapshotMaxDepth per device to avoid redundant POSTs
        self._current_depth: dict[str, int] = {}
        #: Phones whose WDA was stopped with stop_driver: not started again
        #: behind a read until start_driver (#769).
        self._stopped_on_request: set[str] = set()
        #: Phones whose runner was found alive and not answering, until when
        #: it is not asked again, and what it said (#769).
        self._unserving: dict[str, tuple[float, str]] = {}
        # Phones start_driver was called for: WDA is theirs to use, and to
        # start again, until stop_driver (#780).
        self._started_on_request: set[str] = set()
        # udid -> (until, why) for a runner stopped after it never answered.
        self._failed_start: dict[str, tuple[float, str]] = {}
        # Per-device lock for session creation (prevents parallel _ensure_session races)
        self._session_locks: dict[str, asyncio.Lock] = {}
        #: Per-device lock over a depth and the read that relies on it (#880).
        self._depth_locks: dict[str, asyncio.Lock] = {}
        #: Seconds the last `/source` ran before timing out, per device, or
        #: absent once a read succeeds. Read by the summary so a fallback is
        #: reported rather than passed off as the screen -- see
        #: `_note_source_timeout`.

    def _source_timeout(self, udid: str) -> float:
        """Return the /source timeout for a device, extended for slower chips.

        Was a doubling of the default; it is now set from measurement instead,
        because the observed value on an A13 exceeded the doubled one.
        """
        name = self._device_names.get(udid, "")
        if name and _is_slow_device(name):
            return SOURCE_TIMEOUT_SLOW
        return SOURCE_TIMEOUT

    async def _drop_connection(
        self, udid: str, expected: _WdaConnection | None = None,
    ) -> _WdaConnection | None:
        """Forget a device's connection, killing its forward if it had one.

        `expected` guards against dropping a *newer* connection than the one
        the caller was using. Two requests can be in flight on one device:
        if A fails and reconnects, and B then fails on the old URL, B's drop
        would otherwise remove A's fresh connection and kill the forward A
        is about to use -- turning what used to be a leak into a failed
        request. Pass the connection you actually used, and the drop becomes
        a no-op once it has been replaced.

        **Returns the connection that superseded yours, or None.** That is
        not a convenience: a caller that no-ops and then carries on to build
        its own connection *overwrites* the replacement, orphaning its
        forward -- the same leak this method exists to prevent, one level up.
        Returning the winner makes "someone else already reconnected" a value
        the caller has to handle rather than a case it has to remember.

        **Every** site that drops a `_WdaConnection` goes through here. A
        connection is the only record of its forward -- `close()` reaps what
        is in `self._connections` and nothing else -- so a bare
        `self._connections.pop()` orphans the subprocess immediately and
        permanently.

        That was not a hypothetical: four sites popped without killing, and
        the one that fires on an ordinary transport error (`_request`'s
        reconnect) then calls `_get_base_url`, which takes the next port.
        Measured in the wild: eleven forwards on the unbroken run
        18100-18110, none with a live connection. See #296.

        Kept as one method rather than a rule to remember, because the rule
        was already not being remembered.
        """
        current = self._connections.get(udid)
        if expected is not None and current is not expected:
            # Already replaced by a newer connection; not ours to drop. Hand
            # the caller the winner so it uses that rather than replacing it.
            return current
        conn = self._connections.pop(udid, None)
        self._last_interaction.pop(udid, None)
        if conn is None:
            return None
        try:
            await _kill_forward(conn.forward_proc)
        except Exception:
            logger.warning(
                "Could not stop the usbmux forward for %s", udid[:8],
                exc_info=True,
            )
        return None

    async def close(self) -> None:
        """Shutdown: cancel idle task, delete sessions, kill port-forwards."""
        # Cancel idle timeout task
        if self._idle_task and not self._idle_task.done():
            self._idle_task.cancel()
            try:
                await self._idle_task
            except asyncio.CancelledError:
                pass
            self._idle_task = None

        # Delete active sessions
        for udid, conn in list(self._connections.items()):
            if conn.session_id:
                try:
                    await self.delete_session(udid)
                except Exception:
                    pass

        # Kill port-forward subprocesses. Guarded per connection: one that
        # refuses to die must not strand the rest, nor skip the clear() below.
        for udid, conn in list(self._connections.items()):
            try:
                await _kill_forward(conn.forward_proc)
            except Exception:
                logger.warning(
                    "Could not stop the usbmux forward for %s", udid[:8],
                    exc_info=True,
                )
        self._connections.clear()
        self._last_interaction.clear()
        self._current_depth.clear()

    # ------------------------------------------------------------------
    # Connection management
    # ------------------------------------------------------------------

    def register_simulator(self, udid: str, port: int) -> None:
        """Serve this simulator through WDA on `port` until unregistered."""
        self._simulator_ports[udid] = port
        self._connections.pop(udid, None)

    def unregister_simulator(self, udid: str) -> None:
        self._simulator_ports.pop(udid, None)
        self._connections.pop(udid, None)
        # Per-session state that a later session must not inherit: a stale
        # depth would skip the depth POST on the new session.
        for attr in ("_current_depth", "_last_interaction"):
            store = getattr(self, attr, None)
            if isinstance(store, dict):
                store.pop(udid, None)

    def serves_simulator(self, udid: str) -> bool:
        return udid in self._simulator_ports

    def _wda_mode_hint(self, udid: str) -> str:
        """What a failure means for a simulator in WDA mode, and the way out.

        Its runner can die on its own -- the simulator shut down or rebooted,
        xcodebuild exited -- and nothing unregisters it, so every read then
        fails. Not unregistered here: switching it back to sim-bridge silently
        would change the vocabulary under a caller writing XCUITest selectors.
        So the error says what happened and names both ways forward.
        """
        port = self._simulator_ports.get(udid)
        if port is None:
            return ""
        return (
            f". This simulator is in WDA mode and its WDA (port {port}) is not "
            "answering -- start_driver to restart it, or stop_driver to return "
            "the simulator to the default backend"
        )


    async def _get_base_url(self, udid: str) -> str:
        """Get (or create) the WDA base URL for a device.

        iOS 17+: tries the tunneld IPv6 address directly.
        iOS 16-: starts a usbmux port-forward subprocess.

        If WDA is not reachable and os_version is known, auto-starts the driver.
        A simulator in WDA mode is reached on its own port and never
        auto-started: its runner is started and stopped deliberately, and a
        silent restart would hide that it had died.
        """
        port = self._simulator_ports.get(udid)
        if port is not None:
            # A real connection entry, as for a phone: the session and snapshot
            # depth live on it, and several methods read it directly. Returning
            # the URL alone left those reading a key that was never written --
            # found by the first live read, which raised KeyError.
            base_url = f"http://127.0.0.1:{port}"
            conn = self._connections.get(udid)
            if conn is None or conn.base_url != base_url:
                self._connections[udid] = _WdaConnection(base_url=base_url)
            return base_url
        # A start already under way for this phone is joined before anything
        # is probed: probing first is what brought a second caller to the
        # runner while it was still starting, and failed it there (#667).
        from server.device.ios.wda import start_in_flight

        pending = start_in_flight(udid)
        if pending is not None:
            started = await asyncio.shield(pending)
            if not started.get("ready"):
                raise DeviceError(
                    f"WDA on {udid[:8]} did not start: {started.get('error')}",
                    tool="wda",
                )
        unserving = self._unserving.get(udid)
        if unserving is not None and time.monotonic() < unserving[0]:
            # Before any probe: each costs seconds against a runner that takes
            # connections and does not answer, so the refusal was not at once
            # (review). One quick look, so a runner that has recovered is used
            # straight away rather than refused for the rest of the window.
            base_url = await self._try_tunneld_connection(udid, timeout=WDA_RECOVERED_PROBE_S)
            if base_url:
                self._unserving.pop(udid, None)
                self._connections[udid] = _WdaConnection(base_url=base_url)
                return base_url
            from server.models import WdaRunnerBusyError

            raise WdaRunnerBusyError(self._unserving_message(udid, unserving[1]), tool="wda")
        if udid in self._connections:
            conn = self._connections[udid]

            if conn.forward_proc is not None:
                # usbmux forward — check if process is still alive
                if conn.forward_proc.returncode is None:
                    return conn.base_url
                # Forward proc died — remove and reconnect
                winner = await self._drop_connection(udid, expected=conn)
                if winner is not None:
                    # Someone reconnected while we were checking. Use theirs;
                    # building our own would overwrite it and orphan its
                    # forward. Both branches, so this does not depend on
                    # which of them happens to await today.
                    return winner.base_url
            else:
                # tunneld connection — verify WDA is still reachable
                try:
                    async with httpx.AsyncClient(trust_env=False) as client:
                        resp = await client.get(
                            f"{conn.base_url}/status", timeout=2.0,
                        )
                        if resp.status_code == 200:
                            return conn.base_url
                except Exception:
                    pass
                logger.info(
                    "Cached WDA tunnel stale for %s, reconnecting...", udid[:8],
                )
                winner = await self._drop_connection(udid, expected=conn)
                if winner is not None:
                    # Someone reconnected while we were checking. Use theirs;
                    # building our own would overwrite it and orphan its
                    # forward. Both branches, so this does not depend on
                    # which of them happens to await today.
                    return winner.base_url

        # Try tunneld first (iOS 17+)
        base_url = await self._try_tunneld_connection(udid)
        if base_url:
            self._connections[udid] = _WdaConnection(base_url=base_url)
            return base_url

        # Try usbmux forward (iOS 16-)
        try:
            base_url, proc, port = await self._start_usbmux_forward(udid)
            self._connections[udid] = _WdaConnection(
                base_url=base_url, forward_proc=proc, local_port=port,
            )
            return base_url
        except DeviceError:
            pass

        # Not started where it was stopped on purpose, nor probed again where
        # its runner has just been found alive and not answering (#769).
        self._refuse_auto_start(udid, mode=False)

        # WDA not reachable — try auto-start if we know the os_version
        os_version = self._device_os_versions.get(udid)
        if not os_version:
            raise DeviceError(
                f"WDA not reachable on {udid[:8]} and os_version unknown — "
                "cannot auto-start. Ensure WDA is running on the device.",
                tool="wda",
            )

        _refuse_if_held(udid, "start")
        # Not started where it cannot run: with no Xcode, or none built, the
        # attempt is a failure that names neither (#664).
        from server.tooling.wda_availability import NO_XCODE, wda_unavailable_reason

        reason = await wda_unavailable_reason()
        if reason:
            from server.models import WdaNotSetUpError

            raise WdaNotSetUpError(
                f"This needs WebDriverAgent on {udid[:8]}, and there is none to start: "
                f"{reason}. An iPhone on iOS 27 or later is driven without it"
                + ("; an earlier one needs Xcode installed, then the setup_wda tool."
                   if reason == NO_XCODE else "."),
                tool="wda")
        # No-WDA mode (#780), after "there is no WDA here", which is the more
        # basic answer: start_driver could not help on a Mac without one.
        self._refuse_auto_start(udid)
        logger.info("WDA not reachable on %s, auto-starting driver...", udid[:8])
        from server.device.ios.wda import start_driver

        # The stop is checked again where the start is registered: one that
        # landed during the awaits since _refuse_auto_start would otherwise be
        # followed by a start (CodeRabbit on #773).
        result = await start_driver(udid, os_version,
                                    refuse=lambda: self._stop_since(udid))
        if result.get("status") == "refused":
            self._refuse_auto_start(udid)
            raise DeviceError(f"WDA on {udid[:8]} was not started: {result.get('reason')}",
                              tool="wda")
        if not result.get("ready") and result.get("status") == "already_running":
            # Alive and not answering: every WDA call asked it again, 3 s a
            # time, about every 7 s for as long as the call that wanted WDA
            # lasted -- 94 s once, behind one screen read (#769).
            from server.models import WdaRunnerBusyError

            error = result.get("error") or "it did not answer"
            self._unserving[udid] = (time.monotonic() + WDA_UNSERVING_S, error)
            raise WdaRunnerBusyError(self._unserving_message(udid, error), tool="wda")
        if not result.get("ready"):
            from server.device.ios.coredevice_ax import COREDEVICE_MIN_IOS
            from server.device.ios.wda import _parse_ios_major_version

            try:
                pushed = _parse_ios_major_version(os_version) >= COREDEVICE_MIN_IOS
            except ValueError:
                pushed = False  # unknown: left as it was
            stopped = ""
            if pushed:
                # A runner that never answered, on a phone the accessibility
                # push reads: left running, it held a WDA session on the phone
                # for six hours, through two server restarts, and no read ever
                # used it. Stopped, as a simulator's is.
                from server.device.ios.wda import stop_driver

                await stop_driver(udid)
                self._failed_start[udid] = (
                    time.monotonic() + WDA_FAILED_START_S,
                    result.get("error") or "it did not answer")
                stopped = (" It was stopped again rather than left running on the phone, "
                           f"and is not started again behind a read for {WDA_FAILED_START_S:.0f}s.")
            raise DeviceError(
                f"Auto-started WDA driver on {udid[:8]} but it did not become responsive."
                f"{stopped} Check log: ~/.quern/wda/runner-{udid[:8]}.log",
                tool="wda",
            )

        # Retry connection after auto-start
        self._unserving.pop(udid, None)
        base_url = await self._try_tunneld_connection(udid)
        if base_url:
            self._connections[udid] = _WdaConnection(base_url=base_url)
            return base_url

        # Try usbmux again
        base_url, proc, port = await self._start_usbmux_forward(udid)
        self._connections[udid] = _WdaConnection(
            base_url=base_url, forward_proc=proc, local_port=port,
        )
        return base_url

    def note_stopped(self, udid: str) -> None:
        """stop_driver ran: WDA is not started again behind a read (#769)."""
        self._stopped_on_request.add(udid)
        self._started_on_request.discard(udid)
        self._unserving.pop(udid, None)
        self._failed_start.pop(udid, None)

    def note_started(self, udid: str) -> None:
        """start_driver ran: WDA may be used, and started again, as before."""
        self._stopped_on_request.discard(udid)
        self._started_on_request.add(udid)
        self._unserving.pop(udid, None)
        self._failed_start.pop(udid, None)

    def no_auto_start_reason(self, udid: str) -> str | None:
        """Why WDA would not be started behind a read on this phone now, or
        None: stopped on purpose, a runner just found not answering or just
        stopped for never answering, or no-WDA mode (#780)."""
        refusal = self._refusal(udid)
        return refusal[0] if refusal else None

    def _refusal(self, udid: str, *, mode: bool = True) -> tuple[str, type[DeviceError]] | None:
        """The reason WDA is not started behind a read, with the error type
        it is answered with -- one list, so the two cannot disagree.
        `mode=False` leaves out no-WDA mode, for a caller that first says WDA
        is not available on this Mac at all, which is the more basic reason."""
        from server.models import WdaNotAutoStartedError, WdaNotSetUpError, WdaRunnerBusyError

        if udid in self._stopped_on_request:
            return (f"WDA on {udid[:8]} was stopped with stop_driver, so it is not "
                    "started again behind a read; start_driver to use it"), WdaNotSetUpError
        unserving = self._unserving.get(udid)
        if unserving is not None and time.monotonic() < unserving[0]:
            return self._unserving_message(udid, unserving[1]), WdaRunnerBusyError
        if mode and (reason := self._not_asked_for(udid)):
            return reason, WdaNotAutoStartedError
        failed = self._failed_start.get(udid)
        if failed is not None and time.monotonic() < failed[0]:
            left = max(0, round(failed[0] - time.monotonic()))
            return (f"WDA was started on {udid[:8]} and never answered ({failed[1]}), "
                    "so it was stopped; it is not started again behind a read for "
                    f"{left}s. start_driver tries again now"), WdaRunnerBusyError
        return None

    def _not_asked_for(self, udid: str) -> str | None:
        """Why WDA is not started on its own on this phone, or None (#780).

        On an iPhone the accessibility push serves, WDA starts only for a
        call that asked for it (`snapshot_depth`), for a phone start_driver
        was called for, or with `wda_fallback` set. Everything else that would
        have started it -- a read the push could not make, input HID could not
        send -- is answered with its own failure and this, instead of a WDA
        nobody asked for.
        """
        from server.config import get_device_ui_reader, get_wda_fallback
        from server.device.ios.coredevice_ax import COREDEVICE_MIN_IOS

        if self.serves_simulator(udid) or get_device_ui_reader() != "coredevice":
            return None
        match = re.search(r"\d+", self._device_os_versions.get(udid) or "")
        if not match or int(match.group()) < COREDEVICE_MIN_IOS:
            return None
        if _WDA_ASKED.get() or udid in self._started_on_request or get_wda_fallback():
            return None
        # Only a start is refused: a WDA already there is used. A runner
        # outlives the server, and start_driver's mark does not (review).
        if udid in self._connections or _runner_alive(udid):
            return None
        return (f"{udid[:8]} is in no-WDA mode: on iOS {COREDEVICE_MIN_IOS} and later quern "
                "does not start WebDriverAgent on its own. If this really needs WDA, call "
                "start_driver for this device (WDA is then used for it until stop_driver), "
                "or set \"wda_fallback\": true in ~/.quern/config.json to restore the "
                "automatic fallback on this Mac")

    def in_no_wda_mode(self, udid: str) -> bool:
        """Whether WDA would be refused here for want of being asked (#780)."""
        return self._not_asked_for(udid) is not None

    def forget_unserving(self, udid: str) -> None:
        """Drop a busy runner remembered for this phone: the runner is gone."""
        self._unserving.pop(udid, None)

    def _stop_since(self, udid: str) -> str | None:
        """For start_driver's `refuse`: asked where the start is registered,
        so a stop_driver that landed on the way there is honoured (#773)."""
        return "stopped with stop_driver" if udid in self._stopped_on_request else None

    def auto_start_refusal(self, udid: str, message: str | None = None, *,
                           mode: bool = True) -> DeviceError | None:
        """The typed error refusing to start WDA behind a read, or None: a
        WdaNotSetUpError (400) when stopped on purpose, a WdaRunnerBusyError
        (503) for a runner just found not answering. `message` replaces the
        reason, for a caller that adds its own context."""
        refusal = self._refusal(udid, mode=mode)
        if refusal is None:
            return None
        reason, cls = refusal
        return cls(message or reason, tool="wda")

    def _refuse_auto_start(self, udid: str, *, mode: bool = True) -> None:
        refusal = self.auto_start_refusal(udid, mode=mode)
        if refusal is not None:
            raise refusal

    def _unserving_message(self, udid: str, error: str) -> str:
        until = self._unserving.get(udid, (time.monotonic() + WDA_UNSERVING_S, ""))[0]
        left = max(0, round(until - time.monotonic()))
        return (f"WDA's runner on {udid[:8]} is running but not answering ({error}): "
                "most likely still working on a slow request, such as reading a "
                f"screen too busy for it. It is not asked again for {left}s; "
                "stop_driver, then start_driver, resets it")

    async def _try_tunneld_connection(self, udid: str, timeout: float = 3.0) -> str | None:
        """Try to connect to WDA via the tunneld tunnel address."""
        from server.device.ios.tunneld import get_tunneld_devices, resolve_tunnel_udid

        tunnel_udid = await resolve_tunnel_udid(udid)
        if not tunnel_udid:
            return None

        devices = await get_tunneld_devices()
        tunnels = devices.get(tunnel_udid, [])
        if not tunnels:
            return None

        tunnel_addr = tunnels[0].get("tunnel-address")
        if not tunnel_addr:
            return None

        # IPv6 addresses need brackets in URLs
        base_url = f"http://[{tunnel_addr}]:{WDA_PORT}"

        # Verify WDA is reachable
        try:
            async with httpx.AsyncClient(trust_env=False) as client:
                resp = await client.get(f"{base_url}/status", timeout=timeout)
                if resp.status_code == 200:
                    logger.info("WDA reachable via tunnel at %s", base_url)
                    return base_url
        except Exception:
            logger.debug("WDA not reachable via tunnel address %s", base_url)

        return None

    async def _start_usbmux_forward(
        self, udid: str,
    ) -> tuple[str, asyncio.subprocess.Process, int]:
        """Start a pymobiledevice3 usbmux forward for a pre-iOS 17 device."""
        from server.device.ios.tunneld import find_pymobiledevice3_binary

        binary = find_pymobiledevice3_binary()
        if not binary:
            raise DeviceError(
                "pymobiledevice3 not found — needed for USB port forwarding to WDA. "
                "Install: pipx install pymobiledevice3",
                tool="wda",
            )

        local_port = self._next_port
        self._next_port += 1

        proc = await asyncio.create_subprocess_exec(
            str(binary), "usbmux", "forward",
            str(local_port), str(WDA_PORT),
            "--udid", udid,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

        # From here to the `return`, every exit that is not a success has to
        # kill `proc`. Nothing else will: `close()` reaps the forwards in
        # `self._connections`, and this one is not in there until the caller
        # records it, which only happens if we return.
        #
        # The try starts on the line after the spawn deliberately. It used to
        # start below the sleep, which left a 0.5s window on *every* forward
        # start where a cancellation orphaned the child -- and uvicorn cancels
        # the request task when a client disconnects, so it was reachable
        # rather than theoretical.
        #
        # It also used to catch httpx errors alone, while the non-200 raise
        # sat inside the same try. DeviceError is not an httpx error, so it
        # travelled straight past the cleanup: a device whose WDA answered
        # 500 leaked a forward on every attempt, and the caller swallows the
        # error and retries on the next port, so it also incremented.
        # Measured: eleven orphans on 18100-18110, oldest 6d23h, none with a
        # live connection. See #296.
        try:
            # Give the forward a moment to establish
            await asyncio.sleep(0.5)

            if proc.returncode is not None:
                stderr = (await proc.stderr.read()).decode() if proc.stderr else ""
                raise DeviceError(
                    f"usbmux forward failed for {udid[:8]}: {stderr.strip()}",
                    tool="wda",
                )

            base_url = f"http://localhost:{local_port}"
            async with httpx.AsyncClient(trust_env=False) as client:
                resp = await client.get(f"{base_url}/status", timeout=3.0)
            if resp.status_code != 200:
                raise DeviceError(
                    f"WDA not responding on {udid[:8]} (status {resp.status_code}). "
                    "Ensure WDA is running on the device.",
                    tool="wda",
                )
        except httpx.HTTPError as exc:
            # The base class, not the three subclasses that had been seen:
            # a ProxyError or a ProtocolError is just as fatal here, and
            # naming them one at a time is how this list got short.
            await _kill_forward(proc)
            raise DeviceError(
                f"Cannot connect to WDA on {udid[:8]} ({type(exc).__name__}). "
                "Ensure WDA is running: launch WebDriverAgentRunner on the device.",
                tool="wda",
            ) from exc
        except BaseException:
            # The non-200 DeviceError above, and anything else including
            # cancellation. Re-raised unchanged; this clause exists only so
            # that no path leaves the subprocess behind.
            await _kill_forward(proc)
            raise

        logger.info(
            "WDA reachable via usbmux forward at %s (device %s)",
            base_url, udid[:8],
        )
        return base_url, proc, local_port

    # ------------------------------------------------------------------
    # UI automation methods (matching IdbBackend interface)
    # ------------------------------------------------------------------

    async def _ensure_session(self, udid: str) -> str:
        """Create or return a cached WDA session for this device."""
        # Fast path: session already exists (no lock needed)
        conn = self._connections.get(udid)
        if conn and conn.session_id:
            return conn.session_id

        # Serialize session creation per device to prevent parallel races
        # (e.g. build_screen_skeleton fires 5 concurrent find_elements_by_query)
        if udid not in self._session_locks:
            self._session_locks[udid] = asyncio.Lock()
        async with self._session_locks[udid]:
            # Re-check after acquiring lock (another coroutine may have created it)
            conn = self._connections.get(udid)
            if conn and conn.session_id:
                return conn.session_id

            base_url = await self._get_base_url(udid)
            try:
                async with httpx.AsyncClient(trust_env=False) as client:
                    resp = await client.post(
                        f"{base_url}/session",
                        json={"capabilities": {}},
                        timeout=WDA_TIMEOUT,
                    )
            except httpx.HTTPError as exc:  # base class: a ProxyError is as fatal (#296)
                raise DeviceError(
                    f"WDA session creation failed on {udid[:8]} ({type(exc).__name__})"
                    + self._wda_mode_hint(udid),
                    tool="wda",
                )

            error = _parse_wda_error(resp, udid)
            if error is not None:
                raise DeviceError(
                    f"WDA session creation failed (status {resp.status_code})"
                    + self._wda_mode_hint(udid),
                    tool="wda",
                )

            session_id = resp.json().get("sessionId", "")
            if not session_id:
                session_id = resp.json().get("value", {}).get("sessionId", "")

            logger.info("WDA session created for %s: %s", udid[:8], session_id[:8])

            # Configure WDA settings for better performance on complex screens.
            # snapshotMaxDepth prevents the accessibility tree walk from going
            # 50 levels deep (the WDA default), which deadlocks WDA on MapKit
            # screens with hundreds of annotations.
            # shouldUseCompactResponses=False + elementResponseAttributes ensures
            # element query responses include rect, name, value, enabled — not just
            # type and label.
            try:
                async with httpx.AsyncClient(trust_env=False) as client:
                    resp = await client.post(
                        f"{base_url}/session/{session_id}/appium/settings",
                        json={"settings": {
                            "snapshotMaxDepth": SNAPSHOT_MAX_DEPTH,
                            "shouldUseCompactResponses": False,
                            "elementResponseAttributes": _ELEMENT_RESPONSE_ATTRIBUTES,
                        }},
                        timeout=WDA_TIMEOUT,
                    )
                resp.raise_for_status()
                self._current_depth[udid] = SNAPSHOT_MAX_DEPTH
            except Exception as exc:
                # Not recorded: an error answer used to set the depth on record
                # all the same (#478 review). Unknown, the next set sends.
                self._current_depth.pop(udid, None)
                logger.warning(
                    "Failed to configure WDA settings for %s (%s): the depth is "
                    "unknown, and query results may lack frames",
                    udid[:8], type(exc).__name__,
                )

            # Published only now, configured or not: a request taking the fast
            # path above while this first settings write was in flight set its
            # own depth and read, and then this write put the session at the
            # full depth under the read (CodeRabbit on #884).
            conn = self._connections.get(udid)
            if conn:
                conn.session_id = session_id
            return session_id

    @contextlib.asynccontextmanager
    async def _own_depth(self, udid: str, *, force: bool = False,
                         apply: bool = True) -> AsyncIterator[bool]:
        """Hold the device's depth lock with the session at this request's
        depth (#880): the depth it last set, put back first if another request
        moved it. Yields whether the session is known to be there -- True when
        this request has set none, since then it relies on nothing.

        Taken once per context: a section inside a section re-applies the
        depth and does not wait for the lock it holds. `apply=False` only
        holds the lock, for a caller that sets the depth itself.
        """
        held = _DEPTH_HELD.get()
        if udid in held:
            yield await self._apply_wanted_depth(udid, force) if apply else True
            return
        # Through vars(): a backend made without __init__ (tests build them
        # with __new__) has no dict of its own yet.
        lock = vars(self).setdefault("_depth_locks", {}).setdefault(udid, asyncio.Lock())
        async with lock:
            token = _DEPTH_HELD.set(held | {udid})
            try:
                yield await self._apply_wanted_depth(udid, force) if apply else True
            finally:
                _DEPTH_HELD.reset(token)

    async def _apply_wanted_depth(self, udid: str, force: bool) -> bool:
        """True when the session is at this request's depth, or when it asked
        for the full depth: a set to that which fails is read anyway, as
        `_require_depth` reads it, since a new session starts there."""
        wanted = (_WANTED_DEPTH.get() or {}).get(udid)
        if wanted is None:
            return True
        applied = await self._apply_snapshot_depth(udid, wanted, force=force)
        return applied or wanted >= SNAPSHOT_MAX_DEPTH

    async def _set_snapshot_depth(self, udid: str, depth: int, *, force: bool = False) -> bool:
        """Put the session at `depth` for this request's reads that follow.

        Recorded as the request's own depth, which every query it makes then
        runs at, under the device's depth lock, whatever another request set
        in between (#880). True when the session is known to be at `depth`.
        """
        _want_depth(udid, depth)
        async with self._own_depth(udid, force=force) as at_depth:
            return at_depth

    async def _held_depth_session(self, udid: str) -> str | None:
        """Just before a send inside a held section: this request's depth on
        the session the send will use, or a refusal (adversarial review of
        #884).

        The session can be replaced under a held read -- by this request's
        own reconnect or invalid-session retry, or by a request that holds no
        depth lock, such as a tap -- and a replacement starts at the full
        depth. Put back here, once per send, every one of those is covered.
        Returns the session id to send on; None when the request has set no
        depth, so it relies on nothing.
        """
        if (_WANTED_DEPTH.get() or {}).get(udid) is None:
            return None
        for _ in range(2):
            before = getattr(self._connections.get(udid), "session_id", None)
            applied = await self._apply_wanted_depth(udid, False)
            after = getattr(self._connections.get(udid), "session_id", None)
            if not applied:
                break
            if after is not None and after == before:
                return after
            # Replaced while the depth was going on: once more, on the new one.
        raise DeviceError(
            f"WDA's snapshot depth on {udid[:8]} could not be set on its current "
            "session, so the request was not sent: read at another depth it could "
            "miss the element or walk the full tree. Retry the call.", tool="wda")

    async def _apply_snapshot_depth(self, udid: str, depth: int, *,
                                    force: bool = False) -> bool:
        """Update WDA snapshotMaxDepth if it differs from the current value.

        True when the session is known to be at `depth`. A failure -- an
        error answer as much as no answer -- forgets the depth instead of
        keeping the old one or recording the new: an error answer used to be
        recorded as success, and the next read, believing the session
        shallow, sent nothing and walked the tree at the full depth (#478
        review). Unknown, the next call always sends.
        """
        if not force and self._current_depth.get(udid) == depth:
            return True

        # Raised as before when there is no session to be had at all.
        await self._ensure_session(udid)
        try:
            # Through _request, which reads WDA's error answers and, for a
            # session another client has replaced, makes a new one and sends
            # again. Its own client did neither, so a stale session failed
            # every set -- and every shallow /source behind it (review of the
            # #478 follow-up). A settings write is idempotent: resending is safe.
            # Except after a timeout: WDA answers one request at a time, so a
            # set that times out is waiting behind a walk still running, and
            # the transport's answer -- drop the connection, which kills a
            # phone's forward, and send again behind the same walk -- is the
            # one #470 ruled out. A timeout is a failed set (CodeRabbit, #486).
            await self._request(
                "post", udid, "/appium/settings", use_session=True,
                timeout=WDA_TIMEOUT, raise_on_timeout=True,
                json={"settings": {"snapshotMaxDepth": depth}},
            )
        except (DeviceError, httpx.HTTPError) as exc:
            self._current_depth.pop(udid, None)
            logger.warning(
                "Failed to set snapshotMaxDepth=%d for %s (%s); the depth is unknown "
                "until the next set succeeds", depth, udid[:8], type(exc).__name__,
            )
            return False
        self._current_depth[udid] = depth
        logger.info("WDA snapshotMaxDepth set to %d for %s", depth, udid[:8])
        return True

    async def _require_depth(self, udid: str, depth: int) -> None:
        """Set the depth before a full read, or refuse the read.

        A /source at an unknown depth may be a full-depth walk: 34s on an
        iPhone 11's 200-row table, and a timed-out /source restarts the runner
        (#470). A shallow read the session cannot be put at is refused, with
        the reason, rather than run.

        Sent every time, not taken from the record: /source uses no session,
        so a session another client replaced -- which starts at WDA's own
        default depth -- went unnoticed, and a "depth 12" read came back at
        full depth (measured live: 175 elements where 12 gives 44). A shallow
        full read costs 0.2-4s; the setting, one small request.
        """
        if await self._set_snapshot_depth(udid, depth, force=depth < SNAPSHOT_MAX_DEPTH):
            return
        if depth < SNAPSHOT_MAX_DEPTH:
            raise DeviceError(
                f"Could not set WDA's snapshot depth to {depth} on {udid[:8]}, so the "
                "tree was not read: at an unknown depth it may walk every element "
                "and time out. Retry; if it persists, restart the driver.",
                tool="wda",
            )

    async def delete_session(self, udid: str) -> None:
        """Delete the active WDA session for a device. No-op if no session."""
        conn = self._connections.get(udid)
        if not conn or not conn.session_id:
            return

        session_id = conn.session_id
        try:
            async with httpx.AsyncClient(trust_env=False) as client:
                await client.delete(
                    f"{conn.base_url}/session/{session_id}",
                    timeout=WDA_TIMEOUT,
                )
        except Exception:
            logger.debug("Failed to delete WDA session %s on %s", session_id[:8], udid[:8])

        conn.session_id = None
        self._current_depth.pop(udid, None)
        logger.info("WDA session deleted for %s", udid[:8])

    def _ensure_idle_task(self) -> None:
        """Start the idle checker background task if not already running."""
        if self._idle_task is None or self._idle_task.done():
            self._idle_task = asyncio.create_task(self._idle_checker())

    async def _idle_checker(self) -> None:
        """Background task: clean up idle sessions.

        Deletes the WDA session and clears cached connections, but leaves
        the xcodebuild process running so the next interaction can reconnect
        without a costly reinstall.
        """
        try:
            while True:
                await asyncio.sleep(IDLE_CHECK_INTERVAL)
                now = time.monotonic()
                idle_udids = [
                    udid for udid, last in self._last_interaction.items()
                    if now - last > IDLE_TIMEOUT
                ]
                for udid in idle_udids:
                    logger.info(
                        "WDA idle timeout for %s — deleting session "
                        "(driver stays running)", udid[:8],
                    )
                    try:
                        await self.delete_session(udid)
                    except Exception:
                        pass
                    await self._drop_connection(udid)
        except asyncio.CancelledError:
            return

    async def _request(
        self, method: str, udid: str, path: str,
        use_session: bool = False, timeout: float | None = None,
        raise_on_timeout: bool = False, raise_if_maybe_delivered: bool = False,
        _is_retry: bool = False,
        _is_connection_retry: bool = False,
        **kwargs,
    ) -> httpx.Response:
        """Make an HTTP request to WDA, converting transport errors to DeviceError.

        If use_session=True, prepends /session/{sessionId} to the path.
        If raise_on_timeout=True, re-raises httpx.TimeoutException directly
        instead of wrapping it in DeviceError (so callers can handle timeouts).
        If raise_if_maybe_delivered=True, any transport error that may have
        come after WDA had the request -- everything but a connection that was
        never made (refused, or timed out connecting) -- is re-raised as the
        httpx exception and never re-sent: for a write whose second answer
        would differ from its first (CodeRabbit on #393).

        On WdaInvalidSessionError with use_session=True, automatically clears
        the stale session, creates a new one, and retries once.

        On ConnectError/ReadError, automatically clears the stale connection,
        reconnects via _get_base_url(), and retries once.
        """
        held = path != "/appium/settings" and udid in _DEPTH_HELD.get()
        if use_session:
            session_id = await self._ensure_session(udid)
            if held:
                session_id = await self._held_depth_session(udid) or session_id
            base_url = self._connections[udid].base_url
            url = f"{base_url}/session/{session_id}{path}"
        else:
            if held:
                # /source names no session, and reads at the current one's.
                await self._held_depth_session(udid)
            base_url = await self._get_base_url(udid)
            url = f"{base_url}{path}"
        # Captured before the request so a failure drops *this* connection
        # and not a newer one another request has since established.
        conn_used = self._connections.get(udid)
        try:
            async with httpx.AsyncClient(trust_env=False) as client:
                resp = await getattr(client, method)(
                    url, timeout=timeout or WDA_TIMEOUT, **kwargs,
                )
        except httpx.HTTPError as exc:  # base class: a ProxyError is as fatal (#296)
            if raise_on_timeout and isinstance(exc, httpx.TimeoutException):
                # Caller wants to handle timeouts — don't invalidate connection
                # (WDA may still be alive, just slow on this request)
                raise
            # ConnectTimeout is a TimeoutException, but like a ConnectError it
            # means no connection was made, so nothing reached WDA: it takes
            # the drop-and-retry below. Classed as maybe-delivered, a stale
            # tunnel address would fail every write until something read.
            never_sent = isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout))
            if raise_if_maybe_delivered and not never_sent:
                if not isinstance(exc, httpx.TimeoutException):
                    # The connection itself failed; a slow one is kept.
                    await self._drop_connection(udid, expected=conn_used)
                raise
            # Connection lost — invalidate cached connection, and kill
            # its forward: this fires on ordinary transport errors and
            # the reconnect below takes the next port (#296).
            await self._drop_connection(udid, expected=conn_used)

            # Cleanup widened to every HTTPError; the *retry* deliberately
            # did not. RemoteProtocolError ("server disconnected without
            # sending a response") and DecodingError arrive *after* WDA has
            # the request, so re-sending is re-executing: type_text types
            # twice, a tap taps twice. tap/swipe/type/press all reach here
            # with raise_on_timeout=False. The pre-existing set is already
            # ambiguous for writes (#74); this must not add to it.
            retryable = isinstance(
                exc, (httpx.ConnectError, httpx.ReadError, httpx.TimeoutException),
            )
            if retryable and not _is_connection_retry:
                self._current_depth.pop(udid, None)
                logger.info(
                    "WDA transport error on %s (%s), reconnecting",
                    udid[:8], type(exc).__name__,
                )
                return await self._request(
                    method, udid, path, use_session=use_session,
                    timeout=timeout, raise_on_timeout=raise_on_timeout,
                    raise_if_maybe_delivered=raise_if_maybe_delivered,
                    _is_retry=_is_retry,
                    _is_connection_retry=True,
                    **kwargs,
                )

            if not retryable:
                # Not retried on purpose: this error arrived after WDA had
                # the request, so re-sending could re-execute it (#74).
                raise DeviceError(
                    f"WDA connection failed on {udid[:8]} "
                    f"({type(exc).__name__}). The request may already have "
                    "run on the device, so it was not retried. Ensure WDA is "
                    "running and re-issue it yourself if it is safe to repeat.",
                    tool="wda",
                ) from exc
            raise DeviceError(
                f"WDA connection failed on {udid[:8]} ({type(exc).__name__}) "
                "after reconnect attempt. Ensure WDA is running on the device.",
                tool="wda",
            ) from exc

        # Track interaction for idle timeout
        self._last_interaction[udid] = time.monotonic()
        self._ensure_idle_task()

        error = _parse_wda_error(resp, udid)
        if error is not None:
            # Session recovery: if the session went stale, clear it and retry once
            if (
                isinstance(error, WdaInvalidSessionError)
                and use_session
                and not _is_retry
            ):
                conn = self._connections.get(udid)
                if conn:
                    conn.session_id = None
                self._current_depth.pop(udid, None)
                logger.info("WDA session invalid on %s, recovering", udid[:8])
                # Inside a held section the retry puts the request's depth
                # on the replacement session first (`_held_depth_session`).
                return await self._request(
                    method, udid, path, use_session=True,
                    timeout=timeout, raise_on_timeout=raise_on_timeout,
                    raise_if_maybe_delivered=raise_if_maybe_delivered,
                    _is_retry=True,
                    _is_connection_retry=_is_connection_retry,
                    **kwargs,
                )
            raise error

        return resp

    async def _write(
        self, udid: str, path: str, *, action: str, json: dict,
        timeout: float = 0.0,
    ) -> httpx.Response:
        """POST a write that must not run twice, and say so if it may have.

        `_request` re-sends a request once after a timeout or a read error, on
        a fresh connection -- right for a read, wrong for a write. Both errors
        can arrive *after* WDA has the request, so re-sending runs it again: a
        tap lands twice, text is typed twice, a second Home press opens the app
        switcher (#407; #74 is the same ambiguity on sim-bridge). Only a
        connection that was never made, which never reached WDA, is still
        retried.

        Anything else is a `DeviceError` saying the action may have been
        performed, or may still be: after a timeout WDA can be holding it
        behind a slow request. Re-issuing it is the caller's call, made after looking
        at the screen, because only the caller can tell whether a second one is
        safe.
        """
        try:
            return await self._request(
                "post", udid, path, use_session=True,
                timeout=timeout or ACTION_TIMEOUT,
                raise_if_maybe_delivered=True, json=json,
            )
        except httpx.HTTPError as exc:
            raise DeviceError(
                f"WDA did not answer the {action} on {udid[:8]} ({type(exc).__name__}). "
                "It may already have been performed, or still be pending behind a "
                "slow request, so it was not sent again. Read the UI tree before "
                "repeating it -- a screenshot can show the screen from before it.",
                tool="wda",
            ) from exc

    def _note_source_timeout(self, udid: str, seconds: float) -> None:
        """Record that *this* tree read timed out and fell back.

        The fallback returns a container skeleton, which is frequently empty
        -- and an empty result is exactly what a genuinely blank screen
        returns. `element_count: 0` with no error is the reason #170 took a
        long time to diagnose: every symptom said the device was fine and
        the screen was empty, when the read had simply not finished.

        Scoped to the read rather than the device. It began as a
        `dict[udid, seconds]`, which is wrong under concurrency and was
        caught in review: two callers can read one device at once, and the
        device-wide entry belongs to whichever finished last. A timed-out
        read whose neighbour then succeeded returned a fallback with no
        `degraded` at all, and a successful read could be labelled degraded
        by its neighbour's failure. Both are worse than the bug this field
        exists to report, because they are wrong rather than merely silent.

        A `ContextVar` is the right scope: asyncio copies the context per
        task, so each request carries its own answer and no lock is needed.
        The udid travels with it so a value set for one device cannot be
        read back for another.
        """
        _LAST_SOURCE_READ.set((udid, seconds))

    def _clear_source_timeout(self, udid: str) -> None:
        """Record that this read succeeded, so nothing reports it degraded."""
        _LAST_SOURCE_READ.set(None)

    def source_timed_out(self, udid: str) -> float | None:
        """Seconds *this caller's* tree read burned before falling back."""
        seen = _LAST_SOURCE_READ.get()
        if seen is None:
            return None
        seen_udid, seconds = seen
        return seconds if seen_udid == udid else None

    async def probe_wda(
        self, udid: str, *, attempts: int = 1, timeout: float = 2.0,
        gap: float | None = None,
    ) -> WdaLiveness:
        """What `/status` says about this runner.

        One 2s ping by default, which is the right question for "is this
        thing alive at all".

        `attempts` exists for the caller that has just had a *different*
        endpoint time out. A runner part-way through building a large
        accessibility tree can miss a 2s ping while being perfectly healthy
        -- `/source` on an iPhone 11 measures 10.19-10.35s under Xcode 27 --
        and the old single ping declared that runner hung. The cost of being
        wrong is not a retry: `_restart_wda` reinstalls the runner through
        `xcodebuild`, so a slow read destroyed the device's automation
        rather than degrading it (#170).

        Asking more than once is not what distinguishes busy from dead --
        review established that no window can, because WDA serialises and a
        long enough tree queues every ping behind it. The verdict does that.
        The extra attempts buy something narrower: a runner recovering from
        a restart can refuse one ping and answer the next, and one ping
        would have called that gone.

        Cost: nothing when the runner answers, since the first attempt does
        not sleep. About nine seconds otherwise -- and that is now paid on
        every timed-out read that will *not* restart, which is the common
        case, so it is a real cost rather than a prelude to a reinstall.
        """
        conn = self._connections.get(udid)
        if not conn:
            try:
                base_url = await self._get_base_url(udid)
            except DeviceError:
                # Not even addressable. The strongest evidence available that
                # there is nothing to talk to -- and the old code returned a
                # bare False here, which the caller could not tell from "did
                # not answer in time".
                return WdaLiveness.GONE
        else:
            base_url = conn.base_url

        pause = SOURCE_TIMEOUT_PING_GAP if gap is None else gap
        saw_busy = False
        for attempt in range(max(1, attempts)):
            if attempt:
                await asyncio.sleep(pause)
            try:
                async with httpx.AsyncClient(trust_env=False) as client:
                    resp = await client.get(f"{base_url}/status", timeout=timeout)
                    if resp.status_code == 200:
                        return WdaLiveness.ALIVE
                    # Answering, but not with anything usable. Persistent
                    # non-200 is a state this file has met before: a runner
                    # returning 500 leaked eleven port-forwards (#296), and
                    # the two other reachability probes here both require a
                    # 200. A single bad status is not enough, which is why
                    # this does not set `saw_busy` and does not return.
            except httpx.ConnectTimeout:
                # A handshake that never completed. Nothing accepted the
                # connection, which is this criterion's own definition of
                # gone, even though httpx files it under TimeoutException.
                pass
            except httpx.TimeoutException:
                # Read/write/pool: something accepted the connection and is
                # taking its time. That is exactly what a runner serialising
                # a large /source behind this ping looks like.
                saw_busy = True
            except httpx.TransportError:
                # Refused, reset, protocol error: nothing usable is there.
                pass
            except Exception:  # noqa: BLE001
                # An unknown failure is not evidence of death, and the cost
                # of being wrong here is a reinstall.
                saw_busy = True

        # Any evidence that something accepted a connection outweighs the
        # rest. A runner that refuses one ping mid-restart and then answers
        # slowly is recovering, not gone -- restarting it there is the bug
        # this whole change exists to remove.
        return WdaLiveness.BUSY if saw_busy else WdaLiveness.GONE

    async def _is_wda_responsive(
        self, udid: str, *, attempts: int = 1, timeout: float = 2.0,
        gap: float | None = None,
    ) -> bool:
        """Whether WDA answered `/status`. See `probe_wda` for the detail."""
        probe = await self.probe_wda(
            udid, attempts=attempts, timeout=timeout, gap=gap,
        )
        return probe is WdaLiveness.ALIVE

    async def _restart_wda(self, udid: str) -> None:
        """Stop and restart the WDA driver for a device, clearing cached connection."""
        from server.device.ios.wda import start_driver, stop_driver

        if udid in self._stopped_on_request:
            # A read already in flight when stop_driver landed reached this
            # and started WDA again behind it (review).
            logger.info("WDA on %s was stopped with stop_driver: not restarted", udid[:8])
            return
        _refuse_if_held(udid, "restart")

        # Clear cached connection
        await self._drop_connection(udid)

        os_version = self._device_os_versions.get(udid)
        if not os_version:
            logger.warning("Cannot restart WDA on %s — os_version unknown", udid[:8])
            return

        try:
            await stop_driver(udid)
        except Exception:
            logger.debug("stop_driver failed for %s (may already be dead)", udid[:8])

        # Checked again where the start is registered, with no await between:
        # a stop_driver that landed during the awaits above would otherwise
        # find no start to wait for, and WDA started behind it (CodeRabbit on
        # #773).
        result = await start_driver(udid, os_version,
                                    refuse=lambda: self._stop_since(udid))
        if result.get("status") == "refused":
            logger.info("WDA on %s was stopped with stop_driver: not restarted", udid[:8])
            return
        if not result.get("ready"):
            logger.warning(
                "WDA restart on %s: driver started but not responsive", udid[:8],
            )

    async def screenshot(self, udid: str, timeout: float = 5.0) -> bytes:
        """The screen as PNG, from WDA itself.

        For comparing frames inside a sweep (#475): measured at 0.07s on a
        simulator and 0.10s on an iPhone 11, where the general capture path
        (simctl, pymobiledevice3) took 0.4s and 1.0s.

        A timeout raises rather than dropping the connection and re-sending:
        WDA may be busy behind a deep query, and the re-send drops a phone's
        forward (#470 review). The sweep treats a failed frame as unknown.
        """
        import base64

        try:
            resp = await self._request(
                "get", udid, "/screenshot", timeout=timeout, raise_on_timeout=True,
            )
        except httpx.TimeoutException as exc:
            raise DeviceError(f"WDA screenshot timed out on {udid[:8]}", tool="wda") from exc
        value = resp.json().get("value")
        if not isinstance(value, str):
            raise DeviceError(f"WDA returned no screenshot on {udid[:8]}", tool="wda")
        return base64.b64decode(value)

    async def capture_frame(self, udid: str, timeout: float) -> bytes:
        """The screen as PNG, through the connection already set up -- and
        nothing else (#502).

        For the frame `tap_element` takes before each tap: one sessionless
        `GET /screenshot` on the cached base URL. No `/status` check, no
        reconnect, no retry and no driver start, which `screenshot` (through
        `_request` and `_get_base_url`) may all do: a capture that timed out
        mid-recovery could leave an `xcodebuild` running. Raises on anything
        else, which the caller reads as "no frame".
        """
        import base64

        conn = self._connections.get(udid)
        if conn is None:
            raise DeviceError(f"no WDA connection to {udid[:8]}", tool="wda")
        async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
            resp = await client.get(f"{conn.base_url}/screenshot")
        resp.raise_for_status()
        value = resp.json().get("value")
        if not isinstance(value, str):
            raise DeviceError(f"WDA returned no screenshot on {udid[:8]}", tool="wda")
        return base64.b64decode(value)

    #: The scroll containers a sweep can scroll by element, in the order asked.
    SCROLL_CONTAINER_TYPES = ("CollectionView", "Table", "ScrollView")

    async def find_scroll_container(
        self, udid: str, depths: tuple[int, ...],
        point: tuple[float, float] | None = None,
    ) -> tuple[str, int] | None:
        """The scroll container under `point` -- the innermost, if they nest --
        and the depth it was found at.

        For a sweep's element scroll (#475). Measured: 0.01-0.5s on a
        simulator and 0.2-1.6s on an iPhone 11 per query, the dearest being
        the Table on a 200-row table. iOS 26 Settings' container appears only
        at 25, so the caller passes the depths to try in turn. Each query is
        bounded and never re-sent. A timeout ends the search: WDA may still be
        walking, and the next query would queue behind it (#470). Leaves the
        session at the last depth tried.

        Under the point, because the swipe scrolls whatever is under the
        finger: the largest container on screen can be an outer pager, and
        scrolling it moves nothing, which the sweep would then believe.
        """
        def under(f: dict) -> bool:
            if point is None:
                return True
            x, y, w, h = (f["frame"][k] for k in ("x", "y", "width", "height"))
            return x <= point[0] <= x + w and y <= point[1] <= y + h

        for depth in depths:
            await self._set_snapshot_depth(udid, depth)
            found: list[dict] = []
            for kind in self.SCROLL_CONTAINER_TYPES:
                try:
                    found += await self.find_elements_by_query(
                        udid, "class name", f"XCUIElementType{kind}",
                        timeout=5.0, no_resend=True,
                    )
                except QueryTimedOut:
                    return None
            found = [f for f in found
                     if f.get("_wda_element_id") and f.get("frame") and under(f)]
            if found:
                inner = min(found, key=lambda f: f["frame"]["width"] * f["frame"]["height"])
                return inner["_wda_element_id"], depth
        return None

    async def scroll_element(
        self, udid: str, element_id: str, direction: str, distance: float,
    ) -> None:
        """XCUITest's own scroll of one container, by a share of its height.

        For a sweep (#475): it is the one gesture measured never to be dropped,
        to travel the same distance every time, and to return with the list at
        rest -- on a simulator and an iPhone 11, across a full table, a lazy
        list and Settings. WDA's drag is faster but the app ignored up to half
        of them, and WDA's element swipe returned while the list still flung.
        The session must be at the depth the container was found at: WDA looks
        the element up again before scrolling. A write, so never re-sent.
        Held at that depth through the write (#880 review).
        """
        async with self._own_depth(udid):
            await self._write(
                udid, f"/wda/element/{element_id}/scroll", action="scroll",
                json={"direction": direction, "distance": distance},
            )

    async def find_elements_by_query(
        self, udid: str, using: str, value: str,
        *, scope_element_id: str | None = None, timeout: float | None = None,
        no_resend: bool = False,
    ) -> list[dict]:
        """Query WDA for elements using a locator strategy.

        Wraps POST /session/{id}/elements (or /element/{id}/elements for scoped).
        Supports: 'class chain', 'class name', 'accessibility id', 'predicate string'.

        Returns idb-format dicts with _wda_element_id preserved for scoped child queries.
        Timeout/non-200 returns [] — graceful degradation.
        """
        if scope_element_id:
            path = f"/element/{scope_element_id}/elements"
        else:
            path = "/elements"

        try:
            async with self._own_depth(udid) as at_depth:
                if not at_depth:
                    # Its depth could not be put back: read at another
                    # request's, it could miss, or walk the full tree. Not
                    # found, as a failed query is (CodeRabbit on #884).
                    logger.info("Element query not sent at an unknown depth (%s=%s) on %s",
                                using, value, udid[:8])
                    return []
                resp = await self._request(
                    "post", udid, path, use_session=True,
                    timeout=timeout or SKELETON_QUERY_TIMEOUT,
                    # `no_resend`: a timeout is an answer, not a dropped line.
                    # The default re-sends once on a fresh connection, which
                    # on a slow walk queues a second one behind the first on
                    # WDA's one-at-a-time runner and drops a phone's forward
                    # (#470 review).
                    raise_on_timeout=no_resend,
                    json={"using": using, "value": value},
                )
        except httpx.TimeoutException as exc:
            logger.info("Element query timed out, not re-sent (%s=%s) on %s",
                        using, value, udid[:8])
            # Said, not inferred from elapsed time: a retry that times out after
            # a quick first query looked like a fast miss (CodeRabbit, #474).
            raise QueryTimedOut(f"{using}={value}") from exc
        except (DeviceError, WdaError):
            logger.debug("Element query failed (%s=%s) on %s", using, value, udid[:8])
            return []

        elements = resp.json().get("value", [])
        results: list[dict] = []
        for el in elements:
            # Determine type: prefer element's own 'type' field
            # (available with compact responses off)
            raw_type = el.get("type", "") or value
            # Class chain values like "**/XCUIElementTypeTabBar" — extract just the type
            el_type = raw_type.rsplit("/", 1)[-1] if "/" in raw_type else raw_type
            mapped = _map_wda_element_from_query(el, el_type)
            if mapped:
                # If found via 'accessibility id', the identifier IS the query value.
                # WDA often echoes the class name in 'name' instead of the real
                # accessibilityIdentifier, causing the mapper to discard it.
                if using == "accessibility id" and not mapped.get("AXUniqueId"):
                    mapped["AXUniqueId"] = value
                # Preserve WDA element UUID for scoped child queries
                wda_id = (el.get("ELEMENT")
                          or el.get("element-6066-11e4-a52e-4f735466cecf"))
                if wda_id:
                    mapped["_wda_element_id"] = wda_id
                results.append(mapped)

        return results

    async def build_screen_skeleton(self, udid: str) -> list[dict]:
        """Build a lightweight screen description using class chain queries.

        Two-phase approach:
        1. Query all container types (TabBar, NavBar, Toolbar, Alert, Sheet) in parallel
        2. Query descendant buttons scoped to each container type sequentially

        Returns flat idb-format list. Gracefully handles missing containers
        (Alert/Sheet usually absent). Strips _wda_element_id before returning.
        """
        start = time.perf_counter()

        # Phase 1: find containers in parallel
        container_tasks = [
            self.find_elements_by_query(udid, "class chain", chain)
            for chain in _SKELETON_CONTAINER_TYPES
        ]
        container_results = await asyncio.gather(*container_tasks, return_exceptions=True)

        # Collect containers with their WDA element IDs
        containers: list[dict] = []
        for result in container_results:
            if isinstance(result, Exception):
                continue
            for el in result:
                if el.get("_wda_element_id"):
                    containers.append(el)

        # Phase 2: find children using unscoped class chain queries.
        # Must bump snapshotMaxDepth — at depth=10, TabBar buttons are invisible
        # because some apps nest them inside Other wrappers.
        # Run sequentially: WDA serializes queries internally, so parallel
        # queries share the same timeout budget and the second one times out.
        await self._set_snapshot_depth(udid, 50)
        try:
            container_types = list(dict.fromkeys(
                c["type"].replace("XCUIElementType", "")
                for c in containers if c.get("type")
            ))
            child_results: list[list[dict] | Exception] = []
            for c_type in container_types:
                try:
                    result = await self.find_elements_by_query(
                        udid, "class chain",
                        f"**/XCUIElementType{c_type}/**/XCUIElementTypeButton",
                    )
                    child_results.append(result)
                except Exception as exc:
                    child_results.append(exc)
        finally:
            await self._set_snapshot_depth(udid, SNAPSHOT_MAX_DEPTH)

        # Dedupe children by WDA element ID (multiple type queries may return same element)
        seen_ids: set[str] = set()
        all_children: list[dict] = []
        for result in child_results:
            if isinstance(result, Exception):
                continue
            for child in result:
                wda_id = child.get("_wda_element_id", "")
                if wda_id and wda_id in seen_ids:
                    continue
                if wda_id:
                    seen_ids.add(wda_id)
                all_children.append(child)

        # Build flat result list: containers + their children
        flat: list[dict] = []
        for container in containers:
            c = {k: v for k, v in container.items() if k != "_wda_element_id"}
            flat.append(c)

        for child in all_children:
            c = {k: v for k, v in child.items() if k != "_wda_element_id"}
            flat.append(c)

        elapsed = (time.perf_counter() - start) * 1000
        logger.info(
            "[PERF] wda.build_screen_skeleton: %d elements (%d containers) in %.1fms (device %s)",
            len(flat), len(containers), elapsed, udid[:8],
        )
        return flat

    async def describe_all(
        self, udid: str, *,
        snapshot_depth: int | None = None,
        source_timeout: float | None = None,
        # Accepted for interface parity with SimBridgeBackend and IdbBackend,
        # and ignored: XCUITest's /source enumerates container children, so there is
        # nothing to probe and nothing for the caller to switch off.
        probe: bool = True,
    ) -> list[dict]:
        """Get all UI elements as flat dicts in idb format.

        Fetches WDA's /source?format=json, flattens the nested tree,
        and converts field names to match idb's describe-all output.

        If /source times out (common on complex screens like MapKit),
        falls back to targeted element queries by class name.

        Args:
            snapshot_depth: WDA accessibility tree depth (1-50). If provided
                and different from current, updates WDA settings before fetching.
        """
        # Always ensure depth is set — covers stale sessions where the
        # settings POST in _ensure_session failed silently.
        target_depth = snapshot_depth if snapshot_depth is not None else SNAPSHOT_MAX_DEPTH
        effective_timeout = (
            source_timeout if source_timeout is not None
            else self._source_timeout(udid)
        )
        start = time.perf_counter()
        try:
            # The depth and the read in one section, so no other request's
            # depth lands between them (#880). The fallback below runs outside
            # it: its probes and queries take the lock as they need it.
            # Only the lock: `_require_depth` sets this read's depth itself,
            # so the request's previous one is not put back first.
            async with self._own_depth(udid, apply=False):
                await self._require_depth(udid, target_depth)
                start = time.perf_counter()
                resp = await self._request(
                    "get", udid, "/source", params={"format": "json"},
                    timeout=effective_timeout, raise_on_timeout=True,
                )
        except httpx.TimeoutException:
            elapsed = (time.perf_counter() - start) * 1000
            logger.warning(
                "[PERF] wda /source timed out after %.0fms on %s — falling back to element queries",
                elapsed, udid[:8],
            )

            # A slow /source is not evidence of a hung runner, and the
            # recovery is expensive enough that guessing wrong is worse than
            # the fault: `_restart_wda` reinstalls through xcodebuild. So the
            # runner gets several chances to answer, spread over a window
            # wider than the read that just timed out -- it may still be
            # finishing that very tree.
            self._note_source_timeout(udid, elapsed / 1000)
            # GONE, not merely un-ALIVE. WDA serialises, so a tree that
            # outlasts the probe window queues every ping behind it -- and a
            # rule that restarts once a clock runs out reinstalls a healthy
            # runner no matter how long the clock is.
            liveness = await self.probe_wda(
                udid, attempts=SOURCE_TIMEOUT_PING_ATTEMPTS,
            )
            if liveness is WdaLiveness.GONE:
                logger.warning("WDA hung on %s, restarting driver...", udid[:8])
                await self._restart_wda(udid)
            else:
                logger.warning(
                    "wda /source timed out on %s but the runner is %s, not "
                    "gone; leaving it alone and falling back to element "
                    "queries",
                    udid[:8], liveness.value,
                )

            return await self.build_screen_skeleton(udid)

        self._clear_source_timeout(udid)
        data = resp.json()
        # WDA returns {"value": {...tree...}, "sessionId": ...}
        tree = data.get("value", data)

        flat = flatten_wda_tree(tree)
        elapsed = (time.perf_counter() - start) * 1000
        logger.info(
            "[PERF] wda.describe_all: %d elements in %.1fms (device %s)",
            len(flat), elapsed, udid[:8],
        )
        return flat

    async def describe_all_nested(
        self, udid: str, *,
        snapshot_depth: int | None = None,
        source_timeout: float | None = None,
    ) -> list[dict]:
        """Get UI elements with hierarchy preserved, in idb-compatible format.

        Falls back to flat element queries if /source times out.

        Args:
            snapshot_depth: WDA accessibility tree depth (1-50). If provided
                and different from current, updates WDA settings before fetching.
            source_timeout: Override /source timeout in seconds (default: auto per device).
        """
        target_depth = snapshot_depth if snapshot_depth is not None else SNAPSHOT_MAX_DEPTH
        effective_timeout = (
            source_timeout if source_timeout is not None
            else self._source_timeout(udid)
        )
        start = time.perf_counter()
        try:
            # The depth and the read in one section, so no other request's
            # depth lands between them (#880). The fallback below runs outside
            # it: its probes and queries take the lock as they need it.
            # Only the lock: `_require_depth` sets this read's depth itself,
            # so the request's previous one is not put back first.
            async with self._own_depth(udid, apply=False):
                await self._require_depth(udid, target_depth)
                start = time.perf_counter()
                resp = await self._request(
                    "get", udid, "/source", params={"format": "json"},
                    timeout=effective_timeout, raise_on_timeout=True,
                )
        except httpx.TimeoutException:
            elapsed = (time.perf_counter() - start) * 1000
            logger.warning(
                "[PERF] wda /source timed out after %.0fms on %s "
                "(nested) — falling back to element queries",
                elapsed, udid[:8],
            )

            # Identical reasoning to `describe_all` above, and this route had
            # none of it until a review asked which call site the fix forgot.
            # `get_ui_tree(children_of=...)` reaches only here, so a nested
            # read on a slow-but-healthy runner reinstalled it exactly as the
            # flat read used to.
            self._note_source_timeout(udid, elapsed / 1000)
            # Same criterion as the flat read above.
            nested_liveness = await self.probe_wda(
                udid, attempts=SOURCE_TIMEOUT_PING_ATTEMPTS,
            )
            if nested_liveness is WdaLiveness.GONE:
                logger.warning("WDA hung on %s, restarting driver...", udid[:8])
                await self._restart_wda(udid)
            else:
                logger.warning(
                    "wda /source timed out on %s (nested) but the runner is "
                    "%s, not gone; leaving it alone",
                    udid[:8], nested_liveness.value,
                )

            # Fallback returns flat list — no hierarchy, but better than an error
            return await self.build_screen_skeleton(udid)

        self._clear_source_timeout(udid)
        data = resp.json()
        tree = data.get("value", data)

        # Convert to idb-format but keep children nested
        return convert_wda_tree_nested(tree)

    async def describe_point(self, udid: str, x: float, y: float) -> dict | None:
        """Get the UI element at specific coordinates.

        WDA has no direct describe-point. We fetch the full tree and find
        the deepest element whose frame contains (x, y).
        """
        try:
            elements = await self.describe_all(udid)
        except DeviceError:
            return None

        return find_element_at_point(elements, x, y)

    async def tap(self, udid: str, x: float, y: float, hold: float | None = None) -> None:
        """Tap at coordinates via WDA; with `hold`, a long press (#251).

        A long press is XCUITest's press-for-duration, and is never re-sent: one
        that WDA may already have performed would open a context menu twice,
        or open it and then select from it (#407).
        """
        if hold is None:
            await self._write(udid, "/wda/tap", action="tap", json={"x": x, "y": y})
            return
        await self._write(udid, "/wda/touchAndHold", action="long press",
                          json={"x": x, "y": y, "duration": float(hold)},
                          timeout=ACTION_TIMEOUT + float(hold))

    async def swipe(
        self,
        udid: str,
        start_x: float,
        start_y: float,
        end_x: float,
        end_y: float,
        duration: float = 0.5,
        hold: float = 0.0,
        edge: str | None = None,
        press: float = 0.0,
    ) -> None:
        """Swipe gesture via WDA.

        `press` is how long the finger is held at the start before it drags
        (#769). WDA's drag is XCUITest's `press(forDuration:thenDragTo:)`,
        whose duration is that press, so `press` is sent as it; without one,
        `duration` is, as before. That drag cannot rest at the end, so with
        `hold` it is `pressAndDragWithVelocity`, which can: the press, a speed
        that covers the distance in `duration`, and the hold.

        Without `hold`, WDA's drag is
        XCUITest's press-then-drag, not a flick: measured on an iPhone 11, a
        358pt drag moved the list 349pt, and nothing was moving once the call
        returned, including at the end of a list.

        An `edge` swipe needs nothing more than its start at that edge: the
        device decides from there that it is the system's. Measured on an
        iPhone 12: a drag from x=1 popped a navigation stack (#251).
        """
        if edge is not None:
            width, height = await self._window_size(udid)
            check_edge_start(edge, start_x, start_y, width, height, tool="wda")
        if hold:
            distance = ((end_x - start_x) ** 2 + (end_y - start_y) ** 2) ** 0.5
            await self._write(udid, "/wda/pressAndDragWithVelocity", action="swipe", json={
                "fromX": start_x, "fromY": start_y, "toX": end_x, "toY": end_y,
                # XCUITest's press needs a little time to register as one.
                "pressDuration": press if press else 0.05,
                "velocity": max(distance / max(duration, 0.05), 1.0),
                "holdDuration": hold,
            }, timeout=ACTION_TIMEOUT + press + duration + hold)
            return
        await self._write(udid, "/wda/dragfromtoforduration", action="swipe", json={
            "fromX": start_x,
            "fromY": start_y,
            "toX": end_x,
            "toY": end_y,
            "duration": press if press else duration,
        })

    async def perform_gesture(self, udid: str, plan: Plan) -> None:
        """A gesture `server.device.gestures` laid out, as W3C pointer actions.

        One touch source per finger, synthesised by XCUITest as one event
        record, so the fingers move in step (#252). Points off the screen are
        refused, as sim-bridge refuses them, rather than left to XCUITest.

        Never re-sent: a pinch WDA may already have performed would be
        performed twice, and a second rotation turns twice as far (#74, #407).
        """
        width, height = await self._window_size(udid)
        points = [p for path in plan.paths or [] for p in path] + list(plan.points or [])
        for x, y in points:
            if not (0 <= x <= width and 0 <= y <= height):
                raise InvalidDeviceRequestError(
                    f"point ({x:.0f}, {y:.0f}) is off the {width:.0f}x{height:.0f} screen",
                    tool="wda")
        await self._write(udid, "/actions", action=plan.kind,
                          json={"actions": w3c_actions(plan)},
                          # The device's own time on top of the usual
                          # allowance, so a long gesture is not cut off.
                          timeout=ACTION_TIMEOUT + plan.seconds)

    async def _window_size(self, udid: str) -> tuple[float, float]:
        """The screen in points, as WDA's coordinates are."""
        resp = await self._request("get", udid, "/window/size", use_session=True,
                                   timeout=ACTION_TIMEOUT)
        try:
            value = resp.json()["value"]
            return float(value["width"]), float(value["height"])
        except (ValueError, KeyError, TypeError) as exc:
            raise DeviceError(f"WDA window/size on {udid[:8]} answered something unreadable",
                              tool="wda") from exc

    async def type_text(self, udid: str, text: str) -> None:
        """Type text via WDA. Never re-sent: it would type the text twice."""
        # WDA types at its maxTypingFrequency (60 keys/s by default; quern
        # leaves it). Allow a third of that, so long text that is still being
        # typed is not reported as a failure.
        await self._write(udid, "/wda/keys", action="typing", json={"value": list(text)},
                          timeout=ACTION_TIMEOUT + len(text) / 20)

    async def press_button(self, udid: str, button: str) -> None:
        """Press a hardware button via WDA. Never re-sent: a second Home press
        opens the app switcher."""
        await self._write(udid, "/wda/pressButton", action=f"{button} button press",
                          json={"name": button})

    async def app_state(self, udid: str, bundle_id: str) -> int:
        """XCUIApplication's state: 1 not running, 2 suspended, 3 running in
        the background, 4 in the foreground, 0 unknown."""
        resp = await self._request("post", udid, "/wda/apps/state",
                                   use_session=True, timeout=ACTION_TIMEOUT,
                                   json={"bundleId": bundle_id})
        try:
            value = resp.json().get("value")
        except (ValueError, AttributeError) as exc:
            raise DeviceError(f"WDA apps/state on {udid[:8]} answered something unreadable",
                              tool="wda") from exc
        if not isinstance(value, int):
            raise DeviceError(f"WDA apps/state on {udid[:8]} answered {value!r}", tool="wda")
        return value

    async def launch_app(
        self, udid: str, bundle_id: str, environment: dict[str, str],
    ) -> None:
        """Start an app with `environment`, through XCUIApplication.

        Measured on an iPhone 12: testmanagerd's launch request carried the
        variables (`_XCT_launchApplicationWithBundleID:...environment:`).
        WDA applies them only to an app that is not running -- a running one
        is just activated, keeping the environment it started with -- so the
        caller terminates it first when the variables must apply.

        Never re-sent once WDA may have it -- a timeout, or a connection lost
        while the answer was coming back -- since a launch WDA may already
        have made would be made twice (#74, #407). Only the timeout was
        covered before; a lost connection re-sent the launch.
        """
        try:
            await self._request("post", udid, "/wda/apps/launch",
                                use_session=True, timeout=LAUNCH_TIMEOUT,
                                raise_if_maybe_delivered=True,
                                json={"bundleId": bundle_id, "environment": environment})
        except httpx.TimeoutException as exc:
            raise DeviceError(
                f"WDA did not finish launching {bundle_id} on {udid[:8]} within "
                f"{LAUNCH_TIMEOUT:.0f}s. It may still be starting, so it was not "
                "launched again; check the screen.",
                tool="wda",
            ) from exc
        except httpx.HTTPError as exc:
            raise DeviceError(
                f"WDA did not answer launching {bundle_id} on {udid[:8]} "
                f"({type(exc).__name__}). It may already have launched, so it was "
                "not launched again; check the screen.",
                tool="wda",
            ) from exc

    async def activate_app(self, udid: str, bundle_id: str) -> None:
        """Activate (bring to foreground) an app via WDA."""
        await self._request("post", udid, "/wda/apps/activate",
                            use_session=True, timeout=ACTION_TIMEOUT,
                            json={"bundleId": bundle_id})

    async def open_url(self, udid: str, url: str) -> None:
        """Open a URL the way another app on the device would.

        No `bundleId`, deliberately. Without one WDA asks the system to open
        the URL with its default handler, which for an https link is the
        universal-link routing -- the app's associated domains checked against
        the domain's apple-app-site-association. With one it hands the URL to
        that app directly, skipping the check that deep-link testing exists to
        exercise: measured on an iPhone 12 (iOS 26.5), a `/dl/` link the app
        handles only as a universal link reached it that way and did nothing,
        as did `devicectl --payload-url`, while the same link without the
        bundle id navigated. Needs iOS 16.4; WDA falls back to Siri before it.
        """
        try:
            # Never re-sent once WDA may have it: opening the URL twice is a
            # different test (#74). A lost connection re-sent it until #407;
            # only the timeout was covered.
            await self._request("post", udid, "/url",
                                use_session=True, timeout=ACTION_TIMEOUT,
                                raise_if_maybe_delivered=True, json={"url": url})
        except httpx.TimeoutException as exc:
            raise DeviceError(
                f"WDA did not answer opening {url} on {udid[:8]} within "
                f"{ACTION_TIMEOUT:.0f}s. It may have opened anyway, so it was not "
                "re-sent; check the screen before opening it again.",
                tool="wda",
            ) from exc
        except httpx.HTTPError as exc:
            raise DeviceError(
                f"WDA did not answer opening {url} on {udid[:8]} "
                f"({type(exc).__name__}). It may have opened anyway, so it was not "
                "re-sent; check the screen before opening it again.",
                tool="wda",
            ) from exc

    async def active_app(self, udid: str) -> str | None:
        """The bundle id of the application in front, or None when WDA
        answered without naming one. Raises DeviceError when it could not be
        asked -- "could not ask" is not "nothing is in front".

        Bounded short, and a timeout is not treated as a lost connection: it
        is a status read made while waiting on something else, and must
        neither hold that up nor tear down the connection it depends on."""
        try:
            resp = await self._request("get", udid, "/wda/activeAppInfo",
                                       timeout=ACTIVE_APP_TIMEOUT, raise_on_timeout=True)
        except httpx.TimeoutException as exc:
            raise DeviceError(
                f"WDA activeAppInfo on {udid[:8]} did not answer within "
                f"{ACTIVE_APP_TIMEOUT:.0f}s", tool="wda") from exc
        try:
            value = resp.json().get("value")
        except (ValueError, AttributeError) as exc:
            raise DeviceError(
                f"WDA activeAppInfo on {udid[:8]} answered something unreadable",
                tool="wda",
            ) from exc
        bundle = value.get("bundleId") if isinstance(value, dict) else None
        return bundle if isinstance(bundle, str) and bundle else None

    async def terminate_app(self, udid: str, bundle_id: str) -> bool | None:
        """Terminate an app via WDA. Returns whether it was running and was
        terminated -- WDA answers true only then -- or None when that cannot
        be told: the answer was not a boolean, or the request timed out.

        Never re-sent once WDA may have it -- a timeout, or a connection lost
        while the answer was coming back. WDA may already have terminated the
        app, and a second request would find it stopped and answer false,
        which reads as "it was never running" (CodeRabbit on #393). The app's
        state is read instead, which is safe to repeat: stopped (1) is a
        success whose answer was lost; anything else -- still running, or
        WDA's "unknown" (0) -- is a failure, since a stop cannot be confirmed."""
        try:
            resp = await self._request("post", udid, "/wda/apps/terminate",
                                       use_session=True, raise_if_maybe_delivered=True,
                                       json={"bundleId": bundle_id})
        except httpx.HTTPError as exc:
            state = await self.app_state(udid, bundle_id)
            if state != 1:
                raise DeviceError(
                    f"WDA did not answer terminating {bundle_id} on {udid[:8]} "
                    f"({type(exc).__name__}), and it cannot be confirmed stopped "
                    f"(XCUIApplication state {state})",
                    tool="wda",
                ) from exc
            return None
        try:
            value = resp.json().get("value")
        except (ValueError, AttributeError):
            return None
        return value if isinstance(value, bool) else None

    def element(
        self,
        udid: str,
        *,
        name: str | None = None,
        label: str | None = None,
        type: str | None = None,
        predicate: str | None = None,
        class_chain: str | None = None,
    ) -> ElementSelector:
        """Create a chainable element selector for this device.

        Returns a lazy query builder — no WDA call is made until a terminal
        operation (find, get, wait, tap, clear) is awaited.

        Args:
            udid: Device UDID.
            name: Accessibility identifier (uses 'accessibility id' strategy).
            label: Display label (case-insensitive predicate match).
            type: Element type without XCUIElementType prefix (e.g. "Button").
            predicate: Raw NSPredicate string (advanced).
            class_chain: Raw class chain expression (advanced).
        """
        return ElementSelector(
            self, udid,
            name=name, label=label, type=type,
            predicate=predicate, class_chain=class_chain,
        )

    async def element_attribute(
        self, udid: str, name: str, *, identifier: str | None, label: str | None,
        center: tuple[float, float],
    ) -> Any:
        """One XCUITest attribute of the element at `center`, or None if unknown.

        The element is found again by identifier (or label), and the candidate
        whose frame is centred at `center` is the one asked about, because a
        query can return several -- a label is often repeated. None means the
        question could not be put (no selector, no candidate there, WDA error);
        the caller must not read that as any particular answer.
        """
        if identifier:
            using, value = "accessibility id", identifier
        elif label:
            escaped = label.replace("\\", "\\\\").replace("'", "\\'")
            using, value = "predicate string", f"label == '{escaped}'"
        else:
            return None
        # One section over the query and the attribute read: the element is
        # resolved again for the read, at whatever depth the session holds
        # (#880).
        # Unknown, as before, when the session cannot be had (CodeRabbit on
        # #884). A depth that cannot be put back is refused by the query
        # inside, which tries it again first, and answers no candidate.
        try:
            async with self._own_depth(udid):
                return await self._attribute_of(udid, name, using, value, center)
        except (DeviceError, WdaError):
            return None

    async def _attribute_of(self, udid: str, name: str, using: str, value: str,
                            center: tuple[float, float]) -> Any:
        candidates = await self.find_elements_by_query(udid, using, value)
        cx, cy = center

        def _distance(el: dict) -> float:
            f = el.get("frame") or {}
            if not f:
                return float("inf")
            return abs(f["x"] + f["width"] / 2 - cx) + abs(f["y"] + f["height"] / 2 - cy)

        best = min(candidates, key=_distance, default=None)
        if best is None or _distance(best) > 2.0 or not best.get("_wda_element_id"):
            return None
        try:
            resp = await self._request(
                "get", udid, f"/element/{best['_wda_element_id']}/attribute/{name}",
                use_session=True, timeout=SKELETON_QUERY_TIMEOUT,
            )
        except (DeviceError, WdaError):
            return None
        return resp.json().get("value")

    async def is_hittable(
        self, udid: str, *, identifier: str | None, label: str | None,
        center: tuple[float, float],
    ) -> bool | None:
        """XCUITest's `isHittable` for the element at `center`, or None if unknown."""
        value = await self.element_attribute(
            udid, "hittable", identifier=identifier, label=label, center=center,
        )
        if isinstance(value, str):
            value = value.strip().lower() in ("true", "1")
        return value if isinstance(value, bool) else None

    async def element_value(
        self, udid: str, *, identifier: str | None, label: str | None,
        center: tuple[float, float],
    ) -> str | None:
        """The element's `value` as a string, or None if it could not be read.

        Needed because WDA's element query does not return values -- measured:
        a switch came back with type, rect, label and enabled, and no value --
        so a value-aware tap that trusted the query always saw "unknown" and
        toggled (F36).
        """
        value = await self.element_attribute(
            udid, "value", identifier=identifier, label=label, center=center,
        )
        if value is None:
            return None
        if isinstance(value, bool):
            return "1" if value else "0"
        return str(value)

    async def select_all_and_delete(
        self, udid: str, x: float, y: float,
        element_type: str | None = None,
        identifier: str | None = None,
    ) -> None:
        """Clear the text field at (x, y) via WDA's native element clear.

        The field is found by identifier when it has one, otherwise as the
        text field whose frame is centred at (x, y). It used to be the *first*
        element of the field's class, with the coordinates unused, so clearing
        `field_email` emptied `field_default` -- reproduced under WDA on a
        simulator and on an iPhone 11 (F33). Falls back to triple-tap +
        backspace at (x, y) when no element can be pinned down.
        """
        # Map our normalized type names to XCUIElementType class names
        class_map = {
            "SearchField": "XCUIElementTypeSearchField",
            "TextField": "XCUIElementTypeTextField",
            "SecureTextField": "XCUIElementTypeSecureTextField",
            "TextArea": "XCUIElementTypeTextView",
            "TextView": "XCUIElementTypeTextView",
        }

        def _centred_on_point(candidates: list[dict]) -> str | None:
            for el in candidates:
                f = el.get("frame") or {}
                if f and abs(f["x"] + f["width"] / 2 - x) <= 2 and \
                        abs(f["y"] + f["height"] / 2 - y) <= 2:
                    return el.get("_wda_element_id")
            return None

        # The query and the clear in one section: WDA finds the element again
        # for the clear, at the session's depth (#880 review).
        async with self._own_depth(udid):
            element_id = None
            if identifier:
                element_id = _centred_on_point(
                    await self.find_elements_by_query(udid, "accessibility id", identifier),
                )
            if element_id is None:
                class_names = []
                if element_type and element_type in class_map:
                    class_names.append(class_map[element_type])
                class_names.extend(v for v in class_map.values() if v not in class_names)
                for class_name in class_names:
                    element_id = _centred_on_point(
                        await self.find_elements_by_query(udid, "class name", class_name),
                    )
                    if element_id:
                        break

            if element_id:
                try:
                    await self._request("post", udid, f"/element/{element_id}/clear",
                                        use_session=True)
                    return
                except WdaError:
                    pass

        # Fallback: triple-tap + backspace (works on simulators via idb)
        for _ in range(3):
            await self.tap(udid, x, y)
        await asyncio.sleep(0.15)
        await self._write(udid, "/wda/keys", action="backspace clearing the field",
                          json={"value": ["\b"]})


# ------------------------------------------------------------------
# WDA tree → idb format conversion (pure functions, testable)
# ------------------------------------------------------------------


_XCUI_PREFIX = "XCUIElementType"


def _xcui_type(name: str | None) -> str | None:
    """XCUITest's full type name, whichever form WDA sent (#336).

    WDA's JSON ``/source`` -- the main read path -- sends the *short* name
    (``Button``, ``TabBar``); only element queries send the class name
    (``XCUIElementTypeButton``). Measured against a running WDA: not one type
    in a JSON source carried the prefix. So the old "strip it for idb compat"
    was a no-op on the path that matters, and keeping the original would have
    kept the short name. Normalised here to the class name an XCUITest
    selector's documentation uses.
    """
    if not name:
        return None
    return name if name.startswith(_XCUI_PREFIX) else _XCUI_PREFIX + name


def _map_wda_element(wda: dict) -> dict:
    """Convert a single WDA element dict to idb-compatible format.

    WDA keys: type, rawIdentifier, name, value, label, rect, isEnabled,
              elementType, role
    idb keys: type, AXUniqueId, AXLabel, AXValue, frame, enabled,
              role, role_description
    """
    # WDA rect is {x, y, width, height} — same layout as idb frame
    rect = wda.get("rect", {})
    frame = None
    if rect and all(k in rect for k in ("x", "y", "width", "height")):
        frame = {
            "x": rect["x"],
            "y": rect["y"],
            "width": rect["width"],
            "height": rect["height"],
        }

    raw_type = wda.get("type", "")
    wda_type = raw_type
    # Stripped for idb compat when present -- JSON /source does not send it.
    if wda_type.startswith(_XCUI_PREFIX):
        wda_type = wda_type[len(_XCUI_PREFIX):]

    return {
        "type": wda_type,
        "xcui_type": _xcui_type(raw_type),
        "AXUniqueId": wda.get("rawIdentifier") or wda.get("name") or "",
        "AXLabel": wda.get("label") or "",
        "AXValue": wda.get("value"),
        "frame": frame,
        "enabled": wda.get("isEnabled", True),
        "role": "",
        "role_description": "",
    }


def flatten_wda_tree(node: dict, depth: int = 0) -> list[dict]:
    """Recursively flatten a WDA source tree into a flat list of idb-format
    dicts, each stamped with its ``depth`` in the tree (#636)."""
    result: list[dict] = []
    converted = _map_wda_element(node)
    converted["depth"] = depth
    result.append(converted)

    for child in node.get("children", []):
        result.extend(flatten_wda_tree(child, depth + 1))

    return result


def convert_wda_tree_nested(node: dict) -> list[dict]:
    """Convert a WDA tree to idb format, keeping children nested.

    Returns a list (like idb's describe-all --nested) where each element
    has a 'children' key with its converted child elements.
    """
    converted = _map_wda_element(node)
    children = node.get("children", [])
    if children:
        converted["children"] = []
        for child in children:
            # convert_wda_tree_nested returns a list, but each child is one node
            child_converted = convert_wda_tree_nested(child)
            converted["children"].extend(child_converted)
    return [converted]


def _map_wda_element_from_query(el: dict, class_name: str) -> dict | None:
    """Convert an element from POST /session/{id}/elements to idb-format dict.

    The /elements endpoint returns less data than /source — typically just
    the element reference and a few attributes. We extract what we can.
    """
    # Strip XCUIElementType prefix for the type field; keep the original as
    # xcui_type (#336).
    el_type = class_name
    if el_type.startswith("XCUIElementType"):
        el_type = el_type[len("XCUIElementType"):]

    # WDA /elements response has label, name, rect, isEnabled, etc. inline
    rect = el.get("rect", {})
    frame = None
    if rect and all(k in rect for k in ("x", "y", "width", "height")):
        frame = {
            "x": rect["x"],
            "y": rect["y"],
            "width": rect["width"],
            "height": rect["height"],
        }

    # WDA echoes the class name (e.g. "XCUIElementTypeButton") in the name field
    # when there's no accessibility identifier — filter those out
    raw_name = el.get("name") or ""
    identifier = raw_name if raw_name and not raw_name.startswith("XCUIElementType") else ""
    if not identifier:
        identifier = el.get("rawIdentifier") or ""

    return {
        "type": el_type,
        "xcui_type": _xcui_type(class_name),
        "AXUniqueId": identifier,
        "AXLabel": el.get("label") or "",
        "AXValue": el.get("value"),
        "frame": frame,
        "enabled": el.get("isEnabled", True),
        "role": "",
        "role_description": "",
    }


def find_element_at_point(elements: list[dict], x: float, y: float) -> dict | None:
    """Find the smallest element whose frame contains (x, y).

    Smallest, not last. flatten_wda_tree emits parents before children, so the
    last match used to stand in for the deepest -- but a sibling that comes
    *after* the content is also last, however large it is. iOS 26 Settings has
    several full-screen `Other` views after its rows, so every point on the
    screen resolved to one of them. Their frame never moves, which made the
    scroll sweep's progress check conclude that nothing scrolled and give up
    after one swipe on a list it could have scrolled.

    Ties go to the later element, which keeps the deeper of a parent and a
    child that share a frame.
    """
    best = None
    best_area = float("inf")
    for el in elements:
        frame = el.get("frame")
        if not frame:
            continue
        fx = frame["x"]
        fy = frame["y"]
        fw = frame["width"]
        fh = frame["height"]
        if fx <= x <= fx + fw and fy <= y <= fy + fh:
            area = fw * fh
            if area <= best_area:
                best, best_area = el, area
    return best


def _refuse_if_held(udid: str, what: str) -> None:
    """Refuse to start or restart WDA on a device another session holds (#254).

    Both happen behind *reads* -- a UI tree that finds WDA down auto-starts
    it, one whose /source times out restarts it -- and a read is open to
    everyone. Restarting stops and reinstalls the runner, which would end the
    holder's own XCUITest run under it (review). So a non-holder's read fails
    with this instead, and only the holder's request may restart WDA."""
    from server import device_access

    why = device_access.why_not(udid)
    if why == device_access.NOT_RESERVED:
        # Free, and the caller a client key: nobody holds it to release it.
        raise DeviceError(
            f"WDA on {udid[:8]} needs to {what}, which changes the device, and a client "
            "key may change only devices it has reserved: reserve it (reserve_devices) "
            "and try again.",
            tool="wda",
        )
    if why:
        raise DeviceError(
            f"WDA on {udid[:8]} needs to {what}, but the device is {why}; only its "
            "holder can do that. Reads that need WDA will work again once it is "
            "running or the device is released.",
            tool="wda",
        )
