"""Captured network flows: records, queries, summaries, events, capture
sessions and waiting for a flow.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import (
    BaseModel,
    Field,
)

from server.models.common import (
    Completeness,
    Redaction,
    SimulatorTlsNote,
    UtcDatetime,
)


class FlowRequest(BaseModel):
    """HTTP request captured by the proxy."""

    method: str
    url: str
    host: str
    path: str
    headers: dict[str, str] = Field(default_factory=dict)
    body: str | None = None
    body_size: int = 0
    body_truncated: bool = False
    body_encoding: str = "utf-8"


class FlowResponse(BaseModel):
    """HTTP response captured by the proxy."""

    status_code: int
    reason: str = ""
    headers: dict[str, str] = Field(default_factory=dict)
    body: str | None = None
    body_size: int = 0
    body_truncated: bool = False
    body_encoding: str = "utf-8"


class FlowTiming(BaseModel):
    """Timing breakdown for a captured flow."""

    dns_ms: float | None = None
    connect_ms: float | None = None
    tls_ms: float | None = None
    request_ms: float | None = None
    response_ms: float | None = None
    total_ms: float | None = None


class FlowRecord(Redaction):
    """A complete HTTP flow (request + response) captured by the proxy."""

    id: str = Field(description="Unique flow identifier")
    timestamp: datetime
    #: Empty, never `"default"`. A sentinel that is not a udid compares
    #: unequal to every real one, so `owns()` reads it as FOREIGN and the
    #: trace silently discards the entry; empty reads as UNKNOWN_WORK, which
    #: is attributed on time with a caveat. Wrong-and-silent vs honest.
    device_id: str = ""
    request: FlowRequest
    response: FlowResponse | None = None
    timing: FlowTiming = Field(default_factory=FlowTiming)
    tls: dict[str, str] | None = None
    error: str | None = None
    tags: list[str] = Field(default_factory=list)
    source_process: str | None = Field(
        default=None,
        description="Process that originated the request (e.g. nsurlsessiond)",
    )
    source_pid: int | None = Field(
        default=None,
        description="PID of the originating process",
    )
    simulator_udid: str | None = Field(
        default=None,
        description="Simulator UDID if traffic came from a simulator",
    )
    started_monotonic: float | None = Field(
        default=None,
        description=(
            "When the request started, on the host's monotonic clock (Python's "
            "time.monotonic(), mach absolute time): the clock recorded video "
            "frames are stamped with, so a flow is placed against a frame with "
            "no conversion (#290, #364)."
        ),
    )
    device_serial: str | None = Field(
        default=None,
        description=(
            "Android emulator serial (e.g. emulator-5554), resolved from the "
            "process that opened the connection. Exact, like simulator_udid, "
            "and for the same reason -- an emulator's flows carry the host's "
            "address, so client_ip cannot tell two of them apart (#262)."
        ),
    )
    client_ip: str | None = Field(
        default=None,
        description="Client IP address (for physical device identification)",
    )
    mock_rule_id: str | None = Field(
        default=None,
        description=(
            "Set when a mock rule supplied this response rather than the real "
            "server; names the rule. The flow is also tagged `mocked`, so "
            "stored traffic can tell synthetic responses from real ones."
        ),
    )


class FlowQueryParams(BaseModel):
    """Parameters for querying captured flows."""

    host: str | None = None
    hosts: list[str] | None = None
    exclude_hosts: list[str] | None = None
    path_contains: str | None = None
    method: str | None = None
    status_min: int | None = None
    status_max: int | None = None
    has_error: bool | None = None
    scheme: FlowScheme | None = None
    since: UtcDatetime | None = None
    until: UtcDatetime | None = None
    #: Empty, never `"default"`. A sentinel that is not a udid compares
    #: unequal to every real one, so `owns()` reads it as FOREIGN and the
    #: trace silently discards the entry; empty reads as UNKNOWN_WORK, which
    #: is attributed on time with a caveat. Wrong-and-silent vs honest.
    device_id: str = ""
    simulator_udid: str | None = None
    #: An Android emulator's exact identity. Filtering by `client_ip` cannot
    #: narrow to one emulator -- they all arrive as the host (#262).
    device_serial: str | None = None
    client_ip: str | None = None
    detail: Literal["full", "summary"] = "full"
    limit: int = Field(default=100, ge=1, le=1000)
    offset: int = Field(default=0, ge=0)


class FlowSummaryItem(BaseModel):
    """Lightweight flow representation for detail='summary' responses."""

    id: str
    timestamp: datetime
    method: str
    url: str
    host: str
    path: str
    status_code: int | None = None
    error: str | None = None
    total_ms: float | None = None


class FlowQueryResponse(Completeness, SimulatorTlsNote, Redaction):
    """Response from flow query endpoint."""

    flows: list[FlowRecord] = []
    flow_summaries: list[FlowSummaryItem] | None = None
    total: int
    has_more: bool


class CaptureStartRequest(BaseModel):
    """Request body for POST /api/v1/proxy/capture/start."""

    id: str | None = None
    hosts: list[str] | None = None
    exclude_hosts: list[str] | None = None
    simulator_udid: str | None = None
    #: An Android emulator's exact identity, for the same reason as on
    #: `FlowQueryParams`: every emulator on a host arrives as the host (#262).
    device_serial: str | None = None
    client_ip: str | None = None
    detail: Literal["full", "summary"] = "full"
    #: As on `RecordingStartRequest`: start even if `simulator_udid` does not
    #: trust the CA, accepting that its HTTPS is passed through, not captured --
    #: or, under the system proxy, fails.
    allow_passthrough: bool = False


class CaptureStartResponse(SimulatorTlsNote):
    """Response from POST /api/v1/proxy/capture/start.

    Carries the passed-through note too, and here it is worth the most: an
    agent told at the start that a simulator's HTTPS will not be decrypted can
    install the CA before driving the app, instead of finding the capture empty
    when it stops.
    """

    session_id: str
    start_time: datetime


class CaptureStopRequest(BaseModel):
    """Request body for POST /api/v1/proxy/capture/stop."""

    session_id: str
    #: Secret headers and query parameters are redacted in the flows returned
    #: (#742): names to show, or true for all.
    reveal: bool | list[str] | None = None


class CaptureStopResponse(Completeness, SimulatorTlsNote, Redaction):
    """Response from POST /api/v1/proxy/capture/stop."""

    session_id: str
    duration_seconds: float
    total_flows: int
    flows: list[FlowRecord] = []
    flow_summaries: list[FlowSummaryItem] | None = None
    by_host: list[HostSummary] = []


#: A flow filter's scheme (#850). `http` matters beyond narrowing: a simulator
#: whose HTTPS is passed through still shows its plain-http requests, so an
#: answer filtered to `http` carries no `simulator_tls_note`.
FlowScheme = Literal["http", "https"]


class WaitForFlowRequest(BaseModel):
    """Request body for POST /api/v1/proxy/flows/wait."""

    #: Secret headers and query parameters are redacted in the flow returned
    #: (#742): names to show, or true for all.
    reveal: bool | list[str] | None = None

    host: str | None = None
    path_contains: str | None = None
    method: str | None = None
    status_min: int | None = None
    status_max: int | None = None
    has_error: bool | None = None
    scheme: FlowScheme | None = None
    simulator_udid: str | None = None
    #: An Android emulator's exact identity (#262).
    device_serial: str | None = None
    client_ip: str | None = None
    timeout: float = Field(default=10, ge=0.1, le=60)
    interval: float = Field(default=0.5, ge=0.1, le=5)
    since: UtcDatetime | None = None  # defaults to now - 5s if omitted


class WaitForFlowResponse(Completeness, SimulatorTlsNote, Redaction):
    """Response from POST /api/v1/proxy/flows/wait."""

    matched: bool
    flow: FlowRecord | None = None
    elapsed_seconds: float
    polls: int


class HostSummary(BaseModel):
    """Traffic summary for a single host."""

    host: str
    total: int
    success: int = 0
    client_error: int = 0
    server_error: int = 0
    connection_errors: int = 0
    avg_latency_ms: float | None = None


class FlowErrorPattern(BaseModel):
    """A grouped error pattern with occurrence count."""

    pattern: str
    count: int
    first_seen: datetime
    last_seen: datetime


class SlowRequest(BaseModel):
    """A request that exceeded the slow threshold."""

    method: str
    url: str
    total_ms: float
    status_code: int | None = None


class FlowSummaryResponse(Completeness, SimulatorTlsNote):
    """Response from GET /api/v1/proxy/flows/summary."""

    cursor_reset: bool = Field(
        default=False,
        description=(
            "True when the `since_cursor` passed in could not be honoured -- "
            "it came from before a server restart, or is ahead of anything "
            "this server has numbered -- so this summary covers the requested "
            "window instead of the delta. Flows between the old cursor and "
            "that window are not in it. A string that is not a cursor at all "
            "is refused with 400 rather than reset."
        ),
    )

    window: str
    generated_at: datetime
    cursor: str
    summary: str
    total_flows: int
    by_host: list[HostSummary]
    errors: list[FlowErrorPattern]
    slow_requests: list[SlowRequest]


class FlowEvent(BaseModel):
    """Lightweight flow event for SSE streaming.

    Contains enough to render a list item in a UI. Clients fetch
    full details via GET /proxy/flows/{id} when needed.
    """

    id: str
    timestamp: datetime
    method: str
    url: str
    host: str
    path: str
    status_code: int | None = None
    error: str | None = None
    duration_ms: float | None = None
    request_size: int = 0
    response_size: int = 0
    #: Empty, never `"default"`. A sentinel that is not a udid compares
    #: unequal to every real one, so `owns()` reads it as FOREIGN and the
    #: trace silently discards the entry; empty reads as UNKNOWN_WORK, which
    #: is attributed on time with a caveat. Wrong-and-silent vs honest.
    device_id: str = ""
    simulator_udid: str | None = None
    source_process: str | None = None

    @classmethod
    def from_flow(cls, flow: FlowRecord) -> FlowEvent:
        return cls(
            id=flow.id,
            timestamp=flow.timestamp,
            method=flow.request.method,
            url=flow.request.url,
            host=flow.request.host,
            path=flow.request.path,
            status_code=(
                flow.response.status_code if flow.response else None
            ),
            error=flow.error,
            duration_ms=flow.timing.total_ms,
            request_size=flow.request.body_size,
            response_size=(
                flow.response.body_size if flow.response else 0
            ),
            device_id=flow.device_id,
            simulator_udid=flow.simulator_udid,
            source_process=flow.source_process,
        )
