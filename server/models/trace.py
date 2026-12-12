"""The action trace: flows, log lines and actions on one timeline."""

from __future__ import annotations

from pydantic import (
    BaseModel,
)


class TraceFlow(BaseModel):
    """A request attributed to an action."""

    id: str
    timestamp: str
    method: str
    url: str
    status: int | None = None
    #: Why there is no `status`: a request still in flight, or one a
    #: recording has a start for and no end (#364).
    error: str | None = None
    #: When it started, on the clock video frames are stamped with (#290).
    started_monotonic: float | None = None
    #: In a trace over a recording with video: `{path, offset_s}` in the
    #: movie of the same quern run, or null.
    video: dict | None = None
    source_process: str | None = None
    #: Set when a mock rule supplied this response rather than the real
    #: server, naming the rule (#374): a trace exported for analysis must
    #: tell synthetic responses from real ones.
    mock_rule_id: str | None = None
    #: How this flow's device was established: "process" (exact, resolved from
    #: the client pid), "client_ip" (a recorded address, still trusted),
    #: "client_ip_expired" (recorded too long ago to vouch for), or
    #: "unidentified" (only time connects it to the action).
    #:
    #: Said positively rather than left to be inferred from a missing
    #: `source_process`, which already means both "not a simulator" and "could
    #: not be resolved". Those deserve different amounts of trust.
    identified_by: str


class TraceLogLine(BaseModel):
    """A log line attributed to an action."""

    timestamp: str
    level: str
    process: str
    message: str
    #: "adapter" when the capturing adapter named the device, "unidentified"
    #: when it did not and only time connects this line to the action.
    identified_by: str


class TracedAction(BaseModel):
    """One action, and what it caused."""

    action: str
    udid: str
    #: The agent session that asked for it (X-Quern-Session), or "" (#254).
    #: Declared here as well as serialised: this is the route's response
    #: model, and FastAPI drops any field it does not name -- which is how the
    #: first version filtered by session correctly and returned none.
    session: str = ""
    outcome: str
    duration_ms: int | None = None
    category: str
    started_at: str
    finished_at: str
    started_monotonic: float | None = None
    detail: str
    #: In a trace over a recording with video: `{path, offset_s}` -- the
    #: movie, and the offset to seek to for this action's start -- or null.
    video: dict | None = None
    #: The app's CPU, memory and frames over this action, from a recording
    #: sampling its device's gauges (#245): see `server/gauges.py`. Null when
    #: nothing samples that device -- `gauges` on the response says what does.
    gauges: dict | None = None
    flows: list[TraceFlow] = []
    logs: list[TraceLogLine] = []
    overlaps: list[str] = []
    caveats: list[str] = []


class ClockAnchor(BaseModel):
    """Wall and monotonic read together, so a recording made alongside this
    trace can be aligned against it."""

    wall: str
    monotonic: float


class TraceResponse(BaseModel):
    """Response from GET /api/v1/trace.

    The four `*_over_limit` / `*_truncated` fields are the point of having a
    model at all: they are how a caller tells an incomplete answer from a
    quiet one, and leaving them to an untyped dict is how one of them would
    quietly stop being returned.
    """

    since: str
    udid: str | None = None
    clock_anchor: ClockAnchor
    actions: list[TracedAction] = []
    #: Null for a trace read from a recording: whether capture was on then is
    #: not something this server can say now.
    proxy_running: bool | None
    log_window_truncated: bool
    logs_over_limit: bool
    actions_over_limit: bool
    action_window_truncated: bool
    flows_over_limit: bool
    flow_window_truncated: bool
    #: Set for a trace read from a recording (#364): where it was read from,
    #: whether it was stopped cleanly, and the spans it says it does not cover.
    recording: dict | None = None
    #: What sampled gauges for the actions above (#245): per device, the app,
    #: the interval and the recording. Empty when nothing did -- the reason
    #: every action's `gauges` is null, said once rather than per action.
    gauges: dict[str, dict] = {}
