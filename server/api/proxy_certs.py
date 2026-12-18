"""API routes for proxy certificate management and setup guide."""

from __future__ import annotations

import asyncio
import logging
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel

from server import visibility
from server.api.actions import action, logged_action
from server.device.ios.devicectl import canonical_device_id
from server.models import (
    CertInstallRequest,
    CertStatusResponse,
    CertVerifyRequest,
    CertVerifyResponse,
    DeviceCertInstallStatus,
    DeviceCertState,
    DeviceType,
)
from server.proxy import cert_manager
from server.proxy.cert_state import read_cert_state, read_cert_state_for_device
from server.proxy.system_proxy import (
    detect_active_interface,
    get_default_route_device,
)

_logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/proxy", tags=["proxy"])

async def _can_install_cert(controller, udid: str, device_type) -> tuple[bool, str | None]:
    """Whether quern can install a system certificate, and why not if it cannot.

    The question is *rootability*, not device kind, and on Android the two do
    not line up. Measured across #299's matrix: a Google Play emulator is
    `ANDROID_EMULATOR` and cannot be rooted, so the old type test started an
    install that dies partway with `adbd cannot run as root in production
    builds`; a dev-keys emulator reached over TCP was classified
    `ANDROID_DEVICE` and refused, though `adb root` on that very serial
    returns `uid=0(root)`. Four of eight rows wrong, in both directions.

    iOS is unchanged, because there the type *is* the capability: a simulator
    takes a cert through `simctl keychain`, a physical device cannot be
    automated at all.
    """
    if device_type == DeviceType.SIMULATOR:
        return True, None
    if device_type == DeviceType.DEVICE:
        return False, (
            "Automated cert install is not supported for physical iOS "
            "devices. Install the cert manually: Settings > General > "
            "VPN & Device Management > select the mitmproxy profile > "
            "Install. Then enable trust under Settings > General > "
            "About > Certificate Trust Settings."
        )
    if device_type in (DeviceType.ANDROID_EMULATOR, DeviceType.ANDROID_DEVICE):
        rootable = await controller.adb.is_rootable(udid)
        if rootable:
            return True, None
        if rootable is None:
            return False, (
                f"quern could not read the build properties of {udid}, so it "
                "cannot tell whether a certificate can be installed. The "
                "device may still be booting. This is not a refusal on the "
                "merits -- try again once it has settled."
            )
        return False, (
            f"{udid} is not rootable, so a system certificate cannot be "
            "installed on it — this is a property of the build (release-keys, "
            "not debuggable), not of whether it is an emulator. Use a Google "
            "APIs emulator image, or trust the cert at the app level with "
            "networkSecurityConfig. Routing the device through the proxy does "
            "not need a certificate and works either way: POST "
            "/api/v1/proxy/device-proxy-config with apply=true."
        )
    # Unknown kind. Allowed through deliberately, and this is the reachable
    # branch rather than dead code: this gate is an *early, better error*, not
    # the enforcement point. `cert_manager` refuses on its own terms -- it
    # asks `is_rootable` for Android and fails on simctl for iOS -- so
    # refusing here on "I have not listed this device" would invent a
    # restriction out of quern's own ignorance, and break a caller naming a
    # device it knows about before any enumeration has run.
    _logger.debug("Cert eligibility for %s is unknown; deferring to cert_manager", udid)
    return True, None


# ---------------------------------------------------------------------------
# Certificate management
# ---------------------------------------------------------------------------


@router.get("/cert")
async def download_cert(format: str = "cer") -> FileResponse:
    """Download the mitmproxy CA certificate for device installation.

    Args:
        format: "cer" (default) — triggers iOS/Android Install Profile dialog.
                "pem" — raw PEM for scripts, adb, curl, etc.
    """
    cert_path = Path.home() / ".mitmproxy" / "mitmproxy-ca-cert.pem"
    if not cert_path.is_file():
        raise HTTPException(
            status_code=404,
            detail="CA certificate not found. Run mitmproxy once to generate it.",
        )

    if format == "pem":
        return FileResponse(
            path=str(cert_path),
            media_type="application/x-pem-file",
            filename="mitmproxy-ca-cert.pem",
        )
    else:  # "cer" — default, works for iOS and Android
        return FileResponse(
            path=str(cert_path),
            media_type="application/x-x509-ca-cert",
            filename="mitmproxy-ca-cert.cer",
        )


@router.get("/cert/status", response_model=CertStatusResponse)
async def cert_status(request: Request) -> CertStatusResponse:
    """Get certificate installation status for all devices.

    Returns cert file existence, fingerprint, and cached installation state
    for all known devices. Does not perform SQLite verification - use
    POST /cert/verify for ground truth.
    """
    cert_path = cert_manager.get_cert_path()
    cert_exists = cert_path.exists()

    fingerprint = None
    if cert_exists:
        try:
            fingerprint = cert_manager.get_cert_fingerprint(cert_path)
        except Exception as e:
            _logger.warning(f"Failed to get cert fingerprint: {e}")

    # Get cached device cert states from persistent cert-state.json
    device_certs_dict = read_cert_state()

    # Convert to DeviceCertState models
    view = visibility.data_view()
    devices = {
        udid: DeviceCertState(**cert_data)
        for udid, cert_data in device_certs_dict.items()
        if view.allows(udid)                # blind (#254): the caller's devices only
    }

    return CertStatusResponse(
        cert_exists=cert_exists,
        cert_path=str(cert_path),
        fingerprint=fingerprint,
        devices=devices,
    )


@router.post("/cert/verify", response_model=CertVerifyResponse)
@logged_action("verify_cert", category="proxy")
async def verify_cert(request: Request, body: CertVerifyRequest) -> CertVerifyResponse:
    """Verify certificate installation on simulators and physical devices.

    For simulators: queries the SQLite TrustStore database (ground truth).
    For physical devices: checks for successful HTTPS flows through the proxy
    from the device's recorded client IP. If mitmproxy successfully intercepted
    HTTPS traffic, the cert must be installed and trusted.

    Updates persistent cert-state.json with results.

    Args:
        body.udid: Specific device UDID. If None, verifies all matching devices.

    Returns:
        Detailed installation status per device with timestamps.
    """
    controller = request.app.state.device_controller
    if controller is None:
        raise HTTPException(status_code=503, detail="Device controller not initialized")

    # Fetch all devices once to avoid repeated simctl calls
    try:
        all_devices = await controller.list_devices()
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to list devices: {e}")

    device_map = {d.udid: d for d in all_devices}

    # Filter devices by state and device_type before determining UDIDs
    filtered_devices = all_devices
    if body.state:
        filtered_devices = [d for d in filtered_devices if d.state.value == body.state]
    if body.device_type:
        from server.models import DeviceType as DT
        try:
            dt = DT(body.device_type)
            filtered_devices = [d for d in filtered_devices if d.device_type == dt]
        except ValueError:
            pass

    # Determine which devices to verify
    if body.udid:
        udids = [body.udid]
    else:
        udids = [d.udid for d in filtered_devices]

    if not udids:
        raise HTTPException(status_code=400, detail="No devices found")

    # Get cert fingerprint for truststore status checks
    cert_path = cert_manager.get_cert_path()
    fingerprint = None
    if cert_path.exists():
        try:
            fingerprint = cert_manager.get_cert_fingerprint(cert_path)
        except Exception:
            pass

    # Get flow store for physical device verification
    flow_store = getattr(request.app.state, "flow_store", None)

    # Verify each device
    device_statuses = []
    erased_devices = []
    for udid in udids:
        try:
            device_info = device_map.get(udid)
            is_physical = (
                device_info and device_info.device_type == DeviceType.DEVICE
            )
            name = device_info.name if device_info else "Unknown Device"

            if is_physical:
                # Physical device: verify via proxy flow store
                status_entry = await _verify_physical_device(
                    udid, name, fingerprint, flow_store,
                )
            else:
                # Simulator: existing TrustStore SQLite check
                status_entry = await _verify_simulator(
                    controller, udid, name, fingerprint, erased_devices,
                )

            device_statuses.append(status_entry)
        except Exception as e:
            _logger.warning(f"Failed to verify cert for {udid}: {e}")
            dev = device_map.get(udid)
            device_statuses.append(
                DeviceCertInstallStatus(
                    udid=udid,
                    name=dev.name if dev else "Unknown Device",
                    cert_installed=False,
                    fingerprint=None,
                    verified_at=datetime.now(UTC).isoformat(),
                    status="error",
                )
            )

    # All verified successfully if all devices have cert installed
    all_verified = all(status.cert_installed for status in device_statuses)

    return CertVerifyResponse(
        verified=all_verified,
        devices=device_statuses,
        erased_devices=erased_devices,
    )


