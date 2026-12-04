"""API routes for proxy status, control, system proxy, and flow queries."""

from __future__ import annotations

import asyncio
import json
import logging
import subprocess
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, HTTPException, Query, Request
from sse_starlette.sse import EventSourceResponse

from server import visibility
from server.api.actions import logged_action
from server.config import (
    leading_exclusion,
    whole_mac_refusal,
    with_capture_minimum,
)
from server.lifecycle.state import (
    detect_current_ssid,
    detect_host_ip_for_subnet,
    enumerate_local_interfaces,
    update_state,
)
from server.models import (
    CaptureStartRequest,
    CaptureStartResponse,
    CaptureStopRequest,
    CaptureStopResponse,
    ConfigureSystemProxyRequest,
    DeviceCertState,
    FlowEvent,
    FlowQueryParams,
    FlowQueryResponse,
    FlowRecord,
    FlowScheme,
    FlowSummaryResponse,
    InterfaceInfo,
    LocalCaptureRequest,
    ProxyRestart,
    ProxyStatusResponse,
    StartProxyRequest,
    SystemProxyInfo,
    SystemProxyRestoreInfo,
    UtcDatetime,
    WaitForFlowRequest,
    WaitForFlowResponse,
    WifiProxyNetworkConfig,
)
from server.processing.summarizer import WINDOW_DURATIONS
from server.proxy import redact
from server.proxy.summary import generate_flow_summary
from server.proxy.system_proxy import (
    SystemProxySnapshot,
    detect_and_configure,
    restore_system_proxy,
)
from server.storage.arrival import (
    ArrivalCursor,
    TimestampCursor,
    make_arrival_cursor,
    parse_any_cursor,
)
from server.storage.fanout import DropNotice

_proxy_logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/proxy", tags=["proxy"])


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


from server.lifecycle.state import detect_local_ip as _detect_local_ip  # noqa: E402


async def _get_proxy_status(
    request: Request, *, include_offline: bool = False,
) -> ProxyStatusResponse:
    """Build a ProxyStatusResponse from current app state.

    cert_setup is filtered by default to only include devices currently
    visible to ``list_devices()`` — simulators that have been deleted and
    physical devices that aren't connected (USB or wifi) drop out of the
    routine response. The persisted cert-state.json file is unchanged;
    pass ``include_offline=True`` to see the full historical record.
    """
    from server.lifecycle.state import read_state

    adapter = request.app.state.proxy_adapter
    flow_store = request.app.state.flow_store

    # Resolve the set of currently-visible UDIDs once. If list_devices()
    # fails (simctl unavailable, etc.), fall back to showing everything —
    # filtering should never hide data when device discovery is broken.
    known_udids: set[str] | None = None
    if not include_offline:
        controller = getattr(request.app.state, "device_controller", None)
        if controller is not None:
            try:
                devices = await controller.list_devices()
                known_udids = {d.udid for d in devices}
            except Exception as e:
                _proxy_logger.debug(
                    "list_devices() failed during proxy_status filtering, "
                    "falling back to unfiltered view: %s", e,
                )

    # Read cert setup from persistent cert-state.json and system proxy from state.json
    cert_setup = None
    system_proxy_info: SystemProxyInfo | None = None
    local_ip = _detect_local_ip()
    local_ips = [InterfaceInfo(**entry) for entry in enumerate_local_interfaces()]
    warnings: list[str] = []
    # Flag multi-interface ambiguity: more than one distinct /24 means
    # `local_ip` alone can't tell a caller which IP to point a physical
    # device at. The full list in `local_ips` is the right answer.
    distinct_subnets = {iface.subnet for iface in local_ips if iface.subnet}
    if len(distinct_subnets) >= 2:
        warnings.append("multi_interface_active")
    # The diagnostic path for the cases the preflight cannot reach: an app
    # launched by tapping its icon, or capture enabled before the device booted.
    from server.config import get_auto_install_cert
    from server.proxy.cert_preflight import simulators_without_cert, trust_is_stale

    auto_install_cert = get_auto_install_cert()
    untrusted = await simulators_without_cert(
        getattr(request.app.state, "device_controller", None)
    )
    if untrusted:
        warnings.append("capture_without_cert")
    # A failed simulator listing otherwise reads as "no simulators booted" in
    # `simulator_tls` -- a failed check looking like a passing one (#354).
    if getattr(request.app.state, "simulator_trust_failed", False):
        warnings.append("simulator_trust_check_failed")
    # Which of those contradict what we recorded. The warning above says capture
    # would fail; this says which device's stored `cert_installed: true` is no
    # longer true, so a reader looking at one device does not have to correlate
    # it with a list somewhere else in the response.
    untrusted_udids = {d["udid"] for d in untrusted}
    try:
        from server.proxy.cert_state import read_cert_state, strip_noncanonical_fields
        device_certs = read_cert_state()
        if device_certs:
            current_ssid = detect_current_ssid()
            cert_setup = {}
            for udid, cert_data in device_certs.items():
                if known_udids is not None and udid not in known_udids:
                    continue
                configs: dict = cert_data.get("wifi_proxy_configs") or {}

                wifi_proxy_stale = True
                active_network = None
                for ssid, cfg in configs.items():
                    device_client_ip = cfg.get("client_ip")
                    stored_host = cfg.get("proxy_host")
                    if device_client_ip:
                        mac_ip = detect_host_ip_for_subnet(device_client_ip)
                        if mac_ip and mac_ip == stored_host:
                            wifi_proxy_stale = False
                            active_network = ssid
                            break
                    elif ssid == current_ssid and stored_host == local_ip:
                        wifi_proxy_stale = False
                        active_network = ssid
                        break

                # No configs at all means device hasn't been configured — not stale
                if not configs:
                    wifi_proxy_stale = False

                try:
                    entry = DeviceCertState(
                        **{k: v for k, v in cert_data.items() if k not in ("wifi_proxy_configs",)},
                        wifi_proxy_configs={
                            ssid: WifiProxyNetworkConfig(**cfg)
                            for ssid, cfg in configs.items()
                        } if configs else None,
                        wifi_proxy_stale=wifi_proxy_stale,
                        active_wifi_network=active_network,
                        cert_trust_stale=trust_is_stale(
                            udid, cert_data, untrusted_udids
                        ),
                    )
                except Exception:
                    _proxy_logger.warning(
                        "cert-state entry for %r has invalid stored fields; "
                        "stripping non-canonical data and rebuilding", udid
                    )
                    strip_noncanonical_fields(udid)
                    canonical = {
                        k: v for k, v in cert_data.items()
                        if k in ("name", "cert_installed", "fingerprint",
                                 "installed_at", "verified_at")
                    }
                    entry = DeviceCertState(
                        **canonical,
                        wifi_proxy_configs={
                            ssid: WifiProxyNetworkConfig(**cfg)
                            for ssid, cfg in configs.items()
                        } if configs else None,
                        wifi_proxy_stale=wifi_proxy_stale,
                        active_wifi_network=active_network,
                        cert_trust_stale=trust_is_stale(
                            udid, canonical, untrusted_udids
                        ),
                    )

                cert_setup[udid] = entry
    except Exception as e:
        _proxy_logger.debug(f"Failed to load cert state: {e}")

    try:
        state = read_state()
        if state:
            if state.get("system_proxy_configured"):
                system_proxy_info = SystemProxyInfo(
                    configured=True,
                    interface=state.get("system_proxy_interface"),
                    original_state="unknown",  # Don't need to reconstruct this
                )
    except Exception as e:
        _proxy_logger.debug(f"Failed to load state: {e}")

    local_capture = getattr(request.app.state, "local_capture_processes", [])
    from server.proxy import sim_tls
    sim_tls_report = sim_tls.report(request.app)

    # Background network-monitor snapshot — populated by lifespan; None
    # in test apps that don't run lifespan.
    monitor_state = getattr(request.app.state, "network_state", None)
    network_state_dict = monitor_state.as_dict() if monitor_state else None

    if adapter is None:
        # The store outlives a stopped proxy and still answers flow queries,
        # so what it holds and lost is reported here too. This branch used to
        # omit even `flows_captured`, reading 0 over a store full of flows.
        return ProxyStatusResponse(
            status="stopped",
            flows_captured=flow_store.size if flow_store else 0,
            flow_store=flow_store.stats() if flow_store else None,
            local_capture=local_capture,
            local_ip=local_ip,
            local_ips=local_ips,
            warnings=warnings,
            auto_install_cert=auto_install_cert,
            cert_setup=cert_setup,
            system_proxy=system_proxy_info,
            network_state=network_state_dict,
        )

    if adapter._error:
        return ProxyStatusResponse(
            status="error",
            port=adapter.listen_port,
            listen_host=adapter.listen_host,
            error=adapter._error,
            flows_captured=flow_store.size if flow_store else 0,
            flow_store=flow_store.stats() if flow_store else None,
            active_intercept=adapter._intercept_pattern,
            intercepts=_intercept_infos(request.app, adapter),
            held_flows_count=adapter.held_count(),
            tls_rejections=adapter.tls_rejections(),
            simulator_tls=sim_tls_report,
            mock_rules_count=len(adapter._mock_rules),
            bypass_patterns=adapter.get_bypass_patterns(),
            local_capture=local_capture,
            local_ip=local_ip,
            local_ips=local_ips,
            warnings=warnings,
            auto_install_cert=auto_install_cert,
            cert_setup=cert_setup,
            system_proxy=system_proxy_info,
            network_state=network_state_dict,
        )

    if adapter.is_running:
        return ProxyStatusResponse(
            status="running",
            port=adapter.listen_port,
            listen_host=adapter.listen_host,
            started_at=adapter.started_at,
            flows_captured=flow_store.size if flow_store else 0,
            flow_store=flow_store.stats() if flow_store else None,
            active_intercept=adapter._intercept_pattern,
            intercepts=_intercept_infos(request.app, adapter),
            held_flows_count=adapter.held_count(),
            tls_rejections=adapter.tls_rejections(),
            simulator_tls=sim_tls_report,
            mock_rules_count=len(adapter._mock_rules),
            bypass_patterns=adapter.get_bypass_patterns(),
            local_capture=local_capture,
            local_ip=local_ip,
            local_ips=local_ips,
            warnings=warnings,
            auto_install_cert=auto_install_cert,
            cert_setup=cert_setup,
            system_proxy=system_proxy_info,
            network_state=network_state_dict,
        )

    return ProxyStatusResponse(
        status="stopped",
        port=adapter.listen_port,
        listen_host=adapter.listen_host,
        flows_captured=flow_store.size if flow_store else 0,
        flow_store=flow_store.stats() if flow_store else None,
        local_capture=local_capture,
        local_ip=local_ip,
        local_ips=local_ips,
        # Reported on the stopped branch too. The others here mirror addon state
        # and are meaningless once the addon is gone; a rejection history is not,
        # and this branch is reachable with data in it when mitmdump died on its
        # own -- which is exactly when there is no other trace to go on.
        tls_rejections=adapter.tls_rejections(),
        simulator_tls=sim_tls_report,
        warnings=warnings,
        cert_setup=cert_setup,
        system_proxy=system_proxy_info,
        network_state=network_state_dict,
    )


