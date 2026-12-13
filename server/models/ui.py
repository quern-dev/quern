"""UI inspection and interaction: elements, taps, swipes, gestures, typing,
scrolling and waiting.
"""

from __future__ import annotations

import enum
from typing import Literal

from pydantic import (
    BaseModel,
    Field,
    SerializerFunctionWrapHandler,
    model_serializer,
    model_validator,
)


class UIElement(BaseModel):
    """A single UI accessibility element from idb describe-all."""

    type: str  # "Button", "StaticText", "Slider", etc.
    xcui_type: str | None = None
    """XCUITest's own type for this element -- ``XCUIElementTypeButton`` --
    present only when WebDriverAgent served the read, which is XCUITest's view
    of the screen (#336). ``type`` stays in quern's vocabulary for every
    backend, so nothing that reads it changes; this is the field to write an
    XCUITest selector from. The two genuinely disagree: a tab-bar item the
    accessibility tree calls ``RadioButton`` is ``XCUIElementTypeButton`` here,
    and ``app.radioButtons[...]`` finds nothing. None from sim-bridge and idb,
    which never see XCUITest's vocabulary -- not "no XCUITest type"."""
    label: str = ""  # from AXLabel
    identifier: str | None = None  # from AXUniqueId
    value: str | None = None  # from AXValue
    frame: dict[str, float] | None = None  # {"x", "y", "width", "height"}
    enabled: bool = True
    role: str = ""  # "AXButton", "AXSlider", etc.
    role_description: str = ""  # "button", "slider", etc.
    help: str | None = None
    custom_actions: list[str] = Field(default_factory=list)
    extra_attrs: dict[str, str] | None = None
    #: Whether the element's centre is inside the screen. Set only on reads
    #: through WDA, which -- unlike the accessibility tree -- reports every cell
    #: of a table whether it is visible or not: measured, `row_199` at y=10450
    #: on an 896-point screen. Absent from the output when unset, so the other
    #: backends' elements carry no new key (F32).
    on_screen: bool | None = None
    #: How deep the element sat in the tree it was read from (0 at the top),
    #: for the text form of the UI tree to indent by (#636). None where the
    #: read has no nesting to give: the accessibility push is flat, and an
    #: element found by probing a container or read from web content is not
    #: placed in the tree. Never serialised, so every JSON answer is unchanged.
    depth: int | None = Field(default=None, exclude=True)
    #: Whether something else would take a tap at the element's tap point
    #: (#816): True or False where it was checked, by hit-testing that point
    #: and placing the answer in the tree, and absent where it was not --
    #: never checked, or the check could not tell, so an absence is no pass.
    #: Set only when asked for (`get_ui_tree occlusion=true`).
    occluded: bool | None = None
    #: What covers it, when `occluded`: {"type", "label", "identifier"}, or
    #: "off_screen" when its tap point is outside the app's frame.
    occluded_by: dict[str, str | None] | str | None = None
    #: True for an element the tree walk did not list, found by hit-testing a
    #: container it reported as childless (#817) -- a tab bar's tabs, a nav
    #: bar's buttons. Absent otherwise.
    probed: bool | None = None
    #: True for an element of a web page on a simulator, which the tree walk
    #: never reaches: found by hit test and added under the app, with the page
    #: itself (#817). An ordinary element otherwise -- tapped and found by
    #: label like any other, and read fresh with the tree, unlike the elements
    #: `get_web_content` keeps. Absent otherwise.
    web_page: bool | None = None

    # No return annotation, deliberately: pydantic takes a serializer's return
    # annotation as the serialized schema, and any annotation here (even Any)
    # replaces this model's published OpenAPI schema with that type's.
    @model_serializer(mode="wrap")
    def _omit_unset_on_screen(self, handler: SerializerFunctionWrapHandler):
        data = handler(self)
        if isinstance(data, dict):
            for key in ("on_screen", "occluded", "occluded_by", "probed", "web_page"):
                if key in data and data[key] is None:
                    data.pop(key)
        return data
    """Raw source attributes from the underlying accessibility provider, kept
    verbatim before the per-platform normalizer collapses them. Useful for
    debugging the normalizer itself — e.g., checking whether an Android node
    has selected="true" without reaching for adb shell uiautomator dump.
    Populated for Android (uiautomator2 XML attributes), and on iOS for web
    elements read by get_web_content, which carry source="web-inspector" plus
    their DOM identity (dom_id, tag, href, page_id) -- none of which the native
    accessibility tree can supply. Otherwise None: idb output on iOS is already
    in our canonical shape. Stripped from API responses unless include_raw=true
    is passed, to keep payloads small in the common case."""


