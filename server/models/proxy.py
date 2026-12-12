"""Proxy status and configuration: local capture, system proxy, TLS rejections
and session capture.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import (
    BaseModel,
    Field,
)

from server.models.certs import DeviceCertState


class InterfaceInfo(BaseModel):
    """One active Mac network interface with its IPv4 address.

    Returned in ``ProxyStatusResponse.local_ips`` to disambiguate which Mac
    IP to advertise when the host has multiple interfaces on different
    subnets (Wi-Fi + Ethernet to different networks). The default-route
    interface — what ``local_ip`` reflects — is correct for outbound
    traffic but not necessarily reachable from a physical device on the
    *other* interface's subnet.
    """

    interface: str  # BSD device name (e.g. "en0", "en10")
    ip: str  # IPv4 address
    subnet: str | None = None  # /24 containing `ip`, e.g. "192.168.31.0/24"
    is_default_route: bool = False  # OS default-route interface (matches `local_ip`)
    ssid: str | None = None  # Wi-Fi SSID when the interface is associated, else None


class LocalCaptureRequest(BaseModel):
    """Body for ``POST /proxy/local-capture``."""

    processes: list[str]
    """Process names to capture. Empty list disables local capture.

    `MobileSafari` and `com.apple.WebKit.Networking` are added automatically
    unless ``only`` is set, because naming just an app captures none of its
    web traffic and none of an OAuth hand-off to Safari.
    """
    only: bool = False
    """Capture exactly ``processes``, without adding the usual minimum.

    For a caller who means a narrow list. Phrased as what they want rather
    than as an opinion about our defaults -- ``only: true`` states an intent,
    where a ``no_defaults`` flag would state a complaint.
    """
    whole_mac: bool = False
    """Allow a list that starts with an exclusion.

    Such a list captures every process on the Mac except those excluded,
    because mitmproxy takes its starting point from the first entry. That is
    refused unless asked for by name: it is far larger than any list of
    includes, and ``["!12345"]`` reads like a narrowing rather than a widening.
    """
    skip_cert_check: bool = Field(default=False, json_schema_extra={"deprecated": True})
    """Deprecated (#414; see `SKIP_CERT_CHECK_DEPRECATION`). Widens decryption
    to simulators the trust check could not vouch for -- never one known not
    to trust the CA, which is always passed through.

    A model rather than a raw dict because this field relaxes a safety gate,
    and ``bool("false")`` is ``True`` -- an untyped body let the string
    ``"false"`` switch the check off, meaning the opposite of what was sent.
    """


class StartProxyRequest(BaseModel):
    """Body for ``POST /proxy/start``.

    A model rather than a raw dict because `system_proxy` begins routing the
    machine's traffic through us and `skip_cert_check` disables a safety gate.
    An untyped body read either with `bool(...)`, and `bool("false")` is True --
    the defect #152 had to fix on the local-capture path for the same reason.
    """

    port: int | None = None
    listen_host: str | None = None
    system_proxy: bool | None = None
    """Configure the macOS system proxy as part of starting.

    Optional rather than defaulted so an explicit ``null`` keeps meaning "not
    requested". The untyped body this replaced read it with
    ``body.get("system_proxy") is not None``, so a client sending null got a
    listener and no system proxy; a plain ``bool`` turns that into a 422.

    Starting the listener alone routes nothing, which is why this endpoint was
    never gated. With this flag it calls the same `detect_and_configure` that
    `configure_system` does, so it is the same routing boundary and takes the
    same cert preflight.
    """
    skip_cert_check: bool = Field(default=False, json_schema_extra={"deprecated": True})
    """Deprecated (#414; see `SKIP_CERT_CHECK_DEPRECATION`). Starts and
    configures the system proxy even when a booted simulator does not trust
    the CA, whose HTTPS then fails."""


class ConfigureSystemProxyRequest(BaseModel):
    """Body for ``POST /proxy/configure-system``."""

    interface: str | None = None
    """Network service to configure. Auto-detected when omitted."""
    skip_cert_check: bool = Field(default=False, json_schema_extra={"deprecated": True})
    """Deprecated (#414; see `SKIP_CERT_CHECK_DEPRECATION`). Configures the
    proxy even when a booted simulator does not trust the mitmproxy CA, whose
    HTTPS then fails; without it the request is refused with 428 and the
    devices are named.

    Typed rather than read off a raw dict: ``bool("false")`` is True, so a
    caller sending the string would have silently skipped the check."""


class TlsRejection(BaseModel):
    """A client refused the certificate we offered it.

    An observation, not a verdict. It records that a handshake was refused, by
    whom and for which host -- not what any device's recorded trust should
    become. `tls_failed_client` fires for *every* client-side rejection, and an
    untrusted CA is only one of the reasons.

    `alert` is kept verbatim rather than interpreted, because the reason
    matters: a certificate-pinned app on a device that trusts the CA perfectly
    well refuses too, and reporting that as "this device does not trust the
    CA" sends someone to reinstall a certificate that was never the problem.
    Pinning is L3 in docs/proposals/cert-trust-model.md and produces the
    identical symptom.

    **The alert does not separate those two on Android, and an earlier version
    of this docstring said it did.** Measured 2026-09-28 across two emulators:
    113 rejections, every one of them `certificate unknown` -- not `unknown
    ca` -- while the CA was simply not installed. Installing it turned those
    same endpoints into captured, decrypted flows, which is what proves they
    were trust failures rather than pinning. Two endpoints kept refusing
    afterwards (`accounts.google.com`, and one of two connections to
    `update.googleapis.com` -- two clients in one emulator, one pinning and
    one not), and they said `certificate unknown` as well.

    So on Android both causes produce the same alert, and the thing that
    separates them is whether the refusal survives the CA being trusted. The
    iOS side is unmeasured; the old claim may well hold there. Do not branch
    on the alert text to decide which cause it was.
    """

    sni: str | None = None
    """The host the client was trying to reach."""
    client_ip: str | None = None
    """The peer address. `127.0.0.1` for a simulator, which shares the host's
    network stack -- so this alone often cannot say which device refused."""
    source_process: str | None = None
    source_pid: int | None = None
    simulator_udid: str | None = None
    #: Android emulator serial. Without it a rejection from an
    #: emulator reads "Client <host ip>", naming the machine
    #: rather than the device, and two emulators fold together.
    device_serial: str | None = None
    """Resolved the way flows are, and the only fields that name a simulator."""
    alert: str | None = None
    """The TLS alert, verbatim and uninterpreted.

    Not a cause. On Android an untrusted CA and a pinned client both say
    `certificate unknown` -- measured -- so this narrows the possibilities
    without deciding between them.
    """
    count: int = 1
    """Handshakes refused for this (host, device) pair."""
    first_at: str | None = None
    last_at: str | None = None


class SimulatorTls(BaseModel):
    """Whether local capture decrypts a simulator's TLS or passes it through.

    Local capture spans every simulator, and a simulator that does not trust
    the mitmproxy CA would fail every HTTPS request we terminate -- so its TLS
    is passed through untouched instead (#354). Its network works; its HTTPS
    is invisible to quern. That reads exactly like an app making no requests,
    which is why each simulator's state is reported where an agent looks
    rather than only logged.
    """

    udid: str
    name: str | None = None
    tls: Literal["decrypted", "passed_through"]
    reason: str | None = None
    """Why it is passed through, or a caveat on why it is decrypted."""
    fix: str | None = None
    """How to start decrypting it, when there is a way."""
    connections_passed_through: int = 0
    """TLS connections passed through since the proxy started."""
    last_host: str | None = None


class ProxyRestart(BaseModel):
    """What restarting mitmdump did, on a response that caused it (#562).

    Changing local capture restarts the proxy. Mock rules, bypass patterns and
    the intercept come across; open connections cannot, and held flows are
    released unmodified by the old process as it exits.
    """

    connections_reset: bool = True
    held_flows_released: int = 0
    #: What was re-sent to the new process: counts of mock rules and bypass
    #: patterns, the every-device intercept's pattern and how many intercepts.
    #: Sent, not confirmed by the addon.
    #: None when the proxy did not come back up or could not be sent them --
    #: the server keeps them and sends them at the next start, and
    #: `status`/`error` say why.
    restored: dict[str, Any] | None = None
    #: The new process said it was serving and echoed every re-sent rule
    #: before the response. False when that did not happen within 5 s:
    #: traffic may not be captured or mocked yet.
    confirmed: bool = False


class SessionCaptureRequest(BaseModel):
    """Body for ``POST /proxy/session-capture`` (#558)."""

    simulator_udid: str
    """The simulator the capture is for. The caller must hold it."""
    processes: list[str]
    """Process names to capture, as for local capture. A client may not use
    exclusions (``!name``) or PIDs."""
    only: bool = False
    """Capture exactly ``processes``, without the web-view minimum."""
    allow_passthrough: bool = False
    """Capture a simulator that does not trust the CA, its HTTPS passed through."""


class SessionCaptureReleaseRequest(BaseModel):
    """Body for ``DELETE /proxy/session-capture``. Empty releases everything the
    caller's session asked for."""

    simulator_udid: str | None = None
    processes: list[str] | None = None


class SessionCaptureResponse(BaseModel):
    """What a session capture request did (#558)."""

    simulator_udid: str
    processes: list[str]
    #: The web-view minimum added to `processes`, unless `only` was set.
    capture_added: list[str] | None = None
    #: Already captured by the main proxy: nothing was started for these.
    main_proxy: list[str] = []
    #: Already captured by a session proxy another request started.
    shared: list[str] = []
    #: Captured by a session proxy this request started.
    started: list[str] = []
    #: Whether the started proxy said it was capturing with the proxy's rules
    #: applied; None when none was started.
    confirmed: bool | None = None
    simulator_tls: SimulatorTls | None = None
    warnings: list[str] = []


class InterceptRuleInfo(BaseModel):
    """One intercept that is set."""

    rule_id: str
    pattern: str
    simulator_udid: str | None = None
    """The device it holds requests from; None for every device."""
    owner: str | None = None
    """Who set it (#650): a client key's label, or "owner"; None when unknown."""
    session: str | None = None
    """The held session that set it, whose end ends it; None for one set with
    no session (curl, a script), which stays until cleared."""
    session_opened: str | None = None
    """When that session was opened (ISO 8601): one opening of a session name
    from the next, since a name can be opened again after it ended (#656)."""


class ProxyStatusResponse(BaseModel):
    """Response from GET /api/v1/proxy/status."""

    status: str  # "running", "stopped", "error"
    #: Deprecated options the request that produced this used (`skip_cert_check`).
    deprecations: list[str] | None = None
    #: What `POST /proxy/local-capture` just changed, and nothing on the
    #: plain status read. The caller who made the change is the one who needs
    #: to see it, and a server log entry is not where they are looking: an
    #: agent reads the response body and nothing else.
    capture_added: list[str] | None = None
    capture_removed: list[str] | None = None
    port: int = 9101
    listen_host: str = "0.0.0.0"
    started_at: datetime | None = None
    #: Flows held right now -- what survived, not what arrived. On a busy
    #: proxy the store turns over and this stays at capacity while traffic is
    #: lost; `flow_store` says how much.
    flows_captured: int = 0
    #: The flow store's capacity, intake, evictions and the span it still
    #: holds, so capture outrunning the store is visible rather than inferred
    #: from queries coming back short (#318).
    flow_store: dict[str, Any] | None = None
    active_filter: str | None = None
    active_intercept: str | None = None
    """The first every-device intercept's pattern, or None; every intercept,
    scoped ones and any further every-device ones included, is in
    `intercepts` (#646)."""
    intercepts: list[InterceptRuleInfo] = Field(default_factory=list)
    held_flows_count: int = 0
    tls_rejections: list[TlsRejection] = Field(default_factory=list)
    """Clients that refused our certificate since the proxy started."""
    simulator_tls: list[SimulatorTls] | None = None
    """Per booted simulator, whether local capture decrypts its TLS or passes
    it through because it does not trust the CA. None when local capture is
    off. A passed-through simulator's HTTPS never appears as flows."""
    mock_rules_count: int = 0
    bypass_patterns: list[str] = Field(default_factory=list)
    error: str | None = None
    local_capture: list[str] = Field(default_factory=list)
    #: Set on a response that restarted mitmdump: what came across (#562).
    restart: ProxyRestart | None = None
    #: Session proxies running beside this one (#558), on `GET /proxy/status`
    #: only: the processes each captures, for which simulators and how many
    #: sessions. A client sees those its own capture uses.
    session_proxies: list[dict[str, Any]] | None = None
    local_ip: str | None = None
    """OS default-route IP — one entry from ``local_ips``. Convenient when
    there's only one interface; misleading in dual-interface setups. Prefer
    ``local_ips`` and per-device subnet matching when configuring a
    physical device's manual proxy."""
    local_ips: list[InterfaceInfo] = Field(default_factory=list)
    """Every active non-loopback IPv4 interface on the Mac. Pick the entry
    whose ``subnet`` matches the device's LAN IP when configuring a
    physical device's Wi-Fi proxy — the device must be on the same subnet
    as the Mac IP it talks to."""
    warnings: list[str] = Field(default_factory=list)
    """Network-state warnings the agent should surface. Currently:
    ``"multi_interface_active"`` — more than one interface is on a distinct
    /24, so ``local_ip`` is not the right answer for every device.
    ``"capture_without_cert"`` — a booted simulator does not trust the
    mitmproxy CA. Under the system proxy HTTPS from it fails with nothing
    pointing at the proxy; under local capture its TLS is passed through
    undecrypted instead -- see ``simulator_tls``.
    ``"simulator_trust_check_failed"`` — the last check could not list
    simulators, so every simulator's TLS is being passed through and
    ``simulator_tls`` may be empty for that reason, not because none are
    booted."""
    auto_install_cert: bool = False
    """Whether Quern will install the CA by itself when capture needs it.
    Reported because a persistent, silent CA-install policy would be worse
    than the failure it prevents — see ``server/config.py``."""
    system_proxy: SystemProxyInfo | None = None
    cert_setup: dict[str, DeviceCertState] | None = None  # Per-device cert status
    network_state: dict | None = None
    """Snapshot of the Mac's network identity from the background monitor —
    current SSID, current Mac IP, last-changed timestamp, and a small
    history of recent changes. When the laptop moves between networks, the
    monitor notices within ~15 seconds and updates this field; combined
    with the per-device wifi_proxy_stale flag in cert_setup, an agent
    reading this response sees both *what changed* and *which devices
    need their proxy reconfigured*."""


class SystemProxyInfo(BaseModel):
    """System proxy configuration status in API responses."""

    configured: bool
    interface: str | None = None
    original_state: str | None = None  # "enabled" or "disabled"
    #: Deprecated options this request used, each with what to use instead.
    deprecations: list[str] | None = None


class SystemProxyRestoreInfo(BaseModel):
    """System proxy restore status in API responses."""

    restored: bool
    interface: str | None = None
    restored_to: str | None = None  # "enabled" or "disabled"
