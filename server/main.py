"""Quern — main entry point.

Usage:
    python3 -m server                  Start in foreground (backward compat)
    python3 -m server start            Start as daemon
    python3 -m server start -f         Start in foreground
    python3 -m server stop             Stop a running daemon
    python3 -m server restart          Restart the daemon
    python3 -m server status           Show server status
    python3 -m server setup            Check environment and install dependencies
    python3 -m server regenerate-key   Generate a new API key
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import math
import os
import re
import signal
import sys
import time
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Iterable, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Protocol, TypeVar

import uvicorn
from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse

from server import get_version
from server.api.app_state import router as app_state_router
from server.api.build_app import router as build_app_router
from server.api.builds import router as builds_router
from server.api.crashes import router as crashes_router
from server.api.device import router as device_router
from server.api.device_pool import router as device_pool_router
from server.api.device_ui import router as device_ui_router
from server.api.landmarks import router as landmarks_router
from server.api.logs import router as logs_router
from server.api.profiles import router as profiles_router
from server.api.proxy import router as proxy_router
from server.api.proxy_certs import router as proxy_certs_router
from server.api.proxy_intercept import router as proxy_intercept_router
from server.api.recordings import router as recordings_router
from server.api.replays import router as replays_router
from server.api.session_capture import router as session_capture_router
from server.api.sessions import router as sessions_router
from server.api.system import router as system_router
from server.api.trace import router as trace_router
from server.api.wda import router as wda_router
from server.auth import APIKeyMiddleware
from server.config import (
    ServerConfig,
    get_crash_retention_days,
    get_local_capture_processes,
    host_id,
    leading_exclusion,
    set_local_capture_processes,
    with_capture_minimum,
)
from server.device.controller import DeviceController
from server.lifecycle.daemon import _print_status, daemonize
from server.lifecycle.ports import (
    DEFAULT_PROXY_PORT,
    DEFAULT_SERVER_PORT,
    find_available_port,
    reclaim_port,
)
from server.lifecycle.state import (
    detect_local_ip,
    fetch_tools,
    is_server_healthy,
    read_state,
    remove_state,
    write_state,
)
from server.lifecycle.watchdog import proxy_watchdog
from server.models import LogEntry, LogLevel, LogQueryParams, LogSource, env_name_shown
from server.processing.deduplicator import Deduplicator
from server.processing.ingestion_filter import IngestionFilter
from server.proxy.capture_session import CaptureSessionManager
from server.proxy.flow_store import FlowStore
from server.sources import BaseSourceAdapter
from server.sources.build import BuildAdapter
from server.sources.crash import DIAGNOSTIC_REPORTS_DIR, CrashAdapter
from server.sources.oslog import OslogAdapter
from server.sources.proxy import ProxyAdapter
from server.sources.server_log import ServerLogAdapter
from server.sources.syslog import SyslogAdapter
from server.storage.arrival import ArrivalClock
from server.storage.ring_buffer import RingBuffer

logger = logging.getLogger(__name__)


def _fix_developer_dir() -> str | None:
    """Auto-fix DEVELOPER_DIR if xcode-select doesn't provide simctl.

    Common scenarios this handles:
    1. User renamed Xcode.app (e.g. to "Xcode 26.3.app") — xcode-select -p
       returns a stale path that no longer exists.
    2. xcode-select points to CommandLineTools, which has xcrun but not simctl.

    Setting DEVELOPER_DIR env var overrides xcode-select for this process
    and all child processes (xcrun, xcodebuild, swiftc, etc.).

    Returns a message describing the fix applied, or None if no fix was needed.
    """
    if os.environ.get("DEVELOPER_DIR"):
        return None  # Already explicitly set, don't override

    import subprocess

    def _simctl_works() -> bool:
        try:
            r = subprocess.run(
                ["xcrun", "simctl", "help"],
                capture_output=True, timeout=5,
            )
            return r.returncode == 0
        except Exception:
            return False

    from server.device.ios._xcode import xcode_available

    # Only probed where developer tools are installed: with none, `xcrun`
    # shows the install dialog -- at every start, where `setup` already
    # skipped it (#738).
    if xcode_available() and _simctl_works():
        return None  # Everything is fine

    # simctl doesn't work — try to find an Xcode installation and set DEVELOPER_DIR
    try:
        result = subprocess.run(
            ["xcode-select", "-p"], capture_output=True, text=True, timeout=5,
        )
        current_dir = result.stdout.strip() if result.returncode == 0 else "(unknown)"
    except Exception:
        current_dir = "(unknown)"

    try:
        for xcode_app in sorted(Path("/Applications").glob("Xcode*.app")):
            candidate = xcode_app / "Contents" / "Developer"
            if candidate.exists():
                os.environ["DEVELOPER_DIR"] = str(candidate)
                # The cached answer was from before DEVELOPER_DIR.
                xcode_available.cache_clear()
                # Verify this actually fixes simctl
                if _simctl_works():
                    msg = (
                        f"Xcode developer tools not found at default location ({current_dir}).\n"
                        f"Using {xcode_app} instead.\n"
                        f"To make this permanent: sudo xcode-select -s '{candidate}'"
                    )
                    logger.info(msg)
                    return msg
                # Didn't help — undo and try next
                del os.environ["DEVELOPER_DIR"]
                xcode_available.cache_clear()

        logger.warning(
            "simctl not available (xcode-select points to '%s'). "
            "No working Xcode found in /Applications. "
            "Simulator features will be disabled.",
            current_dir,
        )
    except Exception:
        pass  # Best-effort — don't block startup
    return None


def buffer_for(entry: LogEntry, *, logs: RingBuffer, crashes: RingBuffer) -> RingBuffer:
    """Which buffer an admitted entry belongs in.

    Crash reports get their own, for the reason server logs already had one:
    a crash is the most valuable entry quern holds and one of the rarest, and
    in the shared buffer it had the same 10,000-entry budget as a simulator
    producing ~2,900 lines a second -- so the crash that explained a failure
    was evicted about 3.5 seconds after it arrived. `get_latest_crash` never
    lost it (it reads the adapter's own list); `query_logs`, `get_errors` and
    the trace did (#255).
    """
    return crashes if entry.source == LogSource.CRASH else logs


#: How often the MCP client registrations are checked again (#214). Cheap --
#: one `node --version` per pinned client, measured 0.3s for five.
MCP_CLIENTS_INTERVAL = 600.0  # s


async def _refresh_mcp_clients_periodically() -> None:
    from server.lifecycle import mcp_clients

    while True:
        # In a thread, since it runs each client's node. `refresh` catches its
        # own failures, so one bad pass does not end the loop.
        await asyncio.to_thread(mcp_clients.refresh)
        await asyncio.sleep(MCP_CLIENTS_INTERVAL)


class _Stoppable(Protocol):
    """A log source or plist watcher: anything shutdown stops."""

    async def stop(self) -> None: ...


async def _stop_all(sources: Iterable[_Stoppable]) -> None:
    """Stop every source at once, and every one even if another raises.

    Each source may spend up to its drain bound finishing what its stream had
    written, and `quern stop` kills the server five seconds after asking.
    Stopped one after another, a few slow sources ran past that, and the ones
    still waiting were killed mid-cleanup; and one stop() raising skipped every
    source after it.
    """
    # Once each: a capture is registered both among the sources and in its
    # per-device registry, and was stopped twice.
    sources = list({id(source): source for source in sources}.values())
    results = await asyncio.gather(*(source.stop() for source in sources),
                                   return_exceptions=True)
    for source, result in zip(sources, results, strict=True):
        if isinstance(result, BaseException):
            logger.error("Stopping %s failed: %r",
                         getattr(source, "adapter_id", type(source).__name__), result)


def _log_keyboards(actions: list[dict], when: str) -> None:
    for a in actions:
        if a.get("action") == "keyboard_left":
            logger.info("Left %s's keyboard as it is %s: %s", a["udid"], when, a.get("detail"))
        elif a.get("ok"):
            logger.info("Put back %s's keyboard (%s) %s", a["udid"], a["ime"], when)
        else:
            logger.warning("Could not put back %s's keyboard (%s) %s: %s; will try "
                           "again", a["udid"], a.get("ime"), when, a.get("error"))


def _log_conditions(actions: list[dict], when: str) -> None:
    for a in actions:
        if a.get("ok"):
            logger.info("Cleared %s's %s %s%s", a["udid"], a.get("profile"), when,
                        f" (it was {a['already']} already)" if a.get("already") else "")
        else:
            logger.warning("Could not clear %s's %s %s: %s; the next start tries again",
                           a["udid"], a.get("profile"), when, a.get("error"))


def _adb_path(app: FastAPI) -> str | None:
    controller = getattr(app.state, "device_controller", None)
    adb = getattr(controller, "adb", None)
    return adb.adb_path if adb is not None else None


_HANG_MS = re.compile(r"took (\d+) ms")


async def _android_hangs(app: FastAPI, serial: str, package: str, started: str,
                         ended: str, clock_offset_s: float = 0.0,
                         ) -> tuple[list[dict] | None, str | None]:
    """InputDispatcher's hang reports for one app over a profile, from the
    crash buffer (#245): what an Android summary has without trace_processor.

    Returns the hangs and, beside them, what limits them; or None and why
    there are none to read. "No hangs logged" is only said when logcat was
    listening for this app through the whole profile: not captured, or
    filtered to another app, is could-not-tell, never zero (review).

    logcat stamps a line with the *device's* clock, and the profile's window
    is the host's: `clock_offset_s` (device minus host, measured at the
    start) puts the two on one clock, or hangs near the start were lost."""
    from server.sources.android_crash import process_matches

    adapter = (getattr(app.state, "device_log_adapters", None) or {}).get(serial)
    if adapter is None:
        return None, ("InputDispatcher's reports come from logcat, which was not being "
                      "captured for this device (start_device_logging); trace_processor "
                      "reads hangs from the trace itself")
    wanted = getattr(adapter, "process_filter", None)
    if wanted and not process_matches(wanted, LogEntry(
            id="probe", timestamp=datetime.now(UTC), device_id=serial, process=package,
            level=LogLevel.ERROR, message="", source=LogSource.CRASH)):
        return None, (f"logcat for this device is filtered to {wanted!r}, which drops this "
                      f"app's hang reports; start_device_logging without a process filter, "
                      f"or let trace_processor read the trace")
    since, until = datetime.fromisoformat(started), datetime.fromisoformat(ended)
    offset = timedelta(seconds=clock_offset_s)
    entries = await app.state.crash_buffer.filter_entries(LogQueryParams(since=since + offset
                                                                         - timedelta(seconds=1)))
    hangs = []
    for e in entries:
        at = e.timestamp - offset                  # on the host's clock
        if not e.id.startswith("android-hang-") or e.device_id != serial \
                or e.process != package or at < since or at > until:
            continue
        took = _HANG_MS.search(e.message)
        hangs.append({"start_s": round((at - since).total_seconds(), 3),
                      "duration_ms": float(took.group(1)) if took else None,
                      "message": e.message})
    limits = []
    began = getattr(adapter, "started_at", None)
    if isinstance(began, datetime) and began > since:
        limits.append(f"logcat capture began {(began - since).total_seconds():.0f}s into the "
                      f"profile; hangs before then are not known")
    if not adapter.is_running:
        if not hangs:
            return None, ("logcat capture for this device has stopped, so whether it saw the "
                          "whole profile is not known; start_device_logging to read hangs")
        limits.append("logcat capture stopped before the profile was read; hangs after it "
                      "stopped are not known")
    return sorted(hangs, key=lambda h: h["start_s"]), "; ".join(limits) or None


#: How long a recording's gauges wait for the device controller at startup.
GAUGE_CONTROLLER_WAIT_S = 20.0


async def _gauge_stream(app: FastAPI, udid: str, app_id: str,
                        interval: float) -> AsyncIterator[object]:
    """A recording's gauge stream, once the device controller exists.

    A recording resumed at startup starts sampling before the lifespan has
    made the controller, and asking then wrote a failure into every resumed
    recording -- `gauges_lost`, with no device ever asked (CodeRabbit). So it
    waits for the controller, and fails only if it never comes."""
    deadline = time.monotonic() + GAUGE_CONTROLLER_WAIT_S
    while (controller := getattr(app.state, "device_controller", None)) is None:
        if time.monotonic() >= deadline:
            raise RuntimeError(f"no device controller after {GAUGE_CONTROLLER_WAIT_S:g}s")
        await asyncio.sleep(0.1)
    async with contextlib.aclosing(controller.gauge_stream(udid, app_id, interval)) as stream:
        async for snap in stream:
            yield snap


_T = TypeVar("_T")


async def _in_daemon_thread(fn: Callable[[], _T]) -> _T:
    """`fn()` on a daemon thread, awaited. For start-up work that may still be
    running at shutdown: `asyncio.to_thread`'s pool is joined at exit even
    when the task is cancelled, so a cold `swift build` held `quern stop` past
    its grace and was killed (review). A daemon thread is abandoned instead,
    and what it was building is never stamped, so it is rebuilt next time."""
    import threading

    loop = asyncio.get_running_loop()
    done = loop.create_future()

    def settle(result: _T | None, exc: BaseException | None) -> None:
        if not done.done():
            if exc is None:
                done.set_result(result)  # type: ignore[arg-type]
            else:
                done.set_exception(exc)

    def work() -> None:
        result: _T | None
        exc: BaseException | None
        try:
            result, exc = fn(), None
        except BaseException as e:  # noqa: BLE001 -- handed to the awaiting task
            result, exc = None, e
        try:
            loop.call_soon_threadsafe(settle, result, exc)
        except RuntimeError:
            pass  # the loop has closed: nobody is waiting

    threading.Thread(target=work, name=f"quern-{fn.__name__}", daemon=True).start()
    return await done


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Manage server startup and shutdown."""
    config: ServerConfig = app.state.config
    buffer: RingBuffer = app.state.ring_buffer

    # Processing pipeline: adapter → deduplicator → filter → ring buffer
    ingestion_filter = IngestionFilter()
    app.state.ingestion_filter = ingestion_filter

    crash_buffer: RingBuffer = app.state.crash_buffer

    async def filtered_append(entry: LogEntry) -> None:
        if ingestion_filter.should_admit(entry):
            await buffer_for(entry, logs=buffer, crashes=crash_buffer).append(entry)

    dedup = Deduplicator(on_entry=filtered_append)
    dedup.start()
    app.state.deduplicator = dedup

    # Server log adapter — dedicated buffer so device syslog can't evict server logs
    server_buffer: RingBuffer = app.state.server_buffer
    server_log = ServerLogAdapter(on_entry=server_buffer.append)
    adapters: dict[str, BaseSourceAdapter] = {"server": server_log}
    await server_log.start()

    # Start source adapters (all feed into the deduplicator)

    if app.state.enable_syslog:
        syslog = SyslogAdapter(
            device_id=config.default_device_id,
            on_entry=dedup.process,
            process_filter=app.state.process_filter,
        )
        adapters["syslog"] = syslog
        await syslog.start()

    # OSLog adapter (macOS only)
    if app.state.enable_oslog:
        oslog = OslogAdapter(
            device_id=config.default_device_id,
            on_entry=dedup.process,
            subsystem_filter=app.state.subsystem_filter,
            process_filter=app.state.process_filter,
        )
        adapters["oslog"] = oslog
        await oslog.start()

    # Crash report watcher
    if app.state.enable_crash:
        crash = CrashAdapter(
            device_id=config.default_device_id,
            on_entry=dedup.process,
            watch_dir=app.state.crash_dir,
            extra_watch_dirs=app.state.crash_extra_watch_dirs,
            process_filter=app.state.crash_process_filter,
            on_crash_hook=app.state.on_crash_hook,
            retention_days=get_crash_retention_days(),
        )
        adapters["crash"] = crash
        app.state.crash_adapter = crash
        await crash.start()

    # Build adapter (on-demand, no background loop)
    build = BuildAdapter(
        device_id=config.default_device_id,
        on_entry=buffer.append,
    )
    adapters["build"] = build
    app.state.build_adapter = build
    await build.start()

    # Proxy adapter — always create so status/start/stop endpoints work at runtime.
    # Only auto-start when enabled via --proxy / enable_proxy.
    flow_store = FlowStore()
    app.state.flow_store = flow_store
    app.state.capture_sessions = CaptureSessionManager()
    # After every buffer it reads from exists, and before anything can add
    # to them: a recording resumed late would miss what arrived meanwhile.
    from server.api.trace import read_ip_map
    from server.device.media.media_engine import build_media_engine
    from server.recording.recorder import RecordingManager
    from server.recording.video import VideoRecorder
    app.state.recordings = RecordingManager(
        server_buffer=server_buffer, ring_buffer=buffer, crash_buffer=crash_buffer,
        flow_store=flow_store, ip_map=read_ip_map,
        # Resolved on first use, not at startup: `quern setup` normally built
        # it already (#285), but sources newer than the binary -- a pull --
        # rebuild here, and a recording without video never needs it.
        video=VideoRecorder(binary=build_media_engine),
        # Looked up per stream, not now: the controller is the app's (#245).
        gauges=lambda udid, app_id, interval: _gauge_stream(app, udid, app_id, interval))
    try:
        resumed = await app.state.recordings.resume_all()
    except Exception:  # noqa: BLE001 -- a recording must never stop the server starting
        logger.exception("Could not resume the recordings that were running")
        resumed = []
    if resumed:
        logger.info("Resumed recordings: %s", ", ".join(resumed))
    # Profiles a previous server left recording keep going under xctrace's
    # own time limit; this picks them back up (#245).
    from server.config import profile_settings
    from server.profiling.manager import ProfileManager
    if note := profile_settings()["note"]:
        logger.warning(note)
    from server.device.ios.conditions import ConditionKeeper

    app.state.conditions = ConditionKeeper()
    from server.profiling import android as android_profiles
    # adb is the controller's, looked up per call: the controller is made
    # later in startup, and a profile resumed before then is still asked about.
    app.state.profiles = ProfileManager(
        adb=android_profiles.adb_runner(lambda: _adb_path(app)),
        logged_hangs=lambda serial, package, started, ended, offset: _android_hangs(
            app, serial, package, started, ended, offset))
    try:
        adopted = await app.state.profiles.resume()
    except Exception:  # noqa: BLE001 -- a profile must never stop the server starting
        logger.exception("Could not pick up the profiles that were running")
        adopted = []
    if adopted:
        logger.info("Picked up profiles: %s", ", ".join(adopted))
    proxy = ProxyAdapter(
        device_id=config.default_device_id,
        on_entry=dedup.process,
        flow_store=flow_store,
        listen_port=app.state.proxy_port,
        local_capture_processes=app.state.local_capture_processes,
    )
    adapters["proxy"] = proxy
    app.state.proxy_adapter = proxy
    # Every spawn asks for the current trusted-simulator set first, so no start
    # path -- this one, the endpoints, the watchdog -- launches mitmdump with a
    # stale list (#354). The device controller does not exist yet at this first
    # start, so this one trusts nobody; it is refreshed as soon as it does.
    from server.proxy import sim_tls
    sim_tls.install(app, proxy)
    # Session proxies (#558). Any left by a server that died still hold the
    # names they capture, and would take them from the ones started now.
    from server.config import CONFIG_DIR as _session_dir
    from server.proxy.session_proxies import SessionProxies
    _pid_file = _session_dir / "session-proxies.json"
    await asyncio.to_thread(SessionProxies.clean_up_leftovers, _pid_file)
    app.state.session_proxies = SessionProxies(proxy, _pid_file)
    if app.state.enable_proxy:
        await proxy.start()

        # Check if system proxy is already configured (from previous run or manual setup)
        try:
            from server.lifecycle.state import read_state, update_state
            from server.proxy.system_proxy import (
                detect_active_interface,
                snapshot_system_proxy,
            )

            state = read_state()
            already_tracked = state and state.get("system_proxy_configured")

            # Detect if proxy is already pointing to our port
            iface = detect_active_interface()
            if iface:
                current_snap = await asyncio.to_thread(snapshot_system_proxy, iface)
                is_pointing_to_us = (
                    current_snap.http_proxy_enabled
                    and current_snap.http_proxy_server in ("127.0.0.1", "localhost")
                    and current_snap.http_proxy_port == app.state.proxy_port
                )

                if is_pointing_to_us and not already_tracked:
                    # System proxy is pointing to us but we don't have it tracked
                    # (probably from a previous crash or manual configuration)
                    logger.warning(
                        "Detected system proxy already pointing to port %d on %s — "
                        "saving snapshot for cleanup on shutdown",
                        app.state.proxy_port,
                        iface,
                    )
                    try:
                        update_state(
                            system_proxy_configured=True,
                            system_proxy_interface=iface,
                            system_proxy_snapshot=current_snap.to_dict(),
                        )
                    except Exception:
                        logger.debug("Could not update state file", exc_info=True)
                # else: system proxy not pointing to us — leave it alone.
                # Agents opt in via configure_system_proxy when ready to capture.
        except Exception:
            logger.warning("Failed to auto-configure system proxy", exc_info=True)

    app.state.source_adapters = adapters

    # Simulator log adapters — managed on-demand via API
    app.state.sim_log_adapters = {}

    # Physical device log adapters — managed on-demand via API
    app.state.device_log_adapters = {}

    # Plist watcher adapters — managed on-demand via API
    app.state.plist_watchers = {}

    # Device controller (Phase 3)
    device_controller = DeviceController()
    app.state.device_controller = device_controller
    # Simulators in WDA mode (#336). Their runners outlive the server -- they
    # are tracked by pid in wda-state.json -- but the routing is in memory, so
    # without this a restart would quietly move them back to sim-bridge while
    # WDA went on running underneath.
    try:
        from server.device.ios.wda import restore_simulator_mode

        await restore_simulator_mode(device_controller.wda_client)
    except Exception:
        # A warning, not debug: this failing is exactly the quiet move back to
        # sim-bridge the restore exists to prevent.
        logger.warning("Could not restore simulators in WDA mode", exc_info=True)
    # The proxy started before there was a controller to ask, and so trusts no
    # simulator yet. Ask now, rather than leaving every simulator's TLS passed
    # through until the first periodic refresh.
    if proxy.is_running and proxy.local_capture:
        try:
            await sim_tls.refresh(app)
        except Exception:
            logger.exception("Initial trusted-simulator check failed")
    # One bound method, not the registry: `tap_element` needs a single
    # question answered before deciding to sweep (#274), and handing it the
    # whole registry would put knowledge-base types in the device layer for no
    # gain. A controller without it behaves as though nothing were recorded,
    # which is right for one built outside the app as every unit test does.
    #
    # Here rather than beside the registry's construction: that runs in
    # `create_app`, where `app.state.device_controller` is still None, and the
    # real controller is not built until the lifespan starts. Attaching there
    # raised AttributeError on boot -- found by running the server, since every
    # test sets `_landmarks` on its own controller directly.
    device_controller._scrollable_lookup = (
        app.state.landmark_registry.scrollable_for
    )
    # The same injection for the same reason, and the miss paths need it:
    # `tap_element` finding nothing and `wait_for_element` timing out build
    # their screen context in the controller, so they cannot reach the
    # registry the API layer holds (#288).
    device_controller._identify_lookup = (
        app.state.landmark_registry.identify_for_context
    )
    tools = await device_controller.check_tools(adopt=True)
    logger.info("Device tools: %s", tools)
    if tools.get("sim_bridge"):
        logger.info("sim-bridge available — using native simulator UI backend")
    else:
        logger.info("sim-bridge not available — using idb for simulator UI")

    # Warn about missing tools
    if not tools.get("simctl"):
        logger.warning(
            "simctl not available — simulators are disabled; iPhones on iOS 27 and "
            "later are driven without Xcode. "
            "If Xcode is installed, check 'xcode-select -p' points to a valid path. "
            "Fix with: sudo xcode-select -s /path/to/Xcode.app/Contents/Developer  "
            "Otherwise install Xcode Command Line Tools: xcode-select --install"
        )
    if not tools.get("idb") and not tools.get("sim_bridge"):
        logger.warning(
            "Neither sim-bridge nor idb available — simulator UI automation "
            "(tap, swipe, accessibility tree) disabled. "
            "sim-bridge requires Xcode 26+ with Apple Silicon. "
            "idb fallback: pip install fb-idb && brew install idb-companion"
        )
    if not tools.get("adb"):
        logger.info(
            "adb not available — Android device management disabled. "
            "Install Android Studio or the Android SDK platform-tools."
        )

    # Preview manager (live device screen preview)
    from server.device.media.preview import PreviewManager
    preview_manager = PreviewManager()
    app.state.preview_manager = preview_manager

    # Scrcpy preview (Android live device screen preview)
    from server.device.media.scrcpy_preview import ScrcpyPreview
    scrcpy_preview = ScrcpyPreview()
    app.state.scrcpy_preview = scrcpy_preview
    if scrcpy_preview.is_available():
        logger.info("scrcpy available — Android live preview enabled")
    else:
        logger.info(
            "scrcpy not available — Android live preview disabled "
            "(install with: brew install scrcpy)"
        )

    # Device pool (Phase 4b-alpha)
    from server.device.pool import DevicePool
    device_pool = DevicePool(device_controller)
    device_controller._pool = device_pool  # Enable pool-aware resolution
    app.state.device_pool = device_pool

    # Refresh pool state on startup
    await device_pool.refresh()

    # Warm device caches in the background (device type dispatch, WDA os_versions)
    async def _warmup_devices():
        try:
            devices = await device_controller.list_devices()
            logger.info("Device warmup: discovered %d device(s)", len(devices))
            # The caches are warm now, so the restored active device can be
            # written back with its name and type. Doing it here rather than
            # leaving it to a later resolve: the pool's sticky-active path
            # returns the UDID without running the setter, so a session that
            # never resolves by name or UDID would never refresh the sidecar.
        except Exception:
            logger.debug("Device warmup failed (non-fatal)", exc_info=True)
            return
        # Local capture routes traffic through the proxy with no gate on this
        # path -- the process list comes from config.json, written by a CLI
        # command in an earlier process. Warn rather than refuse; see the
        # function's docstring for why booting cannot be the thing that fails.
        try:
            from server.proxy.cert_preflight import warn_if_capture_lacks_trust

            await warn_if_capture_lacks_trust(
                device_controller, app.state.local_capture_processes,
            )
        except Exception:
            logger.debug("Could not check CA trust at startup", exc_info=True)
        # It may have just installed the CA (auto_install_cert), which only
        # becomes decryption once the addon is told (#354).
        await sim_tls.refresh_after(app, "the startup CA check")

        try:
            device_controller.refresh_active_device()
        except OSError:
            # Its own handler, at its own level. Folded into the warmup catch
            # this was logged as "Device warmup failed" at debug -- invisible
            # by default and pointing at device discovery rather than at an
            # unwritable ~/.quern.
            logger.warning(
                "Could not refresh the active-device sidecar; the menu bar may "
                "show a UDID instead of a name", exc_info=True,
            )

        # An Android keyboard an earlier process replaced and never put back,
        # because it crashed or was killed (#513). Last: it waits on devices.
        _log_keyboards(await device_controller.u2.restore_keyboards(), "at startup")

    app.state._warmup_task = asyncio.create_task(_warmup_devices())
    # Whether WDA can run from this Mac, known before the first phone read: a
    # "wda" setting where it cannot is followed as no WDA (#664).
    from server.tooling import wda_availability

    app.state._wda_check_task = asyncio.create_task(
        wda_availability.wda_unavailable_reason())

    async def _clear_leftover_conditions():
        """A phone left in a network or thermal condition by a server that
        crashed or was killed before it could clear it (#245). Its own task:
        it needs neither device discovery nor the Android keyboards, so a
        warm-up step failing must not skip it (CodeRabbit)."""
        try:
            _log_conditions(await app.state.conditions.clear_leftovers(), "at startup")
        except Exception:  # noqa: BLE001 -- startup carries on regardless
            logger.warning("Could not clear the conditions a previous server left",
                           exc_info=True)

    app.state._conditions_task = asyncio.create_task(_clear_leftover_conditions())

    async def _refresh_screen_mirror():
        """The menu bar's Screen Mirror app, rebuilt if its sources changed and
        reopened if an old build of it is still running. In the background: a
        rebuild takes ~1.5s, and the app is a convenience the server does not
        need."""
        from server.device.media import preview

        try:
            refreshed = await asyncio.to_thread(preview.refresh_at_server_start)
        except (RuntimeError, OSError) as exc:
            logger.warning("Could not bring the screen-mirror app up to date: %s", exc)
            return
        if refreshed is None:
            return
        if refreshed.rebuilt:
            logger.info("Rebuilt the screen-mirror app: its sources had changed")
        if refreshed.left_running:
            logger.warning(
                "Quern Preview %s is still running an older build and would not quit; "
                "quit it and reopen it from the menu bar", refreshed.left_running)

    async def _refresh_media_engine() -> None:
        """quern-media, rebuilt if its sources changed: the Screen Mirror app
        run without a server starts the one installed as it finds it. In the
        background: a cold build takes seconds, up to minutes."""
        from server.device.media import media_engine

        try:
            rebuilt = await _in_daemon_thread(media_engine.refresh_at_server_start)
        except (RuntimeError, OSError) as exc:
            logger.warning("Could not bring quern-media up to date: %s", exc)
            return
        if rebuilt:
            logger.info("Rebuilt quern-media: its sources had changed")

    async def _refresh_mirror_tools() -> None:
        # The phone bridge's launcher, which the app runs for a Wi-Fi phone
        # when it runs without a server. Cheap, and before the app reopens.
        from server.device.media import preview

        try:
            if await asyncio.to_thread(preview.install_phone_bridge_launcher):
                logger.info("Installed the phone bridge launcher for Screen Mirror")
        except OSError as exc:
            logger.warning("Could not install the phone bridge launcher: %s", exc)
        # The engine first: the app starts it, so an app reopened by its own
        # refresh before the engine is rebuilt would start the old one.
        await _refresh_media_engine()
        await _refresh_screen_mirror()

    app.state._mirror_task = asyncio.create_task(_refresh_mirror_tools())

    # Re-probe the simulator UI backend periodically. Selection used to be
    # latched at startup and never revisited, so an Xcode upgrade under a
    # running server left every tap routed to a backend that could no longer
    # work -- indefinitely, and while /tools reported the correct answer
    # (#179). A /tools call re-syncs it too; this covers nobody asking.
    async def _resync_sim_bridge() -> None:
        while True:
            await asyncio.sleep(300)
            try:
                await device_controller.refresh_sim_bridge_availability(max_age=0)
            except Exception:
                logger.debug("sim-bridge re-probe failed", exc_info=True)

    sim_bridge_resync_task = asyncio.create_task(_resync_sim_bridge())

    # Launch proxy watchdog if proxy is enabled
    watchdog_task = None
    if app.state.enable_proxy:
        watchdog_task = asyncio.create_task(
            proxy_watchdog(lambda: app.state.proxy_adapter)
        )

    # Periodic update check (repeats every 24h for long-lived servers)
    update_check_task = None
    try:
        from server.lifecycle.update_check import periodic_update_check
        update_check_task = asyncio.create_task(periodic_update_check())
    except Exception:
        pass

    # Which registered MCP clients cannot start the wrapper, for the menu bar,
    # which cannot run the checks itself (#214). At start and then every few
    # minutes: a server runs for days, and a node removed or a config edited
    # meanwhile should not wait for the next start to show or clear.

    mcp_clients_task = asyncio.create_task(_refresh_mcp_clients_periodically())
    sim_tls_task = asyncio.create_task(sim_tls.refresh_loop(app))

    # Network-change monitor — polls every ~15s so the server notices
    # SSID/IP changes proactively. Lets proxy_status surface "the network
    # just changed" without anyone having to ask.
    from server.lifecycle.network_monitor import (
        NetworkState,
        network_monitor_loop,
        update_network_state,
    )
    app.state.network_state = NetworkState()
    update_network_state(app.state.network_state)  # establish baseline immediately
    network_monitor_task = asyncio.create_task(
        network_monitor_loop(app.state.network_state),
    )
    logger.info(
        "Network monitor started: ssid=%r local_ip=%r",
        app.state.network_state.ssid,
        app.state.network_state.local_ip,
    )
    # Subsequent SSID/IP shifts get logged at INFO by network_monitor_loop.

    logger.info(
        "Server started on http://%s:%d — API key: %s...%s",
        config.host,
        config.port,
        config.api_key[:8],
        config.api_key[-4:],
    )

    # Held sessions and reservations (#254). In memory only: nothing holding
    # one survives a restart, so neither do they.
    from server import device_access, visibility
    from server.api.sessions import sweep as _sweep_sessions
    from server.config import sessions_settings
    from server.session_registry import SessionRegistry

    _sessions_cfg = sessions_settings()
    app.state.sessions = SessionRegistry(grace_seconds=_sessions_cfg["grace_seconds"])
    # What a released device's session installed is done with (#581), read
    # once, as the grace is.
    app.state.release_policy = {"client": _sessions_cfg["client_release"],
                                "owner": _sessions_cfg["owner_release"]}
    for _note in _sessions_cfg["release_notes"]:
        logger.warning(_note)
    device_access.install(app.state.sessions)
    # Shared or blind (#254, phase 2): read once, as the grace is. A server
    # that is blind says so in its log; a setting it could not read says
    # what it fell back to.
    visibility.MODE = _sessions_cfg["visibility"]
    # Recorded, so `doctor` reports the mode this server runs, not whatever
    # config.json says now: edited without a restart, it read "blind" while
    # every client still saw everything (CodeRabbit).
    from server.lifecycle.state import update_state as _update_state

    _update_state(visibility=visibility.MODE)
    if _sessions_cfg["visibility_note"]:
        logger.warning("%s", _sessions_cfg["visibility_note"])
    elif visibility.MODE == "blind":
        logger.info("Blind sharing: each client key sees only its own devices' data")
    sessions_task = asyncio.create_task(_sweep_sessions(app), name="session-sweep")

    # Uploaded apps (#254, phase 3b): none survive a restart, and those not
    # installed go after an hour, or with their key.
    from server.api.uploads import sweep as _sweep_uploads
    from server.config import upload_settings as _upload_settings

    if _upload_settings()["note"]:
        logger.warning("%s", _upload_settings()["note"])
    app.state.uploads.reset()
    uploads_task = asyncio.create_task(_sweep_uploads(app), name="upload-sweep")

    # Git sandboxes (#608): a revoked key's go, and repositories idle past
    # sandboxes.max_idle_days.
    from server.api.git_sandbox import sweep as _sweep_sandboxes
    from server.config import sandbox_settings as _sandbox_settings

    if _sandbox_settings()["note"]:
        logger.warning("%s", _sandbox_settings()["note"])
    sandboxes_task = asyncio.create_task(_sweep_sandboxes(app), name="sandbox-sweep")

    # An Android keyboard typing replaced goes back after IDLE_RESTORE_S with
    # no typing on that device (#513). Without it, a device nobody reserved
    # kept u2's keyboard, which shows no keys, until the server stopped.
    async def _restore_idle_keyboards():
        while True:
            await asyncio.sleep(30)
            try:
                _log_keyboards(await device_controller.u2.restore_idle_keyboards(),
                               "after it sat idle")
            except Exception:  # noqa: BLE001 -- the next pass tries again
                logger.warning("Could not put back idle Android keyboards", exc_info=True)

    keyboards_task = asyncio.create_task(_restore_idle_keyboards(), name="keyboard-sweep")

    # The build store's DerivedData (#581): unused for builds.max_age_days, or
    # beyond builds.max_gb, removed -- at start, then hourly.
    from server.api.build_app import _DERIVED_LOCKS
    from server.builds import derived_retention
    from server.config import builds_settings as _builds_settings

    app.state.build_store_sweep = None

    def _record_build_sweep(done: list[dict]) -> None:
        app.state.build_store_sweep = {"at": time.time(), "removed": done}

    builds_task = asyncio.create_task(derived_retention.run_forever(
        _DERIVED_LOCKS, _builds_settings, _record_build_sweep), name="build-store-sweep")

    # What the simulators and quern's stores take (#581): measured in the
    # background, at start and every 15 minutes, for /api/v1/system/disk.
    from server import disk_usage as _disk_usage

    app.state.disk_usage = None
    disk_task = asyncio.create_task(_disk_usage.run_forever(app), name="disk-measure")

    # The LAN viewer (#449), opt-in. Started after the recordings it serves.
    from server.config import viewer_settings as _viewer_settings
    from server.viewer.listener import start_viewer
    try:
        app.state.viewer = await start_viewer(app.state.recordings, _viewer_settings())
    except Exception:  # noqa: BLE001 -- the viewer must never stop the server starting
        logger.exception("Could not start the viewer listener")
        app.state.viewer = None

    # The remote listener (#254, phase 3), opt-in: the same app over TLS, to
    # client keys. Like the viewer, it never stops the server starting.
    from server.config import remote_settings as _remote_settings
    from server.remote.listener import start_remote
    try:
        app.state.remote = await start_remote(app, _remote_settings())
    except Exception:  # noqa: BLE001 -- never fatal
        logger.exception("Could not start the remote listener")
        app.state.remote = None

    yield

    # Put back the Android keyboards typing replaced (#513). First, and within
    # 4s: `quern stop` kills the server 5s after asking it to stop. One cut
    # short keeps its records for the next start.
    keyboards_task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await keyboards_task
    # The phones' induced conditions (#245) clear alongside, inside the same
    # 4s: a clear takes about a second and a half. One cut short keeps its
    # record, and the next start clears it.
    exit_by = asyncio.get_running_loop().time() + 4.0
    # Start-up's clean-up stopped first: one still running holds a phone's
    # lock, and the clear below would wait out its budget on it (CodeRabbit).
    leftover_task = getattr(app.state, "_conditions_task", None)
    if leftover_task is not None and not leftover_task.done():
        leftover_task.cancel()
        await asyncio.wait({leftover_task}, timeout=1.0)
    conditions_at_exit = asyncio.create_task(app.state.conditions.clear_all())
    controller_at_exit = getattr(app.state, "device_controller", None)
    if controller_at_exit is not None:
        try:
            _log_keyboards(await asyncio.wait_for(
                controller_at_exit.u2.restore_keyboards(), 4.0), "at shutdown")
        except Exception:  # noqa: BLE001 -- shutdown must carry on regardless
            logger.warning("Could not put back the Android keyboards", exc_info=True)
    try:
        _log_conditions(await asyncio.wait_for(
            conditions_at_exit, max(0.1, exit_by - asyncio.get_running_loop().time())),
            "at shutdown")
    except TimeoutError:
        # Expected for a thermal state: the phone took 3.8 s to confirm one
        # cleared (measured), which with the read before it does not fit. Its
        # record is kept, the phone drops it soon after this process exits,
        # and the next start clears it if it did not.
        logger.warning("Clearing the phones' induced conditions did not finish before "
                       "shutdown; their records are kept, and the next start clears any "
                       "still on")
    except Exception:  # noqa: BLE001 -- shutdown must carry on regardless
        logger.warning("Could not clear the phones' induced conditions", exc_info=True)

    # Sessions end with the server; a reconnect will be told so (4404).
    from server import device_access as _device_access
    _device_access.install(None)

    # Remote clients first: they come in from elsewhere and should stop
    # arriving before anything below is torn down.
    remote = getattr(app.state, "remote", None)
    if remote is not None:
        await remote.stop()
    # Viewers next: their streams relay recordings stopped below.
    viewer = getattr(app.state, "viewer", None)
    if viewer is not None:
        await viewer.stop()

    # Recordings first, while the buffers still exist: each gets a `paused`
    # line and is kept to resume, so a restart costs a gap, not the run.
    recordings = getattr(app.state, "recordings", None)
    if recordings is not None:
        try:
            await recordings.shutdown()
        except Exception:  # noqa: BLE001 -- shutdown must carry on regardless
            logger.exception("Could not pause the running recordings")

    # Profiles: stop watching, and leave xctrace to finish its trace (#245).
    profiles = getattr(app.state, "profiles", None)
    if profiles is not None:
        try:
            await profiles.shutdown()
        except Exception:  # noqa: BLE001 -- shutdown must carry on regardless
            logger.exception("Could not save the profiles")

    # Shutdown: cancel background tasks, stop adapters, flush deduplicator
    for task in (
        watchdog_task, update_check_task, network_monitor_task,
        sim_bridge_resync_task, mcp_clients_task, sim_tls_task, sessions_task,
        uploads_task, builds_task, sandboxes_task, disk_task,
    ):
        if task and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    # Stop live previews if running
    if preview_manager:
        await preview_manager.stop()
    if scrcpy_preview:
        await scrcpy_preview.stop()

    # Shutdown WDA client (cancels idle task, deletes sessions, kills port-forwards)
    # Note: does NOT kill xcodebuild processes — they persist across restarts
    warmup = getattr(app.state, "_warmup_task", None)
    if warmup and not warmup.done():
        # It used to only warm caches, where an abrupt teardown cost nothing.
        # It now installs a CA and then records that it did, and losing the
        # loop between those two steps leaves the TrustStore holding a
        # certificate that cert-state.json says is absent.
        warmup.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await warmup

    if device_controller:
        await device_controller.wda_client.close()
        # The held CoreDevice input sessions, each an open RSD connection (#664).
        try:
            await device_controller.coredevice_input.close()
        except Exception:
            logger.debug("closing CoreDevice input sessions failed", exc_info=True)
        # The held DVT screenshot channels, each an open RSD connection (#623).
        # Before the native tunnels below: a channel holds a lease on one.
        try:
            if device_controller.pmd3.held_screenshots is not None:
                await device_controller.pmd3.held_screenshots.close()
        except Exception:
            logger.debug("closing held screenshot channels failed", exc_info=True)
        # Apple's tunnels to Wi-Fi phones this server held open (#781).
        try:
            from server.device.ios.native_tunnel import close_all as close_native_tunnels

            await close_native_tunnels()
        except Exception:
            logger.debug("giving up the native tunnels failed", exc_info=True)
        # The gesture servers' adb forwards outlive this process otherwise:
        # adb keeps them until it restarts, one per run (#252).
        try:
            await device_controller.u2.close()
        except Exception:
            logger.warning("Stopping the Android gesture servers failed", exc_info=True)
        # The simulator's Web Inspector keeps every page this server opened a
        # session on bound to its connection until it is told otherwise, and
        # the next server could not read them until they navigated.
        try:
            await device_controller._close_web_inspector()
        except Exception:
            logger.debug("closing the Web Inspector connection failed", exc_info=True)
        # The phones' kept Web Inspector connections (#718).
        try:
            from server.device.web.phone_webinspector import POOL as phone_inspectors

            await phone_inspectors.close_all()
        except Exception:
            logger.debug("closing the phones' Web Inspector connections failed", exc_info=True)

    if (session_proxies := getattr(app.state, "session_proxies", None)) is not None:
        try:
            await session_proxies.stop_all()
        except Exception:
            logger.warning("Stopping the session proxies failed", exc_info=True)
    await _stop_all([
        *adapters.values(),
        *app.state.sim_log_adapters.values(),
        *app.state.device_log_adapters.values(),
        *app.state.plist_watchers.values(),
    ])
    await dedup.stop()

    # Restore system proxy if we configured it
    from server.proxy.system_proxy import restore_from_state
    restore_from_state()

    # Clean up state file (if daemon mode wrote one)
    remove_state()
    logger.info("Server stopped")


def _json_safe(value):
    """`value` with every non-finite float written as a string."""
    if isinstance(value, float) and not math.isfinite(value):
        return repr(value)
    if isinstance(value, dict):
        return {k: _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    return value


#: What a refused environment value is shown as. `env` (launch_app,
#: start_profile) may carry a token, and a 422 echoes each rejected input.
HIDDEN_ENV_VALUE = "[hidden]"


def _hide_env_in(value):
    """`value` with every environment value in it hidden, at any depth: a
    body is an object, or a list of them, or anything a caller sent."""
    if isinstance(value, dict):
        return {k: (_hidden(v) if k == "env" else _hide_env_in(v)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_hide_env_in(v) for v in value]
    return value


def _hidden(env):
    """Every value hidden, and each name cut where it stops being a name: a
    value written into one, `TOKEN=secret`, is a value too."""
    if not isinstance(env, dict):
        return HIDDEN_ENV_VALUE
    return {env_name_shown(str(k)): HIDDEN_ENV_VALUE for k in env}


def _hide_env(error: dict) -> dict:
    """One validation error, with no environment value in it: the rejected
    `env` itself, a value under it, or `env` anywhere inside a whole body a
    check rejected (whose `input` is the body, an object or a list)."""
    if "input" not in error:
        return error
    loc = tuple(error.get("loc") or ())
    value = error["input"]
    if "env" in loc:
        depth = len(loc) - loc.index("env") - 1      # 0: the mapping, 1: one value
        value = _hidden(value) if depth == 0 else HIDDEN_ENV_VALUE
    else:
        value = _hide_env_in(value)
    return {**error, "input": value}


async def _validation_error(_request: Request, exc: RequestValidationError) -> JSONResponse:
    """FastAPI's own 422, made able to describe a NaN.

    The default handler echoes each rejected input back, and a `NaN` or
    `Infinity` in a request body cannot be written as JSON, so refusing one
    crashed the handler and answered 500 -- a bad request reported as quern
    breaking (#252's review). Same shape as the default, the offending values
    as strings.
    """
    errors = [_hide_env(e) for e in exc.errors()]
    return JSONResponse(status_code=422,
                        content={"detail": _json_safe(jsonable_encoder(errors))})


def create_app(
    config: ServerConfig | None = None,
    process_filter: str | None = None,
    enable_syslog: bool = False,
    enable_oslog: bool = False,
    subsystem_filter: str | None = None,
    enable_crash: bool = True,
    crash_dir: Path | None = None,
    crash_extra_watch_dirs: list[Path] | None = None,
    crash_process_filter: str | None = None,
    enable_proxy: bool = True,
    proxy_port: int = 9101,
    on_crash_hook: str | None = None,
    local_capture_processes: list[str] | None = None,
) -> FastAPI:
    """Create and configure the FastAPI application."""
    if config is None:
        config = ServerConfig()

    app = FastAPI(
        title="Quern",
        version=get_version(),
        description="Debug log capture and AI context server",
        lifespan=lifespan,
    )
    app.add_exception_handler(RequestValidationError, _validation_error)

    # Store shared state
    app.state.config = config
    # One arrival clock for the three log buffers, so a single summary cursor
    # orders an entry against all of them (#317).
    log_clock = ArrivalClock()
    app.state.ring_buffer = RingBuffer(max_size=config.ring_buffer_size, clock=log_clock)
    app.state.server_buffer = RingBuffer(max_size=1_000, clock=log_clock)
    # Crashes arrive a handful per session, so 1,000 is effectively "all of
    # them" -- the point is that nothing else can take their room.
    app.state.crash_buffer = RingBuffer(max_size=1_000, clock=log_clock)
    app.state.process_filter = process_filter
    app.state.enable_syslog = enable_syslog
    app.state.enable_oslog = enable_oslog
    app.state.subsystem_filter = subsystem_filter
    app.state.enable_crash = enable_crash
    app.state.crash_dir = crash_dir
    app.state.crash_extra_watch_dirs = crash_extra_watch_dirs or []
    app.state.crash_process_filter = crash_process_filter
    app.state.enable_proxy = enable_proxy
    app.state.proxy_port = proxy_port
    app.state.on_crash_hook = on_crash_hook
    app.state.local_capture_processes = local_capture_processes or []
    app.state.ingestion_filter = None
    app.state.source_adapters = {}
    app.state.crash_adapter = None
    app.state.build_adapter = None
    app.state.proxy_adapter = None
    app.state.flow_store = None
    app.state.device_controller = None
    app.state.device_pool = None
    app.state.preview_manager = None
    app.state.scrcpy_preview = None
    app.state.sim_log_adapters = {}
    app.state.device_log_adapters = {}
    app.state.network_state = None  # populated when the lifespan starts the monitor

    # Screen landmarks
    from server.config import get_knowledge_bases
    from server.knowledge.landmarks import LandmarkRegistry, load_remembered
    from server.knowledge.session_landmarks import SessionLandmarks
    # Answers as the calling session sees the sets: its own uploaded ones in
    # place of the server-wide ones, app by app (#560).
    app.state.landmark_registry = SessionLandmarks(LandmarkRegistry())
    # Knowledge bases remembered with load_landmarks(remember=true), and how
    # each one loaded -- list_landmarks reports it.
    app.state.landmark_startup = load_remembered(
        app.state.landmark_registry, get_knowledge_bases())

    # Screenshot timeline state
    app.state.active_timeline = None

    # Timeline middleware — must be added before auth so it wraps the action endpoints
    from server.screenshot_timeline import TimelineMiddleware
    app.add_middleware(TimelineMiddleware)

    # Reservations (#254): which requests change a device, and refusing a
    # change to one another session holds. Inside auth, so an unauthenticated
    # request's body is never read; inside session attribution, which it needs.
    from server.device_access import AccessMiddleware
    app.add_middleware(AccessMiddleware)

    # What a client key may reach (#254, phase 2): inside auth, which decides
    # the principal, and outside the access check, which reads the session
    # this puts in the client's namespace.
    from server.scopes import ScopeMiddleware
    app.add_middleware(ScopeMiddleware)

    # Auth middleware: the owner's key, or a client key from `quern clients add`.
    from server.clients import ClientKeys
    app.state.clients = ClientKeys()
    from server.config import CONFIG_DIR as _CONFIG_DIR
    from server.config import upload_settings as _upload_settings
    from server.uploads import UploadStore

    _uploads_cfg = _upload_settings()
    app.state.uploads = UploadStore(_CONFIG_DIR / "uploads", _uploads_cfg["max_bytes"],
                                    min_free_bytes=_uploads_cfg["min_free_bytes"],
                                    knowledge_max_bytes=_uploads_cfg["knowledge_max_bytes"],
                                    knowledge_max_files=_uploads_cfg["knowledge_max_files"])
    app.add_middleware(APIKeyMiddleware, api_key=config.api_key, clients=app.state.clients)

    # Session attribution (#254). Outside auth, so it is set before anything
    # below runs; pure ASGI, so the ContextVar reaches the handler's task.
    from server.session import SessionMiddleware
    app.add_middleware(SessionMiddleware)

    # CORS — allow local origins (Quern Helm, browser dev tools, etc.)
    # Must be added after auth so it wraps auth (handles OPTIONS preflight first)
    app.add_middleware(
        CORSMiddleware,
        allow_origin_regex=r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$",
        allow_methods=["*"],
        allow_headers=["*"],
        # Readable from browser JS too (Quern Helm, dev tools); a header CORS
        # does not expose is invisible to a page even when it arrives.
        expose_headers=["X-Quern-Session-Warning"],
    )

    # Routes
    app.include_router(logs_router)
    app.include_router(trace_router)
    app.include_router(recordings_router)
    app.include_router(replays_router)
    app.include_router(profiles_router)
    app.include_router(sessions_router)
    from server.api.remote import router as remote_router
    app.include_router(remote_router)
    from server.api.uploads import router as uploads_router
    app.include_router(uploads_router)
    from server.api.git_sandbox import router as git_sandbox_router
    app.include_router(git_sandbox_router)
    from server.api.screenshots import router as screenshots_router
    app.include_router(screenshots_router)
    app.include_router(crashes_router)
    app.include_router(builds_router)
    app.include_router(proxy_router)
    app.include_router(proxy_intercept_router)
    app.include_router(session_capture_router)
    app.include_router(proxy_certs_router)
    app.include_router(device_router)
    app.include_router(device_ui_router)
    app.include_router(device_pool_router)
    app.include_router(wda_router)
    app.include_router(build_app_router)
    app.include_router(app_state_router)
    app.include_router(landmarks_router)
    app.include_router(system_router)

    @app.get("/")
    async def root() -> RedirectResponse:
        """Redirect root to API docs."""
        return RedirectResponse(url="/docs")

    @app.get("/health")
    async def health() -> dict:
        """Fast liveness ping.

        Intentionally does NO device-tool probing (that lives on /tools and the
        `doctor` command). check_tools() shells out to adb/simctl/idb/etc., and a
        slow probe like `idb list-targets` (~5s) previously pushed /health past
        the CLI's 2s health-check timeout — making `quern status`/`start` wrongly
        report the server as down/stale. Keep this endpoint sub-millisecond.

        `host_id` names this installation (#254, phase 3): a client compares
        it with its own to tell whether it shares this server's disk, which
        decides whether a path it sends means anything here.
        """
        return {"status": "ok", "version": get_version(), "host_id": host_id()}

    @app.get("/api/v1/health")
    async def api_health() -> dict:
        """Fast liveness ping — see health()."""
        return {"status": "ok", "version": get_version(), "host_id": host_id()}

    @app.get("/tools")
    async def tools() -> dict:
        """Device-tool availability + UI cache stats.

        Split out of /health so the health ping stays fast (tool probes can take
        several seconds). Consumed by the `doctor` and `status` CLI commands.
        Public, like /health — it returns only non-sensitive availability flags.
        """
        tools_status: dict = {}
        cache_stats: dict = {}
        if hasattr(app.state, "device_controller") and app.state.device_controller:
            tools_status = await app.state.device_controller.check_tools(adopt=True)
            cache_stats = app.state.device_controller.get_cache_stats()
        # Availability flags only. The per-site inventory carries absolute
        # paths -- account names and filesystem layout -- and lives behind auth
        # at /api/v1/device/tools/sites instead.
        return {"tools": tools_status, "ui_cache": cache_stats}

    return app


def _home_relative(path: str | Path) -> str:
    """`path` as a person reads it: under the home directory, with `~`."""
    p = Path(path).expanduser()
    try:
        return "~/" + str(p.relative_to(Path.home()))
    except ValueError:
        return str(p)


def _crash_dir_shown(crash_dir: str | None) -> str:
    """The directory the crash watcher really uses: --crash-dir, or the state
    directory's -- not a fixed ~/.quern, which under QUERN_STATE_DIR named a
    directory this server never wrote to (#487)."""
    from server.sources import crash as crash_mod

    return _home_relative(crash_dir or crash_mod.CRASH_DIR)


def _add_server_flags(parser: argparse.ArgumentParser) -> None:
    """Add shared server flags to a subcommand parser."""
    parser.add_argument(
        "--host", default="127.0.0.1",
        help="Bind host (default: 127.0.0.1; anything else exposes the API, keys "
             "and all, to the network unencrypted)")
    parser.add_argument("--port", type=int, default=None,
                        help=f"Bind port (default: {DEFAULT_SERVER_PORT})")
    parser.add_argument("--process", "-p", default=None, help="Filter logs to this process name")
    parser.add_argument(
        "--buffer-size", type=int, default=10_000, help="Ring buffer size (default: 10000)"
    )
    parser.add_argument("--verbose", "-v", action="store_true", help="Enable debug logging")
    parser.add_argument(
        "--oslog", action="store_true", default=False,
        help="Enable OSLog adapter (default: off)",
    )
    parser.add_argument(
        "--no-oslog", action="store_true", default=False,
        help="Disable OSLog adapter",
    )
    parser.add_argument("--subsystem", default=None, help="OSLog subsystem filter")
    parser.add_argument(
        "--no-crash", action="store_true", default=False,
        help="Disable crash report watcher",
    )
    parser.add_argument(
        "--crash-dir", default=None, type=Path,
        help="Directory to watch for crash reports (default: ~/.quern/crashes)",
    )
    parser.add_argument(
        "--simulator-crashes",
        action=argparse.BooleanOptionalAction, default=True,
        help=(
            "Watch ~/Library/Logs/DiagnosticReports/ for simulator "
            "crash reports (default: enabled)"
        ),
    )
    parser.add_argument(
        "--crash-process-filter", default=None, type=str,
        help="Only capture crashes whose process name contains this string",
    )
    parser.add_argument(
        "--syslog", action="store_true", default=False,
        help="Enable idevicesyslog capture from USB-connected devices (default: off)",
    )
    parser.add_argument(
        "--no-syslog", action="store_true", default=False,
        help="Disable idevicesyslog capture (default: already off)",
    )
    parser.add_argument(
        "--on-crash", default=None, type=str,
        help="Shell command to run on each crash (CrashReport JSON piped to stdin)",
    )
    parser.add_argument(
        "--no-proxy", action="store_true", default=False,
        help="Disable the mitmproxy network capture adapter",
    )
    parser.add_argument(
        "--proxy-port", type=int, default=None,
        help="Port for the mitmproxy listener (default: 9101)",
    )


def _keep_running_ports(args: argparse.Namespace) -> argparse.Namespace:
    """For a restart, stay on the ports the server is actually using.

    `restart` takes no ports of its own, so they arrived as None and
    `_resolve_args` filled in the defaults -- meaning a server started on
    another port came back on 9100. That is not hypothetical: `quern update`
    restarts the server for you, so an update silently moved it, and the
    state file recorded the new port while every script that had been told
    the old one broke.

    Only when the caller said nothing. `quern restart --port N` is a request
    to move, and this must not override it.

    Called before `_resolve_args`, which is the last moment "the user did not
    say" is still distinguishable from "the user said the default".
    """
    state = read_state()
    if not state:
        return args
    from server.__main__ import _valid_port

    if getattr(args, "port", None) is None:
        port = _valid_port(state.get("server_port"))
        if port is not None:
            args.port = port
    if getattr(args, "proxy_port", None) is None:
        proxy_port = _valid_port(state.get("proxy_port"))
        if proxy_port is not None:
            args.proxy_port = proxy_port
    return args


def _resolve_args(args: argparse.Namespace) -> argparse.Namespace:
    """Fill in defaults for None-valued port args."""
    if args.port is None:
        args.port = DEFAULT_SERVER_PORT
    if args.proxy_port is None:
        args.proxy_port = DEFAULT_PROXY_PORT
    return args


def _is_our_process(pid: int) -> bool:
    """Check if a PID belongs to a quern-debug-server process (PID reuse guard)."""
    from server.lifecycle.ports import _is_quern_process
    return _is_quern_process(pid)


def _config_or_exit(**kwargs: str | int) -> ServerConfig:
    """Build the config, or stop with the reason on one line.

    An api-key file quern cannot use is a setup problem with a one-line fix,
    and the sentence saying what to do is the whole value of the check. A
    traceback buries it under frames from inside a dataclass.
    """
    try:
        return ServerConfig(**kwargs)
    except ValueError as exc:
        print(f"\n  {exc}\n")
        sys.exit(1)


def _cmd_start(args: argparse.Namespace) -> None:
    """Start the server (daemon or foreground)."""
    # Reconcile Python deps before anything imports them. Cheap when in sync
    # (two stat calls); self-healing when not, including after a manual git
    # pull or a branch switch, which `quern update` never sees.
    from server.__main__ import _ensure_mcp_built, _ensure_python_deps
    _ensure_python_deps(quiet=True)

    # Rebuild the MCP server only when dist/ is actually stale. A release
    # tarball ships it built, and reaching for npm to confirm that is what made
    # a GUI-launched start fail on a machine with an fnm node (#193).
    if not _ensure_mcp_built(quiet=True):
        print("Warning: MCP server build failed — MCP tools may be stale")

    # Non-blocking update check (once per 24h)
    # In foreground mode, run synchronously so the user sees the message.
    # In daemon mode, defer to after fork — threads before fork are not
    # safe on macOS (ObjC runtime detects partially-initialized state from
    # dead threads in the child and aborts on the next fork/subprocess call).
    if args.foreground:
        try:
            from server.lifecycle.update_check import check_for_updates
            update_msg = check_for_updates()
            if update_msg:
                print(update_msg)
        except Exception:
            pass  # Never block startup

    # Check for existing instance
    existing = read_state()
    if existing and is_server_healthy(existing["server_port"]):
        print("Server already running")
        _print_status(existing)
        sys.exit(0)

    # Validated here, before anything is torn down. Everything below this
    # point has side effects: stale state is removed, ports are reclaimed from
    # stale quern processes, and the process daemonizes. An api-key file quern
    # cannot use would otherwise stop the start *after* all of that -- having
    # killed the previous instance's leftovers -- and, past daemonize(), in a
    # child whose output goes to the log, so the shell sees `quern start`
    # succeed and there is no server. The port is not known yet, and does not
    # need to be: nothing being checked here depends on it.
    _config_or_exit(host=args.host, ring_buffer_size=args.buffer_size)

    if existing:
        # Restore system proxy if stale state has it configured
        if existing.get("system_proxy_configured"):
            from server.proxy.system_proxy import restore_from_state_dict
            restore_from_state_dict(existing)
        # Stale state — clean up
        remove_state()

    # Resolve ports — try to reclaim from stale quern processes first,
    # only scan upward if occupied by something else
    server_port = args.port
    # Never scan onto the viewer's port (#449) or the remote listener's (#254):
    # their addresses are given out and must not move, and a default range
    # shifted by #446 would otherwise reach them.
    from server.config import remote_settings, viewer_settings
    viewer_port = viewer_settings()["port"]
    remote_port = remote_settings()["port"]
    if server_port in (viewer_port, remote_port):
        # Neither is ever the server's, asked for or not.
        print(f"Port {server_port} is the "
              f"{'viewer' if server_port == viewer_port else 'remote listener'}'s")
        server_port = find_available_port(
            server_port + 1, host=args.host,
            exclude={args.proxy_port, viewer_port, remote_port},
        )
        print(f"Using port {server_port} instead (override with --port)")
    elif not reclaim_port(server_port, args.host):
        print(f"Port {server_port} is in use by another application")
        server_port = find_available_port(
            server_port + 1, host=args.host,
            exclude={args.proxy_port, viewer_port, remote_port},
        )
        print(f"Using port {server_port} instead (override with --port)")

    proxy_port = args.proxy_port
    enable_proxy = not args.no_proxy
    if enable_proxy:
        # Never the server's port. Neither is bound yet, so reclaim_port alone
        # found it free for both: a restart that moved the server to 9110
        # while the proxy had scanned up to 9110 put the two on one port
        # (review, #446).
        if proxy_port in (server_port, viewer_port, remote_port):
            print(f"Proxy port {proxy_port} is taken by quern's server, viewer or "
                  "remote listener")
            proxy_port = find_available_port(
                proxy_port + 1,
                host=args.host,
                exclude={server_port, viewer_port, remote_port},
            )
            print(f"Using proxy port {proxy_port} instead (override with --proxy-port)")
        elif not reclaim_port(proxy_port, args.host):
            print(f"Proxy port {proxy_port} is in use by another application")
            proxy_port = find_available_port(
                proxy_port + 1,
                host=args.host,
                exclude={server_port, viewer_port, remote_port},
            )
            print(f"Using proxy port {proxy_port} instead (override with --proxy-port)")

    # Daemonize if not foreground mode
    if not args.foreground:
        daemonize(server_port, proxy_port if enable_proxy else None)
        # daemonize() never returns — it spawns a child process and exits.

    # Configure logging
    # QUERN_LOG_LEVEL turns debug logging on without restarting through a
    # different command line -- which matters because the thing you most want
    # it for (an action that hung) is not reproducible on demand. `--verbose`
    # still wins if it is passed.
    # A whitelist rather than getattr(logging, name): `logging` has plenty of
    # uppercase attributes that are not levels, and one of them resolving to a
    # truthy non-level would configure logging with nonsense.
    _LEVELS = {
        "DEBUG": logging.DEBUG, "INFO": logging.INFO, "WARNING": logging.WARNING,
        "ERROR": logging.ERROR, "CRITICAL": logging.CRITICAL,
    }
    _env_level = os.environ.get("QUERN_LOG_LEVEL", "").strip().upper()
    _level = (
        logging.DEBUG if args.verbose
        else _LEVELS.get(_env_level, logging.INFO)
    )
    logging.basicConfig(
        level=_level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    # Daemon-mode update check — runs in the child process after fork,
    # so threads and ObjC state are clean.
    if not args.foreground:
        import threading

        def _bg_update_check():
            try:
                from server.lifecycle.update_check import check_for_updates
                msg = check_for_updates()
                if msg:
                    logger.info(msg)
            except Exception:
                pass

        threading.Thread(target=_bg_update_check, daemon=True).start()

    # Built again, now that the port is resolved. The first call is the one
    # that refuses; this one cannot fail for a reason that one would not have
    # caught, and constructing it twice is cheaper than carrying a half-built
    # config through the port resolution above.
    config = _config_or_exit(
        host=args.host, port=server_port, ring_buffer_size=args.buffer_size,
    )

    enable_syslog = args.syslog is True and not args.no_syslog
    enable_oslog = args.oslog is True and not args.no_oslog
    enable_crash = not args.no_crash
    # Widened here too, and this is the entry point that matters most for
    # anyone already using the feature: `quern enable-local-capture MyApp` on
    # any released version wrote `["MyApp"]` to config.json, and the lifespan
    # routes straight from that file. Fixing only the endpoint and the CLI left
    # every existing install still capturing nothing after upgrading -- the
    # exact bug this change is about, surviving on the path where users live.
    #
    # `only` is deliberately not honoured here: config.json stores a bare list,
    # so a stored narrow list cannot be told apart from one narrowed by
    # accident. Widening is the safe reading of an ambiguous record -- capturing
    # more than asked is visible and recoverable, capturing nothing is the
    # silent failure. Persisting the distinction is the follow-up (#275 notes).
    # Both bound here, not just the one the branch needs. `_capture_added`
    # assigned only inside the `if` meant `quern start --no-proxy` raised
    # UnboundLocalError building the state dict, before the server started at
    # all -- and no test started with the proxy off, so the suite was green.
    local_capture_processes: list[str] = []
    _capture_added: list[str] = []
    if enable_proxy:
        local_capture_processes, _capture_added = with_capture_minimum(
            get_local_capture_processes(),
        )
        # Warn rather than refuse, as with the CA: the list was chosen in an
        # earlier process, perhaps deliberately with whole_mac (which is not
        # stored), and failing to boot over it is worse than the state itself.
        _leading = leading_exclusion(local_capture_processes)
        if _leading:
            logger.warning(
                "local_capture starts with the exclusion %r, so it captures "
                "every process on the Mac except those excluded: %s",
                _leading, local_capture_processes,
            )
            print(f"  Warning: local capture starts with {_leading!r}, so it "
                  "captures EVERY process on the Mac except those excluded.")

    # Auto-fix developer dir before any tool checks
    developer_dir_msg = _fix_developer_dir()

    # Write state file. The active device persists across restarts via its
    # own sidecar file (server/lifecycle/state.py:ACTIVE_DEVICE_FILE) — no
    # need to round-trip it through state.json, which gets deleted on stop.
    state_dict = {
        "pid": os.getpid(),
        "server_host": args.host,
        "local_ip": detect_local_ip(),
        "server_port": server_port,
        "proxy_port": proxy_port,
        "proxy_enabled": enable_proxy,
        "proxy_status": "starting" if enable_proxy else "disabled",
        "local_capture": local_capture_processes,
        # What start-up added on this boot, not just the total. The foreground
        # banner says it, but `quern start` daemonizes by default: the child
        # runs with `args.foreground` false so the banner never prints, and the
        # parent reports from this file. Putting it here is what makes the
        # addition visible to the default path -- and to `quern status` later,
        # which is where someone whose Safari broke will actually look.
        "local_capture_added": _capture_added,
        "started_at": datetime.now(UTC).isoformat(),
        "api_key": config.api_key,
    }
    if developer_dir_msg:
        state_dict["developer_dir_note"] = developer_dir_msg
    write_state(state_dict)

    from server.config import bind_warning

    exposed = bind_warning(config.host)
    if exposed:
        logger.warning("Warning: %s", exposed)
        # Printed whether or not in the foreground: the daemonizing parent
        # never sees the child's banner, so it reads this from the state file.
        print(f"  Warning: {exposed}", file=sys.stderr)

    if args.foreground:
        from server import config as _config_mod

        print(f"Quern v{get_version()}")
        print(f"  http://{config.host}:{server_port}")
        print(f"  API key: {config.api_key[:8]}...{config.api_key[-4:]}")
        print(f"  API key file: {_home_relative(_config_mod.API_KEY_FILE)}")
        if args.process:
            print(f"  Process filter: {args.process}")
        if enable_oslog:
            sub = args.subsystem or "(all)"
            print(f"  OSLog: enabled (subsystem: {sub})")
        if enable_crash:
            print(f"  Crash watcher: enabled (dir: {_crash_dir_shown(args.crash_dir)})")
            if args.simulator_crashes:
                print(f"  Simulator crashes: enabled ({DIAGNOSTIC_REPORTS_DIR})")
            if args.crash_process_filter:
                print(f"  Crash process filter: {args.crash_process_filter}")
        if enable_proxy:
            print(f"  Proxy: enabled (port: {proxy_port})")
            if local_capture_processes:
                print(f"  Local capture: {', '.join(local_capture_processes)}")
                if _capture_added:
                    # Say what start-up added, not just the total. These are
                    # newly routed through the proxy on this boot, so if the CA
                    # is not trusted on a booted simulator their HTTPS starts
                    # failing where it previously worked -- and without this
                    # line the user has no way to connect the two. Booting
                    # cannot refuse over a certificate (see
                    # `warn_if_capture_lacks_trust`), so saying so is the
                    # remedy available here.
                    print(f"    added for you: {', '.join(_capture_added)}")
                    print("    (a webview's requests leave through WebKit and an")
                    print("     OAuth hand-off through Safari; a booted simulator")
                    print("     that does not trust the CA has its TLS passed")
                    print("     through, not decrypted -- see simulator_tls in")
                    print("     proxy_status, or run: quern doctor)")
            else:
                print("  Local capture: disabled")
                print("    Capture simulator traffic without a system proxy:")
                print("    Run: quern enable-local-capture [process ...]")
        if args.on_crash:
            print(f"  On-crash hook: {args.on_crash}")
        if developer_dir_msg:
            for i, line in enumerate(developer_dir_msg.splitlines()):
                prefix = "  Note: " if i == 0 else "        "
                print(f"{prefix}{line}")
        print()

    crash_extra_watch_dirs = []
    if args.simulator_crashes:
        crash_extra_watch_dirs.append(DIAGNOSTIC_REPORTS_DIR)

    app = create_app(
        config=config,
        process_filter=args.process,
        enable_syslog=enable_syslog,
        enable_oslog=enable_oslog,
        subsystem_filter=args.subsystem,
        enable_crash=enable_crash,
        crash_dir=args.crash_dir,
        crash_extra_watch_dirs=crash_extra_watch_dirs,
        crash_process_filter=args.crash_process_filter,
        enable_proxy=enable_proxy,
        proxy_port=proxy_port,
        on_crash_hook=args.on_crash,
        local_capture_processes=local_capture_processes,
    )

    uv_config = uvicorn.Config(
        app,
        host=config.host,
        port=server_port,
        log_level="debug" if args.verbose else "info",
        loop="asyncio",  # uvloop uses fork+exec for subprocesses, which crashes on macOS
        # A held session's socket (#254): ping every 10s, and a peer that has
        # not answered 20s later is gone -- a host that lost power never sends
        # a FIN, and TCP can take hours to notice. Its session enters grace.
        ws_ping_interval=10.0,
        ws_ping_timeout=20.0,
    )
    server = uvicorn.Server(uv_config)
    try:
        server.run()
    except KeyboardInterrupt:
        pass  # Clean shutdown already handled by lifespan


def _restore_system_proxy_if_needed(state: dict) -> None:
    """Restore system proxy from state dict if configured (for stale/crash recovery)."""
    if state.get("system_proxy_configured"):
        from server.proxy.system_proxy import restore_from_state_dict
        if restore_from_state_dict(state):
            print("Restored system proxy settings")


def _cmd_stop(args: argparse.Namespace) -> None:
    """Stop the running server daemon."""
    state = read_state()
    if not state:
        print("No server running")
        return

    pid = state.get("pid")
    if not pid:
        _restore_system_proxy_if_needed(state)
        remove_state()
        print("No server running (stale state cleaned up)")
        return

    # Check if process exists
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        _restore_system_proxy_if_needed(state)
        remove_state()
        print("No server running (stale state cleaned up)")
        return

    # PID reuse guard
    if not _is_our_process(pid):
        _restore_system_proxy_if_needed(state)
        remove_state()
        print(f"Warning: PID {pid} is not a quern-debug-server process (stale state cleaned up)")
        return

    # Send SIGTERM — the server's lifespan handler will restore system proxy
    print(f"Stopping server (pid {pid})...")
    os.kill(pid, signal.SIGTERM)

    # Wait for exit
    for _ in range(50):  # 5 seconds at 100ms intervals
        time.sleep(0.1)
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            remove_state()
            print("Server stopped")
            return

    # Force kill — lifespan didn't run, so we must restore system proxy
    print("Server didn't stop gracefully, sending SIGKILL...")
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    # Re-read state since server may have partially updated it
    state = read_state() or state
    _restore_system_proxy_if_needed(state)

    # Clean up orphaned proxy subprocess (SIGKILL doesn't propagate
    # to children, so mitmdump may still be holding the proxy port)
    proxy_port = state.get("proxy_port")
    if proxy_port:
        reclaim_port(proxy_port)

    remove_state()
    print("Server killed")


def _cmd_restart(args: argparse.Namespace) -> None:
    """Restart the server daemon."""
    _cmd_stop(args)
    time.sleep(0.5)
    _cmd_start(args)


def _cmd_status(args: argparse.Namespace) -> None:
    """Show server status."""
    state = read_state()
    if not state:
        print("No server running")
        # Owed upgrades are not the server's: said whether or not it runs
        # (CodeRabbit on #726).
        for line in _pending_tool_lines():
            print(line)
        sys.exit(1)

    port = state.get("server_port", DEFAULT_SERVER_PORT)
    if not is_server_healthy(port):
        print("Server state file exists but server is not responding")
        print("  State file may be stale. Run 'quern-debug-server stop' to clean up.")
        for line in _pending_tool_lines():
            print(line)
        sys.exit(1)

    # Calculate uptime
    started = state.get("started_at")
    if started:
        try:
            start_dt = datetime.fromisoformat(started)
            uptime = datetime.now(UTC) - start_dt
            hours, remainder = divmod(int(uptime.total_seconds()), 3600)
            minutes, seconds = divmod(remainder, 60)
            state["_uptime"] = f"{hours}h {minutes}m {seconds}s"
        except (ValueError, TypeError):
            pass

    _print_status(state)
    if "_uptime" in state:
        print(f"  Uptime:     {state['_uptime']}")

    # Device-tool availability. Fetched explicitly from /tools (NOT /health, which
    # is now a fast liveness ping). This adds a few seconds to `status` because it
    # probes adb/simctl/idb/etc. — acceptable for a manual command.
    tools_data = fetch_tools(port)
    if tools_data and tools_data.get("tools"):
        line = ", ".join(
            f"{name} {'✓' if ok else '✗'}"
            for name, ok in sorted(tools_data["tools"].items())
        )
        print(f"  Tools:      {line}")
    from server import disk_usage

    report, reason = disk_usage.fetch(port)
    lines = disk_usage.report_lines(report) if report is not None else [f"not checked: {reason}"]
    print(f"  Disk:       {lines[0]}")
    for extra in lines[1:]:
        print(f"              {extra}")
    for line in _pending_tool_lines():
        print(line)
    sys.exit(0)


def _pending_tool_lines() -> list[str]:
    """The required upgrades an update could not finish (#725), as status
    lines with the command to run: one that needs sudo and had no terminal,
    or one that ran and is still below its floor."""
    from server.lifecycle.updater import read_pending

    lines = []
    for item in read_pending():
        name = f"{item.get('name')} ({item.get('role')})"
        label = "Needs a terminal" if item.get("needs_root") else "Still required"
        lines.append(f"  {label}: {name} {item.get('current')} is "
                     f"{item.get('reason') or 'out of date'}")
        command = " ".join(item.get("command") or [])
        if command:
            lines.append(f"              run: {command}")
    return lines


def _fetch_device_tools() -> tuple[dict | None, str]:
    """Device-tool availability from the running server, or None and the reason.

    ``None`` means "could not ask" and is deliberately distinct from ``{}``,
    which means "asked, and the server has no device controller". Collapsing
    the two would report a check that never ran as one that came back empty.

    This is the only part of doctor that needs a server at all.
    """
    state = read_state()
    if not state:
        return None, "no server running (start it with `quern start`)"

    port = state.get("server_port", DEFAULT_SERVER_PORT)
    if not is_server_healthy(port):
        return None, f"server on port {port} is not responding on /health"

    data = fetch_tools(port)
    if data is None:
        return None, f"server on port {port} did not answer /tools"

    tools = data.get("tools")
    if not isinstance(tools, dict):
        # An explicit null is not the same as a missing key, and `.get(k, {})`
        # only defaults on the latter. Without this, a null answer produced a
        # dangling "not checked — " with no reason, blaming an unreachable
        # server for one that replied.
        return None, f"server on port {port} answered /tools without a tool list"
    return tools, ""


@contextlib.contextmanager
def _update_check_logged_to_file() -> Iterator[bool]:
    """Send the update check's own log lines to server.log, not the terminal.

    The daemon gets this for free: `daemonize()` redirects its stderr into
    server.log, so a `logger.warning` lands there. A CLI command has no such
    redirection and no handler, so logging falls back to stderr -- which would
    print the raw exception on screen directly underneath the one-line summary
    that exists to replace it, and would make "the full error is in
    server.log" a false promise in the same breath.
    """
    log = logging.getLogger(__name__)
    from server.lifecycle.daemon import LOG_FILE

    handler = None
    previous = log.propagate
    # Off first, and regardless of whether the handler opens. Leaving it on in
    # the failure case sends the record to the CLI's root handler, which prints
    # it to stderr -- the raw exception, directly underneath the one-line
    # summary that exists to replace it.
    log.propagate = False
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        handler = logging.FileHandler(LOG_FILE)
        handler.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
        )
        log.addHandler(handler)
    except OSError:
        # An unwritable log directory must not stop the check. The summary and
        # the remedy still reach the reader; only the detail is lost -- and the
        # caller is told, so it does not point at a file nothing was written to.
        handler = None
    try:
        yield handler is not None
    finally:
        log.propagate = previous
        if handler is not None:
            log.removeHandler(handler)
            handler.close()


def _is_from_this_run(info: dict, started: datetime) -> bool:
    """Whether this update-info record was written by the check just made.

    Compared rather than assumed, because "the file exists" and "the file
    answers the question I just asked" are different claims and only the second
    one is safe to print. A record with no readable timestamp is not trusted:
    there is no way to tell which run it belongs to, and guessing in the
    optimistic direction is what reports a stale "up to date".
    """
    stamp = info.get("checked_at")
    if not isinstance(stamp, str):
        return False
    try:
        checked_at = datetime.fromisoformat(stamp)
    except ValueError:
        return False
    if checked_at.tzinfo is None:
        checked_at = checked_at.replace(tzinfo=UTC)
    # A second of slack: the record's timestamp is taken inside the check, a
    # moment after `started`, but a filesystem with coarse clock granularity --
    # or a record written by a process whose clock is a hair behind -- should
    # not read as stale.
    return checked_at >= started - timedelta(seconds=1)


def _cmd_check_updates() -> int:
    """Ask now, rather than waiting for the daily check.

    The cached answer in update-info.json is refreshed at most once a day, so
    a release landing this afternoon is not offered until tomorrow. The CLI has
    never had this problem -- `quern update` checks when you run it -- but
    anything reading the cache does, the menu bar included.
    """
    from server.lifecycle.update_check import (
        CheckFailure,
        check_for_updates,
        read_update_info,
    )

    failures: list[CheckFailure] = []
    # Before the check, so the cache it leaves can be told apart from the one
    # that was already there. See the freshness test below.
    started = datetime.now(UTC)
    with _update_check_logged_to_file() as detail_was_logged:
        # force=True: someone asked. That skips the once-a-day rate limit and
        # the "update_check": false opt-out alike, because the opt-out governs
        # the automatic check and this is not one.
        message = check_for_updates(force=True, on_error=failures.append)

    if failures:
        # Before the cache is consulted, deliberately. read_update_info()
        # returns whatever the last *successful* check left behind, so asking
        # it first lets a stale "update available" answer a question the
        # network never got to.
        for line in failures[0].lines():
            print(line, file=sys.stderr)
        # Where the raw error went. The screen gets a summary now, so this is
        # the pointer to the thing that actually happened.
        if detail_was_logged:
            from server.lifecycle.daemon import LOG_FILE
            print(f"The full error is in {LOG_FILE}", file=sys.stderr)

        return 1

    info = read_update_info() or {}

    # The cache only answers for this run if this run wrote it. A raised
    # exception is not the only way to learn nothing: check_for_updates returns
    # None silently when it cannot read a local version or a HEAD sha, and
    # _write_update_info swallows its own write errors -- so the check can come
    # back having produced no result at all while a record from days ago sits
    # on disk. Reporting that as today's answer is the same false all-clear the
    # failure ordering above exists to prevent, arrived at down a quieter path.
    if not _is_from_this_run(info, started):
        print("Could not check for updates: the check produced no result.",
              file=sys.stderr)
        print("Try again. If it keeps happening, run `quern capture-env` and "
              "open an issue.", file=sys.stderr)
        return 1

    if info.get("update_available"):
        print(message or f"Update available: v{info.get('latest_version')}")
        return 0

    current = info.get("current_version") or "unknown"
    print(f"Up to date (v{current}, channel '{info.get('channel', 'stable')}').")
    return 0


def _report_bind() -> None:
    """Where the running server's API listens, warning if beyond loopback
    (#254, phase 2). Informational: a choice the owner made, not a fault."""
    from server.config import bind_warning

    state = read_state()
    if not state:
        return
    host = state.get("server_host") or "127.0.0.1"
    exposed = bind_warning(host)
    print("API listener:")
    print(f"  ⚠ {exposed}" if exposed else f"  ✓ {host} (this Mac only)")
    from server.config import sessions_settings

    # The mode the running server took at start-up, from its state file; the
    # configured one only to say a restart is due. A server from before the
    # setting existed records none, and runs shared.
    running = state.get("visibility") or "shared"
    configured = sessions_settings()
    print(f"  {'✓' if running == 'shared' or running == 'blind' else '?'} sharing: {running}"
          + (" (client keys see only their own devices' data)" if running == "blind" else ""))
    if configured["visibility_note"]:
        print(f"  ⚠ {configured['visibility_note']}")
    elif configured["visibility"] != running:
        print(f"  ⚠ config.json now says {configured['visibility']!r}: restart the server "
              f"(quern restart) for it to take effect")


def _report_held_sessions() -> None:
    """Held sessions and their devices (#254), with any in grace called out:
    a device held by an agent that crashed is visible here rather than
    mysterious. Informational -- it never changes doctor's exit code, and a
    server that is down is already reported by the device-tool section."""
    import json
    import urllib.error
    import urllib.request

    from server.__main__ import _server_base_url
    from server.config import API_KEY_FILE
    from server.remote.client import loopback_opener

    print("Held sessions:")
    url = _server_base_url()
    if url is None:
        print("  ? not checked — no server answering")
        return
    try:
        key = API_KEY_FILE.read_text().strip()
        req = urllib.request.Request(url + "/api/v1/sessions",
                                     headers={"Authorization": f"Bearer {key}",
                                              "X-Quern-Session": "cli"})
        with loopback_opener().open(req, timeout=5) as resp:
            sessions = json.loads(resp.read() or b"{}").get("sessions") or []
    except (OSError, ValueError, urllib.error.URLError) as e:
        print(f"  ? not checked — {e}")
        return
    if not sessions:
        print("  none")
        return
    for s in sessions:
        devices = ", ".join(r["udid"] for r in s.get("reservations") or []) or "no devices"
        if s.get("state") == "grace":
            left = s.get("grace_remaining_s")
            print(f"  ⚠ {s['id']}: connection lost, holding {devices} for "
                  f"{int(left) if left is not None else '?'}s more "
                  f"(free now: quern session release {s['id']})")
        else:
            print(f"  ✓ {s['id']}: live, holding {devices}")


def _report_disk() -> None:
    """What the simulators and quern's stores take (#581). Diagnostic only: a
    full disk is reported, not a doctor failure."""
    from server import disk_usage

    print("Disk:")
    state = read_state()
    port = state.get("server_port", DEFAULT_SERVER_PORT) if state else None
    report, reason = (disk_usage.fetch(port) if port and is_server_healthy(port)
                      else (None, "no server running (start it with `quern start`)"))
    for line in (disk_usage.report_lines(report) if report is not None
                 else [f"? not checked — {reason}"]):
        print(f"  {line}")


def _report_iphone_control() -> None:
    """How a physical iPhone is driven, and whether WebDriverAgent can run
    here (#664). Diagnostic only: no WDA is the default."""
    import asyncio

    from server.config import get_device_ui_reader
    from server.tooling.wda_availability import NO_XCODE, wda_unavailable_reason

    reader = get_device_ui_reader()
    try:
        reason = asyncio.run(wda_unavailable_reason())
    except Exception as e:  # noqa: BLE001 -- a check that could not run is said
        print("iPhone control:")
        print(f"  ? WebDriverAgent not checked — {e}")
        return
    print("iPhone control:")
    print("  ✓ " + ("without WebDriverAgent (iOS 27 and later)" if reader == "coredevice"
                    else "through WebDriverAgent"))
    if reason:
        mark = "✗" if reader == "wda" else "·"
        print(f"  {mark} WebDriverAgent cannot run here: {reason}")
        if reader == "wda" and reason != NO_XCODE:
            print("    Phones on iOS 27 and later are driven without it until it can: "
                  "`quern set-device-reader no-wda`.")
    else:
        print("  ✓ WebDriverAgent can run here")


def _report_phones(fix: bool = False) -> tuple[bool, bool | None]:
    """Each iPhone on USB: Developer Mode, and the developer disk image that
    input and app control need (#706). Xcode mounts the image when it
    first meets a phone; with no Xcode, `--fix` mounts it with
    pymobiledevice3, and says where the image comes from, and reveals the
    Developer Mode switch in Settings.

    Returns `(checked, repaired)` as `_report_menubar` does: `repaired` is
    None when nothing needed it. One event loop for the section."""
    import asyncio

    return asyncio.run(_report_phones_async(fix))


async def _report_phones_async(fix: bool) -> tuple[bool, bool | None]:
    from server.device.ios import phone_readiness

    print("iPhones:")
    try:
        found = await phone_readiness.phones()
    except Exception as e:  # noqa: BLE001 -- a check that could not run is said
        print(f"  ? not checked — {e}")
        return False, None
    if not found:
        print("  · none on USB")
        return True, None
    checked, repaired = True, None
    for udid, name, version in found:
        state = await phone_readiness.readiness(udid)
        label = f"{state.name or name or udid[:8]} (iOS {state.os_version or version or '?'})"
        if state.errors:
            checked = False
            for error in state.errors:
                print(f"  ? {label}: {error}")
        if state.developer_mode is False:
            print(f"  ✗ {label}: Developer Mode is off. Turn it on in Settings > Privacy & "
                  "Security > Developer Mode; the phone restarts to apply it.")
            if fix:
                repaired = await _reveal_developer_mode(udid) and repaired is not False
        elif state.developer_mode:
            print(f"  ✓ {label}: Developer Mode on")
        if state.image_mounted is False:
            print(f"  ✗ {label}: no developer disk image mounted; taps, typing and app "
                  "control need one. `quern doctor --fix` mounts it: "
                  f"{phone_readiness.IMAGE_SOURCE}.")
            if fix:
                try:
                    await phone_readiness.mount_image(udid, state.os_version)
                    print(f"    ✓ mounted ({phone_readiness.IMAGE_SOURCE})")
                    repaired = repaired is not False
                except Exception as e:  # noqa: BLE001 -- the repair's outcome is said
                    print(f"    ✗ not mounted — {e}."
                          + (" On iOS 17 and later the phone's tunnel comes from quern's "
                             "server: start it, then run this again."
                             if phone_readiness._major(state.os_version) >= 17 else ""))
                    repaired = False
        elif state.image_mounted:
            print(f"  ✓ {label}: developer disk image mounted")
    return checked, repaired


async def _reveal_developer_mode(udid: str) -> bool:
    """Show the Developer Mode switch in the phone's Settings, which iOS
    hides until a developer tool asks."""
    from server.device.ios.phone_readiness import reveal_developer_mode

    try:
        await reveal_developer_mode(udid)
    except Exception as e:  # noqa: BLE001
        print(f"    ✗ could not show the Developer Mode switch — {e}")
        return False
    print("    ✓ the Developer Mode switch is now shown in Settings")
    return True


def _cmd_doctor(args: argparse.Namespace) -> None:
    """Diagnostics: device tools, venv, tool versions, service health. Read-only,
    except that it records the MCP client finding the Quern app shows.

    Only the device-tool section needs a running server. Everything else reads
    the filesystem or probes a separate daemon, so it used to be withheld for no
    reason: doctor exited at the first check it could not make and printed
    nothing else. That put its most useful output -- whether the venv matches
    pyproject.toml -- behind the very condition that most often sends someone
    looking for it, since a stale venv is a good way to stop the server coming
    up at all. A command named `doctor` should work when the patient is sick.

    Two different exit contracts, because `--fix` is an action and plain doctor
    is a report:

    * Without `--fix`, nonzero means a check could not be *made* -- an
      unreachable server, a probe that threw. A check that ran and found
      something wrong still exits 0: a stale venv is doctor working, not doctor
      failing, and the finding is in the output where it belongs.
    * With `--fix`, the status is the repair's. `quern doctor --fix && quern
      start` is the sequence this exists for, and it ran only when the server
      was already down -- so an exit code that folded in "device tools could
      not be checked" refused to continue after a repair that worked.
    """
    fix = getattr(args, "fix", False)

    tools, reason = _fetch_device_tools()
    print("Device tools:")
    if tools is None:
        print(f"  ? not checked — {reason}")
    elif not tools:
        print("  ? none reported — the server has no device controller")
    else:
        for name, ok in sorted(tools.items()):
            print(f"  {'✓' if ok else '✗'} {name}")

    _report_held_sessions()
    _report_iphone_control()
    phones_checked, phones_repaired = _report_phones(fix)
    _report_disk()
    _report_bind()
    repaired = _report_python_deps(fix)
    _report_external_tools(fix)
    node_complete = _report_node()
    registrations_complete = _report_mcp_registrations()
    menubar_checked, menubar_repaired = _report_menubar(fix)
    mirror_checked, mirror_repaired = _report_screen_mirror(fix)
    media_checked, media_repaired = _report_media_engine(fix)
    services_complete = _report_service_health(fix)

    if fix:
        # Only repairs. A *diagnostic* that could not be made must not veto a
        # repair that worked -- that is what this contract exists for, and
        # folding both halves of the menu-bar section into one bool broke it:
        # an unreadable Info.plist would have failed `doctor --fix && quern
        # start` after the venv repair succeeded.
        sys.exit(0 if repaired is not False and menubar_repaired is not False
                 and mirror_repaired is not False and media_repaired is not False
                 and phones_repaired is not False else 1)
    sys.exit(0 if tools is not None and services_complete and node_complete
             and registrations_complete and menubar_checked and mirror_checked
             and media_checked and phones_checked else 1)


def _report_menubar(fix: bool = False) -> tuple[bool, bool | None]:
    """The Quern app's own version, next to the server's (#201).

    Returns `(checked, repaired)`: whether the section could look, and -- when
    `--fix` repaired something -- whether that worked. They answer different
    questions and go to different exit codes.

    `--fix` repairs an app that is *damaged or stale*; it does not install one
    that was never there. Fetching a release, writing an app into
    ~/Applications and launching it is a first install, and `doctor` is run
    non-interactively and unattended. `describe()` already prints the command
    for that case.
    """
    import platform

    if platform.system() != "Darwin":
        return True, None
    from server.lifecycle import menubar

    print()
    print("Quern app:")
    try:
        state = menubar.state()
    except Exception as exc:  # noqa: BLE001 -- doctor reports, it does not crash
        print(f"  ? could not be checked ({exc})")
        return False, None
    for line in menubar.describe(state):
        print(f"  {line}")
    if fix and state.installed and state.needs_install:
        print("  --fix: reinstalling the Quern app")
        # The result reaches the exit code: `doctor --fix` printing "failed
        # verification" and exiting 0 is the shape this whole file argues
        # against.
        return True, menubar.cmd_install() == 0
    return True, None


def _report_screen_mirror(fix: bool = False) -> tuple[bool, bool | None]:
    """The menu bar's Screen Mirror app: which build it is, and whether it is
    the one these sources make.

    Returns `(checked, repaired)`, as `_report_menubar` does. An app that is
    out of date is reported, not failed: it still runs, and the server brings
    it up to date at its next start. `--fix` does that now.
    """
    import platform

    if platform.system() != "Darwin":
        return True, None
    from server import get_version
    from server.device.media import preview

    print()
    print("Screen mirror (Quern Preview):")
    bundle, binary = preview.bundle_paths()
    if not binary.exists():
        print("  \u2013 not built: `quern setup` builds it when the developer tools are present")
        return True, None
    try:
        stamp = preview.read_stamp(bundle)
        expected = preview.expected_digest()
        stale_windows = preview.stale_mirror_pids(binary)
    except Exception as exc:  # noqa: BLE001 -- doctor reports, it does not crash
        print(f"  ? could not be checked ({exc})")
        return False, None
    built = (f"{stamp.version or 'no version'} ({stamp.digest[:8]})" if stamp.digest
             else "a build from before versions were stamped")
    current = stamp.digest == expected
    if current and stamp.version == get_version():
        print(f"  \u2713 {built}, current")
    elif current and preview.is_sealed(bundle):
        print(f"  \u2713 {built}, current (a signed build keeps its own version)")
    elif current:
        print(f"  \u2713 {built}: the build is current; its version is "
              f"rewritten to {get_version()} at the next start")
    else:
        print(f"  \u2717 {built}: out of date, these sources build {expected[:8]}")
        print("      it is rebuilt when the server next starts, or run `quern doctor --fix`")
    if stale_windows is None:
        print("  ? could not look for windows running an older build (ps did not answer)")
    elif stale_windows:
        print(f"  \u2717 running an older build: pid {', '.join(map(str, stale_windows))} "
              "-- quit it and reopen Screen Mirror from the menu bar")
    if fix and (not current or stale_windows):
        print("  --fix: bringing the screen-mirror app up to date")
        try:
            refreshed = preview.refresh_preview_app()
        except (RuntimeError, OSError) as exc:
            print(f"  \u2717 could not: {exc}")
            return True, False
        if refreshed.left_running:
            print(f"  \u2717 built, but pid {', '.join(map(str, refreshed.left_running))} "
                  "would not quit")
            return True, False
        if refreshed.relaunched and not refreshed.reopened:
            print("  \u2713 up to date -- quit the old window but could not reopen it: "
                  "open Screen Mirror from the menu bar")
        else:
            print("  \u2713 up to date" + (" -- reopened" if refreshed.relaunched else ""))
        return True, True
    return stale_windows is not None, None


def _report_media_engine(fix: bool = False) -> tuple[bool, bool | None]:
    """quern-media, the simulator preview and video engine: whether the
    installed build is the one these sources make. Returns `(checked,
    repaired)`, as `_report_screen_mirror` does, and like it reports an out of
    date build rather than failing it: the server rebuilds it at its next
    start, and before any simulator stream.
    """
    import platform

    if platform.system() != "Darwin":
        return True, None
    from server.device.media import media_engine

    print()
    print("Simulator preview engine (quern-media):")
    if not media_engine.binary_path().exists():
        print("  \u2013 not built: `quern setup` builds it when the developer tools are present")
        return True, None
    try:
        expected = media_engine.expected_digest()
        installed = media_engine.installed_digest()
    except Exception as exc:  # noqa: BLE001 -- doctor reports, it does not crash
        print(f"  ? could not be checked ({exc})")
        return False, None
    if expected is None:
        print("  \u2013 its sources are not in this install")
        return True, None
    built = installed[:8] if installed else "a build with no stamp for it"
    if installed == expected:
        print(f"  \u2713 {built}, current")
        return True, None
    print(f"  \u2717 {built}: out of date, these sources build {expected[:8]}")
    from server.device.ios._xcode import xcode_available
    from server.device.media import preview

    if not xcode_available():
        print("      rebuilding it needs the developer tools: xcode-select --install")
    elif preview._owns_the_bin_dir():
        print("      it is rebuilt when the server next starts, or run `quern doctor --fix`")
    else:
        # The start-up check leaves a bin dir shared with another checkout alone.
        print("      run `quern doctor --fix` from the checkout this Mac's quern runs")
    if not fix:
        return True, None
    print("  --fix: rebuilding quern-media")
    try:
        media_engine.build_media_engine_sync()
        rebuilt = media_engine.installed_digest() == expected
    except (RuntimeError, OSError) as exc:
        print(f"  \u2717 could not: {exc}")
        return True, False
    if not rebuilt:
        # Without a toolchain the build keeps the old binary rather than fail.
        print("  \u2717 could not: it is still the old build (is there a Swift toolchain?)")
        return True, False
    print("  \u2713 up to date")
    return True, True


def _report_node() -> bool:
    """Which `node` each place will run, and what to do where it will fail.

    Returns whether the probe completed. One row per place because the fixes
    differ: fnm in `.zshenv` repairs the non-interactive row and does nothing
    for GUI apps (#214). Read-only, like the rest of doctor.
    """
    from server.lifecycle import node_env

    print()
    print(f"Node.js (the MCP wrapper needs {node_env.MIN_NODE_TEXT}+):")
    try:
        sites = node_env.probe()
    except Exception as exc:  # noqa: BLE001 -- doctor reports, it does not crash
        print(f"  ? could not be checked ({exc})")
        return False
    marks = {node_env.OK: "\u2713", node_env.UNKNOWN: "?", node_env.SKIPPED: "\u2013"}
    for site in sites:
        found = f"{site.version or 'no version'}  {site.path}" if site.path else site.status
        mark = marks.get(site.status, "\u2717")
        print(f"  {mark} {site.place} — {found}")
        print(f"      used by: {site.used_by}")
        if not site.ok:
            label = "note" if site.status == node_env.SKIPPED else "fix"
            print(f"      {label}: {node_env.fix_for(site, sites)}")
        elif gap := node_env.security_gap(site.version):
            # Works, so the mark stays a tick; the fix still has to be seen.
            print(f"      security: {gap}. Run: "
                  f"{node_env.security_fix(site.path, site.version)}")
    # A place whose probe failed was not checked, and doctor's exit code says
    # when a check could not be made. An unsupported shell is not that: it is
    # a permanent fact about the machine, and failing on it would fail every
    # doctor run there.
    return not any(site.status == node_env.UNKNOWN for site in sites)


def _report_mcp_registrations() -> bool:
    """Which node each registered MCP client will run the wrapper with.

    Returns whether every config could be read and every node asked. The
    assessment is `mcp_clients.assess`, the same one the menu bar is shown, and
    it is written to `~/.quern/mcp-clients.json` so the two cannot disagree --
    the one thing doctor writes, and only its own finding.
    """
    from server.lifecycle import mcp_clients, node_env, setup

    print()
    print("MCP client registrations:")
    try:
        registrations = setup.mcp_registrations()
    except Exception as exc:  # noqa: BLE001 -- doctor reports, it does not crash
        print(f"  ? could not be read ({exc})")
        return False
    if not registrations:
        from server.config import quern_cmd

        print(f"  \u2013 none (`{quern_cmd()} mcp-install` registers one)")
        return True
    complete = True
    assessments = mcp_clients.assess(registrations)
    # The menu bar shows the same answer, and would otherwise keep showing
    # what the server found at its last start: a registration fixed by hand
    # since then -- the fix this very section gives a project entry -- stayed
    # on the menu while doctor said it was fine.
    try:
        mcp_clients.write(mcp_clients.state(assessments, previous=mcp_clients.read()))
    except Exception as exc:  # noqa: BLE001 -- doctor reports, it does not crash
        # Said rather than swallowed: the app is now showing an older answer.
        print(f"  ? could not record this for the Quern app ({exc})")
    for a in assessments:
        reg = a.registration
        if a.status == mcp_clients.UNREADABLE:
            complete = False
            print(f"  ? {reg.label} — {reg.config} could not be read ({reg.error})")
            continue
        if a.status == mcp_clients.UNKNOWN:
            # Could not ask is not a finding; doctor's exit says so.
            complete = False
            print(f"  ? {reg.label} — {reg.node} did not answer within "
                  f"{node_env.PROBE_TIMEOUT:.0f}s")
            continue
        if a.status == mcp_clients.OK:
            print(f"  \u2713 {reg.label} — {a.version}  {reg.node}")
            continue
        if a.status == mcp_clients.WRAPPER:
            print(f"  ! {reg.label} — `{reg.node}`, a wrapper that chooses its own node, "
                  f"which quern does not check")
            continue
        if a.status == mcp_clients.PLAIN:
            # Not a failure: each client resolves it its own way, and may find
            # a good one. The risk is that it finds an old one.
            print(f"  ! {reg.label} — `{reg.node}`, which each client resolves its own "
                  f"way and may find an older node")
        elif a.status == mcp_clients.LAUNCHER_GONE:
            print(f"  \u2717 {reg.label} — starts Quern from {reg.launcher}, which no "
                  f"longer exists")
        elif a.status == mcp_clients.NO_COMMAND:
            print(f"  \u2717 {reg.label} — no command in {reg.config}")
        elif a.status == mcp_clients.TILDE:
            print(f"  \u2717 {reg.label} — {reg.node} (a `~` path, which clients do not expand)")
        elif a.status == mcp_clients.GONE:
            print(f"  \u2717 {reg.label} — {reg.node} no longer exists")
        elif a.status == mcp_clients.TOO_OLD:
            print(f"  \u2717 {reg.label} — {reg.node} is {a.version}, below Node "
                  f"{node_env.MIN_NODE_TEXT}")
        else:
            print(f"  \u2717 {reg.label} — {reg.node} did not report a Node version "
                  f"when run the way a GUI client runs it")
        print(f"      fix: {a.fix}")
    return complete


_HEALTH_MARKERS = {"healthy": "\u2713", "unsupported": "\u2013"}


def _report_service_health(fix: bool = False) -> bool:
    """Whether tunneld and local capture are actually working, not just present.

    Returns whether both probes completed. A probe that threw is doctor failing
    to look, not a clean result, and it reaches the exit code for the same
    reason an unreachable device-tool section does.

    Both fail in the same shape: the thing quern checks stays green while the
    thing that matters stops working. `check_tools()` reports tunneld from an
    HTTP probe that cannot separate "wedged" from "never started", and nothing
    looked at the mitmproxy system extension at all -- so local capture reports
    itself enabled while macOS runs an extension the installed wheel replaced.

    tunneld is reported and never repaired here, deliberately. Recovery is
    `bootout` + `bootstrap` and belongs to #73, which has a live wedged instance
    being preserved for testing; a `--fix` that silently restarted it would
    destroy the only real reproduction anyone has.
    """
    import asyncio

    print()
    print("Service health:")
    complete = True

    try:
        from server.device.ios.tunneld import tunneld_health

        health = asyncio.run(tunneld_health())
    except Exception as exc:
        print(f"  ? tunneld — could not be checked ({exc})")
        complete = False
    else:
        marker = _HEALTH_MARKERS.get(health.status, "\u2717")
        print(f"  {marker} tunneld — {health.detail}")
        if health.remedy:
            print(f"      {health.remedy}")
        if health.status == "wedged":
            print("      not repaired automatically: see issue #73")

    try:
        from server.proxy.extension import extension_health

        ext = extension_health()
    except Exception as exc:
        print(f"  ? local capture extension — could not be checked ({exc})")
        return False

    marker = _HEALTH_MARKERS.get(ext.status, "\u2717")
    print(f"  {marker} local capture extension — {ext.detail}")

    if not ext.fixable:
        if ext.remedy:
            print(f"      {ext.remedy}")
        return complete

    if not fix:
        print(f"      {ext.remedy}")
        return complete

    from server.proxy.extension import reinstall

    ok, message = reinstall()
    # "handed off to macOS", not "fixed": approval is a human step, so claiming
    # success here would be reporting a repair that has not happened yet.
    outcome = "\u2192" if ok else "\u2717"
    print(f"      {outcome} {message}")
    return complete


def _report_external_tools(fix: bool = False) -> None:
    """Every install site quern uses, what manages it, and what it is behind.

    Read-only, like the rest of doctor: this reports the upgrade commands and
    never runs them -- including under `--fix`.

    That is a deliberate boundary rather than an omission. `--fix` is scoped to
    "exactly what server startup runs" (see `_report_python_deps`), which is the
    venv and nothing else; a pipx or brew upgrade changes state for every other
    consumer on the machine, which is further out of scope than `quern setup` --
    already ruled out for `--fix` on the same grounds. Having two commands that
    both upgrade external tools would also be two things to keep in agreement.

    What `--fix` must not do is stay silent about it. Printing "--fix: nothing to
    do" for the venv directly above a tool marked as behind reads as "and nothing
    to do about that either", so when `--fix` is asked for and cannot help, it
    says so and names the command that can.

    The full list rather than only the stale ones, because the question doctor
    gets asked is "why does this machine behave differently from that one", and
    two machines comparing only their problems will agree they have none while
    running three-major-apart copies of the same tool.
    """
    import asyncio

    from server.tooling.tool_updates import format_report, plan_updates
    from server.tooling.tool_versions import collect_sites

    print()
    try:
        async def gather():
            return await plan_updates(await collect_sites())

        updates = asyncio.run(gather())
    except Exception as exc:
        # Diagnostics must not be the thing that breaks. A machine where this
        # raises is exactly one someone is running doctor on.
        print(f"External tools: could not be checked ({exc})")
        return

    print(format_report(updates))

    from server.tooling.tool_updates import actionable

    if fix and actionable(updates):
        print()
        print("  --fix does not upgrade external tools: these commands change")
        print("  state for every consumer on this machine, not just quern.")
        print("  Run them yourself, or: quern update --tools")


def _report_python_deps(fix: bool) -> bool | None:
    """Report whether the venv matches pyproject.toml, and optionally repair it.

    Returns the repair outcome: True repaired, False repair failed, None no
    repair attempted. `doctor --fix` reports that rather than the diagnostics,
    because it is an action and the caller wants to know whether it worked.

    Read-only by default — `doctor` is documented as read-only diagnostics, and
    a tool you reach for when things are broken should not change state while
    you are looking at it.

    `--fix` runs exactly what server startup runs, nothing more. It is
    deliberately not `quern setup`: setup prompts in twenty places, can use
    sudo, and can delete and recreate the venv. Repairing a stale dependency
    should not be able to end in any of those.
    """
    from server.__main__ import _ensure_python_deps, python_deps_state

    state = python_deps_state()
    print()
    print("Python dependencies:")

    if not state["applicable"]:
        print(f"  - not applicable ({state['reason']})")
        return None

    if state["in_sync"]:
        print("  ✓ in sync with pyproject.toml")
        if fix:
            print("    --fix: nothing to do")
        return None

    print(f"  ✗ out of sync — {state['reason']}")
    if not fix:
        print("    Repair with: quern doctor --fix")
        print("    (starting the server also reconciles this automatically)")
        return None

    if _ensure_python_deps(quiet=False, force=True):
        print("  ✓ repaired")
        return True

    print("  ✗ repair failed — see the error above")
    # Returned, not exited. Exiting here skipped the external-tool and
    # service-health sections, so the one run where the most has gone wrong
    # printed the least -- and a failed venv repair is a good reason to want
    # to know what else is stale.
    return False


def _local_capture_cert_gate(processes: list[str], skip_cert_check: bool) -> None:
    """The capture gate, for the one caller that reaches it without a request.

    `enable-local-capture` writes config.json and the lifespan starts routing
    from it, so this command is a routing boundary in the same sense the two
    HTTP endpoints are -- and until now the only one of the three with no gate.
    It is not a human-only path: an agent has a shell, and the agent guide names
    this command.

    Runs the preflight in-process rather than through the API, so the CLI does
    not need an authenticated HTTP client it has nowhere else. A
    `DeviceController` costs almost nothing to build -- it reads the
    active-device sidecar and nothing else -- and the check itself is about
    0.9s, near enough all of it `list_devices()` enumerating simulators. That
    is paid on every run of this command, booted simulators or not.

    It no longer refuses (#354). A simulator that does not trust the CA has its
    TLS passed through rather than broken, so enabling capture is safe; this
    says which simulators that applies to and how to change it, and exits 0
    because capture is enabled and working. It still installs the CA when
    `auto_install_cert` says to.
    """
    if not processes or skip_cert_check:
        return

    import asyncio

    from server.config import get_auto_install_cert
    from server.device.controller import DeviceController
    from server.proxy import cert_manager
    from server.proxy.cert_preflight import simulators_without_cert

    # No CA yet means no trust to check and nothing anyone could install. It is
    # generated on the first proxy start (see lifecycle/setup.py), so on a fresh
    # machine this command legitimately runs before it exists -- and refusing
    # there would offer three resolutions of which two are impossible and the
    # third reads as a workaround. `device.py` guards the same way.
    if not cert_manager.get_cert_path().exists():
        return

    async def _check():
        controller = DeviceController()
        missing = await simulators_without_cert(controller)
        if not missing:
            return None, []
        if get_auto_install_cert():
            from server.proxy.cert_manager import install_cert

            failed = []
            for dev in missing:
                try:
                    await install_cert(controller, dev["udid"], device_name=dev["name"])
                    print(f"  Installed the CA on {dev['name']} ({dev['udid'][:8]})")
                except Exception as e:
                    # Not swallowed into the check's own error handler below.
                    # A failed install is not "could not check" -- the answer is
                    # known, and the person has to be told that simulator will
                    # be passed through rather than decrypted.
                    failed.append((dev, e))
            return None, failed
        return missing, []

    try:
        missing, failed = asyncio.run(_check())
    except Exception as e:
        # Fails open, like the preflight itself. Blocking capture over a bug in
        # the check would be worse than the state it prevents.
        print(f"Could not check certificate trust ({e}); continuing.")
        return

    if failed:
        print("auto_install_cert is set, but installing the CA failed:")
        for dev, err in failed:
            print(f"  {dev['name']} ({dev['udid'][:8]}): {err}")
        missing = [dev for dev, _ in failed]

    if not missing:
        return

    names = ", ".join(f"{d['name']} ({d['udid'][:8]})" for d in missing)
    print(f"{len(missing)} booted simulator(s) do not trust the mitmproxy CA: {names}")
    print("Their TLS will be passed through, not decrypted: their apps keep")
    print("working, but quern will not see their HTTPS requests. To see them:")
    print("  - install the CA on those simulators (new connections are decrypted")
    print("    without a restart)")
    if not failed:
        print("  - quern set-auto-install-cert on   (Quern installs it from now on)")


def _cmd_enable_local_capture(
    process_names: list[str], skip_cert_check: bool = False,
    whole_mac: bool = False,
) -> None:
    """Enable local capture mode for specific processes."""
    if skip_cert_check:
        from server.proxy.cert_preflight import SKIP_CERT_CHECK_DEPRECATION
        print(f"Warning: {SKIP_CERT_CHECK_DEPRECATION}", file=sys.stderr)
    from server.config import leading_exclusion, whole_mac_refusal

    # First, before anything is widened, gated or written -- the same refusal
    # the HTTP endpoint makes. Both write the list the lifespan routes from.
    leading = leading_exclusion(process_names)
    if leading and not whole_mac:
        print(whole_mac_refusal(leading, "--whole-mac"), file=sys.stderr)
        sys.exit(1)
    # Same widening as the HTTP endpoint. This command writes config.json and
    # the lifespan routes from it, so a narrow list here has exactly the same
    # effect as a narrow list there -- and `quern enable-local-capture MyApp`
    # is the most natural way to make the mistake.
    if process_names:
        processes, added = with_capture_minimum(process_names)
        if added:
            print(f"  Also capturing {', '.join(added)}.")
            print("  A webview's requests leave through WebKit, and an OAuth")
            print("  hand-off leaves through Safari; naming only the app")
            print("  captures neither.")
    else:
        from server.config import CAPTURE_MINIMUM

        processes = list(CAPTURE_MINIMUM)

    current = get_local_capture_processes()
    if current == processes:
        # Before the gate on purpose. This command changes nothing, so there is
        # no new routing to refuse -- and refusing here would contradict a
        # config.json that already says capture is on, while the server carries
        # on capturing. With auto_install_cert set it would also install a root
        # CA on behalf of a no-op.
        print(f"Local capture is already enabled for: {', '.join(processes)}")
        return

    # Before the write. Refusing after config.json has changed would leave the
    # refusal and the persisted state disagreeing.
    _local_capture_cert_gate(processes, skip_cert_check)

    removed = [p for p in current if p not in processes]
    if removed:
        print(f"  Removing from capture: {', '.join(removed)}")
        print("  (this sets the list rather than adding to it)")

    print("Enabling local capture mode.")
    print("This uses a macOS System Extension (mitmproxy-macos) to transparently")
    print("capture HTTP traffic from iOS Simulator processes without configuring")
    print("a system proxy.")
    print()
    print("On first use, macOS will prompt you to allow the Mitmproxy Redirector")
    print("system extension in System Settings > Privacy & Security.")

    set_local_capture_processes(processes)
    print()
    print(f"Local capture enabled for: {', '.join(processes)}")

    # Restart server if running
    state = read_state()
    if state and is_server_healthy(state.get("server_port", DEFAULT_SERVER_PORT)):
        print("Restarting server to apply changes...")
        pid = state.get("pid")
        if pid:
            os.kill(pid, signal.SIGTERM)
            for _ in range(50):
                time.sleep(0.1)
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    break
            print("Server stopped. Start it again with: quern start")


def _cmd_disable_local_capture() -> None:
    """Disable local capture mode."""
    if not get_local_capture_processes():
        print("Local capture is already disabled.")
        return

    set_local_capture_processes([])
    print("Local capture disabled in ~/.quern/config.json")

    # Restart server if running
    state = read_state()
    if state and is_server_healthy(state.get("server_port", DEFAULT_SERVER_PORT)):
        print("Restarting server to apply changes...")
        pid = state.get("pid")
        if pid:
            os.kill(pid, signal.SIGTERM)
            for _ in range(50):
                time.sleep(0.1)
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    break
            print("Server stopped. Start it again with: quern start")


def cli() -> None:
    """CLI entry point."""
    # `record` parses its own flags (server/recording/cli.py), so it is handed
    # off before this parser runs -- here as in server.__main__, which does the
    # same, so `python -m server.main record ...` behaves alike (review).
    if len(sys.argv) >= 2 and sys.argv[1] == "record":
        from server.recording.cli import main as record_main

        sys.exit(record_main(sys.argv[2:]))
    parser = argparse.ArgumentParser(
        # Without this the usage line reads "__main__.py", because the `quern`
        # wrapper execs `python3 -m server` and argparse takes argv[0].
        prog="quern",
        description="Quern — capture device logs for AI agents",
        epilog=(
            "Other commands:\n"
            "  help                          Show this message\n"
            "  version, --version, -V        Print the installed version\n"
            "  update [--tools]              Update to the latest release on your channel\n"
            "  set-channel [name]            Show or set the update channel (stable / beta)\n"
            "  record start|stop|list        Record a device's actions, flows and logs to disk\n"
            "  set-auto-install-cert [on|off]\n"
            "                                Show or set automatic capture-certificate install\n"
            "  set-update-check [on|off]     Show or set the automatic update check\n"
            "  set-usage-counts [on|off]     Show or set whether update checks are counted\n"
            "  set-device-reader [no-wda|wda]\n"
            "                                Show or set how a physical iPhone is driven\n"
            "  install-precommit-hook        Install the pre-commit checklist hook\n"
            "  menubar [status|open|install] Show, start, or install the Quern app (menu bar)\n"
            "  tunneld <cmd>                 Manage the tunneld LaunchDaemon\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.set_defaults(command=None)

    subparsers = parser.add_subparsers(dest="command")

    # start
    start_parser = subparsers.add_parser("start", help="Start the server")
    start_parser.add_argument(
        "--foreground", "-f", action="store_true", default=False,
        help="Run in foreground (don't daemonize)",
    )
    _add_server_flags(start_parser)

    # stop
    subparsers.add_parser("stop", help="Stop the running server")

    # restart
    restart_parser = subparsers.add_parser("restart", help="Restart the server")
    restart_parser.add_argument(
        "--foreground", "-f", action="store_true", default=False,
        help="Run in foreground (don't daemonize)",
    )
    _add_server_flags(restart_parser)

    # status
    subparsers.add_parser("status", help="Show server status")

    # doctor
    doctor_parser = subparsers.add_parser(
        "doctor",
        help="Diagnose device tools, the venv, tool versions, the apps and services "
             "(--fix repairs what it can)",
    )
    doctor_parser.add_argument(
        "--fix",
        action="store_true",
        help=("Also repair what it can: reconcile stale Python dependencies, bring the "
              "Quern app, Screen Mirror and quern-media up to date, and mount a phone's "
              "developer disk image. Never upgrades external tools "
              "(quern update --tools does)"),
    )

    # setup
    # Declared so `quern help` lists it and test_readme_sync sees it. Normally
    # unreachable -- server/__main__.py handles it before the venv re-exec,
    # which is the point of the command -- but reachable via `python -m
    # server.main`, and a declared command that silently does nothing is worse
    # than one that is not declared. It is dispatched below.
    capture_parser = subparsers.add_parser(
        "capture-env",
        help="Write an environment report to attach to a bug report",
    )
    capture_parser.add_argument(
        "output", nargs="?",
        help="File to write (default: print to stdout)",
    )
    subparsers.add_parser(
        "check-updates",
        help="Check for a new release now, ignoring the once-a-day rate limit",
    )
    # Dispatched early in `server.__main__`, like setup. Declared here so
    # `quern --help` lists them and the two entry points agree about what
    # exists.
    session_parser = subparsers.add_parser(
        "session", help="Hold a session and reserve devices for a command (#254)")
    session_sub = session_parser.add_subparsers(dest="session_command")
    session_run = session_sub.add_parser("run")
    session_run.add_argument("--name")
    session_run.add_argument("--reserve", type=int)
    session_run.add_argument("--udid", action="append")
    session_run.add_argument("--group")
    session_run.add_argument("--device-type")
    session_run.add_argument("--os-version")
    session_run.add_argument("--device-name")
    session_run.add_argument("--no-boot", action="store_true")
    session_run.add_argument("--on-release")
    session_sub.add_parser("list")
    session_release = session_sub.add_parser("release")
    session_release.add_argument("session_id")

    clients_parser = subparsers.add_parser(
        "clients", help="Issue, list and revoke client keys for other callers (#254)")
    clients_sub = clients_parser.add_subparsers(dest="clients_command")
    clients_sub.add_parser("add").add_argument("label")
    clients_sub.add_parser("list")
    clients_sub.add_parser("revoke").add_argument("label")

    # Reaching quern from another machine (#254, phase 3).
    subparsers.add_parser(
        "pair", help="Make a one-time code for another machine to pair with").add_argument(
        "label")
    connect_parser = subparsers.add_parser(
        "connect", help="Pair with a remote quern and remember it")
    connect_parser.add_argument("url")
    connect_parser.add_argument("--code")
    connect_parser.add_argument("--key")
    connect_parser.add_argument("--fingerprint")
    connect_parser.add_argument("--name")
    remote_parser = subparsers.add_parser(
        "remote", help="The remote listener here, or the remote querns paired with")
    remote_sub = remote_parser.add_subparsers(dest="remote_command")
    remote_sub.add_parser("status")
    remote_sub.add_parser("rotate-cert")
    remote_sub.add_parser("list")
    remote_sub.add_parser("forget").add_argument("name")

    # Listed for `quern --help` only. `record` is handed to
    # server/recording/cli.py before this parser runs -- by server.__main__,
    # and at the top of cli() -- and that module parses its own flags. A copy
    # of them here was never used, and drifted: it lacked --viewer and
    # --no-redact (#752).
    subparsers.add_parser(
        "record", help="Record a device's actions, flows and logs to disk")
    subparsers.add_parser(
        "url", help="Print the running server's base URL")
    subparsers.add_parser(
        "env", help="Print shell exports for the running server")

    setup_parser = subparsers.add_parser(
        "setup", help="Check environment and install dependencies")
    # `server.__main__` dispatches setup before this parser is reached, and
    # parses the same flag itself. Declared here too so the two entry points
    # do not disagree about what `quern setup` accepts.
    setup_parser.add_argument(
        "-y", "--yes", action="store_true", dest="assume_yes",
        help="Answer prompts with their default (unattended)")

    # uninstall
    subparsers.add_parser("uninstall", help="Remove Quern and its dependencies")

    # regenerate-key (preserved)
    subparsers.add_parser("regenerate-key", help="Generate a new API key")

    # enable-local-capture / disable-local-capture
    enable_lc = subparsers.add_parser(
        "enable-local-capture",
        help="Enable local traffic capture via macOS System Extension",
    )
    enable_lc.add_argument(
        "processes", nargs="*", default=[],
        help=(
            "Process names to capture. MobileSafari and "
            "com.apple.WebKit.Networking are always kept, because a webview's "
            "requests leave through WebKit and an OAuth hand-off goes through "
            "Safari."
        ),
    )
    enable_lc.add_argument(
        "--skip-cert-check",
        action="store_true",
        help=(
            "Deprecated (#414) and to be removed: install the CA "
            "(install_proxy_cert) or set auto_install_cert instead. Skips the "
            "CA check and the install auto_install_cert would do."
        ),
    )
    enable_lc.add_argument(
        "--whole-mac",
        action="store_true",
        help=(
            "Allow a list that starts with an exclusion (!name or !pid), which "
            "captures every process on the Mac except those excluded."
        ),
    )
    subparsers.add_parser("disable-local-capture", help="Disable local traffic capture")

    # mcp-install / grant-full-perms (handled in __main__.py, listed here for help)
    subparsers.add_parser(
        "mcp-install", help="Install Quern MCP server into AI coding tools",
    )
    subparsers.add_parser(
        "grant-full-perms",
        help="Allow all quern MCP tools in Claude Code without prompting",
    )

    args, remaining = parser.parse_known_args()

    # Backward compat: no subcommand → start --foreground
    if args.command is None:
        # Re-parse with start defaults + foreground=True
        # Server flags (--no-proxy, etc.) live on start_parser, not the
        # top-level parser, so use remaining args from parse_known_args.
        start_parser.parse_args(remaining, namespace=args)
        args.command = "start"
        args.foreground = True
    elif remaining:
        # A subcommand matched, so whatever is left is a typo. Dropping it
        # silently meant `quern setup --yse` ran a full setup with the flag
        # discarded, which is worse than refusing: the caller believes they
        # opted in. `parse_known_args` is needed only for the no-subcommand
        # case above, where server flags live on `start_parser`.
        parser.error("unrecognised arguments: " + " ".join(remaining))

    # Fill port defaults. A restart first adopts whatever the running server
    # is on, since by the time defaults are filled in, "not given" and "the default"
    # are the same value.
    if hasattr(args, "port"):
        if args.command == "restart":
            _keep_running_ports(args)
        _resolve_args(args)

    # Dispatch
    if args.command == "start":
        _cmd_start(args)
    elif args.command == "stop":
        _cmd_stop(args)
    elif args.command == "restart":
        _cmd_restart(args)
    elif args.command == "status":
        _cmd_status(args)
    elif args.command == "doctor":
        _cmd_doctor(args)
    elif args.command == "regenerate-key":
        key = ServerConfig.regenerate_api_key()
        print(f"New API key: {key}")
    elif args.command == "enable-local-capture":
        _cmd_enable_local_capture(
            args.processes, args.skip_cert_check, whole_mac=args.whole_mac,
        )
    elif args.command == "disable-local-capture":
        _cmd_disable_local_capture()
    elif args.command == "capture-env":
        from server.lifecycle.capture_env import run
        sys.exit(run(getattr(args, "output", None)))
    elif args.command == "check-updates":
        sys.exit(_cmd_check_updates())
    elif args.command == "session":
        from server.session_cli import main as session_main

        sys.exit(session_main(sys.argv[sys.argv.index("session") + 1:]))
    elif args.command in ("pair", "connect", "remote"):
        from server.remote_cli import main as remote_main

        sys.exit(remote_main(args.command, sys.argv[sys.argv.index(args.command) + 1:]))
    elif args.command == "clients":
        from server.clients_cli import main as clients_main

        sys.exit(clients_main(sys.argv[sys.argv.index("clients") + 1:]))
    elif args.command == "url":
        from server.__main__ import _cmd_url
        sys.exit(_cmd_url())
    elif args.command == "env":
        from server.__main__ import _cmd_env
        sys.exit(_cmd_env())
    elif args.command == "setup":
        from server.lifecycle.setup import run_setup
        sys.exit(run_setup(assume_yes=getattr(args, "assume_yes", False)))
    elif args.command == "uninstall":
        from server.lifecycle.setup import run_uninstall
        sys.exit(run_uninstall())


if __name__ == "__main__":
    cli()