class TapRequest(BaseModel):
    """Request body for POST /device/ui/tap."""

    x: float
    y: float
    udid: str | None = None
    duration: float | None = Field(default=None, gt=0, le=10, allow_inf_nan=False, description=(
        "Hold the touch this many seconds: a long press (#251). Omit for an ordinary "
        "tap. Above an app's long-press threshold -- 0.5s on iOS, ~0.4s on Android "
        "-- so 1.0 is a safe long press."))
    skip_settle: bool = Field(default=False, description=(
        "Do not wait for the screen to settle when an action changed it moments "
        "ago (iOS simulators). For a screen that never stops moving."))
    verify_changed: bool = Field(default=False, description=(
        "Answer whether the tap changed the screen: a frame before the tap and "
        "one 1 s after, compared as a later miss compares them (#502). The answer "
        "carries `screen_changed` -- true, false, or null when a frame could not be "
        "taken -- and `screen_change` with the measured fraction, and a note when "
        "false. Costs ~1.1 s per tap; for taps that must navigate or open "
        "something. A tap meant to change nothing reads false too."))


class HingeRequest(BaseModel):
    """Request body for POST /device/hinge: fold or turn a foldable simulator (#537)."""

    udid: str | None = None
    pose: Literal["closed", "open", "flat"] | None = Field(default=None, description=(
        "Device Hub's poses: closed (0 degrees, the cover lit), open (130, the inner "
        "panel lit, landscape), flat (180)."))
    angle: float | None = Field(default=None, ge=0, le=180, description=(
        "Any hinge angle in degrees, instead of a pose. Which panel lights depends on "
        "how the hinge got there, so the response says which did."))
    duration: float | None = Field(default=None, ge=0, le=5, description=(
        "Seconds to sweep over, from the angle the hinge reads now; Device Hub's 0.8 "
        "by default, 0 to set it at once."))
    orientation: Literal["portrait", "pud", "landscape-left", "landscape-right"] | None = Field(
        default=None, description=(
            "The physical orientation, as Device Hub's picker names it, applied after any "
            "move. Unfolded, `portrait` is the inner panel's landscape interface."))


class OrientationRequest(BaseModel):
    """Request body for POST /device/orientation: turn a simulator (#243)."""

    udid: str | None = None
    orientation: Literal["portrait", "pud", "landscape-left", "landscape-right",
                         "face-up", "face-down"] = Field(
        description=(
            "How the device is held: portrait, pud (portrait upside down), landscape-left, "
            "landscape-right, face-up or face-down, as devicectl names them. The app in "
            "front decides whether its interface follows."))


class StandbyRequest(BaseModel):
    """Request body for POST /device/standby: show or hide StandBy (#680)."""

    udid: str | None = None
    show: bool = Field(description=(
        "True to show StandBy, false to hide it. StandBy presents only on the lock screen, "
        "so a show on an unlocked simulator locks it first and says so."))


class RestoreInputRequest(BaseModel):
    """Request body for POST /device/ui/restore-input."""

    udid: str | None = None


