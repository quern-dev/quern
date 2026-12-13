"""Scroll geometry: the scroll report, the header and footer a list scrolls
under, and the drag a sweep makes.
"""

from __future__ import annotations

from server.models import (
    UIElement,
)


def _scroll_report(sweep: dict, requested: bool | None) -> dict:
    """What happened about scrolling, said positively either way.

    Four cases and they need different things from the reader:

    - a sweep ran: how many swipes, and whether anything moved. The screen may
      have changed under them.
    - the caller said no: nothing to add.
    - the screen is recorded as fixed: the element is not here, and retrying
      with a sweep cannot help -- saying so saves a wasted round trip.
    - nobody has said: a sweep might help, so name the retry.

    The last two behave identically and read differently, which is the whole
    reason `scrollable` is tri-state rather than a boolean.
    """
    if sweep.get("attempted"):
        # `swipes`, `moved`, `ends` and `no_progress` only when something
        # measured them: Android's `scroll_into_view` compares a frame after
        # each swipe (#515), and an iOS sweep counts its swipes. Defaulting
        # them would state facts nobody established -- "swiped 0 times,
        # nothing moved" alongside `attempted: true` is a contradiction the
        # reader has to resolve. Absent means unmeasured; present means
        # measured.
        measured = {
            k: sweep[k] for k in ("swipes", "moved", "ends", "no_progress", "timed_out",
                                  "deadline_s") if k in sweep
        }
        return {
            "attempted": True,
            **measured,
            "screen": sweep.get("screen"),
            "detail": (
                "the screen was swiped to look for this element, so it may have "
                "moved or changed since you last read it"
            ),
        }
    if requested is False:
        return {"attempted": False, "reason": "scroll_to_find=false"}
    if sweep.get("platform") == "android":
        # Android's sweep is the selector-based `scroll_into_view` on the fast
        # path, which no knowledge base gates -- so neither iOS remedy applies
        # here. `scroll_to_find=true` is already the effective default, and
        # nothing on this platform reads `scrollable`. Saying either would send
        # the caller somewhere that cannot help.
        return {
            "attempted": False,
            "reason": "not_searchable",
            "detail": (
                "this query did not take the selector path, which is the only "
                "one that scrolls on Android. Re-run with just label= or "
                "identifier= -- no element_type or value -- to have quern "
                "scroll looking for it."
            ),
        }
    if requested is True:
        # Asked for and not done, which only happens when the search was not
        # eligible: `scroll_to_element` can only reach an exact label or
        # identifier, so `label_contains`, `label_prefix` and a bare
        # `element_type` fall through. Telling that caller to "retry with
        # scroll_to_find=true" -- which the unknown branch below does -- is
        # advice they have already taken.
        return {
            "attempted": False,
            "reason": "not_searchable",
            "detail": (
                "scrolling can only search for an exact label or identifier, "
                "so this query was not eligible. Re-run with label= or "
                "identifier= to have quern scroll looking for it."
            ),
        }
    known = sweep.get("known_scrollable")
    if known is False:
        return {
            "attempted": False,
            "reason": "screen_not_scrollable",
            "screen": sweep.get("screen"),
            "detail": (
                f"{sweep.get('screen')!r} is recorded as not scrolling, so the "
                "element is not on it. Scrolling will not find it."
            ),
        }
    if sweep.get("why") == "read_failed":
        return {
            "attempted": False,
            "reason": "screen_unreadable",
            "detail": (
                "the screen could not be read, so quern cannot tell which "
                "screen this is or whether it scrolls. Retry, or pass "
                "scroll_to_find explicitly."
            ),
        }
    if sweep.get("why") == "needs_page_urls":
        return {
            "attempted": False,
            "reason": "needs_page_urls",
            "screen": None,
            "detail": (
                "this app's screens are identified by web page URL, which the "
                "scrollability lookup does not read, so it cannot tell whether "
                "this screen scrolls. Pass scroll_to_find explicitly. "
                "(`identified_as` on the screen context may still name the "
                "screen -- identification does read the page listing, so the "
                "two can disagree about how much is known.)"
            ),
        }
    if sweep.get("why") == "ambiguous":
        # Distinct from "nobody recorded it", because the fix is different and
        # the usual cause is mundane: landmarks loaded for two apps at once,
        # where one screen matches both. Folding this into "unknown" told the
        # caller to record something they had already recorded.
        candidates = sweep.get("candidates") or []
        named = ", ".join(repr(c) for c in candidates)
        return {
            "attempted": False,
            "reason": "screen_ambiguous",
            "screen": None,
            # Named, because the remedy needs them. "Load landmarks for one app
            # at a time" is unactionable if the caller cannot tell which two
            # collided -- and this list was computed and then dropped on the
            # way out, so the advice arrived without the one fact it needed.
            "candidates": candidates,
            "detail": (
                f"more than one known screen matches what is on the device"
                f"{' (' + named + ')' if named else ''}, so quern will not "
                "guess which one's scrollability applies. Load landmarks for "
                "one app at a time, or pass scroll_to_find explicitly."
            ),
        }
    return {
        "attempted": False,
        "reason": "scrollability_unknown",
        "screen": sweep.get("screen"),
        "detail": (
            "no sweep was attempted because nothing records whether this screen "
            "scrolls. If the element may be off-screen, retry with "
            "scroll_to_find=true; to make that automatic, add `scrollable: true` "
            "to the screen's knowledge-base entry."
        ),
    }