def _deprecations(body) -> list[str] | None:
    """What a request used that is deprecated, to be said on its response."""
    from server.proxy.cert_preflight import SKIP_CERT_CHECK_DEPRECATION
    if body is not None and getattr(body, "skip_cert_check", False):
        _proxy_logger.warning("skip_cert_check was passed: %s", SKIP_CERT_CHECK_DEPRECATION)
        return [SKIP_CERT_CHECK_DEPRECATION]
    return None


#: `reveal` as the routes take it: "true" or names in a query string, or
#: true or a list of names in a JSON body. None redacts everything.
Reveal = bool | str | list[str] | None


def _shown(flows: list, reveal: Reveal) -> tuple[list, dict]:
    """`flows` as shown, with secret headers and query parameters redacted
    (#742), and the answer fields saying what was. Every route that returns a
    flow goes through here: the stored records keep the real values."""
    from server.proxy import redact

    out, names, unscanned = redact.shown_flows(flows, reveal)
    return out, _redaction_fields(reveal, names, unscanned)


def _redaction_fields(reveal: Reveal, names: list[str], unscanned: list[str]) -> dict:
    """The answer fields that say what was redacted, what was revealed, and
    which bodies were shown as captured (#749)."""
    from server.proxy import redact

    asked = redact.reveal_set(reveal)
    revealed = (["*"] if asked is redact.ALL
                else sorted(asked) if asked else None)
    return {"redacted": names or None, "revealed": revealed,
            "redaction_note": redact.note(names, unscanned)}


def _shown_requests(requests: list, reveal: Reveal) -> tuple[list, dict]:
    """`_shown` for bare requests -- an intercept's held flows."""
    out, names, unscanned = redact.shown_requests(requests, reveal)
    return out, _redaction_fields(reveal, names, unscanned)


def _with_tls_note(request: Request, udid: str | None, response, *,
                   scheme: str | None = None):
    """Attach the passed-through-simulator note to a flow result (#354), and
    say when the simulator is refusing the proxy's certificate (#414) -- the
    one case where an empty result means failing requests, not quiet ones.

    Both are about HTTPS, so a result filtered to plain `http` carries
    neither: the proxy sees those requests either way (#850)."""
    from server.proxy import sim_tls
    if scheme == "http":
        response.simulator_tls_note = None
        return response
    notes = [n for n in (sim_tls.passthrough_note(request.app, udid),
                         sim_tls.rejection_note(request.app, udid)) if n]
    response.simulator_tls_note = " ".join(notes) or None
    return response