async def _verify_simulator(
    controller,
    udid: str,
    name: str,
    fingerprint: str | None,
    erased_devices: list[str],
) -> DeviceCertInstallStatus:
    """Verify cert on a simulator via TrustStore SQLite query."""
    prev_state = read_cert_state_for_device(udid)
    was_installed = prev_state.get("cert_installed", False) if prev_state else False

    cert_state = await cert_manager.get_device_cert_state(
        controller, udid, device_name=name,
    )

    if fingerprint:
        status = cert_manager.check_truststore_status(udid, fingerprint)
    else:
        status = "not_installed"

    if was_installed and not cert_state.cert_installed:
        erased_devices.append(udid)

    return DeviceCertInstallStatus(
        udid=udid,
        name=cert_state.name,
        cert_installed=cert_state.cert_installed,
        fingerprint=cert_state.fingerprint,
        verified_at=cert_state.verified_at or datetime.now(UTC).isoformat(),
        status=status,
    )


async def _verify_physical_device(
    udid: str,
    name: str,
    fingerprint: str | None,
    flow_store,
) -> DeviceCertInstallStatus:
    """Verify cert on a physical device by checking for successful HTTPS flows.

    If the device has a recorded client_ip in cert-state.json, queries the
    flow store for successful HTTPS flows from that IP. A successful TLS
    interception proves the cert is installed and trusted.
    """
    from server.models import FlowQueryParams
    from server.proxy.cert_state import update_cert_state

    now = datetime.now(UTC).isoformat()
    cert_state = read_cert_state_for_device(udid) or {}

    wifi_configs: dict = cert_state.get("wifi_proxy_configs") or {}
    has_proxy_config = bool(wifi_configs)
    device_client_ip = None
    for cfg in wifi_configs.values():
        if cfg.get("client_ip"):
            device_client_ip = cfg["client_ip"]
            break

    # No proxy configured at all
    if not has_proxy_config:
        return DeviceCertInstallStatus(
            udid=udid,
            name=name,
            cert_installed=False,
            fingerprint=None,
            verified_at=now,
            status="proxy_not_configured",
        )

    # Proxy configured but no client IP recorded
    if not device_client_ip:
        return DeviceCertInstallStatus(
            udid=udid,
            name=name,
            cert_installed=cert_state.get("cert_installed", False),
            fingerprint=cert_state.get("fingerprint"),
            verified_at=now,
            status="unverified_no_client_ip",
        )

    # No flow store available (proxy not running)
    if flow_store is None:
        return DeviceCertInstallStatus(
            udid=udid,
            name=name,
            cert_installed=cert_state.get("cert_installed", False),
            fingerprint=cert_state.get("fingerprint"),
            verified_at=now,
            status="unverified_proxy_not_running",
        )

    # Query flow store for successful flows from this device's IP
    params = FlowQueryParams(
        client_ip=device_client_ip,
        has_error=False,
        limit=20,
    )
    flows, _total = await flow_store.query(params)

    # Check for any successful HTTPS flow (TLS interception worked)
    has_https_flow = any(f.tls is not None for f in flows)

    if has_https_flow:
        # Cert verified — update persistent state
        # Only the three fields this verification established. `cert_state` was
        # read before `flow_store.query` awaited, so writing it back whole
        # restores a snapshot taken before the await -- and a
        # `record_device_proxy_config` landing in that window loses its SSID.
        # `update_cert_state` merges, so naming less is both safer and enough.
        update_cert_state(udid, {
            "cert_installed": True,
            "fingerprint": fingerprint,
            "verified_at": now,
        })

        return DeviceCertInstallStatus(
            udid=udid,
            name=name,
            cert_installed=True,
            fingerprint=fingerprint,
            verified_at=now,
            status="verified_via_traffic",
        )

    # Proxy configured, client IP known, but no HTTPS flows yet. Two opposite
    # situations look like this (#150): a phone that is set up and idle, where
    # waiting is right, and a phone told to use an address this Mac no longer
    # has, which sends nothing because the proxy is unreachable and needs
    # reconfiguring. The recorded address against this Mac's current ones tells
    # them apart; a lookup that could not run claims nothing.
    status = "unverified_no_traffic"
    if await _proxy_address_is_stale(wifi_configs):
        status = "unverified_proxy_address_stale"
    return DeviceCertInstallStatus(
        udid=udid,
        name=name,
        cert_installed=cert_state.get("cert_installed", False),
        fingerprint=cert_state.get("fingerprint"),
        verified_at=now,
        status=status,
    )


async def _proxy_address_is_stale(wifi_configs: dict) -> bool:
    """True only when every recorded proxy address is known not to be this Mac's.

    The same rule as `wifi_proxy_stale` in proxy_status. False when the Mac's
    addresses could not be read: "stale" sends the reader to reconfigure the
    phone, and that advice needs evidence.
    """
    from server.lifecycle.state import detect_current_ssid, detect_local_ip, interface_ips
    from server.proxy.cert_state import active_proxy_network

    host_ips = await asyncio.to_thread(interface_ips)
    if not host_ips:
        return False
    current_ssid, local_ip = await asyncio.gather(
        asyncio.to_thread(detect_current_ssid),
        asyncio.to_thread(detect_local_ip),
    )
    return active_proxy_network(
        wifi_configs, host_ips=host_ips,
        current_ssid=current_ssid, local_ip=local_ip,
    ) is None


