"""Session recordings: starting one, replaying paths, checks and keyframes."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    Field,
    StringConstraints,
    model_validator,
)


class RecordingStartRequest(BaseModel):
    """Start recording one device's actions, flows and logs to disk (#364)."""

    udid: str = Field(min_length=1, description=(
        "The device: a simulator UDID, an Android serial, or a physical device's UDID "
        "(either of its two spellings)."))
    output_dir: str | None = Field(default=None, description=(
        "Absolute directory to write manifest.json and events.jsonl into; created if "
        "missing, refused if it already holds a recording. Default "
        "~/.quern/recordings/<id>."))
    hosts: list[str] | None = Field(default=None, description=(
        "Only flows to these hosts (and their subdomains), or matching a glob over "
        "the whole host such as `*.s3.*.amazonaws.com`."))
    exclude_hosts: list[str] | None = Field(default=None, description=(
        "Drop flows to these hosts (and their subdomains), e.g. analytics, or matching "
        "a glob over the whole host such as `*.s3.*.amazonaws.com`."))
    kinds: list[Literal["actions", "flows", "logs"]] | None = Field(default=None, description=(
        "What to collect: any of actions (quern's own), flows (full detail) and logs "
        "(the app's log lines and crash reports). Default all three."))
    include_unattributed: bool = Field(default=False, description=(
        "Also record flows and log lines quern cannot tie to any device, as the live "
        "trace does. Off by default: on a shared machine that is other processes' "
        "traffic, and it would land in every device's recording."))
    video: bool = Field(default=False, description=(
        "Also record the simulator's screen to <output_dir>/video-<n>.mp4, one movie per "
        "quern run, with a keyframe at each action's start and at requests (see "
        "`keyframes`). Simulators only. Refused, "
        "rather than recorded without video, if video cannot start."))
    viewer: bool = Field(default=False, description=(
        "Also issue a LAN viewer link for this recording (#449): the response's "
        "`viewer_url` plays the simulator live in a browser on another machine. View-only, "
        "for this recording, and expires 10 minutes after it stops. Needs `video` and the "
        "viewer enabled in config.json (`viewer.enabled`); when it is off the recording "
        "still starts, with `viewer_url` null and the reason in `warnings`."))
    allow_passthrough: bool = Field(default=False, description=(
        "Start even if this simulator does not trust quern's CA. Under local capture "
        "its apps work and its HTTPS is not recorded; under the system proxy its HTTPS "
        "requests fail for the whole run. Without it such a start is refused (428) unless "
        "auto_install_cert installs the CA first: recording flows that cannot be "
        "captured is a run that looks fine and holds nothing."))
    keyframes: list[Literal["actions", "requests"]] | None = Field(default=None, description=(
        "With video, what asks for a keyframe, so it is a seek point in the movie: "
        "quern's actions, and each request the device starts, unless a keyframe was asked "
        "for in the last second: a burst adds one, and the requests an action sets off "
        "add none. "
        "Default both; a run quern does not drive, such as an XCUITest suite, has no "
        "actions, and requests are its only seek points. Request keyframes need "
        "`flows` in `kinds`. An empty list asks for none."))
    bodies: Literal["all", "errors", "none"] = Field(default="all", description=(
        "Which flow bodies to keep. Every flow's request and response metadata is kept "
        "either way. `errors` keeps response bodies only for a response that is not 2xx "
        "and a request that never got one -- what a failure needs. A request's own body "
        "is kept on the line written when it starts, before anyone knows whether it "
        "will be answered; `max_body_bytes` bounds it."))
    max_body_bytes: int | None = Field(default=None, ge=0, description=(
        "Keep at most this many bytes of each kept body (for a binary body, this many "
        "base64 characters); `body_size` still says the full size and "
        "`body_truncated` that it was cut."))
    exclude_content_types: list[str] | None = Field(default=None, description=(
        "Drop bodies whose Content-Type starts with any of these, e.g. `image/`, "
        "`text/html`. The flow itself is kept."))
    redact: bool = Field(default=True, description=(
        "Redact secret headers, query-string parameters and JSON or form body fields "
        "in the recorded flows (#742, #749), as every flow answer does: a recording is "
        "often shared, and a redacted one cannot be un-redacted later. `false` records "
        "the real values, and the manifest says so (`filters.redact`)."))
    #: Stripped before its length is checked, as the recorder stores it.
    requested_by: Annotated[
        str, StringConstraints(strip_whitespace=True, max_length=200),
    ] | None = Field(default=None, description=(
        "Who is asking -- a CI job, an agent, a person -- e.g. `ci-ui-tests`. Kept "
        "with the recording, in its summary, manifest and first line, and "
        "`list_recordings` filters by it, so subsystems sharing a server can tell "
        "their runs apart. A label, not ownership: any caller can still stop any "
        "recording."))
    gauges: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_.-]+$", description=(
        "Also sample this app's CPU, memory and threads -- and frames on Android, display "
        "FPS on a physical iPhone -- every `gauge_interval_s`, by bundle id or package "
        "(#245). Written as `gauge` lines; `get_trace` gives each action the peaks of "
        "the samples over it. An app not running is sampled as not running until it "
        "starts. One recording with gauges per device."))
    gauge_interval_s: float = Field(default=1.0, ge=0.5, le=10.0, description=(
        "Seconds per gauge sample. Each sample's CPU is an average over its whole "
        "interval, so a shorter one resolves a short action better and asks more of "
        "the device."))