def _require_running_proxy(request: Request):
    """Return the proxy adapter, raising 503 if not running."""
    adapter = request.app.state.proxy_adapter
    if adapter is None or not adapter.is_running:
        raise HTTPException(status_code=503, detail="Proxy is not running")
    return adapter


# ---------------------------------------------------------------------------
# Status & control
# ---------------------------------------------------------------------------


@router.get("/status", response_model=ProxyStatusResponse)
async def proxy_status(
    request: Request,
    include_offline: bool = Query(
        default=False,
        description=(
            "Include cert_setup entries for devices that aren't currently "
            "visible (deleted simulators, offline physical devices). "
            "Default false — the routine response only shows currently "
            "reachable devices. The persisted cert-state.json file always "
            "retains the full history regardless of this flag."
        ),
    ),
) -> ProxyStatusResponse:
    """Get current proxy status and configuration."""
    status = await _get_proxy_status(request, include_offline=include_offline)
    view = visibility.data_view()
    session_proxies = getattr(request.app.state, "session_proxies", None)
    if view.everything:
        if session_proxies is not None:
            status.session_proxies = session_proxies.describe()
        return status
    status = await _blind_status(request, status, view)
    if session_proxies is not None:
        status.session_proxies = session_proxies.describe(
            visibility.current_caller().principal)
    return status


def _intercept_infos(app, adapter) -> list:
    """The intercepts set, for proxy_status (#646), with who set them (#650)."""
    from server import rule_owners
    from server.models import InterceptRuleInfo

    rules = adapter.intercept_rules() if hasattr(adapter, "intercept_rules") else []
    return [InterceptRuleInfo(rule_id=r["rule_id"], pattern=r["pattern"],
                              simulator_udid=r.get("simulator_udid"),
                              **rule_owners.label(app, "intercept", r["rule_id"]))
            for r in rules]


async def _blind_status(request: Request, status: ProxyStatusResponse,
                        view: visibility.View) -> ProxyStatusResponse:
    """The proxy status a blind client may see (#254): its own devices' TLS and
    certificate state, its own mock rules and flows -- and none of the owner's
    set-up (bypasses, capture processes, filters, intercepts) or of the TLS
    refusals, which carry no device to attribute them to."""
    allowed = visibility.flow_filter(view)
    flow_store = request.app.state.flow_store
    flows = await flow_store.get_all() if flow_store is not None else []
    adapter = getattr(request.app.state, "proxy_adapter", None)
    rules = list(getattr(adapter, "_mock_rules", []) or [])
    return status.model_copy(update={
        "simulator_tls": ([t for t in status.simulator_tls if view.allows(t.udid)]
                          if status.simulator_tls is not None else None),
        "cert_setup": ({u: c for u, c in status.cert_setup.items() if view.allows(u)}
                       if status.cert_setup is not None else None),
        "tls_rejections": [],
        "flows_captured": sum(1 for f in flows if allowed is None or allowed(f)),
        "flow_store": None,
        "active_filter": None,
        "active_intercept": None,
        # Its own intercepts on its own devices, as for its mock rules (#646).
        "intercepts": [i for i in status.intercepts if view.allows(i.simulator_udid)
                       and (getattr(request.app.state, "intercept_owners", {}) or {}).get(
                           i.rule_id) == visibility.current_caller().principal],
        "held_flows_count": sum(
            1 for h in (adapter.get_held_flows() if hasattr(adapter, "get_held_flows") else [])
            if (getattr(request.app.state, "intercept_owners", {}) or {}).get(h.get("rule_id"))
            == visibility.current_caller().principal),
        "mock_rules_count": sum(
            1 for r in rules if view.allows(r.get("simulator_udid"))
            and (getattr(request.app.state, "mock_owners", {}) or {}).get(r.get("rule_id"))
            == visibility.current_caller().principal),
        "bypass_patterns": [],
        "local_capture": [],
        "capture_added": None,
        "capture_removed": None,
    })


@router.post("/start", response_model=ProxyStatusResponse)
@logged_action("start_proxy", category="proxy")
async def start_proxy(
    request: Request, body: StartProxyRequest | None = None,
) -> ProxyStatusResponse:
    """Start the mitmproxy network capture.

    Refuses with 428 when `system_proxy` is requested and a booted simulator
    does not trust the CA. Starting the listener alone routes nothing and is
    never refused; `system_proxy` calls the same `detect_and_configure` that
    `configure_system` does, so it is the same routing boundary.
    """
    import asyncio

    adapter = request.app.state.proxy_adapter
    if adapter is None:
        raise HTTPException(status_code=503, detail="Proxy adapter not configured")

    if adapter.is_running:
        raise HTTPException(status_code=409, detail="Proxy is already running")

    want_system_proxy = bool(body.system_proxy) if body else False

    # Before anything is started. The gate raises, and refusing a request after
    # having started the listener would leave a side effect behind on the path
    # that declined to act -- and `configure_system` next door refuses before
    # it touches anything.
    if want_system_proxy:
        await _ensure_ca_is_trusted(
            request, skip=body.skip_cert_check if body else False,
        )

    # Apply optional port/host reconfiguration
    if body:
        adapter.reconfigure(listen_port=body.port, listen_host=body.listen_host)

    await adapter.start()
    try:
        update_state(proxy_status="running")
    except Exception:
        _proxy_logger.debug("Could not update state file (test mode?)", exc_info=True)

    system_proxy_info: SystemProxyInfo | None = None
    if want_system_proxy:
        try:
            snap = await asyncio.to_thread(detect_and_configure, adapter.listen_port)
            if snap:
                system_proxy_info = SystemProxyInfo(
                    configured=True,
                    interface=snap.interface,
                    original_state="enabled" if snap.http_proxy_enabled else "disabled",
                )
                try:
                    update_state(
                        system_proxy_configured=True,
                        system_proxy_interface=snap.interface,
                        system_proxy_snapshot=snap.to_dict(),
                    )
                except Exception:
                    _proxy_logger.debug("Could not update state file (test mode?)", exc_info=True)
        except Exception:
            _proxy_logger.warning("Failed to configure system proxy", exc_info=True)

    resp = await _get_proxy_status(request)
    resp.system_proxy = system_proxy_info
    resp.deprecations = _deprecations(body)
    return resp