@router.post("/cert/install")
async def install_cert(
    request: Request, body: CertInstallRequest | None = None,
) -> dict:
    """Install the mitmproxy CA certificate on eligible devices.

    Eligibility is *rootability* on Android and device kind on iOS, not
    "simulators and emulators" -- a Google Play emulator cannot take a system
    cert and a rootable phone can (#299).

    Idempotent - skips devices that already have the cert installed
    unless force=True.

    Eligibility is *rootability* on Android and device kind on iOS (#299).
    Physical iOS is excluded — its flow is manual, via Settings > VPN &
    Device Management. Android is not excluded by kind: a Google Play
    emulator cannot take a system cert and a rootable phone can, so the
    question asked is whether `adb root` will work, not what the device is.

    Resolution order when no UDID is supplied:
        1. Active device (set via resolve_device) → install on it.
        2. Otherwise → install on every booted device that is eligible,
           naming the ones that are not and why.

    Args:
        body.udid: Specific device UDID. If None, follows the resolution
            order above.
        body.force: Force reinstall even if already present.

    Returns:
        Installation results per device.
    """
    if body is None:
        body = CertInstallRequest()

    controller = request.app.state.device_controller
    if controller is None:
        raise HTTPException(status_code=503, detail="Device controller not initialized")

    # Fetch all devices once to avoid repeated simctl calls
    try:
        all_devices = await controller.list_devices()
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to list devices: {e}")

    device_name_map = {d.udid: d.name for d in all_devices}
    device_type_map = {d.udid: d.device_type for d in all_devices}

    # Resolution order: explicit UDID → active device → all booted installable.
    target_udid: str | None = body.udid
    if target_udid is None:
        active = getattr(controller, "_active_udid", None)
        if active is not None:
            target_udid = active

    # Determine which devices to install on
    if target_udid is not None:
        # Single target — if we know its type and it's not installable, refuse
        # early with a clear message rather than letting it fall into a cryptic
        # simctl "Invalid device" error.
        # `.get()` yields None for a udid quern has never listed, and the
        # gate used to be skipped entirely in that case -- so an unknown or
        # non-canonically-spelled udid went straight to the install it should
        # have been refused. The unknown branch inside `_can_install_cert`
        # existed for this and was unreachable from here.
        # Two sources, because the map only holds what the last enumeration
        # saw: a caller naming a device by a spelling `list_devices` did not
        # return still deserves the better error. `isinstance` guards the
        # second, so a mock or a junk value cannot pose as a device kind.
        target_type = device_type_map.get(target_udid)
        if target_type is None:
            cached = controller._device_type(target_udid)
            if isinstance(cached, DeviceType):
                target_type = cached
        ok, guidance = await _can_install_cert(controller, target_udid, target_type)
        if not ok:
            raise HTTPException(status_code=400, detail=guidance)
        # Installing a CA changes the device: refused when another session
        # holds it (#254). This route picks its own target -- the active device
        # when none is named -- and never calls resolve_udid, so it checks here.
        from server import device_access

        device_access.check(target_udid)
        udids = [target_udid]
        # Named on both paths so the response shape does not depend on which
        # one ran: a single explicit target skips nothing by construction.
        skipped = []
    else:
        from server.models import DeviceState

        # Rootability is a per-device probe, so the batch asks each booted
        # candidate rather than filtering on type. One `getprop` each, and
        # only for devices that are already booted.
        udids = []
        skipped: list[str] = []
        from server import device_access

        for d in all_devices:
            if d.state != DeviceState.BOOTED:
                continue
            # Never onto a device another session holds (#254): skipped, and
            # said so, rather than a CA landing on someone else's simulator.
            if why := device_access.why_not(d.udid):
                skipped.append(f"{d.udid}: {why}")
                continue
            ok, why = await _can_install_cert(controller, d.udid, d.device_type)
            if ok:
                udids.append(d.udid)
            elif why:
                skipped.append(f"{d.udid}: {why}")

    if not udids:
        # Says which devices were considered and why each was passed over,
        # rather than asserting a category. "No booted simulators or Android
        # emulators found" was false the moment eligibility stopped following
        # device kind: a booted Google Play emulator is an Android emulator
        # and is still refused, and a rootable phone is now eligible though
        # the old text called physical devices ineligible. The per-device
        # reason also carries the retry guidance for a device still booting,
        # which the batch loop used to discard.
        detail = "No eligible devices to install on."
        if skipped:
            detail += " Considered:\n" + "\n".join(f"  - {s}" for s in skipped)
        else:
            detail += " No booted devices were found at all."
        raise HTTPException(status_code=400, detail=detail)

    # Install on each device.
    #
    # One action entry per device rather than per call: this can touch several
    # at once, and a trace joins on a single resolved udid. An entry naming
    # three devices would not join to any of them.
    results = []
    for udid in udids:
        with action("install_proxy_cert", category="proxy") as act:
            act.udid = udid
            try:
                name = device_name_map.get(udid, "Unknown Device")
                act.detail = name
                was_installed = await cert_manager.install_cert(
                    controller, udid, force=body.force, device_name=name,
                )
                # Already-installed is a real outcome worth telling apart in a
                # trace: it is the difference between "this call changed the
                # device" and "this call did nothing", and both return success.
                if not was_installed:
                    act.detail += ", already installed"
                results.append({
                    "udid": udid,
                    "status": "installed" if was_installed else "already_installed",
                    "success": True,
                })
            except Exception as e:
                # Not re-raised: the other devices still get their turn. The
                # action entry is what records that this one did not.
                act.outcome = "failed"
                act.detail = f"{act.detail}: {e}" if act.detail else str(e)
                results.append({
                    "udid": udid,
                    "status": "failed",
                    "success": False,
                    "error": str(e),
                })

    # Decryption of a simulator that now trusts the CA starts here, not at
    # the next periodic check and without restarting the proxy (#354).
    if any(r["success"] for r in results):
        from server.proxy import sim_tls
        await sim_tls.refresh_after(request.app, "installing the CA")

    success_count = sum(1 for r in results if r["success"])
    return {
        "total": len(results),
        "succeeded": success_count,
        "failed": len(results) - success_count,
        "devices": results,
        #: Booted devices the batch passed over, and why. Computed and then
        #: dropped unless *nothing* was eligible, so a mixed batch -- one
        #: simulator installed, one non-rootable phone skipped -- reported
        #: unqualified success and the caller had no way to learn a device had
        #: been left out. The docstring promised this; only the empty case
        #: delivered it. Empty list rather than absent, so a caller can read
        #: it without knowing which path ran.
        "skipped": skipped,
    }


# ---------------------------------------------------------------------------
# Device proxy config tracking
# ---------------------------------------------------------------------------


class RecordDeviceProxyRequest(BaseModel):
    udid: str
    #: Optional on Android, where quern reads it from the device. Still
    #: required in practice on iOS, where a human is doing the configuring and
    #: is looking at the screen anyway.
    ssid: str | None = None
    #: The device's own LAN address. Optional for the same reason: on Android
    #: `ip route get` answers it, and a human typing it is what makes Android
    #: flows unattributable (#262).
    client_ip: str | None = None
    #: Apply the proxy to the device, not merely record that someone else did.
    #: Android only -- quern can write the setting over adb. On iOS this is
    #: refused rather than silently ignored, because a caller that asked for
    #: the device to be configured and got a 200 would reasonably believe it
    #: was.
    apply: bool = False
    #: Unset the device's proxy and forget every config recorded for it. The
    #: half #265 records as missing entirely: the setting lives in the global
    #: settings provider and survives reboots, so without this it is the
    #: device's configuration until something else changes it -- and a device
    #: pointed at a proxy that is no longer listening has no working network
    #: at all. Android only, and refused alongside `apply`.
    clear: bool = False
    #: With `clear`: false removes the proxy outright rather than putting back
    #: the one quern recorded from before its apply, and drops that record
    #: (#654) -- a reset to a known state, for a device whose history quern
    #: cannot vouch for (a shared or remote one). Refused without `clear`.
    restore: bool = True


def _bound_loopback_only(adapter) -> bool:
    """Whether the proxy listens only on loopback.

    `listen_host` is caller-reconfigurable (`POST /proxy/config`), and a proxy
    rebound to 127.0.0.1 is reachable from the Mac and from no device at all.
    Without this the response reports `applied: true` and a field named
    `proxy_reachable_at` for an address nothing on the network can use.
    """
    host = getattr(adapter, "listen_host", None) if adapter else None
    return host in ("127.0.0.1", "localhost", "::1")


def _reattach_hint(
    reattached: bool | None, *, cleared: bool = False, networked: bool = False,
    verified: bool | None = True, restored: str | None = None,
) -> str | None:
    """What to do when the bounce did not bring the network back.

    Measured on a physical Pixel 3 XL: `svc wifi disable/enable` sometimes
    reassociates and sometimes leaves the interface NO-CARRIER indefinitely --
    not reattached within 60s, where the wait in `reattach_network` is 10s.
    The setting is still written and survives a reboot, so the device is
    configured but not yet capturing, and it has no working network until it
    rejoins. Saying so is the difference between a caller that fixes it and
    one that reports the proxy as broken.

    For a clear, `verified` is the clear's read-back and `restored` the proxy
    it put back, if any: "unset" and "go direct" are said only when the device
    confirmed it and nothing was put back (CodeRabbit on #744).
    """
    if reattached is not False:
        return None
    rejoin = ("which also drops this adb connection, so it has to be connected "
              "again afterwards")
    if cleared:
        # No "call clear" here: that is what just happened, and advising it
        # again would send a caller round a loop that cannot help.
        if verified is True:
            done = (f"The device's previous proxy, {restored}, is back" if restored
                    else "quern's proxy is unset")
        else:
            # An unconfirmed clear stays for the release to retry; saying
            # "unset" would claim what the device did not confirm.
            done = ((f"quern put the device's previous proxy, {restored}, back"
                     if restored else "quern cleared its proxy")
                    + ", but the device did not confirm it: read its proxy again "
                    "before relying on it")
        if networked:
            # See below: nothing was attempted, on purpose (#741).
            # Where new connections go is said only for a confirmed clear: an
            # unconfirmed one may have left quern's proxy in place (CodeRabbit
            # on #744).
            if verified is not True:
                where = ("Until it is confirmed, traffic may still reach quern's proxy; "
                         "a rejoin of Wi-Fi does not settle that, and")
                return (
                    f"{done}. quern did not bounce Wi-Fi: adb reaches this device over "
                    "the network, and the bounce would cut that connection. "
                    f"{where} would drop this adb connection too."
                )
            where = (f"New connections may already use {restored}; if traffic still "
                     "reaches quern's proxy, it moves" if restored else
                     "New connections may already go direct; if traffic still "
                     "reaches the proxy, it stops")
            return (
                f"{done}. quern did not bounce Wi-Fi: adb reaches this device over "
                "the network, and the bounce would cut that connection. "
                f"{where} once the device rejoins Wi-Fi, {rejoin}."
            )
        return (
            f"{done}, and the Wi-Fi bounce did not bring the network back. "
            "Reconnect the device (Settings > Wi-Fi, tap the network) to restore it."
        )
    if networked:
        # A different fact entirely from "the bounce failed": nothing was
        # attempted, on purpose. Telling this caller to retry would invite
        # them to strand the device by hand.
        #
        # And not "takes effect the next time it attaches" (#741): that was
        # a guess stated as fact. A Pixel 3 XL on Android 10, over adb on
        # Wi-Fi, sent its traffic through the proxy at once with no
        # reconnect, where the measurement behind the bounce (#265) saw none
        # until the network re-attached. Which one a device does is not
        # known here, so the caller is told how to find out.
        return (
            "The setting is written, but quern did not bounce Wi-Fi: adb reaches "
            "this device over the network, and the bounce would cut that "
            "connection. It may already be in effect -- on some devices it is at "
            "once -- so look for flows from this device. If none arrive, it takes "
            f"effect once the device rejoins Wi-Fi, {rejoin}."
        )
    return (
        "The Wi-Fi bounce did not bring the network back. The setting is "
        "written and will take effect when the device rejoins. Reconnect it "
        "(Settings > Wi-Fi, tap the network), or POST again with clear=true "
        "to unset the proxy."
    )


