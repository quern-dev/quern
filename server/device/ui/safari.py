"""Safari's bars and the page viewport: what part of the screen a web page
actually occupies, for landing and scrolling checks.
"""

from __future__ import annotations

import json

from server.models import (
    UIElement,
)

#: Safari's bundle, whose page a landing check asks for its viewport.
_SAFARI_BUNDLE = "com.apple.mobilesafari"


#: How far past Safari's chrome a page element's tap point is checked against
#: the page's viewport. Safari draws the page under its translucent bars, and
#: they take every touch outside the viewport, across the whole width; their
#: background is no accessibility element, so the hit-test sees the page
#: through them. Measured on iOS 27.2 -- iPhone SE (3rd gen), 17 Pro and 17
#: Pro Max, the 17 Pro at the largest accessibility text size and in
#: landscape, and an iPad Air 11-inch, each with the bar expanded and
#: collapsed -- the viewport ended 16 pt above the expanded bottom bar's
#: nearest control and 21 pt above the collapsed one's on every phone, 40 pt at
#: the largest text size, whose bar has two rows; and began 2-12 pt below a
#: top bar (landscape, iPad).
_SAFARI_BAR_REACH = 60.0


#: The least drag the sweep makes in Safari between its bars' reach: less, and
#: it does not drag at all.
_SAFARI_MIN_DRAG = 40.0


#: The top band's least extent, from the top of the app: the status bar is not
#: in the tree, and the page starts below it (y=20 on an iPhone SE, 62 on a
#: 17 Pro).
_SAFARI_TOP_REACH = 100.0


#: Points inside the viewport's edge that the bar still takes. Measured: the
#: collapsed bottom bar took touches 4 pt above the viewport's foot on every
#: phone (812 against 816 on a 17 Pro), and a collapsed top bar 2 pt below its
#: top; an expanded bar took none. A tap that close is refused, at the cost of
#: a few points an expanded bar would have let through.
_SAFARI_SLOP_BELOW = 6.0


_SAFARI_SLOP_ABOVE = 3.0


#: How far the page root's height may differ from the document's and still be
#: it: 3003 against 3000 was measured with the bar collapsed.
_ROOT_SLACK_PT = 6.0


#: What a landing check asks the page: how far it is scrolled, how tall its
#: viewport is, the pinch zoom, and how tall the document is -- the last to
#: confirm the accessibility tree's page root is this document.
_VIEWPORT_SCRIPT = (
    "JSON.stringify([window.scrollY, window.innerHeight, "
    "window.visualViewport ? window.visualViewport.scale : 1, "
    "document.documentElement.scrollHeight])")


#: Long enough for a cold Web Inspector connection (2.4 s measured), which a
#: landing check pays once; a warm one answers in about 0.45 s.
_VIEWPORT_TIMEOUT_S = 4.0


#: How long the viewport question waits for another web call to finish before
#: the landing goes unchecked.
_VIEWPORT_LOCK_WAIT_S = 1.0


#: Where get_web_content's elements came from (`extra_attrs["source"]`): merged
#: into later reads for a minute, with no `web_page`.
_WEB_OVERLAY_SOURCES = frozenset({"web-inspector", "web-probe"})


def _from_a_page(element: UIElement) -> bool:
    """Whether `element` is on a web page: found there by sim-bridge
    (`web_page`), or read by get_web_content and merged into the tree."""
    return bool(element.web_page) or (
        (element.extra_attrs or {}).get("source") in _WEB_OVERLAY_SOURCES)