class TapElementRequest(BaseModel):
    """Request body for POST /device/ui/tap-element."""

    label: str | None = None
    label_contains: str | None = None
    label_prefix: str | None = None
    identifier: str | None = None
    element_type: str | None = None
    udid: str | None = None
    skip_stability_check: bool = False  # Skip for static elements (tab bars, nav bars)
    source_timeout: float | None = None  # Override WDA /source timeout (1-60s)
    value: str | None = None  # For switches: "0"=off, "1"=on. Skips tap if matched.
    #: Tri-state. `True` always sweeps, `False` never, and unset (the default)
    #: asks the knowledge base and sweeps only on a screen recorded as
    #: `scrollable: true`. Previously defaulted to `True`, which swiped screens
    #: that cannot scroll -- see #274 and `ScreenLandmarks.scrollable`.
    duration: float | None = Field(default=None, gt=0, le=10, allow_inf_nan=False, description=(
        "Hold the touch this many seconds: a long press (#251). Omit for an ordinary "
        "tap. Above an app's long-press threshold -- 0.5s on iOS, ~0.4s on Android "
        "-- so 1.0 is a safe long press."))
    scroll_to_find: bool | None = None
    snapshot_depth: int | None = Field(
        default=None, ge=1, le=50,
        description=(
            "WDA snapshot depth for this read (a physical device, or a simulator "
            "after start_driver). Default 12: deep enough for tab bars, controls "
            "and list rows, and nine times faster than the full walk on a long "
            "list. Pass more if the element is nested deeper."
        ),
    )
    deepen: bool = Field(
        default=True,
        description=(
            "Through WDA, a miss at snapshot_depth (a floor, not a ceiling) looks once "
            "more at the full depth, bounded and only after a quick shallow read (#494). "
            "false keeps the read at exactly snapshot_depth."
        ),
    )
    verify_navigation: bool = Field(
        default=False,
        description=(
            "Check, at the tap, that a documented navigation arrived: when a loaded "
            "knowledge base documents this tap as a leads_to edge from the current "
            "screen, wait for the screen it leads to and report `navigation` (#491). "
            "Costs a screen read before the tap and at least one after. Off by "
            "default: without it, a documented tap that did not register is reported "
            "for free as `previous_tap` on the next miss."
        ),
    )
    navigation_timeout: float | None = Field(
        default=None, gt=0, le=60, allow_inf_nan=False,
        description=(
            "Seconds the navigation check waits for the documented screen, for one "
            "that is slow to arrive. Default: the edge's own `timeout:`, else 3."
        ),
    )
    note_unchanged: bool = Field(
        default=True,
        description=(
            "Capture a frame of the screen before the tap, so that a later miss can "
            "say when the screen has not changed since (`screen_unchanged_since_tap`, "
            "#502). Costs one capture per tap: ~90ms on a simulator, ~60ms on "
            "Android, ~200ms on an iPhone. false skips it for speed-sensitive loops."
        ),
    )
    verify_changed: bool = Field(default=False, description=(
        "Answer whether the tap changed the screen: a frame before the tap and "
        "one 1 s after, compared as a later miss compares them (#502). The answer "
        "carries `screen_changed` -- true, false, or null when a frame could not be "
        "taken -- and `screen_change` with the measured fraction, and a note when "
        "false. Costs ~1.1 s per tap; for taps that must navigate or open "
        "something. A tap meant to change nothing reads false too."))
    include_screen_context: bool = False
    capture_screenshots: bool = False
    settle_delay: float = Field(default=1.0, ge=0, le=10)

    @model_validator(mode="after")
    def check_label_exclusivity(self) -> TapElementRequest:
        label_params = [
            p for p in (self.label, self.label_contains, self.label_prefix)
            if p is not None
        ]
        if len(label_params) > 1:
            raise ValueError("Only one of label, label_contains, or label_prefix may be provided")
        return self


class SwipeRequest(BaseModel):
    """Request body for POST /device/ui/swipe."""

    start_x: float
    start_y: float
    end_x: float
    end_y: float
    duration: float = 0.5
    udid: str | None = None
    press: float = Field(default=0.0, ge=0, le=10, allow_inf_nan=False, description=(
        "Hold the finger down at the start this many seconds before moving: a "
        "press-then-drag, for drag-and-drop, reordering a row by its handle, or "
        "moving an icon or a pin. 0, the default, is an ordinary swipe. Not on idb."))
    hold: float = Field(default=0.0, ge=0, le=10, allow_inf_nan=False, description=(
        "Rest the finger still at the end this many seconds before lifting: with "
        "`press`, a drag held at the screen edge turns the page under it (an icon "
        "to another home-screen page); alone, a scroll that stops where the finger "
        "does instead of flinging on. 0, the default, lifts at once. Not on idb."))
    edge: Literal["left", "right", "top", "bottom"] | None = Field(default=None, description=(
        "A swipe from this screen edge, which the system takes: back from the left, "
        "home from the bottom, Control Centre or the notification shade from the top "
        "(#251). The swipe must start at the edge -- within 3% of the screen across "
        "that axis. On a simulator it needs sim-bridge, the default backend, which "
        "flags the touch as an edge swipe; idb, or WDA after start_driver, answers 400. "
        "Physical iPhones and Android need no flag."))