async def _read_device_proxy(controller, udid: str) -> tuple[str | None, bool]:
    """The device's current proxy, and whether the read actually happened.

    Two facts, because `None` alone conflates them: a device with no proxy set
    and a device that could not be asked look identical, and on the clear path
    the first is success while the second is no evidence at all. A read-back
    failure is not worth failing the write over -- the write already
    succeeded -- but it must not be allowed to masquerade as confirmation.
    """
    try:
        return await _proxy_in_effect(controller, udid), True
    except Exception:
        _logger.debug("Could not read back the proxy on %s", udid, exc_info=True)
        return None, False


async def _proxy_in_effect(controller, udid: str, *, strict: bool = False) -> str | None:
    """The proxy the device actually uses: Android's own copy where it keeps
    one, else the `http_proxy` row (#652).

    The row alone is not the answer. After a plain delete it read null on an
    Android 10 phone that went on using the old proxy, so a clear checked
    against the row reported success on a device still routed to quern. A
    proxy set by device policy lives only in the copy, so this is also what
    a restore has to capture (#645). Raises when either read fails."""
    row, keeps_copy, in_use = await _proxy_state(controller, udid, strict=strict)
    return in_use if keeps_copy else row


async def _proxy_state(controller, udid: str, *, strict: bool = False) -> tuple:
    """The `http_proxy` row and Android's copy, as read: what a failed write
    compares to tell whether it changed anything, since the copy follows the
    row a moment later (review)."""
    row = await controller.adb.get_http_proxy(udid, strict=strict)
    keeps_copy, in_use = await controller.adb.get_proxy_in_use(udid)
    return row, keeps_copy, in_use


def _quern_addresses(udid: str, ours: str) -> set[str]:
    """The proxy addresses that are quern's on this device: the one it is about
    to write, those its record says it applied, and those its per-network
    configs name -- an older Mac address or proxy port (#645 review). A device
    holding one of them is still on quern's proxy, not one of its own."""
    from server.proxy.cert_state import quern_addresses_applied, read_cert_state_for_device

    configs = (read_cert_state_for_device(udid) or {}).get("wifi_proxy_configs") or {}
    return {ours, *quern_addresses_applied(udid),
            *(f"{c.get('proxy_host')}:{c.get('proxy_port')}"
              for c in configs.values() if isinstance(c, dict))}


async def _note_proxy_before_quern(
    controller, udid: str, ours: str,
) -> tuple[str | None, dict | None, str | None]:
    """Record the device's proxy as it is before quern's apply, so clearing puts
    it back rather than deleting it (#645). Returns what will be restored, the
    record as it was before this call (so a failed write that left the device
    untouched can put it back), and the row and copy as the device read them.

    The device is always asked: a record outlives changes quern did not make
    -- an admin setting a lab proxy after an apply nothing cleared -- and
    trusting it would delete that proxy at the next clear (review). Only a
    device still on a quern address keeps the earlier record: that value is
    quern's own, and putting it back would leave the device routed to a proxy
    that stops with quern, the #582 failure.

    Raises when the device cannot be read: "nothing was set" is what decides
    that a later clear deletes the setting, so it is never assumed."""
    from server.proxy.cert_state import proxy_record, record_proxy_before_quern

    state = await _proxy_state(controller, udid, strict=True)
    read = state[2] if state[1] else state[0]
    prior = proxy_record(canonical_device_id(udid))
    previous = read
    if read in _quern_addresses(udid, ours):
        previous = prior.get("value") if prior else None
    try:
        # Written even when the earlier value stands, to add `ours` to the
        # addresses the record knows are quern's; it is no longer `restored`.
        record_proxy_before_quern(canonical_device_id(udid), previous, applying=ours)
    except OSError as e:
        raise _RecordFailed(e) from e
    return previous, prior, state


async def _after_a_failed_write(
    request: Request, controller, udid: str, *, untouched: bool, tracked: bool,
    prior: dict | None, previous: str | None,
) -> None:
    """Put things right after a proxy write adb reported as failed. Never raises.

    Untouched, and no live record before this apply: nothing of quern's is on
    the device, so the record goes back to how it was and the hold is not
    kept. With a live record the device may still be on an earlier apply's
    proxy, so both stay (CodeRabbit).

    Possibly landed: if a release ended the hold while the write was in
    flight, it restored the device before the write landed, so the late write
    is undone here with the value this apply read (CodeRabbit). The record
    still holds that value, so a failed undo leaves a clear able to finish it."""
    from server.proxy.cert_state import put_proxy_record

    key = canonical_device_id(udid)
    live_before = prior is not None and not prior.get("restored")
    try:
        if untouched:
            if not live_before:
                if tracked:
                    _track_device_proxy(request, udid, applied=False)
                put_proxy_record(key, prior)
            return
        if tracked and not _hold_still_current(request, udid):
            cleared = await clear_device_proxy(controller, udid, previous=previous)
            if cleared["proxy_verified"] is True:
                holds = getattr(request.app.state, "device_proxy_holds", None) or {}
                holds.pop(key, None)
    except Exception:  # noqa: BLE001 -- the caller is already reporting the failure
        _logger.warning("Could not tidy up after a failed proxy write on %s", udid,
                        exc_info=True)


class _RecordFailed(Exception):
    """The device was read, but what it held could not be written down."""


class _Recorded:
    """The default of `clear_device_proxy`'s `previous`: put back what the
    record says, as opposed to a value the caller read itself (None among
    them, meaning "delete")."""


_RECORDED = _Recorded()


#: One clear or reset at a time per device (#654): a clear that read the old
#: proxy and paused while writing it back could otherwise land after a reset
#: had removed it and reported no proxy (CodeRabbit).
_proxy_locks: dict[str, asyncio.Lock] = {}


async def clear_device_proxy(controller: Any, udid: str,
                             previous: str | None | _Recorded = _RECORDED, *,
                             discard: bool = False) -> dict:
    """Undo quern's proxy on an Android device; see `_clear_device_proxy`.
    Serialised per device: the read of the record, the write and the
    read-back of one clear or reset never interleave with another's."""
    lock = _proxy_locks.setdefault(canonical_device_id(udid), asyncio.Lock())
    async with lock:
        return await _clear_device_proxy(controller, udid, previous, discard=discard)