def _safari_bars(elements: list[UIElement]) -> tuple[float, float, float] | None:
    """Where Safari's chrome is, from the tree: (top of the app, the lowest edge
    of the chrome in the screen's upper half, the top of the chrome in its lower
    half) -- the app's own top and foot where a half has none. None when Safari
    is not in front.

    Halves, because the bars move: at the largest text size the bottom bar is
    two rows, and its address row sat above the screen's bottom 15% on an
    iPhone SE (y=548 of 667); in landscape and on an iPad the bar is at the top.
    """
    apps = [e for e in elements if e.type == "Application"]
    if not apps or (apps[0].label or "") != "Safari" or not apps[0].frame:
        return None
    oy = float(apps[0].frame.get("y", 0))
    height = float(apps[0].frame.get("height", 0))
    if not height:
        return None
    middle = oy + height / 2
    native = [e.frame for e in elements
              if e.frame and not _from_a_page(e) and e.type != "Application"]
    lower = [float(f["y"]) for f in native if float(f["y"]) >= middle]
    upper = [float(f["y"]) + float(f.get("height", 0)) for f in native
             if float(f["y"]) + float(f.get("height", 0)) <= middle]
    return oy, (max(upper) if upper else oy), (min(lower) if lower else oy + height)


def _safari_side(target: UIElement, y: float, elements: list[UIElement]) -> str | None:
    """"below" or "above" when `target` is a Safari page element whose tap
    point (at `y`) is close enough to Safari's chrome that only the page can
    say whether the point is inside its viewport; None when the question does
    not arise.

    The tree decides only when to ask, never the answer: where the viewport
    ends moved by 40 pt between the bar's two states, and how far it sits from
    the bar's controls differed between them and with the text size.
    """
    if not target.web_page:
        return None
    bars = _safari_bars(elements)
    if bars is None:
        return None
    oy, top_bar, bar = bars
    below = y >= bar - _SAFARI_BAR_REACH
    above = y <= max(oy + _SAFARI_TOP_REACH, top_bar + _SAFARI_BAR_REACH)
    if below and above:
        # Bars close enough together that the point is in reach of both:
        # either edge may be the one it is past (CodeRabbit on #856).
        return "both"
    if below:
        return "below"
    if above:
        return "above"
    return None


def _page_viewport(elements: list[UIElement], answer: dict | None) -> tuple[float, float] | None:
    """The page's viewport on screen, (top, bottom), from the page's own
    answer to `_VIEWPORT_SCRIPT`, or None when it cannot be placed.

    The page root -- the first page element, as sim-bridge lists it -- spans
    the whole document, so its top plus `scrollY` is the viewport's top.
    Measured: a root at y=-441 scrolled 503 put the viewport at 62, where the
    page's own touches placed it. Only believed when the root is as tall as
    the document and the page is not zoomed: anything else is a pairing this
    arithmetic does not describe.
    """
    if not answer or answer.get("threw") or not isinstance(answer.get("value"), str):
        return None
    root = next((e for e in elements if e.web_page and e.frame), None)
    if root is None:
        return None
    try:
        scroll_y, inner_h, scale, doc_h = (float(v) for v in json.loads(answer["value"]))
        top = float(root.frame["y"])
        root_h = float(root.frame["height"])
    except (TypeError, ValueError, KeyError):
        return None
    if inner_h <= 0 or abs(scale - 1.0) > 0.01 or abs(root_h - doc_h) > _ROOT_SLACK_PT:
        return None
    viewport_top = top + scroll_y
    return viewport_top, viewport_top + inner_h


def _outside_viewport(side: str, y: float,
                      viewport: tuple[float, float]) -> str | None:
    """Which chrome takes a tap at `y`, "below" or "above", or None when it
    lands on the page; each takes the few points inside the edge it reaches
    (`_SAFARI_SLOP_*`). `side` is `_safari_side`'s: the edges to check."""
    top, bottom = viewport
    if side in ("below", "both") and y >= bottom - _SAFARI_SLOP_BELOW:
        return "below"
    if side in ("above", "both") and y < top + _SAFARI_SLOP_ABOVE:
        return "above"
    return None


#: The chrome `_safari_side` names, as the unchecked warning says it.
_BAR_NAMES = {"below": "toolbar", "above": "status bar", "both": "toolbar or status bar"}


def _safari_cover(side: str) -> dict:
    """What a Safari page element outside the viewport is under, in
    `covered_by`'s shape."""
    label = "Safari's toolbar" if side == "below" else "the status bar"
    return {"type": "Other", "label": label, "identifier": None, "frame": None}