class GestureRequest(BaseModel):
    """Request body for POST /device/ui/gesture (#252).

    Centred on `x`/`y`, or on the element `label` or `identifier` names -- one
    of the two. Which other fields apply depends on `type`; the rest are
    ignored.
    """

    type: Literal["pinch", "rotate", "pan", "double_tap", "two_finger_tap"]
    x: float | None = Field(default=None, allow_inf_nan=False)
    y: float | None = Field(default=None, allow_inf_nan=False)
    label: str | None = None
    identifier: str | None = None
    element_type: str | None = None
    scale: float | None = Field(default=None, gt=0, allow_inf_nan=False, description=(
        "pinch: end separation over start separation, as a pinch recogniser "
        "reports it. Above 1 spreads the fingers (zoom in), below 1 squeezes."))
    degrees: float | None = Field(default=None, ge=-3600, le=3600, allow_inf_nan=False,
                                  description="rotate: how far to turn, positive clockwise.")
    dx: float | None = Field(default=None, allow_inf_nan=False,
                             description=(
                                 "pan: how far to move right, in the screen's coordinates "
                                 "(points on iOS, pixels on Android)."))
    dy: float | None = Field(default=None, allow_inf_nan=False,
                             description=(
                                 "pan: how far to move down, in the screen's coordinates "
                                 "(points on iOS, pixels on Android)."))
    distance: float | None = Field(default=None, gt=0, allow_inf_nan=False, description=(
        "pinch: separation at the narrow end (default 60). rotate: radius "
        "(default 80). pan, two_finger_tap: separation of the fingers (default 40)."))
    angle: float | None = Field(default=None, allow_inf_nan=False, description=(
        "pinch: the line the fingers move along, in degrees from horizontal. "
        "rotate: where the fingers start, likewise."))
    duration: float | None = Field(default=None, gt=0, le=10, description=(
        "pinch, rotate, pan: seconds from touch-down to lift (default 0.6)."))
    count: int | None = Field(default=None, ge=1, le=10, description=(
        "double_tap: taps (default 2; 3 is a triple tap). two_finger_tap: "
        "taps (default 1)."))
    interval: float | None = Field(default=None, gt=0, le=1, description=(
        "double_tap, two_finger_tap: seconds between taps (default 0.08, inside "
        "the double-tap interval)."))
    udid: str | None = None


class WebContentRequest(BaseModel):
    """Request body for POST /device/ui/web-content."""

    udid: str | None = None
    bundle_id: str | None = None
    """Which connected app to read. Optional when only one app is connected to
    the Web Inspector, which is the usual case."""


class EvaluateWebJsRequest(BaseModel):
    """Request body for POST /device/ui/web-js (#713)."""

    script: str = Field(min_length=1, max_length=100_000, description=(
        "JavaScript to run in the page. Its value is the value of the last "
        "expression statement, as in a console; a Promise is awaited."))
    udid: str | None = None
    bundle_id: str | None = None
    """The app whose page to run in, as get_web_content names it."""
    page_id: int | None = None
    """The page, as get_web_content lists it under `pages`. Optional when one
    page is on screen."""
    timeout: float = Field(default=10.0, gt=0, le=60, description=(
        "Seconds the script, and a Promise it returns, have to finish."))


class WebConsoleRequest(BaseModel):
    """Request body for POST /device/ui/web-console (#714)."""

    udid: str | None = None
    bundle_id: str | None = None
    """The app whose page to read, as get_web_content names it."""
    page_id: int | None = None
    """The page, as get_web_content lists it under `pages`. Optional when one
    page is on screen."""
    levels: list[str] | None = None
    """Only messages at these levels: log, info, debug, warning, error."""
    timeout: float = Field(default=10.0, gt=0, le=60)


class ScrollToElementRequest(BaseModel):
    """Request body for POST /device/ui/scroll-to-element."""

    label: str | None = None
    identifier: str | None = None
    udid: str | None = None
    max_swipes: int | None = Field(default=None, ge=1, le=50, description=(
        "Swipe budget. Default 10 on iOS, whose swipes cover about 17 rows, and "
        "30 on Android, whose cover about 7.5 (#232); an Android direction also "
        "stops at the list's end."))
    snapshot_depth: int | None = Field(
        default=None, ge=1, le=50,
        description=(
            "WDA snapshot depth for the sweep's reads. Default 12 through WDA, as "
            "for tap_element; pass more if the element is nested deeper."
        ),
    )
    deepen: bool = Field(
        default=True,
        description=(
            "Through WDA, a miss at snapshot_depth (a floor, not a ceiling) looks once "
            "more at the full depth, bounded and only after a quick shallow read (#494). "
            "false keeps the read at exactly snapshot_depth."
        ),
    )

    @model_validator(mode="after")
    def check_target(self) -> ScrollToElementRequest:
        if not self.label and not self.identifier:
            raise ValueError("Either label or identifier is required")
        return self