async def _clear_device_proxy(controller: Any, udid: str,
                              previous: str | None | _Recorded = _RECORDED, *,
                              discard: bool = False) -> dict:
    """Undo quern's proxy on an Android device: put back the setting it had
    before quern's apply, or delete it when it had none (#645); then forget the
    per-network records, re-attach its network and read the setting back.
    Raises when the write itself fails; what follows it is reported, not
    raised. Shared by the route's `clear` and by a session's release (#582).

    `previous` is the value to put back, when the caller read it itself: an
    apply whose hold ended under it, whose release may already have restored
    the device and dropped the record (review). Otherwise the record says.

    `discard` removes the proxy outright instead (#654), and drops the record
    once the removal is written -- read back or not, since a later release
    would otherwise put the old proxy back after a reset. The answer's
    `discarded_proxy` is the recorded value that was not put back."""
    from server.proxy.cert_state import (
        blank_proxy_before_quern,
        forget_device_proxy_configs,
        forget_proxy_before_quern,
        mark_proxy_restored,
        proxy_record,
    )

    discarded = None
    if discard:
        prior = proxy_record(canonical_device_id(udid))
        discarded = (prior or {}).get("value")
        previous = None
        if prior is not None:
            # Before the write, not only after: a write that raises (Android
            # not seen to empty its copy) left the record, and the hold's
            # release then put back the proxy this reset threw away (review).
            # The value goes, under every spelling; quern's addresses stay,
            # since its proxy may still be on the device if the write never
            # landed.
            blank_proxy_before_quern(canonical_device_id(udid))
    elif isinstance(previous, _Recorded):
        record = proxy_record(canonical_device_id(udid)) or {}
        previous = record.get("value")
        if record.get("restored"):
            current, read_ok = await _read_device_proxy(controller, udid)
            if read_ok and current == previous:
                # Put back by an earlier clear and unchanged since: nothing of
                # quern's is on the device to undo, so it is not written again
                # or bounced -- a bounce sends a few requests to the old proxy
                # (#652).
                return {"forgot_ssids": forget_device_proxy_configs(canonical_device_id(udid)),
                        "network_reattached": None, "device_proxy": current,
                        "restored_proxy": previous, "proxy_verified": True}
    if previous:
        await controller.adb.put_http_proxy(udid, previous)
    else:
        await controller.adb.clear_http_proxy(udid)
    if discard:
        forget_proxy_before_quern(canonical_device_id(udid))
    forgotten = forget_device_proxy_configs(canonical_device_id(udid))
    reattached = await controller.adb.reattach_network(udid)
    cleared_proxy, cleared_ok = await _read_device_proxy(controller, udid)
    verified = (cleared_proxy == previous) if cleared_ok else None
    if verified is True and not discard:
        # Only once the device says so: a restore that did not take, or could
        # not be read back, keeps the record live for the retry -- without it
        # the retry would delete the proxy just put back (review).
        mark_proxy_restored(canonical_device_id(udid))
    return {"forgot_ssids": forgotten, "network_reattached": reattached,
            "device_proxy": cleared_proxy, "restored_proxy": previous,
            "proxy_verified": verified,
            **({"discarded_proxy": discarded} if discard else {})}


async def _https_readiness(controller, udid: str) -> dict:
    """Whether an Android device routed through the proxy trusts its CA, and
    what to do when it does not (#582). A routed device that does not trust
    it fails every HTTPS request, which nothing else said -- the agent learned
    from requests failing. Warned, not refused: plain HTTP is captured either
    way, and routing is what a CA install needs first (mitm.it is served by
    the proxy).

    ``ca_trusted`` is None whenever quern cannot know: a build it cannot root
    keeps a user-installed CA where adb cannot read it."""
    try:
        rootable = await controller.adb.is_rootable(udid)
    except Exception:
        # The apply succeeded; a check that could not run is "unknown".
        _logger.debug("Could not tell whether %s is rootable", udid, exc_info=True)
        rootable = None
    ca_install = {True: "automatic", False: "manual"}.get(rootable, "unknown")
    trusted: bool | None = None
    if rootable:
        try:
            cert = cert_manager.get_cert_path()
            name = f"{await controller.adb._get_cert_hash(cert)}.0"
            trusted = await controller.adb.system_cert_state(udid, name)
        except Exception:
            _logger.debug("Could not check the CA on %s", udid, exc_info=True)
    if trusted:
        note = None
    elif ca_install == "automatic":
        note = (
            f"quern's CA is not in {udid}'s system store, so HTTPS fails for apps that "
            "do not trust user certificates" if trusted is False
            else f"Could not check whether {udid} trusts quern's CA") + (
            ". Its build is rootable, so install_proxy_cert installs it. On API 34 "
            "and later the install is held in memory and does not survive a reboot: "
            "check again after one.")
    elif ca_install == "manual":
        # The bundled CA first (#741): nothing on the device and no screen
        # lock. It is what made a real session work, on a Pixel 3 XL, where
        # the user-certificate route below needed both.
        note = (
            f"{udid}'s build cannot be rooted, so quern cannot put its CA in the "
            "system store, and HTTPS from apps that do not trust it fails. For your "
            "own app, the simplest fix needs nothing on the device: in a debug-only "
            "source set, add quern's CA as res/raw/quern_ca.pem (GET "
            "/api/v1/proxy/cert?format=pem, no key needed), a network security config "
            "(network_security_config.xml) whose trust-anchors are system and "
            "@raw/quern_ca, and a debug AndroidManifest.xml that points at it; then "
            "rebuild and install over the old build. Release builds never trust it, "
            "and an app that pins certificates still fails. Or install the CA as a "
            "user certificate in the device's Settings (it needs a screen lock) and "
            "trust user certificates in the config. Other apps' HTTPS cannot be "
            "decrypted on this device; a Google APIs emulator image can be rooted. "
            "Plain HTTP is captured either way.")
    else:
        note = (
            f"Could not read {udid}'s build properties, so whether it can trust "
            "quern's CA is unknown. It may still be booting: check again.")
    return {"ca_install": ca_install, "ca_trusted": trusted, "note": note}


def _hold_still_current(request: Request, udid: str) -> bool:
    """Whether the session recorded for `udid` still holds it, in the same
    opening."""
    holds = getattr(request.app.state, "device_proxy_holds", None) or {}
    record = holds.get(canonical_device_id(udid))
    registry = getattr(request.app.state, "sessions", None)
    if record is None or registry is None:
        return False
    held = registry.holder_of(canonical_device_id(udid))
    return held is not None and (held.session.id, getattr(held.session, "opened_at", None)) \
        == tuple(record[:2])


def _track_device_proxy(request: Request, udid: str, applied: bool) -> bool:
    """Who applied a device's proxy, so it is cleared when their hold on the
    device ends (#582): left behind, the next holder inherited a proxied
    device, which loses its network if the proxy stops. Recorded only for a
    session that holds the device -- one applied without a hold (an owner's
    script) is left alone, as it always was. A clear, or an apply by anyone
    else, ends the record."""
    holds = getattr(request.app.state, "device_proxy_holds", None)
    if holds is None:
        holds = request.app.state.device_proxy_holds = {}
    key = canonical_device_id(udid)
    holds.pop(key, None)
    if not applied:
        return False
    caller = visibility.current_caller()
    registry = getattr(request.app.state, "sessions", None)
    held = registry.holder_of(key) if registry is not None and caller.session else None
    if held is not None and held.session.id == caller.session:
        # The session, its opening, and failed clear attempts at its release.
        holds[key] = (held.session.id, getattr(held.session, "opened_at", None), 0)
        return True
    return False