#: Below the header's last control, an upward swipe starts this far down:
#: the bar itself, which the push does not list, ends below its controls.
#: Measured on the hosted Lazy screen, the Top button ending at 142: swipes
#: up from 150 and 166 moved nothing, from 170 on they scrolled the list.
_HEADER_MARGIN = 36.0


_HEADER_TYPES = frozenset({"Button", "Heading"})


def _header_bottom(elements: list[UIElement], clearance: float, screen_height: float) -> float:
    """Where the header the screen shows ends, when it reaches past the usual
    chrome clearance; 0.0 when it does not, or nothing says.

    A navigation bar's controls and title are small elements that begin above
    the clearance: their lowest edge, with a margin, is where content can
    begin. Measured on the probe's SwiftUI-hosted Lazy screen (#664): two bars,
    the list from y=156, and every upward swipe from 140 moved nothing -- the
    sweep took that for the top of a 200-row list. From 250 it moved 10 rows.
    Only a bar's own kinds of element count, its buttons and its title: a
    list's rows scrolled up under the bar start above the clearance too, and
    counted as header they pushed the start to 213 on that screen. A large
    element is not a control either, and the answer is held to the upper 40%
    of the screen, so a drag keeps its room.
    """
    small = screen_height * 0.15
    bottoms = [
        e.frame["y"] + e.frame["height"] for e in elements
        if e.frame and e.type in _HEADER_TYPES
        and e.frame["y"] < clearance and e.frame["height"] < small
    ]
    if not bottoms:
        return 0.0
    edge = max(bottoms) + _HEADER_MARGIN
    return min(edge, screen_height * 0.4) if edge > clearance else 0.0


def _footer_top(elements: list[UIElement], screen_height: float, screen_width: float) -> float:
    """`_footer`'s top alone."""
    return _footer(elements, screen_height, screen_width)[0]


def _footer(elements: list[UIElement], screen_height: float,
            screen_width: float) -> tuple[float, set[tuple]]:
    """Where a bar along the bottom -- a tab bar, a toolbar -- begins, or the
    screen's height when nothing says there is one (#709).

    The push has no TabBar or Toolbar: its tab items are Buttons. What tells
    a bar from a list's last rows, which can be Buttons too, is two or more
    narrow controls side by side at one height in the bottom 15% of the
    screen; a row spans the width. Measured on the probe's hosted tab bar,
    iPhone 11: five Buttons 79x54 at y=817 on an 896 pt screen. Without this a
    sweep took "Row 40" at y=831 for in view, and the tap the obstruction
    check then refused was under the Scroll tab.

    Returns the bar's top -- the screen's height when there is none -- and
    its items (`_footer_key`), which are judged as being on it, not under it.
    Narrow is under three quarters of the width: a two-tab bar's items are
    half each (CodeRabbit on #712), a row is all of it.
    """
    low = screen_height * 0.85
    narrow = screen_width * 0.75
    rows: dict[int, list[UIElement]] = {}
    for e in elements:
        f = e.frame
        if (f and e.type == "Button" and f["y"] >= low and f["width"] < narrow
                and f["height"] < screen_height * 0.15):
            rows.setdefault(round(f["y"]), []).append(e)
    bars = {y: row for y, row in rows.items()
            if len({round(e.frame["x"]) for e in row}) >= 2}
    # A search field floating over the list's bottom, as iOS 26 and 27
    # Settings' is: one wide field, so no bar by the rule above. It takes
    # touches well above its own frame (`_FIELD_REACH`), and a sweep whose
    # drags started there moved nothing and gave up "nothing scrollable"
    # from Settings' top (#709).
    fields = [e for e in elements
              if e.frame and e.type in _FLOATING_FIELDS and e.frame["y"] >= low
              and e.frame["height"] < screen_height * 0.15]
    tops = [float(y) for y in bars] + [e.frame["y"] - _FIELD_REACH for e in fields]
    if not tops:
        return screen_height, set()
    items = {_footer_key(e) for row in bars.values() for e in row}
    items |= {_footer_key(e) for e in fields}
    return min(tops), items


#: Fields that float over a list's bottom rather than scroll with it.
_FLOATING_FIELDS = frozenset({"TextField", "SearchField"})


#: How far above its own frame a floating field takes touches. Measured on an
#: iPhone 11 (iOS 27.2.1), Settings' top level: the search field's frame
#: starts at y=830 (its glass capsule is drawn from about 820), and a drag
#: moved the list from y=770 and below, never from 775 and above.
_FIELD_REACH = 48.0


#: How far above the bottom chrome a drag starts.
_FOOTER_DRAG_MARGIN = 16.0


def _footer_key(e: UIElement) -> tuple:
    """A bar item as the same item in a later read: a tab does not move."""
    f = e.frame or {}
    return (e.type, e.identifier, e.label, round(f.get("x", 0)), round(f.get("y", 0)))


def _sweep_drag(backend: object) -> tuple[float, float] | None:
    """A backend's own sweep drag speed (pt/s) and end hold, when it names
    them (#678); None for the rest, which drag in 0.3 s. Only numbers count:
    a test double answers every attribute."""
    rate = getattr(backend, "sweep_drag_pt_s", None)
    hold = getattr(backend, "sweep_hold_s", None)
    if isinstance(rate, (int, float)) and isinstance(hold, (int, float)) and rate > 0:
        return float(rate), float(hold)
    return None
