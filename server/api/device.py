"""API routes for device management and screenshots."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import Response
from starlette.responses import StreamingResponse

from server import visibility
from server.api.actions import action, logged_action
from server.device import performance, platform, thread_stacks
from server.device.ios.phone_readiness import noted
from server.device.media import media_engine
from server.device.media.preview import simulator_entries
from server.device.pool import DevicePool
from server.logging_ext import current_action
from server.models import (
    BootDeviceRequest,
    DeviceError,
    DeviceOperationUnsupportedError,
    DeviceType,
    EraseIncompleteError,
    GrantPermissionRequest,
    InstallAppRequest,
    InvalidDeviceRequestError,
    LaunchAppRequest,
    OpenUrlRequest,
    PreviewStartRequest,
    PreviewStopRequest,
    RebootRequiredError,
    SetDeviceConditionRequest,
    SetDisplayDensityRequest,
    SetFontScaleRequest,
    SetHardwareKeyboardRequest,
    SetLocaleRequest,
    SetLocationRequest,
    SetSimulatorAppearanceRequest,
    SetSimulatorSettingRequest,
    ShutdownDeviceRequest,
    SimBridgeSaturatedError,
    StartDeviceLogRequest,
    StartSimLogRequest,
    StopDeviceLogRequest,
    StopSimLogRequest,
    TerminateAppRequest,
    ToolSitesResponse,
    UninstallAppRequest,
    WdaElementNotFoundError,
    WdaElementNotInteractableError,
    WdaInvalidSessionError,
    WdaKeyboardNotPresentError,
)
from server.recording import steps

#: How stale the tool block in a device listing may be.
#:
#: `/device/list` reports availability alongside the devices; it is not a health
#: endpoint, and an agent driving `list_devices` calls it constantly. Measuring
#: seven tools per request costs six subprocesses. `/tools` and startup still
#: measure fresh.
TOOLS_IN_LIST_MAX_AGE = 5.0


if TYPE_CHECKING:
    from server.device.controller import DeviceController
    from server.knowledge.landmarks import LandmarkRegistry

router = APIRouter(prefix="/api/v1/device", tags=["device"])
logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


#: The longest an action's screen context may take. The action has already
#: happened: a read that runs on -- 107 s after a launch, on a busy map --
#: only delays saying so (#769).
SCREEN_CONTEXT_S = 25.0


async def _capture_screen_context(controller: DeviceController, udid: str,
                                  registry: LandmarkRegistry | None = None) -> dict:
    """`_screen_context`, bounded by SCREEN_CONTEXT_S. A context that could
    not be read says why in `error` -- the caller asked for it, and an empty
    one read as a screen with nothing on it -- and never fails the action."""
    try:
        return await asyncio.wait_for(_screen_context(controller, udid, registry),
                                      SCREEN_CONTEXT_S)
    except TimeoutError:
        return {"error": f"the screen could not be read within {SCREEN_CONTEXT_S:g}s; "
                         "the action itself was done"}
    except Exception as e:  # noqa: BLE001 -- the action stands; the read is extra
        return {"error": f"the screen could not be read: {e}; the action itself was done"}


async def _screen_context(controller: DeviceController, udid: str,
                          registry: LandmarkRegistry | None = None) -> dict:
    """Best-effort screen context capture for action responses.

    When landmarks are loaded, this also says which screen the action landed
    on. That answer used to require a second call -- act, then ask
    `get_screen_summary?identify=true` where you ended up -- so an agent had to
    remember to ask, and paid a second full screen read to find out.

    It is free here. The elements are already in hand, and `max_elements` only
    truncates the *summary*: the list identification runs against is the whole
    tree. With no landmarks loaded nothing is added and nothing is read.
    """
    # A whole-screen read, so on a phone the tree push serves it reads the
    # push and starts no WDA (#664).
    summary, elements, _ = await controller.get_screen_summary(
        max_elements=10, udid=udid, whole_screen=True,
    )
    context = {
        "screen_title": summary.get("screen_title", ""),
        "summary": summary.get("summary", ""),
        "element_count": summary.get("element_count", 0),
        "interactive_elements": summary.get("interactive_elements", []),
    }
    # Carried, not dropped. "Tapped, and the screen now has 0 elements" is
    # the most common way a caller meets a timed-out read, and this
    # whitelist computed the explanation one frame up and discarded it
    # (#170). An element count the caller cannot interpret is the whole
    # defect, so the field that interprets it travels with the count.
    if summary.get("source_timed_out"):
        context["source_timed_out"] = True
        context["degraded"] = summary.get("degraded", "")
    # Second field this whitelist has dropped: #170 had to reopen it for
    # `source_timed_out`, and it silently omitted `backend` the same way.
    # A four-key literal in front of a growing dict loses whatever is
    # added next, so it copies what it is given.
    if summary.get("backend"):
        context["backend"] = summary["backend"]
    # And a third: the read's own warning -- above all a crash it caused
    # (#669), after which this context is the screen the crash left.
    if summary.get("warning"):
        context["warning"] = summary["warning"]
    context.update(await _identify_for_context(controller, udid, registry, elements))
    return context


async def _identify_for_context(controller, udid: str, registry, elements) -> dict:
    """Thin adapter onto `LandmarkRegistry.identify_for_context`.

    The rule -- and the reason for it -- lives on the registry, because the
    miss paths in `controller_ui` need the same answer and a rule spelled
    twice is a pair that drifts. This supplies the page-listing fetch, which
    is the one part that needs a device.
    """
    if registry is None:
        return {}
    try:
        return await registry.identify_for_context(
            elements, lambda: controller.web_page_urls(udid),
        )
    except Exception:
        # The registry guards its own internals, but *this* call can still
        # fail -- anything that is not a registry, or a future where the
        # method changes shape. Nothing may escape: the caller treats any
        # exception as "no screen context at all", so an escape here costs the
        # title, summary and elements as well as the identification.
        logger.debug("screen identification failed", exc_info=True)
        return {}


async def _capture_action_screenshot(controller, udid: str, label: str) -> str | None:
    """Best-effort screenshot capture for action before/after pairs."""
    from server import screenshots

    return await screenshots.capture(controller, udid, label)


def _logging_lock(request: Request, udid: str) -> asyncio.Lock:
    """The lock that serialises starting and stopping capture on one device.

    Stops need it as much as starts. `adapter.stop()` marks the adapter not
    running before it has finished, so a start arriving in that gap passed
    the "already running" check and registered a new capture -- which the
    stop, resuming, then deleted from the registry, leaving it running with
    no way to stop it (CodeRabbit on #319).
    """
    locks = getattr(request.app.state, "logging_start_locks", None)
    if locks is None:
        locks = request.app.state.logging_start_locks = {}
    return locks.setdefault(udid, asyncio.Lock())


def _get_controller(request: Request):
    """Get the DeviceController from app state."""
    controller = request.app.state.device_controller
    if controller is None:
        raise HTTPException(status_code=503, detail="Device controller not initialized")
    return controller


def _handle_device_error(e: DeviceError) -> HTTPException:
    """Map a DeviceError to an appropriate HTTPException."""
    msg = str(e)
    # Type-based routing for WDA errors (more reliable than string matching)
    from server.device.ios.coredevice_ax import ScreenTooBusy

    if isinstance(e, ScreenTooBusy):
        # Not a fault: the screen cannot be read as it is, and the message
        # says how to make it smaller and read again (#769).
        return HTTPException(status_code=503, detail=msg)
    if isinstance(e, SimBridgeSaturatedError):
        # 503, not 500: the device is healthy and the request was valid, there is
        # just more queued than is worth serving. Retrying immediately makes it
        # worse, which is why the message says so.
        return HTTPException(status_code=503, detail=msg)
    if isinstance(e, WdaElementNotFoundError):
        return HTTPException(status_code=404, detail=msg)
    from server.models import WdaRunnerBusyError

    if isinstance(e, WdaRunnerBusyError):
        # Transient: a runner still working on something slow (#769).
        return HTTPException(status_code=503, detail=msg)
    if isinstance(e, WdaInvalidSessionError):
        return HTTPException(status_code=503, detail=msg)
    if isinstance(e, (WdaKeyboardNotPresentError, WdaElementNotInteractableError)):
        return HTTPException(status_code=400, detail=msg)
    if isinstance(e, (DeviceOperationUnsupportedError, InvalidDeviceRequestError)):
        return HTTPException(status_code=400, detail=msg)
    if isinstance(e, RebootRequiredError):
        # The request was valid; doing it would end the running app, so it is
        # refused until the caller says so.
        return HTTPException(status_code=409, detail=msg)
    if "No booted device" in msg or "Multiple devices booted" in msg:
        return HTTPException(status_code=400, detail=msg)
    if "only supported on simulators" in msg:
        return HTTPException(status_code=400, detail=msg)
    if "not found" in msg.lower() and e.tool == "idb" and "element" not in msg.lower():
        return HTTPException(status_code=503, detail=msg)
    if "No element found" in msg:
        return HTTPException(status_code=404, detail=msg)
    if "not available" in msg.lower():
        return HTTPException(status_code=503, detail=msg)
    return HTTPException(status_code=500, detail=f"[{e.tool}] {msg}")


# ---------------------------------------------------------------------------
# Device management
# ---------------------------------------------------------------------------


@router.get("/tools/sites", response_model=ToolSitesResponse)
async def tool_sites(request: Request) -> ToolSitesResponse:
    """Every install site quern uses, with versions and provenance.

    Authenticated, unlike the public /tools: `path` carries account names and
    filesystem layout. /tools keeps returning availability flags only.

    Two entries share a name where two installs do. `pymobiledevice3` is a
    library imported for web content and a binary run by tunneld, and they drift
    apart -- measured at 11.3.1 and 9.15.1 on one machine.
    """
    controller = _get_controller(request)
    try:
        return ToolSitesResponse(sites=await controller.tool_sites())
    except DeviceError as e:
        raise _handle_device_error(e)


@router.get("/list")
@logged_action("list_devices", category="device.read")
async def list_devices(
    request: Request,
    state: str | None = Query(default=None, pattern="^(booted|shutdown)$"),
    device_type: str | None = Query(
        default=None,
        pattern="^(simulator|device|android_emulator|android_device)$",
    ),
    name: str | None = Query(default=None),
    os_version: str | None = Query(default=None),
    device_family: str | None = Query(default=None),
    cert_installed: bool | None = Query(default=None),
    include_disconnected: bool = Query(default=False),
    platform_: str | None = Query(default=None, alias="platform", pattern="^(ios|android)$"),
    platform_source: str | None = Query(default=None,
                                        pattern="^(request|knowledge_base|project)$"),
):
    """List all devices (simulators + physical) and tool availability.

    Query params:
    - state: Filter by boot state (booted, shutdown)
    - device_type: Filter by device type (simulator, device)
    - name: Filter by device name (case-insensitive, exact preferred, substring fallback)
    - os_version: Filter by OS version prefix (e.g. '18', '18.2', 'iOS 18.2')
    - device_family: Filter by device family ('iPhone', 'iPad', 'Apple Watch', 'Apple TV')
    - cert_installed: Filter by cert installation status (true/false). Verified
      against the device for booted devices rather than read from quern's
      record, since an erased simulator keeps a record saying installed.
    - include_disconnected: Include paired but unreachable physical devices
    - platform: ios or android (#582). With platform_source (where the
      caller read it: "knowledge_base", "project") it is a default the
      criteria can override; without, it restricts. See
      server/device/platform.py.
    """
    controller = _get_controller(request)
    try:
        devices = await controller.list_devices()
        tools = await controller.check_tools(max_age=TOOLS_IN_LIST_MAX_AGE)

        # Apply server-side filters
        if not include_disconnected:
            devices = [d for d in devices if d.is_connected]
        if state:
            devices = [d for d in devices if d.state.value == state]
        if device_type:
            dt = DeviceType(device_type)
            devices = [d for d in devices if d.device_type == dt]

        # Name (or model), OS version and family, on a platform (#582): the
        # pool's own matching, so a list and a reservation never disagree on
        # what "Pixel 7" or "Android 16" means. A listing that matches both
        # platforms shows both rather than refusing: it is an answer, not a
        # guess.
        try:
            hard = platform.requested_platform(
                platform=platform_, source=platform_source,
                device_type=device_type, os_version=os_version)
        except platform.PlatformConflict as e:
            raise HTTPException(status_code=400, detail=str(e)) from None
        listed = devices

        def criteria(on: str | None) -> list:
            return [d for d in platform.on_platform(listed, on)
                    if (not os_version
                        or platform.os_matches(d.os_version, d.device_type, os_version))
                    and (not device_family
                         or d.device_family.lower() == device_family.lower())]

        choice = platform.choose(
            DevicePool._name_finder(criteria, name,
                                    [hard] if hard else list(platform.PLATFORMS)),
            requested=hard,
            default=platform_ if platform_ and not hard else None,
            default_source=platform_source,
            has_criteria=any([name, os_version, device_family]),
            refuse_ambiguous=False)
        devices = choice.devices

        device_dicts = [d.model_dump() for d in devices]

        # Enrich with cert_installed status if requested or always for convenience
        if cert_installed is not None:
            from server.models import DeviceState
            from server.proxy import cert_manager
            from server.proxy.cert_state import read_cert_state

            cert_states = read_cert_state()
            controller = request.app.state.device_controller
            for dd, dev in zip(device_dicts, devices, strict=True):
                # Verified for booted simulators, because this both labels and
                # *filters*: asking for devices that trust the CA and getting
                # an erased one back is the answer being wrong, not stale.
                # Erasing recreates the TrustStore empty and leaves quern's
                # record saying installed.
                #
                # Simulators only, and that scoping is load-bearing.
                # `is_cert_installed` verifies against
                # `CoreSimulator/Devices/<udid>/.../TrustStore.sqlite3`, a path
                # that does not exist for a physical device -- so it would
                # answer `false` for a phone that genuinely trusts the CA, and
                # then *write* that false into cert-state.json, destroying the
                # record `_verify_physical_device` reads. Physical devices are
                # verified from traffic instead, because they are proxied by
                # their own per-network WiFi config rather than the host's.
                #
                # Shutdown simulators keep the recorded value too. There is
                # nothing to query -- and nothing to capture from either, so
                # the record is both the best answer available and one nobody
                # acts on.
                verifiable = (
                    dev.device_type == DeviceType.SIMULATOR
                    and dev.state == DeviceState.BOOTED
                )
                if verifiable and controller is not None:
                    # Ground truth, matching the preflight. This both labels
                    # *and* filters: asking for devices that trust the CA and
                    # being handed one erased four minutes ago is the answer
                    # being wrong, not merely stale.
                    dd["cert_installed"] = await cert_manager.is_cert_installed(
                        controller, dd["udid"], device_name=dd.get("name"),
                    )
                else:
                    dd["cert_installed"] = cert_states.get(dd["udid"], {}).get(
                        "cert_installed", False
                    )
            device_dicts = [
                dd for dd in device_dicts
                if dd["cert_installed"] == cert_installed
            ]
        return {
            "devices": _with_reservations(request, device_dicts),
            "tools": tools,
            "active_udid": controller._active_udid,
            **choice.report(),
        }
    except DeviceError as e:
        raise _handle_device_error(e)


def _with_reservations(request: Request, device_dicts: list[dict]) -> list[dict]:
    """Each device with who holds it (#254): `reservation` is null for a free
    device, else `{held_by, state, since, yours}` -- so a held device is never
    mysterious. Through the visibility policy, which in blind mode would drop
    another principal's devices and hold nothing back about the caller's own."""
    from server import visibility

    registry = getattr(request.app.state, "sessions", None)
    if registry is None:
        return _with_conditions(request, device_dicts)
    caller = visibility.current_caller()
    out = []
    for dd in device_dicts:
        held = registry.holder_of(dd["udid"])
        if not visibility.device_visible(held, caller):
            continue
        dd["reservation"] = visibility.holder_detail(held, caller) if held else None
        out.append(dd)
    return _with_conditions(request, out)


def _with_conditions(request: Request, device_dicts: list[dict]) -> list[dict]:
    """A phone quern put in a network or thermal condition says so (#245):
    one silently on slow 3G reads exactly like a slow app. From quern's
    record, with no device asked -- `get_device_condition` asks it, and sees
    one set in Xcode too."""
    keeper = getattr(request.app.state, "conditions", None)
    records = keeper.records.all() if keeper is not None else {}
    for dd in device_dicts:
        record = records.get(dd["udid"])
        if record is not None:
            dd["condition"] = {"profile": record.get("profile"), "group": record.get("group"),
                               "set_at": record.get("set_at"), "set_by": "quern"}
    return device_dicts


@router.post("/boot")
@logged_action("boot_device", category="device.lifecycle")
async def boot_device(request: Request, body: BootDeviceRequest):
    """Boot a simulator by udid or name."""
    from server.config import get_auto_install_cert
    from server.proxy import cert_manager as _cert_manager

    controller = _get_controller(request)
    try:
        udid = await controller.boot(udid=body.udid, name=body.name, headless=body.headless)
        # Decorated rather than wrapped in a `with`: the cert install and
        # proxy auto-start below are part of what the caller waited for, and
        # a block around just the boot would report a duration that stops
        # before most of the work.
        current_action().udid = udid
    except DeviceError as e:
        raise _handle_device_error(e)

    # Auto-install the CA only where the user has said to. This used to fire on
    # every boot whenever the CA file existed, so booting a simulator through
    # quern installed a MITM root CA on a machine that had never consented --
    # measured: `auto_install_cert: false`, TrustStore empty before the call and
    # holding our CA after it.
    #
    # `auto_install_cert` defaults to False and its docstring says why: a typo
    # should read as "ask me", never as consent. CONTRIBUTING is blunter -- a
    # silent, persistent CA-install policy is worse than the failure it
    # prevents. For a simulator nothing is lost by waiting: the capture gate
    # installs on the next `configure_system` or `set_local_capture` when the
    # setting is on, and refuses with 428 and instructions when it is off.
    #
    # **Android is deliberately exempt, for now.** That sentence is false for
    # it: `simulators_without_cert` skips every non-simulator, so the gate
    # neither installs nor refuses (D9 in docs/proposals/cert-trust-model.md).
    # It no longer takes the proxy with it, though. That was the other half of
    # the argument here -- `install_cert`'s Android path used to be the only
    # code in the tree calling `adb.set_http_proxy`, so gating it removed the
    # device's routing as well as its cert. #265 moved routing to
    # `POST /proxy/device-proxy-config`, which is callable on its own and does
    # not depend on a cert install succeeding, so only the cert argument above
    # still holds. `docs/guides/android-proxy.md` also promises the re-install
    # after an emulator reboot that this provides.
    # Bringing Android under the gate belongs with D9, where it can be tested
    # against a real emulator.
    cert_auto_installed: bool | None = None
    consented = get_auto_install_cert() or controller._is_android(udid)
    if consented and _cert_manager.get_cert_path().exists():
        try:
            cert_auto_installed = await _cert_manager.install_cert(controller, udid)
        except Exception as exc:
            logger.warning("Auto cert install failed for %s: %s", udid, exc)

    # Auto-start proxy if cert is installed but proxy isn't running
    proxy_auto_started = False
    has_cert = cert_auto_installed is True
    if not has_cert:
        # Ask the TrustStore, not the record. The install above used to do this
        # as a side effect -- `install_cert` calls `is_cert_installed` and
        # writes the result -- so it was the only ground-truth refresh on
        # this path, and gating the install removed it. Reading the record
        # instead gets both directions wrong: a simulator that trusts the CA
        # from a manual `simctl keychain add-root-cert` never auto-starts, and
        # one erased outside quern auto-starts on a record that is no longer
        # true. 0.6 ms, the same query every other caller now makes.
        try:
            has_cert = await _cert_manager.is_cert_installed(
                controller, udid,
            )
        except Exception:
            logger.debug("Could not verify the CA on %s", udid, exc_info=True)
            has_cert = False

    if has_cert:
        proxy_adapter = request.app.state.proxy_adapter
        if proxy_adapter is not None and not proxy_adapter.is_running:
            try:
                await proxy_adapter.start()
                try:
                    from server.lifecycle.state import update_state
                    update_state(proxy_status="running")
                except Exception:
                    pass
                proxy_auto_started = True
                logger.info("Auto-started proxy for device %s (cert installed)", udid[:12])
            except Exception as exc:
                logger.warning("Failed to auto-start proxy for %s: %s", udid[:12], exc)

    # A booted simulator is on no trusted list until it is checked, so its TLS
    # is passed through until then -- safe, but invisible. Check now rather than
    # at the next periodic refresh (#354).
    from server.proxy import sim_tls
    await sim_tls.refresh_after(request.app, "booting a simulator")

    answer = {
        "status": "booted",
        "udid": udid,
        "cert_auto_installed": cert_auto_installed,
        "proxy_auto_started": proxy_auto_started,
    }
    if not controller._is_android(udid):
        # Booted is not usable: SpringBoard's screen is unreadable for some
        # seconds after the boot, and every read, tap and wait then failed.
        # Said, not assumed -- `screen_ready` false carries why.
        ready, waited, error = await controller.wait_until_screen_readable(udid)
        answer["screen_ready"] = ready
        answer["screen_ready_after_s"] = round(waited, 1)
        if not ready:
            answer["screen_ready_error"] = error
            answer["note"] = ("The simulator booted, but its screen could not be read yet: "
                              "taps and reads may fail until it can. get_screen_summary "
                              "or wait_for_element will say when it is ready.")
    return answer


@router.post("/shutdown")
async def shutdown_device(request: Request, body: ShutdownDeviceRequest):
    """Shutdown a simulator."""
    controller = _get_controller(request)
    with action("shutdown_device", category="device.lifecycle") as act:
        try:
            # Resolved rather than echoed: `body.udid` is None when the caller
            # leaves the choice to quern, and both the entry and this response
            # then say None, which joins to nothing.
            resolved = await controller.resolve_udid(body.udid)
            act.udid = resolved
            await controller.shutdown(udid=resolved)
            return {"status": "shutdown", "udid": resolved}
        except DeviceError as e:
            raise _handle_device_error(e)


def _invalidate_cert_record(udid: str) -> None:
    """Record that this device no longer trusts the CA.

    Not a delete: `wifi_proxy_configs` and `installed_at` are still true of the
    device and are what tells a later reader it *had* the CA before the erase.
    Only the trust claim is withdrawn.

    Never raises. Failing to update bookkeeping must not turn a successful
    erase into an error response for a device that is already erased.
    """
    from server.proxy.cert_state import read_cert_state_for_device, update_cert_state

    try:
        existing = read_cert_state_for_device(udid)
        if not existing:
            return
        existing.update({
            "cert_installed": False,
            "fingerprint": None,
            "verified_at": datetime.now(UTC).isoformat(),
        })
        update_cert_state(udid, existing)
    except Exception:
        logger.warning("Could not clear cert state for %s after erase", udid, exc_info=True)


@router.post("/erase")
async def erase_device(request: Request, body: ShutdownDeviceRequest):
    """Erase a simulator or Android emulator, resetting it to factory state.

    An emulator comes back running and possibly on a new serial -- `-wipe-data`
    is a launch flag, so the erase is a kill and a fresh boot. `udid` in the
    response is where the device is *now*; `restarted` says it was relaunched.

    Clears the device's recorded certificate state, because the erase is what
    invalidated it. An erase recreates the TrustStore empty while leaving
    quern's record saying the CA is installed, and that record is then read as
    fact by everything that cannot query a shut-down simulator. This endpoint is
    the one path where quern *knows* the erase happened, so leaving the record
    behind was creating the field report's state itself.
    """
    controller = _get_controller(request)
    with action("erase_device", category="device.lifecycle") as act:
        try:
            resolved = await controller.resolve_udid(body.udid)
            act.udid = resolved
            # Only a string is "where the device is now"; anything else -- None
            # from a controller that erased in place -- means it stayed put.
            # Taken loosely, a test double's return value reached the JSON
            # encoder and recursed (test_sim_tls::test_erasing_refreshes).
            erased_to = await controller.erase(udid=resolved)
            now_at = erased_to if isinstance(erased_to, str) and erased_to else resolved
            # In a thread: the helper does blocking reads, an exclusive flock
            # and a write, and a contended lock would stall every other
            # request on the loop. It swallows its own exceptions, so the
            # best-effort contract is unchanged. Both serials, because a wiped
            # emulator can come back on a different port and the record for
            # either would otherwise still claim the CA is trusted.
            for serial in {resolved, now_at}:
                await asyncio.to_thread(_invalidate_cert_record, serial)
            # An erased simulator no longer trusts the CA, so it must leave the
            # trusted set now: decrypting it would fail every HTTPS request it
            # makes. The periodic check would catch it, but not before it
            # could boot again (#354).
            from server.proxy import sim_tls
            await sim_tls.refresh_after(request.app, "erasing a simulator")
            result = {"status": "erased", "udid": now_at}
            # Asked of the type rather than inferred from the serial changing:
            # an emulator usually comes back on the *same* port, and it was
            # still relaunched.
            if controller._device_type(now_at) == DeviceType.ANDROID_EMULATOR:
                result["restarted"] = True
                if now_at != resolved:
                    result["previous_udid"] = resolved
            return result
        except EraseIncompleteError as e:
            # The device is gone, and once the `-wipe-data` launch started its
            # data went with it -- so the record claiming it trusts the CA is
            # withdrawn for both serials even though the erase did not finish.
            # `test_cert_api` keeps the record on a *refused* erase, which is
            # right: that one destroyed nothing.
            for serial in {e.previous_udid, e.udid} - {None}:
                await asyncio.to_thread(_invalidate_cert_record, serial)
            raise _handle_device_error(e)
        except DeviceError as e:
            raise _handle_device_error(e)


@router.post("/active")
@logged_action("set_active_device", category="device.lifecycle")
async def set_active_device(request: Request, body: ShutdownDeviceRequest):
    """Set the active device by UDID."""
    controller = _get_controller(request)
    # Warm the device caches first. This is the one route that names a device
    # the server may never have enumerated, so without it the type falls back
    # to "simulator" -- routing a physical device to idb instead of WDA -- and
    # the active-device sidecar is written with no human-readable name.
    await controller._ensure_device_type_cached(body.udid)
    controller._active_udid = body.udid
    # What was stored, not what was asked for. The setter canonicalises, so
    # echoing the request tells a caller who passed the hardware udid that it
    # is the active device -- and every later comparison, including the trace
    # filter, is against the canonical one. "Report the outcome, not the
    # request", which this repo already learned from `simctl launch`.
    return {"active_udid": controller._active_udid}


# ---------------------------------------------------------------------------
# App management
# ---------------------------------------------------------------------------


def _without_upload_path(exc: HTTPException, upload) -> HTTPException:
    """The refusal, naming the upload rather than where the server keeps it:
    that path is the owner's home directory, not the client's business."""
    if upload is None:
        return exc
    where, name = str(upload.path), upload.name
    if isinstance(exc.detail, str):
        exc.detail = exc.detail.replace(where, name)
    elif isinstance(exc.detail, dict):
        exc.detail = {k: v.replace(where, name) if isinstance(v, str) else v
                      for k, v in exc.detail.items()}
    return exc


@router.post("/app/install")
@noted
async def install_app(request: Request, body: InstallAppRequest):
    """Install an app: from a path on the server, or from an upload."""
    from server import visibility
    from server.uploads import UploadError

    controller = _get_controller(request)
    upload = None
    if body.upload_id:
        try:
            upload = request.app.state.uploads.get(body.upload_id,
                                                   visibility.current_caller().principal)
        except UploadError as e:
            raise HTTPException(e.status, str(e)) from None
        if upload.kind == "knowledge":
            raise HTTPException(400, f"{body.upload_id} is a knowledge base, not an app: "
                                     "load it with load_landmarks(upload_id=...)")
    app_path = str(upload.path) if upload else body.app_path
    store = request.app.state.uploads
    with action("install_app", category="device.lifecycle") as act, (
            store.installing(upload.id) if upload else contextlib.nullcontext()):
        act.detail = upload.name if upload else body.app_path
        # What is installed now, so its release can remove what this adds
        # (#581). Refused rather than installed when it cannot be told.
        from server import session_installs

        caller = visibility.current_caller()
        target, before = body.udid, None
        try:
            if caller.session and session_installs.policy_for(
                    request.app, caller.principal) != "none":
                target = await controller.resolve_udid(body.udid)
                before = await session_installs.before_install(request.app, target, caller)
        except session_installs.BaselineUnavailable as e:
            raise HTTPException(503, (
                f"Nothing was installed: the apps on the device could not be listed "
                f"first ({e}), and its release needs that list to remove what this "
                "installs. Try again."
            )) from None
        except DeviceError as e:
            raise _without_upload_path(_handle_device_error(e), upload) from None
        async def install_and_record() -> tuple[str, dict]:
            # Holds the upload itself: shielded, it outlives a cancelled
            # request and that request's hold with it.
            with store.installing(upload.id) if upload else contextlib.nullcontext():
                expected = (await asyncio.to_thread(session_installs.bundle_id_of, app_path)
                            if before is not None else None)
                try:
                    udid = await controller.install_app(app_path=app_path, udid=target)
                except DeviceError:
                    # Read anyway: a backend can fail after it changed the
                    # device, and what it left is the session's to remove.
                    await session_installs.after_install(request.app, before, expected,
                                                         failed=True)
                    raise
                ended = await session_installs.after_install(request.app, before, expected)
            if upload:
                # Installed, so gone: kept on a failure, to try again within the hour.
                store.discard(upload.id)
            return udid, ended

        try:
            if before is None:
                udid, ended = await install_and_record()
            else:
                # Cancelled mid-install, the install goes on and so must its
                # record: dropped, its release would not know the app (#581).
                task = asyncio.create_task(install_and_record())
                _RECORDING.add(task)
                task.add_done_callback(_RECORDING.discard)
                udid, ended = await asyncio.shield(task)
        except DeviceError as e:
            raise _without_upload_path(_handle_device_error(e), upload) from None
        act.udid = udid
        if upload:
            return {"status": "installed", "udid": udid, "upload": upload.name, **ended}
        return {"status": "installed", "udid": udid, "app_path": body.app_path, **ended}


#: Installs a session holds the device for, kept to completion if their
#: request is cancelled (#581).
_RECORDING: set[asyncio.Task] = set()


@router.post("/app/launch")
@logged_action("launch_app", category="device.action")
@noted
async def launch_app(request: Request, body: LaunchAppRequest):
    """Launch an app on a simulator, emulator, or device."""
    controller = _get_controller(request)
    try:
        resolved = await controller.resolve_udid(body.udid)
        if body.capture_screenshots:
            before = await _capture_action_screenshot(controller, resolved, "launch_before")
        udid, info = await controller.launch_app(
            bundle_id=body.bundle_id, udid=body.udid, env=body.env,
        )
        result: dict = {"status": "launched", "udid": udid, "bundle_id": body.bundle_id,
                        **info}
        # The environment goes by name, kept like typed text: a token passed
        # to a launch is the commonest secret in one (#813).
        current_action().step = steps.step(
            "launch_app", bundle_id=body.bundle_id,
            env_keys=sorted(body.env) if body.env else None,
            env_ref=(steps.keep(request, udid, "ENV", json.dumps(body.env))
                     if body.env else None))
        if body.capture_screenshots:
            await asyncio.sleep(body.settle_delay)
            after = await _capture_action_screenshot(controller, udid, "launch_after")
            result["screenshots"] = {"before": before, "after": after}
        if body.include_screen_context:
            if not body.capture_screenshots:
                await asyncio.sleep(body.settle_delay)
            result["screen_context"] = await _capture_screen_context(
                controller, udid, request.app.state.landmark_registry,
            )
        return result
    except DeviceError as e:
        raise _handle_device_error(e)


@router.post("/app/terminate")
@noted
async def terminate_app(request: Request, body: TerminateAppRequest):
    """Terminate an app on a simulator."""
    controller = _get_controller(request)
    with action("terminate_app", category="device.lifecycle") as act:
        act.detail = body.bundle_id
        try:
            udid, was_running = await controller.terminate_app(
                bundle_id=body.bundle_id, udid=body.udid,
            )
            act.udid = udid
            # Kept when the app was not running, too, with was_running saying
            # so: a replay's run may find it running, and terminating it then
            # gives the next step the state the recorded one had (#813).
            act.step = steps.step("terminate_app", bundle_id=body.bundle_id,
                                  was_running=was_running)
            return {
                "status": "not_running" if was_running is False else "terminated",
                "was_running": was_running,
                "udid": udid,
                "bundle_id": body.bundle_id,
            }
        except DeviceError as e:
            raise _handle_device_error(e)


@router.post("/app/uninstall")
@noted
async def uninstall_app(request: Request, body: UninstallAppRequest):
    """Uninstall an app from a simulator or physical device."""
    controller = _get_controller(request)
    with action("uninstall_app", category="device.lifecycle") as act:
        act.detail = body.bundle_id
        try:
            udid = await controller.uninstall_app(bundle_id=body.bundle_id, udid=body.udid)
            act.udid = udid
            return {"status": "uninstalled", "udid": udid, "bundle_id": body.bundle_id}
        except DeviceError as e:
            raise _handle_device_error(e)



@router.get("/app/list")
@logged_action("list_apps", category="device.read")
@noted
async def list_apps(request: Request, udid: str | None = Query(default=None)):
    """List installed apps on a simulator."""
    controller = _get_controller(request)
    try:
        apps, resolved_udid = await controller.list_apps(udid=udid)
        return {
            "apps": [a.model_dump() for a in apps],
            "udid": resolved_udid,
        }
    except DeviceError as e:
        raise _handle_device_error(e)


@router.get("/app/performance")
@logged_action("get_performance", category="device.read")
async def get_performance(
    request: Request,
    bundle_id: str = Query(..., min_length=1),
    udid: str | None = Query(default=None),
    sample_seconds: float = Query(
        default=performance.SAMPLE_SECONDS_DEFAULT,
        ge=performance.SAMPLE_SECONDS_MIN, le=performance.SAMPLE_SECONDS_MAX),
):
    """CPU, memory and threads of one app, and frame stats where cheap (#245)."""
    controller = _get_controller(request)
    try:
        snap = await controller.get_performance(
            bundle_id, udid=udid, sample_seconds=sample_seconds)
    except DeviceError as e:
        raise _handle_device_error(e)
    return snap.model_dump()


@router.get("/app/thread-stacks")
@logged_action("get_thread_stacks", category="device.read")
async def get_thread_stacks(
    request: Request,
    bundle_id: str = Query(..., min_length=1),
    udid: str | None = Query(default=None),
    all_threads: bool = Query(default=False),
    max_frames: int = Query(default=thread_stacks.MAX_FRAMES_DEFAULT, ge=1,
                            le=thread_stacks.MAX_FRAMES_MAX),
):
    """What an app's threads are doing right now: the main thread's stack,
    symbolicated (#245, phase 5)."""
    from server.api.crashes import _symbol_finder

    controller = _get_controller(request)
    try:
        stacks = await controller.get_thread_stacks(
            bundle_id, _symbol_finder(request), udid=udid, all_threads=all_threads,
            max_frames=max_frames)
    except DeviceError as e:
        raise _handle_device_error(e)
    return stacks.model_dump()


# ---------------------------------------------------------------------------
# Induced conditions on a physical iPhone (#245, phase 6)
# ---------------------------------------------------------------------------


async def _condition_device(request: Request, udid: str | None, *, change: bool) -> str:
    """The physical iPhone a condition call is for. Changing one resolves as
    a write does -- the caller must hold the device when it is shared."""
    controller = _get_controller(request)
    resolved = await controller.resolve_udid(udid, set_active=change)
    await controller._ensure_device_type_cached(resolved)
    if not controller._is_physical(resolved):
        raise HTTPException(
            status_code=400,
            detail=f"{resolved} is not a physical iPhone: induced conditions come from a "
                   f"device's own Instruments channel, which simulators and Android lack")
    return resolved


def _conditions(request: Request) -> Any:
    from server.device.ios.conditions import ConditionKeeper

    keeper = getattr(request.app.state, "conditions", None)
    if keeper is None:
        keeper = request.app.state.conditions = ConditionKeeper()
    return keeper


@router.get("/condition")
@logged_action("get_device_condition", category="device.read")
async def get_device_condition(request: Request, udid: str | None = Query(default=None)):
    """The condition a physical iPhone is in, as it reports it, and the ones it offers."""
    try:
        resolved = await _condition_device(request, udid, change=False)
        return (await _conditions(request).describe(resolved)).model_dump()
    except DeviceError as e:
        raise _handle_device_error(e)


@router.post("/condition")
@logged_action("set_device_condition", category="device.action")
async def set_device_condition(request: Request, body: SetDeviceConditionRequest):
    """Put a physical iPhone in a network condition -- or, with
    allow_performance, a thermal or GPU state -- confirmed by the device."""
    from server.session import current_session

    caller = visibility.current_caller()
    try:
        resolved = await _condition_device(request, body.udid, change=True)
        out = await _conditions(request).set(
            resolved, body.profile, allow_performance=body.allow_performance,
            principal=caller.principal, session=current_session() or None)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except DeviceError as e:
        raise _handle_device_error(e)
    return out.model_dump()


@router.delete("/condition")
@logged_action("clear_device_condition", category="device.action")
async def clear_device_condition(request: Request, udid: str | None = Query(default=None)):
    """Clear a physical iPhone's condition, whoever set it, confirmed by the device."""
    try:
        resolved = await _condition_device(request, udid, change=True)
        cleared = await _conditions(request).clear(resolved)
    except DeviceError as e:
        raise _handle_device_error(e)
    return {"udid": resolved, "cleared": cleared.model_dump() if cleared else None,
            "active": None}


# ---------------------------------------------------------------------------
# Screenshots
# ---------------------------------------------------------------------------


@router.get("/screenshot")
@logged_action("take_screenshot", category="device.read")
async def take_screenshot(
    request: Request,
    udid: str | None = Query(default=None),
    format: str = Query(default="png", pattern="^(png|jpeg)$"),
    scale: float = Query(default=0.5, ge=0.1, le=1.0),
    quality: int = Query(default=85, ge=1, le=100),
):
    """Capture a screenshot from a simulator."""
    controller = _get_controller(request)
    try:
        image_bytes, media_type = await controller.screenshot(
            udid=udid, format=format, scale=scale, quality=quality,
        )
        return Response(content=image_bytes, media_type=media_type)
    except DeviceError as e:
        raise _handle_device_error(e)


@router.get("/video")
async def video_stream(
    request: Request,
    udid: str | None = Query(default=None),
    fps: float = Query(default=2, ge=0.5, le=10),
    scale: float = Query(default=0.5, ge=0.1, le=1.0),
    quality: int = Query(default=70, ge=1, le=100),
):
    """Stream live MJPEG video from a device.

    Returns a multipart/x-mixed-replace response with JPEG frames.
    Works in any browser via <img src="...">, in VLC, or any MJPEG client.

    FPS is limited by screenshot capture speed (~1-3 FPS depending on device).
    The fps parameter sets the minimum interval between frames.
    """
    controller = _get_controller(request)
    interval = 1.0 / fps

    async def generate():
        boundary = b"--frame\r\n"
        while True:
            # Asked every frame: a revoked client key reads as disconnected
            # here (server/scopes.py), and nothing else would end this loop
            # while the connection stays open (#254 review).
            if await request.is_disconnected():
                break
            t0 = asyncio.get_event_loop().time()
            try:
                image_bytes, _ = await controller.screenshot(
                    udid=udid, format="jpeg", scale=scale, quality=quality,
                )
                yield (
                    boundary
                    + b"Content-Type: image/jpeg\r\n"
                    + f"Content-Length: {len(image_bytes)}\r\n".encode()
                    + b"\r\n"
                    + image_bytes
                    + b"\r\n"
                )
            except Exception:
                pass
            elapsed = asyncio.get_event_loop().time() - t0
            remaining = interval - elapsed
            if remaining > 0:
                await asyncio.sleep(remaining)

    return StreamingResponse(
        generate(),
        media_type="multipart/x-mixed-replace; boundary=frame",
    )


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@router.post("/location")
@logged_action("set_location", category="device.action")
async def set_location(request: Request, body: SetLocationRequest):
    """Set the simulated GPS location."""
    controller = _get_controller(request)
    try:
        udid = await controller.set_location(
            latitude=body.latitude, longitude=body.longitude, udid=body.udid,
        )
        return {
            "status": "ok",
            "udid": udid,
            "latitude": body.latitude,
            "longitude": body.longitude,
        }
    except DeviceError as e:
        raise _handle_device_error(e)


@router.post("/open-url")
@logged_action("open_url", category="device.action")
@noted
async def open_url(request: Request, body: OpenUrlRequest):
    """Open a URL on a simulator, emulator, or device."""
    controller = _get_controller(request)
    try:
        resolved = await controller.resolve_udid(body.udid)
        if body.capture_screenshots:
            before = await _capture_action_screenshot(controller, resolved, "open_url_before")
        udid, outcome = await controller.open_url(
            url=body.url, udid=body.udid, bundle_id=body.bundle_id, direct=body.direct)
        # Still "ok" when it opened elsewhere: the URL was opened, and where it
        # went -- with `warning` saying so -- is the answer a deep-link test is
        # asking for.
        result: dict = {"status": "ok", "udid": udid, "url": body.url, **outcome}
        current_action().step = steps.step(
            "open_url", **steps.url_fields(request, udid, body.url),
            bundle_id=body.bundle_id, direct=body.direct or None)
        if body.capture_screenshots:
            await asyncio.sleep(body.settle_delay)
            after = await _capture_action_screenshot(controller, udid, "open_url_after")
            result["screenshots"] = {"before": before, "after": after}
        if body.include_screen_context:
            if not body.capture_screenshots:
                await asyncio.sleep(body.settle_delay)
            result["screen_context"] = await _capture_screen_context(
                controller, udid, request.app.state.landmark_registry,
            )
        return result
    except DeviceError as e:
        raise _handle_device_error(e)


@router.post("/permission")
@logged_action("grant_permission", category="device.action")
async def grant_permission(request: Request, body: GrantPermissionRequest):
    """Grant an app permission."""
    controller = _get_controller(request)
    try:
        udid = await controller.grant_permission(
            bundle_id=body.bundle_id, permission=body.permission, udid=body.udid,
        )
        return {
            "status": "ok",
            "udid": udid,
            "bundle_id": body.bundle_id,
            "permission": body.permission,
        }
    except DeviceError as e:
        raise _handle_device_error(e)


@router.post("/locale")
@logged_action("set_locale", category="device.action")
async def set_locale(request: Request, body: SetLocaleRequest):
    """Set the system language and region: Android, a USB iPhone, or a
    booted simulator (where apps see it once relaunched)."""
    controller = _get_controller(request)
    try:
        result = await controller.set_locale(
            lang=body.lang, country=body.country, udid=body.udid,
        )
        locale_tag = f"{body.lang}-{body.country}" if body.country else body.lang
        return {"status": "ok", "locale": locale_tag, **result}
    except DeviceError as e:
        raise _handle_device_error(e)


@router.post("/appearance")
@logged_action("set_simulator_appearance", category="device.action")
async def set_simulator_appearance(request: Request, body: SetSimulatorAppearanceRequest):
    """Dark mode, text size, Increase Contrast and Reduce Motion on a booted
    simulator (#811). Fields left out are left alone; the answer says what
    each changed from, and which need the app relaunched."""
    controller = _get_controller(request)
    act = current_action()
    act.udid = body.udid
    wanted = body.model_dump(exclude={"udid"}, exclude_none=True)
    act.detail = " ".join(f"{k}={v}" for k, v in wanted.items())
    try:
        result = await controller.set_simulator_appearance(udid=body.udid, **wanted)
        act.udid = result["udid"]
        return {"status": "ok", **result}
    except DeviceError as e:
        raise _handle_device_error(e)


@router.get("/settings")
async def get_simulator_settings(request: Request, udid: str | None = None):
    """The state of every setting quern can change on a simulator.

    Each entry says whether it was verified on this simulator's runtime:
    the storage is undocumented, so an unverified runtime is reported rather
    than assumed.
    """
    controller = request.app.state.device_controller
    try:
        return await controller.get_simulator_settings(udid=udid)
    except DeviceError as e:
        raise _handle_device_error(e)


@router.post("/settings")
@logged_action("set_simulator_setting", category="device.action")
async def set_simulator_setting(request: Request, body: SetSimulatorSettingRequest):
    """Turn a simulator setting on or off: auto-correction, password AutoFill...

    Written to the simulator's own storage rather than through the Settings
    app. A booted simulator is rebooted to apply it only with `reboot: true`;
    without it the call answers 409 and changes nothing.
    """
    controller = request.app.state.device_controller
    act = current_action()
    act.detail = f"{body.name} {body.value}"
    # Set before the call so a failure is attributed too; replaced by the
    # resolved udid when there is one.
    act.udid = body.udid
    try:
        result = await controller.set_simulator_setting(
            body.name, body.value, udid=body.udid, reboot=body.reboot,
        )
        act.udid = result["udid"]
        return {"status": "ok", **result}
    except DeviceError as e:
        raise _handle_device_error(e)


@router.post("/keyboard")
@logged_action("set_hardware_keyboard", category="device.action")
async def set_hardware_keyboard(request: Request, body: SetHardwareKeyboardRequest):
    """Attach or detach the simulated hardware keyboard (iOS simulators only)."""
    controller = _get_controller(request)
    try:
        udid = await controller.set_hardware_keyboard(
            enabled=body.enabled, udid=body.udid,
        )
        return {"status": "ok", "udid": udid, "hardware_keyboard": body.enabled}
    except DeviceError as e:
        raise _handle_device_error(e)


@router.post("/font-scale")
@logged_action("set_font_scale", category="device.action")
async def set_font_scale(request: Request, body: SetFontScaleRequest):
    """Set the font scale (Android only). 1.0 = default."""
    controller = _get_controller(request)
    try:
        udid = await controller.set_font_scale(scale=body.scale, udid=body.udid)
        return {"status": "ok", "udid": udid, "scale": body.scale}
    except DeviceError as e:
        raise _handle_device_error(e)


@router.post("/display-density")
@logged_action("set_display_density", category="device.action")
async def set_display_density(request: Request, body: SetDisplayDensityRequest):
    """Set display density override (Android only). Omit dpi to reset."""
    controller = _get_controller(request)
    try:
        udid = await controller.set_display_density(dpi=body.dpi, udid=body.udid)
        return {
            "status": "ok",
            "udid": udid,
            "dpi": body.dpi,
            "reset": body.dpi is None,
        }
    except DeviceError as e:
        raise _handle_device_error(e)


# ---------------------------------------------------------------------------
# Annotated screenshots
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Simulator logging
# ---------------------------------------------------------------------------


@router.post("/logging/start")
@logged_action("start_simulator_logging", category="logs")
async def start_simulator_logging(request: Request, body: StartSimLogRequest):
    """Start capturing logs from a simulator app via unified logging."""
    controller = _get_controller(request)

    # Resolve UDID
    try:
        udid = await controller.resolve_udid(body.udid)
    except DeviceError as e:
        raise _handle_device_error(e)

    # Serialised per device, for the reason given on start_device_logging.
    async with _logging_lock(request, udid):
        return await _start_simulator_logging(request, body, udid)


async def _start_simulator_logging(
    request: Request, body: StartSimLogRequest, udid: str,
) -> dict[str, Any]:
    from server.sources.simulator_log import SimulatorLogAdapter

    # Check if already running for this UDID
    sim_adapters: dict = request.app.state.sim_log_adapters
    if udid in sim_adapters and sim_adapters[udid].is_running:
        return {
            "status": "already_running", "udid": udid,
            "adapter_id": sim_adapters[udid].adapter_id,
        }

    # Get the deduplicator as the entry callback (same pipeline as other adapters)
    dedup = request.app.state.deduplicator

    adapter = SimulatorLogAdapter(
        udid=udid,
        # Without this every entry carries the model default, so nothing
        # downstream can tell which device it came from -- which is what made
        # the trace's log attribution reject every line it was given.
        device_id=udid,
        on_entry=dedup.process,
        process_filter=body.process,
        subsystem_filter=body.subsystem,
        level=body.level,
    )

    await adapter.start()

    if adapter._error:
        # A stream that exited as it started -- a simulator that is not
        # booted, a predicate simctl rejects -- is the caller's situation, not
        # quern failing: 409 with simctl's own reason. Failing to spawn at all
        # stays a 500.
        status = 409 if adapter.exited_at_start else 500
        raise HTTPException(status_code=status, detail=adapter._error)

    # Register in both dicts so it appears in list_log_sources
    sim_adapters[udid] = adapter
    request.app.state.source_adapters[adapter.adapter_id] = adapter

    # Apply ingestion filter preset if requested
    preset_applied = None
    purged = 0
    if body.preset:
        from server.processing.ingestion_filter import PRESETS, build_config

        if body.preset not in PRESETS:
            raise HTTPException(
                status_code=422,
                detail=f"Unknown preset: {body.preset!r}. Available: {sorted(PRESETS)}",
            )
        ingestion_filter = request.app.state.ingestion_filter
        config = build_config(preset=body.preset)
        from server.models import LogSource
        ingestion_filter.update_filter(config, source=LogSource.SIMULATOR)
        buffer = request.app.state.ring_buffer
        # Reported, not discarded. A purge removes entries the new filter
        # would not admit, from a window already captured; they are then
        # gone without eviction, so no `truncated` flag will ever mention
        # them. The call that did it is the only place that can say so.
        purged = await buffer.purge(lambda e: ingestion_filter.should_admit(e))
        preset_applied = body.preset

    # Auto-start plist watchers from persistent config
    plist_watchers_started = []
    plist_watchers_already_running = []
    # A watch that fails to start is reported, not only logged: the caller
    # otherwise reads success and waits for plist changes that never come.
    # Since #628 a group the app is not entitled to is one way to get here.
    plist_watchers_failed: list[dict] = []
    try:
        from server.config import get_plist_watch_config
        from server.sources.plist_watcher import PlistWatcherAdapter

        pw_config = get_plist_watch_config()
        watchers: dict = request.app.state.plist_watchers

        for bundle_id, bundle_cfg in pw_config.items():
            for watch in bundle_cfg.get("watches", []):
                container = watch["container"]
                plist_path = watch["plist_path"]
                watch_key = f"{udid}:{container}:{plist_path}"
                watch_label = f"{container}:{plist_path}"

                if watch_key in watchers and watchers[watch_key].is_running:
                    plist_watchers_already_running.append(watch_label)
                    continue

                pw_adapter = PlistWatcherAdapter(
                    udid=udid,
                    bundle_id=bundle_id,
                    container=container,
                    plist_path=plist_path,
                    ignore_prefixes=watch.get("ignore_prefixes", []),
                    on_entry=dedup.process,
                )
                await pw_adapter.start()
                if not pw_adapter._error:
                    watchers[watch_key] = pw_adapter
                    request.app.state.source_adapters[pw_adapter.adapter_id] = pw_adapter
                    plist_watchers_started.append(watch_label)
                else:
                    logger.warning(
                        "Auto-start plist watch failed for %s: %s",
                        watch_label, pw_adapter._error,
                    )
                    plist_watchers_failed.append(
                        {"watch": watch_label, "error": pw_adapter._error})
    except Exception as e:
        logger.warning("Failed to auto-start plist watchers: %s", e)
        plist_watchers_failed.append({"watch": "*", "error": str(e)})

    result = {
        "status": "started", "udid": udid,
        "adapter_id": adapter.adapter_id,
        "preset_applied": preset_applied,
        "purged": purged,
    }
    if plist_watchers_started:
        result["plist_watchers_started"] = plist_watchers_started
    if plist_watchers_already_running:
        result["plist_watchers_already_running"] = plist_watchers_already_running
    if plist_watchers_failed:
        result["plist_watchers_failed"] = plist_watchers_failed
    return result


@router.post("/logging/stop")
@logged_action("stop_simulator_logging", category="logs")
async def stop_simulator_logging(request: Request, body: StopSimLogRequest):
    """Stop capturing logs from a simulator."""
    controller = _get_controller(request)

    # Resolve UDID
    try:
        udid = await controller.resolve_udid(body.udid)
    except DeviceError as e:
        raise _handle_device_error(e)

    # Under the same lock as starting; see _logging_lock.
    async with _logging_lock(request, udid):
        return await _stop_simulator_logging(request, udid)


async def _stop_simulator_logging(request: Request, udid: str) -> dict[str, Any]:
    sim_adapters: dict = request.app.state.sim_log_adapters
    adapter = sim_adapters.get(udid)
    if not adapter:
        raise HTTPException(status_code=404, detail=f"No simulator logging active for UDID {udid}")

    await adapter.stop()

    # Remove from both dicts
    del sim_adapters[udid]
    request.app.state.source_adapters.pop(adapter.adapter_id, None)

    # Auto-stop any plist watchers for this UDID
    plist_watchers_stopped = []
    watchers: dict = request.app.state.plist_watchers
    to_remove = [k for k in watchers if k.startswith(f"{udid}:")]
    for key in to_remove:
        pw = watchers.pop(key)
        await pw.stop()
        request.app.state.source_adapters.pop(pw.adapter_id, None)
        plist_watchers_stopped.append(key.split(":", 1)[1])

    result = {"status": "stopped", "udid": udid}
    if plist_watchers_stopped:
        result["plist_watchers_stopped"] = plist_watchers_stopped
    return result


# ---------------------------------------------------------------------------
# Physical device logging
# ---------------------------------------------------------------------------


@router.post("/logging/device/start")
@logged_action("start_device_logging", category="logs")
async def start_device_logging(request: Request, body: StartDeviceLogRequest):
    """Start capturing logs from a physical device.

    For iOS devices: uses pymobiledevice3 syslog. Captures os_log and Logger
    output with source="device".
    For Android devices: uses adb logcat. Captures logcat output with
    source="logcat".

    Use process filter to limit noise. Use preset to apply an ingestion
    filter at start time.
    """
    controller = _get_controller(request)

    # Resolve UDID
    try:
        udid = await controller.resolve_udid(body.udid)
    except DeviceError as e:
        raise _handle_device_error(e)

    # One start per device at a time. The body checks for a running adapter,
    # awaits the adapter's start, and only then registers it -- and starting
    # logcat now takes at least half a second (the early-exit check) and up
    # to ten more if the device is slow to answer getprop. A second call in
    # that window passed the check too, spawned its own logcat, and replaced
    # the first in the registry, orphaning a process the API could no longer
    # stop and doubling every line (#255, second review; reproduced with a
    # fake adb: two "started" responses and one logcat left running after
    # every registered adapter was stopped).
    async with _logging_lock(request, udid):
        return await _start_device_logging(request, body, udid, controller)


async def _start_device_logging(
    request: Request, body: StartDeviceLogRequest, udid: str, controller: DeviceController,
) -> dict[str, Any]:
    from server.sources.device_log import TEXT_MODE_WARNING, PhysicalDeviceLogAdapter
    from server.sources.logcat import LogcatAdapter

    # Verify it's a physical or Android device (not a simulator)
    is_android = controller._is_android(udid)
    if not controller._is_physical(udid) and not is_android:
        raise HTTPException(
            status_code=400,
            detail=f"Device {udid} is a simulator. Use start_simulator_logging instead.",
        )

    # Check if already running for this UDID
    dev_adapters: dict = request.app.state.device_log_adapters
    if udid in dev_adapters and dev_adapters[udid].is_running:
        return {
            "status": "already_running", "udid": udid,
            "adapter_id": dev_adapters[udid].adapter_id,
        }

    # Get the deduplicator as the entry callback (same pipeline as other adapters)
    dedup = request.app.state.deduplicator

    if is_android:
        adapter = LogcatAdapter(
            serial=udid,
            # Same omission as the two iOS adapters had: the serial is right
            # here and was never forwarded, so every Android line arrived
            # naming no device.
            device_id=udid,
            on_entry=dedup.process,
            process_filter=body.process,
        )
    else:
        adapter = PhysicalDeviceLogAdapter(
            udid=udid,
            device_id=udid,
            on_entry=dedup.process,
            process_filter=body.process,
            match_filter=body.match,
            os_version=controller.wda_client._device_os_versions.get(udid),
        )

    await adapter.start()

    if adapter._error:
        raise HTTPException(status_code=500, detail=adapter._error)

    # Register in both dicts so it appears in list_log_sources
    dev_adapters[udid] = adapter
    request.app.state.source_adapters[adapter.adapter_id] = adapter

    # Apply ingestion filter preset if requested
    preset_applied = None
    filter_applied = None
    purged = 0
    named = {k: v for k, v in (("subsystems", body.subsystems),
                               ("exclude_subsystems", body.exclude_subsystems)) if v is not None}
    if body.preset or named:
        from server.processing.ingestion_filter import PRESETS, build_config

        if body.preset and body.preset not in PRESETS:
            raise HTTPException(
                status_code=422,
                detail=f"Unknown preset: {body.preset!r}. Available: {sorted(PRESETS)}",
            )
        ingestion_filter = request.app.state.ingestion_filter
        # Subsystems named at start (#797), so a capture is narrow from its
        # first line rather than after the chatter has already evicted the
        # lines that matter. Applied as set_log_filter applies them.
        config = build_config(preset=body.preset, **named)
        from server.models import LogSource
        ingestion_filter.update_filter(config, source=LogSource.DEVICE)
        buffer = request.app.state.ring_buffer
        # Reported, not discarded. A purge removes entries the new filter
        # would not admit, from a window already captured; they are then
        # gone without eviction, so no `truncated` flag will ever mention
        # them. The call that did it is the only place that can say so.
        purged = await buffer.purge(lambda e: ingestion_filter.should_admit(e))
        preset_applied = body.preset
        filter_applied = {k: sorted(v) for k, v in named.items()} or None

    result = {
        "status": "started", "udid": udid,
        "adapter_id": adapter.adapter_id,
        "preset_applied": preset_applied,
        "purged": purged,
    }
    if filter_applied:
        result["filter_applied"] = filter_applied
    # iOS only -- the same path starts Android's logcat, which has one form.
    # json: lines carry the os_log subsystem. text: only the library, and
    # subsystem rules -- device-quiet's com.apple.* -- match nothing.
    output_format = getattr(adapter, "output_format", None)
    if output_format is not None:
        result["format"] = output_format
    if output_format == "text":
        result["warnings"] = [TEXT_MODE_WARNING]
    return result


@router.post("/logging/device/stop")
@logged_action("stop_device_logging", category="logs")
async def stop_device_logging(request: Request, body: StopDeviceLogRequest):
    """Stop capturing logs from a physical device."""
    controller = _get_controller(request)

    # Resolve UDID
    try:
        udid = await controller.resolve_udid(body.udid)
    except DeviceError as e:
        raise _handle_device_error(e)

    # Under the same lock as starting; see _logging_lock.
    async with _logging_lock(request, udid):
        return await _stop_device_logging(request, udid)


async def _stop_device_logging(request: Request, udid: str) -> dict[str, Any]:
    dev_adapters: dict = request.app.state.device_log_adapters
    adapter = dev_adapters.get(udid)
    if not adapter:
        raise HTTPException(status_code=404, detail=f"No device logging active for UDID {udid}")

    await adapter.stop()

    # Remove from both dicts
    del dev_adapters[udid]
    request.app.state.source_adapters.pop(adapter.adapter_id, None)

    return {"status": "stopped", "udid": udid}


# ---------------------------------------------------------------------------
# Live preview
# ---------------------------------------------------------------------------


def _get_preview_manager(request: Request):
    """Get the PreviewManager from app state."""
    pm = getattr(request.app.state, "preview_manager", None)
    if pm is None:
        raise HTTPException(status_code=503, detail="Preview manager not initialized")
    return pm


def _get_scrcpy_preview(request: Request):
    """Get the ScrcpyPreview from app state."""
    sp = getattr(request.app.state, "scrcpy_preview", None)
    if sp is None:
        raise HTTPException(status_code=503, detail="Scrcpy preview not initialized")
    return sp


def _added_or_existing(record, opener: object) -> str:
    """`added` when this call opened `record`, `already_active` when it was
    handed one that already existed (#351).

    The manager stamps the opener token of the call that created a record,
    under the lock that guards the insert. Two concurrent starts of one
    simulator -- an agent retrying after a client timeout -- therefore get one
    `added` and one `already_active`. A snapshot of the active set taken here
    before the call could not do that: both snapshots are empty, and the
    second add returns the record the first created after its snapshot.
    """
    return "added" if record.opened_by is opener else "already_active"


def _preview_started(preview, opener: object) -> dict:
    """The response to a single-device iOS `preview_start`."""
    result = {
        "status": _added_or_existing(preview, opener),
        "name": preview.label or preview.name,
        "position": preview.position,
        "platform": "ios",
        "kind": preview.kind,
        "started_at": preview.started_at.isoformat(),
    }
    if preview.kind == "simulator":
        # A reused simulator preview may be OFF AIR -- reattaching after a
        # reboot, or its quern-media restarting -- and "already_active" alone
        # would read as a live stream.
        result["on_air"] = preview.on_air
        if not preview.on_air and preview.off_air_reason:
            result["off_air_reason"] = preview.off_air_reason
    return result


@router.post("/preview/start")
@logged_action("preview_start", category="media")
async def preview_start(request: Request, body: PreviewStartRequest):
    """Start a live preview window for a device.

    - iOS physical devices: CoreMediaIO screen capture over USB
    - Booted iOS simulators: quern-media serves the framebuffer, the preview
      app shows it
    - Android devices (emulator or physical): scrcpy (requires `brew install scrcpy`)

    If a UDID is provided, adds that single device. If omitted, adds all
    available USB iOS devices (not simulators). Multiple devices can be
    previewed independently.

    A device already being previewed answers `already_active` with its
    original `started_at`, not `added` (#351): the preview is reused, not
    restarted, and saying "added" described a start that never happened.
    """
    controller = _get_controller(request)

    if not body.udid and visibility.blind_for():
        # Unnamed, this previews every USB iPhone, held or not, and names
        # them (review).
        raise HTTPException(status_code=403, detail=(
            "name the device to preview (udid): previewing every device is not "
            "available to client keys on a blind server"))

    if body.udid:
        # Resolve UDID and validate
        try:
            udid = await controller.resolve_udid(body.udid)
        except DeviceError as e:
            raise _handle_device_error(e)

        # Android devices → scrcpy
        if controller._is_android(udid):
            sp = _get_scrcpy_preview(request)

            device_name: str | None = None
            try:
                devices = await controller.list_devices()
                for d in devices:
                    if d.udid == udid:
                        device_name = d.name
                        break
            except DeviceError:
                pass

            if not device_name:
                device_name = udid

            try:
                opener = object()
                session = await sp.add(udid, device_name, opener=opener)
                return {
                    "status": _added_or_existing(session, opener),
                    "name": session.name,
                    "serial": session.serial,
                    "platform": "android",
                    "started_at": session.started_at.isoformat(),
                }
            except RuntimeError as e:
                raise HTTPException(status_code=500, detail=str(e))

        pm = _get_preview_manager(request)

        # iOS simulator → quern-media serves its framebuffer as MJPEG on
        # loopback and the preview app opens a window on that stream.
        #
        # The udid goes straight through. The name round-trip below exists
        # because CoreMediaIO matches on a localizedName and has no idea
        # simulators exist; a simulator preview is filed under its udid, so
        # resolving it to a name would only throw the identity away.
        #
        # This route used to refuse simulators with a 400, which left the
        # capability with no way in: `PreviewManager.add` grew simulator
        # support and this is the only HTTP path that reaches it. `preview_stop`
        # never had the matching gate, so stopping a simulator preview was
        # reachable while starting one was not.
        if not controller._is_physical(udid):
            opener = object()
            try:
                preview = await pm.add_booted_simulator(udid, opener=opener)
            except DeviceError as e:
                # `add` enumerates booted simulators through simctl to match
                # the udid, so an unavailable or mid-update Xcode raises here.
                # Uncaught it is a bare 500 with no detail; routed through the
                # shared handler it says which tool failed and why, the same
                # as every other simctl-backed route.
                raise _handle_device_error(e)
            except RuntimeError as e:
                raise HTTPException(status_code=500, detail=str(e))
            return _preview_started(preview, opener)

        # Get device name for the CoreMediaIO match
        device_name = None
        try:
            devices = await controller.list_devices()
            for d in devices:
                if d.udid == udid:
                    device_name = d.name
                    break
        except DeviceError:
            pass

        if not device_name:
            raise HTTPException(
                status_code=404,
                detail=f"Could not resolve device name for UDID {udid}",
            )

        try:
            # `add_capture_device`, not `add`: this branch has already
            # established the device is physical, and `add` would work the
            # kind out again from whatever resolves. A phone CoreMediaIO has
            # not published yet falls through to a booted simulator of the
            # same name there, and default simulator names are device model
            # names -- so the caller asking for their phone silently gets a
            # simulator, with nothing in the response to tell them apart.
            opener = object()
            preview = await pm.add_capture_device(device_name, opener=opener)
            return _preview_started(preview, opener)
        except RuntimeError as e:
            raise HTTPException(status_code=500, detail=str(e))

    else:
        # No UDID — add all available iOS USB devices (existing behavior)
        pm = _get_preview_manager(request)
        try:
            await pm._ensure_process()
        except RuntimeError as e:
            raise HTTPException(status_code=500, detail=str(e))

        added = []
        errors = []
        for dev in pm._available:
            try:
                # Also kind-explicit: this loop is over the capture-device list.
                # The opener token says whether this call opened it, rather
                # than a membership check taken before an await (#351).
                opener = object()
                preview = await pm.add_capture_device(dev.cmio_id, opener=opener)
                added.append({
                    "name": preview.label or preview.name,
                    "position": preview.position,
                    "status": _added_or_existing(preview, opener),
                    "kind": preview.kind,
                    "started_at": preview.started_at.isoformat(),
                })
            except RuntimeError as e:
                errors.append({"name": dev.name, "error": str(e)})

        return {"devices": added, "errors": errors}


@router.post("/preview/stop")
@logged_action("preview_stop", category="media")
async def preview_stop(request: Request, body: PreviewStopRequest):
    """Stop live preview.

    If a UDID is provided, stops only that device's preview (routes to the
    correct manager based on device type). If omitted, stops all previews.
    """
    if body.udid:
        controller = _get_controller(request)
        try:
            udid = await controller.resolve_udid(body.udid)
        except DeviceError as e:
            raise _handle_device_error(e)

        # Android → scrcpy
        if controller._is_android(udid):
            sp = _get_scrcpy_preview(request)
            await sp.remove(udid)
            return {"status": "removed", "serial": udid}

        pm = _get_preview_manager(request)

        # iOS simulator → the udid is the session key, so it goes straight
        # through, exactly as in `preview_start`.
        #
        # Resolving it to a display name throws the identity away, and
        # `PreviewManager.remove` resolves capture devices before labels: with
        # a phone and a simulator of the same name both previewed, the name
        # landed on the phone. That closed the wrong window and returned
        # "removed", while the simulator's window and its `quern-media` stayed
        # up holding the framebuffer subscription.
        #
        # This is also why the simulator path must not touch `list_devices`
        # below — a udid that is already the key needs no lookup, and a
        # `DeviceError` from an unavailable simctl used to 404 it.
        # A phone on the network is physical to the controller, but its
        # preview is a stream filed under this key, not a capture device:
        # resolved to a name below, it matched nothing and answered
        # "removed" with the phone still streaming.
        if pm.active_kind(udid) == "phone":
            try:
                await pm.remove(udid)
            except RuntimeError as e:
                raise HTTPException(status_code=500, detail=str(e))
            return {"status": "removed", "udid": udid, "kind": "phone"}

        if not controller._is_physical(udid):
            try:
                await pm.remove(udid)
            except RuntimeError as e:
                raise HTTPException(status_code=500, detail=str(e))
            return {"status": "removed", "udid": udid, "kind": "simulator"}

        # iOS physical → CoreMediaIO, which matches on a localizedName.
        device_name: str | None = None
        try:
            devices = await controller.list_devices()
            for d in devices:
                if d.udid == udid:
                    device_name = d.name
                    break
        except DeviceError:
            pass

        if not device_name:
            raise HTTPException(
                status_code=404,
                detail=f"Could not resolve device name for UDID {udid}",
            )

        # Caught for the reason `preview_start` catches it: an ambiguous name
        # is a RuntimeError carrying the only instructions the caller can act
        # on, and uncaught it reaches FastAPI as a 500 with no detail at all.
        # `remove_capture_device`, not `remove`: this branch has already
        # established the device is physical, and `remove` falls back to
        # matching an active preview's *label*. A simulator is filed under
        # its udid with its name as that label, so asking to stop a phone's
        # preview closed a same-named simulator's window, tore down its
        # quern-media, and answered {"status": "removed"} -- destroying a
        # session the caller never named and reporting it as the one they
        # asked for.
        try:
            await pm.remove_capture_device(device_name)
        except RuntimeError as e:
            raise HTTPException(status_code=500, detail=str(e))
        return {"status": "removed", "name": device_name, "kind": "device"}

    # No UDID — stop all
    pm = _get_preview_manager(request)
    sp = _get_scrcpy_preview(request)
    # Not if that includes a preview of a device another session holds (#254
    # review): stopping it is interfering, and naming no device was a way
    # around the check. Simulators are filed by udid and Android by serial; a
    # USB iPhone's preview is filed by its name and cannot be tied to a hold.
    from server import device_access

    for key in [*pm.status().get("active", {}), *sp.status().get("active", {})]:
        device_access.check(key)
    await sp.stop()
    return await pm.stop()


@router.get("/preview/status")
async def preview_status(request: Request):
    """Get the current preview state including per-device breakdown.

    `ios.available` lists capture devices and booted simulators, each tagged
    with `kind` (#285). `ios.simulators_error` says why simulators could not
    be listed, so a broken simctl is not reported as none booted.
    `ios.quern_media_built` says whether the simulator preview engine is
    built; when false, the first simulator preview builds it first.
    """
    pm = _get_preview_manager(request)
    sp = _get_scrcpy_preview(request)
    ios_status = pm.status()
    sims, sims_error = await simulator_entries()
    ios_status["available"] = ios_status["available"] + sims
    ios_status["available_count"] = len(ios_status["available"])
    if sims_error is not None:
        ios_status["simulators_error"] = sims_error
    ios_status["quern_media_built"] = media_engine.is_available()
    android_status = sp.status()
    view = visibility.data_view()
    if not view.everything:
        # Blind (#254): devices the caller could preview -- free or its own --
        # and only its own devices' running previews.
        # A USB phone is listed by its capture id and name, not a udid, so
        # whether another key holds it cannot be told: it is not listed --
        # nor, for the same reason, its running preview (review).
        ios_status["available"] = [d for d in ios_status["available"]
                                   if d.get("kind") != "device" and visibility.listed(d.get("id"))]
        ios_status["available_count"] = len(ios_status["available"])
        ios_status.pop("pid", None)
        for status in (ios_status, android_status):
            status["active"] = {k: v for k, v in (status.get("active") or {}).items()
                                if view.allows(k)}
            status["active_count"] = len(status["active"])
            status.pop("pid", None)
    return {
        "ios": ios_status,
        "android": android_status,
    }


@router.get("/preview/devices")
async def preview_devices(request: Request):
    """List what can be previewed: USB iOS devices and booted simulators.

    Each entry carries `kind`, `device` or `simulator`, because a phone and a
    simulator of one model share a name (#285). A simulator's `id` is its
    udid, which `preview_device` takes. `simulators_error` says why
    simulators could not be listed, when they could not.

    If the preview process is running, the capture devices come from its
    cache instantly. Otherwise CoreMediaIO discovery takes ~3s.
    """
    pm = _get_preview_manager(request)
    try:
        result = await pm.list_devices()
    except RuntimeError as e:
        raise HTTPException(status_code=500, detail=str(e))
    sims, sims_error = await simulator_entries()
    # Blind (#254): free devices and the caller's own; never a USB phone,
    # listed by capture id rather than udid, so its holder cannot be told.
    blind = visibility.blind_for()
    result["devices"] = [d for d in result["devices"] + sims
                         if not (blind and d.get("kind") == "device")
                         and visibility.listed(d.get("id"))]
    if sims_error is not None:
        result["simulators_error"] = sims_error
    return result


@router.get("/screenshot/annotated")
@logged_action("screenshot_annotated", category="device.read")
async def screenshot_annotated(
    request: Request,
    udid: str | None = Query(default=None),
    scale: float = Query(default=0.5, ge=0.1, le=1.0),
    quality: int = Query(default=85, ge=1, le=100),
    grid: int | None = Query(
        default=None, ge=0,
        description="Grid spacing in points. Omit=auto, 0=off, N=force",
    ),
):
    """Capture an annotated screenshot with accessibility overlays."""
    controller = _get_controller(request)
    try:
        image_bytes, media_type = await controller.screenshot_annotated(
            udid=udid, scale=scale, quality=quality, grid=grid,
        )
        return Response(content=image_bytes, media_type=media_type)
    except DeviceError as e:
        raise _handle_device_error(e)


# ---------------------------------------------------------------------------
# Screenshot timeline
# ---------------------------------------------------------------------------


@router.post("/screenshot/timeline/start")
@logged_action("start_timeline", category="media")
async def start_timeline(
    request: Request,
    body: dict | None = None,
):
    """Start a screenshot timeline that auto-captures around every UI action."""
    from server.screenshot_timeline import ScreenshotTimeline

    if getattr(request.app.state, "active_timeline", None) is not None:
        raise HTTPException(status_code=409, detail="A timeline is already active")

    body = body or {}
    udid = body.get("udid")
    session_id = body.get("session_id")

    # Resolve active device if no udid provided
    if not udid:
        controller = _get_controller(request)
        try:
            udid = await controller.resolve_udid(None)
        except DeviceError:
            pass

    timeline = ScreenshotTimeline(udid=udid, session_id=session_id)
    request.app.state.active_timeline = timeline
    return {
        "session_id": timeline.session_id,
        "started_at": timeline.started_at.isoformat(),
        "output_dir": str(timeline.output_dir),
        "udid": udid,
    }


@router.post("/screenshot/timeline/stop")
@logged_action("stop_timeline", category="media")
async def stop_timeline(request: Request):
    """Stop the active screenshot timeline and return its manifest."""
    timeline = getattr(request.app.state, "active_timeline", None)
    if timeline is None:
        raise HTTPException(status_code=404, detail="No active timeline")
    # Stopping the holder's timeline is interfering, not watching (#254).
    from server import device_access

    device_access.check(getattr(timeline, "udid", None))
    request.app.state.active_timeline = None
    return timeline.get_manifest()


@router.get("/screenshot/timeline")
async def get_timeline(request: Request):
    """Get the manifest of the active screenshot timeline."""
    timeline = getattr(request.app.state, "active_timeline", None)
    # Blind (#254): the one timeline is the owner's, of whichever device it
    # films; a client sees it only if that is a device its principal holds.
    if timeline is None or not visibility.data_view().allows(getattr(timeline, "udid", None)):
        raise HTTPException(status_code=404, detail="No active timeline")
    return timeline.get_manifest()