@router.post("/device-proxy-config")
@logged_action("record_device_proxy_config_endpoint", category="proxy")
async def record_device_proxy_config_endpoint(
    body: RecordDeviceProxyRequest,
    request: Request,
) -> dict:
    """Record the Wi-Fi proxy address that was configured on a physical device.

    Derives proxy_host by finding the Mac interface on the same /24 subnet as
    the device's client_ip. Falls back to detect_local_ip if client_ip is not
    provided. Call this after completing Wi-Fi proxy setup in device Settings.
    """
    from server.lifecycle.state import detect_host_ip_for_subnet, detect_local_ip
    from server.proxy.cert_state import record_device_proxy_config

    controller = request.app.state.device_controller
    is_android = controller._is_android(body.udid)

    if body.apply and body.clear:
        raise HTTPException(
            status_code=400,
            detail="apply and clear are opposites; pass one or neither.",
        )
    if not body.restore and not body.clear:
        # Said rather than ignored: restore only says what a clear does.
        raise HTTPException(
            status_code=400,
            detail="restore=false is for clear=true: it removes the proxy outright "
                   "instead of putting back the one from before quern's apply.",
        )

    if body.clear and not is_android:
        raise HTTPException(
            status_code=400,
            detail=(
                "clear is only supported on Android. On iOS the Wi-Fi proxy is "
                "removed by hand in Settings."
            ),
        )

    if body.clear:
        # Before the SSID work below: clearing needs no network name, and
        # demanding one would make a device that has dropped off Wi-Fi --
        # exactly what a bad proxy causes -- impossible to put right.
        try:
            cleared = await clear_device_proxy(controller, body.udid, discard=not body.restore)
        except Exception as e:
            raise HTTPException(
                status_code=502,
                detail=f"Could not clear the proxy on {body.udid}: {e}",
            ) from e
        # Ended only once the device says it holds nothing: a clear that did
        # not take, or could not be read back, stays for the release to retry.
        if cleared["proxy_verified"] is True:
            _track_device_proxy(request, body.udid, applied=False)
        forgotten, reattached = cleared["forgot_ssids"], cleared["network_reattached"]
        cleared_proxy = cleared["device_proxy"]
        return {
            "udid": body.udid,
            "cleared": True,
            # Same keys as the apply path, so a client can read `applied`
            # without first working out which flag it sent. Divergent shapes
            # between two branches of one endpoint are a KeyError waiting for
            # whichever branch the caller did not test.
            "applied": False,
            "recorded": False,
            "ssid": None,
            "wifi_proxy_host": None,
            "wifi_proxy_port": None,
            "client_ip": None,
            "detected": None,
            "proxy_reachable_at": None,
            "proxy_bound_locally_only": _bound_loopback_only(
                getattr(request.app.state, "proxy_adapter", None)
            ),
            "forgot_ssids": forgotten,
            "network_reattached": reattached,
            "hint": _reattach_hint(
                reattached, cleared=True,
                networked=controller.adb.is_network_transport(body.udid),
                verified=cleared["proxy_verified"], restored=cleared["restored_proxy"],
            ),
            #: Read back from the device rather than inferred from the call
            #: returning: the proxy it uses, Android's own copy where it keeps
            #: one (#652). Success is `restored_proxy`: None when the device
            #: had no proxy before quern's.
            "device_proxy": cleared_proxy,
            #: The proxy the device had before quern's apply, put back (#645);
            #: None when it had none and the setting was deleted.
            "restored_proxy": cleared["restored_proxy"],
            #: With restore=false (#654): the proxy quern had recorded from
            #: before its apply, which was not put back; None when there was
            #: none, or when the clear restored.
            "discarded_proxy": cleared.get("discarded_proxy"),
            #: True only when the device was actually asked and answered that
            #: it holds what it had before quern -- or, with restore=false,
            #: no proxy. A read that failed returns None here rather than
            #: borrowing the success value.
            "proxy_verified": cleared["proxy_verified"],
            "https": None,
            "ends_with_hold": False,
            "previous_proxy": None,
        }

    if body.apply and not is_android:
        # Refused rather than ignored. A caller that asked for the device to be
        # configured and received a 200 would reasonably believe it had been.
        raise HTTPException(
            status_code=400,
            detail=(
                "apply is only supported on Android, where quern can write the "
                "setting over adb. On iOS the Wi-Fi proxy is configured by hand "
                "in Settings; call this without apply to record what you set."
            ),
        )

    # Asked for, not typed in. Both are readable over adb, and a human reading
    # them off a screen is what has kept Android flows unattributable (#262).
    client_ip = body.client_ip
    ssid = body.ssid
    detected: list[str] = []
    if is_android:
        if not client_ip:
            client_ip = await controller.adb.get_lan_ip(body.udid)
            if client_ip:
                detected.append("client_ip")
        if not ssid:
            ssid = await controller.adb.get_wifi_ssid(body.udid)
            if ssid:
                detected.append("ssid")

    proxy_host = None
    if client_ip:
        proxy_host = detect_host_ip_for_subnet(client_ip)
    if not proxy_host:
        proxy_host = detect_local_ip()
    if not proxy_host:
        raise HTTPException(status_code=503, detail="Cannot detect local IP address.")

    adapter = getattr(request.app.state, "proxy_adapter", None)
    port = adapter.listen_port if adapter else 9101

    if body.apply and not getattr(adapter, "is_running", False):
        # `listen_port` survives the adapter stopping, so without this the
        # endpoint would write a port nothing is listening on, bounce Wi-Fi,
        # read the value back, and report `proxy_verified: true` -- every
        # signal in the response agreeing that a device just lost its network.
        # The guide says a device pointed at a proxy that is gone has no
        # working network; declining to create that state is the other half of
        # saying so.
        raise HTTPException(
            status_code=409,
            detail=(
                "The proxy is not running, so pointing a device at it would "
                "leave the device without a working network. Start the proxy "
                "first, then apply."
            ),
        )

    if not ssid and not body.apply:
        # The config is keyed by SSID. Without one there is nowhere to put it,
        # and inventing a key would make the record unfindable.
        #
        # Only the *record* needs one, though. `settings put global http_proxy`
        # is one setting for the whole device and is not tied to a network --
        # which is exactly why `clear` has never required an SSID, and why
        # requiring one here refused to configure a phone on Ethernet, a phone
        # that had dropped off Wi-Fi, or any device whose `dumpsys wifi` quern
        # cannot read. The device write happens either way and `recorded` says
        # whether anything was filed.
        raise HTTPException(
            status_code=400,
            detail=(
                "No Wi-Fi network name. Pass ssid, or connect the device to "
                "Wi-Fi so quern can read it."
            ),
        )

    # Canonicalised before it is stored. `_ip_map` feeds these keys straight
    # into `owns()`, so a config recorded under the spelling Xcode shows never
    # joined the actions logged under the other -- which is precisely the
    # damage `_identity_aliases` was added to end, left unfixed on the half
    # that writes. Worse after `GET /trace?udid=` began canonicalising its
    # query: the flows stopped matching either spelling, and the caller saw an
    # action with an empty `flows` list, which reads as "the app made no
    # requests".
    # No device-list refresh here, deliberately.
    #
    # An earlier version warmed the alias map first, so a cold map would not
    # store the raw udid. That was wrong twice over: every unrecognised udid
    # triggered a full simctl+devicectl+usbmux+adb enumeration, with no
    # negative cache, so a caller passing distinct unknown udids could spin the
    # device stack (CWE-400); and when the refresh *failed* it swallowed the
    # error and wrote the raw udid anyway -- a permanently wrong key that
    # survives discovery recovering.
    #
    # `ip_to_udid` canonicalises on read instead, which fixes the cold case,
    # the failed case, and every file written before canonicalisation existed.
    # Canonicalising here as well is belt and braces: it costs nothing when the
    # map is warm, which it is on any server that has listed devices.
    applied = False
    tracked = False
    reattached: bool | None = None
    hold_ended = False
    hold_ended_error: str | None = None
    previous_proxy: str | None = None
    if body.apply:
        try:
            previous_proxy, prior_record, read_before = await _note_proxy_before_quern(
                controller, body.udid, f"{proxy_host}:{port}")
        except _RecordFailed as e:
            raise HTTPException(
                status_code=500,
                detail=(f"Could not record {body.udid}'s current proxy setting, so quern "
                        f"could not put it back afterwards. Nothing was changed: {e.__cause__}"),
            ) from e
        except Exception as e:
            raise HTTPException(
                status_code=502,
                detail=(f"Could not read {body.udid}'s current proxy setting, so quern "
                        f"could not put it back afterwards. Nothing was changed: {e}"),
            ) from e
        # Recorded before the device is written, not after: a release while
        # the write or the network bounce runs finds the record and clears it,
        # and the check after them catches one that ended in between (review).
        tracked = _track_device_proxy(request, body.udid, applied=True)
        try:
            await controller.adb.set_http_proxy(body.udid, proxy_host, port)
            applied = True
        except Exception as e:
            # A write adb reports as failed may still have landed, so the
            # device is asked. Only one that still holds what it held before
            # is untouched; otherwise the record and the hold stay, so a clear
            # or the release puts the old proxy back (review).
            try:
                # Both the row and the copy, unchanged: the copy follows the
                # row a moment later, so it alone can still read as before.
                untouched = await _proxy_state(
                    controller, body.udid, strict=True) == read_before
            except Exception:  # noqa: BLE001 -- could not tell: assume it landed
                untouched = False
            await _after_a_failed_write(
                request, controller, body.udid, untouched=untouched, tracked=tracked,
                prior=prior_record, previous=previous_proxy)
            raise HTTPException(
                status_code=502,
                detail=f"Could not set the proxy on {body.udid}: {e}" + (
                    "" if untouched else
                    ". The write may have reached the device anyway; clear=true "
                    "puts back what it had before."),
            ) from e
        # Not optional. The setting is read when the network attaches, so on a
        # device that is already connected this call alone changes nothing --
        # measured at zero proxied requests before the bounce and twenty
        # after. Reporting success without it would be reporting the request
        # rather than the outcome.
        reattached = await controller.adb.reattach_network(body.udid)
        if tracked and not _hold_still_current(request, body.udid):
            # The hold that applied it ended while it was being applied: its
            # release may have cleared before the write landed, so it is
            # cleared here, and the device is left as the release meant.
            hold_ended = True
            tracked = False
            try:
                cleared = await clear_device_proxy(
                    controller, body.udid, previous=previous_proxy)
                hold_ended_error = None if cleared["proxy_verified"] is True else (
                    f"its proxy reads {cleared['device_proxy']} after the clear"
                    if cleared["proxy_verified"] is False else "the clear could not be read back")
            except Exception as e:  # noqa: BLE001 -- reported below, never raised
                hold_ended_error = str(e) or type(e).__name__
            if hold_ended_error is None:
                holds = getattr(request.app.state, "device_proxy_holds", None) or {}
                holds.pop(canonical_device_id(body.udid), None)
            # Otherwise the record stays, for the release's retry (CodeRabbit).

    device_proxy, read_ok = (
        await _read_device_proxy(controller, body.udid) if applied else (None, False)
    )

    recorded = bool(ssid)
    if recorded:
        record_device_proxy_config(
            canonical_device_id(body.udid), ssid, proxy_host, port,
            client_ip=client_ip,
        )
    return {
        "udid": body.udid,
        "ssid": ssid,
        "wifi_proxy_host": proxy_host,
        "wifi_proxy_port": port,
        "client_ip": client_ip,
        #: What quern worked out for itself, so a caller can tell a detected
        #: value from one it supplied.
        "detected": detected or None,
        "applied": applied,
        #: Whether anything was filed under an SSID. False means the device was
        #: configured but quern has no per-network record of it, which is the
        #: honest outcome for a device it could not read a network name from.
        "recorded": recorded,
        #: Always present, so a caller need not know which flag it sent.
        "cleared": False,
        #: None when nothing was applied. False means the setting was written
        #: but the network did not come back -- which is the case where the
        #: device is configured and not yet capturing, and saying "applied"
        #: alone would hide it.
        "network_reattached": reattached,
        #: Actionable rather than merely accurate: None unless the bounce
        #: failed, in which case it names the two ways out.
        "hint": _reattach_hint(
            reattached, networked=controller.adb.is_network_transport(body.udid),
        ),
        #: Whether the proxy is bound somewhere the device can actually
        #: reach. A loopback bind is reachable from the Mac and from nothing
        #: else, so the address below would be one the device can never use --
        #: and the field naming it cannot say so on its own.
        "proxy_bound_locally_only": _bound_loopback_only(adapter),
        #: Named so a hosting misconfiguration is diagnosable. If the device
        #: cannot reach this address, that is the thing to check, and a caller
        #: should not have to infer which address quern chose.
        "proxy_reachable_at": f"{proxy_host}:{port}",
        #: What the device actually uses -- Android's own copy of the proxy
        #: where it keeps one, not only the `http_proxy` row (#652) -- read
        #: back over adb rather than inferred from `set_http_proxy` returning
        #: without raising. None when
        #: nothing was applied. Asserting something positive happened is the
        #: point: a write that silently did not take looks exactly like one
        #: that did.
        "device_proxy": device_proxy,
        #: Whether the device actually holds what quern set. Reporting the two
        #: values and leaving the comparison to the caller is how a write that
        #: did not take goes unnoticed -- the caller who would spot it is the
        #: one who already suspects a problem. None when nothing was applied,
        #: and None when the read-back itself failed, which is not evidence
        #: either way.
        "proxy_verified": (
            (device_proxy == f"{proxy_host}:{port}") if read_ok else None
        ),
        #: Whether HTTPS through the proxy will work on this device (#582):
        #: routed but not trusting the CA, every HTTPS request fails. None
        #: when nothing was applied.
        "https": await _https_readiness(controller, body.udid) if applied else None,
        #: Whether this proxy ends with the caller's hold on the device: true
        #: when a session that holds it applied it, and then its release
        #: clears it. False for one applied without a hold, left as it is.
        "ends_with_hold": tracked,
        #: What the device's proxy was before quern's, which a clear puts back
        #: (#645). None when it had none, so a clear deletes the setting; None
        #: too when nothing was applied.
        "previous_proxy": previous_proxy,
        "restored_proxy": None,
        "discarded_proxy": None,
        #: The hold that applied it ended while it was applied, so it was
        #: cleared again rather than left on a device nobody holds.
        **({"hold_ended": True} if hold_ended else {}),
        **({"hold_ended_clear_error": hold_ended_error} if hold_ended_error else {}),
    }