class PathReplayRequest(BaseModel):
    """Run a #813 path again on a device, with no agent (phase 2)."""

    recording_id: str | None = Field(None, description=(
        "Replay this recording's path, with the values in its params.json"))
    path: dict[str, Any] | None = Field(None, description=(
        "Or a path as get_recording_path returned it, such as one committed "
        "with a test"))
    params: dict[str, str] | None = Field(None, description=(
        "Values by name (TEXT_1, URL_1, ENV_1). With recording_id they replace "
        "the recording's own"))
    params_file: str | None = Field(None, description=(
        "A params.json on the Mac to take values from, with path"))
    udid: str | None = None
    allow_gaps: bool = Field(False, description=(
        "Run a path that is not complete; each gap is reported where the "
        "replay passed it"))
    wait_s: float = Field(10.0, ge=0, le=60, allow_inf_nan=False, description=(
        "How long each step waits for its element to appear before it is "
        "tapped or typed into"))

    @model_validator(mode="after")
    def _one_source(self) -> PathReplayRequest:
        if (self.recording_id is None) == (self.path is None):
            raise ValueError("give recording_id or path, not both or neither")
        if self.params_file is not None and self.path is None:
            raise ValueError("params_file goes with path; a recording's values "
                             "are in its own params.json")
        return self


class PathReplayResult(BaseModel):
    """What a replay did, and where it stopped if it diverged."""

    replay_id: str
    udid: str
    outcome: Literal["passed", "diverged"]
    verdict: Literal["bug", "fixed", "inconclusive"] | None = Field(None, description=(
        "From the path's bug checks: bug when one held, fixed when every one "
        "was read and none held, inconclusive when the replay stopped before "
        "one or one could not tell. Null for a path with no bug check"))
    checks: list[dict[str, Any]] = Field(default_factory=list, description=(
        "One per check read: n, check, condition, means, held (null: could "
        "not tell), says, and what was seen"))
    steps_total: int
    steps_run: int = Field(description="Steps that ran as recorded")
    results: list[dict[str, Any]] = Field(description=(
        "One per step reached: n, kind, status, duration_ms, and a warning "
        "when the step's own answer carried one"))
    gaps_passed: list[dict[str, Any]] = Field(default_factory=list, description=(
        "With allow_gaps: each gap, with the step it came before"))
    divergence: dict[str, Any] | None = Field(None, description=(
        "Where it stopped: the step, why, the screen, the app in front, what "
        "is now at the recorded point, and a screenshot"))
    screenshot_url: str | None = None


