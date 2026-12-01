"""API routes for device pool management."""

import time

from fastapi import APIRouter, HTTPException, Request

from server.api.actions import logged_action
from server.device import platform
from server.device.pool import NotEnoughDevices
from server.models import DeviceError, DeviceType, EnsureDevicesRequest, ResolveDeviceRequest

router = APIRouter(prefix="/api/v1/devices", tags=["device-pool"])


def _get_pool(request: Request):
    """Get the DevicePool from app state."""
    pool = request.app.state.device_pool
    if pool is None:
        raise HTTPException(status_code=503, detail="Device pool not initialized")
    return pool


def _handle_pool_error(e: DeviceError) -> HTTPException:
    """Map a DeviceError to an appropriate HTTPException."""
    msg = str(e)
    if "not found" in msg.lower() or "no device matching" in msg.lower():
        return HTTPException(status_code=404, detail=msg)
    if "did not boot" in msg.lower():
        return HTTPException(status_code=503, detail=msg)
    return HTTPException(status_code=500, detail=f"[{e.tool}] {msg}")


def _platform_error(e: Exception) -> HTTPException:
    """A pick that needs the caller to choose a platform (409, with what
    matched on each side), or a request naming two (400). #582."""
    if isinstance(e, platform.PlatformRefusal):
        return HTTPException(status_code=409, detail=e.detail)
    return HTTPException(status_code=400, detail=str(e))


#: Which platform each listing backend finds devices for.
_LISTED_PLATFORM = {"simctl": "ios", "devicectl": "ios", "usbmux": "ios", "adb": "android"}


def _listing_failed(pool, on_platform: str | None) -> str:
    """The listing failures that bear on a pick on ``on_platform`` (any, when
    None), as "tool: why; ...", or "" when there were none."""
    failures = getattr(pool, "listing_failures", None) or {}
    return "; ".join(f"{tool}: {why}" for tool, why in failures.items()
                     if on_platform is None or _LISTED_PLATFORM.get(tool) == on_platform)


def _parse_device_type(value: str | None) -> DeviceType | None:
    """Convert a string device_type to DeviceType enum, or None."""
    if value is None:
        return None
    try:
        return DeviceType(value)
    except ValueError:
        return None


# Routes
@router.post("/refresh")
@logged_action("refresh_pool", category="device.lifecycle")
async def refresh_pool(request: Request):
    """Refresh pool state from simctl (discover new devices)."""
    pool = _get_pool(request)
    try:
        await pool.refresh()
        devices = await pool.list_devices()
        return {
            "status": "refreshed",
            "device_count": len(devices),
        }
    except DeviceError as e:
        raise _handle_pool_error(e)


@router.post("/resolve")
@logged_action("resolve_device", category="device.lifecycle")
async def resolve_device(request: Request, body: ResolveDeviceRequest):
    """Smart device resolution with criteria matching and auto-boot.

    Returns 200 with device info on success. The resolved device becomes
    the active device for subsequent tool calls.
    Returns 404 if no device matching criteria found.
    Returns 503 if boot failed.
    """
    pool = _get_pool(request)
    start = time.time()
    report: dict = {}
    try:
        udid = await pool.resolve_device(
            udid=body.udid,
            name=body.name,
            os_version=body.os_version,
            device_type=_parse_device_type(body.device_type),
            device_family=body.device_family,
            auto_boot=body.auto_boot,
            requested_platform=body.platform,
            platform_source=body.platform_source,
            report=report,
            # The documented default when no type is given: a simulator,
            # within iOS (#582: an Android pick ignores it).
            default_device_type=DeviceType.SIMULATOR,
        )
        waited = round(time.time() - start, 2)
        device = await pool.get_device_state(udid)
        # A physical iPhone's route, from the listing behind this resolve's
        # pool refresh, at most its 2 s cache old (#826): live state, so it is
        # not kept in the pool file.
        route = (getattr(pool.controller, "last_routes", None) or {}).get(udid)
        return {
            "udid": udid,
            "name": device.name if device else "",
            "state": device.state.value if device else "unknown",
            "os_version": device.os_version if device else "",
            **({"via": route[0], "via_note": route[1]} if route else {}),
            "waited_seconds": waited,
            "active": True,
            **report,
        }
    except (platform.PlatformRefusal, platform.PlatformConflict) as e:
        raise _platform_error(e)
    except DeviceError as e:
        raise _handle_pool_error(e)


@router.post("/ensure")
@logged_action("ensure_devices", category="device.lifecycle")
async def ensure_devices(request: Request, body: EnsureDevicesRequest):
    """Ensure N devices matching criteria are booted and available.

    The first device becomes the active device for subsequent tool calls.
    Returns 200 with device list on success.
    Returns 404 if no device matches, 409 if some do but too few are usable
    (too few, booting, or shut down with auto_boot off).
    Returns 503 if boot failed, or if no device matched while listing devices
    on the platform asked for failed -- "could not tell", not "none".
    """
    pool = _get_pool(request)
    report: dict = {}
    try:
        udids = await pool.ensure_devices(
            count=body.count,
            name=body.name,
            os_version=body.os_version,
            device_type=_parse_device_type(body.device_type),
            device_family=body.device_family,
            auto_boot=body.auto_boot,
            requested_platform=body.platform,
            platform_source=body.platform_source,
            report=report,
            # The documented default when no type is given: a simulator,
            # within iOS (#582: an Android pick ignores it).
            default_device_type=DeviceType.SIMULATOR,
        )
        devices = []
        for udid in udids:
            device = await pool.get_device_state(udid)
            devices.append({
                "udid": udid,
                "name": device.name if device else "",
                "state": device.state.value if device else "unknown",
            })
        return {
            "devices": devices,
            "total_available": len(udids),
            "active_udid": udids[0] if udids else None,
            **report,
        }
    except (platform.PlatformRefusal, platform.PlatformConflict) as e:
        raise _platform_error(e)
    except NotEnoughDevices as e:
        # None match: 404, as resolve's "no device matching" -- unless the
        # listing that found none failed, which is not an answer (review).
        # Some do, but too few or not usable: 409, as a reservation's
        # "asked for N, M free".
        if e.matched == 0 and (failed := _listing_failed(pool, report.get("platform"))):
            raise HTTPException(status_code=503, detail=(
                f"{e} But listing devices failed ({failed}), so they may exist."))
        raise HTTPException(status_code=404 if e.matched == 0 else 409, detail=str(e))
    except DeviceError as e:
        raise _handle_pool_error(e)