# ---------------------------------------------------------------------------
# Setup guide
# ---------------------------------------------------------------------------


@router.get("/setup-guide")
async def setup_guide(request: Request) -> dict:
    """Get device proxy setup instructions with auto-detected local IP and network interface."""
    from server.lifecycle.state import enumerate_local_interfaces

    adapter = request.app.state.proxy_adapter
    port = adapter.listen_port if adapter else 9101

    # Enumerate all active interfaces so we can advertise every Mac IP a
    # device might need to reach (Wi-Fi + Ethernet on different subnets is
    # common). The default-route entry is what `local_ip` reflects.
    interfaces = enumerate_local_interfaces()
    default_iface = next((i for i in interfaces if i["is_default_route"]), None)
    local_ip = default_iface["ip"] if default_iface else (
        interfaces[0]["ip"] if interfaces else "127.0.0.1"
    )

    # Auto-detect active network interface name (macOS networksetup name)
    active_interface = _detect_active_interface()

    # Detect VPN and other potential issues
    warnings = _detect_proxy_warnings()

    # Flag multi-interface ambiguity so callers know not to trust a single
    # IP. Mirrors the warning in proxy_status.
    distinct_subnets = {i["subnet"] for i in interfaces if i["subnet"]}
    multi_interface = len(distinct_subnets) >= 2
    if multi_interface:
        warnings.append("multi_interface_active")

    # Get cert status for booted devices from persistent state
    cert_status_by_device = {}
    try:
        controller = request.app.state.device_controller
        if controller:
            all_devices = await controller.list_devices()
            from server.models import DeviceState, DeviceType

            booted_devices = [d for d in all_devices if d.state == DeviceState.BOOTED]

            # Verified, not cached. This renders a per-device tick or cross in
            # a setup guide, and a tick against an erased simulator tells
            # someone they are ready when every HTTPS request from that device
            # will fail. `is_cert_installed` asks the TrustStore every time --
            # 0.11 ms against a local SQLite file, so there is nothing to trade
            # truth for.
            for device in booted_devices:
                # Simulators verify against their TrustStore; physical devices
                # cannot, and asking would both answer `false` wrongly and
                # overwrite the record their own traffic-based verification
                # reads. See the note in device.py's list endpoint.
                if device.device_type == DeviceType.SIMULATOR:
                    # Ground truth: the guide tells someone what to do next,
                    # so a stale "already installed" would send them away from
                    # the one step that would fix it.
                    cert_installed = await cert_manager.is_cert_installed(
                        controller, device.udid, device_name=device.name,
                    )
                else:
                    cert_installed = read_cert_state().get(device.udid, {}).get(
                        "cert_installed", False
                    )
                cert_status_by_device[device.udid] = {
                    "name": device.name,
                    "cert_installed": cert_installed,
                    "status_icon": "\u2713" if cert_installed else "\u2717",
                }
    except Exception as e:
        _logger.debug(f"Failed to get cert status: {e}")

    # Build simulator proxy commands with detected or placeholder interface
    iface_display = active_interface or "<interface>"
    set_proxy_cmd = (
        f'networksetup -setwebproxy "{iface_display}" 127.0.0.1 {port} && '
        f'networksetup -setsecurewebproxy "{iface_display}" 127.0.0.1 {port}'
    )
    clear_proxy_cmd = (
        f'networksetup -setwebproxystate "{iface_display}" off && '
        f'networksetup -setsecurewebproxystate "{iface_display}" off'
    )

    simulator_steps = []
    if not active_interface:
        simulator_steps.append(
            "0. Detect your active network interface: "
            "route -n get default | grep interface, then "
            "networksetup -listallhardwareports | grep -B1 <device>"
        )
    if multi_interface:
        iface_summary = ", ".join(
            f"{i['interface']}={i['ip']}"
            + (f" (Wi-Fi: {i['ssid']})" if i.get('ssid') else "")
            + (" [default route]" if i['is_default_route'] else "")
            for i in interfaces
        )
        multi_iface_note = (
            "1. Multiple network interfaces are active on different subnets — "
            f"{iface_summary}. The proxy server listens on 0.0.0.0:" + str(port)
            + " so it's reachable on any of them, but a physical device must "
            "use the Mac IP on its OWN subnet. See the physical-device steps "
            "for guidance; for system-proxy mode on the Mac itself, pick the "
            "interface you actually want to capture from."
        )
    else:
        multi_iface_note = (
            "1. (Only one interface is active — no ambiguity here.)"
        )
    simulator_steps.extend([
        multi_iface_note,
        f"2. Set proxy on the Mac's active network interface (NOT in simulator settings): "
        f"{set_proxy_cmd}",
        "3. Install the CA certificate into the simulator keychain: "
        "xcrun simctl keychain booted add-root-cert ~/.mitmproxy/mitmproxy-ca-cert.pem",
        "4. Reboot the simulator — it reads the host's proxy settings at boot time, "
        "so the proxy must be set BEFORE the simulator starts. "
        "(Note: this reboot requirement only applies to the system proxy approach. "
        "With local capture mode, certs take effect immediately — no reboot needed.)",
        f"5. When done, disable the proxy: {clear_proxy_cmd}",
    ])

    # Add cert status to simulator steps if available
    if cert_status_by_device:
        cert_status_text = "\n".join([
            f"   {status['status_icon']} {status['name']}: "
            f"{'Cert installed' if status['cert_installed'] else 'Cert NOT installed'}"
            for status in cert_status_by_device.values()
        ])
        simulator_steps.insert(0, f"Certificate Status:\n{cert_status_text}")

    # Where the device fetches the CA. The API listens on loopback since #254
    # phase 2, so a phone cannot reach /api/v1/proxy/cert; mitmproxy answers
    # `mitm.it` itself, for any device routed through it, with the same CA
    # (~/.mitmproxy) and the same content type. So the proxy is set first,
    # then the certificate fetched -- plain HTTP needs no trust. And two Macs
    # never collide: whichever proxy the device is routed through answers.
    #
    # Whatever the API is bound to. A guide that pointed a phone at the API
    # when --host exposed it had to pick an address the phone could reach
    # before it was routed anywhere -- the bound host, the default route, or
    # with several subnets active none of them reliably (CodeRabbit, three
    # times). Through the proxy there is nothing to pick: the phone reaches
    # the Mac it was just told to use.
    cert_url = "http://mitm.it/cert/cer"

    # Physical-device step 5: when multiple interfaces are active, the
    # user has to pick the Mac IP on the same subnet as the device. Spell
    # the options out instead of advertising a single (possibly wrong) IP.
    if multi_interface:
        iface_lines = []
        for i in interfaces:
            label = i["interface"]
            if i.get("ssid"):
                label += f" (Wi-Fi: {i['ssid']})"
            if i["is_default_route"]:
                label += " [default route]"
            iface_lines.append(f"     - {i['ip']} on {label}")
        set_server = (
            "Set Server to the Mac IP on the same subnet as this device "
            "(check Settings > Wi-Fi > (network) > IP Address on the device). "
            f"Port: {port}.\n   Active Mac interfaces:\n"
            + "\n".join(iface_lines)
        )
    else:
        set_server = f"Set Server: {local_ip}, Port: {port}"
    configure = ["Go to Settings > Wi-Fi > (your network) > Configure Proxy > Manual",
                 set_server]
    install = [f"Open Safari on the device and go to {cert_url}",
               "Install the profile — Settings > General > VPN & Device Management",
               "Trust the certificate — Settings > General > About > "
               "Certificate Trust Settings"]
    physical_steps = [f"{n}. {step}" for n, step in enumerate(configure + install, 1)]
    physical_note = (
        "Physical devices are configured directly in iOS Settings. "
        "Configure the proxy FIRST: the certificate is served by the proxy itself "
        "(mitm.it), so the device must be routed through this Mac to fetch it. "
        "Plain-HTTP pages load before the certificate is trusted."
    )

    return {
        "proxy_host": local_ip,
        "proxy_port": port,
        "active_interface": active_interface,
        "interfaces": interfaces,
        "warnings": warnings,
        "cert_install_url": cert_url,
        "cert_status": cert_status_by_device,
        "steps": [
            {
                "target": "simulator",
                "note": "The iOS Simulator inherits the Mac's network proxy settings. "
                        "You must configure the proxy on macOS, not inside the simulator.",
                "instructions": simulator_steps,
            },
            {
                "target": "physical_device",
                "note": physical_note,
                "instructions": physical_steps,
            },
        ],
    }