class RecordingPathParams(BaseModel):
    """Where a path's kept values are, and which it names -- never what they are."""

    file: str | None = Field(None, description=(
        "The recording's params.json, readable only by its owner; null when "
        "it holds nothing"))
    names: list[str] = Field(default_factory=list, description=(
        "The kept values the steps name, such as TEXT_1, URL_1, ENV_1"))


class RecordingPath(BaseModel):
    """A recording's steps as one path a replay can run (#813).

    A step's fields depend on its `kind`, so steps and gaps are objects;
    `server/recording/path.py` is where their shapes are documented.
    """

    recording_id: str
    format: Literal["quern-path"]
    version: int = Field(description="The version of this shape")
    udid: str | None = Field(None, description="The device the recording followed")
    steps: list[dict[str, Any]] = Field(description=(
        "In the order the actions began: n, at, outcome, kind and the "
        "step's own fields, with kept values by name (text, url, env)"))
    gaps: list[dict[str, Any]] = Field(description=(
        "Actions that changed the device and have no step, and spans the "
        "recording does not cover; each says why"))
    missing_values: list[dict[str, Any]] = Field(description=(
        "Steps whose kept value params.json does not hold: step and kind"))
    params: RecordingPathParams
    complete: bool = Field(description=(
        "True only with no gaps or missing values, on a recording that "
        "stopped cleanly"))
    incomplete_because: list[str] = Field(description="Why complete is false")


class AddCheckRequest(BaseModel):
    """Body for POST /api/v1/recordings/{id}/check (#813, phase 3): a check
    written into the recording now, as a step its path will carry."""

    check: Literal["element", "screen", "app", "flow"] = Field(description=(
        "element: an element's condition; screen: which screen this is, by the "
        "knowledge base; app: whether the app is running; flow: whether a "
        "matching request went out"))
    condition: str = Field(description=(
        "element: exists, not_exists, visible, enabled, disabled, value_equals, "
        "value_contains; screen: is, is_not; app: running, not_running; flow: "
        "seen, not_seen"))
    label: str | None = None
    label_contains: str | None = None
    label_prefix: str | None = None
    identifier: str | None = None
    element_type: str | None = None
    value: str | None = Field(None, description="For value_equals and value_contains")
    screen_name: str | None = Field(None, description="For a screen check")
    app: str | None = Field(None, description=(
        "For a screen check: the knowledge base to identify against"))
    bundle_id: str | None = Field(None, description="For an app check")
    flow: dict[str, Any] | None = Field(None, description=(
        "For a flow check: any of host, path_contains, method, status_min, "
        "status_max, has_error, scheme (http or https). A simulator whose HTTPS "
        "is passed through can show a request's absence only when scheme is http"))
    means: Literal["bug", "reached"] = Field("bug", description=(
        "bug: the condition holding is the bug showing, so a replay says bug "
        "while it holds and fixed once it does not. reached: a checkpoint; a "
        "replay that finds it not holding stops there as diverged"))
    timeout: float = Field(5.0, ge=0, le=60, allow_inf_nan=False, description=(
        "How long the check waits for its condition, now and in a replay"))
    record_anyway: bool = Field(False, description=(
        "Write the check even though it does not read as the bug (or the "
        "checkpoint) now. Without it such a check is refused: a check that "
        "cannot show the bug on the screen it was written for can only ever "
        "say fixed"))


class AddCheckResult(BaseModel):
    """A check written into a recording, and how it read when written."""

    recording_id: str
    step: dict[str, Any] = Field(description="The check step, as the path will carry it")
    reading: dict[str, Any] = Field(description=(
        "How it read now: held (null: could not tell), says, and what was seen"))
    recordings: list[str] = Field(description=(
        "Every recording taking this device's actions now: each carries the check"))


class RecordingKeyframeRequest(BaseModel):
    """Optional body for POST /api/v1/recordings/{id}/keyframe (#415)."""

    label: str | None = Field(default=None, max_length=500, description=(
        "What this moment is, e.g. a test's name and step: written into the "
        "recording's `mark` line."))
