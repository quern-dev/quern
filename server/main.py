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

import asyncio
import contextlib
import logging
import math
import re
import time
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Iterable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Protocol, TypeVar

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
    host_id,
)
from server.device.controller import DeviceController
from server.lifecycle.state import (
    remove_state,
)
from server.lifecycle.watchdog import proxy_watchdog
from server.models import LogEntry, LogLevel, LogQueryParams, LogSource, env_name_shown
from server.processing.deduplicator import Deduplicator
from server.processing.ingestion_filter import IngestionFilter
from server.proxy.capture_session import CaptureSessionManager
from server.proxy.flow_store import FlowStore
from server.sources import BaseSourceAdapter
from server.sources.build import BuildAdapter
from server.sources.crash import CrashAdapter
from server.sources.oslog import OslogAdapter
from server.sources.proxy import ProxyAdapter
from server.sources.server_log import ServerLogAdapter
from server.sources.syslog import SyslogAdapter
from server.storage.arrival import ArrivalClock
from server.storage.ring_buffer import RingBuffer

logger = logging.getLogger(__name__)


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


if __name__ == "__main__":
    # Imported here, not at the top: `cli` prints, and this module is the app
    # a request runs in (test_no_server_path_prints).
    from server.cli.commands import cli

    cli()