@router.post("/stop")
@logged_action("stop_proxy", category="proxy")
async def stop_proxy(request: Request) -> dict:
    """Stop the mitmproxy network capture and restore system proxy if configured."""
    import asyncio

    from server.lifecycle.state import read_state

    adapter = request.app.state.proxy_adapter
    if adapter is None:
        raise HTTPException(status_code=503, detail="Proxy adapter not configured")

    if not adapter.is_running:
        raise HTTPException(status_code=409, detail="Proxy is not running")

    # Session proxies too (#558): stopping the proxy means nothing is captured,
    # and they take their rules from this one. Their claims go with them.
    if (session_proxies := getattr(request.app.state, "session_proxies", None)) is not None:
        await session_proxies.stop_all()
    await adapter.stop()
    try:
        update_state(proxy_status="stopped")
    except Exception:
        _proxy_logger.debug("Could not update state file (test mode?)", exc_info=True)

    # Restore system proxy if we configured it
    restore_info: SystemProxyRestoreInfo | None = None
    try:
        state = read_state()
        if state and state.get("system_proxy_configured"):
            snapshot_data = state.get("system_proxy_snapshot")
            if snapshot_data:
                snap = SystemProxySnapshot.from_dict(snapshot_data)
                await asyncio.to_thread(restore_system_proxy, snap)
                restore_info = SystemProxyRestoreInfo(
                    restored=True,
                    interface=snap.interface,
                    restored_to="enabled" if snap.http_proxy_enabled else "disabled",
                )
            try:
                update_state(
                    system_proxy_configured=False,
                    system_proxy_interface=None,
                    system_proxy_snapshot=None,
                )
            except Exception:
                _proxy_logger.debug("Could not update state file (test mode?)", exc_info=True)
    except Exception:
        _proxy_logger.warning("Failed to restore system proxy", exc_info=True)

    resp = (await _get_proxy_status(request)).model_dump()
    resp["system_proxy_restore"] = restore_info.model_dump() if restore_info else None
    return resp


# ---------------------------------------------------------------------------
# System proxy configuration
# ---------------------------------------------------------------------------


async def _ensure_ca_is_trusted(
    request: Request, *, skip: bool = False, refuse: bool = True,
) -> None:
    """Refuse to start capture that would silently fail, or fix it if allowed.

    Called from both paths that begin routing a device's traffic through the
    proxy. Capture through a device that does not trust the CA fails every HTTPS
    request, and the symptom -- a blank screen, an app with no network -- points
    nowhere near the proxy. Both halves of that state are ours, so refuse to
    create it rather than let it be discovered later.

    One function rather than the same block in two endpoints. `local_capture`
    had no guard at all, which is how a field report reached exactly this
    failure: a simulator erased mid-session, every HTTPS request failing, and an
    hour spent concluding that staging authentication was down. A second copy
    would be a second place to forget.

    Raises 428 when the user has not opted into automatic installation, and 500
    when they have and it failed -- proceeding anyway would recreate the state
    they opted out of.

    ``refuse=False`` is for local capture, which no longer needs the refusal
    (#354): a simulator that does not trust the CA has its TLS passed through
    rather than broken, and is reported per simulator. It still installs when
    ``auto_install_cert`` says to, and an install that fails leaves that
    simulator passed through and reported, not the call failed.
    """
    if skip:
        return

    from server.config import get_auto_install_cert
    from server.proxy.cert_preflight import refusal_detail, simulators_without_cert

    controller = getattr(request.app.state, "device_controller", None)
    missing = await simulators_without_cert(controller)
    if not missing:
        return

    if not get_auto_install_cert():
        if not refuse:
            return
        # 428: the request is fine, the world is not ready for it yet.
        raise HTTPException(status_code=428, detail=refusal_detail(missing))

    from server.proxy.cert_manager import install_cert

    for dev in missing:
        try:
            await install_cert(controller, dev["udid"], device_name=dev["name"])
            _proxy_logger.info(
                "Auto-installed the CA on %s (%s)", dev["name"], dev["udid"][:8],
            )
        except Exception as e:
            if not refuse:
                _proxy_logger.warning(
                    "auto_install_cert is set but installing the CA on %s failed; "
                    "its TLS will be passed through: %s", dev["name"], e,
                )
                continue
            raise HTTPException(
                status_code=500,
                detail=(
                    f"auto_install_cert is set but installing the CA on "
                    f"{dev['name']} failed: {e}"
                ),
            ) from e


