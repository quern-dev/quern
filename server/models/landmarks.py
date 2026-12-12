"""Screen landmarks: the app knowledge base's screens, anchors and navigation edges."""

from __future__ import annotations

from typing import Any

from pydantic import (
    BaseModel,
    Field,
    model_validator,
)


class WebContentAnchor(BaseModel):
    """Where a page sat on screen when it was last measured.

    A hypothesis, never a fact. The origin depends on the device size, the iOS
    version and the accessibility text size, so a recorded one is offered as the
    first candidate and confirmed by a single probe like any other. Right, it
    turns a 17-probe sweep into one probe; wrong, it costs that one probe and
    the usual search proceeds.
    """

    origin: list[float]           # [x, y] of the page's top-left, in points
    viewport: list[float] | None = None      # [width, height] it was measured at
    measured_on: str | None = None           # e.g. "iPhone 16 Pro - iOS 18.6"


class WebContentHint(BaseModel):
    """What is already known about one web view on a screen.

    Recorded so an agent does not have to rediscover it. The costly things to
    find out are which process hosts the view and whether the Web Inspector can
    see it at all -- both stable properties of the app's code, unlike the
    geometry.
    """

    screen: str | None = None
    host: str | None = None
    """The class presenting it: WKWebView, SFSafariViewController,
    ASWebAuthenticationSession."""

    process: str | None = None
    """Bundle id to pass as `bundle_id`. An out-of-process view is hosted by
    com.apple.SafariViewService, not by the app."""

    reachable_by: list[str] = Field(default_factory=list)
    """Which routes actually work: "inspector", "hit_test". An
    ASWebAuthenticationSession is hit_test only -- the inspector reports no
    connected application at all while one is presented."""

    url: str | None = None
    """Used to match this hint to a live page, so no screen identification is
    needed before the page can be located."""

    anchor: WebContentAnchor | None = None


class Landmark(BaseModel):
    """A single element selector for screen identification.

    Identifier is the primary match field (locale-independent).
    Label is a fallback for elements without stable identifiers.
    """

    element: str | None = None
    """Element type, e.g. "navigationBar" or "Button". Required unless the
    landmark identifies the screen by its web page instead."""

    web_url_contains: str | None = None
    """Match a substring of the URL of a web page on screen.

    For screens whose identity is entirely web: an SFSafariViewController on a
    settings page reports one element to the accessibility tree, the
    Application, so there is nothing native to name. The URL is read from the
    Web Inspector's page listing, which costs no probes.

    It asserts the page is *loaded*, not that it is on screen -- an app can hold
    an inspectable page in the background, and telling those apart would need
    the probes this avoids. Not available for an ASWebAuthenticationSession,
    which no process publishes."""

    web_process: str | None = None
    """Restrict the URL match to pages hosted by this bundle id.

    Several applications can be connected at once -- the app under test and
    com.apple.SafariViewService, which hosts its out-of-process web views -- and
    without this a page in one satisfies a landmark meant for the other. The
    value is the same one `web_content.process` records for the screen."""
    identifier: str | None = None  # primary: exact match, case-sensitive
    label: str | None = None  # fallback: exact match, case-insensitive
    label_contains: str | None = None  # fallback: substring match, case-insensitive
    absent: bool = False  # if True, element must NOT be present
    selected: bool | None = None
    """Selection state for selectable elements (RadioButton, Switch, CheckBox,
    Tab). When set, the element's selection state must match — useful for
    distinguishing "the Timelines tab is the selected one" from "the
    Timelines tab is just present." Both iOS and Android backends normalize
    selection state into UIElement.value as "1" (selected) / "0" (not).
    Omit to ignore selection state."""


    @model_validator(mode="after")
    def check_selector(self) -> Landmark:
        if self.web_url_contains is not None:
            if not self.web_url_contains.strip():
                # An empty substring is in every URL, so this would match any
                # page at all -- and silently, since it looks like a selector.
                raise ValueError("web_url_contains cannot be blank")
            if self.element or self.identifier or self.label or self.label_contains:
                # The URL branch is taken whole; an element field alongside it
                # would be quietly ignored rather than narrowing anything. Two
                # landmarks express the conjunction, and are evaluated as one.
                raise ValueError(
                    "web_url_contains cannot be combined with element selectors; "
                    "use a separate landmark entry for each"
                )
        elif self.web_process is not None:
            raise ValueError("web_process only applies alongside web_url_contains")
        elif not self.element:
            raise ValueError("a landmark needs either element or web_url_contains")
        return self


