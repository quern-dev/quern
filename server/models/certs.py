"""Proxy CA certificate state, verification and installation on devices."""

from __future__ import annotations

from pydantic import (
    BaseModel,
    Field,
)


class WifiProxyNetworkConfig(BaseModel):
    """Proxy config recorded for a single Wi-Fi network (keyed by SSID)."""

    proxy_host: str
    proxy_port: int
    client_ip: str | None = None
    set_at: str | None = None


class DeviceCertState(BaseModel):
    """State of mitmproxy CA certificate installation for a device."""

    #: Optional, because a writer that does not know the name omits it.
    #:
    #: Required until 0.18.1, which made a recorded Wi-Fi proxy config
    #: invisible. `record_device_proxy_config` writes the config and nothing
    #: else -- it has no device name to hand -- so building this model raised,
    #: `_get_proxy_status` caught it, and the device vanished from `cert_setup`
    #: entirely. Everything that record exists to feed went with it:
    #: `wifi_proxy_stale`, `active_wifi_network`, and the host/port/client_ip a
    #: user set up by hand. The only trace was a log line calling the entry
    #: "invalid stored fields", which points at corruption rather than at a
    #: field nobody wrote.
    #:
    #: It also contradicted the rule 4b7bbf0 established on the write side:
    #: omit a name you do not know rather than assert "Unknown Device". This is
    #: the read side catching up.
    name: str | None = None
    cert_installed: bool = False
    fingerprint: str | None = None
    installed_at: str | None = None  # ISO 8601 timestamp
    verified_at: str | None = None  # Last SQLite check timestamp
    # Per-network proxy config (keyed by SSID)
    wifi_proxy_configs: dict[str, WifiProxyNetworkConfig] | None = None
    # Computed at read time
    wifi_proxy_stale: bool = False
    active_wifi_network: str | None = None  # SSID whose config is currently active
    #: Recorded as installed, but the device does not currently trust the CA.
    #:
    #: The usual cause is an erase: it recreates the TrustStore empty and leaves
    #: this record untouched, so `cert_installed` keeps saying true. A field
    #: report had one 10.5 hours out of date, read `cert_installed: true`, and
    #: reasonably moved on -- then spent the next hour concluding that staging
    #: authentication was down, because every HTTPS request from that simulator
    #: failed with nothing pointing at the proxy.
    #:
    #: Only ever set for a device that was actually checked and found wanting.
    #: A shutdown simulator is not checked, and absence of this flag therefore
    #: means "not contradicted" rather than "verified".
    cert_trust_stale: bool = False


class CertStatusResponse(BaseModel):
    """Response from GET /api/v1/proxy/cert/status."""

    cert_exists: bool
    cert_path: str
    fingerprint: str | None = None
    devices: dict[str, DeviceCertState] = Field(default_factory=dict)


class CertVerifyRequest(BaseModel):
    """Request body for POST /api/v1/proxy/cert/verify."""

    udid: str | None = None  # If None, verify all simulators (booted + shutdown)
    state: str | None = "booted"  # "booted", "shutdown", or None for all
    device_type: str | None = "simulator"  # "simulator", "device", or None for all


class DeviceCertInstallStatus(BaseModel):
    """Installation status for a single device."""

    udid: str
    name: str
    cert_installed: bool
    fingerprint: str | None = None
    verified_at: str  # ISO 8601 timestamp
    #: Simulators: "installed", "not_installed", "never_booted", "error".
    #: Physical iPhones, checked by traffic: "verified_via_traffic",
    #: "proxy_not_configured", "unverified_no_client_ip",
    #: "unverified_proxy_not_running", "unverified_no_traffic" (set up, nothing
    #: seen yet: wait or use the app) and "unverified_proxy_address_stale" (its
    #: proxy points at an address this Mac no longer has: reconfigure, #150).
    status: str = "unknown"


class CertVerifyResponse(BaseModel):
    """Response from POST /api/v1/proxy/cert/verify."""

    verified: bool
    devices: list[DeviceCertInstallStatus]
    erased_devices: list[str] = Field(default_factory=list)  # UDIDs where erase was detected


class CertInstallRequest(BaseModel):
    """Request body for POST /api/v1/proxy/cert/install."""

    udid: str | None = None  # If None, install on all booted devices
    force: bool = False  # Force reinstall even if already installed