@router.post("/configure-system", response_model=SystemProxyInfo)
@logged_action("configure_system", category="proxy")
async def configure_system(
    request: Request, body: ConfigureSystemProxyRequest | None = None,
) -> SystemProxyInfo:
    """Manually configure macOS system proxy to route through mitmproxy."""
    import asyncio

    from server.lifecycle.state import read_state

    adapter = request.app.state.proxy_adapter
    if adapter is None or not adapter.is_running:
        raise HTTPException(status_code=503, detail="Proxy is not running")

    state = read_state()
    if state and state.get("system_proxy_configured"):
        raise HTTPException(status_code=409, detail="System proxy already configured by Quern")

    interface_override = body.interface if body else None
    skip_cert_check = body.skip_cert_check if body else False

    await _ensure_ca_is_trusted(request, skip=skip_cert_check)

    try:
        snap = await asyncio.to_thread(
            detect_and_configure, adapter.listen_port, interface_override,
        )
    except subprocess.CalledProcessError as e:
        raise HTTPException(status_code=500, detail=f"networksetup failed: {e.stderr}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

    if not snap:
        raise HTTPException(
            status_code=500,
            detail="Could not detect active network interface. "
            "Pass 'interface' in the request body.",
        )

    try:
        update_state(
            system_proxy_configured=True,
            system_proxy_interface=snap.interface,
            system_proxy_snapshot=snap.to_dict(),
        )
    except Exception:
        _proxy_logger.debug("Could not update state file (test mode?)", exc_info=True)

    return SystemProxyInfo(
        configured=True,
        interface=snap.interface,
        original_state="enabled" if snap.http_proxy_enabled else "disabled",
        deprecations=_deprecations(body),
    )


@router.post("/unconfigure-system", response_model=SystemProxyRestoreInfo)
@logged_action("unconfigure_system", category="proxy")
async def unconfigure_system(request: Request) -> SystemProxyRestoreInfo:
    """Restore macOS system proxy to its pre-Quern state."""
    import asyncio

    from server.lifecycle.state import read_state

    state = read_state()
    if not state or not state.get("system_proxy_configured"):
        raise HTTPException(status_code=409, detail="System proxy is not configured by Quern")

    snapshot_data = state.get("system_proxy_snapshot")
    if not snapshot_data:
        raise HTTPException(
            status_code=500,
            detail="No snapshot found — cannot restore. Manually disable system proxy.",
        )

    snap = SystemProxySnapshot.from_dict(snapshot_data)
    try:
        await asyncio.to_thread(restore_system_proxy, snap)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to restore: {e}")

    try:
        update_state(
            system_proxy_configured=False,
            system_proxy_interface=None,
            system_proxy_snapshot=None,
        )
    except Exception:
        _proxy_logger.debug("Could not update state file (test mode?)", exc_info=True)

    return SystemProxyRestoreInfo(
        restored=True,
        interface=snap.interface,
        restored_to="enabled" if snap.http_proxy_enabled else "disabled",
    )


# ---------------------------------------------------------------------------
# Flows — IMPORTANT: /flows/summary MUST come before /flows/{flow_id}
# to avoid FastAPI treating "summary" as a flow_id path parameter.
# ---------------------------------------------------------------------------


def _flow_completeness(
    flow_store,
    since: datetime | None,
    *,
    simulator_udid: str | None = None,
    client_ip: str | None = None,
    device_serial: str | None = None,
) -> dict:
    """`truncated` and `complete_after` for an answer drawn from the flow store.

    The store evicts its oldest flows at capacity and, until #318, nothing
    reading it could tell "no such request" from "that request was evicted".
    Narrowed by the device the caller filtered on, so another device's
    traffic being shed does not flag this one's.
    """
    through = flow_store.evicted_through(
        simulator_udid=simulator_udid, client_ip=client_ip,
        device_serial=device_serial,
    )
    return {
        "truncated": not flow_store.is_complete_since(
            since, simulator_udid=simulator_udid, client_ip=client_ip,
            device_serial=device_serial,
        ),
        "complete_after": through,
    }


def _refuse_client_ip_if_blind(client_ip: str | None) -> None:
    """A `client_ip` filter names a LAN address, which no reservation covers:
    on a blind server it reported eviction timing for any address (review)."""
    if client_ip and visibility.blind_for():
        raise HTTPException(status_code=403, detail=(
            "client_ip filters are not available to client keys on a blind server; "
            "filter by simulator_udid or device_serial"))


@router.get("/flows", response_model=FlowQueryResponse)
async def query_flows(
    request: Request,
    host: str | None = None,
    hosts: list[str] | None = Query(default=None),
    exclude_hosts: list[str] | None = Query(default=None),
    path_contains: str | None = None,
    method: str | None = None,
    status_min: int | None = None,
    status_max: int | None = None,
    has_error: bool | None = None,
    scheme: FlowScheme | None = None,
    since: UtcDatetime | None = None,
    until: UtcDatetime | None = None,
    device_id: str = "",
    simulator_udid: str | None = None,
    device_serial: str | None = None,
    client_ip: str | None = None,
    detail: str = Query(default="full", pattern=r"^(full|summary)$"),
    limit: int = Query(default=100, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
    reveal: str | None = None,
) -> FlowQueryResponse:
    """Query captured HTTP flows with filters and pagination. Secret headers
    and query parameters are redacted (#742): `reveal` names those to show,
    comma-separated, or `true` for all."""
    _refuse_client_ip_if_blind(client_ip)
    flow_store = request.app.state.flow_store
    if flow_store is None:
        return _with_tls_note(request, simulator_udid, scheme=scheme,
                              response=FlowQueryResponse(total=0, has_more=False))

    params = FlowQueryParams(
        host=host,
        hosts=hosts,
        exclude_hosts=exclude_hosts,
        path_contains=path_contains,
        method=method,
        status_min=status_min,
        status_max=status_max,
        has_error=has_error,
        scheme=scheme,
        since=since,
        until=until,
        device_id=device_id,
        simulator_udid=simulator_udid,
        device_serial=device_serial,
        client_ip=client_ip,
        limit=limit,
        offset=offset,
    )

    flows, total = await flow_store.query(params, visibility.flow_filter(visibility.data_view()))
    has_more = (offset + limit) < total
    # No exemption for a full first page, deliberately. Its flows are the
    # newest N and all present, but `total` and `has_more` count only what
    # survived: with 8 matching flows and 3 evicted, `limit=5` answered
    # "total 5, has_more false, truncated false" -- all of them, nothing lost.
    # `tail` on the log tools is an explicit request for "the newest N"; this
    # is the default mode of every flow query. The way to a clean answer is
    # scoping `since` to the window that matters (#318 review).
    completeness = _flow_completeness(
        flow_store, since, simulator_udid=simulator_udid, client_ip=client_ip,
        device_serial=device_serial,
    )
    flows, redaction = _shown(flows, reveal)

    if detail == "summary":
        from server.models import FlowSummaryItem

        summaries = [
            FlowSummaryItem(
                id=f.id,
                timestamp=f.timestamp,
                method=f.request.method,
                url=f.request.url,
                host=f.request.host,
                path=f.request.path,
                status_code=f.response.status_code if f.response else None,
                error=f.error,
                total_ms=f.timing.total_ms if f.timing else None,
            )
            for f in flows
        ]
        return _with_tls_note(request, simulator_udid, scheme=scheme, response=FlowQueryResponse(
            flow_summaries=summaries, total=total, has_more=has_more, **completeness,
            **redaction,
        ))

    return _with_tls_note(request, simulator_udid, scheme=scheme, response=FlowQueryResponse(
        flows=flows, total=total, has_more=has_more, **completeness, **redaction,
    ))


@router.get("/flows/summary", response_model=FlowSummaryResponse)
async def flow_summary(
    request: Request,
    window: str = Query(default="5m", pattern=r"^(30s|1m|5m|15m|1h)$"),
    host: str | None = None,
    since_cursor: str | None = None,
    simulator_udid: str | None = None,
    device_serial: str | None = None,
    client_ip: str | None = None,
) -> FlowSummaryResponse:
    """Get an LLM-optimized summary of recent HTTP traffic."""
    _refuse_client_ip_if_blind(client_ip)
    flow_store = request.app.state.flow_store
    if flow_store is None:
        return _with_tls_note(request, simulator_udid, generate_flow_summary(
            [], window=window, host=host,
            simulator_udid=simulator_udid, client_ip=client_ip,
        ))

    now = datetime.now(UTC)
    # Snapshot before reading, and read only up to it. Defensive today -- the
    # store's lock is never held across an await -- but it keeps the delta
    # exact if that changes.
    upto = flow_store.clock.now
    cursor = parse_any_cursor(since_cursor) if since_cursor else None
    if since_cursor and cursor is None:
        raise HTTPException(status_code=400, detail="Invalid cursor")
    # A cursor from another run, or one ahead of anything this store has
    # numbered -- mangled or invented, since no real cursor can be -- cannot
    # be honoured. Read as-is, the second answered "nothing new" with every
    # flag clean (review of #317).
    cursor_reset = isinstance(cursor, ArrivalCursor) and (
        cursor.boot != flow_store.clock.boot or cursor.seq > upto
    )
    arrival_after: int | None = None

    if isinstance(cursor, ArrivalCursor) and not cursor_reset:
        # Every flow that finished since the last summary. The timestamp
        # cursor this replaces was the newest *request start* seen, so any
        # request still running when a summary was taken finished with an
        # earlier stamp and no delta ever returned it -- routine for an app
        # with overlapping requests (#317).
        arrival_after = cursor.seq
        since_ts = None
        flows = await flow_store.flows_between(cursor.seq, upto)
    elif isinstance(cursor, TimestampCursor):
        # An old cursor: read as it always was. The response carries an
        # arrival cursor, so the next call is exact.
        since_ts = cursor.at
        flows = await flow_store.get_since(since_ts, upto)
    else:
        duration = WINDOW_DURATIONS.get(window, timedelta(minutes=5))
        since_ts = now - duration
        flows = await flow_store.get_since(since_ts, upto)

    allowed = visibility.flow_filter(visibility.data_view())
    if allowed is not None:
        flows = [f for f in flows if allowed(f)]
    # The summary prints paths and URLs: their secret query parameters are
    # redacted as every flow answer's are (#742).
    flows, _ = redact.redact_flows(flows)
    summary = generate_flow_summary(
        flows, window=window, host=host,
        simulator_udid=simulator_udid, device_serial=device_serial,
        client_ip=client_ip,
    )
    summary.cursor = make_arrival_cursor(flow_store.clock, upto)
    summary.cursor_reset = cursor_reset
    completeness = _flow_completeness(
        flow_store, since_ts, simulator_udid=simulator_udid, client_ip=client_ip,
        device_serial=device_serial,
    )
    if arrival_after is not None:
        # Exact, because the store evicts in arrival order -- and narrowed by
        # device like the window path, or another device's flood flags every
        # filtered delta, the always-on flag #318 removed (review of #317).
        completeness["truncated"] = flow_store.last_evicted_seq_for(
            simulator_udid=simulator_udid, client_ip=client_ip,
            device_serial=device_serial,
        ) > arrival_after
    summary.truncated = completeness["truncated"]
    summary.complete_after = completeness["complete_after"]
    if summary.truncated:
        # In the prose too: it is what a reader takes in first, and counts
        # presented as whole when they are not are the misreading at issue.
        summary.summary = (
            "Flows that finished since the last summary were evicted before "
            "this summary, so the counts below may be low. "
            if arrival_after is not None else
            "Flows in this window were evicted before this summary, so the "
            "counts below may be low. "
        ) + summary.summary
    return _with_tls_note(request, simulator_udid, summary)


@router.get("/flows/pending")
async def pending_flows(
    request: Request,
    simulator_udid: str | None = None,
    device_serial: str | None = None,
    client_ip: str | None = None,
) -> dict:
    """Requests that have started and have no response yet, oldest first (#364).

    A flow is stored only when its response arrives or it fails, so a request
    the server never answers appears nowhere else while it hangs. Each comes
    with its age; `evicted` counts any pushed out by the bound, so a list
    that is not all of them says so.
    """
    _refuse_client_ip_if_blind(client_ip)
    from server.api.trace import _proxy_is_running

    flow_store = request.app.state.flow_store
    if flow_store is None:
        return {"pending": [], "evicted": 0, "proxy_running": False}
    now = datetime.now(UTC)
    rows = []
    allowed = visibility.flow_filter(visibility.data_view())
    for flow in flow_store.pending():
        if allowed is not None and not allowed(flow):
            continue
        if simulator_udid and flow.simulator_udid != simulator_udid:
            continue
        if device_serial and flow.device_serial != device_serial:
            continue
        if client_ip and flow.client_ip != client_ip:
            continue
        rows.append({
            "id": flow.id, "started_at": flow.timestamp.isoformat(),
            "age_s": round((now - flow.timestamp).total_seconds(), 1),
            "started_monotonic": flow.started_monotonic,
            # Redacted, as every flow answer is (#742): a URL's token is no
            # less a secret here. No reveal: the full flow has one.
            "method": flow.request.method, "url": redact.redact_text(flow.request.url),
            "host": flow.request.host, "source_process": flow.source_process,
            "simulator_udid": flow.simulator_udid, "device_serial": flow.device_serial,
            "client_ip": flow.client_ip,
        })
    return {"pending": rows, "evicted": flow_store.pending_evicted,
            "proxy_running": _proxy_is_running(request)}


@router.get("/flows/stream")
async def stream_flows(
    request: Request,
    host: str | None = None,
    method: str | None = None,
    device_id: str | None = None,
    simulator_udid: str | None = None,
    reveal: str | None = None,
) -> EventSourceResponse:
    """Stream flow events in real time via Server-Sent Events. Their URLs'
    secret query parameters are redacted (#742) unless `reveal` names them.

    Emits lightweight FlowEvent payloads (no headers or bodies).
    Use GET /proxy/flows/{id} to fetch full details for a flow.
    """
    flow_store = request.app.state.flow_store
    # Blind (#254): judged per flow against the caller's devices as they are
    # now, with the address map read once for the stream.
    caller = visibility.current_caller()
    blind = visibility.blind_for(caller)
    seen = visibility.Refreshing(caller, flows=True) if blind else None

    def matches_filter(flow: FlowRecord) -> bool:
        if seen is not None and not seen.flow(flow):
            return False
        if host and flow.request.host != host:
            return False
        if method and flow.request.method.upper() != method.upper():
            return False
        if device_id and flow.device_id != device_id:
            return False
        if simulator_udid and flow.simulator_udid != simulator_udid:
            return False
        return True

    async def event_generator():
        if flow_store is None:
            yield {
                "event": "error",
                "data": json.dumps({"message": "Proxy not running"}),
            }
            return

        # With the client's filter, so flows it did not ask for never take a
        # slot and are never counted as missed.
        queue = flow_store.subscribe(matches_filter)
        notice = DropNotice()
        try:
            while True:
                if await request.is_disconnected():
                    break
                # A client that fell behind used to be unsubscribed without a
                # word while its heartbeats carried on, so the stream looked
                # live and merely quiet, for good. Now it loses only what did
                # not fit, and is told how much (#255).
                if (due := notice.due(flow_store.missed(queue))) is not None:
                    yield {"event": "dropped", "data": json.dumps(due)}
                try:
                    flow = await asyncio.wait_for(
                        queue.get(), timeout=15.0,
                    )
                    if matches_filter(flow):
                        event = redact.redact_urls(FlowEvent.from_flow(flow), reveal)
                        yield {
                            "event": "flow",
                            "data": event.model_dump_json(),
                        }
                except TimeoutError:
                    yield {
                        "event": "heartbeat",
                        # Blind: no store size, which counts everyone's flows.
                        "data": json.dumps({
                            "time": datetime.now(UTC).isoformat(),
                            **({} if blind else {"store_size": flow_store.size}),
                            "total_dropped": flow_store.dropped(queue),
                        }),
                    }
        finally:
            flow_store.unsubscribe(queue)

    return EventSourceResponse(event_generator())


@router.post("/flows/wait", response_model=WaitForFlowResponse)
@logged_action("wait_for_flow", category="proxy")
async def wait_for_flow(request: Request, body: WaitForFlowRequest) -> WaitForFlowResponse:
    """Block until a flow matching the filters appears, or timeout."""
    import asyncio
    import time

    flow_store = request.app.state.flow_store

    # Default since to now - 5s to catch flows that completed just before the call
    effective_since = body.since or (datetime.now(UTC) - timedelta(seconds=5))

    _refuse_client_ip_if_blind(body.client_ip)
    start = time.monotonic()
    polls = 0
    allowed = visibility.flow_filter(visibility.data_view())

    while True:
        polls += 1

        if flow_store is not None:
            params = FlowQueryParams(
                host=body.host,
                path_contains=body.path_contains,
                method=body.method,
                status_min=body.status_min,
                status_max=body.status_max,
                has_error=body.has_error,
                scheme=body.scheme,
                simulator_udid=body.simulator_udid,
                device_serial=body.device_serial,
                client_ip=body.client_ip,
                since=effective_since,
                limit=1,
            )
            # Inside the store, so another caller's match cannot end the wait.
            flows, _ = await flow_store.query(params, allowed)
            if flows:
                # Found, so nothing was missed that matters -- but the mark is
                # still reported as it is. Null means "nothing was evicted",
                # and saying that after evictions would be a false statement
                # sitting next to a true answer (review).
                (shown,), redaction = _shown([flows[0]], body.reveal)
                return _with_tls_note(
                    request, body.simulator_udid, scheme=body.scheme, response=WaitForFlowResponse(
                    matched=True,
                    flow=shown,
                    **redaction,
                    elapsed_seconds=round(time.monotonic() - start, 3),
                    polls=polls,
                    truncated=False,
                    complete_after=flow_store.evicted_through(
                        simulator_udid=body.simulator_udid, client_ip=body.client_ip,
                        device_serial=body.device_serial,
                    ),
                ))

        elapsed = time.monotonic() - start
        if elapsed >= body.timeout:
            # A timeout is "it never came" only if the store kept everything
            # that arrived since the wait began. On a busy proxy a matching
            # flow can arrive and be evicted between two polls, and the wait
            # then reported that the request never happened (#318).
            completeness = (
                _flow_completeness(
                    flow_store, effective_since,
                    simulator_udid=body.simulator_udid, client_ip=body.client_ip,
                    device_serial=body.device_serial,
                )
                if flow_store is not None else {}
            )
            return _with_tls_note(
                request, body.simulator_udid, scheme=body.scheme, response=WaitForFlowResponse(
                matched=False,
                elapsed_seconds=round(elapsed, 3),
                polls=polls,
                **completeness,
            ))

        await asyncio.sleep(body.interval)


@router.post("/capture/start", response_model=CaptureStartResponse)
@logged_action("start_capture", category="proxy")
async def start_capture(request: Request, body: CaptureStartRequest) -> CaptureStartResponse:
    """Start a capture session to bracket a UI action and isolate its flows."""
    from server.proxy import sim_tls

    manager = request.app.state.capture_sessions
    warnings: list[str] = []
    if body.simulator_udid:
        try:
            check = await sim_tls.ensure_capturable(
                request.app, body.simulator_udid, allow_passthrough=body.allow_passthrough,
            )
        except sim_tls.CaptureNotReady as e:
            raise HTTPException(status_code=e.status_code, detail=e.detail) from e
        warnings = check.warnings
    try:
        session = manager.start(body)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))
    response = _with_tls_note(request, body.simulator_udid, CaptureStartResponse(
        session_id=session.id, start_time=session.start_time,
    ))
    if warnings:
        # On the note, where a caller of this endpoint already looks.
        response.simulator_tls_note = " ".join(
            [*warnings, *([response.simulator_tls_note] if response.simulator_tls_note else [])])
    return response