class NavEdge(BaseModel):
    """One `leads_to` entry: a `tap_element` call and the screen it reaches.

    The selector fields are the action's own arguments, so an edge matches a
    tap by the same rules `tap_element` finds an element by.
    """

    #: The screen this tap leads to, by name.
    target: str
    label: str | None = None
    identifier: str | None = None
    label_contains: str | None = None
    label_prefix: str | None = None
    element_type: str | None = None
    #: When the edge exists only in some states. A conditional edge can
    #: confirm an arrival, but never reports a missed one: the condition may
    #: simply not have held.
    condition: str | None = None
    #: Seconds to wait for the target, for a screen that is slow to arrive (a
    #: sign-in waiting on the network). None means the default.
    timeout: float | None = None
    #: Declared once in `app.md`'s `global_leads_to` and applied to this
    #: screen, rather than written in its own `leads_to` (#503).
    from_global: bool = False


class ScreenLandmarks(BaseModel):
    """Named screen with its identifying landmarks."""

    screen: str  # screen name
    landmarks: list[Landmark]
    #: Whether this screen can scroll. `None` means nobody has said.
    #:
    #: Recorded rather than detected because it cannot be detected: the
    #: accessibility tree quern reads exposes interactive leaves, not
    #: containers. Measured on a simulator, Settings and Safari both scroll
    #: and both report zero scroll containers in `type` and in `role`. So
    #: `tap_element` had to *swipe* to find out, which is two real gestures on
    #: a screen that cannot scroll -- and the second of them is the
    #: pull-to-refresh and sheet-dismiss gesture. See #274.
    #:
    #: Tri-state on purpose. `False` is not a synonym for unknown: it lets a
    #: miss say "this screen does not scroll, the element is not here" instead
    #: of suggesting a retry that cannot help.
    #:
    #: A hint, never a gate -- an explicit `scroll_to_find=True` overrides it,
    #: so a wrong entry costs a slowdown rather than making an element
    #: unreachable.
    scrollable: bool | None = None
    #: The documented navigation out of this screen: which tap leads where.
    #: Read from `leads_to`, so `tap_element` can check that a documented tap
    #: actually arrived (#491). Only `tap_element` actions become edges.
    leads_to: list[NavEdge] = Field(default_factory=list)


class LoadLandmarksRequest(BaseModel):
    """Request body for POST /landmarks/load."""

    #: App identifier (e.g. bundle ID). May be omitted with a `source` inside
    #: a project's `.quern/`: its config.json names the app.
    app: str | None = None
    source: str | None = None  # path to knowledge base directory
    #: A knowledge base uploaded as `<name>.knowledge.tar.gz` (#560), loaded
    #: for the caller's held session only, in place of the server-wide set for
    #: `app`. Used alone, with `app`.
    upload_id: str | None = None
    #: Load this knowledge base again at every server start (~/.quern/config.json
    #: `knowledge_bases`). Only for a `source` path, and only once it loaded.
    remember: bool = False
    #: Inline knowledge: screen_name -> landmarks.
    #:
    #: Either a bare list of landmarks, or a mapping carrying the screen's own
    #: properties alongside them:
    #:
    #:     {"Home": [{"element": "Button", "label": "OK"}]}
    #:     {"Home": {"scrollable": true, "landmarks": [...]}}
    #:
    #: The second form exists because a screen has properties that are not
    #: landmarks -- `scrollable` first -- and the list form has nowhere to put
    #: them. Both are accepted: the list form is what every existing caller
    #: sends, and a knowledge base that could express scrollability in a file
    #: but not inline would be an asymmetry found later and by surprise.
    landmarks: dict[str, list[dict] | dict] | None = None
    #: Inline only: edges that apply from every screen, as `app.md`'s
    #: `global_leads_to` does for a knowledge base on disk (#503).
    #: Any items, not only mappings: one malformed entry is reported, as it is
    #: in a file, rather than refusing the whole load with a 422.
    global_leads_to: list[Any] | None = None


class IdentifyRequest(BaseModel):
    """Request body for POST /landmarks/identify."""

    app: str | None = None  # scope to specific app (omit = match all)
    udid: str | None = None
    mode: str | None = None
    snapshot_depth: int | None = None
    source_timeout: float | None = None