class TypeTextRequest(BaseModel):
    """Request body for POST /device/ui/type."""

    text: str
    snapshot_depth: int | None = Field(
        default=None, ge=1, le=50,
        description=(
            "WDA snapshot depth for the field lookup (a physical device, or a "
            "simulator after start_driver). Default: the full depth, 25. Pass "
            "less to make the read faster on a long list (#470)."
        ),
    )
    udid: str | None = None
    label: str | None = None
    identifier: str | None = None
    """Which field to type into. Naming one makes the call verify itself: the
    field is located, tapped and read back afterwards. Without one the text goes
    wherever the keyboard is pointed, and whether that was anywhere cannot be
    known."""

    include_screen_context: bool = False
    capture_screenshots: bool = False
    settle_delay: float = Field(default=1.0, ge=0, le=10)


    @model_validator(mode="after")
    def check_selectors(self) -> TypeTextRequest:
        # An empty string is falsy, so it would slip past the targeting check
        # and type untargeted -- the caller having asked for the opposite.
        for name in ("label", "identifier"):
            value = getattr(self, name)
            if value is not None and not value.strip():
                raise ValueError(f"{name} cannot be blank")
        return self


class WaitSettledRequest(BaseModel):
    """Request body for POST /device/ui/wait-settled."""

    udid: str | None = None
    timeout: float = Field(default=10.0, gt=0, le=120)


class ClearTextRequest(BaseModel):
    """Request body for POST /device/ui/clear."""

    snapshot_depth: int | None = Field(
        default=None, ge=1, le=50,
        description=(
            "WDA snapshot depth for the field lookup (a physical device, or a "
            "simulator after start_driver). Default: the full depth, 25. Pass "
            "less to make the read faster on a long list (#470)."
        ),
    )
    udid: str | None = None
    label: str | None = None
    identifier: str | None = None
    """Which field to clear. Needed on any screen with more than one: without a
    selector the first field holding a value is chosen, which on a sign-in form
    is the email field rather than the password one you just tapped."""


class WaitCondition(str, enum.Enum):
    """Condition to wait for when polling an element."""

    EXISTS = "exists"
    NOT_EXISTS = "not_exists"
    VISIBLE = "visible"
    ENABLED = "enabled"
    DISABLED = "disabled"
    VALUE_EQUALS = "value_equals"
    VALUE_CONTAINS = "value_contains"


class WaitForElementRequest(BaseModel):
    """Request body for POST /device/ui/wait-for-element."""

    label: str | None = None
    label_contains: str | None = None
    label_prefix: str | None = None
    identifier: str | None = None
    element_type: str | None = Field(default=None, alias="type")
    condition: WaitCondition
    value: str | None = None  # Required for value_* conditions
    timeout: float = Field(default=10, ge=0, le=60)  # ge=0 allows instant checks
    interval: float = Field(default=0.5, ge=0.1, le=5)
    udid: str | None = None
    mode: str | None = None  # "flat" for custom companion flat mode
    snapshot_depth: int | None = Field(
        default=None, ge=1, le=50,
        description=(
            "WDA snapshot depth for this read (a physical device, or a simulator "
            "after start_driver). Default 12: deep enough for tab bars, controls "
            "and list rows, and nine times faster than the full walk on a long "
            "list. Pass more if the element is nested deeper."
        ),
    )
    deepen: bool = Field(
        default=True,
        description=(
            "Through WDA, a miss at snapshot_depth (a floor, not a ceiling) looks once "
            "more at the full depth, bounded and only after a quick shallow read (#494). "
            "false keeps the read at exactly snapshot_depth."
        ),
    )

    @model_validator(mode="after")
    def check_label_exclusivity(self) -> WaitForElementRequest:
        label_params = [
            p for p in (self.label, self.label_contains, self.label_prefix)
            if p is not None
        ]
        if len(label_params) > 1:
            raise ValueError("Only one of label, label_contains, or label_prefix may be provided")
        return self