@router.post("/capture/stop", response_model=CaptureStopResponse)
@logged_action("stop_capture", category="proxy")
async def stop_capture(request: Request, body: CaptureStopRequest) -> CaptureStopResponse:
    """Stop a capture session and return the flows captured during that window."""
    manager = request.app.state.capture_sessions
    flow_store = request.app.state.flow_store
    # Read before `stop`, which ends the session and forgets its filter.
    udid = manager.simulator_udid(body.session_id)
    # Addressed by a session id in the body, so no device reached the access
    # middleware: stopping the capture of a held device is checked here (#254).
    from server import device_access

    if udid:
        device_access.check(udid)
    else:
        # A capture of every device's traffic: Mac-wide (#254, phase 2).
        device_access.require_owner("stopping a capture session with no simulator_udid")
    if flow_store is None:
        return _with_tls_note(request, udid, CaptureStopResponse(
            session_id=body.session_id, duration_seconds=0, total_flows=0,
        ))
    try:
        stopped = await manager.stop(body.session_id, flow_store)
        flows, redaction = _shown(stopped.flows, body.reveal)
        update: dict = {"flows": flows}
        if stopped.flow_summaries is not None:
            # Summary rows carry URLs too, built from the stored flows (review).
            rows, row_names = redact.redact_summaries(stopped.flow_summaries, body.reveal)
            update["flow_summaries"] = rows
            names = sorted(set(redaction["redacted"] or []) | set(row_names))
            redaction = {**redaction, "redacted": names or None,
                         # Summary rows carry no bodies: only their URLs.
                         "redaction_note": redact.note(names, None)}
        return _with_tls_note(request, udid, stopped.model_copy(update={**update, **redaction}))
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.get("/flows/{flow_id}", response_model=FlowRecord)
async def get_flow(request: Request, flow_id: str, reveal: str | None = None) -> FlowRecord:
    """Get full details for a single captured flow."""
    flow_store = request.app.state.flow_store
    if flow_store is None:
        raise HTTPException(status_code=404, detail="Flow store not available")

    flow = await flow_store.get(flow_id)
    allowed = visibility.flow_filter(visibility.data_view())
    if allowed is not None and (flow is None or not allowed(flow)):
        # Blind (#254): another's flow reads as one that does not exist, in
        # the same words -- without the eviction note, which differs from it
        # and counts everyone's flows (review).
        raise HTTPException(status_code=404, detail=f"Flow {flow_id} not found")
    if flow is None:
        detail = f"Flow {flow_id} not found"
        # Not found and evicted look the same from here; say which is possible.
        # An id taken from an earlier query is exactly what eviction removes.
        if flow_store.evicted:
            detail += (
                f". The store has evicted {flow_store.evicted} flows at its "
                f"capacity of {flow_store.max_size}, oldest first, so this one "
                "may have been evicted rather than never captured."
            )
        raise HTTPException(status_code=404, detail=detail)
    # Redacted as shown (#742): `reveal` names what to show, or `true`.
    (shown,), redaction = _shown([flow], reveal)
    return shown.model_copy(update=redaction)