# ---------------------------------------------------------------------------
# Helper functions (used by setup_guide)
# ---------------------------------------------------------------------------


def _detect_active_interface() -> str | None:
    """Delegate to system_proxy module (kept for local references)."""
    return detect_active_interface()


def _detect_proxy_warnings() -> list[str]:
    """Detect VPNs and network conditions that may interfere with mitmproxy.

    Checks:
    1. scutil --nc list — finds NetworkExtension/built-in VPNs with "Connected" status
    2. Default route interface — if it goes through a utun device, a VPN is routing traffic
    """
    warnings: list[str] = []

    # 1. Check scutil --nc list for connected VPNs
    connected_vpns = _get_connected_vpns()
    for vpn_name in connected_vpns:
        warnings.append(
            f"VPN detected: '{vpn_name}' is connected. "
            "This may route traffic around the proxy, causing flows to not appear."
        )

    # 2. Check if the default route goes through a utun interface
    default_device = get_default_route_device()
    if default_device and default_device.startswith("utun"):
        if not connected_vpns:
            # Only add this if we didn't already flag via scutil (avoid redundancy)
            warnings.append(
                f"Default route uses tunnel interface ({default_device}), "
                "which suggests a VPN is active. Traffic may bypass the proxy."
            )
        warnings.append(
            "Consider disconnecting the VPN before starting the proxy, "
            "or configure split tunneling to exclude the target traffic."
        )

    return warnings


def _get_connected_vpns() -> list[str]:
    """Parse `scutil --nc list` for VPN configurations with Connected status."""
    try:
        result = subprocess.run(
            ["scutil", "--nc", "list"],
            capture_output=True, text=True, timeout=5,
        )
        if result.returncode != 0:
            return []

        vpns: list[str] = []
        for line in result.stdout.splitlines():
            # Lines look like:
            # * (Connected)      "My VPN" [com.apple.something]
            # * (Disconnected)   "Other VPN" [com.apple.something]
            if "(Connected)" not in line:
                continue
            # Extract the quoted name
            start = line.find('"')
            end = line.find('"', start + 1) if start != -1 else -1
            if start != -1 and end != -1:
                vpns.append(line[start + 1 : end])
        return vpns
    except Exception:
        return []


def _get_default_route_device() -> str | None:
    """Delegate to system_proxy module (kept for local references)."""
    return get_default_route_device()