# ---------------------------------------------------------------------------
# Filter
# ---------------------------------------------------------------------------


@router.post("/filter")
@logged_action("set_proxy_filter", category="proxy")
async def set_proxy_filter(request: Request, body: dict) -> dict[str, str]:
    """Set a host filter on the proxy addon."""
    proxy_adapter = request.app.state.proxy_adapter
    if proxy_adapter is None or not proxy_adapter.is_running:
        raise HTTPException(status_code=503, detail="Proxy is not running")

    host = body.get("host")
    if host:
        await proxy_adapter.broadcast({"action": "set_filter", "host": host})
        return {"status": "accepted", "filter": host}
    else:
        await proxy_adapter.broadcast({"action": "clear_filter"})
        return {"status": "accepted", "filter": "none"}


# ---------------------------------------------------------------------------
# Local capture
# ---------------------------------------------------------------------------


@router.post("/local-capture", response_model=ProxyStatusResponse)
@logged_action("set_local_capture", category="proxy")
async def set_local_capture(
    request: Request, body: LocalCaptureRequest,
) -> ProxyStatusResponse:
    """Set the local capture process list. Restarts the proxy to apply.

    Body: {"processes": ["Metatext", "MobileSafari"], "skip_cert_check": false}
    Empty list disables local capture.

    Does not refuse over the CA (#354). A booted simulator that does not trust
    it has its TLS passed through, undecrypted, instead of failing every HTTPS
    request; `simulator_tls` on the response says which simulators are
    decrypted and which are not. With `auto_install_cert` set it installs the
    CA first, so every simulator is decrypted. `skip_cert_check` is deprecated
    (#414): it widens decryption to simulators the check could not vouch for,
    never to one known not to trust the CA. Disabling capture is never refused.
    """
    # FastAPI rejects a missing or non-list `processes` with 422 before this
    # runs; only the empty-string filtering is left to do.
    processes = [p for p in body.processes if p]

    # Before the CA gate, so a refused request cannot install a root CA on
    # its way to being refused.
    leading = leading_exclusion(processes)
    if leading and not body.whole_mac:
        raise HTTPException(
            status_code=400,
            detail=whole_mac_refusal(leading, "whole_mac: true"),
        )

    # Widened unless the caller said `only`. Naming an app used to replace the
    # list, silently dropping the process its web traffic actually leaves
    # through -- and the result was zero flows with no error, which reads
    # exactly like an app that made no requests.
    added_defaults: list[str] = []
    if not body.only:
        processes, added_defaults = with_capture_minimum(processes)

    adapter = request.app.state.proxy_adapter
    if adapter is None:
        raise HTTPException(status_code=503, detail="Proxy adapter not configured")

    # The same gate `configure_system` has had. This path had none, and it is
    # the one the field report used: local capture routes a process's traffic
    # through the proxy just as surely, so a device that does not trust the CA
    # fails every HTTPS request with nothing pointing at the proxy.
    #
    # Only when enabling. Clearing the list stops capture, which cannot create
    # the broken state and must never be refused because of it -- that would
    # trap someone in exactly the situation they are trying to leave.
    if processes:
        # Not a refusal any more (#354): a simulator that does not trust the CA
        # has its TLS passed through instead of failing, and `simulator_tls` on
        # the response says which. `skip_cert_check` is deprecated (#414): it
        # widens decryption to simulators the check could not vouch for, never
        # to one known not to trust the CA.
        await _ensure_ca_is_trusted(
            request, skip=body.skip_cert_check, refuse=False,
        )
    request.app.state.decrypt_all_simulators = bool(body.skip_cert_check)

    # Say what this replaced. `set` semantics are right -- but they are silent,
    # and the response echoes only the new list, so dropping a process looks
    # identical to adding one. An agent told "capture MobileSafari" will send
    # `["MobileSafari"]` and delete whatever else was being watched without
    # either side noticing. The defaults are the common casualty: they are
    # applied only when nothing is specified, so naming one process removes
    # them and web-view traffic stops being captured.
    previous = list(getattr(request.app.state, "local_capture_processes", []) or [])
    removed = [p for p in previous if p not in processes]
    if removed:
        _proxy_logger.warning(
            "local_capture no longer includes %s (now %s). The web-view "
            "minimum is kept for you; everything else is set rather than "
            "merged, so pass every process you want captured.",
            ", ".join(removed), ", ".join(processes) or "nothing",
        )

    # Update app state
    request.app.state.local_capture_processes = processes

    # Persist to config
    from server.config import set_local_capture_processes
    set_local_capture_processes(processes)

    # `state.json` too, because `quern status` reads it and would otherwise
    # report the list as it was at boot. That matters most for
    # `local_capture_added`: start-up records what *it* added, and leaving
    # that behind after a runtime change lists processes beneath a capture
    # list that no longer contains them -- a stale record presented as
    # current fact, which is the failure this file already warns about for
    # certificate trust. Both fields move together or neither should.
    update_state(
        local_capture=processes,
        local_capture_added=added_defaults or [],
    )

    # The list is a launch argument, so a running proxy restarts to apply it
    # (on macOS a live mode change leaves the redirector on the old list). The
    # restart keeps mocks, bypass patterns and the intercept (#562); what it
    # cannot keep -- open connections, held flows -- the response says.
    # Always through `restart()`, which decides under the rules lock: a check
    # of `is_running` out here could see a start that is still spawning --
    # launching with the old list -- or one that finished, which
    # `reconfigure()` then refuses. A stopped proxy is reconfigured, not
    # started, and gives None.
    restart = await adapter.restart(local_capture_processes=processes)

    # Update state file
    try:
        update_state(local_capture=processes)
    except Exception:
        _proxy_logger.debug("Could not update state file", exc_info=True)

    status = await _get_proxy_status(request)
    # Carried on the response, not only in the log. The mistake this guards
    # against -- naming an app and losing its web traffic -- produces zero
    # flows and no error, so the moment of the call is the only place a
    # caller can still connect cause to effect.
    status.capture_added = added_defaults or None
    status.capture_removed = removed or None
    status.deprecations = _deprecations(body)
    if restart is not None:
        status.restart = ProxyRestart(
            connections_reset=True,
            held_flows_released=restart["held_flows_released"],
            restored=restart["restored"],
            confirmed=restart["confirmed"],
        )
    return status
