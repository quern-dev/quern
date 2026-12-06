"""DeviceControllerUI — mixin for UI inspection and interaction."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import json
import logging
import math
import re
import time
from typing import TYPE_CHECKING, TypeVar

from server.config import get_device_ui_reader
from server.device import gestures
from server.device.element_types import equivalence, related_type_names
from server.device.ios import coredevice_ax
from server.device.ios.coredevice_ax import (
    COREDEVICE_MIN_IOS,
    AppExitedDuringRead,
    BareAppTree,
    ScreenTooBusy,
    TurnNotTaken,
)
from server.device.ios.coredevice_input import types_on_us_keys
from server.device.ios.hinge import DEFAULT_SWEEP_MS, POSES
from server.device.media.screenshots import annotate_screenshot
from server.device.probing import (
    FILL_REPORT,
    SKIPPED_CONTAINERS,
    WEB_REPORT,
    fill_incomplete_note,
    frame_key,
)
from server.device.ui_elements import (
    _INTERACTIVE_TYPES,
    find_children_of,
    find_element,
    generate_screen_summary,
    get_center,
    get_tap_point,
    matched_by_title,
    parse_elements,
)
from server.device.web.web_probing import WebSweepResult
from server.models import (
    DeviceError,
    DeviceOperationUnsupportedError,
    DeviceType,
    InvalidDeviceRequestError,
    NoTunnelError,
    UIElement,
    WaitCondition,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from server.device.web.phone_webinspector import PhoneWebInspector

_T = TypeVar("_T")

#: The longest press a tap can hold, as for the timed gestures (#252).
MAX_HOLD_SECONDS = 10.0


def _hold(duration: float | None) -> dict:
    """`hold=` for a backend's tap, or nothing for an ordinary tap (#251).

    Checked before any device is looked for: a bad duration is a fact about
    the call. Passed only when given, so a backend's own tap stays the default.
    """
    if duration is None:
        return {}
    if not math.isfinite(duration) or duration <= 0 or duration > MAX_HOLD_SECONDS:
        raise InvalidDeviceRequestError(
            f"duration must be a number of seconds above 0 and at most "
            f"{MAX_HOLD_SECONDS:g}, not {duration!r}", tool="quern")
    return {"hold": float(duration)}


def covering_name(result: dict) -> str:
    """What an obstructed result says is in the way, for a sentence."""
    covering = result.get("covered_by") or {}
    what = f"{covering.get('type') or 'an element'} '{covering.get('label') or ''}'"
    return what.replace(" ''", "")


def _selector_deferred(tapped: dict | None) -> bool:
    """`tap_by_selector` pressed nothing and left the call to the dump path:
    the name matched several elements, or could not be counted (#512)."""
    return isinstance(tapped, dict) and "defer" in tapped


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


#: What a simulator's accessibility read says while SpringBoard is still
#: starting after a boot (sim-bridge): the screen is not readable *yet*.
SCREEN_NOT_READY_MARKERS = ("Failed to query accessibility tree",)


def screen_not_ready(error: BaseException) -> bool:
    """Whether a read failed only because the screen is not readable yet,
    which waiting cures -- not a busy screen, a crash or a missing device,
    which it does not."""
    return isinstance(error, DeviceError) and any(
        m in str(error) for m in SCREEN_NOT_READY_MARKERS)


def _build_screen_context(elements: list[UIElement]) -> dict:
    """Build a lightweight screen context dict from an existing elements list.

    Used to enrich error responses so callers know what screen the app is on
    when an action fails. Uses max_elements=10 for compact output.
    """
    try:
        summary = generate_screen_summary(elements, max_elements=10)
        return {
            "screen_title": summary.get("screen_title", ""),
            "summary": summary.get("summary", ""),
            "element_count": summary.get("element_count", 0),
            "interactive_elements": summary.get("interactive_elements", []),
        }
    except Exception:
        return {}  # best-effort — don't mask the original error



def _natively_there(web: UIElement, native: list[UIElement]) -> bool:
    """A web element the native tree carries too, in its own box (#708).

    A phone's tree push holds a web view's elements, framed as accessibility
    sees them: the probe's button is 24,276 86x21 there, 36,279 61x14 in the
    DOM. Not the same frame, so the exact match above missed it, and a tap by
    label was refused as ambiguous between the two. Same label, and the web
    element's centre inside the native one, is the same element -- of the
    same type, so a container that says what a control in it says, such as a
    web view labelled with the page title its heading carries, does not hide
    the control (CodeRabbit on #715).
    """
    from server.device.web.web_content import normalise

    label = normalise(web.label)
    if not label or not web.frame:
        return False
    cx = web.frame["x"] + web.frame["width"] / 2
    cy = web.frame["y"] + web.frame["height"] / 2
    for e in native:
        f = e.frame
        if (f and e.type == web.type and normalise(e.label) == label
                and f["x"] <= cx <= f["x"] + f["width"] and f["y"] <= cy <= f["y"] + f["height"]):
            return True
    return False


_WEB_JS = "web-js"


class _WebPage:
    """The page a web call acts on, whichever Web Inspector reaches it: `send`
    one protocol message and get its reply (None when it did not answer), or
    read its `console` history (#713, #714)."""

    def __init__(self, send: Callable[[str, dict], Awaitable[dict | None]],
                 console: Callable[[], Awaitable[list[dict]]]) -> None:
        self.send = send
        self.console = console


async def _choose_web_page(
        apps: list[dict], pages_of: Callable[[str], Awaitable[list[dict]]],
        on_screen: Callable[[str, int], Awaitable[bool]], bundle_id: str | None,
        page_id: int | None) -> tuple[dict, dict]:
    """The app and page `evaluate_web_js` runs in (#713): `page_id` among the
    listed pages, or else the one page on screen. A refusal names the pages,
    so the caller can choose."""
    if bundle_id:
        apps = [a for a in apps if a.get("bundle_id") == bundle_id]
        if not apps:
            raise InvalidDeviceRequestError(
                f"{bundle_id} is not connected to the Web Inspector: it must be running, "
                "with an inspectable web view (isInspectable = true).", tool=_WEB_JS)
    listed = [(a, p) for a in apps for p in await pages_of(a["application_id"])]
    if page_id is not None:
        chosen = [(a, p) for a, p in listed if p.get("page_id") == page_id]
        if len(chosen) == 1:
            return chosen[0]
        if chosen:
            raise InvalidDeviceRequestError(
                f"page {page_id} is listed by several apps "
                f"({', '.join(str(a.get('bundle_id')) for a, _ in chosen)}); "
                "pass bundle_id too.", tool=_WEB_JS)
        raise InvalidDeviceRequestError(
            f"no page {page_id} is listed{_listing(listed)}. On a physical iPhone only "
            "pages on screen are listed: a Safari tab in the background does not "
            "answer.", tool=_WEB_JS)
    shown = [(a, p) for a, p in listed if await on_screen(a["application_id"], p["page_id"])]
    if len(shown) == 1:
        return shown[0]
    if not shown:
        raise InvalidDeviceRequestError(
            f"no web page is on screen{_listing(listed)}. An app's web view must set "
            "isInspectable = true to be listed.", tool=_WEB_JS)
    raise InvalidDeviceRequestError(
        f"several web pages are on screen{_listing(shown)}; pass page_id.", tool=_WEB_JS)


def _listing(pages: list[tuple[dict, dict]]) -> str:
    if not pages:
        return ""
    return " (listed: " + "; ".join(
        f"page_id {p.get('page_id')} in {a.get('bundle_id')}, {p.get('url')}"
        for a, p in pages) + ")"


def _page_fields(app: dict, page: dict) -> dict:
    return {"bundle_id": app.get("bundle_id"), "page_id": page.get("page_id"),
            "url": page.get("url"), "title": page.get("title")}


def _no_answer(page: dict, timeout: float) -> str:
    return (f"page {page.get('page_id')} ({page.get('url')}) did not answer within "
            f"{timeout:g} s. A script that waits on something that never comes -- a "
            "Promise that never settles, a loop -- holds the page; anything it changed "
            "before then stays changed.")


def _web_content_hint(elements: list[UIElement]) -> str | None:
    """Why a lookup may have missed: the screen is web content the
    accessibility tree cannot see, and `get_web_content` is what reads it.

    Said only on a sign the tree is blind here, so it is not noise on every
    miss. Two signs, both from the native tree (docs/proposals/
    webview-automation-approach.md): Safari is in front, or the tree has
    collapsed to a bare Application that still has its name and a real frame --
    a presented web modal. Measured on iOS 26.5: after get_web_content, a
    Safari field was found and typed into by label. A tree collapsed by a
    poisoned bridge (#66) has a null label and a 0x0 frame, and gets no hint:
    get_web_content would not help there. Pass the whole tree; a filtered list
    of one looks collapsed.
    """
    apps = [e for e in elements if e.type == "Application"]
    if not apps:
        return None
    app = apps[0]
    if (app.label or "") == "Safari":
        why = "Safari is in front"
    elif len(elements) == 1 and app.label and app.frame \
            and app.frame.get("width") and app.frame.get("height"):
        why = "the accessibility tree holds nothing but the app itself"
    else:
        return None
    return (
        f"This looks like web content ({why}), which the accessibility tree "
        "does not include. Call get_web_content to read the page; its elements "
        "can then be found by label."
    )


async def _capture_screenshot(controller, udid: str, label: str) -> str | None:
    """Best-effort screenshot capture. Returns file path or None."""
    from server import screenshots

    return await screenshots.capture(controller, udid, label)


def _effective_filter_label(
    label: str | None,
    label_contains: str | None,
    label_prefix: str | None,
) -> str | None:
    """Return the label value to use for get_ui_elements filter_label.

    get_ui_elements uses filter_label for exact match optimization during
    parsing. For contains/prefix, we skip that optimization (return None)
    since the filter is applied post-parse by find_element.
    """
    return label

logger = logging.getLogger(__name__)

#: The deeper WDA look after a miss at the action depth (#470). Per request, as
#: context variables rather than per-device state: two requests on one device
#: must not read each other's result (#470 review). A caller resets them before
#: a lookup and reads them after it.
_DEEPENED: contextvars.ContextVar[int | None] = contextvars.ContextVar("_deepened", default=None)
_DEEPEN_TRIED: contextvars.ContextVar[bool] = contextvars.ContextVar("_deepen_tried", default=False)
#: The deeper query ran out of time: it established nothing, and WDA may still
#: be walking, so the caller must not queue a full read behind it.
_DEEP_TIMED_OUT: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "_deep_timed_out", default=False,
)
#: A deep hit tap_element is still using: (udid, shallow depth) to put back
#: once the tap is done.
_PENDING_RESTORE: contextvars.ContextVar[tuple[str, int] | None] = contextvars.ContextVar(
    "_pending_restore", default=None,
)

#: Said on the answer when Android's fast path saw its target vanish while
#: confirming it was at rest, and handed the call to the full-tree read (#514).
#: That read matches labels case-insensitively and can scroll some layouts,
#: so the caller is told it was taken (review).
_FAST_PATH_NOTE: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "_FAST_PATH_NOTE", default=None)
_VANISHED_NOTE = ("the element moved or vanished while quern checked it was at rest, "
                  "so it was looked for again by reading the whole screen")

#: Look deeper only when the shallow look was this quick. A slow shallow query
#: means a dense screen, where a deep walk is slower still: the 200-row table
#: that took 34.5s at full depth (F35) is exactly the screen to leave alone.
DEEPEN_MAX_SHALLOW_SECONDS = 1.0
#: The deeper query's own bound. It times out without being re-sent or dropping
#: the connection, so a miss costs at most this much (#470 review).
DEEP_QUERY_TIMEOUT = 5.0
#: A deep miss slower than this is a dense screen, like a slow shallow one: no
#: /source fallback behind a runner that may still be walking.
SLOW_DEEP_MISS_SECONDS = 3.0


def _begin_lookup() -> None:
    _DEEPENED.set(None)
    _DEEPEN_TRIED.set(False)
    _DEEP_TIMED_OUT.set(False)



def _with_queried_identifier(raw: list[dict], identifier: str | None) -> list[dict]:
    """Restore the identifier a WDA query matched on, where WDA left it out.

    A query naming the identifier -- `name == '...'` in a predicate -- returns
    only elements carrying it, but WDA's compact response often echoes the
    class name in `name`, which the mapper rightly discards. The element then
    came back with no identifier, and the caller's own `find_element`, which
    checks the identifier again, dropped it: `tap_element` with an identifier
    *and* an element type was not_found on every WDA device, while the same
    identifier alone worked. `find_elements_by_query` already does this for the
    `accessibility id` strategy; this is the predicate path, which does not
    pass through that branch.
    """
    if identifier:
        for item in raw:
            if not item.get("AXUniqueId"):
                item["AXUniqueId"] = identifier
    return raw


def _deepen_allowed(snapshot_depth: int | None, deepen: bool) -> bool:
    """Whether a miss at the read depth may look again deeper (#494).

    An explicit depth below the full depth is a floor, not a ceiling: it used
    to turn the deeper look off, so a caller pinning the default 12 for speed
    got a 404 for an element at 14 that a caller passing nothing found (the
    conformance driver hit it on the probe's Lazy tab). The look itself keeps
    its gates (#470): only after a quick shallow miss, bounded, never /source.
    `deepen=False` keeps an exact-depth read, for diagnostics and for checking
    a recorded depth (#375).
    """
    from server.device.ios.wda_client import SNAPSHOT_MAX_DEPTH

    # At or above the full depth there is nothing deeper to try; _deeper_query
    # also returns early there, so this is the reason rather than the guard.
    return deepen and (snapshot_depth is None or snapshot_depth < SNAPSHOT_MAX_DEPTH)


def _depth_detail(
    read_depth: int, *, tried: bool, timed_out: bool, opted_out: bool,
) -> str:
    """How deep a WDA miss looked, and how to look deeper (#470, #494).

    Every not-found from a depth-limited read says this: without it "not
    found" reads as "not there", which a shallow miss is not.
    """
    from server.device.ios.wda_client import SNAPSHOT_MAX_DEPTH

    if read_depth >= SNAPSHOT_MAX_DEPTH:
        # deepen has nothing to add here, so it is not offered as the way on.
        return (
            f" (read through WDA at snapshot_depth={read_depth}, the full depth; "
            "if the element is nested deeper still, pass a larger snapshot_depth)"
        )
    if opted_out:
        return (
            f" (read through WDA at snapshot_depth={read_depth} only, as deepen=false "
            "asked; drop it, or pass a larger snapshot_depth, to look deeper)"
        )
    if timed_out:
        return (
            f" (read through WDA at snapshot_depth={read_depth}; the deeper "
            f"query at {SNAPSHOT_MAX_DEPTH} timed out, so this screen may be "
            "too dense to search deeper automatically -- pass snapshot_depth "
            "if the element is nested deeper)"
        )
    if tried:
        return (
            f" (read through WDA at snapshot_depth={read_depth}, and "
            f"queried again at {SNAPSHOT_MAX_DEPTH}; if the element is "
            "nested deeper still, retry with a larger snapshot_depth)"
        )
    return (
        f" (read through WDA at snapshot_depth={read_depth}; if the "
        "element is nested deeper, retry with a larger snapshot_depth)"
    )


def _note_deepened(result: dict, deepened: int | None, shallow: int | None) -> None:
    """Say a lookup found its element only by reading deeper (#470), and how to
    skip the shallow miss next time on this screen."""
    if deepened is None:
        return
    result["snapshot_depth"] = deepened
    result["depth_note"] = (
        f"found only at snapshot_depth={deepened}, after a miss at {shallow}; "
        f"pass snapshot_depth={deepened} on this screen to skip the shallow read"
    )


def _note_equivalence(result: dict, element_type: str | None, element: UIElement) -> None:
    """Add `matched_via` when `element_type` matched only through equivalence.

    So a caller can tell a `RadioButton` filter that found a `Button` (the same
    tab item, read through WDA) from one that matched exactly. Exact matches,
    and calls with no type, carry nothing -- see `element_types.equivalence`.
    """
    if element_type and (via := equivalence(element_type, element.type)):
        result["matched_via"] = via


#: Tools whose failure means the *backend* broke, not that the device
#: answered. Swallowing one of these turns "I could not look" into "I looked
#: and found nothing", which downstream reads as a fact about the app.
_BACKEND_FAILURE_TOOLS = frozenset({"sim-bridge", "idb", "wda", "u2"})


def _changed_by_keyboard(segment: str, keys: str) -> bool:
    """Whether `segment` is what the phone's keyboard or input method made of
    the ASCII `keys` (#664): characters outside ASCII where only ASCII was
    typed -- kana, full-width symbols -- and nothing that is neither. An app's
    own change (a phone-number mask's "-", a validator dropping a character,
    autocorrect's "the") is ASCII from ASCII and is not this.
    """
    return (keys.isascii() and not segment.isascii()
            and all(c in keys or not c.isascii() for c in segment))


def _keyboard_correction(before: str, after: str, keys: str, text: str) -> str | None:
    """What the field should be set to when typing `keys` (for `text`) turned
    `before` into `after`, or None when it should not be set at all (#664).

    Set only for what the phone did: its keyboard changed the keys, or quern
    typed only the part of `text` US keys type (`keys` then differs from it).
    Anything else -- an input mask, a validator, autocorrect rewriting an
    earlier word -- is the app's or iOS's doing, which a set would overwrite
    and report as success, so it stays an error as it is through WDA (#682
    review).

    Typing inserts, so a field that held `before` holds it around what arrived.
    When it does not, `before` was an empty field's placeholder, which the
    first key replaces: the field is set to `text` only if everything in it is
    the keyboard's making. And when where the keys went is ambiguous -- "ab"
    becoming "açab" could be either side of the "a" -- nothing is set rather
    than a guess.
    """
    def explained(segment: str) -> bool:
        return _changed_by_keyboard(segment, keys) or (keys != text and segment == keys)

    shortest = min(len(before), len(after))
    prefix = 0
    while prefix < shortest and before[prefix] == after[prefix]:
        prefix += 1
    suffix = 0
    while suffix < shortest and before[-1 - suffix] == after[-1 - suffix]:
        suffix += 1
    if prefix + suffix < len(before):
        return text if explained(after) else None
    results = set()
    for k in range(len(before) - suffix, min(prefix, len(before)) + 1):
        inserted = after[k:len(after) - (len(before) - k)]
        if not explained(inserted):
            return None
        results.add(before[:k] + text + before[k:])
    return results.pop() if len(results) == 1 else None


def _inserted_into(before: str, after: str, text: str) -> bool:
    """Whether `after` is exactly `before` with `text` inserted at one place."""
    if len(after) != len(before) + len(text):
        return False
    start = after.find(text)
    while start != -1:
        if after[:start] + after[start + len(text):] == before:
            return True
        start = after.find(text, start + 1)
    return False



#: Labels of system overlays that enclose everything under them, so the
#: containment rule below would read them as a container. UIKit's popover
#: dimming view: a Safari tip left it over the whole screen, taking every tap.
_OVERLAY_LABELS = frozenset({"dismiss popup"})


def _contains(outer: dict, inner: dict, slack: float = 1.0) -> bool:
    return (outer["x"] - slack <= inner["x"]
            and outer["y"] - slack <= inner["y"]
            and inner["x"] + inner["width"] <= outer["x"] + outer["width"] + slack
            and inner["y"] + inner["height"] <= outer["y"] + outer["height"] + slack)


#: The outer element a part may be folded into: something a tap is aimed at.
_CONTROL_TYPES = frozenset({
    "Button", "Cell", "Link", "RadioButton", "Switch", "Toggle", "TextField",
    "SecureTextField", "SearchField", "MenuItem", "Tab", "CheckBox",
})
#: The parts that may be folded: decoration a control carries -- its icon, its
#: title -- never something a tap could mean on its own.
_DECORATION_TYPES = frozenset({"Image", "Icon", "StaticText", "Text", "Heading"})


def _fold_nested_matches(matches: list[UIElement]) -> tuple[list[UIElement], list[UIElement]]:
    """Fold matches that are parts of another match into it (#490).

    A tab-bar item and its own icon both carry the label "More"; a cell and
    its text, a button and its title, the same. Each pair is one control, and
    answering `ambiguous` made the caller add an element_type to tap the one
    obvious thing -- on WDA, where both "More"s read as Button once a More
    screen is pushed, the probe README had to say to tell them apart by
    position.

    A decoration match (an image, text) whose frame lies inside a control
    match's (a button, a cell) with the same, non-empty label is folded into
    the control. Nothing else folds, and each limit is a case review found
    tapping the wrong thing:
    - a control inside a container -- a Switch in its Cell, a Delete button in
      an Alert titled "Delete" -- stays ambiguous: the outer one's centre is
      not the inner control;
    - unlabelled matches never fold: two empty labels are not "the same", and
      an identifier SwiftUI copies onto a container's children would fold the
      button into the container;
    - matches side by side, with different labels or without a frame stay.

    Returns (kept, folded).
    """
    def key(e: UIElement) -> str:
        return (e.label or "").strip().lower()

    def absorbs(outer: UIElement, part: UIElement) -> bool:
        return (outer.type in _CONTROL_TYPES and part.type in _DECORATION_TYPES
                and key(outer) != "" and key(outer) == key(part)
                and _contains(outer.frame, part.frame))

    def area(e: UIElement) -> float:
        return e.frame["width"] * e.frame["height"] if e.frame else 0.0

    framed = [m for m in matches if m.frame]
    if len(framed) < 2:
        return matches, []
    # Largest first; among equals, a control before its text or icon.
    order = sorted(framed, key=lambda e: (-area(e), e.type not in _CONTROL_TYPES))
    kept: list[UIElement] = []
    folded: list[UIElement] = []
    for m in order:
        if any(absorbs(k, m) for k in kept):
            folded.append(m)
        else:
            kept.append(m)
    if not folded:
        return matches, []
    # The caller's order, so the rest of the code sees what it saw before.
    # By identity: two equal elements, one folded and one kept, compare equal.
    folded_ids = {id(f) for f in folded}
    survivors = [m for m in matches if id(m) not in folded_ids]
    return survivors, folded


def _note_collapsed(result: dict, folded: list[UIElement]) -> None:
    """Say which matches were folded into the tapped one, so a tap on a
    container is never silent (#490)."""
    if folded:
        result["collapsed"] = [
            {"type": f.type, "label": f.label, "identifier": f.identifier} for f in folded
        ]


def _note_excluded(result: dict, excluded: list[UIElement]) -> None:
    """Say which matches were dropped as unreachable, so a tap that chose one
    of several is never silent about the others (#816)."""
    if excluded:
        result["excluded_occluded"] = [
            {"type": e.type, "label": e.label, "identifier": e.identifier,
             "occluded_by": e.occluded_by} for e in excluded
        ]


def _hit_owner(screen: list[UIElement], frame: dict[str, float]) -> UIElement | None:
    """The smallest element on `screen` whose frame holds `frame`, the
    application aside; None when none does."""
    owners = []
    for e in screen:
        if e.type == "Application" or not e.frame:
            continue
        try:
            ef = {k: float(e.frame[k]) for k in ("x", "y", "width", "height")}
        except (KeyError, TypeError, ValueError):
            continue
        if _contains(ef, frame):
            owners.append((ef["width"] * ef["height"], e))
    return min(owners, key=lambda o: o[0])[1] if owners else None


def _encloses(e: UIElement, frame: dict[str, float]) -> bool:
    """`e`'s frame holds `frame`: a container of it, not something on top."""
    try:
        ef = {k: float(e.frame[k]) for k in ("x", "y", "width", "height")}
    except (KeyError, TypeError, ValueError):
        return False
    return _contains(ef, frame)


#: How old a cached read may be and still say whose a hit is (#816). The read
#: the target was found in is normally the newest, written moments before the
#: hit-test. A read that skipped containers is not cached, so the entry can be
#: an earlier one; this bound, and the target having to be in it at the same
#: frame, are what keep an earlier screen from deciding.
_TREE_FRESH_S = 10.0

#: A warning for a tap whose landing could not be checked: a Safari page
#: element near the chrome, when the page could not say where it shows. Set by
#: `_safari_landing`, read by the tap that called it.
_LANDING_UNCHECKED: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "_LANDING_UNCHECKED", default=None)

#: How many of a tap's matches are hit-tested before it is called ambiguous
#: (#816): an element and the copies an overlay leaves behind it, not a label
#: every row of a list shares.
_AMBIGUOUS_CHECKED = 6

#: How many of a `visible` wait's matches are hit-tested a poll (#816): enough
#: for an element and the copies an overlay leaves behind it, bounded so a
#: label every row shares does not cost a quarter-second a row.
_VISIBLE_CHECKED = 4


def _is_the_hit(e: UIElement, frame: dict[str, float], hit: dict | None,
                slack: float = 0.5) -> bool:
    """`e` is the element the hit-test answered with: at its frame, to within
    `slack` points on each edge, and saying what it says -- type, label and,
    where both have one, identifier. A frame alone cannot tell an overlay
    from a part of the target that has moved to where the overlay was."""
    try:
        if not all(abs(float(e.frame[k]) - frame[k]) <= slack
                   for k in ("x", "y", "width", "height")):
            return False
    except (KeyError, TypeError, ValueError):
        return False
    if hit is None:
        return True
    if (hit.get("type") or "") != (e.type or ""):
        return False
    if str(hit.get("AXLabel") or "").strip() != (e.label or "").strip():
        return False
    ident = hit.get("AXUniqueId")
    return not (ident and e.identifier and ident != e.identifier)


def _hit_is_the_targets(target: UIElement, frame: dict[str, float],
                        tree: list[UIElement], hit: dict | None = None) -> bool | None:
    """Whether a hit inside the target's frame is the target or one of its
    own parts, judged by where the hit sits in the tree it was read from.

    `tree` is a read flattened in tree order with each element's depth, as
    sim-bridge's is, so the target's own parts are the run of elements after
    it that sit deeper. The hit belongs to the smallest element whose frame
    holds the hit's. True when that is the target or one of its parts, False
    when it is some other element -- an overlay that happens to fit inside the
    target, such as Settings' floating search field (28,808 346x28) inside the
    StandBy row (16,796 370x52), which took the tap while tap_element answered
    ok (#816). None when the tree cannot say: the target is not in it, it
    carries no depths, the owner holds the target too (a wrapper the same
    size as it, which is a container and not something on top), the owner
    was placed by probing, which gives no depth, or no element in the tree
    is the hit itself: at its frame and, given `hit`, saying what it says. A
    refusal needs the hit in the tree, or the tree is not the screen the hit
    came from.
    """
    index = next((i for i, e in enumerate(tree) if _same_element(e, target)), None)
    if index is None or tree[index].depth is None or not target.frame:
        return None
    depth = tree[index].depth
    own = [tree[index]]
    for e in tree[index + 1:]:
        if e.depth is None:
            continue
        if e.depth <= depth:
            break
        own.append(e)
    # The hit is the element in the tree that says what it says, where there
    # is one. Smallest-holding alone breaks a tie by tree order, and a part of
    # the target listed before an overlay of the same frame would win it, so
    # the overlay's tap would answer ok (CodeRabbit on #824).
    exact = [e for e in tree if e.type != "Application" and e.frame
             and _is_the_hit(e, frame, hit)] if hit is not None else []
    if exact:
        mine = [any(e is o for o in own) for e in exact]
        if all(mine):
            return True
        if any(mine):
            return None  # the target's part and something else, alike: cannot say
        owner = exact[0]
    else:
        owner = _hit_owner(tree, frame)
        if owner is None:
            return None
        if any(owner is e for e in own):
            return True
    tframe = {k: float(target.frame[k]) for k in ("x", "y", "width", "height")}
    if owner.depth is None or _encloses(owner, tframe):
        return None
    if not _is_the_hit(owner, frame, hit):
        # The tree does not show the hit as the hit-test found it, so it is
        # not the screen the hit came from: a part of the target that has
        # moved since the read, even to where the overlay was, would be
        # placed in an overlay that has since gone, and its tap refused
        # (CodeRabbit on #824).
        return None
    return False


def _sharing_the_point(target: UIElement, x: float, y: float,
                       screen: list[UIElement] | None) -> list[UIElement]:
    """The other controls on a pushed screen that also hold the tap point,
    overlapping the target without one holding the other.

    A phone's tree push lists an overlay's rows and the rows hidden beneath
    it, and its hit-test calls both reachable: measured on an iPhone 11 with
    Settings' search open, the "Wi-Fi" row behind it hit-tested as itself,
    and `tap_element` answered ok for a tap the search took. Rows sit edge to
    edge and a control's own parts sit inside it, so two controls that
    cross like this are layered. Which is on top the push does not say, so
    this is a warning, never a refusal: it would refuse the visible one too.
    """
    if not screen or not target.frame:
        return []
    try:
        tframe = {k: float(target.frame[k]) for k in ("x", "y", "width", "height")}
    except (KeyError, TypeError, ValueError):
        return []
    found = []
    for other in screen:
        if other.type not in _CONTROL_TYPES or not other.frame or _same_element(other, target):
            continue
        try:
            oframe = {k: float(other.frame[k]) for k in ("x", "y", "width", "height")}
        except (KeyError, TypeError, ValueError):
            continue
        holds = (oframe["x"] <= x <= oframe["x"] + oframe["width"]
                 and oframe["y"] <= y <= oframe["y"] + oframe["height"])
        if holds and not _contains(tframe, oframe) and not _contains(oframe, tframe):
            found.append(other)
    return found


def _same_element(a: UIElement, b: UIElement) -> bool:
    return (a.type, a.identifier, a.label, a.frame) == (b.type, b.identifier, b.label, b.frame)


#: How much of the smaller frame two frames must share to be one element.
_SAME_PLACE = 0.8


def _same_place(label: str, frame: dict[str, float], target_label: str | None,
                tframe: dict[str, float]) -> bool:
    """The hit says what the target says and covers most of where it is.

    The overlap is of the smaller frame, so a row's text, inset from the
    row's edges, counts; a navigation bar's title that says the same as a row
    scrolled under it does not -- a short title shares a sliver of a row's
    area -- and stays covering, as it is."""
    if not label.strip() or label.strip() != (target_label or "").strip():
        return False
    w = (min(frame["x"] + frame["width"], tframe["x"] + tframe["width"])
         - max(frame["x"], tframe["x"]))
    h = (min(frame["y"] + frame["height"], tframe["y"] + tframe["height"])
         - max(frame["y"], tframe["y"]))
    if w <= 0 or h <= 0:
        return False
    smaller = min(frame["width"] * frame["height"], tframe["width"] * tframe["height"])
    return smaller > 0 and w * h >= _SAME_PLACE * smaller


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


def _hit_at(hit: dict | None, x: float, y: float) -> dict | None:
    """A hit-test's answer, if its frame holds the point it was asked about.

    Anything else says nothing about the point. The phone's hit-test answers
    on the home screen with the icon beside the one there: measured on an
    iPhone 11 (iOS 27.2.1), FaceTime's centre answered Calendar and Calendar's
    FaceTime, Photos and Camera likewise, so every icon tapped by name was
    refused as covered by its neighbour; inside apps it answered correctly.
    The web probes learned the same of whitespace (`hit_contains`).
    """
    from server.device.web.web_probing import hit_contains

    return hit if hit and hit_contains(hit.get("frame"), x, y) else None


def _occlusion_of(target: UIElement, hit: dict,
                  tree: list[UIElement] | None) -> tuple[bool | None, dict | None]:
    """Whether a tap at `target`'s point reaches it, as `get_ui_tree
    occlusion=true` reports it (#816): (True, what covers it), (False, None)
    when the hit is shown to be the target's, or (None, None) when nothing
    says either way.

    `_covering_element` answers None both for a hit that is the target and
    for one it cannot judge, which is right for a tap -- a check that could
    not run must not refuse one -- and wrong for a report, where None would
    read as clear (CodeRabbit on #834). So clear is only what is established:
    the hit is the target's own frame, or the target read a moment apart, or
    sits inside it and is in `tree`, in the target's own subtree. A hit
    that encloses the target is a container and proves nothing, and one
    inside it with no tree to place it, or a tree that cannot, is unknown.
    """
    covering = _covering_element(target, hit, tree=tree)
    if covering is not None:
        return True, {k: covering.get(k) for k in ("type", "label", "identifier")}
    try:
        frame = {k: float(hit["frame"][k]) for k in ("x", "y", "width", "height")}
        tframe = {k: float(target.frame[k]) for k in ("x", "y", "width", "height")}
    except (KeyError, TypeError, ValueError):
        return None, None
    inside, around = _contains(tframe, frame), _contains(frame, tframe)
    if inside and around:
        return False, None
    if inside:
        # Clear only with the hit itself in the read: where it is not, the
        # tree places it by the smallest element holding it, which may be a
        # part of the target while the hit is something the read never saw.
        # True there lets a tap through, as it should; it does not show the
        # tap reaches the target (CodeRabbit on #834).
        seen = bool(tree) and any(
            e.type != "Application" and e.frame and _is_the_hit(e, frame, hit)
            for e in tree)
        placed = _hit_is_the_targets(target, frame, tree, hit) if seen else None
        return (False, None) if placed is True else (None, None)
    if around:
        return None, None
    if _same_place(str(hit.get("AXLabel") or ""), frame, target.label, tframe):
        return False, None
    return None, None


def _covering_element(target: UIElement, hit: dict | None, *,
                      leaf: bool = False,
                      screen: list[UIElement] | None = None,
                      tree: list[UIElement] | None = None) -> dict | None:
    """What a tap at the target's point would land on instead, or None.

    `hit` is the hit-test at that point. It is the target when its frame lies
    inside the target's (the element itself, or a child such as a cell's
    label), and inconclusive when it encloses the target (a container -- Maps'
    "Legal" link hit-tests as the map, and tapping it works). Anything else is
    on top: measured, a row scrolled under the navigation bar hit-tests as the
    bar's title, a row under iOS 26 Settings' floating search bar as the
    search field, a field under the edit menu as a menu item. No answer, or
    no frame, is inconclusive -- the backends return None for a miss and for
    a failed ask alike, and a check that could not run must not refuse a tap.

    A pass is not proof. Something on top that fits entirely inside a large
    target -- a floating button over the middle of a card -- reads as a child,
    unless `tree` says otherwise. `tree` is the read the target was found in,
    with depths (a simulator's): there a hit inside the target is the
    target's only if it sits in the target's own subtree, so Settings'
    floating search field inside the StandBy row covers it (#816). Without a
    tree, or where it cannot say, the frames decide as before.

    `leaf` is a hit-test that answers with the deepest element there: the
    phone's own (#664), which answered with a button's title text, not the
    button. So an overlay's title, small enough to sit inside the target's
    frame, read as the target's child. There the screen decides, when there is
    one: the hit belongs to the smallest element on it whose frame holds the
    hit's -- the overlay's title to the overlay (140x44) over the button it
    covers (160x44) -- and is the target's only if that is the target. Without
    a screen, the label decides: a child of the target says part of what the
    target says. That alone refused a button whose label is not its title
    ("Submit order" titled "Buy"), which the screen does not (CodeRabbit on
    #705).
    """
    if not hit or not target.frame:
        return None
    label = str(hit.get("AXLabel") or "")
    frame = hit.get("frame") or {}
    covering = {"type": hit.get("type"), "label": label,
                "identifier": hit.get("AXUniqueId"), "frame": frame or None}
    try:
        frame = {k: float(frame[k]) for k in ("x", "y", "width", "height")}
        tframe = {k: float(target.frame[k]) for k in ("x", "y", "width", "height")}
    except (KeyError, TypeError, ValueError):
        return None  # a frame that cannot be compared says nothing
    inside, around = _contains(tframe, frame), _contains(frame, tframe)
    if inside and around:
        # The target itself -- checked before the overlay labels, or tapping
        # a "dismiss popup" layer by name was refused as covered by itself.
        return None
    if _same_place(label, frame, target.label, tframe):
        # The target again, read a moment apart: the hit-test answered with
        # "Row 40" at y=167, x 20-394, where the tree had it a little apart,
        # so neither frame held the other and it was refused as covered by
        # itself (#709, iPhone 11). Unless the screen says the hit is some
        # other element's, smaller than the target: an overlay with the same
        # label, its title inside the target (CodeRabbit on #712). On a
        # simulator the tree says the same of an overlay inside the target
        # (CodeRabbit on #824).
        if not leaf and inside and tree and _hit_is_the_targets(target, frame, tree, hit) is False:
            return covering
        owner = _hit_owner(screen, frame) if leaf and screen else None
        if owner is None or _same_element(owner, target) or _encloses(owner, tframe):
            return None
        return covering
    if label.strip().lower() in _OVERLAY_LABELS:
        return covering
    if leaf and inside and not around:
        owner = _hit_owner(screen, frame) if screen else None
        if owner is not None:
            return None if _same_element(owner, target) else covering
        if label.strip() and label.strip().lower() not in (target.label or "").lower():
            return covering
        return None
    if inside and tree:
        placed = _hit_is_the_targets(target, frame, tree, hit)
        if placed is False:
            return covering
        return None
    if inside or around:
        return None
    return covering


#: Set by a read that had to say something about how it was made: today, that
#: the tree push crashed the app (#669). Per request, so one caller's note
#: never reaches another's response; the endpoints put it on the answer.
_READ_NOTE: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "quern_read_note", default=None)


#: Said on a children_of answered from the push (#780).
PUSHED_CHILDREN_NOTE = (
    "children_of on the accessibility push, which has no hierarchy: these are the "
    "elements inside the parent's frame.")


def children_by_frame(elements: list[UIElement], parent: str) -> list[UIElement]:
    """The elements inside `parent`'s frame, for a flat tree (#780).

    The parent is found by identifier first, then by label as a lookup finds
    it on the push; none found is no children, as through WDA. An element is
    inside when its whole frame is, so a neighbour that only overlaps is not.
    """
    found = ([e for e in elements if parent and e.identifier == parent]
             or find_element(elements, label=parent, merged_labels=True))
    if not found or found[0].frame is None:
        return []
    box = found[0].frame
    left, top = box["x"], box["y"]
    right, bottom = left + box["width"], top + box["height"]
    slack = 0.5
    inside = []
    for e in elements:
        if e is found[0] or e.frame is None:
            continue
        f = e.frame
        if (f["x"] >= left - slack and f["y"] >= top - slack
                and f["x"] + f["width"] <= right + slack
                and f["y"] + f["height"] <= bottom + slack):
            inside.append(e)
    return inside


def _joined(*notes: str | None) -> str:
    """Notes said together, none lost to the one after it."""
    return " ".join(n for n in notes if n)

#: Which reader made this request's latest element read. Per request, for the
#: reason `_last_read_backend` is not enough: that is shared per device, and a
#: concurrent read rewrites it while a lookup is still deciding what its
#: matches mean -- whether their labels are merged, whether WDA's own checks
#: apply to them (#664 phase 2b).
_READ_BY: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "quern_read_by", default=None)


#: Said on a not_exists wait the tree push satisfied (#664): absent as
#: VoiceOver sees the screen, which is not the same as absent from it.
PUSHED_ABSENT_NOTE = (
    "Not in the tree the device pushes (backend coredevice), where a row's texts "
    "are merged into one label: text inside a row, such as its detail, is not an "
    "element of its own there. Pass snapshot_depth to check through WDA.")

#: Said on a miss read from the tree push (#664), so "not there" is read as
#: what it is -- not there as VoiceOver sees the screen -- and the way to ask
#: WDA instead is named.
PUSHED_MISS_DETAIL = (
    ". Looked for in the tree the device pushes (backend coredevice), which "
    "holds what VoiceOver can reach, with a row's texts merged into one label; "
    "pass snapshot_depth to look through WDA instead")

#: Said on a wait that timed out while the last poll's web page search was
#: cut short (#817): a not_exists wait does not pass on such a poll, so its
#: timeout says why, rather than reading as an element it kept seeing.
WEB_CUT_SHORT_NOTE = (
    "The last poll's search for web pages on screen ran out of time before "
    "reading every page, retry included, so an element it did not find there "
    "was not shown to be absent. A not_exists wait does not pass on such a poll.")

#: Said on a lookup's miss -- tap_element, get_element_state, type_text --
#: after a web page search that was cut short, retry included (#817): the
#: element was not found, which is not the same as found absent.
WEB_CUT_SHORT_MISS_NOTE = (
    "The search for web pages on screen ran out of time before reading every "
    "page, retry included, so this element was not shown to be absent: look "
    "again, or read the page with get_web_content.")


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


_INDEXED = re.compile(r"(.*?)(\d+)")


def _index_direction(identifier: str | None, fingerprint: object) -> bool | None:
    """True when an indexed row lies below the numbered rows on screen, False
    above them, None when that cannot be told.

    `row_3` against `row_140`..`row_152` is above. It takes an identifier
    ending in a number and at least two on screen with the same prefix, and
    the target outside their range; inside it, or with nothing to compare, the
    sweep stays blind. `fingerprint` is the sweep's, keyed (type, id, label);
    a WDA read's is a frame, and says nothing.
    """
    if not identifier or not isinstance(fingerprint, dict):
        return None
    m = _INDEXED.fullmatch(identifier)
    if not m:
        return None
    prefix, wanted = m.group(1), int(m.group(2))
    seen = []
    for key in fingerprint:
        ident = key[1] if isinstance(key, tuple) and len(key) > 1 else ""
        n = _INDEXED.fullmatch(ident or "")
        if n and n.group(1) == prefix:
            seen.append(int(n.group(2)))
    if len(seen) < 2:
        return None
    if wanted > max(seen):
        return True
    if wanted < min(seen):
        return False
    return None


def _sweep_drag(backend) -> tuple[float, float] | None:
    """A backend's own sweep drag speed (pt/s) and end hold, when it names
    them (#678); None for the rest, which drag in 0.3 s. Only numbers count:
    a test double answers every attribute."""
    rate = getattr(backend, "sweep_drag_pt_s", None)
    hold = getattr(backend, "sweep_hold_s", None)
    if isinstance(rate, (int, float)) and isinstance(hold, (int, float)) and rate > 0:
        return float(rate), float(hold)
    return None


def _bare_and_wda_failed(bare: DeviceError, wda: DeviceError) -> DeviceError:
    """WDA's error, for a push that answered bare and a WDA read that could
    not stand in for it (#664), with the bare tree named first: WDA's message
    alone -- often that it is not set up -- says nothing about the cause.

    The same exception, so its status stays its own: not set up is a 400 and
    a lost session a 503, which a new plain DeviceError would make a 500
    (#681 review).
    """
    wda.args = (f"{bare}. WDA could not read the screen instead: {wda}",
                *wda.args[1:])
    return wda


def _note_merged_label(result: dict, label: str | None, element: UIElement,
                       pushed: bool) -> None:
    """Add `matched_via: "merged_label"` when `label` found a pushed row by its
    title alone (#664): "Wi-Fi" matching "Wi-Fi, ExampleNetwork". Beside a
    type equivalence, both are said."""
    if pushed and matched_by_title(element, label):
        via = result.get("matched_via")
        result["matched_via"] = f"merged_label; {via}" if via else "merged_label"


class DeviceControllerUI:
    """Mixin providing UI inspection and interaction methods.

    Expects the consuming class to provide:
    - self.idb: IdbBackend
    - self.wda_client: WdaBackend
    - self.coredevice_ax: CoreDeviceAxReader
    - self.coredevice_input: CoreDeviceInput
    - self.simctl: SimctlBackend
    - self._ui_cache: dict[str, tuple[list[UIElement], float]]
    - self._ui_cache_backend: dict[str, str]
    - self._ui_cache_fill: dict[str, dict]
    - self._ui_cache_web: dict[str, dict]
    - self._cache_ttl: float
    - self._cache_hits: int
    - self._cache_misses: int
    - self._device_type_cache: dict[str, DeviceType]
    - self._input_checked: dict[str, bool]
    - self._input_probe_cooldown: dict[str, float]
    - self._last_ui_change: dict[str, float]
    - self._screen_bounds: dict[str, tuple[float, float, float, float]]
    - self._single_panel: set[str]
    - self._lit_seen: dict[str, tuple[int, int]]
    - self.hinge: HingeControl
    - self.resolve_udid(udid) -> str
    - self._invalidate_ui_cache(udid) -> None
    - self._is_physical(udid) -> bool
    - self._is_android(udid) -> bool
    - self._ensure_android_screen_on(udid) -> None
    """

    # Bottom safe area inset for devices with home indicator (Face ID / Dynamic Island)
    _HOME_INDICATOR_INSET = 34  # points

    # Top safe inset (status bar / navigation bar). The iOS accessibility tree
    # includes elements that have scrolled *under* the top chrome — they carry
    # real, in-bounds frames but aren't visible or tappable. scroll_to_element
    # treats a target whose top edge is above this inset as not-yet-in-view.
    _TOP_SAFE_INSET = 50  # points

    # Where a sweep swipe may start. The chrome a drag must not begin on is a
    # fixed number of points on every device, while the endpoints below are
    # fractions of the screen, so a fraction that clears the chrome on a tall
    # phone lands on it on a short one.
    #
    # Measured: on an 874pt screen the fixture app's header band runs y=62..116,
    # and 0.13 * 874 = 114 is inside it. Every upward sweep swipe began on the
    # header, moved nothing, and the sweep reported the list unscrollable and
    # gave up after two swipes -- from the bottom of a 200-row list, with the
    # target 180 rows above. A status bar and a large-title navigation bar come
    # to about 140pt together, which clears it.
    _TOP_CHROME_CLEARANCE = 140  # points
    # The same at the other end: a tab bar (49) over a home indicator (34),
    # with a margin. This one is arithmetic rather than measured -- 0.88 * 667
    # on an SE-sized screen is 3pt inside a standard tab bar.
    _BOTTOM_CHROME_CLEARANCE = 100  # points

    # Maximum scroll-into-view attempts before giving up
    _MAX_SCROLL_ATTEMPTS = 3

    #: How long to wait before asking again about a device whose
    #: input-service state could not be read. Without it, an unreadable state
    #: costs a `simctl spawn` on every single input call.
    _INPUT_PROBE_COOLDOWN_S = 60.0

    def _ui_backend(self, udid: str):
        """Return the appropriate UI automation backend for a device.

        Android devices use U2Backend; iOS physical devices use WdaBackend;
        iOS simulators use SimBridgeBackend (preferred) or IdbBackend (fallback)
        -- unless WDA has been started on that simulator, in which case WDA
        serves it until it is stopped (#336). That is the opt-in for seeing what
        XCUITest sees; the default is unchanged.
        """
        if self._is_android(udid):
            return self.u2
        if self._is_physical(udid):
            return self.wda_client
        if self.wda_client.serves_simulator(udid):
            return self.wda_client
        if self._sim_bridge_ok:
            return self.sim_bridge
        return self.idb

    def _backend_switched(self, udid: str) -> None:
        """Forget everything the previous backend left for this device.

        The recorded backend, the cached tree and the web overlay all came from
        the backend that just stopped serving it. The overlay is the sharp one:
        it is merged into every read for up to a minute, and a web element it
        carries from the accessibility tree has a different frame from the same
        element in WDA's tree, so the two are not deduplicated and a tap by
        label comes back ambiguous (CodeRabbit on #362).
        """
        self._last_read_backend.pop(udid, None)
        self._invalidate_ui_cache(udid)

    def _served_by_wda(self, udid: str) -> bool:
        """Whether WDA serves this device's UI -- a phone, or a simulator in
        WDA mode. Ask this, not `_is_physical`, before a WDA-only call: since
        #336 the two are not the same question."""
        return self._ui_backend(udid) is self.wda_client

    def _coredevice_serves(self, udid: str) -> bool:
        """Whether this device is read and driven over CoreDevice (#664).

        The default, unless `device_ui_reader` in config.json says "wda", and
        only for a physical iPhone on iOS 27 and later, the only versions it
        has been measured on. A device whose version quern has not seen stays
        with WDA rather than being guessed at. A "wda" setting on a Mac where
        WDA cannot run is taken as no WDA, and each read says so (`_wda_overruled`).
        """
        if self._is_android(udid) or not self._is_physical(udid):
            return False
        if get_device_ui_reader() != "coredevice" and not self._wda_overruled():
            return False
        os_version = self.wda_client._device_os_versions.get(udid)
        match = re.search(r"\d+", os_version or "")
        return bool(match) and int(match.group()) >= COREDEVICE_MIN_IOS

    @staticmethod
    def _wda_overruled() -> str | None:
        """Why a "wda" setting is not followed: WDA cannot run here (#664)."""
        from server.tooling.wda_availability import known_reason

        return known_reason() if get_device_ui_reader() == "wda" else None

    def _device_tree_reader(self, udid: str):
        """The CoreDevice tree reader when it should serve this device's
        whole-screen reads, else None (#664).

        None too on a device where a push read has crashed an app (#669):
        that device is read through WDA until the server restarts. Taps and
        swipes are unaffected -- the dump is what crashes, not a tap -- but
        typing into a named field follows the reads (`type_text`).
        """
        if not self._coredevice_serves(udid):
            return None
        # Not on a device where a push read has crashed an app (#669). The read
        # cannot be made safe once started, and keying on the app last seen is
        # not enough: the read after a crash sees SpringBoard, so relaunching
        # the app would put the next read straight back on the push and crash
        # it again (CodeRabbit on #668). Telling the app in front first would
        # cost a WDA call per read; until the server restarts, WDA reads it.
        if self._crash_latched(udid):
            return None
        return self.coredevice_ax

    def _crash_latched(self, udid: str) -> set[str]:
        """The apps a push read crashed on this device (#669), when that sends
        its reads to WDA: not when there is no WDA to send them to, where they
        stay on the push and each crash is said as it happens (#664).

        From the server-wide answer, which the server asks at startup and
        `setup_wda` drops, so a WDA built since is followed (CodeRabbit on #707).
        """
        from server.tooling.wda_availability import known_reason

        if known_reason():
            return set()
        if udid in self.wda_client._stopped_on_request:
            # WDA stopped on purpose is no WDA to send them to: on the push,
            # or every read went to a WDA that refused it (review).
            return set()
        if self.wda_client.in_no_wda_mode(udid):
            # Nor is no-WDA mode (#780): every later read would be refused,
            # even once the push had recovered (CodeRabbit on #782).
            return set()
        return self._push_crashed_apps.get(udid, set())

    def _record_push_crash(self, udid: str, app: str) -> None:
        """A push read crashed `app` on this device (#669)."""
        self._push_crashed_apps.setdefault(udid, set()).add(app)
        self._push_crash_log.setdefault(udid, []).append(app)

    def _push_crashes(self, udid: str) -> int:
        """How many push reads have crashed an app on this device: taken
        before an action's own read, and compared after it."""
        return len(self._push_crash_log.get(udid, ()))

    async def _no_wda_fallback(self, udid: str) -> str | None:
        """Why a physical device has no WDA to fall back on, or None when it
        has one, asked afresh (the answer is cached for a minute)."""
        if self._device_type(udid) != DeviceType.DEVICE:
            return None
        # Stopped on purpose, or its runner just found not answering: a read
        # the push could not make fell back and started it again (#769).
        if refusal := self.wda_client.auto_start_refusal(udid, mode=False):
            return str(refusal)
        from server.tooling.wda_availability import wda_unavailable_reason

        if unavailable := await wda_unavailable_reason():
            return unavailable
        # No-WDA mode (#780) last: on a Mac with no WDA, that is the answer.
        return self.wda_client.no_auto_start_reason(udid)

    async def _push_after_a_crash(self, reader, udid: str, crash: DeviceError, no_wda: str,
                                  source_timeout: float | None, probe: bool):
        """The push's read of what a crash left, where there is no WDA to read
        it instead (#664). Recorded as a crash all the same, so an action
        whose own read it was still refuses (#698)."""
        self._record_push_crash(udid, getattr(crash, "app", ""))
        try:
            raw = await reader.describe_all(udid, snapshot_depth=None,
                                            source_timeout=source_timeout, probe=probe)
        except DeviceError as again:
            raise DeviceError(
                f"{crash}. There is no WebDriverAgent to read it through instead "
                f"({no_wda}), and the push could not read what the crash left "
                f"either: {again}", tool=self.coredevice_ax.TOOL_NAME) from again
        _READ_NOTE.set(
            f"{crash}. There is no WebDriverAgent to read it through instead "
            f"({no_wda}), so this is the push's read of what the crash left; this "
            "device stays on the push, and a read of that screen may crash the app "
            "again.")
        return raw

    def _input_backend(self, udid: str):
        """Who delivers a tap, swipe or button press to this device.

        CoreDevice HID when it serves the device (#664, phase 2a), which falls
        back to WDA for anything it cannot send; otherwise `_ui_backend`, as
        for every other action. Finding the target is a separate question:
        `get_ui_elements(lookup=True)` (#664, phase 2b).

        Typing goes over a HID keyboard too, but by its own path,
        `_type_over_coredevice`: the phone decodes keys with its own keyboard
        and input method, so a named field is read back and corrected -- and
        after a push read crashed an app, when there is no push to read it back
        from, typing into a named field goes through WDA (#669).
        """
        return self.coredevice_input if self._coredevice_serves(udid) else self._ui_backend(udid)

    def read_note(self) -> str | None:
        """What this request's read had to report about itself, if anything."""
        return _READ_NOTE.get()

    def read_by(self) -> str | None:
        """Which reader made this request's last read, if one was made."""
        return _READ_BY.get()

    def fill_report(self) -> dict | None:
        """What filling childless containers did on this request's last read
        (#817), where sim-bridge filled them; None where none was filled."""
        return FILL_REPORT.get()

    def web_report(self) -> dict | None:
        """What adding web pages did on this request's last read (#817),
        where sim-bridge was asked whether to; None otherwise."""
        return WEB_REPORT.get()

    #: Backend name per device, written by `get_ui_elements` when it selects
    #: one. Read by the error paths that follow a read, so the label names the
    #: backend that did the work rather than whatever is selected a moment
    #: later. See #186.
    _last_read_backend: dict[str, str]

    def backend_that_served(self, udid: str | None) -> str:
        """Which backend did this device's last UI read, for the caller.

        The same precedence the error paths use: what actually did the work
        if a read has happened, else what would be selected now.

        Public because the *answer* is useful to an agent, not just to an
        error message. A simulator is driven by sim-bridge or, where that is
        unavailable, by idb -- and they behave differently in ways the tool
        descriptions state: sim-bridge can hold a swipe at the end so a list
        stops where the finger does, idb cannot and flings, stepping about a
        quarter of the screen against sim-bridge's seven-tenths. Until now
        that difference was only ever reported on failure (#186 put the name
        on errors), so an agent whose sweep overshot could not tell "this is
        sim-bridge and my expectation was wrong" from "this silently fell
        back to idb". Both look like a scroll that went too far.

        Nobody needs to *choose* the backend -- that is quern's job, and it
        is done from a probe at start-up and re-probed every 300s (#179).
        This exists so that when something behaves unexpectedly, the first
        question an investigator asks has an answer in the response.
        """
        if udid is not None:
            served = self._last_read_backend.get(udid)
            if served:
                return served
        return self._backend_name(udid)

    def _backend_name(self, udid: str) -> str:
        """What the backend driving this device calls itself.

        Read off `_ui_backend`'s own answer rather than re-deciding, because
        a second copy of that if-chain is a copy that drifts. It already had:
        ten sites in this file hardcoded `tool="idb"` while the dispatcher
        routed to four different backends, and three more chose between `wda`
        and `idb` with sim-bridge missing from the choice entirely.

        That was not cosmetic. On Xcode 27 idb is genuinely broken, so an
        `[idb]` label on an error sim-bridge produced sent the reader to
        debug a tool that was never involved (#186).
        """
        # Falls back to the active device when given None, because that is
        # what resolution would have picked. Without it, `_is_physical(None)`
        # defaults to simulator, so an error from a *physical* iPhone driven by
        # WDA was labelled `sim-bridge` whenever the caller omitted the udid --
        # which MCP callers routinely do, making the wrong label the default
        # path. Measured: same device, same failure, `[sim-bridge]` with
        # udid=None and `[wda]` with it spelled out.
        #
        # Deliberately not `await resolve_udid(...)`: this runs on error paths,
        # and resolution can boot a device. A label is not worth that.
        return getattr(
            self._ui_backend(udid or self._active_udid), "TOOL_NAME", "unknown",
        )

    def _is_obscured_by_home_indicator(
        self,
        element: UIElement,
        screen_height: float,
    ) -> bool:
        """Check if an element's tap point falls in the home indicator zone."""
        if element.frame is None:
            return False
        _, cy = get_tap_point(element)
        safe_bottom = screen_height - self._HOME_INDICATOR_INSET
        return cy > safe_bottom

    #: A tap this soon after the screen last changed waits for it to stop
    #: moving. Measured on iOS 26.5: Settings' push transition swallowed a tap
    #: sent ~0.8s after the tap that started it -- three times in three --
    #: while the tree, and a hit-test, already reported the row at its final
    #: frame. Waiting for the screen to settle first, the same tap landed three
    #: times in three.
    _RECENT_CHANGE_S = 1.5
    _SETTLE_TIMEOUT_S = 2.5

    def _checks_landing(self, udid: str) -> bool:
        """Where tap_element confirms what a tap will land on: an iOS simulator
        read through the accessibility tree, where hit-testing was measured."""
        return (self._device_type(udid) == DeviceType.SIMULATOR
                and not self._served_by_wda(udid))

    async def _note_fold(self, udid: str) -> None:
        """Count a fold as a screen change, whoever made it (#537).

        A fold in Device Hub is no quern action, so nothing marked it: the
        panel swap and rotation that follow took a tap sent in them, which
        reached the screen that was there before. The lit panel or its
        orientation differing from the last look is the fold. Asked only of a
        simulator not known to have one panel, so a phone pays one question,
        once. The first look records and counts nothing.
        """
        if not self._sim_bridge_ok or udid in self._single_panel:
            return
        try:
            lit, count = await self.sim_bridge.panels(udid)
        except Exception:  # noqa: BLE001 -- a check that could not run does not stop the tap
            logger.debug("Could not read the panels of %s", udid[:8], exc_info=True)
            return
        if count == 1:
            self._single_panel.add(udid)
            return
        if not lit or not isinstance(lit.get("screen_id"), int):
            return
        seen = (lit["screen_id"], int(lit.get("orientation") or 0))
        before = self._lit_seen.get(udid)
        self._lit_seen[udid] = seen
        if before is not None and before != seen:
            self._last_ui_change[udid] = time.monotonic()

    async def _settle_if_just_changed(self, udid: str) -> int | None:
        """Wait for the screen to settle if an action changed it moments ago.
        Returns the milliseconds waited, or None when no wait was needed."""
        await self._note_fold(udid)
        since = time.monotonic() - self._last_ui_change.get(udid, float("-inf"))
        if since >= self._RECENT_CHANGE_S:
            return None
        started = time.monotonic()
        try:
            await self.wait_for_settle(udid=udid, timeout=self._SETTLE_TIMEOUT_S)
        except DeviceError:
            # A wait that could not run does not stop the tap; it is no worse
            # than tapping without one, which is what happened before.
            logger.debug("settle before tap failed", exc_info=True)
        return round((time.monotonic() - started) * 1000)

    #: How long a fold may take to light the panel it should: the sweep is
    #: 0.8s and SpringBoard's swap and rotation about a second more.
    _HINGE_SETTLE_S = 3.0
    #: How long a changed panel must read the same before it is the answer.
    _HINGE_HOLD_S = 1.0
    _ORIENTATIONS = ("portrait", "pud", "landscape-left", "landscape-right")

    async def _foldable(self, udid: str) -> dict:
        """The lit panel of a foldable simulator, or a 400 saying why not."""
        if self._is_android(udid) or self._is_physical(udid):
            raise InvalidDeviceRequestError(
                "Only a foldable simulator (iPhone Duo, Xcode 27.1+) has a hinge to move.",
                tool="hinge-control")
        if not self._sim_bridge_ok:
            raise DeviceOperationUnsupportedError(
                "Moving the hinge needs sim-bridge to see which panel is lit, and it is "
                "not available.", tool="hinge-control")
        lit, count = await self.sim_bridge.panels(udid)
        if count == 1:
            self._single_panel.add(udid)
            raise InvalidDeviceRequestError(
                f"{udid[:8]} has one screen: only a foldable simulator (iPhone Duo, "
                "Xcode 27.1+) has a hinge to move.", tool="hinge-control")
        if count < 2 or not lit:
            # Not "not foldable": a Duo still booting reports no screens too.
            raise InvalidDeviceRequestError(
                f"{udid[:8]} reports {count} screen(s) and none lit, so whether it folds cannot "
                "be told. Is it booted, with its screen on? Only a foldable simulator (iPhone "
                "Duo, Xcode 27.1+) has a hinge to move.", tool="hinge-control")
        return lit

    #: The screen's orientation as sim-bridge reads it back, by the name
    #: devicectl gives the orientation that produces it (#243). Apple's names,
    #: measured: `landscapeLeft` reads back 4 and `landscapeRight` 3.
    _DEVICE_ORIENTATIONS = {"portrait": 1, "pud": 2, "landscape-left": 4, "landscape-right": 3}
    #: Lying flat: the interface stays as it was, so there is nothing to wait for.
    _FLAT_ORIENTATIONS = ("face-up", "face-down")
    #: How long a turn may take to show: the rotation animation is ~0.4s.
    _ORIENTATION_SETTLE_S = 3.0
    #: The least a single read-back is given, however little of the settle
    #: time is left. A read the bridge has been sent answers in milliseconds;
    #: one cancelled after it was sent makes the bridge restart, for every
    #: simulator, since it cannot tell a late answer from the next one's.
    #: So the bound cuts a read stuck behind another command, and no other.
    _ORIENTATION_READ_FLOOR_S = 2.0

    async def set_orientation(self, orientation: str, udid: str | None = None) -> dict:
        """Turn a simulator and report what the interface did (#243).

        With devicectl's `device orientation set` where it has it (Xcode 27.2),
        else with the event Simulator.app's Rotate sends; the answer says which.
        The device turns; the app in front decides whether its interface
        follows -- a portrait-only app, or the iPhone home screen, stays put.
        So the interface orientation is read back from the screen rather than
        assumed, and one that did not follow is said, not raised: the device
        did turn. A foldable (iPhone Duo) is set_hinge with that orientation.
        """
        value = self._DEVICE_ORIENTATIONS.get(orientation)
        flat = orientation in self._FLAT_ORIENTATIONS
        if value is None and not flat:
            names = [*self._DEVICE_ORIENTATIONS, *self._FLAT_ORIENTATIONS]
            raise InvalidDeviceRequestError(
                f"orientation must be one of {', '.join(names)}, not {orientation!r}",
                tool="set_orientation")
        resolved = await self.resolve_udid(udid)
        if self._is_android(resolved) or self._is_physical(resolved):
            raise InvalidDeviceRequestError(
                "Turning the device is for iOS simulators: a physical iPhone has no way "
                "to be turned remotely, and Android is not supported yet.", tool="set_orientation")
        self._require_simulator(resolved, "Set orientation")
        if not self._sim_bridge_ok:
            raise DeviceOperationUnsupportedError(
                "Turning a simulator needs sim-bridge, to read the turn back and to keep taps "
                "on target, and it is not available.", tool="set_orientation")

        before, panels = await self.sim_bridge.orientation(resolved)
        if panels > 1:
            if flat:
                raise InvalidDeviceRequestError(
                    f"{orientation} is not one of a foldable simulator's orientations: "
                    "portrait, pud, landscape-left or landscape-right.", tool="set_orientation")
            # A foldable turns through its picker, and set_hinge already reports
            # that as it should: the lit panel, settled. Not compared with the
            # request -- unfolded, `portrait` is the inner panel's landscape --
            # so a comparison here would call every unfolded turn a refusal.
            return await self.set_hinge(resolved, orientation=orientation)
        if await self.devicectl.can_set_orientation():
            await self.devicectl.set_orientation(resolved, orientation)
            turned_with = "devicectl"
        elif flat:
            raise DeviceOperationUnsupportedError(
                f"{orientation} needs devicectl's `device orientation set` (Xcode 27.2+), "
                "which this Xcode's devicectl does not have.", tool="set_orientation")
        else:
            await self.sim_bridge.orientation(resolved, set_to=value)
            turned_with = "sim-bridge"
        # The device has turned: nothing below may turn that into an error,
        # or a caller retries. A read that fails is reported.
        self._invalidate_ui_cache(resolved)
        read = await self._await_orientation(resolved, before if flat else value)
        self._invalidate_ui_cache(resolved)  # again, so the next tap settles

        names = {v: k for k, v in self._DEVICE_ORIENTATIONS.items()}
        result: dict = {"udid": resolved, "status": "ok", "orientation": orientation,
                        "turned_with": turned_with,
                        "interface_orientation": names.get(read) if read else None,
                        "interface_orientation_before": names.get(before) if before else None}
        if read is None:
            result["note"] = ("The device was turned, but the screen's orientation could not "
                              "be read back.")
        elif flat:
            result["note"] = (f"Lying {orientation.removeprefix('face-')}, the device keeps the "
                              "interface as it was.")
        elif read != value:
            result["note"] = (
                f"The device turned to {orientation}, but the interface stayed "
                f"{names.get(read, read)}: the app in front does not support {orientation} "
                "(the iPhone home screen, and many apps, are portrait only). Taps and reads "
                "follow the interface as it is.")
        return result

    #: How long StandBy may take to become available after a lock, or to show.
    _STANDBY_SETTLE_S = 3.0
    #: The least one StandBy read is given, however little settle time is left:
    #: a read took ~0.13s (measured), and a cancelled one leaves nothing behind.
    _STANDBY_READ_FLOOR_S = 1.0

    async def _standby_target(self, udid: str | None, tool: str) -> str:
        """The iOS simulator to ask about StandBy, or a 400 saying why not."""
        resolved = await self.resolve_udid(udid)
        if self._is_android(resolved) or self._is_physical(resolved):
            raise InvalidDeviceRequestError(
                "StandBy is for iOS simulators here: Android has no StandBy, and a physical "
                "iPhone is not supported yet.", tool=tool)
        self._require_simulator(resolved, "StandBy")
        if not await self.devicectl.can_standby():
            raise DeviceOperationUnsupportedError(
                "StandBy needs devicectl's `device settings standby` (Xcode 27.2+), which this "
                "Xcode's devicectl does not have.", tool=tool)
        return resolved

    async def get_standby(self, udid: str | None = None) -> dict:
        """StandBy's state on a simulator (#680): showing, hidden or unavailable."""
        resolved = await self._standby_target(udid, "get_standby")
        return {"udid": resolved, "standby": await self.devicectl.standby_state(resolved)}

    async def set_standby(self, show: bool, udid: str | None = None) -> dict:
        """Show or hide StandBy on a simulator, arranging what it needs (#680).

        StandBy presents only on the lock screen -- devicectl says so in as
        many words, and an unlocked simulator reads `unavailable` -- so a show
        on one that is unlocked locks it first, with quern's own LOCK, and says
        it did: the app in front goes to the background. Orientation is not
        needed: shown from a portrait lock screen, StandBy turned to landscape
        itself (measured, iPhone 18 Pro, iOS 27.2). The answer is the state the
        device reports, not the one asked for.

        Once quern has locked the simulator or shown StandBy, nothing after may
        hide that: a read that fails is reported, and a refusal says what was
        already done, as set_orientation does after a turn (review).
        """
        resolved = await self._standby_target(udid, "set_standby")
        before = await self.devicectl.standby_state(resolved)
        arranged: list[str] = []
        state: str | None = before
        if show and before != "showing":
            if before == "unavailable":
                await self.press_button("LOCK", udid=resolved)
                arranged.append("locked")
                self._invalidate_ui_cache(resolved)  # the app in front has gone
                state = await self._await_standby(resolved, lambda s: s != "unavailable")
                if state == "unavailable":
                    raise DeviceError(
                        "quern pressed LOCK to show StandBy, so the simulator is locked, but "
                        "StandBy is still unavailable: it presents only on the lock screen, "
                        f"and the simulator did not reach it within {self._STANDBY_SETTLE_S:.0f}s.",
                        tool="set_standby")
            try:
                await self.devicectl.set_standby(resolved, show=True)
            except DeviceError as e:
                if not arranged:
                    raise
                raise DeviceError(
                    f"quern pressed LOCK to show StandBy, so the simulator is locked, but "
                    f"devicectl did not show it: {e}", tool="set_standby") from e
            state = await self._await_standby(resolved, lambda s: s == "showing")
        elif not show and before == "showing":
            await self.devicectl.set_standby(resolved, show=False)
            state = await self._await_standby(resolved, lambda s: s != "showing")
        self._invalidate_ui_cache(resolved)

        result: dict = {"udid": resolved, "status": "ok", "standby": state,
                        "standby_before": before, "arranged": arranged}
        notes = []
        if "locked" in arranged:
            notes.append("The simulator was locked to show StandBy, so the app in front went "
                         "to the background.")
        if state is None:
            notes.append("StandBy's state could not be read back after the request.")
        elif (state != "showing") if show else (state == "showing"):
            notes.append(f"StandBy reports {state} after the request to "
                         f"{'show' if show else 'hide'} it.")
        if notes:
            result["note"] = " ".join(notes)
        return result

    async def _await_standby(self, udid: str, done) -> str | None:
        """StandBy's state once `done(state)` holds, else the last reading after
        _STANDBY_SETTLE_S. None when the last read failed: an earlier reading
        may be from before the change, and reporting it would call a change
        that happened one that did not. Each read is bounded by what is left
        of the settle time, never less than _STANDBY_READ_FLOOR_S."""
        deadline = time.monotonic() + self._STANDBY_SETTLE_S
        while True:
            budget = max(deadline - time.monotonic(), self._STANDBY_READ_FLOOR_S)
            try:
                state = await asyncio.wait_for(self.devicectl.standby_state(udid), budget)
            except (DeviceError, TimeoutError):
                logger.debug("Could not read StandBy on %s", udid[:8], exc_info=True)
                state = None
            if (state is not None and done(state)) or time.monotonic() >= deadline:
                return state
            await asyncio.sleep(0.25)

    async def _await_orientation(self, udid: str, want: int) -> int | None:
        """The screen's orientation once a turn has played out: `want` as soon
        as it reads that, else the last reading after _ORIENTATION_SETTLE_S --
        which is the answer when the app in front does not turn. None when the
        last read failed: a reading from before the failure may be from before
        the turn, and would report an app that did turn as one that did not
        (review)."""
        read: int | None = None
        deadline = time.monotonic() + self._ORIENTATION_SETTLE_S
        while True:
            budget = max(deadline - time.monotonic(), self._ORIENTATION_READ_FLOOR_S)
            try:
                read, _ = await asyncio.wait_for(self.sim_bridge.orientation(udid), budget)
            except (DeviceError, TimeoutError):
                # Bounded (review): the bridge's lock can hold a read for 20s
                # and its answer for 30s more, far past the settle time.
                logger.debug("Could not read the orientation of %s", udid[:8], exc_info=True)
                read = None
            if read == want or time.monotonic() >= deadline:
                return read
            await asyncio.sleep(0.25)

    async def interface_orientation(self, udid: str) -> tuple[str | None, str | None]:
        """The interface orientation the screen shows now, for the text UI
        tree's header (#636): its name, or None and why it is not known.

        Read from sim-bridge, the one source quern has: a simulator's screen
        as it is turned, the same read `set_orientation` reports. A foldable's
        is its lit panel's. Nothing else is read -- not a physical iPhone, not
        Android, not a simulator without sim-bridge -- so those answer None
        with the reason, never a guess. The device's own physical orientation
        is not known anywhere: the interface is what taps and frames follow.
        A read that fails is reported as unknown, never as portrait.
        """
        try:
            await self._ensure_device_type_cached(udid)
        except (DeviceError, OSError):
            logger.debug("Could not list devices for %s", udid[:8], exc_info=True)
        kind = self._device_type(udid)
        if kind is None:
            return None, "the device type is not known"
        if kind != DeviceType.SIMULATOR:
            return None, "read only on an iOS simulator"
        if not self._sim_bridge_ok:
            return None, "needs sim-bridge, which is not available"
        try:
            read, panels = await asyncio.wait_for(
                self.sim_bridge.orientation(udid), self._ORIENTATION_READ_FLOOR_S)
            if panels > 1:
                lit, _ = await asyncio.wait_for(
                    self.sim_bridge.panels(udid), self._ORIENTATION_READ_FLOOR_S)
                read = (lit or {}).get("orientation")
        except (DeviceError, TimeoutError, OSError):
            logger.debug("Could not read the orientation of %s", udid[:8], exc_info=True)
            return None, "could not be read"
        name = self._interface_orientation_names.get(read) if isinstance(read, int) else None
        if name is None:
            return None, "could not be read"
        return name, None

    #: UIDeviceOrientation numbers, as sim-bridge reads the interface, to names.
    _interface_orientation_names = {v: k for k, v in _DEVICE_ORIENTATIONS.items()}

    async def get_hinge(self, udid: str | None = None) -> dict:
        """The hinge's angle and the panel that is lit (#537)."""
        resolved = await self.resolve_udid(udid)
        lit = await self._foldable(resolved)
        angle = await self.hinge.read_angle(resolved)
        return {"udid": resolved, "angle": angle, "lit_panel": lit,
                **({} if angle is not None else {"note": (
                    "The hinge gave no reading: the guest goes quiet after SpringBoard "
                    "restarts, until the hinge next moves.")})}

    async def set_hinge(self, udid: str | None = None, *, pose: str | None = None,
                        angle: float | None = None, duration: float | None = None,
                        orientation: str | None = None) -> dict:
        """Fold, unfold or turn a foldable simulator, and report what lit (#537).

        `pose` is Device Hub's: closed (0 degrees), open (130) or flat (180);
        `angle` any value from 0 to 180. Either is swept over `duration`
        seconds (Device Hub's 0.8 by default; 0 sets it at once) from the angle
        the hinge reads now. `orientation` is the physical orientation, as
        Device Hub's picker names it, applied after any move.

        Which panel SpringBoard lights depends on how the hinge got there, not
        only its angle -- stepped closed, the inner panel stayed lit down to
        20 degrees -- so the outcome is read back rather than assumed: a pose's
        panel is waited for, and a pose whose panel did not light says so.
        """
        if pose is not None and angle is not None:
            raise InvalidDeviceRequestError("Give pose or angle, not both.", tool="hinge-control")
        if pose is None and angle is None and orientation is None:
            raise InvalidDeviceRequestError("Give one of pose or angle, or an orientation.",
                                            tool="hinge-control")
        if pose is not None and pose not in POSES:
            raise InvalidDeviceRequestError(
                f"pose must be one of {', '.join(POSES)}, not {pose!r}", tool="hinge-control")
        if angle is not None and not 0 <= angle <= 180:
            raise InvalidDeviceRequestError(f"angle must be 0 to 180 degrees, not {angle}",
                                            tool="hinge-control")
        if duration is not None and not 0 <= duration <= 5:
            raise InvalidDeviceRequestError(f"duration must be 0 to 5 seconds, not {duration}",
                                            tool="hinge-control")
        if orientation is not None and orientation not in self._ORIENTATIONS:
            raise InvalidDeviceRequestError(
                f"orientation must be one of {', '.join(self._ORIENTATIONS)}, not {orientation!r}",
                tool="hinge-control")

        resolved = await self.resolve_udid(udid)
        before = await self._foldable(resolved)
        target = POSES[pose] if pose is not None else angle
        notes: list[str] = []
        if target is not None:
            # From where it is: a sweep from anywhere else would jump there
            # first. No reading (a guest quiet since SpringBoard restarted)
            # sets it at once instead.
            moved_from = await self.hinge.read_angle(resolved)
            ms = DEFAULT_SWEEP_MS if duration is None else int(duration * 1000)
            if moved_from is None and ms > 0:
                notes.append("The hinge gave no reading to sweep from, so it was set at once.")
            await self.hinge.move(resolved, moved_from if moved_from is not None else target,
                                  target, ms if moved_from is not None else 0)
        if orientation is not None:
            await self.hinge.orient(resolved, orientation)
        self._invalidate_ui_cache(resolved)  # a fold is a screen change

        # The hinge has moved: nothing below may turn that into an error, or a
        # caller retries and folds again. A read that fails is reported.
        expect = {"closed": "primary"}.get(pose or "", "primary-1" if pose else None)
        lit, settled = await self._await_panel(resolved, before, expect)
        if lit is None:
            notes.append("Could not read the lit panel after the move.")
            lit = before
        else:
            self._lit_seen[resolved] = (lit["screen_id"], int(lit.get("orientation") or 0))
        try:
            read_back = await self.hinge.read_angle(resolved)
        except DeviceError as e:
            read_back = None
            notes.append(f"Could not read the angle back: {e}")
        # Marked again on the way out, not only before the wait: an immediate
        # tap must still find the swap and rotation recent enough to settle.
        self._invalidate_ui_cache(resolved)
        result = {"udid": resolved, "status": "ok", "angle": read_back, "lit_panel": lit,
                  "lit_panel_before": before}
        if pose is not None:
            result["pose"] = pose
        if angle is not None:
            result["requested_angle"] = angle
        if orientation is not None:
            result["orientation"] = orientation
        if expect is not None and lit.get("device_name") != expect:
            result["warning"] = (
                f"The hinge moved, but the {'cover' if expect == 'primary' else 'inner panel'} "
                f"did not light within {self._HINGE_SETTLE_S:.0f}s: SpringBoard decides which "
                "panel to light from how the hinge moved, not only where it is. Read the panel "
                "again, or move the hinge through a pose.")
        elif expect is None and not settled:
            notes.append(
                f"Neither the lit panel nor its orientation changed within "
                f"{self._HINGE_SETTLE_S:.0f}s, so lit_panel is the panel from before; that is "
                "the answer if this move does not swap panels.")
        if notes:
            result["note"] = " ".join(notes)
        return result

    async def _await_panel(self, udid: str, before: dict,
                           expect: str | None) -> tuple[dict | None, bool]:
        """The lit panel once a move has played out, and whether it settled.

        With a panel to expect, until that one lights. Without -- an angle, or
        only an orientation -- until the panel or its orientation differs from
        `before` and holds for _HINGE_HOLD_S: SpringBoard's swap and rotation
        come after the helper exits, and not together. Measured on a Duo going
        from 180 to 10 degrees: the inner panel turned at 0.1s and the cover lit
        at 0.55s, so a reading that held for one poll was the wrong answer.
        Gives up after _HINGE_SETTLE_S with what it last read; (None, False)
        when no read worked.
        """
        def key(p: dict) -> tuple:
            return (p.get("screen_id"), int(p.get("orientation") or 0))

        lit: dict | None = None
        since = time.monotonic()
        deadline = since + self._HINGE_SETTLE_S
        while True:
            try:
                read, _ = await self.sim_bridge.panels(udid)
            except Exception:  # noqa: BLE001 -- reported by the caller as no reading
                logger.debug("Could not read the panels of %s", udid[:8], exc_info=True)
                read = None
            now = time.monotonic()
            if read:
                if lit is None or key(read) != key(lit):
                    since = now
                lit = read
                if expect is not None:
                    if read.get("device_name") == expect:
                        return lit, True
                elif key(read) != key(before) and now - since >= self._HINGE_HOLD_S:
                    return lit, True
            if now >= deadline:
                return lit, False
            await asyncio.sleep(0.25)

    async def _frame_for_check(self, udid: str) -> tuple | None:
        """A frame of the screen for a before-and-after check, or None."""
        from server.device import frames

        try:
            return await frames.capture_for_check(self, udid)
        except Exception:  # noqa: BLE001 -- no frame is "could not tell"
            logger.debug("frame before a shared-point tap failed", exc_info=True)
            return None

    async def _note_shared_point(self, udid: str, result: dict, target: UIElement,
                                 x: float, y: float, shared: list[UIElement],
                                 before: tuple | None) -> None:
        """Say which controls shared the tap point, and whether the tap
        changed the screen: the one sign of which of them took it."""
        from server.device import frames

        verdict: dict = {"screen_changed": None, "screen_change": {
            "waited_s": 0.0, "reason": "no frame of the screen could be taken before the tap"}}
        if before is not None and before[0] is not None:
            await asyncio.sleep(frames.VERIFY_WAIT_S)
            try:
                after = await frames.capture_for_check(self, udid, source=before[2])
                verdict = frames.changed_verdict(before, after)
            except Exception:  # noqa: BLE001 -- the tap is delivered; the check is advice
                logger.debug("shared-point check after the tap failed", exc_info=True)
                verdict = {"screen_changed": None, "screen_change": {
                    "waited_s": frames.VERIFY_WAIT_S,
                    "reason": "the frames could not be compared"}}
        result.update(verdict)
        result["shares_point_with"] = [
            {"type": o.type, "label": o.label or "", "identifier": o.identifier,
             "frame": o.frame} for o in shared]
        name = target.label or target.identifier or target.type
        others = ", ".join(f"{o.type} '{o.label}'".replace(" ''", "") for o in shared[:3])
        said = (f"'{name}' shares ({x:.0f}, {y:.0f}) with {others}: one is drawn over "
                "the other -- a search, sheet or menu over the screen -- and the tree "
                "does not say which.")
        changed = verdict.get("screen_changed")
        if changed is False:
            # Not "tap again": a tap can take effect with nothing on screen to
            # show it, and a repeat is not always harmless (CodeRabbit on #793).
            said += (" The screen did not change: what is on top may have taken the "
                     "tap, or it did something the screen does not show. Read the "
                     "screen before tapping again, and dismiss what is on top if it "
                     "is still there.")
        elif changed is True:
            said += " The screen changed: read it to see which one took the tap."
        else:
            said += (" Whether the screen changed could not be told: read it before "
                     "relying on this tap.")
        result["warning"] = " ".join(w for w in (result.get("warning"), said) if w)

    async def _safari_viewport(self, udid: str) -> tuple[float, float] | None:
        """Safari's page viewport on screen, asked of the page through the Web
        Inspector, or None when it cannot be had -- no inspector, no single
        page on screen, a zoomed page, a root that is not the document, a
        screen that cannot be read.

        The root is placed by a read taken after the page answered, never a
        cached one: the viewport is the root's y plus the live scroll, and a
        root read before the page last scrolled is off by however far it
        scrolled (CodeRabbit on #856).
        """
        from server.device.web.scripts import run_script

        try:
            # Not behind another web call: a tap, an occlusion read or a
            # `visible` wait would otherwise wait out an evaluate_web_js of up
            # to a minute before its own check began (CodeRabbit on #856).
            answer = await self._on_simulator_page(
                udid, _SAFARI_BUNDLE, None, _VIEWPORT_TIMEOUT_S,
                lambda page: run_script(page.send, _VIEWPORT_SCRIPT),
                wait=_VIEWPORT_LOCK_WAIT_S)
        except Exception:
            logger.debug("could not ask Safari's page for its viewport", exc_info=True)
            return None
        elements = await self._current_tree(udid)
        if elements is None:
            return None
        return _page_viewport(elements, answer)

    async def _safari_landing(self, udid: str, target: UIElement, x: float, y: float,
                              elements: list[UIElement] | None) -> dict | None:
        """The obstruction for a Safari page element whose tap point is
        outside the page's viewport, which Safari's chrome takes; None when it
        is inside, or the question does not arise.

        When the page could not say, the tap goes ahead as it always did, and
        `_LANDING_UNCHECKED` carries a warning to the answer: an ok that no
        check stood behind must not read like one that did. So does a screen
        that could not be read (`elements` None): whether the page is Safari's,
        and where its bars are, is then unknown, not known to be clear.
        """
        if elements is None:
            _LANDING_UNCHECKED.set(
                "This element is on a web page, and the screen could not be read "
                "to tell whether Safari's toolbar or status bar covers it, so the tap may "
                "not have reached it. Check what it should have done -- a request "
                "sent, a value changed -- not only the screen, since a tap can act "
                "without changing what is shown. Tap again, after scroll_to_element, "
                "only if it did not act.")
            return None
        side = _safari_side(target, y, elements)
        if side is None:
            return None
        viewport = await self._safari_viewport(udid)
        if viewport is None:
            _LANDING_UNCHECKED.set(
                "This element is on a Safari page, close enough to Safari's "
                f"{_BAR_NAMES[side]} that it may be "
                "under it, and the page could not be asked where it shows, so the tap may "
                "not have reached it. Check what it should have done -- a request "
                "sent, a value changed -- not only the screen, since a tap can act "
                "without changing what is shown. Tap again, after scroll_to_element, "
                "only if it did not act.")
            return None
        crossed = _outside_viewport(side, y, viewport)
        if crossed is None:
            return None
        name = target.label or target.identifier or target.type
        cover = _safari_cover(crossed)
        top, bottom = viewport
        return {
            "reason": "covered",
            "covered_by": cover,
            "detail": (f"'{name}' is on the page at ({x:.0f}, {y:.0f}), outside the part "
                       f"Safari shows (y {top:.0f} to {bottom:.0f}): {cover['label']} "
                       "would take the tap, although the page is drawn beneath it. "
                       "Scroll it into view (scroll_to_element) and tap again."),
        }

    async def _obstruction(self, udid: str, target: UIElement,
                           x: float, y: float, *, pushed: bool = False) -> dict | None:
        """Why a tap at (x, y) would not reach `target`, or None if nothing
        says it would not. `pushed`: the target was found in a phone's tree
        push, and the phone's own hit-test is asked (#664)."""
        name = target.label or target.identifier or target.type
        bounds = self._screen_bounds.get(udid)
        if bounds:
            # The app's own frame, origin included: on iPad Split View or a
            # windowed app it does not start at (0, 0), and checking from the
            # origin refused everything right of the window's width.
            ox, oy, w, h = bounds
            if not (ox <= x <= ox + w and oy <= y <= oy + h):
                return {
                    "reason": "off_screen",
                    "detail": (f"'{name}' is off screen at ({x:.0f}, {y:.0f}); the app spans "
                               f"({ox:.0f}, {oy:.0f}) to ({ox + w:.0f}, {oy + h:.0f}). Scroll "
                               "it into view (scroll_to_element, or scroll_to_find=true) "
                               "and tap again."),
                }
        if not pushed and target.web_page:
            # Safari's chrome takes touches the hit-test sees through to the
            # page, so for a page element near it the page itself decides.
            cached = self._ui_cache.get(udid)
            tree = (cached[0] if cached and time.time() - cached[1] <= _TREE_FRESH_S
                    else None)
            if tree is None:
                tree = await self._current_tree(udid)
            covered = await self._safari_landing(udid, target, x, y, tree)
            if covered is not None:
                return covered
        try:
            reader = self.coredevice_ax if pushed else self._ui_backend(udid)
            hit = _hit_at(await reader.describe_point(udid, x, y), x, y)
        except Exception:
            # Could not ask is not "something is there": tap as before.
            logger.debug("hit-test before tap failed", exc_info=True)
            return None
        try:
            # The screen the lookup cached, to tell whose the hit is: the
            # phone's flat push (`screen`), or any other read in tree order
            # with depths (`tree`, #816). The tree only while it is fresh: an
            # entry outlives its screen, and a target still at the same frame
            # on an old read would be judged by what was there then.
            cached = self._ui_cache.get(udid)
            pushed_cache = self._ui_cache_backend.get(udid) == self.coredevice_ax.TOOL_NAME
            screen = cached[0] if cached and pushed and pushed_cache else None
            tree = (cached[0] if cached and not pushed and not pushed_cache
                    and time.time() - cached[1] <= _TREE_FRESH_S else None)
            covering = _covering_element(target, hit, leaf=pushed, screen=screen, tree=tree)
            # The cached read predates the hit-test, and nothing in it can
            # show it is still the screen: a part of the target that has moved
            # to where an overlay was, saying what the overlay said, matches
            # the overlay in every field. So a refusal only the tree makes is
            # confirmed on a read taken now, after the hit-test, and a read
            # that cannot be had does not refuse (CodeRabbit on #824). Paid
            # only on that path, which is rare.
            if (covering is not None and tree is not None
                    and _covering_element(target, hit, leaf=pushed, screen=screen) is None):
                current = await self._current_tree(udid)
                covering = (_covering_element(target, hit, leaf=pushed, tree=current)
                            if current else None)
        except Exception:
            # A shape the comparison did not expect is a check that could not
            # run, and that must not refuse a tap any more than a failed ask.
            logger.debug("could not compare the hit-test result", exc_info=True)
            return None
        if covering is None:
            return None
        what = f"{covering['type'] or 'an element'} '{covering['label']}'".replace(" ''", "")
        return {
            "reason": "covered",
            "covered_by": covering,
            "detail": (f"'{name}' is under {what} at ({x:.0f}, {y:.0f}), which would take "
                       "the tap. It may be scrolled under a bar, or covered by a menu, "
                       "sheet or keyboard: scroll it into view (scroll_to_element) or "
                       "dismiss what is on top, then tap again."),
        }

    async def _current_tree(self, udid: str) -> list[UIElement] | None:
        """A read of the screen taken now, in tree order with depths, or None
        when one cannot be had -- the read failed, or came from the phone's
        push, which has no depths (#816)."""
        try:
            elements, _ = await self.get_ui_elements(udid, use_cache=False)
        except Exception:
            logger.debug("could not re-read the screen before refusing a tap", exc_info=True)
            return None
        if self._ui_cache_backend.get(udid) == self.coredevice_ax.TOOL_NAME:
            return None
        return elements or None

    async def mark_occlusion(self, udid: str, elements: list[UIElement], *,
                             interactive_only: bool = True) -> dict:
        """Set `occluded` / `occluded_by` on the interactive elements of a read
        just made, and say what was checked (#816).

        Each element's tap point is hit-tested and the answer placed in the
        read, by the rule `tap_element` refuses by, judged against one read of
        the whole screen taken after every hit-test (`_occlusion_of`). An
        element the check cannot tell about is left unset and counted, never
        called clear: clear is only a hit shown to be the element's.

        Only on an iOS simulator read through the accessibility tree, where
        `tap_element` checks its landings too; elsewhere nothing is set and the
        answer says why. It marks the elements it is given, so a caller holding
        the cached read passes copies. `interactive_only=False` checks every
        element with a frame: a wait for `visible` checks what it matched,
        whatever its type.
        """
        if not self._checks_landing(udid):
            return {"checked": 0, "occluded": 0, "could_not_check": 0,
                    "note": ("occlusion is checked on an iOS simulator read through "
                             "the accessibility tree only; nothing was checked here")}
        targets = [e for e in elements if e.frame
                   and (not interactive_only or e.type.lower() in _INTERACTIVE_TYPES)]
        bounds = self._screen_bounds.get(udid)
        reader = self._ui_backend(udid)
        hits: list[tuple[UIElement, dict]] = []
        unknown = 0
        # Safari's page under its chrome (see `_safari_landing`): the whole
        # screen's tree and the page's viewport, each fetched once, and only
        # when a page element needs them. False: asked, and could not tell.
        safari_tree: list[UIElement] | bool | None = None
        safari_viewport: tuple[float, float] | bool | None = None
        for el in targets:
            el.occluded = el.occluded_by = None
            try:
                x, y = get_tap_point(el)
                if bounds:
                    ox, oy, w, h = bounds
                    if not (ox <= x <= ox + w and oy <= y <= oy + h):
                        el.occluded, el.occluded_by = True, "off_screen"
                        continue
                if el.web_page:
                    if safari_tree is None:
                        cached = self._ui_cache.get(udid)
                        safari_tree = ((cached[0] if cached and time.time() - cached[1]
                                        <= _TREE_FRESH_S else None)
                                       or await self._current_tree(udid) or False)
                    if safari_tree is False:
                        unknown += 1  # whether Safari's bars cover it: unknown
                        continue
                    side = _safari_side(el, y, safari_tree)
                    if side is not None:
                        if safari_viewport is None:
                            safari_viewport = await self._safari_viewport(udid) or False
                        if safari_viewport is False:
                            unknown += 1  # the page could not say: not clear
                            continue
                        if crossed := _outside_viewport(side, y, safari_viewport):
                            cover = _safari_cover(crossed)
                            el.occluded = True
                            el.occluded_by = {k: cover[k] for k in ("type", "label", "identifier")}
                            continue
                hit = _hit_at(await reader.describe_point(udid, x, y), x, y)
            except Exception:
                logger.debug("occlusion hit-test failed", exc_info=True)
                unknown += 1
                continue
            if hit is None:
                unknown += 1  # no answer, or none holding the point: cannot tell
                continue
            hits.append((el, hit))
        # Every hit is judged against one read of the whole screen taken
        # after the hit-tests, never the read being marked: that read predates
        # them, and with children_of it holds only the subtree, so an overlay
        # outside it could not be seen and the row beneath would read clear
        # (CodeRabbit on #834). Without that read, only what the frames alone
        # say stands; whatever needed the tree is unknown.
        current = await self._current_tree(udid) if hits else None
        for el, hit in hits:
            try:
                state, by = _occlusion_of(el, hit, current)
            except Exception:
                logger.debug("could not compare an occlusion hit", exc_info=True)
                state, by = None, None
            if state is None:
                unknown += 1
                continue
            el.occluded, el.occluded_by = state, by
        checked = [e for e in targets if e.occluded is not None]
        return {"checked": len(checked),
                "occluded": sum(1 for e in checked if e.occluded),
                "could_not_check": unknown}

    async def _first_reachable(self, udid: str, matches: list[UIElement]) -> UIElement:
        """For a wait on `visible` (#816): the first of `matches`, in tree
        order, that a tap would reach -- marked by `mark_occlusion`, on a copy
        -- or, when every one checked is covered or off screen, the first,
        marked so. With Settings' search open the root's rows stay in the tree
        behind the suggestions, so "Accessibility" is there twice, and only
        the suggestion can be tapped.

        At most `_VISIBLE_CHECKED` matches are hit-tested, a quarter-second
        each. A check that fails leaves the first match unmarked, which reads
        as visible, as it did before.
        """
        candidates = [m.model_copy() for m in matches[:_VISIBLE_CHECKED]]
        try:
            await self.mark_occlusion(udid, candidates, interactive_only=False)
        except Exception:
            logger.debug("could not check a visible wait's matches", exc_info=True)
            return matches[0]
        # A match with no frame is never visible, so it is never the one taken
        # over a later one that is (CodeRabbit on #837).
        return next((c for c in candidates if c.frame is not None and c.occluded is not True),
                    candidates[0])

    async def _drop_occluded(
        self, udid: str, matches: list[UIElement],
    ) -> tuple[list[UIElement], list[UIElement], list[UIElement] | None]:
        """For a tap that matched several (#816): hit-test them, as
        `get_ui_tree occlusion=true` does, and when exactly one is not shown
        to be covered or off screen, keep only it.

        Returns the matches to go on with, the marked copies of those dropped,
        and the marked copies of all of them, index for index, or None when
        nothing was checked. A match the check cannot tell about is kept: only
        one shown to be unreachable is dropped, so a check that cannot run
        leaves the tap ambiguous, as before. More than `_AMBIGUOUS_CHECKED`
        matches are not checked; a quarter-second each is too much to spend
        on a label every row shares.
        """
        if len(matches) > _AMBIGUOUS_CHECKED:
            return matches, [], None
        copies = [m.model_copy() for m in matches]
        try:
            await self.mark_occlusion(udid, copies, interactive_only=False)
        except Exception:
            logger.debug("could not check an ambiguous tap's matches", exc_info=True)
            return matches, [], None
        # A match with no frame has no point to tap, so it is never the one
        # left (as a visible wait skips one, CodeRabbit on #837).
        reachable = [i for i, c in enumerate(copies)
                     if c.frame is not None and c.occluded is not True]
        if len(reachable) != 1:
            return matches, [], copies
        return ([matches[reachable[0]]],
                [c for c in copies if c.occluded is True], copies)

    async def _still_chosen(
        self, udid: str, fresh: list[UIElement], chosen: UIElement,
    ) -> list[UIElement] | None:
        """For a tap that chose one of several (#816): `chosen` in a fresh
        read, followed by what it is rather than by where it comes in the
        read. The first fresh match is not it: that is how a frameless copy,
        or a covered one that moved and so no longer looks like the one
        dropped, was taken for the target and tapped (CodeRabbit on #838).

        Found where it was, it is the one. Otherwise something moved, and the
        fresh matches are hit-tested again as the first were. Returns the one
        a tap would reach, [] when none is left, or None when the fresh read
        cannot say which: several are left, too many to check, or the check
        failed.
        """
        same = [m for m in fresh if _same_element(m, chosen)]
        if same:
            return same[:1]
        if not fresh:
            return []
        if len(fresh) > _AMBIGUOUS_CHECKED:
            return None
        copies = [m.model_copy() for m in fresh]
        try:
            await self.mark_occlusion(udid, copies, interactive_only=False)
        except Exception:
            logger.debug("could not re-check a chosen tap's matches", exc_info=True)
            return None
        reachable = [m for m, c in zip(fresh, copies)
                     if c.frame is not None and c.occluded is not True]
        return None if len(reachable) > 1 else reachable

    def _remember_screen(self, udid: str, raw) -> None:
        """Keep the screen's size from a raw tree, for reads that filter it out."""
        for item in raw or []:
            if isinstance(item, dict) and item.get("type") == "Application":
                frame = item.get("frame") or {}
                try:
                    bounds = tuple(float(frame[k]) for k in ("x", "y", "width", "height"))
                except (KeyError, TypeError, ValueError):
                    return
                if bounds[2] > 0 and bounds[3] > 0:
                    self._screen_bounds[udid] = bounds
                return

    def _get_screen_height_from_elements(self, elements: list) -> float | None:
        """Extract screen height from the Application element in the UI tree."""
        for el in elements:
            if el.type == "Application" and el.frame:
                return el.frame["height"]
        return None

    def _get_screen_width_from_elements(self, elements: list) -> float | None:
        """Extract screen width from the Application element in the UI tree."""
        for el in elements:
            if el.type == "Application" and el.frame:
                return el.frame["width"]
        return None

    async def _scroll_element_into_view(
        self,
        resolved: str,
        label: str | None,
        label_contains: str | None,
        label_prefix: str | None,
        identifier: str | None,
        element_type: str | None,
        screen_height: float,
        screen_width: float = 393,
        pushed: bool = False,
    ) -> UIElement | None:
        """Scroll an obscured element into the tappable area.

        Performs a small upward swipe, re-fetches the element, and checks
        whether it moved. If it moved into the safe zone, returns the updated
        element. If it didn't move (fixed-position element), returns None
        to signal the caller that scrolling won't help.

        Over CoreDevice when the caller looked the element up in the push
        (#678): swiped over HID, and found again by the push's rule.
        """
        backend = self.coredevice_input if pushed else self._ui_backend(resolved)
        safe_bottom = screen_height - self._HOME_INDICATOR_INSET
        scroll_amount = 100  # points to scroll per attempt
        mid_x = screen_width / 2

        filter_lbl = _effective_filter_label(label, label_contains, label_prefix)

        for attempt in range(self._MAX_SCROLL_ATTEMPTS):
            # Get element position before scroll
            elements_before, _ = await self.get_ui_elements(
                resolved, use_cache=False,
                filter_label=filter_lbl, filter_identifier=identifier,
                filter_type=element_type, lookup=pushed,
            )

            matches_before = find_element(
                elements_before, label=label,
                label_contains=label_contains, label_prefix=label_prefix,
                identifier=identifier, element_type=element_type,
                merged_labels=pushed,
            )
            if not matches_before:
                return None

            before_frame = matches_before[0].frame
            _, before_cy = get_tap_point(matches_before[0])

            # Already in safe zone?
            if before_cy <= safe_bottom:
                return matches_before[0]

            # Swipe up (start lower, end higher)
            swipe_start_y = screen_height * 0.7
            swipe_end_y = swipe_start_y - scroll_amount
            own = _sweep_drag(backend)
            await backend.swipe(
                resolved, mid_x, swipe_start_y, mid_x, swipe_end_y,
                scroll_amount / own[0] if own else 0.3,
                **({"hold": own[1]} if own else {}),
            )
            self._invalidate_ui_cache(resolved)

            # Re-fetch and check
            elements_after, _ = await self.get_ui_elements(
                resolved, use_cache=False,
                filter_label=filter_lbl, filter_identifier=identifier,
                filter_type=element_type, lookup=pushed,
            )

            matches_after = find_element(
                elements_after, label=label,
                label_contains=label_contains, label_prefix=label_prefix,
                identifier=identifier, element_type=element_type,
                merged_labels=pushed,
            )
            if not matches_after:
                return None

            after_frame = matches_after[0].frame

            # Did the element move? If not, it's fixed — scrolling won't help
            if after_frame == before_frame:
                logger.info("scroll-into-view: element did not move (fixed-position), aborting")
                return None

            _, after_cy = get_tap_point(matches_after[0])
            if after_cy <= safe_bottom:
                logger.info(
                    "scroll-into-view: success after %d attempt(s) (y: %.1f -> %.1f)",
                    attempt + 1, before_cy, after_cy,
                )
                return matches_after[0]

            logger.info(
                "scroll-into-view attempt %d: element moved (y: %.1f -> %.1f) but still obscured",
                attempt + 1, before_cy, after_cy,
            )

        logger.warning(
            "scroll-into-view: failed after %d attempts", self._MAX_SCROLL_ATTEMPTS,
        )
        return None

    #: Wall-clock ceiling for one scroll sweep, whatever the swipe budget says.
    #:
    #: A swipe count is not a time bound: the same 75 steps cost 25s or 500s
    #: depending on what a tree read costs on the day, and #84 produced sweeps
    #: of 413s and 523s against a caller that had given up at 180s. Past a
    #: couple of minutes the answer is worthless anyway -- the screen it
    #: describes has moved on -- so spending longer only occupies a device
    #: someone else is waiting for.
    _SCROLL_DEADLINE_S = 120.0

    #: How long a sweep swipe keeps the finger down before lifting. 0.15s was
    #: enough to stop the fling entirely on iOS 18.6; see doSwipe in
    #: sim-bridge.swift.
    _SWIPE_HOLD_S = 0.15

    #: Through WDA, the share of the content area's pixels that must change
    #: across a swipe for the list to count as having moved (#475). Measured:
    #: a swipe that moved a list changed 0.038-0.12 on a simulator and
    #: 0.32-0.40 on an iPhone 11; a swipe at either end, 0 -- except a pull at
    #: the top of Settings, which changes 0.0051 (simulator) and 0.0017 (phone)
    #: with the list not moving. Below that, the sweep read the top of Settings
    #: as movement on every pull and spent its whole budget there.
    #:
    #: Not higher: a sparse list moves less. Review measured 1.10% for a page
    #: of text-only rows shifted by whole rows and 1.16% for a list in a 200pt
    #: region, and a real move read as none turns the sweep round mid-list --
    #: a wrong answer, where a pull read as a move only costs swipes. So this
    #: sits between the two, nearer the artefact. A list of identical rows
    #: shifted by exactly whole rows still reads as unmoved (0%); nothing in
    #: a frame can tell those apart.
    _SWEEP_FRAME_MOVED = 0.008

    #: Through WDA, how far an element scroll travels, as a share of its
    #: container: measured at 629pt on a simulator and 662pt on an iPhone 11,
    #: about the step a sweep drag takes (#475).
    _WDA_SCROLL_DISTANCE = 0.75

    async def _all_elements_for_context(
        self,
        resolved: str,
        elements: list[UIElement],
        filter_label: str | None,
        identifier: str | None,
        element_type: str | None,
        snapshot_depth: int | None = None,
        pushed: bool = False,
    ) -> tuple[list[UIElement], bool]:
        """The whole screen, for identification and for not-found context.

        `pushed`: the lookup was read from the tree push (#664), which reads
        and caches the whole screen, so the context is that same tree -- not a
        second read through WDA, which cost a WDA call per miss and rewrote
        which reader the answer names.

        `elements` may have been read under filters, and a filtered read is not
        cached -- so it holds only what matched and cannot answer "which screen
        is this". Falls back to the filtered list rather than failing: partial
        context beats none, and this is never the thing the caller asked for.

        Returns `(elements, complete)`. The flag is reported rather than
        inferred from whether the list came back unchanged: the no-filter path
        legitimately returns the caller's own list, and a mocked
        `get_ui_elements` returns the same object for both reads, so identity
        says nothing about whether the read worked. A caller identifying a
        screen needs "no screen matched" and "quern could not look" to be
        different answers.
        """
        if not (filter_label or identifier or element_type):
            return elements, True
        try:
            full, _ = await self.get_ui_elements(
                resolved, snapshot_depth=None if pushed else snapshot_depth, lookup=pushed)
        except Exception:
            logger.debug("full-tree read for screen context failed", exc_info=True)
            return elements, False
        return full, True

    async def _identify_for_miss(self, udid: str, elements: list[UIElement]) -> dict:
        """Which screen this is, for a response that reports a miss.

        `tap_element` finding nothing and `wait_for_element` timing out are the
        two responses where a caller most needs to know where it actually is --
        an action that succeeded implies you are roughly where you meant to be;
        a miss is exactly when you are lost. Both returned a screen context
        without identification while the success paths gained it, so one
        endpoint answered in two shapes and no caller could tell "nothing
        matched" from "this path does not ask" (#288).

        A callable injected by `main.py`, like `_scrollable_lookup` beside it
        and for the same reason: the controller has no business knowing what a
        `LandmarkRegistry` is. Absent -- as in every unit test that builds its
        own controller -- this adds nothing, which is also what happens when no
        landmarks are loaded.

        Costs no *UI tree* read. Both call sites already hold the full element
        list; the comment at the not-found path says it is fetched precisely so
        identification needs none of its own.

        It can cost one Web Inspector round trip: when a loaded landmark names
        `web_url_contains`, `identify_for_context` fetches the page listing
        through the callable passed here. That is the same rule the action
        responses follow, and it is never paid by a knowledge base without URL
        landmarks -- but "costs no device read" was wrong as written.
        """
        lookup = getattr(self, "_identify_lookup", None)
        if lookup is None:
            return {}
        try:
            return await lookup(elements, lambda: self.web_page_urls(udid))
        except Exception:
            # A knowledge base that cannot answer must not turn a reported miss
            # into a failed call. The identification is an addition; the miss
            # report is the answer the caller asked for.
            logger.debug("identification for a miss failed", exc_info=True)
            return {}

    def _scrollable_hint(
        self, elements: list[UIElement],
    ) -> tuple[bool | None, str | None, str, list[str] | None]:
        """What the knowledge base says about this screen, if anything.

        `(None, None)` whenever nobody has said -- no registry attached, none
        loaded, the screen unrecognised, or recognised and silent on the
        question. Every one of those means the same thing to the caller, so
        they are not distinguished here.

        A callable, injected by `main.py`, rather than the registry itself.
        The controller has no business knowing what a `LandmarkRegistry` is --
        it needs one question answered, and depending on the shape of the
        answer rather than on the class that produces it keeps the knowledge
        base at the layer that owns it. It also makes this trivially fakeable,
        which matters because the real one needs a loaded knowledge base.

        Absent -- as in every unit test that builds its own controller -- the
        tap behaves as though nothing were recorded.
        """
        lookup = getattr(self, "_scrollable_lookup", None)
        if lookup is None:
            return None, None, "no_knowledge", None
        try:
            hint = lookup(elements)
        except Exception:
            # A knowledge base that cannot answer must not break a tap. The
            # answer it would have given is an optimisation; the tap is not.
            logger.debug("scrollable lookup failed", exc_info=True)
            return None, None, "lookup_failed", None
        return hint.scrollable, hint.screen, hint.reason, hint.candidates

    #: The screen's frame changes only on rotation; a short TTL bounds how long
    #: a rotated device is judged by the old one.
    _VIEWPORT_TTL = 30.0

    async def _wda_viewport(
        self, resolved: str, elements: list[UIElement] | None = None,
    ) -> dict | None:
        """The app's frame on a WDA-served device, cached briefly.

        A frame in the read being marked wins over the cache: it is current,
        and the cache can be up to a TTL old -- across a rotation, long enough
        to judge every element against the wrong bounds.
        """
        cache = self.__dict__.setdefault("_viewport_cache", {})
        frame = next(
            (e.frame for e in elements or [] if e.type == "Application" and e.frame), None,
        )
        if frame is None:
            hit = cache.get(resolved)
            if hit and time.time() - hit[1] < self._VIEWPORT_TTL:
                return hit[0]
            # The native read, not get_ui_elements: that one marks its result
            # and would ask for the viewport again.
            app_els, _ = await self._native_ui_elements(
                resolved, False, None, None, "Application", None, None, None,
                probe_containers=False,
            )
            frame = next((e.frame for e in app_els if e.frame), None)
        if frame:
            cache[resolved] = (frame, time.time())
        return frame

    async def _mark_on_screen(self, resolved: str, elements: list[UIElement]) -> None:
        """Set `on_screen` on each element of a WDA read (F32)."""
        try:
            viewport = await self._wda_viewport(resolved, elements)
        except Exception:
            # Marking is an addition to a read; it must not fail the read.
            logger.debug("viewport lookup failed", exc_info=True)
            return
        if not viewport:
            return
        for e in elements:
            if e.frame and e.type != "Application":
                cx, cy = get_tap_point(e)
                e.on_screen = (
                    viewport["x"] <= cx < viewport["x"] + viewport["width"]
                    and viewport["y"] <= cy < viewport["y"] + viewport["height"]
                )

    def _read_depth(self, resolved: str, requested: int | None,
                    lookup: bool = False) -> int | None:
        """The WDA snapshot depth for a read made on a caller's behalf.

        The caller's own number wins. Otherwise, through WDA, the shallow
        action depth: the global default walks every cell of a long list and
        took 34.5s on an iPhone 11 (F35). Off WDA there is no depth to set --
        nor for a `lookup` the tree push serves (#664), since a depth is a
        request for WDA's read.
        """
        if requested is not None:
            return requested
        if lookup and self._device_tree_reader(resolved) is not None:
            return None
        if self._served_by_wda(resolved):
            from server.device.ios.wda_client import ACTION_SNAPSHOT_DEPTH

            return ACTION_SNAPSHOT_DEPTH
        return None

    async def _wda_reachable_only(
        self, resolved: str, matches: list[UIElement],
    ) -> tuple[list[UIElement], list[dict]]:
        """Split WDA matches into those a tap can reach and those it cannot.

        Reachable means the tap point is inside the app's frame *and* XCUITest
        calls the element hittable -- the rule bajutsu adopted after measuring
        XCUITest's own auto-scroll tap succeed 2 times in 3 near a screen edge
        (bajutsu PR #2119). Off-screen alone misses an element under the
        keyboard: measured on an iPhone 11, a tab item at y=817 under a
        keyboard spanning 595-838 was "tapped" with an `ok`, and the tap landed
        on the keyboard -- once on its Dictate key, which raised a system
        prompt over the app.

        A hittability answer that could not be had (None) does not drop the
        match: the on-screen check still applies, and refusing every tap
        because a second WDA query failed would make WDA unusable.
        """
        viewport = await self._wda_viewport(resolved)
        kept: list[UIElement] = []
        dropped: list[dict] = []
        for m in matches:
            if m.frame is None:
                kept.append(m)
                continue
            cx, cy = get_tap_point(m)
            why = None
            if viewport and not (
                viewport["x"] <= cx < viewport["x"] + viewport["width"]
                and viewport["y"] <= cy < viewport["y"] + viewport["height"]
            ):
                why = (
                    f"{m.label or m.identifier!r} is off screen at "
                    f"({cx:.0f}, {cy:.0f}); the screen is "
                    f"{viewport['width']:.0f}x{viewport['height']:.0f}"
                )
                reason = "off_screen"
            else:
                # The element's centre, not its tap point: for a switch the
                # tap point is the knob, and the lookup matches candidates by
                # the centre of their frame.
                hittable = await self.wda_client.is_hittable(
                    resolved, identifier=m.identifier, label=m.label or None,
                    center=get_center(m),
                )
                if hittable is False:
                    why = (
                        f"{m.label or m.identifier!r} is covered at "
                        f"({cx:.0f}, {cy:.0f}) -- XCUITest reports it not "
                        "hittable; the keyboard or an alert may be over it"
                    )
                    reason = "not_hittable"
            if why is None:
                kept.append(m)
            else:
                dropped.append({
                    "label": m.label, "identifier": m.identifier,
                    "x": cx, "y": cy, "reason": reason, "why": why,
                })
        return kept, dropped

    async def _ios_scroll_to_element(
        self,
        resolved: str,
        label: str | None,
        identifier: str | None,
        max_swipes: int,
        target_known_absent: bool = False,
        deadline_s: float | None = None,
        report: dict | None = None,
        snapshot_depth: int | None = None,
        deepen: bool = False,
        pushed: bool = False,
    ) -> UIElement | None:
        """Scroll an iOS scroll container until the target element is on-screen.

        The controller-level analog of Android's U2Backend.scroll_into_view
        swipe loop (#50/#54): a bounded, coordinate-swipe loop that re-checks the
        target by selector after each swipe. iOS accessibility snapshots are
        side-effect-free (unlike Android's dump_hierarchy, see #49), so matching
        against the tree is safe. Two scroller behaviours are handled:

        - Laid-out scrollers (UIScrollView / SwiftUI ScrollView) keep off-screen
          subviews in the tree with frames outside the viewport. When the target
          is located but off-screen we know its direction, so we swipe straight
          toward it and stop once its frame stops moving (end of travel).
        - Lazy/recycling scrollers (UITableView / UICollectionView / SwiftUI
          List) drop off-screen rows from the tree entirely -- the target simply
          isn't matched -- so we sweep blind: down until the list stops moving,
          then up until it stops again.

        Every swipe is controlled -- held at the end, so the list stops where
        the finger does -- and covers 75% of the screen, which is less than the
        visible area, so no row can be passed over. Every read is taken at rest.
        Together those make a sighting final: the confirm-and-swipe-back logic
        that #84 needed, because a fling could carry a sighted row away, has
        nothing left to do and is gone.

        Whether the list moved is judged from the same read that looks for the
        target: a tree unchanged by a swipe means that end has been reached.
        That replaced a hit-test check which ran once, before the sweep, and on
        a physical device cost six full tree reads -- WDA has no hit-test of its
        own -- while the sweep still spent its whole downward budget swiping at
        the bottom of a list whose target was above.

        Budget: up to `2 * max_swipes` swipes down and `3 * max_swipes` in all.
        A controlled swipe travels less than a flung one did, so the downward
        share is larger than the old even split to keep the reach a given
        `max_swipes` used to have. The deadline bounds all of it.

        Returns the on-screen UIElement, or None if it never became visible.

        `report`, when given, is filled in with `swipes` and `moved` so the
        caller can tell the agent that the screen was touched. Every swipe here
        is a real gesture on a real device -- the upward sweep is the
        pull-to-refresh and sheet-dismiss drag -- and a caller that gets
        `not_found` with no mention of them acts next against a screen it does
        not know has changed. See #274.

        `deepen`: through WDA, the depth was not the caller's choice, so the
        target may be looked for below it (#475). The opening lookup looks once
        more at the full depth after a miss at the shallow one, and the sweep
        looks at the depths that lookup found necessary. A row on screen but
        nested below the action depth -- iOS 26's Settings, from depth 20 --
        otherwise reads as absent, and the sweep swipes away from it.

        Through WDA the sweep reads no tree at all (#475). Measured on iOS 26,
        every lazy list -- Settings, a SwiftUI List, a UICollectionView list --
        nests its rows at 17-18 or deeper, so a read at the action depth saw
        neither the target nor the list move, and gave up after two swipes
        saying nothing scrolled. A deep /source sees them but costs 34s on an
        iPhone 11's 200-row table, and nothing cheap tells the two kinds of
        list apart in advance. So the two jobs a read did are split: the target
        is found by an id query (0.07s on a simulator, 0.4s on the phone, at any
        depth) and movement by comparing screenshots of the content area
        (0.1s, depth-blind).
        """
        # The viewport comes from the Application element, which is the
        # device's own answer. A *targeted* query (filter_type) -- on physical
        # this routes to a WDA predicate query for the root element, avoiding
        # the full /source read that can time out and restart WDA on dense
        # screens.
        #
        # This used to prefer a table of hardcoded per-model dimensions and
        # fall back to asking. The table was wrong for every model in it
        # (#210): it put an iPhone 16 at 402x844, where the device reports
        # 393x852 -- so the geometry below, which is entirely derived from the
        # screen, was computed from numbers off by 9pt and 8pt on exactly the
        # devices the table claimed to know. It has been removed.
        crashes_at_start = self._push_crashes(resolved)
        if pushed:
            # The whole screen: a push lookup reads all of it anyway, and the
            # header it shows decides where an upward swipe may start.
            screen_els, _ = await self.get_ui_elements(
                resolved, use_cache=False, whole_screen=True,
                # A lookup's fallback: should the push fail, WDA reads at the
                # action depth, not the full walk (CodeRabbit on #704).
                lookup=True)
            app_els = [e for e in screen_els if e.type == "Application"]
        else:
            screen_els = []
            app_els, _ = await self.get_ui_elements(
                resolved, use_cache=False, filter_type="Application",
                # Nothing container probing can reveal is the root element, and
                # probing is 92% of a simulator tree read (#196). The old table
                # lookup cost nothing, so this query has to stay cheap to replace
                # it.
                probe_containers=False, lookup=pushed,
            )
        app_frame = next((e.frame for e in app_els if e.frame), None)
        screen_height = app_frame["height"] if app_frame else None
        screen_width = app_frame["width"] if app_frame else None
        screen_height = screen_height or 852
        screen_width = screen_width or 393

        top_safe = self._TOP_SAFE_INSET
        # Above the home indicator, and above a bar along the bottom where the
        # screen shows one: a row under a tab bar is no row to tap (#709).
        footer_top, footer_items = _footer(screen_els, screen_height, screen_width)
        bottom_safe = min(screen_height - self._HOME_INDICATOR_INSET, footer_top)
        mid_x = screen_width / 2
        # Swipe endpoints: near the bottom (y_far) and near the top (y_near).
        # Swiping y_far -> y_near reveals content below; y_near -> y_far reveals
        # content above.
        #
        # 75% of the screen, which is only safe because the swipe is controlled
        # (see _swipe): the list moves by about the drag and no further,
        # measured at 625pt for this 694pt drag on a 932pt screen. That is less
        # than the visible content area, so every row is on screen after some
        # swipe. The endpoints stay clear of the chrome a drag must not start
        # on -- 0.13 is below a collapsed navigation bar, 0.88 above a tab bar.
        # Over CoreDevice (#678): swipes over HID, reads from the push. The
        # caller says so, having read through the push itself; a device the
        # push has crashed an app on sweeps through WDA as it reads.
        backend = self.coredevice_input if pushed else self._ui_backend(resolved)

        def _push_or_stop(what: str) -> None:
            """Stop a pushed sweep whose read was not the push's (#685 review).

            A push read that fails falls back to WDA: after a crash (#669) that
            reads SpringBoard, where a match is an icon the tap would open and
            answer ok for; after a bare tree it is a full-depth /source per
            step, starting WDA on a phone without it. Neither is a sweep worth
            finishing, and mixing readers also breaks the at-rest and movement
            reasoning, which assume one.
            """
            # A crash under a read with no WDA to fall back on leaves a push
            # read of what the crash left, still the push's: counted, so the
            # sweep does not go on through SpringBoard (CodeRabbit on #707).
            if pushed and (_READ_BY.get() != self.coredevice_ax.TOOL_NAME
                           or self._push_crashes(resolved) != crashes_at_start):
                note = self.read_note()
                raise DeviceError(
                    f"The scroll sweep stopped: its {what} could not be read through "
                    "the accessibility push, or the read crashed the app"
                    + (f" ({note})" if note else "")
                    + ". Nothing was tapped; read the screen before acting.",
                    tool=self.coredevice_ax.TOOL_NAME)

        _push_or_stop("first read of the screen")

        # idb cannot hold a swipe, so its swipes still fling and a read after
        # one can catch the list in flight. It keeps a settle per step; the
        # controlled backends do not need one.
        controlled = getattr(backend, "swipe_is_controlled", True) is not False
        if controlled:
            y_far = screen_height * 0.88
            y_near = screen_height * 0.13
        else:
            # A flung swipe travels well past its drag -- 2.6x measured for an
            # unheld sim-bridge swipe. idb's own factor is unmeasured: its HID
            # path does not work under Xcode 27, where this was written. A 75%
            # drag flung 2.6x passes over nearly half the rows of a list, so
            # idb drags a quarter of the screen, which keeps a fling of up to
            # ~3x inside the visible area. If idb flings less than that, the
            # step covers less ground, and its budget is tripled below so the
            # sweep still reaches the end of a long list.
            y_far = screen_height * 0.62
            y_near = screen_height * 0.37
        # Both endpoints are kept off the chrome. A fraction alone is not
        # enough: see _TOP_CHROME_CLEARANCE.
        y_near = max(y_near, self._TOP_CHROME_CLEARANCE,
                     _header_bottom(screen_els, self._TOP_CHROME_CLEARANCE, screen_height))
        y_far = min(y_far, screen_height - self._BOTTOM_CHROME_CLEARANCE,
                    footer_top - _FOOTER_DRAG_MARGIN)
        safari_no_room: tuple[float, float] | None = None
        if not pushed and app_els and (app_els[0].label or "") == "Safari":
            # A drag that starts on Safari's bottom bar opens the tab overview,
            # and the page is gone. At the largest text size on an iPhone SE
            # the bar reached up to y=540, above the 567 the fractions chose.
            # The page's viewport ended within 40 pt of the bars everywhere
            # measured, so a drag kept _SAFARI_BAR_REACH clear of them starts
            # on the page.
            cached = self._ui_cache.get(resolved)
            tree = ((cached[0] if cached and time.time() - cached[1] <= _TREE_FRESH_S
                     else None) or await self._current_tree(resolved) or [])
            if (bars := _safari_bars(tree)) is not None:
                _, top_bar, bar = bars
                y_far = min(y_far, bar - _SAFARI_BAR_REACH)
                y_near = max(y_near, top_bar + _SAFARI_BAR_REACH)
                if y_far - y_near < _SAFARI_MIN_DRAG:
                    # Too little page between the bars to drag on: a drag
                    # there ran backwards, or started on a bar (CodeRabbit on
                    # #856). Nothing is dragged; see the sweep's first check.
                    safari_no_room = (top_bar, bar)
        step = y_far - y_near
        budget_scale = 1 if controlled else 3
        # WDA's swipe returns only once the app is idle, so the first read
        # after it is already at rest -- measured at the end of a list, where a
        # bounce would show, with nothing moving after the call returned. That
        # matters because a WDA read is a full /source, 3-7s on a physical
        # device, and taking each one twice would double the sweep.
        at_rest = getattr(backend, "swipe_returns_at_rest", False) is True
        # A push read answers only a settled screen -- it waits for the pushes
        # to go quiet (#676) -- so its first read after a swipe is at rest too,
        # and taking two per step would double a ~2.5 s read.
        at_rest = at_rest or pushed

        # By the backend serving the sweep, which is the question: are its
        # reads WDA's? (Also what keeps a fake screen without a WDA client off
        # this path.)
        via_wda = backend is getattr(self, "wda_client", None)
        #: The depths the sweep looks for the target at, through WDA; settled
        #: after the opening lookup, from what it learned.
        target_depths: list[int | None] = [snapshot_depth]
        #: Through WDA, the depth the last read found the target at.
        found_depth: int | None = None
        #: Through WDA, frames in a row that could not be taken (finding 6 of
        #: the #475 review: blind, the sweep swiped to the end of its budget).
        blind_frames = 0

        async def _frame():
            """The content area as a small grayscale image, or None.

            Cropped to between the chrome: the status-bar clock ticks, and a
            tab bar or navigation bar stays put while the list under it moves.
            """
            from server.device.settle import _prepare

            nonlocal blind_frames
            try:
                png = await self.wda_client.screenshot(resolved)
            except Exception as exc:
                _note(f"  screenshot failed ({type(exc).__name__})")
                blind_frames += 1
                return None
            image = _prepare(png)
            if image is None:
                blind_frames += 1
                return None
            blind_frames = 0
            top = int(image.height * top_safe / screen_height)
            bottom = max(top + 1, int(image.height * bottom_safe / screen_height))
            return image.crop((0, top, image.width, bottom))

        async def _wda_read() -> tuple[UIElement | None, object]:
            """The target, by query at each depth in turn, and a frame."""
            from server.device.ios.wda_client import SNAPSHOT_MAX_DEPTH

            nonlocal found_depth
            found = None
            found_depth = None
            for depth in list(target_depths):
                deep = depth == SNAPSHOT_MAX_DEPTH and depth != snapshot_depth
                if depth is not None:
                    await self.wda_client._set_snapshot_depth(resolved, depth)
                earlier = _DEEP_TIMED_OUT.get()
                _DEEP_TIMED_OUT.set(False)
                els, took = await self._wda_direct_query(
                    resolved, label=label, identifier=identifier,
                    **({"timeout": DEEP_QUERY_TIMEOUT, "no_resend": True} if deep else {}),
                )
                timed_out = _DEEP_TIMED_OUT.get()
                _DEEP_TIMED_OUT.set(earlier or timed_out)
                if deep and (timed_out or (not els and took > SLOW_DEEP_MISS_SECONDS)):
                    # The guards of the opening lookup (#470), per read.
                    target_depths.remove(depth)
                    _note(
                        f"  the query at {depth} "
                        f"{'timed out' if timed_out else f'took {took:.1f}s'}; "
                        "not looking that deep again"
                    )
                found = _pick(find_element(els, label=label, identifier=identifier))
                if found is not None:
                    found_depth = depth
                    break
            return found, await _frame()

        def _frames_moved(before, after) -> bool:
            """Did the content move between two frames?

            Trusted one way only. Frames that match mean nothing moved, which
            ends that direction of the sweep; anything animating can only make
            them differ, which costs swipes, never a wrong answer. A frame that
            could not be taken counts as moved for the same reason.
            """
            from server.device.settle import changed_fraction

            if before is None or after is None:
                return True
            change = changed_fraction(before, after)
            _note(f"  frame change {change:.4f}")
            return change >= self._SWEEP_FRAME_MOVED

        async def _fetch(probe: bool = False) -> UIElement | None:
            """The cold lookup: filtered, and probing.

            Filtered because on a physical device a filter is a WDA predicate
            query (~0.3s) where the whole tree is a /source (3-7s), and a target
            already on screen should cost the former.

            Probing because a caller may ask to scroll to an element that only
            probing can see -- a tab-bar item is exactly that -- and skipping
            the probe here would hide it from the one read that could have found
            it without scrolling at all. The sweep's own reads skip it: the
            container probe is 92% of a `describe_all` (~200ms fetch against
            ~3.5s), and what the sweep hunts is a row in a scroll container,
            always present in the static tree.
            """
            if pushed:
                els, _ = await self.get_ui_elements(
                    resolved, use_cache=False,
                    filter_label=label, filter_identifier=identifier, lookup=True,
                )
                _push_or_stop("lookup")
                return _pick(find_element(els, label=label, identifier=identifier,
                                          merged_labels=True))
            if deepen:
                _begin_lookup()
            try:
                els, _ = await self.get_ui_elements(
                    resolved, use_cache=False,
                    filter_label=label, filter_identifier=identifier,
                    probe_containers=probe, snapshot_depth=snapshot_depth,
                    deepen_on_miss=deepen,
                )
            finally:
                if deepen:
                    # Nothing after this looks the element up again -- the
                    # sweep judges it by its frame -- so the shallow depth goes
                    # back now, before any read or swipe of the sweep's.
                    await self._done_with_deep_element(resolved, snapshot_depth)
            return _pick(find_element(els, label=label, identifier=identifier))

        def _pick(matches: list[UIElement]) -> UIElement | None:
            # A frame-less duplicate listed first used to hide a visible
            # target entirely: the sweep saw "no frame" and gave up.
            return next((m for m in matches if m.frame), matches[0] if matches else None)

        def _fingerprint(els: list[UIElement]) -> dict[tuple, list[tuple]]:
            """Where each element on screen is, keyed by what it is."""
            where: dict[tuple, list[tuple]] = {}
            for e in els:
                if e.frame:
                    where.setdefault(
                        (e.type, e.identifier or "", e.label or ""), [],
                    ).append((round(e.frame["x"]), round(e.frame["y"])))
            for positions in where.values():
                positions.sort()
            return where

        def _moved(before: dict, after: dict) -> bool:
            """Did the content move between two reads?

            Yes if anything present in both changed position. Identity is
            (type, id, label), because a lazy list scrolled by a whole number
            of rows puts different rows at the same positions.

            Also yes if content appeared or disappeared -- a pager or a
            page-snapping scroll view replaces everything but the chrome, and
            the chrome never moves -- *unless* the only change is a label
            changing in place: the same kind of element, with the same id, at
            the same position, saying something new. That is a running timer
            or a progress percentage, and counting it as movement stopped end
            detection outright and kept the at-rest check from ever seeing two
            reads agree (review of #204: 20 downward swipes at the bottom of a
            list, 182 reads for one sweep).

            Judged as a share of the screen, not a count: one clock among
            twenty rows is a clock, but every row replaced in place is a page
            turning. An absolute limit of two put five "N min ago" labels
            ticking together straight back into the old failure mode.
            """
            if via_wda:
                return _frames_moved(before, after)
            if any(before[k] != after[k] for k in before.keys() & after.keys()):
                return True
            appeared = [k for k in after if k not in before]
            in_place = 0
            for gone in (k for k in before if k not in after):
                twin = next(
                    (k for k in appeared
                     if k[:2] == gone[:2] and after[k] == before[gone]),
                    None,
                )
                if twin is None:
                    return True
                appeared.remove(twin)
                in_place += 1
            return bool(appeared) or (in_place > 0 and in_place * 4 >= len(before))

        async def _read(probe: bool) -> tuple[UIElement | None, dict]:
            """The whole tree: the target if it is there, and the fingerprint.

            Unfiltered, because the fingerprint needs everything. On a simulator
            that is the same ~50ms read. On a physical device it is the /source
            that a filtered lookup falls back to anyway whenever the target is
            absent, which inside the sweep is nearly every time.
            """
            if via_wda:
                # A query and a frame instead: see the docstring (#475).
                return await _wda_read()
            if pushed:
                # The whole pushed screen, matched by the push's own rule: a
                # row's merged label also answers to its title (#672).
                els, _ = await self.get_ui_elements(resolved, use_cache=False,
                                                    whole_screen=True)
                _push_or_stop("read after a swipe")
                matches = find_element(els, label=label, identifier=identifier,
                                       merged_labels=True)
                return _pick(matches), _fingerprint(els)
            els, _ = await self.get_ui_elements(
                resolved, use_cache=False, probe_containers=probe,
                snapshot_depth=snapshot_depth,
            )
            matches = find_element(els, label=label, identifier=identifier)
            return _pick(matches), _fingerprint(els)

        async def _read_at_rest(probe: bool) -> tuple[UIElement | None, dict]:
            """Read the screen once it has stopped moving.

            A controlled swipe leaves nothing moving -- except at the end of a
            list, where the drag pulls the content past its edge and it snaps
            back on release. Measured at the bottom of the fixture list: a read
            straight after release was 91pt from where the rows came to rest.
            Acting on that read taps the wrong place, and comparing it with the
            last one reports movement at an end that has been reached.

            So reads repeat until two agree. That is ~50ms each on a simulator,
            against ~1.5s for a screenshot settle -- and it is judged on the
            tree, so a playing video elsewhere on screen does not hold it up.
            """
            if not controlled:
                # Clamped to what is left of the deadline. A settle that can
                # run its full 2.5s after the loop's last deadline check is
                # 2.5s spent past a deadline the caller was promised; this is
                # the one step inside an iteration that takes a timeout, so it
                # is the one that can be told about the deadline.
                remaining = deadline - time.perf_counter()
                if remaining > 0:
                    settle = await self.wait_for_settle(
                        udid=resolved, timeout=min(2.5, remaining),
                    )
                    if not settle["settled"]:
                        _note(
                            "  did not settle before reading "
                            f"({settle.get('reason')})"
                        )
            previous = await _read(probe)
            if at_rest:
                return previous
            for _ in range(5):
                current = await _read(probe)
                if not _moved(previous[1], current[1]):
                    return current
                previous = current
            _note("  the screen never came to rest; using the last read")
            return previous

        #: The top of Safari's page viewport, when the page last said where it
        #: is. A row between the sweep's own top bound and this is under
        #: Safari's top bar (in landscape, and on an iPad), so the swipe toward
        #: it is chosen by whichever is lower on the screen.
        page_view: tuple[float, float] | None = None

        def _top_bound() -> float:
            return top_safe if page_view is None else max(top_safe, page_view[0])

        def _centre_bound() -> float:
            # The lowest a target's tap point may rest and still be in view.
            if page_view is None:
                return bottom_safe
            return min(bottom_safe, page_view[1] - _SAFARI_SLOP_BELOW)

        async def _visible(el: UIElement) -> bool:
            nonlocal page_view
            # In view = the top edge clears the top chrome (not scrolled under
            # the nav/status bar) AND the tap point clears the home indicator.
            # The iOS a11y tree lists occluded rows with in-bounds frames, so a
            # top-edge bound is needed to reject them (a bare center check gives
            # false positives for rows tucked under the nav bar).
            if el.frame is None:
                return False
            _, cy = get_tap_point(el)
            if _footer_key(el) in footer_items:
                # A tab is on the bar, not under it: the target may be one
                # (CodeRabbit on #712).
                return cy <= screen_height - self._HOME_INDICATOR_INSET
            if not (el.frame["y"] >= top_safe and cy <= bottom_safe):
                return False
            if el.web_page and not pushed:
                # A Safari page element near the chrome is in view only inside
                # the page's viewport, which only the page knows: otherwise the
                # sweep stops on one the tap then refuses, and scroll_to_element
                # calls in view what tap_element calls covered.
                cached = self._ui_cache.get(resolved)
                tree = (cached[0] if cached and time.time() - cached[1] <= _TREE_FRESH_S
                        else None) or await self._current_tree(resolved)
                side = _safari_side(el, cy, tree or [])
                if side is not None:
                    viewport = await self._safari_viewport(resolved)
                    if viewport is not None:
                        page_view = viewport
                    if viewport is not None and _outside_viewport(side, cy, viewport):
                        _note(f"  on the page but under Safari's chrome (viewport "
                              f"{viewport[0]:.0f}-{viewport[1]:.0f}, y={cy:.0f})")
                        return False
            return True

        async def _swipe(y1: float, y2: float) -> None:
            # Held at the end so the list stops where the finger does. Without
            # it every swipe flung the list 1020pt on iOS 18.6 -- more than the
            # visible area -- so a row could land under the nav bar after one
            # swipe and be out of the tree after the next, and the sweep hunted
            # past it for 105s. Measured with the hold: the drag distance, and
            # at rest on release.
            # A backend whose fast drag overshoots names its own speed (#678).
            own = _sweep_drag(backend)
            duration = abs(y1 - y2) / own[0] if own else 0.3
            hold = own[1] if own else self._SWIPE_HOLD_S
            if getattr(backend, "TOOL_NAME", "") == "wda":
                # WDA's drag stops where the finger does, so it never needed
                # the hold, and ignored it; a hold there is now a different
                # drag at a different speed (#769). As it always was.
                hold = 0.0
            await backend.swipe(resolved, mid_x, y1, mid_x, y2, duration, hold=hold)
            self._invalidate_ui_cache(resolved)

        #: Through WDA, the list's scroll container, looked up the first time a
        #: drag seems not to have moved anything: (element id, depth), False
        #: when there is none or it stopped working, None before the lookup.
        container: tuple[str, int] | bool | None = None

        async def _scroll_instead(y1: float, y2: float) -> bool | None:
            """Redo a drag that seems to have moved nothing as an element scroll.

            Through WDA only (#475). Measured on a simulator and an iPhone 11:
            the app ignored up to half of WDA's drags -- which drags depended on
            the list, the gap between them and where the drag ended, so no wait
            avoided it everywhere -- and a dropped drag reads exactly like the
            end of the list. WDA's element scroll was never dropped, returned at
            rest and travelled the same every time, at 1.5-2x a drag's cost. So
            drags do the work and the scroll settles each doubt: if it moves
            nothing either, the end really has been reached.

            True when the scroll ran, so that whatever the next read says can
            be believed; False when there is no container to scroll, and the
            sweep falls back on asking twice; None when the scroll failed in a
            way that may still have scrolled -- the screen is read again before
            anything else is sent, or a drag on top of it could carry a row
            past (#478 review).
            """
            nonlocal container, swipes
            if container is None:
                from server.device.ios.wda_client import SNAPSHOT_MAX_DEPTH

                depths = tuple(dict.fromkeys(
                    d for d in (snapshot_depth, SNAPSHOT_MAX_DEPTH) if d is not None))
                found = await self.wda_client.find_scroll_container(
                    resolved, depths, point=(mid_x, (y_far + y_near) / 2),
                )
                container = found or False
                _note(f"  scroll container: {found or 'none found'}")
            if container is False:
                return False
            element_id, depth = container
            swipes += 1
            direction = "down" if y1 > y2 else "up"
            # A full step is the measured 0.75; a shorter move toward a located
            # target, proportionally less.
            distance = min(1.0, max(0.05, self._WDA_SCROLL_DISTANCE * abs(y1 - y2) / step))
            _note(f"swipe {swipes}/{total_budget} element scroll ({direction}) {distance:.2f}")
            try:
                # WDA looks the container up again at the session depth.
                await self.wda_client._set_snapshot_depth(resolved, depth)
                await self.wda_client.scroll_element(resolved, element_id, direction, distance)
            except DeviceError as exc:
                container = False
                _note(f"  element scroll failed ({exc}); trusting drags from here")
                return None
            finally:
                self._invalidate_ui_cache(resolved)
            return True

        sweep_trace: list[str] = []
        sweep_started = time.perf_counter()
        swipes = 0
        down_swipes = 0
        if report is not None:
            # Seeded now, not on the way out: every exit from the sweep -- found,
            # gave up, deadline, exception -- has to leave the caller able to say
            # what happened to the screen, and only the ones someone remembered
            # would if this were written at the return.
            report["swipes"] = 0
            report["moved"] = False
        down_budget = max_swipes * 2 * budget_scale
        total_budget = max_swipes * 3 * budget_scale
        # Set before the cold lookup, not at the loop, so that lookup falls
        # inside the budget: it is cheap on a simulator and is not on a physical
        # device, where a single /source read has been measured at 10.7s.
        #
        # The screen-dimension reads above run *before* this and are not
        # covered. Said plainly because an earlier version of this comment
        # claimed otherwise.
        deadline_budget = (
            self._SCROLL_DEADLINE_S if deadline_s is None else deadline_s
        )
        deadline = sweep_started + deadline_budget

        def _note(event: str) -> None:
            sweep_trace.append(f"{time.perf_counter() - sweep_started:7.2f}s {event}")
            if report is not None:
                report["swipes"] = swipes

        def _finish(element: UIElement) -> UIElement:
            """Return a found element, and say how it was found if it was slow.

            The trace used to be emitted only on the way out of a failure, which
            left the worst diagnosable case silent: a sweep that succeeds and
            takes five times as long as usual logs nothing at all, so the reason
            has to be reconstructed from scattered [PERF] lines afterwards.
            Measured on iOS 18.6 -- the same test passed in 24s, 24s and 113s,
            and only the settle timeouts in between explained the third.

            Threshold is a quarter of the deadline rather than a constant, so it
            scales if the budget is ever retuned instead of becoming a number
            nobody revisits.
            """
            elapsed = time.perf_counter() - sweep_started
            if elapsed >= deadline_budget / 4:
                _note(f"FOUND, but slowly: {elapsed:.1f}s")
                logger.info(
                    "ios scroll-to-element: found %s after %d swipe(s) in %.1fs "
                    "— slower than expected\n  %s",
                    identifier or label, swipes, elapsed,
                    "\n  ".join(sweep_trace),
                )
            return element

        def _give_up(reason: str) -> None:
            """Log the whole sweep at the point it fails, and say why.

            One block rather than N lines: the interesting thing is the shape of
            the sweep -- how far each step travelled and what each read saw --
            and that only reads as a sequence.
            """
            _note(f"GIVING UP: {reason}")
            # swipes, not len(sweep_trace): the trace holds several lines per
            # swipe, so reporting its length reads as a step count several times
            # the real one and makes the budget look wrong.
            logger.info(
                "ios scroll-to-element: %s after %d swipe(s) in %.1fs, "
                "target %s\n  %s",
                reason, swipes, time.perf_counter() - sweep_started,
                identifier or label, "\n  ".join(sweep_trace),
            )

        _note(
            f"start: target={identifier or label!r} max_swipes={max_swipes} "
            f"budget={down_budget} down, {total_budget} in all "
            f"screen={screen_width:.0f}x{screen_height:.0f} "
            f"swipe y {y_far:.0f}->{y_near:.0f}"
        )

        def _toward(y: float, height: float = 0.0) -> tuple[float, float]:
            """A swipe that brings a located element's top to just below the
            top chrome, and no further than one step.

            A full step toward a located row can carry a tall one straight past
            the window it has to land in: a row of 400pt or more has a visible
            window shorter than the step, and the sweep oscillated around it.
            The ~10% a controlled swipe loses to touch slop is added back.
            """
            aim = _top_bound() + 20
            # A target too tall for that: its tap point, the centre, would rest
            # below where it is in view, and the sweep swung between two
            # positions both out of view until its budget ran out (CodeRabbit
            # on #856). Its top is aimed high enough to keep the centre in view.
            aim = max(top_safe, min(aim, _centre_bound() - 10 - height / 2))
            distance = min(max(abs(y - aim) / 0.9, 80.0), step)
            # Where its top may rest and be in view. The 80 pt minimum can
            # carry a target clean across a band narrower than that, and back
            # on the next swipe: a 1350 pt target at 100, with the band 50-95
            # in a page from 180, went to 28 and back to 100 until the budget
            # ran out (CodeRabbit on #856). Short of the band's far edge, it
            # is aimed at the middle instead.
            lo = top_safe if page_view is None else max(
                top_safe, page_view[0] + _SAFARI_SLOP_ABOVE - height / 2)
            hi = _centre_bound() - height / 2
            if lo < hi:
                up = y >= aim
                rest = y - 0.9 * distance if up else y + 0.9 * distance
                if (up and rest < lo) or (not up and rest > hi):
                    # A target outside the band, so its middle is the way
                    # the swipe was already going.
                    distance = min(max(abs(y - (lo + hi) / 2) / 0.9, 20.0), step)
            if y >= aim:
                return y_far, y_far - distance
            return y_near, y_near + distance

        async def _sweep() -> UIElement | None:
            nonlocal swipes, down_swipes
            # tap_element has just run the identical filtered query and found
            # nothing, so repeating it here spends a lookup re-learning what
            # the caller already knows. scroll_to_element calls in cold with no
            # prior read, so it still needs this check.
            if time.perf_counter() >= deadline:
                _give_up("deadline reached before the first lookup")
                return None
            el = None if target_known_absent else await _fetch(probe=True)
            if el is not None and await _visible(el):
                return _finish(el)
            if via_wda and deepen:
                # Where the opening lookup -- this one, or tap_element's own --
                # had to look: deep only for a target found only deep, both for
                # one found at neither, and the action depth alone when the
                # deeper look did not run (found shallow, or a dense screen) or
                # timed out.
                from server.device.ios.wda_client import SNAPSHOT_MAX_DEPTH

                if _DEEPEN_TRIED.get() and not _DEEP_TIMED_OUT.get():
                    target_depths[:] = (
                        [SNAPSHOT_MAX_DEPTH] if _DEEPENED.get() is not None
                        else [snapshot_depth, SNAPSHOT_MAX_DEPTH]
                    )
                    _note(f"  looking for the target at depth {target_depths}")

            # The baseline the first swipe is compared against, and the read
            # that tells whether the sweep can skip probing.
            #
            # Skipping it is only sound for a target the static tree can see.
            # If the cold lookup located the target and a plain read cannot, the
            # target is probe-only (a tab-bar or nav-bar item), and a sweep that
            # stops probing loses it after the first swipe and hunts for
            # something no swiping reveals. Measured in review: 30 swipes and 31
            # reads where main gave up after 2. So that target keeps probing; it
            # then stays located, does not move -- chrome does not scroll -- and
            # the stall check ends the sweep after two swipes, which is the
            # right answer for an element scrolling cannot bring into view.
            sweep_probe = False
            plain, last_fingerprint = await _read(probe=False)
            if el is not None and plain is None:
                sweep_probe = True
                _note("  target is probe-only; the sweep will keep probing")
            elif plain is not None:
                el = plain
                if await _visible(el):
                    return _finish(el)

            going_down = True
            # Which way an indexed row lies, from the rows on screen (#664): a
            # blind sweep goes down first, and from row 150 back to row 3 that
            # cost five swipes to the bottom before the 16 up -- past the
            # deadline at a pushed read's ~5.8 s a step.
            toward = _index_direction(identifier, last_fingerprint)
            if toward is not None:
                going_down = toward
                _note(f"  {identifier} is {'below' if toward else 'above'} the "
                      f"numbered rows on screen; sweeping {'down' if toward else 'up'} first")
            went_down = going_down
            moved_at_all = False
            last_cy: float | None = None
            stalls = 0
            # Through WDA, "nothing moved" is believed once an element scroll
            # says so too, or on a second drag where there is no container: a
            # dropped drag says it as well (see _scroll_instead), and taking it
            # for the end of the list turned the sweep round part way down.
            unmoved = 0

            while True:
                if via_wda and blind_frames >= 2:
                    _give_up(
                        "two screenshots in a row failed, so whether the list "
                        "moves cannot be seen"
                    )
                    return None
                if via_wda and not target_depths:
                    _give_up("the target can only be looked for deeper, and that query timed out")
                    return None
                if el is not None and el.frame is None:
                    # Matched, but with nowhere to be: no swipe changes that,
                    # and sweeping on spent the whole budget finding it out.
                    _give_up("the target has no frame, so no swipe can bring it into view")
                    return None
                if el is not None and el.frame["height"] / 2 >= bottom_safe - top_safe:
                    # _visible needs the top below the chrome and the centre
                    # above the home indicator, which an element this tall can
                    # never satisfy at once; the sweep swung around it until
                    # the budget ran out.
                    _give_up(
                        f"the target is {el.frame['height']:.0f}pt tall, too tall "
                        "to be brought fully into view"
                    )
                    return None
                if time.perf_counter() >= deadline:
                    _give_up(
                        f"deadline of {deadline - sweep_started:.0f}s reached "
                        f"after {swipes} swipe(s)"
                    )
                    return None
                if swipes >= total_budget:
                    _give_up(f"budget of {total_budget} swipes exhausted")
                    return None

                if safari_no_room is not None:
                    _give_up(
                        f"Safari's bars leave too little of the page to drag on "
                        f"(the top bar ends at y={safari_no_room[0]:.0f}, the bottom "
                        f"bar starts at y={safari_no_room[1]:.0f})"
                    )
                    return None
                if el is not None:
                    # Located but off-screen: swipe toward it, by as much as it
                    # needs. Direction mirrors _visible's two out-of-view cases.
                    _, cy = get_tap_point(el)
                    going_down = el.frame["y"] >= top_safe
                    # End-of-travel guard: frame stopped moving across swipes.
                    if last_cy is not None and abs(cy - last_cy) < 2:
                        stalls += 1
                        if stalls >= 2:
                            _give_up(f"container won't scroll further (cy={cy:.0f})")
                            return None
                    else:
                        stalls = 0
                    last_cy = cy
                    y1, y2 = _toward(el.frame["y"], el.frame["height"])
                    kind = "toward target"
                else:
                    # Not located: sweep blind. If the target was located and
                    # then lost, `going_down` still says which way it was, and
                    # the sweep carries on that way rather than restarting
                    # downward -- the restart is how a 105s sweep kept swiping
                    # away from a row it had seen above it.
                    last_cy = None
                    stalls = 0
                    if going_down and down_swipes >= down_budget:
                        going_down = False
                        _note("  downward budget spent; sweeping up")
                    y1, y2 = (y_far, y_near) if going_down else (y_near, y_far)
                    kind = "blind"

                swipes += 1
                if y1 > y2:
                    # Downward travel on its own count: after an upward start
                    # that turned back at the top, the way down still gets its
                    # whole budget (CodeRabbit on #704).
                    down_swipes += 1
                _note(
                    f"swipe {swipes}/{total_budget} {kind} "
                    f"({'down' if y1 > y2 else 'up'}) {y1:.0f}->{y2:.0f}"
                )
                await _swipe(y1, y2)

                el, fingerprint = await _read_at_rest(sweep_probe)
                moved = _moved(last_fingerprint, fingerprint)
                trusted = False
                if (via_wda and not moved and swipes < total_budget
                        and time.perf_counter() < deadline):
                    redone = await _scroll_instead(y1, y2)
                    if redone is not False:
                        # Read again either way; a failed scroll that may have
                        # run is looked at, not trusted (#478 review).
                        trusted = redone is True
                        el, fingerprint = await _read_at_rest(sweep_probe)
                        moved = _moved(last_fingerprint, fingerprint)
                        if moved:
                            _note("  the drag was dropped; the element scroll moved it")
                last_fingerprint = fingerprint
                # Here, not in the one branch that used to set it. `moved` is
                # computed on every iteration and was only recorded when the
                # target was still absent, so a sweep that located the target
                # and kept scrolling toward it reported "nothing moved" --
                # measured at 3 swipes and 150pt of travel, reported
                # `{'swipes': 3, 'moved': False}`. Telling a caller the screen
                # did not move when it did is worse than saying nothing.
                if report is not None and moved:
                    report["moved"] = True

                if el is not None and await _visible(el):
                    _note("  found, at rest and visible — returning")
                    return _finish(el)
                if el is not None:
                    _note(
                        f"  found but not visible (y={el.frame['y']:.0f} "
                        f"top_safe={top_safe:.0f})" if el.frame
                        else "  found, but it has no frame"
                    )
                    continue

                if moved:
                    moved_at_all = True
                    unmoved = 0
                    _note("  not in tree")
                    continue

                unmoved += 1
                if via_wda and not trusted and unmoved < 2:
                    # No container to settle it: ask a second time instead.
                    _note("  not in tree, and nothing moved; swiping again to be sure")
                    continue
                unmoved = 0

                # A swipe that changed nothing: that end of the list is reached.
                if going_down:
                    going_down = False
                    _note("  not in tree, and nothing moved: at the bottom; sweeping up")
                    continue
                if not went_down:
                    # Up first, on the rows' numbering, and not there: an app's
                    # numbering need not run down the list, so the rest of it
                    # is swept too, as a blind sweep would have.
                    going_down = went_down = True
                    _note("  not in tree, and nothing moved: at the top; sweeping down")
                    continue
                _give_up(
                    "reached the top without finding it" if moved_at_all
                    else "screen unchanged after a swipe — nothing scrollable"
                )
                return None

        result: UIElement | None = None
        try:
            result = await _sweep()
            return result
        except BaseException as exc:
            # A read or a swipe failing mid-sweep, or the caller cancelling,
            # used to take the trace of every step before it down with it.
            _give_up(f"stopped by {type(exc).__name__}: {exc!r}")
            raise
        finally:
            if via_wda and snapshot_depth is not None:
                if result is not None and found_depth is None and _DEEPENED.get() is not None:
                    # Found by the opening lookup's deeper query.
                    from server.device.ios.wda_client import SNAPSHOT_MAX_DEPTH

                    found_depth = SNAPSHOT_MAX_DEPTH
                deep_hit = result is not None and found_depth not in (None, snapshot_depth)
                if result is not None:
                    _DEEPENED.set(found_depth if deep_hit else None)
                try:
                    # A deep hit stays at its depth while the caller still uses
                    # the element -- tap_element's value, reachability and
                    # stability checks look it up again at the session depth
                    # -- and the caller puts the shallow depth back (#475
                    # review, finding 1; the rule #474 set for the lookup).
                    # Anything else goes back now: the next read that sets no
                    # depth inherits whatever is left.
                    await self.wda_client._set_snapshot_depth(
                        resolved, found_depth if deep_hit else snapshot_depth,
                    )
                except DeviceError as exc:
                    # Never in place of the sweep's own answer or error: a
                    # swipe that may have run must still be reported as such.
                    logger.warning(
                        "ios scroll-to-element: could not set the WDA depth after "
                        "the sweep on %s: %s", resolved[:8], exc,
                    )

    async def _deeper_query(
        self, resolved: str, shallow_depth: int | None, shallow_elapsed: float,
        *, label: str | None = None, label_contains: str | None = None,
        label_prefix: str | None = None, identifier: str | None = None,
        element_type: str | None = None,
    ) -> tuple[list[UIElement], float | None]:
        """After a miss at the shallow action depth, one bounded query at the full
        depth (#470). Returns (elements, elapsed); elapsed is None when it did
        not run.

        A query, never /source: a timed-out /source restarts the runner. It runs
        only after a quick shallow look, has its own short timeout, and is never
        re-sent -- each of those a defect the first version had (#470 review).

        A hit leaves the session at the full depth: `tap_element`'s reachability
        check re-queries the element (`is_hittable`) at the session's depth and
        must find it where it was found. The caller puts the shallow depth back
        when it is done with the element -- left at 25, the next query that sets
        no depth of its own (the sweep's Application query) walked the full tree
        (#470 review). A miss puts the shallow depth back here.
        """
        from server.device.ios.wda_client import SNAPSHOT_MAX_DEPTH

        if shallow_depth is None or shallow_depth >= SNAPSHOT_MAX_DEPTH:
            return [], None
        if shallow_elapsed >= DEEPEN_MAX_SHALLOW_SECONDS:
            logger.info(
                "[WDA DIRECT] miss at snapshot_depth=%d took %.1fs; a dense screen, "
                "not looking deeper on %s", shallow_depth, shallow_elapsed, resolved[:8],
            )
            return [], None
        _DEEPEN_TRIED.set(True)
        await self.wda_client._set_snapshot_depth(resolved, SNAPSHOT_MAX_DEPTH)
        deep, elapsed = await self._wda_direct_query(
            resolved, label=label, label_contains=label_contains,
            label_prefix=label_prefix, identifier=identifier, element_type=element_type,
            timeout=DEEP_QUERY_TIMEOUT, no_resend=True,
        )
        logger.info(
            "[WDA DIRECT] miss at snapshot_depth=%d; at %d: %d result(s) in %.1fs on %s",
            shallow_depth, SNAPSHOT_MAX_DEPTH, len(deep), elapsed, resolved[:8],
        )
        if deep:
            _DEEPENED.set(SNAPSHOT_MAX_DEPTH)
            return deep, elapsed
        await self.wda_client._set_snapshot_depth(resolved, shallow_depth)
        return [], elapsed

    async def _done_with_deep_element(self, resolved: str, shallow_depth: int | None) -> None:
        """Put the shallow depth back after a deep hit has been used (#470 review)."""
        if _DEEPENED.get() is not None and shallow_depth is not None:
            await self.wda_client._set_snapshot_depth(resolved, shallow_depth)

    async def _wda_direct_query(
        self,
        udid: str,
        label: str | None = None,
        label_contains: str | None = None,
        label_prefix: str | None = None,
        identifier: str | None = None,
        element_type: str | None = None,
        timeout: float | None = None,
        no_resend: bool = False,
    ) -> tuple[list[UIElement], float]:
        """Query WDA directly for specific elements without fetching the full tree.

        Translates label/identifier/type into WDA locator strategies:
        - identifier only → 'accessibility id' (fastest, exact match)
        - label only → 'predicate string' with label ==[c] (case-insensitive)
        - label_contains → 'predicate string' with label CONTAINS[c]
        - label_prefix → 'predicate string' with label BEGINSWITH[c]
        - combined filters → 'predicate string' with AND clauses

        Returns (parsed UIElement objects, elapsed seconds). Empty list on no match or error.
        """
        def _escape(val: str) -> str:
            """Escape single quotes for NSPredicate string literals."""
            return val.replace("'", "\\'")

        # Every type that could stand for `element_type` on this backend, not
        # just its own spelling: the caller's `find_element` applies the real
        # rule afterwards, and a narrower query here would hide a `Button` from
        # a caller asking for the `RadioButton` it is on the other backend.
        # Sorted so the predicate, which is logged, is stable.
        xcui_types = (
            [f"XCUIElementType{t}" for t in related_type_names(element_type)]
            if element_type else []
        )

        any_label = label or label_contains or label_prefix

        # Choose the most efficient WDA locator strategy
        if identifier and not any_label and not xcui_types:
            # Fastest: direct accessibility id lookup
            using = "accessibility id"
            value = identifier
        else:
            # Build NSPredicate string
            clauses: list[str] = []
            if identifier:
                clauses.append(f"name == '{_escape(identifier)}'")
            if label:
                clauses.append(f"label ==[c] '{_escape(label)}'")
            elif label_contains:
                clauses.append(f"label CONTAINS[c] '{_escape(label_contains)}'")
            elif label_prefix:
                clauses.append(f"label BEGINSWITH[c] '{_escape(label_prefix)}'")
            if len(xcui_types) == 1:
                clauses.append(f"type == '{xcui_types[0]}'")
            elif xcui_types:
                listed = ", ".join(f"'{t}'" for t in xcui_types)
                clauses.append(f"type IN {{{listed}}}")

            if not clauses:
                return [], 0.0

            using = "predicate string"
            value = " AND ".join(clauses)

        logger.info("[WDA DIRECT] %s=%s on %s", using, value, udid[:8])
        start = time.perf_counter()
        # Only the deeper look sets these; an ordinary query keeps its call.
        bounded = ({"timeout": timeout, "no_resend": True} if no_resend else {})
        from server.device.ios.wda_client import QueryTimedOut
        try:
            raw = await self.wda_client.find_elements_by_query(udid, using, value, **bounded)
        except QueryTimedOut:
            _DEEP_TIMED_OUT.set(True)
            return [], time.perf_counter() - start
        elapsed = time.perf_counter() - start
        elements = parse_elements(_with_queried_identifier(raw, identifier))

        # If accessibility id returned nothing, retry with predicate string —
        # but only if the first query was fast (<2s). On dense screens, WDA
        # queries are uniformly slow so retrying just wastes time.
        if (not elements and using == "accessibility id"
                and identifier and elapsed < 2.0):
            pred_value = f"name == '{_escape(identifier)}'"
            logger.info(
                "[WDA DIRECT] retrying with predicate string=%s on %s",
                pred_value, udid[:8],
            )
            try:
                raw = await self.wda_client.find_elements_by_query(
                    udid, "predicate string", pred_value, **bounded,
                )
            except QueryTimedOut:
                _DEEP_TIMED_OUT.set(True)
                return [], time.perf_counter() - start
            elements = parse_elements(_with_queried_identifier(raw, identifier))
            if no_resend:
                # The bounded caller judges the cost from this; count the retry.
                elapsed = time.perf_counter() - start
        elif not elements and elapsed >= 2.0:
            logger.info(
                "[WDA DIRECT] skipping predicate retry "
                "(first query took %.1fs) on %s", elapsed, udid[:8],
            )

        return elements, elapsed

    # How long web elements stay usable without being re-read. Generous, because
    # correctness does not rest on it: a tap against a stale overlay is caught by
    # the probe in tap_element, so the TTL only bounds how long a page that
    # changed underneath us keeps offering elements that will then be refused.
    _WEB_OVERLAY_TTL = 60.0

    def _merge_web_overlay(
        self,
        udid: str,
        elements: list[UIElement],
        *,
        filter_label: str | None = None,
        filter_identifier: str | None = None,
        filter_type: str | None = None,
    ) -> list[UIElement]:
        """Append web elements to a native element list."""
        entry = self._web_overlay.get(udid)
        if entry is None:
            return elements
        web, stored_at = entry
        if time.time() - stored_at > self._WEB_OVERLAY_TTL:
            self._web_overlay.pop(udid, None)
            return elements

        if filter_label or filter_identifier or filter_type:
            web = find_element(web, label=filter_label, identifier=filter_identifier,
                               element_type=filter_type, prefilter=True)
        if not web:
            return elements

        # A web element whose frame the native tree already reports is the same
        # thing seen twice, and a duplicate would make tap_element ambiguous.
        seen = {frame_key(e.frame) for e in elements if e.frame}
        merged = list(elements)
        for element in web:
            key = frame_key(element.frame)
            if key is None or key in seen or _natively_there(element, elements):
                continue
            seen.add(key)
            merged.append(element)
        return merged

    def _store_web_overlay(self, udid: str, web_elements: list[dict]) -> None:
        """Keep web content addressable by later UI reads."""
        parsed: list[UIElement] = []
        for element in web_elements:
            attrs = {
                key: str(value)
                for key, value in (
                    ("source", element.get("source")),
                    ("dom_id", element.get("dom_id")),
                    ("page_id", element.get("page_id")),
                    ("href", element.get("href")),
                    ("tag", element.get("tag")),
                )
                if value is not None
            }
            parsed.append(UIElement(
                type=element.get("type") or "Other",
                label=element.get("AXLabel") or "",
                # Carried, not dropped: clear_text sizes its work from the
                # value, and a web field reporting None reads as already empty.
                value=element.get("value"),
                # A DOM id is not an accessibility identifier and must not
                # masquerade as one: it never appears in the native tree, so
                # letting it match `identifier=` would make a web-only lookup
                # look like an ordinary one.
                identifier=None,
                frame=element.get("frame"),
                enabled=True,
                extra_attrs=attrs or None,
            ))
        if parsed:
            self._web_overlay[udid] = (parsed, time.time())
        else:
            self._web_overlay.pop(udid, None)

    @staticmethod
    def _encloses(outer: dict | None, inner: dict | None) -> bool:
        """Whether `outer` strictly contains `inner`.

        Strictly: two frames of the same size say nothing about nesting, and
        accepting them would let an element swapped in at the same coordinates
        pass as the one that used to be there -- which is the staleness this
        check exists to catch.
        """
        if not outer or not inner:
            return False
        outer_area = outer.get("width", 0) * outer.get("height", 0)
        inner_area = inner.get("width", 0) * inner.get("height", 0)
        if outer_area <= inner_area:
            return False
        return (
            outer.get("x", 0) <= inner.get("x", 0)
            and outer.get("y", 0) <= inner.get("y", 0)
            and outer.get("x", 0) + outer.get("width", 0)
            >= inner.get("x", 0) + inner.get("width", 0)
            and outer.get("y", 0) + outer.get("height", 0)
            >= inner.get("y", 0) + inner.get("height", 0)
        )

    async def _web_element_still_there(self, udid: str, element: UIElement) -> bool:
        """One probe, before tapping something the tree cannot see.

        The overlay records where a page's elements were when it was read. If the
        page has scrolled, navigated or been covered since, those coordinates now
        belong to something else -- and a tap would land on it silently. Paying
        ~93ms to be told otherwise is the difference between a wrong action and
        an honest error.
        """
        from server.device.web.web_content import _texts_correspond, normalise
        from server.device.web.web_probing import hit_contains

        frame = element.frame or {}
        x = frame.get("x", 0) + frame.get("width", 0) / 2
        y = frame.get("y", 0) + frame.get("height", 0) / 2
        # The push's hit-test on a phone it reads (#708): there the UI backend
        # is WDA, which has no point lookup, and every web tap read as stale.
        reader = self._device_tree_reader(udid) or self._ui_backend(udid)
        try:
            hit = await reader.describe_point(udid, x, y)
        except Exception:
            logger.debug("web element verification probe failed", exc_info=True)
            return False
        if not hit or not hit_contains(hit.get("frame"), x, y):
            return False
        label = normalise(hit.get("AXLabel"))
        # An unlabelled control (an icon-only button) cannot be confirmed by
        # text; landing inside the expected frame is all the evidence there is.
        if not element.label:
            return True
        if _texts_correspond(label, normalise(element.label)):
            return True
        # Accessibility flattens nesting the DOM keeps: an emoji <span> inside a
        # link is reported as the link, and a form control is named by its
        # <label>. When the element answering encloses the one asked for, a tap
        # here still activates what the caller meant, so the differing name is
        # not evidence of staleness.
        return self._encloses(hit.get("frame"), frame)

    async def get_ui_elements(
        self,
        udid: str | None = None,
        use_cache: bool = True,
        filter_label: str | None = None,
        filter_identifier: str | None = None,
        filter_type: str | None = None,
        snapshot_depth: int | None = None,
        source_timeout: float | None = None,
        mode: str | None = None,
        probe_containers: bool = True,
        deepen_on_miss: bool = False,
        whole_screen: bool = False,
        lookup: bool = False,
        web_pages: bool = False,
    ) -> tuple[list[UIElement], str]:
        """Native UI elements, plus any web content read by get_web_content.

        `whole_screen` marks a read made to show a caller the screen --
        `get_ui_tree`, `get_screen_summary` -- and `lookup` one made to find an
        element for `tap_element`, `wait_for_element` or `get_element_state`.
        A physical iPhone may serve either from its tree push (#664), unless
        the caller named a WDA depth. Every other read an action makes leaves
        both False and stays with WDA.

        The merge happens here rather than in the cache so every consumer --
        tap_element, screen summaries, landmark matching, annotated screenshots
        -- sees web elements, while the cached tree stays purely native.
        """
        elements, resolved = await self._native_ui_elements(
            udid, use_cache, filter_label, filter_identifier, filter_type,
            snapshot_depth, source_timeout, mode,
            probe_containers=probe_containers, deepen_on_miss=deepen_on_miss,
            whole_screen=whole_screen, lookup=lookup, web_pages=web_pages,
        )
        # Not on a CoreDevice read: the push holds only what is on screen, and
        # marking asks WDA for the viewport, which would start it for nothing.
        if (self._served_by_wda(resolved)
                and _READ_BY.get() != self.coredevice_ax.TOOL_NAME):
            await self._mark_on_screen(resolved, elements)
        return self._merge_web_overlay(
            resolved, elements,
            filter_label=filter_label, filter_identifier=filter_identifier,
            filter_type=filter_type,
        ), resolved

    async def _native_ui_elements(
        self,
        udid: str | None = None,
        use_cache: bool = True,
        filter_label: str | None = None,
        filter_identifier: str | None = None,
        filter_type: str | None = None,
        snapshot_depth: int | None = None,
        source_timeout: float | None = None,
        mode: str | None = None,
        probe_containers: bool = True,
        deepen_on_miss: bool = False,
        whole_screen: bool = False,
        lookup: bool = False,
        web_pages: bool = False,
    ) -> tuple[list[UIElement], str]:
        """Get UI accessibility elements with TTL-based caching and optional filtering.

        `deepen_on_miss`: through WDA, when a filtered query at the shallow action
        depth finds nothing, query once more at the full depth before falling
        back (#470). For reads whose depth the caller did not choose.

        Returns (elements, resolved_udid).
        Requires idb to be installed.

        Args:
            udid: Device UDID (auto-resolves if None)
            use_cache: If False, bypass cache and force fresh fetch (default True)
            filter_label: Only parse elements with this label (performance optimization)
            filter_identifier: Only parse elements with this identifier (performance optimization)
            filter_type: Only parse elements with this type (performance optimization)

        Performance note: Filters are applied during parsing, not after. On screens with
        hundreds of elements (e.g., map with 400+ pins), this can be 100x faster than
        parsing everything and filtering afterwards.

        Cache TTL: 300ms (configurable via self._cache_ttl)
        Cache is invalidated on mutation operations (tap, swipe, type, launch).
        Filtered results are NOT cached (only full tree is cached).
        """
        has_filters = filter_label or filter_identifier or filter_type

        resolved = await self.resolve_udid(udid)
        now = time.time()
        # Cleared first, so a cache hit or a backend that never probes reads as
        # nothing skipped, not as an earlier read's count (#196).
        SKIPPED_CONTAINERS.set(None)
        FILL_REPORT.set(None)
        WEB_REPORT.set(None)

        # Bypass cache when snapshot_depth is provided (different depth = different tree shape)
        if snapshot_depth is not None:
            use_cache = False
        # Asked for the web pass (#817): a cached tree may be one made without it.
        if web_pages:
            use_cache = False

        # Check cache (unless explicitly bypassed)
        # Strategy: Use cached full tree, then filter in memory (fast)
        # What a pushed tree may answer (#664): a whole-screen read, or a
        # lookup -- which filters it by its own rule, since its rows carry
        # merged labels. Any other read an action makes, or a flat one, would
        # match differently from the WDA read it stands in for, and stays
        # with WDA (CodeRabbit on #668).
        pushable = mode is None and ((whole_screen and not has_filters) or lookup)
        cached_by = self._ui_cache_backend.get(resolved)
        if (use_cache and resolved in self._ui_cache
                and not (cached_by == self.coredevice_ax.TOOL_NAME and not pushable)):
            cached_elements, cached_time = self._ui_cache[resolved]
            age = now - cached_time
            if age < self._cache_ttl:
                self._cache_hits += 1
                # A hit reports the backend that made the tree, not whichever
                # read happened last.
                if cached_by:
                    self._last_read_backend[resolved] = cached_by
                _READ_BY.set(cached_by)
                FILL_REPORT.set(self._ui_cache_fill.get(resolved))
                WEB_REPORT.set(self._ui_cache_web.get(resolved))
                if unfilled := fill_incomplete_note(FILL_REPORT.get()):
                    _READ_NOTE.set(_joined(_READ_NOTE.get(), unfilled))

                # If filters provided, apply them to cached elements (in-memory filtering is fast)
                if has_filters:
                    filtered = find_element(cached_elements, label=filter_label,
                                          identifier=filter_identifier, element_type=filter_type,
                                          prefilter=True,
                                          merged_labels=cached_by == self.coredevice_ax.TOOL_NAME)
                    return filtered, resolved

                return cached_elements, resolved

        # The tree push serves only the reads asked for by name, `whole_screen`
        # and `lookup`: inferring them from "no filter" let the text actions'
        # target lookups through (CodeRabbit on #668). A WDA depth or flat mode
        # is a request for WDA's own read.
        reader = (self._device_tree_reader(resolved)
                  if pushable and snapshot_depth is None else None)

        # The push is read first, ahead of WDA's filtered query, so a read it
        # cannot make takes the path any WDA lookup takes -- the filtered
        # query and its deeper look on a miss -- not a /source after it that
        # never looks deeper (CodeRabbit on #672).
        pushed_raw = None
        bare: BareAppTree | None = None
        if reader is not None:
            self._last_read_backend[resolved] = reader.TOOL_NAME
            if overruled := self._wda_overruled():
                _READ_NOTE.set(
                    "iPhone control is set to WDA, but WebDriverAgent cannot run "
                    f"here ({overruled}), so this device is read without it. "
                    "`quern set-device-reader no-wda` makes that the setting.")
            failed: DeviceError | None = None
            notes = coredevice_ax.collect_notes()
            try:
                pushed_raw = await reader.describe_all(
                    resolved, snapshot_depth=None,
                    source_timeout=source_timeout, probe=probe_containers,
                )
            except DeviceError as caught:
                failed = caught
            # The push may have recovered the phone's accessibility daemon on
            # its own (#734): said on this answer, whether the read then
            # answered, fell back or failed -- added to any note already
            # there, never over it.
            said = " ".join(notes)
            if said and failed is None:
                _READ_NOTE.set(_joined(_READ_NOTE.get(), said))
            if isinstance(failed, (TurnNotTaken, ScreenTooBusy)):
                # Busy, not broken: the deadline ran out while another read of
                # this phone had its turn, or while the phone was still
                # describing a screen too big to finish in time. Read through
                # WDA, the first started WDA beside a healthy push for every
                # short read queued behind a long one -- the overlap #734
                # removed (review on #736) -- and the second started a WDA
                # that could not read the screen either, then looped
                # restarting it (#769).
                if said:
                    failed.args = (f"{failed} {said}",)
                raise failed
            if isinstance(failed, NoTunnelError):
                # No tunnel to the phone: WDA is reached through that tunnel
                # too, so falling back started a runner on the phone that
                # could not be reached, and answered "did not become
                # responsive" 9 s later instead of this.
                logger.warning("[coredevice] read of %s failed, not using WDA: %s",
                               resolved[:8], failed)
                if said:
                    failed.args = (f"{failed} {said}",)
                raise failed
            # A read the push cannot make is made through WDA, and `backend`
            # on the answer says which one served it -- where there is a WDA.
            # Where there is none (no Xcode, or none built), the answer says so
            # instead, and the device stays on the push (#664).
            no_wda = await self._no_wda_fallback(resolved) if failed is not None else None
            if failed is not None and no_wda is not None:
                if isinstance(failed, AppExitedDuringRead) and not lookup:
                    # Restarts said after the follow-up read too, which may make
                    # one of its own: it fills the same list (CodeRabbit on #735).
                    try:
                        pushed_raw = await self._push_after_a_crash(
                            reader, resolved, failed, no_wda, source_timeout,
                            probe_containers)
                    except DeviceError as again:
                        if notes:
                            again.args = (f"{again} {' '.join(notes)}",)
                        raise
                    if notes:
                        _READ_NOTE.set(_joined(_READ_NOTE.get(), " ".join(notes)))
                else:
                    if isinstance(failed, AppExitedDuringRead):
                        self._record_push_crash(resolved, failed.app)
                    message = (
                        f"{failed}. " + ("Nothing was looked up: the screen this lookup "
                                         "was for is gone. "
                                         if isinstance(failed, AppExitedDuringRead) else "")
                        + "There is no WebDriverAgent to read it through instead: "
                        f"{no_wda}. This device stays on the accessibility push; "
                        "read the screen again." + (f" {said}" if said else ""))
                    # A WDA stopped on purpose or busy keeps its own type, so
                    # its status (400, 503) survives the push's context
                    # (CodeRabbit on #773).
                    # Typed by the reason given: no-WDA mode only when that
                    # is what this says, not on a Mac with no WDA at all.
                    refusal = self.wda_client.auto_start_refusal(
                        resolved, message,
                        mode=no_wda == self.wda_client.no_auto_start_reason(resolved))
                    if refusal is not None:
                        raise refusal from failed
                    raise DeviceError(message, tool=self.coredevice_ax.TOOL_NAME) from failed
            elif failed is not None:
                e = failed
                logger.warning("[coredevice] read of %s failed, using WDA: %s",
                               resolved[:8], e)
                if isinstance(e, AppExitedDuringRead):
                    # Said on the answer, not only in the log: the screen the
                    # caller sees next is the one the crash left (#669).
                    self._record_push_crash(resolved, e.app)
                    if lookup:
                        # Not looked up on what the crash left: on SpringBoard
                        # a tap by label tapped an icon, and not_exists passed,
                        # each answering ok (#664 phase 2b review).
                        raise DeviceError(
                            f"{e}. Nothing was looked up: the screen this lookup was "
                            "for is gone. This device's screens will be read through "
                            "WDA until the server restarts; read the screen again "
                            "before acting." + (f" {said}" if said else ""),
                            tool=self.coredevice_ax.TOOL_NAME) from e
                    _READ_NOTE.set(
                        f"{e}. This read is WDA's, and this device's screens will be "
                        "read through WDA until the server restarts.")
                if isinstance(e, BareAppTree):
                    # Not a screen with nothing on it: WDA reads it instead,
                    # and the answer says why (#664).
                    bare = e
                    _READ_NOTE.set(f"{e}. This read is WDA's.")
                elif not isinstance(e, AppExitedDuringRead):
                    # Any other failure too (#734): a read WDA served, and a
                    # WDA it may have started, were said only in the log, so
                    # the answer looked like the push's with `backend` changed.
                    _READ_NOTE.set(
                        f"The accessibility push could not read this screen: {e}. "
                        "This read is WDA's.")
                if said:
                    _READ_NOTE.set(_joined(_READ_NOTE.get(), said))
                reader = None
                if lookup and snapshot_depth is None:
                    # A lookup asked for no depth because the push needs none;
                    # through WDA it takes the action depth, never the full
                    # walk that took 34.5 s on an iPhone 11 (F35).
                    snapshot_depth = self._read_depth(resolved, None)
                    use_cache = False

        # WDA direct query: physical device + filters + cache miss → query directly
        if has_filters and reader is None and self._served_by_wda(resolved):
            # Recorded here too: this path returns before the general one
            # below, so `backend` went on naming whatever served the last full
            # read -- `sim-bridge` on a simulator just put in WDA mode (#336).
            self._last_read_backend[resolved] = self.wda_client.TOOL_NAME
            _READ_BY.set(self.wda_client.TOOL_NAME)
            try:
                if snapshot_depth is not None:
                    # WDA's depth is a session setting: queries honour it too,
                    # and a deep one makes a query on a long list as slow as
                    # /source. Setting it is where a WDA that is not there
                    # fails, so it is inside what names the bare tree.
                    await self.wda_client._set_snapshot_depth(resolved, snapshot_depth)
                elements, query_elapsed = await self._wda_direct_query(
                    resolved, label=filter_label,
                    identifier=filter_identifier, element_type=filter_type,
                )
            except DeviceError as e:
                if bare is None:
                    raise
                raise _bare_and_wda_failed(bare, e) from e
            if elements:
                return elements, resolved
            if deepen_on_miss:
                deep, deep_elapsed = await self._deeper_query(
                    resolved, snapshot_depth, query_elapsed,
                    label=filter_label, identifier=filter_identifier,
                    element_type=filter_type,
                )
                if deep:
                    return deep, resolved
                slow = deep_elapsed is not None and deep_elapsed > SLOW_DEEP_MISS_SECONDS
                if slow or _DEEP_TIMED_OUT.get():
                    # A slow deep miss is a dense screen like a slow shallow
                    # one: no /source behind a runner still walking (#470 review).
                    return [], resolved
            # Direct query found nothing. If the query was slow (>3s), the screen
            # is too dense for any WDA query to work — skip /source to avoid a
            # 30s+ cascade of timeouts and WDA restarts.
            if query_elapsed > 3.0:
                logger.warning(
                    "[WDA DIRECT] query took %.1fs with 0 results "
                    "on %s — skipping /source fallback",
                    query_elapsed, resolved[:8],
                )
                return [], resolved
            logger.info(
                "[WDA DIRECT FALLBACK] No results for id=%s "
                "label=%s, trying /source",
                filter_identifier, filter_label,
            )

        # Cache miss or bypassed - fetch from idb
        self._cache_misses += 1

        # Wake Android screen before fetching UI tree (reliable via ADB)
        if self._is_android(resolved):
            await self._ensure_android_screen_on(resolved)

        backend = reader or self._ui_backend(resolved)
        # Recorded at the one moment it is authoritative: the read's own
        # selection. Capturing it before the call is stale if the periodic
        # refresh flips `_sim_bridge_ok` in between, and recomputing it when
        # the error is built is stale the other way. Only the read knows.
        self._last_read_backend[resolved] = getattr(
            backend, "TOOL_NAME", "unknown",
        )
        if pushed_raw is not None:
            raw = pushed_raw
        elif (mode == "flat" and hasattr(backend, "describe_all_flat")
              # sim-bridge's flat read is its nested one, which alone takes
              # the page search: a lookup's forced look must not lose it to
              # the flat path (CodeRabbit on #854).
              and not (web_pages and backend is self.sim_bridge)):
            raw = await backend.describe_all_flat(
                resolved, snapshot_depth=snapshot_depth,
                source_timeout=source_timeout,
            )
            use_cache = False  # flat mode returns different elements
        else:
            # Only sim-bridge adds web pages (#817); no other backend takes it.
            web = {"web_pages": True} if web_pages and backend is self.sim_bridge else {}
            try:
                raw = await backend.describe_all(
                    resolved, snapshot_depth=snapshot_depth,
                    source_timeout=source_timeout, probe=probe_containers, **web,
                )
            except DeviceError as e:
                if bare is None:
                    raise
                raise _bare_and_wda_failed(bare, e) from e

        # Who made it, after any fallback: a lookup's matches are read by it.
        pushed = reader is not None and backend is reader
        _READ_BY.set(getattr(backend, "TOOL_NAME", "unknown"))
        # A fill that stopped early changes what a miss means (#817), so it is
        # said on the answer, not only in the report.
        if unfilled := fill_incomplete_note(FILL_REPORT.get()):
            _READ_NOTE.set(_joined(_READ_NOTE.get(), unfilled))
        self._remember_screen(resolved, raw)
        # The app on screen, by name, whichever backend read it: what decides
        # whether the next whole-screen read may use the push (#669).
        if raw and isinstance(raw[0], dict) and raw[0].get("type") == "Application":
            self._last_app[resolved] = raw[0].get("AXLabel") or ""

        # Parse strategy:
        # - If filters AND will cache: parse full tree (for cache), then filter in memory
        # - If filters but won't cache (bypass): parse with filters to save time
        # - If no filters: parse full tree

        if has_filters and not use_cache and not pushed:
            # Bypassing cache - use filtered parsing for speed. Not for a pushed
            # tree, whose labels are matched by their own rule below.
            elements = parse_elements(raw, filter_label, filter_identifier, filter_type)
        else:
            # Parse full tree for caching
            elements = parse_elements(raw)

            # Stamped when the read COMPLETED, not when it started.
            #
            # `now` is taken at function entry, and describe_all takes ~1.8s on
            # a simulator — so entries stamped with it were born 1.8s old and
            # could never satisfy the 300ms TTL. The cache was effectively dead
            # on this path: a not-found did two full reads back to back, the
            # second of them for screen context, both ~1.8s.
            # Only a fully probed tree goes in. The key is the udid alone, so
            # an entry cannot say that probing was skipped -- and the sweep
            # reads with probe_containers=False, which omits the tab-bar and
            # nav-bar children only probing reveals. Storing that tree served
            # it to the next caller that asked for probing, inside the 300ms
            # TTL: tap_element builds screen context immediately after
            # scroll_to_element returns, which is exactly that window.
            # A read that skipped no container is the probed tree too (#196),
            # so it may go in; one that skipped some, or whose backend cannot
            # say, may not.
            if probe_containers or SKIPPED_CONTAINERS.get() == 0:
                self._ui_cache[resolved] = (elements, time.time())
                # This read's own backend: `_last_read_backend` is shared, and a
                # concurrent WDA lookup can rewrite it while this read awaits.
                self._ui_cache_backend[resolved] = getattr(backend, "TOOL_NAME", "unknown")
                if (report := FILL_REPORT.get()) is not None:
                    self._ui_cache_fill[resolved] = report
                else:
                    self._ui_cache_fill.pop(resolved, None)
                if (report := WEB_REPORT.get()) is not None:
                    self._ui_cache_web[resolved] = report
                else:
                    self._ui_cache_web.pop(resolved, None)

            # Apply filters in memory if needed
            if has_filters:
                elements = find_element(elements, label=filter_label,
                                      identifier=filter_identifier, element_type=filter_type,
                                      prefilter=True, merged_labels=pushed)

        return elements, resolved

    async def get_ui_elements_children_of(
        self,
        children_of: str,
        udid: str | None = None,
        snapshot_depth: int | None = None,
    ) -> tuple[list[UIElement], str]:
        """Get UI elements scoped to children of a specific parent.

        Uses the nested idb tree to find the parent by identifier or label,
        then returns its flattened descendants as parsed UIElements.
        """
        resolved = await self.resolve_udid(udid)
        # On a phone the accessibility push serves, from the push (#780), which
        # is flat: the elements inside the parent's frame, said on the answer.
        # Through WDA this read started WDA on every such phone, and the MCP's
        # own instructions recommend it.
        if snapshot_depth is None and self._device_tree_reader(resolved) is not None:
            elements, resolved = await self.get_ui_elements(resolved, whole_screen=True)
            if self._last_read_backend.get(resolved) == self.coredevice_ax.TOOL_NAME:
                _READ_NOTE.set(_joined(_READ_NOTE.get(), PUSHED_CHILDREN_NOTE))
                return children_by_frame(elements, children_of), resolved
        # Selected once and recorded, the same way `get_ui_elements` does it.
        # This was the one read path that did neither, so `get_ui_tree`
        # with `children_of` reported whichever backend an *earlier* read
        # had used -- the stale answer this whole change exists to remove,
        # surviving on the one route nobody looked at.
        backend = self._ui_backend(resolved)
        self._last_read_backend[resolved] = getattr(
            backend, "TOOL_NAME", "unknown",
        )
        nested = await backend.describe_all_nested(
            resolved, snapshot_depth=snapshot_depth,
        )
        child_dicts = find_children_of(
            nested, parent_identifier=children_of,
            parent_label=children_of,
        )
        elements = parse_elements(child_dicts)
        return elements, resolved

    async def get_element(
        self,
        label: str | None = None,
        label_contains: str | None = None,
        label_prefix: str | None = None,
        identifier: str | None = None,
        element_type: str | None = None,
        udid: str | None = None,
        source_timeout: float | None = None,
        snapshot_depth: int | None = None,
        deepen: bool = True,
    ) -> tuple[dict, str]:
        """Get a single element's state without fetching the entire UI tree.

        Returns (element_dict, resolved_udid).
        Element dict includes match_count if multiple matches found.

        Raises:
            DeviceError if no matches or validation fails.
        """
        any_label = label or label_contains or label_prefix
        if not any_label and not identifier and not element_type:
            raise DeviceError(
                "At least one of label, identifier, or element_type is required",
                tool="quern",
            )

        # Captured before the read, not when the error is built. `_sim_bridge_ok`
        # is flipped by the periodic refresh and by `/tools`, so a read that went
        # through sim-bridge can report its no-match as `[idb]` if the flag moved
        # while `describe_all()` was awaiting. The refresh does not reroute the
        # in-flight read or change its result -- only the label, which is the one
        # thing this change exists to get right.
        backend = self._backend_name(udid)
        resolved = await self.resolve_udid(udid)
        shallow = self._read_depth(resolved, snapshot_depth, lookup=True)
        # Here, not only in the deeper look's branch: the 404 below reports
        # whether that look ran, and must not read an earlier lookup's answer.
        _begin_lookup()
        elements, resolved = await self.get_ui_elements(
            resolved, source_timeout=source_timeout, snapshot_depth=shallow,
            lookup=True,
        )
        pushed = _READ_BY.get() == self.coredevice_ax.TOOL_NAME
        if not pushed and shallow is None:
            # The push could not be read and WDA was, at the action depth: its
            # depth steps below need that number, never None.
            shallow = self._read_depth(resolved, snapshot_depth)
        matches = find_element(
            elements, label=label, label_contains=label_contains,
            label_prefix=label_prefix, identifier=identifier,
            element_type=element_type, merged_labels=pushed,
        )
        if not matches and (web := await self._web_pages_on_miss(
                resolved, source_timeout=source_timeout,
                snapshot_depth=shallow)) is not None:
            elements = web
            matches = find_element(
                elements, label=label, label_contains=label_contains,
                label_prefix=label_prefix, identifier=identifier,
                element_type=element_type)
        # Read here, before the WDA look below can make reads of its own.
        web_cut_short = not matches and self._web_search_incomplete()
        deepened = None
        if (not matches and _deepen_allowed(snapshot_depth, deepen)
                and not pushed and self._served_by_wda(resolved)):
            # This read is unfiltered, so it never reaches the query path that
            # deepens. One bounded query at the full depth does -- gated on how
            # quick this read was, never a second /source (#470 review).
            _begin_lookup()
            # The gate times a filtered query at the shallow depth, the same
            # thing tap_element times -- not the unfiltered /source above, which
            # on a phone can take over a second on a screen where the query is
            # quick (CodeRabbit, #474).
            await self.wda_client._set_snapshot_depth(resolved, shallow)
            found_shallow, shallow_seconds = await self._wda_direct_query(
                resolved, label=label, label_contains=label_contains,
                label_prefix=label_prefix, identifier=identifier, element_type=element_type,
            )
            # The filtered query can find what the unfiltered read missed --
            # used, not only timed (CodeRabbit, #474).
            deep = found_shallow or (await self._deeper_query(
                resolved, shallow, shallow_seconds,
                label=label, label_contains=label_contains, label_prefix=label_prefix,
                identifier=identifier, element_type=element_type,
            ))[0]
            deepened = _DEEPENED.get()
            await self._done_with_deep_element(resolved, shallow)
            matches = find_element(
                deep, label=label, label_contains=label_contains,
                label_prefix=label_prefix, identifier=identifier,
                element_type=element_type,
            )

        if len(matches) == 0:
            search_desc = (
                f"label='{label}'" if label
                else f"label_contains='{label_contains}'" if label_contains
                else f"label_prefix='{label_prefix}'" if label_prefix
                else f"identifier='{identifier}'"
            )
            if element_type:
                search_desc += f", type='{element_type}'"
            hint = self._web_hint_for(resolved, elements)
            depth = PUSHED_MISS_DETAIL if pushed else ""
            if shallow is not None and not pushed and self._served_by_wda(resolved):
                depth = _depth_detail(
                    shallow, tried=_DEEPEN_TRIED.get(), timed_out=_DEEP_TIMED_OUT.get(),
                    opted_out=not deepen,
                )
            # Why the push did not answer, when it did not (#664): a bare tree
            # read through WDA is a phone to restart, not a missing element.
            note = self.read_note()
            raise DeviceError(
                f"No element found matching {search_desc}{depth}"
                + (f". {hint}" if hint else "") + (f". {note}" if note else "")
                + (f". {WEB_CUT_SHORT_MISS_NOTE}" if web_cut_short else ""),
                tool=self._last_read_backend.get(resolved, backend),
            )

        # Return first match with match_count if ambiguous
        el = matches[0]
        result = el.model_dump()
        if len(matches) > 1:
            result["match_count"] = len(matches)
        _note_equivalence(result, element_type, el)
        _note_merged_label(result, label, el, pushed)
        _note_deepened(result, deepened, shallow)

        return result, resolved

    async def wait_for_element(
        self,
        condition: WaitCondition,
        label: str | None = None,
        label_contains: str | None = None,
        label_prefix: str | None = None,
        identifier: str | None = None,
        element_type: str | None = None,
        value: str | None = None,
        timeout: float = 10,
        interval: float = 0.5,
        udid: str | None = None,
        mode: str | None = None,
        snapshot_depth: int | None = None,
        deepen: bool = True,
    ) -> tuple[dict, str]:
        """Wait for an element to satisfy a condition (server-side polling).

        Returns (result_dict, resolved_udid).
        Result dict contains:
        - matched: bool - whether condition was satisfied
        - elapsed_seconds: float - time spent polling
        - polls: int - number of polls performed
        - element: dict | None - element state if matched
        - last_state: dict | None - last seen state if timeout

        Raises:
            DeviceError if validation fails or timeout > 60s.
        """
        any_label = label or label_contains or label_prefix
        if not any_label and not identifier and not element_type:
            raise DeviceError(
                "At least one of label, identifier, or element_type is required",
                tool="quern",
            )

        if timeout > 60:
            raise DeviceError(
                "Timeout cannot exceed 60 seconds",
                tool="quern",
            )

        if condition in (WaitCondition.VALUE_EQUALS, WaitCondition.VALUE_CONTAINS):
            if value is None:
                raise DeviceError(
                    f"Condition '{condition}' requires a value parameter",
                    tool="quern",
                )

        resolved = await self.resolve_udid(udid)

        # Define condition checker functions
        def check_exists(el: UIElement | None) -> bool:
            return el is not None

        def check_not_exists(el: UIElement | None) -> bool:
            return el is None

        def check_visible(el: UIElement | None) -> bool:
            # Exists, has a frame, and is not shown to be covered or off
            # screen (#816). Where occlusion is checked, the poll below has
            # already marked it; unmarked -- not checked, or could not tell --
            # is visible, as before, by the rule a tap is let through by.
            return el is not None and el.frame is not None and el.occluded is not True

        def check_enabled(el: UIElement | None) -> bool:
            return el is not None and el.enabled

        def check_disabled(el: UIElement | None) -> bool:
            return el is not None and not el.enabled

        def check_value_equals(el: UIElement | None) -> bool:
            return el is not None and el.value == value

        def check_value_contains(el: UIElement | None) -> bool:
            return (
                el is not None
                and el.value is not None
                and value is not None
                and value in el.value
            )

        # Map condition to checker
        checkers = {
            WaitCondition.EXISTS: check_exists,
            WaitCondition.NOT_EXISTS: check_not_exists,
            WaitCondition.VISIBLE: check_visible,
            WaitCondition.ENABLED: check_enabled,
            WaitCondition.DISABLED: check_disabled,
            WaitCondition.VALUE_EQUALS: check_value_equals,
            WaitCondition.VALUE_CONTAINS: check_value_contains,
        }

        checker = checkers.get(condition)
        if not checker:
            raise DeviceError(
                f"Unknown condition: {condition}",
                tool="quern",
            )

        # Polling loop
        start_time = time.time()
        polls = 0
        last_element: UIElement | None = None
        last_count = 0
        # Any poll, not only the last: an element seen and then gone was not
        # a lookup that missed, and gets no web-content hint.
        ever_found = False

        # Every poll may look deeper on a miss (#470): the common wait is for a
        # row on the screen a tap just opened, which appears after the first
        # poll. Safe on a long list because the deeper look runs only after a
        # quick shallow one, and is bounded (#470 review).
        poll_depth = self._read_depth(resolved, snapshot_depth, lookup=True)
        shallow_depth = poll_depth
        deepened = None
        # Across polls, for the timed-out answer: whether any looked deeper.
        deepen_tried = deep_timed_out = False
        while True:
            polls += 1
            elapsed = time.time() - start_time

            # Fast path not applicable or failed - use traditional describe-all
            # Fetch UI elements with filtering for performance
            filter_label = _effective_filter_label(label, label_contains, label_prefix)
            _begin_lookup()
            try:
                elements, _ = await self.get_ui_elements(
                    resolved,
                    filter_label=filter_label,
                    filter_identifier=identifier,
                    filter_type=element_type,
                    mode=mode,
                    snapshot_depth=poll_depth,
                    deepen_on_miss=_deepen_allowed(snapshot_depth, deepen),
                    lookup=True,
                    # Not probed first (#196): on a simulator the container
                    # probe was most of every poll, and a match in the static
                    # tree is the first match of the probed one -- probed
                    # elements come after it. A miss is read again below.
                    probe_containers=False,
                )
                skipped = SKIPPED_CONTAINERS.get()
            except DeviceError as e:
                # A screen that cannot be read *yet* -- SpringBoard still
                # starting after a boot -- is waited through, as the wait's
                # own timeout allows: it raised at once, on exactly the call
                # an agent makes after a boot. Never read as "not there", or a
                # not_exists wait would pass on a screen nobody could see. Any
                # other failure is raised as before, and this one too when the
                # screen never became readable.
                # Measured now, not at the poll's start: a read that failed
                # slowly must not buy another past the timeout (CR).
                left = timeout - (time.time() - start_time)
                if not screen_not_ready(e) or left <= 0:
                    raise
                await asyncio.sleep(min(interval, left))
                continue
            # Per poll: a push read that cannot be made falls back to WDA.
            pushed = _READ_BY.get() == self.coredevice_ax.TOOL_NAME
            deepened = _DEEPENED.get()
            deepen_tried = deepen_tried or _DEEPEN_TRIED.get()
            deep_timed_out = deep_timed_out or _DEEP_TIMED_OUT.get()
            await self._done_with_deep_element(resolved, poll_depth)

            matches = find_element(
                elements,
                label=label,
                label_contains=label_contains,
                label_prefix=label_prefix,
                identifier=identifier,
                element_type=element_type,
                merged_labels=pushed,
            )
            if skipped and (
                not matches
                or self._web_overlay.get(resolved)
                or (element_type is not None
                    and matches[0].type.lower() != element_type.lower())
            ):
                # Missed on a read that left containers unprobed: the element
                # may be a tab or toolbar item only probing finds. Read again
                # with it, so a miss is a miss of the whole tree (#196). Two
                # hits are not final either (CodeRabbit on #802). With a web
                # overlay held: overlay rows come after native ones, and one
                # the probed tree reports natively is dropped. And a match of
                # an equivalent type, not the one asked for: `find_by_type`
                # prefers an exact type wherever it is in the tree, so a
                # probe-only exact element would be chosen over it.
                try:
                    elements, _ = await self.get_ui_elements(
                        resolved,
                        filter_label=filter_label,
                        filter_identifier=identifier,
                        filter_type=element_type,
                        mode=mode,
                        snapshot_depth=poll_depth,
                        lookup=True,
                    )
                except DeviceError as e:
                    left = timeout - (time.time() - start_time)
                    if not screen_not_ready(e) or left <= 0:
                        raise
                    await asyncio.sleep(min(interval, left))
                    continue
                matches = find_element(
                    elements,
                    label=label,
                    label_contains=label_contains,
                    label_prefix=label_prefix,
                    identifier=identifier,
                    element_type=element_type,
                    merged_labels=_READ_BY.get() == self.coredevice_ax.TOOL_NAME,
                )
            # Every poll that misses, not once a wait: a page may appear
            # after the first poll, and a not_exists wait that never looked
            # in the page would pass on an element that is there (#817).
            if not matches:
                try:
                    web = await self._web_pages_on_miss(
                        resolved, filter_label=filter_label, filter_identifier=identifier,
                        filter_type=element_type, mode=mode, snapshot_depth=poll_depth)
                except DeviceError as e:
                    left = timeout - (time.time() - start_time)
                    if not screen_not_ready(e) or left <= 0:
                        raise
                    await asyncio.sleep(min(interval, left))
                    continue
                if web is not None:
                    matches = find_element(
                        web, label=label, label_contains=label_contains,
                        label_prefix=label_prefix, identifier=identifier,
                        element_type=element_type)

            # Measured again after the reads: a page search can take its
            # full 2 s, and a poll that started inside the timeout must not
            # buy another past it (CodeRabbit on #854).
            elapsed = time.time() - start_time

            # A miss on a page search that was cut short, retry included,
            # is not an absence: the element may be on the part it did not
            # read (CodeRabbit on #854). Per poll, so the next may finish.
            web_cut_short = not matches and self._web_search_incomplete()

            # Get first match (or None if no matches)
            current_element = matches[0] if matches else None
            if (condition == WaitCondition.VISIBLE and current_element is not None
                    and self._checks_landing(resolved)):
                current_element = await self._first_reachable(resolved, matches)
                # The hit-tests take time: measured again, so a check that ate
                # the rest of the timeout does not buy another poll, and the
                # answer's elapsed time includes it (CodeRabbit on #837).
                elapsed = time.time() - start_time
            last_element = current_element
            # More than one: the first in tree order is the one judged, and
            # the answer says how many there were, as get_element_state's
            # does -- a wait matched on a copy behind an overlay read as the
            # one in front (#816). Counted in the read that was judged: on a
            # simulator usually one that skips probing tab bars and toolbars,
            # so an item only probing finds is not counted -- unless the
            # re-read above probed (a miss, a held web overlay, an equivalent
            # type), in which case the probed read is judged and counts it. Probing
            # to count would cost ~3 s a wait against ~0.13 s (#196); the
            # docs say what the count covers instead (CodeRabbit on #833).
            last_count = len(matches)
            ever_found = ever_found or current_element is not None

            # Check condition
            if checker(current_element) and not (
                    condition == WaitCondition.NOT_EXISTS and web_cut_short):
                result = {
                    "matched": True,
                    "elapsed_seconds": round(elapsed, 2),
                    "polls": polls,
                    "element": current_element.model_dump() if current_element else None,
                }
                if current_element is not None and last_count > 1:
                    result["match_count"] = last_count
                if current_element is not None:
                    _note_equivalence(result, element_type, current_element)
                    _note_merged_label(result, label, current_element, pushed)
                elif pushed:
                    # An absence that counts as success: say whose. Text inside
                    # a row's merged label is no element of its own there.
                    result["note"] = PUSHED_ABSENT_NOTE
                _note_deepened(result, deepened, shallow_depth)
                return result, resolved

            # Check timeout
            if elapsed >= timeout:
                # Fetch unfiltered elements for screen context (the polling
                # loop uses filtered fetches that may return empty)
                hint = None
                try:
                    # The last poll's own tree when it was pushed (#664),
                    # cached by that poll, rather than a WDA read.
                    ctx_elements, _ = await self.get_ui_elements(
                        resolved, mode=mode, lookup=pushed,
                    )
                    screen_context = _build_screen_context(ctx_elements)
                    screen_context.update(
                        await self._identify_for_miss(resolved, ctx_elements),
                    )
                    # Only when the element was never found: a not_exists or a
                    # value wait that timed out had it, so it was not missing.
                    if not ever_found:
                        hint = self._web_hint_for(resolved, ctx_elements)
                except Exception:
                    screen_context = {}
                screenshot = await _capture_screenshot(
                    self, resolved, "wait_timeout",
                )
                if screenshot:
                    screen_context["screenshot"] = screenshot
                result = {
                    "matched": False,
                    "elapsed_seconds": round(elapsed, 2),
                    "polls": polls,
                    "last_state": last_element.model_dump() if last_element else None,
                    "screen_context": screen_context,
                }
                if last_element is not None and last_count > 1:
                    result["match_count"] = last_count
                if hint:
                    result["web_content_hint"] = hint
                if web_cut_short:
                    result["web_pages_note"] = WEB_CUT_SHORT_NOTE
                if note := self.read_note():
                    result["warning"] = note
                if pushed:
                    # By the last poll's reader, which made the state that
                    # timed out -- found and never matching a value, or never
                    # found (#664 phase 2b review).
                    result["depth_note"] = PUSHED_MISS_DETAIL.lstrip(". ")
                if (not ever_found and poll_depth is not None
                        and self._served_by_wda(resolved)):
                    # Never seen: say how deep the polls looked, or a shallow
                    # miss reads as "never appeared" (#494). Not for a
                    # not_exists wait, which only times out on an element it
                    # keeps seeing.
                    result["snapshot_depth"] = poll_depth
                    result["depth_note"] = _depth_detail(
                        poll_depth, tried=deepen_tried, timed_out=deep_timed_out,
                        opted_out=not deepen,
                    ).strip(" ()")
                return result, resolved

            # Sleep before next poll
            await asyncio.sleep(interval)

    async def get_screen_summary(
        self,
        max_elements: int = 20,
        udid: str | None = None,
        snapshot_depth: int | None = None,
        strategy: str | None = None,
        source_timeout: float | None = None,
        mode: str | None = None,
        whole_screen: bool = False,
    ) -> tuple[dict, list, str]:
        """Generate an LLM-optimized screen summary.

        Returns (summary_dict, elements, resolved_udid).

        Args:
            max_elements: Maximum interactive elements to include (0 = unlimited)
            udid: Device UDID (auto-resolves if omitted)
            snapshot_depth: WDA accessibility tree depth (1-50, physical devices only)
            strategy: 'skeleton' to skip /source timeout on complex screens (physical only)
            source_timeout: Override WDA /source timeout in seconds (physical devices only)
            mode: 'flat' to use flat idb output (for custom companion). Default uses nested.
        """
        resolved = await self.resolve_udid(udid)
        asked_for_skeleton = strategy == "skeleton" and self._served_by_wda(resolved)
        if asked_for_skeleton:
            self._last_read_backend[resolved] = self.wda_client.TOOL_NAME
            raw = await self.wda_client.build_screen_skeleton(resolved)
            elements = parse_elements(raw)
        else:
            elements, resolved = await self.get_ui_elements(
                udid, snapshot_depth=snapshot_depth,
                source_timeout=source_timeout,
                mode=mode, whole_screen=whole_screen,
            )
        platform = "android" if self._is_android(resolved) else "ios"
        unit, keyboard = (await self.u2.screen_facts(resolved)
                          if platform == "android" else (None, None))
        origins = self._system_origins(elements, platform, keyboard)
        summary = generate_screen_summary(elements, max_elements=max_elements,
                                          origins=origins)
        self._note_system_ui(summary, elements, platform, origins, keyboard)
        # Which backend produced this. Cheap, and the first thing anyone
        # investigating unexpected UI behaviour wants to know -- see
        # `backend_that_served`.
        summary["backend"] = self.backend_that_served(resolved)
        if note := self.read_note():
            summary["warning"] = note

        # A tree read that timed out falls back to a container skeleton,
        # which is often empty -- and an empty result is exactly what a blank
        # screen returns. Saying so here is the difference between "this
        # screen has nothing on it" and "we did not manage to read it", which
        # #170 spent a long session failing to tell apart. The log line was
        # already there; a caller driving this over MCP never sees the log.
        # Read off the backend that did the work rather than re-deciding --
        # `_last_read_backend` exists at the top of this file for the same
        # reason (#186). Skipped entirely for a skeleton the caller asked
        # for: that read never touches `/source`, so a note left by an
        # earlier timeout would still be sitting there and would tell them
        # their deliberate choice had timed out. The agent guide recommends
        # `strategy: "skeleton"` for exactly the dense screens that produce
        # these timeouts, so it is the likely sequence rather than a corner.
        # And not after a tree push: WDA's record of an earlier `/source`
        # timeout says nothing about a read WDA did not make (CodeRabbit on
        # #668), while `_ui_backend` still names WDA for the actions.
        pushed = summary["backend"] == self.coredevice_ax.TOOL_NAME
        backend = None if asked_for_skeleton or pushed else self._ui_backend(resolved)
        timed_out = getattr(backend, "source_timed_out", None)
        seconds = timed_out(resolved) if callable(timed_out) else None
        if seconds is not None:
            summary["source_timed_out"] = True
            summary["degraded"] = (
                f"The accessibility tree read timed out after {seconds:.1f}s, so "
                "this is a partial fallback rather than the screen. Element "
                "counts are not trustworthy. Retry with a larger "
                "source_timeout."
            )
        elif not asked_for_skeleton:
            self._note_accessibility(summary, elements, platform, unit, keyboard, origins)

        return summary, elements, resolved

    @staticmethod
    def _system_origins(elements: list, platform: str,
                        keyboard: str | None) -> dict[int, str]:
        """Which elements are the system's, not the app's (#815). Advice,
        never the reason a read fails: a detector that raises marks nothing."""
        from server.device import system_ui

        try:
            return system_ui.origins(elements, platform, keyboard)
        except Exception:  # noqa: BLE001 -- advice, never the reason a read fails
            logger.debug("telling the system's elements apart failed", exc_info=True)
            return {}

    @staticmethod
    def _note_system_ui(summary: dict, elements: list, platform: str,
                        origins: dict[int, str], keyboard: str | None) -> None:
        """Say on the summary what of the system's is on the screen: the
        keyboard, a system alert, SpringBoard in front (#815)."""
        from server.device import system_ui

        try:
            found = system_ui.describe(elements, platform, origins, keyboard)
        except Exception:  # noqa: BLE001 -- advice, never the reason a read fails
            logger.debug("describing the system's elements failed", exc_info=True)
            return
        if found:
            summary["system_ui"] = found
            summary["summary"] = f"{summary['summary']} {found['note']}"

    @staticmethod
    def _note_accessibility(summary: dict, elements: list, platform: str,
                            unit: float | None, keyboard: str | None,
                            origins: dict[int, str]) -> None:
        """Unnamed controls and small touch targets on the screen read (#812).
        Not on a partial read: a skeleton or a timed-out fallback is not the
        screen. A check that fails is left out, never a failed read. The
        system's elements are left out, as the summary marks them."""
        from server.device.a11y_check import check

        try:
            if platform == "android":
                found = check(elements, "android", unit, keyboard_package=keyboard,
                              origins=origins)
            else:
                found = check(elements, "ios", origins=origins)
        except Exception:  # noqa: BLE001 -- advice, never the reason a read fails
            logger.debug("accessibility check failed", exc_info=True)
            return
        if found:
            summary["accessibility"] = found

    async def _warn_if_input_is_suppressed(self, resolved: str) -> None:
        """Say once per device when Device Hub holds its input services.

        Once, because the check costs a `simctl spawn` (~0.5s) and the answer
        cannot change without a reboot or the repair, both of which clear the
        record. Not a refusal: the state is not conclusive (see
        server/device/ios/sim_input.py), and refusing input that would have worked
        is worse than the warning.
        """
        if self._input_checked.get(resolved) is not None:
            return
        # A state that cannot be read is not cached, so that a device which
        # becomes readable is noticed -- but without a cooldown that means a
        # `simctl spawn` on *every* tap, swipe and keystroke for a device that
        # never answers. Measured at ~0.11s each against an unknown udid.
        asked_at = self._input_probe_cooldown.get(resolved)
        now = time.monotonic()
        if asked_at is not None and now - asked_at < self._INPUT_PROBE_COOLDOWN_S:
            return
        if self._is_android(resolved) or self._is_physical(resolved):
            self._input_checked[resolved] = True
            return
        from server.device.ios import sim_input

        try:
            suppressed = await sim_input.legacy_input_is_suppressed(resolved)
        except OSError as exc:
            logger.debug("Could not read the input-service state: %s", exc)
            return
        if suppressed is None:
            # Asked and got nothing back. Recording that as healthy would
            # disable the check for this device for the rest of the session on
            # the strength of one transient failure, so only the cooldown is
            # recorded: ask again, but not on every keystroke.
            self._input_probe_cooldown[resolved] = now
            return
        self._input_checked[resolved] = not suppressed
        if suppressed:
            logger.warning(sim_input.suppressed_input_warning(resolved))

    def input_warning(self, udid: str) -> str | None:
        """The advisory for a device whose input services were taken, if any.

        `_warn_if_input_is_suppressed` writes this to the server log, which the
        caller never sees. That is the wrong half of the audience: an agent
        gets `{"status": "ok"}` back from a tap that was accepted and
        discarded, which is the exact shape of bug the warning exists to
        catch. API handlers attach this to the response so the answer travels
        with the call that is failing.

        Only a recorded state of False qualifies. None means unchecked or
        unreadable, and inventing an advisory for a device nobody has
        successfully asked about would warn on every simulator.
        """
        if self._input_checked.get(udid) is not False:
            return None
        from server.device.ios import sim_input

        return sim_input.suppressed_input_warning(udid)

    async def tap_and_report(self, x: float, y: float, udid: str | None = None,
                             duration: float | None = None,
                             skip_settle: bool = False) -> dict:
        """Tap at coordinates, saying what was there.

        A coordinate has no target to compare against, so nothing is refused;
        but `landed_on` names what a hit-test found at the point just before
        the tap, which is the only way a caller can see that the tap met a
        bar, a menu or nothing (#435). Waits for the screen to settle first
        when an action changed it moments ago, as tap_element does.
        """
        hold = _hold(duration)
        resolved = await self.resolve_udid(udid)
        await self._warn_if_input_is_suppressed(resolved)
        report: dict = {"udid": resolved}
        if self._checks_landing(resolved):
            # Skippable: on a screen that never stops moving (a pulsing location
            # dot, a spinner) every wait runs to its timeout.
            settled_ms = None if skip_settle else await self._settle_if_just_changed(resolved)
            if settled_ms is not None:
                report["waited_for_settle_ms"] = settled_ms
            try:
                hit = _hit_at(await self._ui_backend(resolved).describe_point(resolved, x, y),
                              x, y)
            except Exception:
                logger.debug("hit-test before tap failed", exc_info=True)
                hit = None
            if hit:
                report["landed_on"] = {"type": hit.get("type"), "label": hit.get("AXLabel") or "",
                                       "identifier": hit.get("AXUniqueId"),
                                       "frame": hit.get("frame")}
        backend = self._input_backend(resolved)
        carried_by = await backend.tap(resolved, x, y, **hold)
        self._invalidate_ui_cache(resolved)  # UI changed
        if backend is self.coredevice_input:
            # Which of the two carried it: HID, or WDA for what HID cannot send.
            # This call's answer, not the device's last one: another tap on the
            # same phone may have gone the other way meanwhile.
            report["input"] = carried_by
        return report

    async def tap(self, x: float, y: float, udid: str | None = None,
                  duration: float | None = None) -> str:
        """Tap at coordinates; with `duration`, a long press. Returns the udid."""
        hold = _hold(duration)
        resolved = await self.resolve_udid(udid)
        await self._warn_if_input_is_suppressed(resolved)
        await self._input_backend(resolved).tap(resolved, x, y, **hold)
        self._invalidate_ui_cache(resolved)  # UI changed
        return resolved

    async def tap_element(self, *args, **kwargs) -> dict:
        """Tap an element (see `_tap_element`), then put back the shallow WDA
        depth if a deep hit held it at the full depth through the tap's own
        lookups -- on every exit, including one that raises (#470)."""
        _PENDING_RESTORE.set(None)
        _FAST_PATH_NOTE.set(None)
        try:
            result = await self._tap_element(*args, **kwargs)
            note = _FAST_PATH_NOTE.get()
            if note and isinstance(result, dict):
                result.setdefault("fast_path", note)
            return result
        finally:
            pending = _PENDING_RESTORE.get()
            if pending is not None:
                _PENDING_RESTORE.set(None)
                await self.wda_client._set_snapshot_depth(*pending)

    async def _tap_element(
        self,
        label: str | None = None,
        label_contains: str | None = None,
        label_prefix: str | None = None,
        identifier: str | None = None,
        element_type: str | None = None,
        udid: str | None = None,
        skip_stability_check: bool = False,
        source_timeout: float | None = None,
        value: str | None = None,
        scroll_to_find: bool | None = None,
        snapshot_depth: int | None = None,
        duration: float | None = None,
        deepen: bool = True,
    ) -> dict:
        """Find an element by label/identifier and tap its center.

        With `duration`, the tap is a long press of that many seconds (#251),
        on every path below: the selector fast path, a web element, and the
        tree.

        Uses adaptive timing with stability checking to handle animations:
        - Checks element position after 100ms
        - If position changed (animating), waits 300ms more
        - Taps final position for accuracy

        Returns:
            {"status": "ok", "tapped": {...}} for single match
            {"status": "ambiguous", "matches": [...], "message": "..."} for multiple
        Raises:
            DeviceError for 0 matches
        """
        hold = _hold(duration)
        any_label = label or label_contains or label_prefix
        if not any_label and not identifier:
            raise DeviceError(
                "Either label/label_contains/label_prefix or identifier "
                "is required for tap-element",
                tool="quern",
            )

        # Android fast path: tap by native selector, skipping the full UI-tree
        # dump. dump_hierarchy() scrolls CoordinatorLayout/RecyclerView content
        # out of view on some screens (e.g. cache-detail), so resolving an
        # identifier via the tree can scroll the target away before the tap. A
        # native selector read finds the one element and a press at its centre taps it, with
        # no such side effect, and is faster. Restricted to unambiguous cases
        # (exact identifier/label, no type/value/substring filters); anything
        # else falls through to the dump-based path below.
        resolved_fast = await self.resolve_udid(udid)
        await self._warn_if_input_is_suppressed(resolved_fast)
        # Declared before the Android fast path below, not just before the iOS
        # block: both of them swipe, and a caller has to be told about either.
        #
        # The platform goes in immediately, because a miss that never reaches
        # either sweep still produces a report -- an Android `tap_element` with
        # `value` set, or `identifier` plus `element_type`, skips the fast path
        # and is then skipped by the iOS block too. Without this it was handed
        # the iOS advice: "add `scrollable: true` to the screen's
        # knowledge-base entry", on a platform where no path reads that field.
        sweep: dict = {
            "attempted": False,
            "platform": "android" if self._is_android(resolved_fast) else "ios",
        }
        if (
            self._is_android(resolved_fast)
            and value is None
            and not label_contains
            and not label_prefix
            and not element_type
            and (identifier or label)
        ):
            backend = self._ui_backend(resolved_fast)
            # Moments after a change, confirm the target is at rest first
            # (#514): the dump path re-reads its position and the iOS path
            # settles, and this path had neither. Free otherwise.
            # A successful tap is itself a change, so a second tap within
            # 1.5s pays it too -- as on iOS. `skip_stability_check` skips it,
            # as it skips the iOS settle (review).
            since_change = time.monotonic() - self._last_ui_change.get(
                resolved_fast, float("-inf"))
            just_changed = not skip_stability_check and since_change < self._RECENT_CHANGE_S
            tapped = await backend.tap_by_selector(
                resolved_fast, identifier=identifier, label=label, **hold,
                confirm_rest=just_changed,
            )
            # More than one match, or matches it could not count, and nothing
            # pressed (#512). The dump path below decides, and answers
            # `ambiguous` with the candidates -- the same answer a call with
            # `element_type` gets. Not a miss, so no scroll.
            deferred = _selector_deferred(tapped)
            if deferred:
                if tapped.get("defer") == "vanished":
                    _FAST_PATH_NOTE.set(_VANISHED_NOTE)
                    self._invalidate_ui_cache(resolved_fast)  # read the tree afresh
                tapped = None
            # Not in the current view — auto-scroll to it and retry. Uses the
            # selector-based swipe loop (no dump_hierarchy), so it inherits the
            # no-dump-induced-scroll property of the fast path.
            # `is not False`, so unset keeps Android's existing behaviour.
            #
            # The tri-state below is scoped to iOS deliberately. This is the
            # no-tree-read fast path, and asking the knowledge base costs
            # exactly the tree read it exists to avoid -- so making Android
            # default-off here would either degrade it silently or make it slow.
            # The iOS sweep is the one that prompted #274. Android's
            # `scroll_into_view` swipes for real too and deserves the same
            # treatment; it needs a cheaper way to identify the screen first.
            if tapped is None and not deferred and scroll_to_find is not False:
                # Recorded even though the knowledge base is not consulted on
                # this path: the swipe is just as real, and a response saying
                # `attempted: False` after the device was swiped is the exact
                # defect this object exists to prevent, reintroduced on the
                # other platform.
                sweep["attempted"] = True
                found = await backend.scroll_into_view(
                    resolved_fast, identifier=identifier, label=label, report=sweep,
                )
                if found is not None:
                    # Let the scroll settle before clicking -- a tap landing
                    # while the list is still coming to rest gets absorbed as a
                    # scroll-stop instead of a click (observed intermittently).
                    # The at-rest check below (#514) does that, reading the
                    # target until it stops, so the fixed 0.4s sleep that stood
                    # here goes (#515). It stays for a caller who turned the
                    # check off: a list coming to rest still swallows a tap.
                    if skip_stability_check:
                        await asyncio.sleep(0.4)
                    tapped = await backend.tap_by_selector(
                        resolved_fast, identifier=identifier, label=label, **hold,
                        # The sweep just moved the screen -- unless the caller
                        # opted out, as for the first call (CodeRabbit).
                        confirm_rest=not skip_stability_check,
                    )
                    if _selector_deferred(tapped):
                        if tapped.get("defer") == "vanished":
                            _FAST_PATH_NOTE.set(_VANISHED_NOTE)
                            self._invalidate_ui_cache(resolved_fast)  # read the tree afresh
                        tapped = None
            if tapped is not None:
                self._invalidate_ui_cache(resolved_fast)
                rest = tapped.pop("rest", None)
                result = {"status": "ok", "tapped": tapped}
                if rest is not None:
                    result["waited_for_rest_ms"] = rest["waited_ms"]
                    if not rest["settled"]:
                        # Pressed anyway, as the iOS settle does; the caller is
                        # told, since the tap may have reached what moved in.
                        # `warning`, singular, as every other tap_element
                        # warning is (review).
                        result["target_moving"] = True
                        result["warning"] = (
                            f"the target was still moving after "
                            f"{rest['waited_ms']}ms; it was tapped where "
                            f"uiautomator last found it, which may not be where "
                            f"it is now -- check the screen before relying on "
                            f"this tap.")
            # A tap that succeeded only *because* the screen scrolled has
            # moved the screen, and the caller cannot see that from
            # `status: ok` alone. Same defect as the Android branch reporting
            # `attempted: False` -- a gesture the caller cannot see -- on the
            # path where it is easiest to forget, because nothing went wrong.
            # Omitted entirely when no sweep ran, so a plain tap is unchanged.
                if sweep.get("attempted"):
                    result["scroll"] = _scroll_report(sweep, scroll_to_find)
                return result
            # Not found even after scrolling — fall through to the dump-based path.

        # Traditional path: fetch full UI tree
        filter_label = _effective_filter_label(label, label_contains, label_prefix)
        cache_hits_before = self._cache_hits
        depth_for = await self.resolve_udid(udid)
        read_depth = self._read_depth(depth_for, snapshot_depth)
        _begin_lookup()
        # The lookup itself may come from the tree push (#664, phase 2b); the
        # sweep and the miss's screen context below keep WDA's action depth.
        elements, resolved = await self.get_ui_elements(
            depth_for,
            filter_label=filter_label,
            filter_identifier=identifier,
            filter_type=element_type,
            source_timeout=source_timeout,
            snapshot_depth=self._read_depth(depth_for, snapshot_depth, lookup=True),
            deepen_on_miss=_deepen_allowed(snapshot_depth, deepen),
            lookup=True,
        )
        pushed = _READ_BY.get() == self.coredevice_ax.TOOL_NAME
        served_from_cache = self._cache_hits > cache_hits_before
        # A deep hit changes what is reported, never the depth of the reads
        # after it: escalating them sent the context read, the sweep and the
        # stability checks to the full depth -- an unfiltered deep /source on
        # a long list (#470 review).
        shallow_depth = read_depth
        deepened = _DEEPENED.get()
        deepen_tried = _DEEPEN_TRIED.get()
        deep_timed_out = _DEEP_TIMED_OUT.get()

        # Use shared search helper
        matches = find_element(
            elements, label=label, label_contains=label_contains,
            label_prefix=label_prefix, identifier=identifier,
            element_type=element_type, merged_labels=pushed,
        )
        if not matches and (web := await self._web_pages_on_miss(
                depth_for, filter_label=filter_label, filter_identifier=identifier,
                filter_type=element_type, source_timeout=source_timeout)) is not None:
            elements = web
            matches = find_element(
                elements, label=label, label_contains=label_contains,
                label_prefix=label_prefix, identifier=identifier,
                element_type=element_type)
        # Read now: a sweep below reads again, without the page search, and
        # would clear the report this is about.
        web_cut_short = not matches and self._web_search_incomplete()
        # Through WDA, a match is not yet a tap target: WDA reports every cell
        # of a table, on screen or not, and elements under the keyboard. Only
        # one whose centre is on screen and that XCUITest calls hittable is
        # tapped; the rest are treated as not found, so the sweep below (or the
        # not-found answer) handles them as it does on the accessibility tree,
        # where they are simply absent (F32).
        # Not for a pushed read: the push holds only what VoiceOver can reach --
        # nothing off screen, nothing under a toolbar -- so it is already the
        # reachable set, and asking WDA would start it for nothing (#664).
        unreachable: list[dict] = []
        if matches and not pushed and self._served_by_wda(resolved):
            matches, unreachable = await self._wda_reachable_only(resolved, matches)
        if not matches:
            # Nothing to tap: what follows is the sweep or the not-found report,
            # whose first read sets no depth of its own (#470 review).
            await self._done_with_deep_element(resolved, shallow_depth)
        elif deepened is not None:
            # The value check and the stability re-check look the element up
            # again at the session depth; the wrapper restores after the tap
            # (CodeRabbit, #474).
            _PENDING_RESTORE.set((resolved, shallow_depth))

        # iOS off-screen retry: on a tree-path miss, scroll the target into view
        # and retry. Android selector-misses are handled by the fast path above,
        # so this is scoped to iOS. Only exact label/identifier can be scrolled
        # to (scroll_to_element's contract); contains/prefix/type-only fall
        # through to not_found.
        all_elements: list[UIElement] | None = None
        # Tracked beside the elements, because identification is only honest
        # against the whole tree. `_all_elements_for_context` falls back to the
        # *filtered* list when the full read fails, and landmarks compared with
        # the target's own matches name a confident wrong screen -- the
        # scrollability path 40 lines down already refuses on this flag, and
        # this one has to refuse on it too.
        all_elements_complete: bool = True
        if (
            len(matches) == 0
            and not self._is_android(resolved)
            and (label or identifier)
        ):
            # Whether to sweep at all. Tri-state: an explicit True or False is
            # the caller's decision and is obeyed. Unset asks the knowledge
            # base, and sweeps only on a screen recorded as scrolling.
            #
            # The default used to be True, so a miss swiped a screen that could
            # not scroll -- twice, because "nothing moved going down" does not
            # distinguish an unscrollable screen from the bottom of a list, and
            # the second probe is the pull-to-refresh and sheet-dismiss drag.
            # Detecting it first is not possible: the tree quern reads exposes
            # interactive leaves, not containers, and Settings and Safari both
            # scroll while reporting no scroll container at all. So it is
            # recorded per screen instead of rediscovered per tap. See #274.
            should_sweep = scroll_to_find
            if should_sweep is None:
                # The full tree, which the not-found path below fetches anyway.
                # Doing it here instead pays for identification and that context
                # at once, and `identify_screen` needs no device read of its own.
                # After a timed-out deeper query WDA may still be walking; a
                # full read queued behind it times out in turn (#470 review).
                all_elements, complete = (elements, False) if deep_timed_out else (
                    await self._all_elements_for_context(
                        resolved, elements, filter_label, identifier, element_type,
                        snapshot_depth=read_depth, pushed=pushed,
                    ))
                all_elements_complete = complete
                if not complete:
                    # The full read failed and this is the *filtered* list --
                    # the target's matches, or nothing. Identifying against it
                    # would compare landmarks with a handful of elements and
                    # conclude "no known screen", which reads as "you have not
                    # recorded this" when the truth is "quern could not look".
                    hint, screen_name, why, candidates = None, None, "read_failed", None
                else:
                    hint, screen_name, why, candidates = self._scrollable_hint(
                        all_elements,
                    )
                should_sweep = hint is True
                sweep["screen"] = screen_name
                sweep["known_scrollable"] = hint
                sweep["why"] = why
                sweep["candidates"] = candidates
            if should_sweep:
                # The miss above is only authoritative if that read reached the
                # device. With the cache live it can be served from an entry up
                # to the TTL old, and an element that appeared in that window
                # would be skipped entirely if the scroll loop also declined to
                # look.
                sweep["attempted"] = True
                scrolled = await self._ios_scroll_to_element(
                    resolved, label=label, identifier=identifier, max_swipes=10,
                    # A pushed miss is the sweep's own kind of read now that it
                    # sweeps through the push (#678), so it is not taken again;
                    # read through WDA it proved nothing about WDA's tree
                    # (CodeRabbit on #672).
                    target_known_absent=not served_from_cache,
                    report=sweep, snapshot_depth=read_depth,
                    deepen=_deepen_allowed(snapshot_depth, deepen), pushed=pushed,
                )
                if scrolled is not None:
                    # Found by the sweep, which read through the push when the
                    # lookup did (#678): still the push's settled read, so
                    # nothing after this asks WDA. A sweep through WDA was
                    # never pushed (#664 phase 2b review).
                    # Found deep by the sweep: the checks below look it up
                    # again at the session depth, which the sweep left there;
                    # the wrapper puts the shallow depth back (#475 review).
                    deepened = _DEEPENED.get()
                    if deepened is not None and shallow_depth is not None:
                        _PENDING_RESTORE.set((resolved, shallow_depth))
                    # The sweep finds by label or identifier alone, so the
                    # element it lands on must still pass the type rule. It
                    # used to replace the matches unchecked: a Button request
                    # tapped a StaticText, and matched_via then reported the
                    # pairing spec §1.3 forbids as if it were an equivalence.
                    matches = find_element(
                        [scrolled], label=label, label_contains=label_contains,
                        label_prefix=label_prefix, identifier=identifier,
                        element_type=element_type,
                        # By the rule the pushed sweep found it by: a row's
                        # title matches its merged label (#685 review).
                        merged_labels=pushed,
                    )
                    if matches and not pushed and self._served_by_wda(resolved):
                        # On screen after the sweep is not the same as
                        # reachable: the keyboard or a sheet can still be
                        # over it. A pushed row is reachable already: the push
                        # holds only what VoiceOver can reach (#672).
                        matches, unreachable = await self._wda_reachable_only(
                            resolved, matches,
                        )
                # The tree moved, so context gathered before the sweep is stale.
                all_elements = None

        if len(matches) == 0:
            search_desc = (
                f"label='{label}'" if label
                else f"label_contains='{label_contains}'" if label_contains
                else f"label_prefix='{label_prefix}'" if label_prefix
                else f"identifier='{identifier}'"
            )
            if element_type:
                search_desc += f", type='{element_type}'"
            if all_elements is None:
                all_elements, all_elements_complete = (elements, False) if deep_timed_out else (
                    await self._all_elements_for_context(
                        resolved, elements, filter_label, identifier,
                        element_type, snapshot_depth=read_depth, pushed=pushed,
                    )
                )
            screen_context = _build_screen_context(all_elements)
            if all_elements_complete:
                # Only against the whole tree. On a failed full read this is
                # the filtered list, and identifying against it produces
                # "identified_as: null, confidence: none" -- "I looked and
                # recognised nothing" when nothing was looked at -- or worse, a
                # named match that is simply wrong, because a screen defined by
                # an absent landmark matches a list that is missing everything.
                screen_context.update(
                    await self._identify_for_miss(resolved, all_elements),
                )
            screenshot = await _capture_screenshot(
                self, resolved, "tap_not_found",
            )
            if screenshot:
                screen_context["screenshot"] = screenshot
            result = {
                "status": "not_found",
                "detail": f"No element found matching {search_desc}",
                "screen_context": screen_context,
                # Always present, and always says which of the three happened.
                # A swipe is a real gesture -- the upward sweep is the
                # pull-to-refresh and sheet-dismiss drag -- so a caller that
                # cannot see it acts next against a screen it does not know has
                # moved. And when no sweep ran, the reason decides the caller's
                # next move: retrying with `scroll_to_find=true` is worth it on
                # an unknown screen and worthless on one recorded as fixed.
                "scroll": _scroll_report(sweep, scroll_to_find),
            }
            # Only against the whole tree, for the reason given above.
            hint = self._web_hint_for(resolved, all_elements) if all_elements_complete else None
            if hint:
                result["web_content_hint"] = hint
                result["detail"] += f". {hint}"
            if web_cut_short:
                result["web_pages_note"] = WEB_CUT_SHORT_MISS_NOTE
                result["detail"] += f". {WEB_CUT_SHORT_MISS_NOTE}"
            if note := self.read_note():
                result["warning"] = note
            if pushed:
                # Swept or not: a pushed sweep reads the push too (#678).
                result["detail"] += PUSHED_MISS_DETAIL
            elif read_depth is not None and self._served_by_wda(resolved):
                # A shallow read is a reason something can be missing, so the
                # answer says how deep it looked and how to look deeper --
                # otherwise "not found" reads as "not there".
                result["snapshot_depth"] = read_depth
                result["detail"] += _depth_detail(
                    read_depth, tried=deepen_tried, timed_out=deep_timed_out,
                    opted_out=not deepen,
                )
            if unreachable:
                # Found, but not tappable -- a different fact from "not there",
                # and the one that decides what the caller does next.
                result["unreachable"] = unreachable
                result["detail"] = (
                    f"Found {search_desc}, but not where a tap can reach it: "
                    + "; ".join(u["why"] for u in unreachable)
                )
                if web_cut_short:
                    # Still true, and still the caller's to know: the page
                    # search ran out before the sweep, so a reachable copy on a
                    # page was not ruled out (CodeRabbit on #855).
                    result["detail"] += f". {WEB_CUT_SHORT_MISS_NOTE}"
            return result

        # One control and its own parts -- an icon, a title -- are one match.
        folded: list[UIElement] = []
        if len(matches) > 1:
            matches, folded = _fold_nested_matches(matches)

        # Several, on a simulator: drop the ones a tap could not reach before
        # calling it ambiguous (#816). With Settings' search open the root's
        # "Accessibility" row stays in the tree behind the suggestion of the
        # same name, and only the suggestion can be tapped.
        excluded: list[UIElement] = []
        marked: list[UIElement] | None = None
        narrowed = False
        if len(matches) > 1 and not pushed and self._checks_landing(resolved):
            matches, excluded, marked = await self._drop_occluded(resolved, matches)
            narrowed = len(matches) == 1

        if len(matches) == 1:
            el = matches[0]

            # A web element comes from the overlay, not the tree, so it gets its
            # own path: confirm it is still where it was read, then tap. The
            # stability re-fetch below cannot help here -- re-reading the tree
            # returns the same overlay, because the tree never saw the page.
            if (el.extra_attrs or {}).get("source") in ("web-inspector", "web-probe"):
                if not await self._web_element_still_there(resolved, el):
                    self._web_overlay.pop(resolved, None)
                    return {
                        "status": "not_found",
                        "reason": "stale_web_content",
                        "message": (
                            f"'{el.label}' was read from web content that has since "
                            "moved, been covered or navigated away. The stale "
                            "elements have been dropped; call get_web_content again "
                            "to re-read the page."
                        ),
                    }
                cx, cy = get_tap_point(el)
                # A transition still running swallows a tap on web content as
                # surely as on native; the position check above cannot see it.
                web_settled_ms = None
                if self._checks_landing(resolved) and not skip_stability_check:
                    web_settled_ms = await self._settle_if_just_changed(resolved)
                await self._input_backend(resolved).tap(resolved, cx, cy, **hold)
                self._invalidate_ui_cache(resolved)
                result = {
                    "status": "ok",
                    "tapped": {
                        "type": el.type, "label": el.label,
                        "x": cx, "y": cy,
                        "source": (el.extra_attrs or {}).get("source"),
                    },
                }
                if web_settled_ms is not None:
                    result["waited_for_settle_ms"] = web_settled_ms
                _note_collapsed(result, folded)
                _note_excluded(result, excluded)
                _note_equivalence(result, element_type, el)
                _note_deepened(result, deepened, shallow_depth)
                if sweep.get("attempted"):
                    result["scroll"] = _scroll_report(sweep, scroll_to_find)
                return result

            # Value check for switches/toggles: skip tap if already in desired state
            if value is not None and not el.value and self._served_by_wda(resolved):
                # WDA's element query carries no values, so the match read
                # here has none -- and treating that as "not set" taps a switch
                # that may already be on, toggling it off (F36). Ask for the
                # attribute itself; if even that cannot be read, refuse rather
                # than guess, since a guess flips real state.
                read = await self.wda_client.element_value(
                    resolved, identifier=el.identifier, label=el.label or None,
                    center=get_center(el),
                )
                if read is None:
                    raise DeviceError(
                        f"Could not read the current value of "
                        f"{el.label or el.identifier!r} through WDA, so a "
                        f"value-aware tap cannot tell whether it is already "
                        f"{value!r}. Tap without value= to toggle it.",
                        tool=self._backend_name(resolved),
                    )
                el = el.model_copy(update={"value": read})
            if value is not None:
                current_value = el.value or ""
                if current_value == value:
                    result = {
                        "status": "already_set",
                        "value": current_value,
                        "element": {
                            "label": el.label,
                            "type": el.type,
                            "identifier": el.identifier,
                        },
                    }
                    _note_collapsed(result, folded)
                    _note_excluded(result, excluded)
                    return result

            cx, cy = get_tap_point(el)

            # Home indicator obstruction check: if the element's tap point
            # falls in the bottom safe area (home indicator zone), try to
            # scroll it into view before tapping.
            screen_height = self._get_screen_height_from_elements(elements)
            screen_width = self._get_screen_width_from_elements(elements)
            # A filtered element list may not include the Application
            # element, in which case the height is unknown and the
            # home-indicator check below is skipped rather than guessed. The
            # per-model table that used to answer here was wrong for every
            # model it listed (#210) and has been removed.
            screen_width = screen_width or 393
            if screen_height and self._is_obscured_by_home_indicator(el, screen_height):
                logger.info(
                    "tap_element: element '%s' obscured by home indicator — scrolling into view",
                    el.label or el.identifier,
                )
                scrolled_el = await self._scroll_element_into_view(
                    resolved, label, label_contains, label_prefix,
                    identifier, element_type,
                    screen_height, screen_width, pushed=pushed,
                )
                if scrolled_el is not None:
                    el = scrolled_el
                    cx, cy = get_tap_point(el)
                else:
                    logger.warning(
                        "tap_element: scroll-into-view failed for '%s' (fixed-position). "
                        "Tapping at original coordinates.",
                        el.label or el.identifier,
                    )

            # Stability check: ensure element has stopped moving/animating
            # Skip for static elements (tab bars, nav bars) to avoid expensive tree fetches
            unsettled_ms: int | None = None
            # Not after a pushed read: the push reader answers only once the
            # device has stopped sending changes (or with the newest complete
            # tree after its settle bound), so the read is already the settled
            # screen, and a second ~2 s read would only repeat it (#664).
            if not skip_stability_check and not pushed:
                # Get initial position
                initial_frame = el.frame
                await asyncio.sleep(0.1)

                async def recheck() -> list[UIElement]:
                    """The element again, uncached. Found only deep: re-queried
                    there, the session still at that depth, with no /source
                    fallback -- a shallow miss would fall back to an unfiltered
                    read that cannot see it either. Both re-checks use this
                    (CodeRabbit, #474)."""
                    if deepened is not None:
                        found, _ = await self._wda_direct_query(
                            resolved, label=filter_label, identifier=identifier,
                            element_type=element_type,
                        )
                        return found
                    found, _ = await self.get_ui_elements(
                        resolved,
                        use_cache=False,
                        filter_label=filter_label,
                        filter_identifier=identifier,
                        filter_type=element_type,
                        snapshot_depth=read_depth,
                    )
                    return found

                # Re-fetch UI and find element again (bypass cache to detect changes!)
                elements_check = await recheck()

                matches_check = find_element(
                    elements_check, label=label,
                    label_contains=label_contains,
                    label_prefix=label_prefix,
                    identifier=identifier,
                    element_type=element_type,
                )

                # Folded as the first read was, or a part listed before its
                # control is taken for the target (#490 review, CodeRabbit).
                matches_check, _ = _fold_nested_matches(matches_check)
                def gone_again() -> dict:
                    """The fast path saw the target vanish, and a re-check finds
                    it gone too: pressing where an earlier read put it would
                    tap whatever is there now, and answer ok (CodeRabbit)."""
                    result = {
                        "status": "not_found",
                        "detail": (f"'{el.label or el.identifier or el.type}' moved or "
                                   "vanished while quern looked for it, and is not on "
                                   "screen now -- read the screen and try again"),
                    }
                    if sweep.get("attempted"):
                        result["scroll"] = _scroll_report(sweep, scroll_to_find)
                    return result

                def lost_among(fresh: list[UIElement]) -> dict:
                    """A target chosen from several moved, and a fresh read
                    cannot say which of its matches it is now: tapping the
                    first would be a guess (CodeRabbit on #838)."""
                    result = {
                        "status": "ambiguous",
                        "matches": [{"label": m.label, "type": m.type,
                                     "identifier": m.identifier} for m in fresh],
                        "message": (f"'{el.label or el.identifier or el.type}' moved "
                                    "while quern looked for it, and a fresh read could "
                                    "not tell which match it is now -- read the screen "
                                    "and try again"),
                    }
                    _note_excluded(result, excluded)
                    return result

                async def follow(fresh: list[UIElement],
                                 chosen: UIElement) -> list[UIElement] | dict:
                    """`fresh`, or for a target chosen from several only the
                    one it is -- or the answer to give when it is gone or
                    cannot be told apart."""
                    if not narrowed:
                        return fresh
                    kept = await self._still_chosen(resolved, fresh, chosen)
                    if kept is None:
                        return lost_among(fresh)
                    return kept or gone_again()

                followed = await follow(matches_check, el)
                if isinstance(followed, dict):
                    return followed
                matches_check = followed

                vanished = _FAST_PATH_NOTE.get() == _VANISHED_NOTE
                if not matches_check and vanished:
                    return gone_again()
                if matches_check:
                    # Check if position changed (element is animating)
                    current_frame = matches_check[0].frame
                    if current_frame != initial_frame:
                        logger.debug(
                            "Element position changed (animating), waiting for stability: %s -> %s",
                            initial_frame, current_frame
                        )

                        # The element is known to be moving, so wait for it to
                        # stop rather than guessing how long that takes. If it
                        # never stops the tap still goes ahead -- the position
                        # is re-read below either way, and refusing would make
                        # any screen with an animation untappable.
                        stability = await self.wait_for_settle(udid=resolved, timeout=3.0)
                        if not stability["settled"]:
                            logger.info(
                                "tap_element: screen never settled (%s) — tapping "
                                "the last known position",
                                stability.get("reason"),
                            )

                        # Re-fetch one more time to get final position (bypass cache again)
                        elements_final = await recheck()

                        matches_final = find_element(
                            elements_final, label=label,
                            label_contains=label_contains,
                            label_prefix=label_prefix,
                            identifier=identifier,
                            element_type=element_type,
                        )
                        matches_final, _ = _fold_nested_matches(matches_final)
                        followed = await follow(matches_final, matches_check[0])
                        if isinstance(followed, dict):
                            return followed
                        matches_final = followed
                        if not matches_final and vanished:
                            return gone_again()
                        if matches_final:
                            # Still moving if the target itself moved between
                            # the read before the wait and the one after -- a
                            # check on the target, not the whole screen, so a
                            # spinner elsewhere or a capture that failed does
                            # not count, and a whole-screen settle that was
                            # fooled still does (#529, review). Said on the
                            # answer, not only the log: a bare ok hid it.
                            if matches_final[0].frame != current_frame:
                                unsettled_ms = round(stability.get("elapsed_ms") or 0)
                            el = matches_final[0]
                        else:
                            # Not found again: tap where it was last seen, the
                            # re-check -- not the first read, which the
                            # re-check already showed was out of date (review).
                            # One with no frame has no point to tap: say it
                            # moved or left, not an error (CodeRabbit).
                            if not matches_check[0].frame:
                                return gone_again()
                            el = matches_check[0]
                        cx, cy = get_tap_point(el)

            settled_ms = None
            # A phone read through its tree push can ask the phone what is at
            # the point too (#664): a tap there answered ok for an overlay's.
            # Not the settle wait, which would read through WDA.
            if self._checks_landing(resolved) or pushed:
                if not skip_stability_check and not pushed:
                    settled_ms = await self._settle_if_just_changed(resolved)
                _LANDING_UNCHECKED.set(None)
                obstruction = await self._obstruction(resolved, el, cx, cy, pushed=pushed)
                if obstruction is not None:
                    # Not tapped: what is there would take the tap. Reported
                    # rather than tapped through -- that answered "ok" for a
                    # tap a menu item, a bar or nothing at all received.
                    result = {
                        "status": "obstructed",
                        "target": {"label": el.label, "type": el.type,
                                   "identifier": el.identifier, "x": cx, "y": cy},
                        **obstruction,
                    }
                    _note_collapsed(result, folded)
                    _note_excluded(result, excluded)
                    if settled_ms is not None:
                        result["waited_for_settle_ms"] = settled_ms
                    if unsettled_ms is not None:
                        result["target_moving"] = True
                        result["waited_for_rest_ms"] = unsettled_ms
                    if unsettled_ms is not None and result.get("reason") == "covered":
                        # Not covered: the target never held still, so its last
                        # frame no longer has it under the point (#529). Said
                        # as that, or the detail sends the caller to scroll or
                        # dismiss something that is not there (review). An
                        # off-screen refusal keeps its own reason and remedy
                        # -- nothing covers it (CodeRabbit).
                        result["reason"] = "moving"
                        result["detail"] = (
                            f"'{el.label or el.identifier or el.type}' was still moving "
                            f"after {unsettled_ms}ms, and where it was last read "
                            f"{covering_name(result)} is now: not tapped. Wait for it to "
                            f"stop, then read the screen and tap again.")
                    if sweep.get("attempted"):
                        result["scroll"] = _scroll_report(sweep, scroll_to_find)
                    return result

            # Another control holding the point, layered with the target: the
            # push cannot say which is on top, so the tap goes ahead and says
            # whether the screen changed (#781's dropped-phone run).
            shared: list[UIElement] = []
            shared_before: tuple | None = None
            if pushed:
                cached = self._ui_cache.get(resolved)
                screen = (cached[0] if cached and self._ui_cache_backend.get(resolved)
                          == self.coredevice_ax.TOOL_NAME else None)
                shared = _sharing_the_point(el, cx, cy, screen)
                if shared:
                    shared_before = await self._frame_for_check(resolved)

            await self._input_backend(resolved).tap(resolved, cx, cy, **hold)
            self._invalidate_ui_cache(resolved)  # UI changed

            # Future enhancement: Post-tap verification
            # if verify_disappears:
            #     await asyncio.sleep(0.2)
            #     elements_verify, _ = await self.get_ui_elements(resolved)
            #     matches_verify = find_element(
            #         elements_verify, label=label,
            #         identifier=identifier, element_type=element_type,
            #     )
            #     if matches_verify:
            #         logger.warning("Element still present after tap, may have failed")
            #         # Could retry here if retry_attempts > 1

            result = {
                "status": "ok",
                "tapped": {
                    "label": el.label,
                    "type": el.type,
                    "identifier": el.identifier,
                    "x": cx,
                    "y": cy,
                },
            }
            if value is not None:
                result["previous_value"] = el.value or ""
                result["requested_value"] = value
            if settled_ms is not None:
                result["waited_for_settle_ms"] = settled_ms
            if unsettled_ms is not None:
                # The same fields Android's fast path answers with (#514).
                result["target_moving"] = True
                result["waited_for_rest_ms"] = unsettled_ms
                result["warning"] = (
                    f"The target was still moving after {unsettled_ms}ms; it was "
                    f"tapped where it was last read, which may not be where it is "
                    f"now -- check the screen before relying on this tap.")
            if shared:
                await self._note_shared_point(resolved, result, el, cx, cy, shared,
                                              shared_before)
            if unchecked := _LANDING_UNCHECKED.get():
                _LANDING_UNCHECKED.set(None)
                result["landing_unchecked"] = True
                result["warning"] = (f"{result['warning']} {unchecked}"
                                     if result.get("warning") else unchecked)
            _note_collapsed(result, folded)
            _note_excluded(result, excluded)
            _note_equivalence(result, element_type, el)
            _note_merged_label(result, label, el, pushed)
            _note_deepened(result, deepened, shallow_depth)
            if sweep.get("attempted"):
                result["scroll"] = _scroll_report(sweep, scroll_to_find)
            return result

        # A failed tap is never retried here (#74). A tap that timed out may
        # still have landed, and a second one acts twice -- a row opened and
        # closed again, a toggle back where it started -- which reads as
        # success. `CommandOutcomeUnknownError.changes_state` is the rule.

        # Multiple matches — return ambiguous
        match_list = []
        for i, el in enumerate(matches):
            entry: dict = {
                "label": el.label,
                "type": el.type,
                "identifier": el.identifier,
            }
            if el.frame:
                cx, cy = get_center(el)
                entry["center_x"] = cx
                entry["center_y"] = cy
            if marked is not None and i < len(marked) and marked[i].occluded is not None:
                # Checked: which of them a tap would reach (#816). Unset is
                # could-not-tell, as on get_ui_tree occlusion=true.
                entry["occluded"] = marked[i].occluded
                if marked[i].occluded_by is not None:
                    entry["occluded_by"] = marked[i].occluded_by
            match_list.append(entry)

        result = {
            "status": "ambiguous",
            "matches": match_list,
            "message": (
                f"Found {len(matches)} matches, "
                "specify element_type or identifier to narrow"
            ),
        }
        # Android's sweep can find a name below the fold and only then learn
        # it is ambiguous (#512): the swipe happened, so say so (review).
        if sweep.get("attempted"):
            result["scroll"] = _scroll_report(sweep, scroll_to_find)
        return result

    async def _connected_web_inspector(self):
        """The shared Web Inspector connection, opening one if needed.

        A connection the daemon drops during its handshake is opened once
        more: seen under heavy load, where the first get_web_content answered
        500 and a retry worked (#818). Nothing has been asked of a page by
        then, so the second try cannot act twice. A second drop is reported.
        """
        from server.device.web.webinspector import HandshakeDropped, SimulatorWebInspector

        dead = None
        try:
            async with self._web_inspector_lock:
                if self._web_inspector is not None and getattr(self._web_inspector, "lost", False):
                    # Died since it was cached -- a simulator shut down under
                    # it. Every caller that sees the failure drops it; this is
                    # for the ones that swallow it, which otherwise kept a dead
                    # connection.
                    dead, self._web_inspector = self._web_inspector, None
                if self._web_inspector is None:
                    inspector = SimulatorWebInspector()
                    try:
                        await inspector.connect()
                    except HandshakeDropped:
                        logger.info("webinspector: the handshake was dropped; connecting again",
                                    exc_info=True)
                        inspector = SimulatorWebInspector()
                        await inspector.connect()
                    self._web_inspector = inspector
                return self._web_inspector
        finally:
            # Out of the cache by now, so nothing else will close it -- also
            # when the replacement failed to connect (CodeRabbit on #858).
            if dead is not None:
                with contextlib.suppress(Exception):
                    await dead.close()

    async def _close_web_inspector(self) -> None:
        async with self._web_inspector_lock:
            inspector, self._web_inspector = self._web_inspector, None
        if inspector is not None:
            try:
                await inspector.close()
            except Exception:
                logger.debug("web inspector close failed", exc_info=True)

    async def _clear_web_input(self, udid: str) -> bool:
        """Empty the focused web input through the Web Inspector, if it can.

        Measured against a 55-character field: 6ms, where the same clear by
        keystroke costs ~3.5s. Not a replacement for the keystroke path, which
        is the only one that works where the Inspector sees nothing -- an
        ASWebAuthenticationSession reports no connected application at all, and
        that is the OAuth form every app has.
        """
        if self._is_android(udid):
            return False
        if self._is_physical(udid):
            return await self._on_phone_inspector(udid, self._clear_on_phone, False)
        from server.device.web.web_content import _is_app
        from server.device.web.webinspector import simulator_udid_for_application

        booted = await self._booted_simulator_count()
        require_match = booted is None or booted > 1

        async def attempt() -> bool:
            async with self._web_inspector_op_lock:
                inspector = await self._connected_web_inspector()
                for application in await inspector.connected_applications():
                    app_id = application.get("application_id")
                    if not app_id or not _is_app(application):
                        continue
                    # The socket carries no UDID. Without this, a focused input
                    # on another booted simulator would be cleared instead --
                    # and reported as success, so the field actually asked about
                    # would be left alone.
                    owner = await simulator_udid_for_application(app_id)
                    if owner != udid and (owner is not None or require_match):
                        continue
                    for page in await inspector.pages(app_id):
                        # Only a page on screen is asked to act, and only the
                        # one with an input focused does. A Safari tab in the
                        # background keeps its focus, and its field was emptied
                        # instead; a page another connection holds never
                        # answers, and held the clear for the connection's
                        # timeout (#716).
                        if not await inspector.on_screen(app_id, page["page_id"]):
                            continue
                        if await inspector.clear_focused_input(app_id, page["page_id"]):
                            return True
            return False

        for retry in (False, True):
            try:
                if await attempt():
                    return True
            except Exception:
                logger.debug("web input clear via the inspector failed",
                             exc_info=True)
            if retry:
                break
            # The connection is long-lived and can be dead by the time it is
            # used -- the symptom is an incomplete read, not an error on
            # connect. Reconnect once before falling back to keystrokes, which
            # cost ~63ms per character against this path's 6ms.
            await self._close_web_inspector()
        return False

    async def wait_for_settle(
        self,
        udid: str | None = None,
        timeout: float = 10.0,
    ) -> dict:
        """Wait until the screen stops changing.

        The answer no sleep can give: the same screen settles in a fraction of a
        second when cached and takes arbitrarily longer on a cold load, so a
        constant is always both too long and too short.
        """
        from server.device.settle import wait_settled

        resolved = await self.resolve_udid(udid)

        async def capture() -> bytes | None:
            try:
                # Raw, not the processed screenshot: this decodes and downscales
                # each frame itself, so paying to resize and re-encode first is
                # ~62ms of waste on a ~114ms capture, three times per wait.
                return await self.raw_screenshot(resolved)
            except Exception:
                logger.debug("settle: screenshot failed", exc_info=True)
                return None

        result = await wait_settled(capture, timeout=timeout)
        return {
            "settled": result.settled,
            "elapsed_ms": round(result.elapsed_ms, 1),
            "frames": result.frames,
            "last_change": (round(result.last_change, 5)
                            if result.last_change is not None else None),
            "reason": result.reason,
            "udid": resolved,
        }

    async def _sweep_web_content(
        self, udid: str, native: list[dict],
    ) -> WebSweepResult:
        """Find on-screen content by hit-testing, aimed with a screenshot.

        The route of last resort, and the only one for a web view that no
        process publishes for inspection. Full scale rather than the default
        half: the aiming is Vision text recognition, and halving the pixels
        costs it the small text.
        """
        from server.device.web.web_probing import sweep_web_content

        async def capture() -> bytes | None:
            try:
                image, _ = await self.screenshot(udid=udid, format="png", scale=1.0)
            except Exception:
                logger.debug("web sweep: screenshot failed", exc_info=True)
                return None
            return image

        return await sweep_web_content(
            udid, self._ui_backend(udid).describe_point, capture, native,
        )

    async def web_page_urls(self, udid: str) -> list[dict] | None:
        """Every inspectable page on this device, with the process hosting it.

        The process is carried, not discarded: several applications are
        connected at once -- the app under test and com.apple.SafariViewService,
        which hosts its out-of-process web views -- so a URL alone cannot say
        which of them is showing the page.

        Costs one Web Inspector round trip and no probes, which is what makes a
        URL usable as a landmark. Silent on failure: a screen identified by
        native landmarks must not stop being identifiable because the Inspector
        is unreachable.
        """
        from server.device.web.web_content import _is_app
        from server.device.web.webinspector import simulator_udid_for_application

        if self._is_android(udid):
            # Not "no pages" -- no listing at all. Android's tree already holds
            # web content, so nothing here can speak to what is on screen.
            return None
        if self._is_physical(udid):
            async def urls(inspector: PhoneWebInspector) -> list[dict]:
                return await inspector.page_urls()
            return await self._on_phone_inspector(udid, urls, None)
        booted = await self._booted_simulator_count()
        require_match = booted is None or booted > 1
        try:
            # The same lock the content path takes. The connection is shared and
            # the protocol interleaves replies, so a listing running alongside a
            # read would consume its messages.
            async with self._web_inspector_op_lock:
                inspector = await self._connected_web_inspector()
                urls: list[dict] = []
                for application in await inspector.connected_applications():
                    app_id = application.get("application_id")
                    # WebKit's own helper processes are not the app under test.
                    if not app_id or not _is_app(application):
                        continue
                    # The socket carries no UDID, so with several simulators
                    # booted a page could belong to another one. Attributing it
                    # is the same rule get_web_content applies before returning
                    # anyone's content as this device's.
                    owner = await simulator_udid_for_application(app_id)
                    if owner != udid and (owner is not None or require_match):
                        continue
                    process = application.get("bundle_id")
                    for page in await inspector.pages(app_id):
                        url = page.get("url")
                        if url:
                            urls.append({"url": str(url), "process": process})
            return urls
        except Exception:
            logger.debug("could not list web pages for identification", exc_info=True)
            # None, not []: an empty list means the device genuinely has no
            # inspectable page, which is evidence. A failure is not.
            return None

    async def _booted_simulator_count(self) -> int | None:
        """How many simulators are booted, or None if that cannot be determined.

        None rather than 0: callers use this to decide whether an unattributable
        Web Inspector connection is safe to trust, and a failed count read as
        "one simulator" turns that into a yes.
        """
        try:
            devices = await self.simctl.list_devices()
        except Exception:
            logger.debug("could not count booted simulators", exc_info=True)
            return None
        return sum(1 for d in devices if str(getattr(d, "state", "")).lower().endswith("booted"))

    async def get_web_content(
        self,
        udid: str | None = None,
        bundle_id: str | None = None,
        hints: list | None = None,
    ) -> dict:
        """Read web content the accessibility tree cannot see.

        A `WKWebView` is absent from the tree walk entirely on iOS simulators,
        so a screen built around one looks empty apart from its native chrome.
        The Web Inspector can read the DOM, but reports geometry in page space;
        this pairs the two, returning elements with real screen frames.

        On a simulator, through its Web Inspector socket; on a physical
        iPhone read without WDA, through the phone's Web Inspector service
        (#708, `_web_content_on_phone`). Android's accessibility tree already
        descends into `WebView`, and so does WDA's on a phone it reads, so
        there the ordinary UI tree is the right tool.
        """
        from server.device.web.web_content import collect_web_content, from_probe
        from server.device.web.webinspector import (
            ConnectionLost,
            WebInspectorError,
            simulator_udid_for_application,
        )

        resolved = await self.resolve_udid(udid)
        if self._is_android(resolved):
            raise DeviceError(
                "get_web_content is for iOS simulators. Android's accessibility "
                "tree already includes WebView contents, so use get_ui_tree.",
                tool="web-content",
            )
        if self._is_physical(resolved):
            return await self._web_content_on_phone(resolved, bundle_id, hints)
        if self._served_by_wda(resolved):
            # Its fallback hit-tests point by point through the backend, and
            # WDA has no point lookup: each probe would be a full /source. Nor
            # is it needed -- XCUITest enumerates web views itself, so the WDA
            # tree already carries the content this exists to find (#336).
            raise DeviceError(
                "This simulator is in WDA mode, and its get_ui_tree already "
                "includes web content -- XCUITest enumerates web views itself. "
                "Use get_ui_tree, or stop_driver to use get_web_content.",
                tool="web-content",
            )

        # Deliberately the unmerged read. get_ui_elements would fold in the
        # previous overlay, and those elements feed page-title ranking,
        # app_frame and the candidate origins -- so a stale read would help
        # decide where the next one thinks the page is.
        elements, resolved = await self._native_ui_elements(resolved)
        native = [
            {"type": e.type, "AXLabel": e.label, "frame": e.frame}
            for e in elements if e.frame
        ]

        # More than one booted simulator means the connection cannot be steered
        # by UDID, so attribution stops being advisory and becomes required. An
        # unknown count is treated the same way: it cannot rule the risk out.
        booted = await self._booted_simulator_count()
        require_match = booted is None or booted > 1

        async def attempt() -> dict:
            inspector = await self._connected_web_inspector()
            return await collect_web_content(
                resolved, bundle_id, self._ui_backend(resolved).describe_point,
                inspector, native,
                attribute_udid=simulator_udid_for_application,
                require_device_match=require_match,
                hints=hints,
            )

        # One transaction at a time: the connection is shared, and a retry
        # closes it. Concurrent callers would read each other's replies.
        async with self._web_inspector_op_lock:
            try:
                retried = False
                try:
                    result = await attempt()
                except ConnectionLost:
                    # The cached connection died -- a simulator shut down under
                    # it. A read asks nothing of a page, so it is read again on
                    # a fresh connection rather than failed.
                    logger.info("webinspector: the connection was lost; connecting again",
                                exc_info=True)
                    await self._close_web_inspector()
                    result = await attempt()
                    retried = True
                # A reused connection can outlive the app it was reporting on --
                # the simulator reboots, the app relaunches -- and the symptom is
                # an empty application list rather than an error. Retry once on a
                # fresh connection before believing it -- unless the answer came
                # from one already: one retry in all (CodeRabbit on #858).
                if (not retried and not result.get("pages")
                        and not result.get("device_mismatch")):
                    await self._close_web_inspector()
                    result = await attempt()
            except WebInspectorError as exc:
                await self._close_web_inspector()
                raise DeviceError(
                    f"could not reach the simulator's Web Inspector: {exc}",
                    tool="web-content",
                ) from exc

        if result.get("device_mismatch"):
            raise DeviceError(result["reason"], tool="web-content")

        result["route"] = "inspector" if result.get("elements") else None

        # Nothing came back through the Inspector. That is not necessarily a
        # failure: an ASWebAuthenticationSession is presented with no connected
        # application at all, so the OAuth screen every app has is exactly the
        # one the Inspector cannot describe. Hit-testing still reaches it, so
        # sweep for the content directly. The elements are already in screen
        # coordinates -- there is no page space to anchor.
        if not result.get("elements"):
            swept = await self._sweep_web_content(resolved, native)
            result["probes"] += swept.probes
            result["sweep_ms"] = round(swept.elapsed_ms, 1)
            if swept.elements:
                result["elements"] = from_probe(swept.elements)
                result["route"] = "probe"
                # Why the Inspector did not answer, kept: the sweep answering
                # is not the Inspector having seen nothing, and erasing this is
                # how a refusal over background services read as "no page" (#817).
                result["inspector_reason"] = result.get("reason")
                result["reason"] = None
                result["truncated"] = swept.truncated
            elif swept.reason:
                result["reason"] = (
                    f"{result.get('reason') or 'the Web Inspector returned nothing'}; "
                    f"hit-testing found nothing either ({swept.reason})"
                )

        result["udid"] = resolved
        # Make the elements addressable by label through the ordinary UI path.
        self._store_web_overlay(resolved, result.get("elements") or [])
        return result

    async def _on_phone_inspector(
            self, udid: str, use: Callable[[PhoneWebInspector], Awaitable[_T]],
            failed: _T) -> _T:
        """`use(inspector)` on the phone's Web Inspector (#708), or `failed`
        when it cannot be asked: a phone WDA reads, or one whose Inspector is
        off or not answering. Silent, as these callers' simulator paths are --
        a fallback or an identification must not fail because of it."""
        from server.device.web.phone_webinspector import PhoneWebInspector, bounded

        if self._device_tree_reader(udid) is None:
            return failed
        usb = await self.get_libimobiledevice_udid(udid) or udid

        async def run() -> _T:
            async with PhoneWebInspector(usb) as inspector:
                return await use(inspector)
        try:
            return await bounded(run())
        except Exception:
            logger.debug("the phone's Web Inspector could not be asked", exc_info=True)
            return failed

    @staticmethod
    async def _clear_on_phone(inspector: PhoneWebInspector) -> bool:
        """Every page asked; only the one with an input focused acts."""
        from server.device.web.web_content import _is_app

        for app in await inspector.connected_applications():
            if not _is_app(app):
                continue
            for page in await inspector.pages(app["application_id"]):
                if await inspector.clear_focused_input(app["application_id"], page["page_id"]):
                    return True
        return False

    async def _web_content_on_phone(self, resolved: str, bundle_id: str | None,
                                    hints: list | None) -> dict:
        """`get_web_content` on a physical iPhone (#708): the phone's Web
        Inspector service, through pymobiledevice3 with no Xcode, the page
        collected with the simulator's own script and placed on screen with
        the push's hit-test. Measured on an iPhone 11 against the probe's
        web view: listed in 1.2 s, its five elements collected in 0.1 s.

        Not the simulator path's point-by-point sweep when the Inspector
        returns nothing: on a phone each hit-test is a round trip of its own.
        """
        from server.device.web.phone_webinspector import PhoneWebInspector, bounded
        from server.device.web.web_content import collect_web_content

        if self._device_tree_reader(resolved) is None:
            raise DeviceError(
                "This iPhone's screen is read through WebDriverAgent, and its "
                "get_ui_tree already includes web content -- XCUITest enumerates web "
                "views itself. Use get_ui_tree.", tool="web-content")
        # The whole screen, so the push answers it: any other read goes to
        # WDA, which a phone read without it has none of (CodeRabbit on #715).
        elements, resolved = await self._native_ui_elements(resolved, whole_screen=True)
        native = [{"type": e.type, "AXLabel": e.label, "frame": e.frame}
                  for e in elements if e.frame]
        # The Web Inspector is a lockdown service, reached by the phone's own
        # UDID; a CoreDevice UUID is not one usbmux knows.
        usb = await self.get_libimobiledevice_udid(resolved) or resolved

        async def collect() -> dict:
            async with PhoneWebInspector(usb) as inspector:
                return await collect_web_content(
                    resolved, bundle_id, self.coredevice_ax.describe_point,
                    inspector, native, hints=hints)

        result = await bounded(collect())
        result["route"] = "inspector" if result.get("elements") else None
        # The connection is the phone's own: no other device's page can answer.
        result["device_verified"] = True
        result["udid"] = resolved
        self._store_web_overlay(resolved, result.get("elements") or [])
        return result

    async def evaluate_web_js(self, script: str, udid: str | None = None,
                              bundle_id: str | None = None, page_id: int | None = None,
                              timeout: float = 10.0) -> dict:
        """Run the caller's script in a web page and say what it gave (#713).

        The page is `page_id` when given, as `get_web_content` lists it, and
        otherwise the one page on screen. The answer is `scripts.run_script`'s
        -- `threw`, then `exception` or `type`/`value` -- with the page it ran in.
        """
        from server.device.web.scripts import run_script

        resolved = await self.resolve_udid(udid)
        try:
            result = await self._on_web_page(
                resolved, "evaluate_web_js", bundle_id, page_id, timeout,
                lambda page: run_script(page.send, script))
        finally:
            # Whatever the script did -- or had done when it stopped answering --
            # the page, and the web elements read from it, may have changed.
            self._invalidate_ui_cache(resolved)
        result["udid"] = resolved
        return result

    async def get_web_console(self, udid: str | None = None, bundle_id: str | None = None,
                              page_id: int | None = None, timeout: float = 10.0,
                              levels: list[str] | None = None) -> dict:
        """A web page's recent console messages, read on demand (#714).

        WebKit keeps about the last `console.WINDOW` messages of each page and
        replays them to an inspector that enables the Console domain, so this
        reads them and lets go: nothing stays attached to the page.
        """
        from server.device.web import console

        async def read(page: _WebPage) -> dict:
            messages = await page.console()
            entries = [console.entry(m) for m in messages]
            kept = [e for e in entries if not levels or e.get("level") in levels]
            out: dict = {"messages": kept, "count": len(kept), "read": len(entries)}
            if len(entries) >= console.NEAR_WINDOW:
                out["note"] = (
                    f"WebKit keeps about the last {console.WINDOW} messages of a page, and "
                    f"{len(entries)} were there: older ones may be gone.")
            return out

        resolved = await self.resolve_udid(udid)
        result = await self._on_web_page(resolved, "get_web_console", bundle_id, page_id,
                                         timeout, read)
        result["udid"] = resolved
        return result

    async def _on_web_page(self, udid: str, tool: str, bundle_id: str | None,
                           page_id: int | None, timeout: float,
                           act: Callable[[_WebPage], Awaitable[dict]]) -> dict:
        """`act` on the page a web call names (#713, #714): `page_id` when
        given, else the one page on screen, through the simulator's Web
        Inspector or the phone's. The answer carries the page as well."""
        if self._is_android(udid):
            raise DeviceOperationUnsupportedError(
                f"{tool} runs in an iOS web view, through the Web Inspector. Android's "
                "WebView is not reachable this way.", tool=_WEB_JS)
        if self._is_physical(udid):
            return await self._on_phone_page(udid, bundle_id, page_id, timeout, act)
        return await self._on_simulator_page(udid, bundle_id, page_id, timeout, act)

    async def _on_simulator_page(self, udid: str, bundle_id: str | None, page_id: int | None,
                                 timeout: float,
                                 act: Callable[[_WebPage], Awaitable[dict]], *,
                                 wait: float | None = None) -> dict:
        """Run `act` on the page. `wait`: how long to wait for another web call
        to let go of the connection, TimeoutError past it; None waits as long
        as that call takes."""
        from server.device.web.scripts import NoAnswer
        from server.device.web.web_content import _is_app
        from server.device.web.webinspector import (
            ConnectionLost,
            WebInspectorError,
            simulator_udid_for_application,
        )

        booted = await self._booted_simulator_count()
        require_match = booted is None or booted > 1

        async def choose():
            inspector = await self._connected_web_inspector()
            apps = []
            for app in await inspector.connected_applications():
                if not (_is_app(app) or app.get("bundle_id") == bundle_id):
                    continue
                # The socket carries no UDID: a page on another booted
                # simulator must not be acted on for this one.
                owner = await simulator_udid_for_application(app.get("application_id"))
                if owner == udid or (owner is None and not require_match):
                    apps.append(app)
            app, page = await _choose_web_page(
                apps, inspector.pages, inspector.on_screen, bundle_id, page_id)
            return inspector, app, page

        lock = self._web_inspector_op_lock
        # In this task, not wait_for's: on Python 3.11 wait_for can return an
        # acquire that finished as the caller was cancelled, and the call then
        # went on for a client that had gone (CodeRabbit on #856).
        async with asyncio.timeout(wait):
            await lock.acquire()
        try:
            try:
                try:
                    inspector, app, page = await choose()
                except ConnectionLost:
                    # The cached connection died under it -- a simulator shut
                    # down. Nothing has been asked of a page yet, so one more
                    # try on a fresh connection cannot act twice.
                    logger.info("webinspector: the connection was lost; connecting again",
                                exc_info=True)
                    await self._close_web_inspector()
                    inspector, app, page = await choose()
            except WebInspectorError as e:
                # A dead connection stays cached otherwise, and every later
                # call fails on it the same way (CodeRabbit on #720).
                await self._close_web_inspector()
                raise DeviceError(f"the simulator's Web Inspector: {e}", tool=_WEB_JS) from e
            deadline = time.monotonic() + timeout

            def left() -> float | None:
                remaining = deadline - time.monotonic()
                return remaining if remaining > 0 else None

            async def send(method: str, params: dict) -> dict | None:
                remaining = left()
                if remaining is None:
                    return None
                return await inspector.send_command(
                    app["application_id"], page["page_id"], method, params, timeout=remaining)

            async def history() -> list[dict]:
                remaining = left()
                messages = None if remaining is None else await inspector.console_history(
                    app["application_id"], page["page_id"], timeout=remaining)
                if messages is None:
                    raise NoAnswer
                return messages
            try:
                outcome = await act(_WebPage(send, history))
            except WebInspectorError as e:
                # Not run again: the page may already have changed.
                await self._close_web_inspector()
                raise DeviceError(f"the simulator's Web Inspector: {e}", tool=_WEB_JS) from e
            except NoAnswer:
                raise DeviceError(_no_answer(page, timeout), tool=_WEB_JS) from None
        finally:
            lock.release()
        return {**_page_fields(app, page), **outcome}

    async def _on_phone_page(self, udid: str, bundle_id: str | None, page_id: int | None,
                             timeout: float,
                             act: Callable[[_WebPage], Awaitable[dict]]) -> dict:
        from server.device.web.phone_webinspector import CALL_TIMEOUT_S, PhoneWebInspector
        from server.device.web.scripts import NoAnswer
        from server.device.web.web_content import _is_app

        usb = await self.get_libimobiledevice_udid(udid) or udid

        async def shown(_app_id: str, _page_id: int) -> bool:
            return True                 # the phone lists only pages on screen

        async def run() -> dict:
            async with PhoneWebInspector(usb) as inspector:
                apps = [a for a in await inspector.connected_applications()
                        if _is_app(a) or a.get("bundle_id") == bundle_id]
                app, page = await _choose_web_page(apps, inspector.pages, shown, bundle_id,
                                                   page_id)

                async def send(method: str, params: dict) -> dict | None:
                    return await inspector.send_command(
                        app["application_id"], page["page_id"], method, params)

                async def history() -> list[dict]:
                    messages = await inspector.console_history(
                        app["application_id"], page["page_id"])
                    if messages is None:
                        raise NoAnswer
                    return messages
                try:
                    outcome = await asyncio.wait_for(act(_WebPage(send, history)), timeout)
                except (TimeoutError, NoAnswer):
                    raise DeviceError(_no_answer(page, timeout), tool=_WEB_JS) from None
                return {**_page_fields(app, page), **outcome}
        try:
            # The call's own bound, plus connecting and finding the page.
            return await asyncio.wait_for(run(), timeout + CALL_TIMEOUT_S)
        except TimeoutError as e:
            raise DeviceError(
                "the phone's Web Inspector did not answer while finding the page",
                tool=_WEB_JS) from e

    async def swipe(
        self,
        start_x: float,
        start_y: float,
        end_x: float,
        end_y: float,
        duration: float = 0.5,
        udid: str | None = None,
        edge: str | None = None,
        press: float = 0.0,
        hold: float = 0.0,
    ) -> str:
        """Swipe gesture. Returns the resolved udid.

        With `edge`, a swipe from that screen edge -- back, home, Control
        Centre, the notification shade (#251). It must start at the edge, on
        every backend, so it means the same thing on each.

        With `press`, the finger is held down at the start that many seconds
        before it moves: a press-then-drag, which drag-and-drop and reordering
        need and a plain swipe is not (#769). With `hold`, it rests still at
        the end before it lifts: a drag held at the screen edge, so the page
        turns under it, or a scroll that stops where the finger does. A
        backend that cannot hold still at either end (`press_drag`) refuses
        rather than sending a swipe that does something else.
        """
        if edge is not None:
            gestures.check_edge(edge)
        resolved = await self.resolve_udid(udid)
        backend = self._input_backend(resolved)
        name = getattr(backend, "TOOL_NAME", type(backend).__name__)
        if edge is not None and getattr(backend, "edge_swipes", False) is not True:
            raise DeviceOperationUnsupportedError(
                f"the {name} backend cannot send an edge swipe: a swipe from the edge "
                f"of a simulator is only the system's when the event says so, and "
                f"{name} has no way to (#251)", tool=name)
        # An iOS simulator takes an edge swipe only from an event flagged as
        # one, which only sim-bridge sets: WDA driving a simulator would drag
        # from the edge, answer ok, and nothing would happen (review).
        if (edge is not None and self._device_type(resolved) == DeviceType.SIMULATOR
                and getattr(backend, "edge_flag", False) is not True):
            raise DeviceOperationUnsupportedError(
                f"an edge swipe on a simulator needs sim-bridge, which flags the event "
                f"as one; the {name} backend cannot (#251)", tool=name)
        if (press or hold) and getattr(backend, "press_drag", False) is not True:
            raise DeviceOperationUnsupportedError(
                f"the {name} backend cannot hold a finger still before or after it "
                f"drags, so a swipe with press or hold would arrive as an ordinary "
                f"one", tool=name)
        await self._warn_if_input_is_suppressed(resolved)
        extra: dict = {"edge": edge} if edge is not None else {}
        if press:
            extra["press"] = float(press)
        if hold:
            extra["hold"] = float(hold)
        await backend.swipe(resolved, start_x, start_y, end_x, end_y, duration, **extra)
        self._invalidate_ui_cache(resolved)  # UI changed
        return resolved

    async def gesture(
        self,
        kind: str,
        *,
        x: float | None = None,
        y: float | None = None,
        label: str | None = None,
        identifier: str | None = None,
        element_type: str | None = None,
        scale: float | None = None,
        degrees: float | None = None,
        dx: float | None = None,
        dy: float | None = None,
        distance: float | None = None,
        angle: float | None = None,
        duration: float | None = None,
        count: int | None = None,
        interval: float | None = None,
        udid: str | None = None,
    ) -> dict:
        """Pinch, rotate, two-finger pan, double tap or two-finger tap (#252).

        Centred on (x, y), or on the element `label` / `identifier` names.
        The geometry is laid out by `server.device.gestures`; the backend only
        moves fingers, and one that cannot move several at once refuses rather
        than sending one -- a pinch that silently arrives as a drag is worse
        than a refusal.

        Returns where the fingers went, so a caller that asked for a scale or
        an angle can see what was sent: a recogniser reports a little less,
        since it starts measuring only once the fingers pass its threshold.
        """
        params = {"scale": scale, "degrees": degrees, "dx": dx, "dy": dy,
                  "distance": distance, "angle": angle, "duration": duration,
                  "count": count, "interval": interval}
        if (x is None) != (y is None):
            raise InvalidDeviceRequestError(
                "a gesture at a point needs both x and y", tool="quern")
        has_point = x is not None
        has_target = bool(label or identifier)
        if has_point == has_target:
            raise InvalidDeviceRequestError(
                "a gesture needs x and y, or the label or identifier of the element "
                "to centre it on -- one of the two, not both", tool="quern")
        # Every argument is checked before a device is looked for: a bad scale
        # is a fact about the call, whatever is plugged in.
        gestures.plan(kind, 0.0, 0.0, **params)

        resolved = await self.resolve_udid(udid)
        # As a tap or swipe is chosen: over CoreDevice HID on a phone it
        # serves, which falls back to WDA only for what it cannot send. By
        # `_ui_backend`, every gesture on an iOS 27 phone went to WDA (#769).
        backend = self._input_backend(resolved)
        name = getattr(backend, "TOOL_NAME", type(backend).__name__)
        if getattr(backend, "multitouch", False) is not True:
            raise DeviceOperationUnsupportedError(
                f"{kind} needs several fingers at once, and the {name} backend cannot "
                f"send them. Multi-finger gestures are implemented for iOS simulators "
                f"(sim-bridge), physical iPhones (CoreDevice HID on iOS 27, WDA before) "
                f"and Android (#252).", tool=name)
        await self._warn_if_input_is_suppressed(resolved)

        element = None
        if has_target:
            element, resolved = await self.get_element(
                label=label, identifier=identifier, element_type=element_type, udid=resolved)
            frame = element.get("frame")
            if not frame:
                # A match with no frame -- a duplicate the tree lists without
                # geometry -- has no centre. It raised a TypeError, a bare 500.
                raise InvalidDeviceRequestError(
                    f"the element matching {label or identifier!r} has no frame, so a "
                    f"gesture cannot be centred on it; pass x and y", tool=name)
            x = frame["x"] + frame["width"] / 2
            y = frame["y"] + frame["height"] / 2
        defaults: dict = {}
        if hasattr(backend, "gesture_defaults"):
            defaults = dict(await backend.gesture_defaults(resolved))
        warning = defaults.pop("warning", None)
        laid_out = gestures.plan(kind, float(x), float(y), **defaults, **params)
        carried = await backend.perform_gesture(resolved, laid_out)
        if isinstance(carried, str):
            name = carried                  # HID, or the WDA it fell back to
        self._invalidate_ui_cache(resolved)  # UI changed

        result = {"udid": resolved, "gesture": kind, "backend": name,
                  "center": [round(float(x), 1), round(float(y), 1)], **laid_out.geometry()}
        if warning:
            result["warnings"] = [warning]
        if element is not None:
            result["element"] = {k: element.get(k) for k in
                                 ("label", "identifier", "type", "frame", "match_count")
                                 if element.get(k) is not None}
        return result

    async def scroll_to_element(
        self,
        label: str | None = None,
        identifier: str | None = None,
        udid: str | None = None,
        max_swipes: int | None = None,
        snapshot_depth: int | None = None,
        deepen: bool = True,
    ) -> dict:
        """Scroll until an element is in view, without interacting with it.

        `max_swipes` unset is each platform's own default: 10 on iOS, and
        Android's `DEFAULT_MAX_SWIPES` (30), since an Android swipe covers
        fewer rows (#232).

        A bounded, coordinate swipe loop that re-checks the target by selector
        after each swipe (no full-tree dump-induced scroll — see #49). Works
        across each platform's mix of scroll containers where native
        scroll-into-view is unreliable (Android: View RecyclerView, Compose
        LazyColumn, Compose-in-ScrollView — see #50). Backends:
        - Android: U2Backend.scroll_into_view (`.exists` re-check).
        - iOS (physical WDA + simulator): _ios_scroll_to_element, which also
          handles laid-out scrollers by swiping directly toward an off-screen
          but located target.

        Returns {"status": "ok", "element": {...}} once visible, or
        {"status": "not_found", ...} if it never appeared.
        """
        # Checked before resolving a device, deliberately: rejecting bad
        # arguments should not first go looking for hardware, and the error is
        # about the call rather than the device.
        #
        # Which is why it is not labelled with a backend. It read `tool="u2"`
        # unconditionally, so a missing argument on a physical iPhone was
        # reported as a failure of Android's driver (#186) -- but naming the
        # backend that *would* have run is equally untrue, because none did.
        # `quern` follows the existing non-hardware labels like `pool`.
        if not label and not identifier:
            raise DeviceError(
                "Either label or identifier is required for scroll-to-element",
                tool="quern",
            )

        resolved = await self.resolve_udid(udid)
        await self._warn_if_input_is_suppressed(resolved)
        target = f"identifier='{identifier}'" if identifier else f"label='{label}'"

        if self._is_android(resolved):
            from server.device.android.u2_client import DEFAULT_MAX_SWIPES

            if max_swipes is None:
                max_swipes = DEFAULT_MAX_SWIPES
            report: dict = {}
            found = await self._ui_backend(resolved).scroll_into_view(
                resolved, identifier=identifier, label=label, max_swipes=max_swipes,
                report=report,
            )
            self._invalidate_ui_cache(resolved)  # scrolling changes the viewport
            if found is None:
                ends = report.get("ends") or []
                if report.get("no_progress"):
                    why = "the screen did not move when swiped either way: it does not scroll here"
                elif report.get("timed_out"):
                    why = (f"the sweep stopped at its {report.get('deadline_s', 0):.0f}s deadline "
                           f"after {report.get('swipes', 0)} swipes, before it had looked "
                           "everywhere -- it may be there")
                elif ends:
                    why = f"the list reached its {' and '.join(ends)} without it"
                    if "bottom" not in ends:
                        why += (f", but not its bottom within {max_swipes} swipes down -- "
                                "it may be further down")
                else:
                    why = ""
                return {
                    "udid": resolved,
                    "backend": self.backend_that_served(resolved),
                    "status": "not_found",
                    "detail": (f"Element not found after scrolling ({target})"
                               + (f"; {why}" if why else "")),
                    "scroll": {k: report[k] for k in
                               ("swipes", "moved", "ends", "no_progress", "timed_out",
                                "deadline_s") if k in report},
                }
            return {
                "udid": resolved,
                "backend": self.backend_that_served(resolved),
                "status": "ok",
                "element": found,
            }

        # iOS (physical WDA + simulator)
        # The same shallow depth as tap_element's sweep. Without it every read
        # in the sweep used whatever depth WDA was last left at -- 25 after any
        # full read, 34s a read on an iPhone 11's 200-row table -- and the
        # sweep ran out of deadline before reaching the row (F35).
        #
        # A miss at that depth gets one deeper look before the first swipe
        # (#475) -- a depth the caller chose included, as a floor (#494) --
        # the rule tap_element's lookup follows (#470).
        read_depth = self._read_depth(resolved, snapshot_depth)
        _begin_lookup()  # the not-found below reports on this sweep's looks only
        # As tap_element's lookups decide (#672): the push unless a WDA depth
        # was asked for (#678).
        pushed = snapshot_depth is None and self._device_tree_reader(resolved) is not None
        el = await self._ios_scroll_to_element(
            resolved, label=label, identifier=identifier,
            max_swipes=10 if max_swipes is None else max_swipes,
            snapshot_depth=read_depth,
            deepen=_deepen_allowed(snapshot_depth, deepen),
            pushed=pushed,
        )
        # Only its frame is reported, so a deep hit is done with now.
        await self._done_with_deep_element(resolved, read_depth)
        self._invalidate_ui_cache(resolved)  # scrolling changes the viewport
        if el is None:
            detail = f"Element not found after scrolling ({target})"
            result = {
                "udid": resolved,
                "backend": self.backend_that_served(resolved),
                "status": "not_found",
                "detail": detail,
            }
            if pushed:
                result["detail"] += PUSHED_MISS_DETAIL
            elif read_depth is not None and self._served_by_wda(resolved):
                result["snapshot_depth"] = read_depth
                result["detail"] += _depth_detail(
                    read_depth, tried=_DEEPEN_TRIED.get(), timed_out=_DEEP_TIMED_OUT.get(),
                    opted_out=not deepen,
                )
            return result
        cx, cy = get_tap_point(el)
        return {
            "udid": resolved,
            "backend": self.backend_that_served(resolved),
            "status": "ok",
            "element": {
                "label": el.label,
                "identifier": el.identifier,
                "type": el.type,
                "x": cx,
                "y": cy,
            },
        }

    async def type_text(
        self,
        text: str,
        udid: str | None = None,
        label: str | None = None,
        identifier: str | None = None,
        snapshot_depth: int | None = None,
    ) -> dict:
        """Type text, into a named field if one is given.

        Without a target this types wherever the keyboard is pointed and cannot
        report whether that was anywhere: keystrokes are fire-and-forget, and
        nothing in the accessibility tree says which element has focus. On a
        screen with no text field at all it still succeeds, having typed into
        nothing.

        Naming the field buys certainty -- it is located, tapped, typed into,
        and read back, so a mismatch is an error rather than a silence. That
        costs a fresh tree read, around 1.8s natively and 2s for web content,
        which is why it is asked for rather than assumed.
        """
        resolved = await self.resolve_udid(udid)
        await self._warn_if_input_is_suppressed(resolved)
        # A named field not on a device where a push read crashed an app
        # (#669): its reads go through WDA until the server restarts, and
        # keystrokes over HID with no push to read the field back -- and no
        # correction -- arrived as kana on a Japanese keyboard and were only
        # reported (phase 4 run). Untargeted typing reads nothing, so it stays.
        crashed = self._crash_latched(resolved)
        if (self._coredevice_serves(resolved) and snapshot_depth is None
                and not (crashed and (label or identifier))):
            return await self._type_over_coredevice(resolved, text, label, identifier)
        if not (label or identifier):
            await self._ui_backend(resolved).type_text(resolved, text)
            self._invalidate_ui_cache(resolved)
            return {"udid": resolved, "verified": False}

        target = await self._find_text_field(
            resolved, label=label, identifier=identifier, snapshot_depth=snapshot_depth,
        )
        before = target.value or ""
        cx, cy = get_tap_point(target)
        await self._ui_backend(resolved).tap(resolved, cx, cy)
        # A tap on a freshly presented field does not always take focus, and
        # anything typed before it does is lost silently. Give it a moment, then
        # confirm from the value rather than assuming.
        await asyncio.sleep(0.3)
        await self._ui_backend(resolved).type_text(resolved, text)
        self._invalidate_ui_cache(resolved)
        await asyncio.sleep(0.3)

        after = await self._read_field_value(
            resolved, target, label, identifier, snapshot_depth=snapshot_depth,
        )
        secure = self._is_secure_field(target)
        outcome = self._typing_outcome(before, after, text, secure)
        if outcome != "landed":
            raise DeviceError(
                self._typing_failure(outcome, before, after, text, label or identifier, secure),
                tool=self._backend_name(resolved),
            )
        result: dict = {"udid": resolved, "verified": True}
        if not secure:
            # What the field holds now, so a caller can compare for itself.
            # Never for a secure field, which reports dots.
            result["value"] = after
        if crashed and self._coredevice_serves(resolved) and snapshot_depth is None:
            # Said on the answer: this phone's typing was over CoreDevice, and
            # a caller sees `input` disappear with nothing else to say why.
            result["note"] = (
                f"Typed through WDA: a screen read crashed {', '.join(sorted(crashed))} "
                "on this device (#669), so its screens, and typing into a named "
                "field, go through WDA until the server restarts.")
        return result

    async def _type_over_coredevice(self, udid: str, text: str, label: str | None,
                                    identifier: str | None) -> dict:
        """`type_text` on a phone driven over CoreDevice (#664).

        Typed as US key positions on a virtual HID keyboard, so the app sees
        real keystrokes and its editing callbacks run. The phone decodes them
        with its own keyboard and input method, which nothing reports, so a
        named field is read back from the push; text that did not arrive as
        meant -- a Japanese keyboard turned "Hello abc #@" into "Helloあbc＃＠"
        -- is then set through the accessibility service, and the answer says
        so. So is text with a character no US key types. A password field is
        never set that way: its dots cannot confirm what was set.
        """
        hid = self.coredevice_input
        if not (label or identifier):
            # Untargeted: nothing to read back, so nothing to correct. Text no
            # US key types goes through WDA, as anything HID cannot send does.
            via = await hid.type_text(udid, text)
            # Taken whatever served it: a clipboard left holding the text is
            # said even when the typing then went through WDA (#784 review).
            clipboard = hid.take_note(udid)
            self._invalidate_ui_cache(udid)
            result = {"udid": udid, "verified": False, "input": via}
            if via == hid.TOOL_NAME and not types_on_us_keys(text):
                # Pasted (#780): one change to the app, not a keystroke each.
                result["note"] = _joined(
                    "Pasted, since the text has a character no US key types: put on the "
                    "phone's clipboard and pasted with Cmd+V"
                    + ("." if clipboard else ", and the clipboard put back.")
                    + " The app saw one paste rather than a keystroke per character.",
                    clipboard)
            elif clipboard:
                result["note"] = clipboard
            elif via == hid.TOOL_NAME:
                # Said, not only documented: WDA inserted text exactly, and
                # keystrokes may not arrive as typed (#682 review).
                result["note"] = (
                    "Typed as keystrokes, which the phone's keyboard or input method "
                    "may change, with nothing to check it: name the field to have it "
                    "read back and corrected.")
            return result

        crashed_before = self._push_crashes(udid)
        try:
            target = await self._find_text_field(udid, label=label, identifier=identifier,
                                                 whole_screen=True)
        except DeviceError as e:
            # Most often the crash left no such field -- SpringBoard, or the
            # app relaunched -- and "no text field matching" would hide it.
            self._refuse_after_a_crash(udid, crashed_before, "typed", cause=e)
            raise
        self._refuse_after_a_crash(udid, crashed_before, "typed")
        before = target.value or ""
        secure = self._is_secure_field(target)
        cx, cy = get_tap_point(target)
        await hid.tap(udid, cx, cy)
        await asyncio.sleep(0.3)
        # What is typed: all of it when US keys type it, and always for a
        # password field (through WDA when they do not). Otherwise the part
        # they type, or a space when they type none of it -- something must
        # arrive for the read-back to show where the field's text sits.
        if secure or types_on_us_keys(text):
            keys = text
        else:
            keys = "".join(ch for ch in text if types_on_us_keys(ch)) or " "
        via = await hid.type_text(udid, keys) if keys else hid.TOOL_NAME
        # A password with a character no US key types is pasted whole: if the
        # clipboard could not be put back, it holds the password, and every
        # answer below says so -- without the text (#784 review).
        clipboard = hid.take_note(udid)
        self._invalidate_ui_cache(udid)
        await asyncio.sleep(0.3)
        after = await self._read_field_value(udid, target, label, identifier,
                                             whole_screen=True)
        outcome = self._typing_outcome(before, after, text, secure)
        result: dict = {"udid": udid, "verified": True, "input": via}
        correction = (None if secure or after is None or outcome == "landed"
                      # Only dots is a password field, marked or not: never
                      # set, and its dots are not a keyboard's change.
                      or (after and set(after) == {"\u2022"})
                      else _keyboard_correction(before, after, keys, text))
        if correction is not None and self._push_crashed_apps.get(udid):
            # The set reads the push, which has crashed an app on this device
            # (#669): not run again for a correction (#682 review).
            correction = None
        if correction is not None:
            # Set to what was meant, then read back again: the set reports
            # nothing of its own. The field is the one typed into by every
            # name it has -- an identifier shared by a reusable cell's fields
            # would otherwise send the text to another (#682 review) -- and
            # set_value refuses unless exactly one element answers to it.
            def same_field(e: dict) -> bool:
                if e.get("type") != target.type:
                    return False
                if target.identifier and e.get("AXUniqueId") != target.identifier:
                    return False
                return (e.get("AXLabel") or "") == (target.label or "")

            try:
                await coredevice_ax.set_value(udid, same_field, correction)
            except DeviceError as e:
                if isinstance(e, AppExitedDuringRead):
                    # The set's read is a push read: recorded, as every other
                    # read's crash is, so the next one goes through WDA (#669).
                    self._record_push_crash(udid, e.app)
                    raise DeviceError(
                        f"typed {len(keys)} characters into '{label or identifier}', "
                        f"which the phone's keyboard changed: the field held {after!r}. "
                        f"Setting it to the text crashed the app instead: {e}. "
                        + self._after_a_crash(udid) + " Read the screen again before acting.",
                        tool=e.tool) from e
                raise DeviceError(
                    f"typed {len(keys)} characters into '{label or identifier}', which "
                    f"the phone's keyboard changed: the field holds {after!r}. Setting "
                    f"it to the text instead failed, so it still may: {e}",
                    tool=e.tool) from e
            self._invalidate_ui_cache(udid)
            await asyncio.sleep(0.3)
            after = await self._read_field_value(udid, target, label, identifier,
                                                 whole_screen=True)
            outcome = self._typing_outcome(before, after, text, secure)
            if outcome == "landed" and after != correction:
                # Landed by `after == text` alone -- the field holds nothing
                # else -- where the set asked for more: not what was meant.
                outcome = "mismatch"
            result["set_through_accessibility"] = True
            result["note"] = (
                "The phone's keyboard or input method changed the keystrokes, or a "
                "character has no US key, so the text was set through the "
                "accessibility service. The app's editing callbacks "
                "(shouldChangeCharactersIn, formatters, input masks) did not run for it.")
        crashed = self._push_crash_log.get(udid, [])[crashed_before:]
        if crashed and outcome == "landed":
            # With no WDA the read back is the push's read of what the crash
            # left, where a field of the same name can hold the same text: no
            # evidence about this one (CodeRabbit on #707).
            raise DeviceError(
                f"typed {len(keys)} characters into '{label or identifier}', but reading "
                f"the field back crashed {', '.join(sorted(set(crashed)))} (#669), so what "
                "was read is the screen the crash left: whether the text stayed is "
                f"unknown. {self._after_a_crash(udid)} Read the screen again before "
                "acting." + (f" {clipboard}" if clipboard else ""), tool=via)
        if outcome != "landed":
            message = self._typing_failure(outcome, before, after, text,
                                           label or identifier, secure)
            if crashed:
                # Not the keyboard's doing, as the failure may read: the app
                # crashed after the keystrokes, reading the field back (#669).
                message = (f"{message.rstrip('.')}. Reading the field back crashed "
                           f"{', '.join(sorted(set(crashed)))} (#669), after the keystrokes: "
                           "what was typed is likely gone with it, and nothing was "
                           "corrected. Read the screen again before acting.")
            raise DeviceError(_joined(message, clipboard), tool=via)
        if not secure:
            result["value"] = after
        if clipboard:
            result["note"] = _joined(result.get("note"), clipboard)
        return result

    def _refuse_after_a_crash(self, udid: str, before: int, what: str, *,
                              cause: DeviceError | None = None) -> None:
        """Refuse an action whose own read of the screen crashed an app (#669).

        The read fell back to WDA and found the field on the screen the crash
        left, so acting on it would type into, or clear, something else -- as
        lookups and sweeps refuse for the same reason.
        """
        crashed = self._push_crash_log.get(udid, [])[before:]
        if crashed:
            raise DeviceError(
                f"Reading the screen crashed {', '.join(sorted(set(crashed)))} (#669). "
                f"Nothing was {what}: the screen the field was on is gone. "
                + self._after_a_crash(udid) + " Read the screen again before acting.",
                tool=self.coredevice_ax.TOOL_NAME) from cause

    def _after_a_crash(self, udid: str) -> str:
        """Where this device's reads go now that a push read crashed an app."""
        if self._crash_latched(udid):
            return "This device's screens will be read through WDA until the server restarts."
        return ("There is no WebDriverAgent to read them through instead, so this device "
                "stays on the accessibility push.")

    @staticmethod
    def _is_secure_field(target: UIElement) -> bool:
        """A password field, however the backend names it.

        WDA reports `SecureTextField`. The accessibility tree that sim-bridge
        and idb read reports a plain `TextField` with the subrole
        `AXSecureTextField` (element_types.py records that pairing), and the
        web reader maps `<input type="password">` to `SecureTextField`.
        Checking the type alone missed the simulator's, whose dots can never
        contain the typed text, and blamed auto-capitalization for it.
        """
        if target.type == "SecureTextField":
            return True
        return "securetextfield" in (target.role_description or "").lower()

    @staticmethod
    def _typing_outcome(before: str, after: str | None, text: str, secure: bool) -> str:
        """How the field's value moved: "landed", "unreadable", "unchanged",
        "short" (a secure field that did not grow by the text's length) or
        "mismatch" (it changed, but not to the old value with the text in it).

        The comparison is exact. iOS may rewrite typed text -- auto-
        capitalization made "qft" into "Qft" -- and that is reported as a
        mismatch rather than forgiven: in a case-sensitive field, a username
        or a code, the rewrite is the bug. Turn the rewriting off on the
        simulator instead.
        """
        if after is None:
            return "unreadable"
        if not text:
            # Nothing to type is nothing to miss; "did not change" would be a
            # failure reported for a no-op.
            return "landed"
        if after == before:
            return "unchanged"
        if secure:
            # A secure field reports dots, so the text itself is never visible;
            # the length is the only evidence available. iOS clears a secure
            # field when typing resumes after it regained focus, so holding
            # exactly the typed length is a landing too, not a loss.
            grew = len(after) >= len(before) + len(text)
            return "landed" if grew or len(after) == len(text) else "short"
        # Exactly the old value with the text inserted at one place -- the
        # caret can be anywhere -- or exactly the text. The second is an empty
        # field whose placeholder read as its value, or one the app cleared.
        # Containment, and then a rising occurrence count, each passed fields
        # that held something else: "hello" became "helloX" with "hello"
        # typed, and "ab" became "axa" with "a".
        if after == text or _inserted_into(before, after, text):
            return "landed"
        return "mismatch"

    @staticmethod
    def _typing_failure(
        outcome: str, before: str, after: str | None, text: str, field: str, secure: bool,
    ) -> str:
        """Says what happened, for each way it can go wrong.

        One message used to cover all of them, so a field that took the text
        and had iOS capitalize its first letter was reported as "its value did
        not change (0 characters before, 17 after)" -- contradicting itself.

        The typed text is never quoted: this is how passwords are entered, and
        error messages end up in logs and bug reports. The field's own value
        is shown instead, which is on screen anyway -- except for a secure
        field, which only ever reports dots.
        """
        typed = f"typed {len(text)} characters into '{field}'"
        if outcome == "unreadable":
            return (f"{typed} but could not read its value back afterwards, "
                    "so whether the text arrived is unknown.")
        if outcome == "unchanged":
            return (f"{typed} but its value did not change (still {len(before)} "
                    "characters). The tap may not have taken focus, or the field may "
                    "be read-only.")
        if outcome == "short":
            return (f"{typed} but the secure field now holds {len(after)} characters "
                    f"(it held {len(before)}). Keystrokes were lost, or focus moved while "
                    "typing.")
        shown = after if len(after) <= 200 else after[:200] + "…"
        where = ""
        added = after[len(before):] if after.startswith(before) else None
        if added is not None and text.startswith(added):
            # Every character that arrived was right; the rest never did.
            where = f" It received only the first {len(added)} of the {len(text)} characters."
        elif added is not None:
            differs = next(
                (i for i, (a, b) in enumerate(zip(added, text)) if a != b),
                min(len(added), len(text)),
            )
            where = f" The text it added differs from what was typed from character {differs + 1}."
        return (f"{typed} and its value changed, but not to its old value with the text "
                f"inserted: it now "
                f"holds {shown!r} ({len(after)} characters).{where} iOS may have rewritten "
                "it (auto-capitalization, auto-correction or smart punctuation), or "
                "keystrokes were lost.")

    async def _web_pages_on_miss(self, resolved: str, **read) -> list[UIElement] | None:
        """One more read, adding the web pages on screen, for a lookup whose
        read found nothing (#817): its elements, or None where it would add
        nothing.

        Nothing in a simulator's tree says a screen has a page -- a WKWebView
        is missing from it, identifier and all -- so a read adds pages only
        where one is likely, and a miss is the other place to look. Measured on
        iOS 27.2, the pass costs 12-28 hit tests (36-254 ms) on a screen with
        no page, which is why it is not on every read. None where sim-bridge
        did not make the read, and where its pass already ran: that read has
        its answer -- unless it was cut short: a pass that timed out did not
        read every page it covers, so it is run again (CodeRabbit on #854).
        Whether the read made here was cut short too is
        `_web_search_incomplete`. `read` is the lookup's own read's arguments.
        """
        if _READ_BY.get() != self.sim_bridge.TOOL_NAME:
            return None
        report = WEB_REPORT.get()
        if report is not None and report.get("ran") and not report.get("timed_out"):
            return None
        elements, _ = await self.get_ui_elements(
            resolved, lookup=True, web_pages=True, **read)
        if _READ_BY.get() != self.sim_bridge.TOOL_NAME and report is not None:
            # sim-bridge went away between the reads, and the backend that
            # took over has no page search and sets no report: the first
            # read's own still says what is known -- a look cut short stays
            # cut short, never an absence (CodeRabbit on #854).
            WEB_REPORT.set(report)
        return elements

    @staticmethod
    def _web_search_incomplete() -> bool:
        """Whether this request's last read looked for web pages and was cut
        short (#817): an element it did not find there was not found absent,
        so a not_exists wait must not pass on it."""
        report = WEB_REPORT.get()
        return bool(report and report.get("ran") and report.get("timed_out"))

    def _web_hint_for(self, udid: str, elements: list[UIElement]) -> str | None:
        """`_web_content_hint`, where get_web_content can act on it: an iOS
        simulator not served by WDA, whose web content was not already part
        of the search."""
        if self._device_type(udid) != DeviceType.SIMULATOR or self._served_by_wda(udid):
            return None
        if self._web_overlay.get(udid):
            return None
        # The page is in the tree already (#817): get_web_content would add
        # nothing a lookup could find.
        if any(e.web_page for e in elements):
            return None
        return _web_content_hint(elements)

    def _matching_fields(self, elements, label: str | None, identifier: str | None):
        """Text fields matching every selector given."""
        fields = [e for e in elements if e.type.lower() in self._TEXT_FIELD_TYPES and e.frame]
        return find_element(fields, label=label, identifier=identifier)

    async def _find_text_field(
        self, udid: str, *, label: str | None, identifier: str | None,
        snapshot_depth: int | None = None, whole_screen: bool = False,
    ):
        # Read fresh. A cached tree can describe a screen that has since
        # changed, and typing at stale coordinates would put the text in
        # whatever now occupies them -- which the read-back afterwards, looking
        # up the same selector, would not necessarily notice.
        # Captured before any await, for the reason given in `get_element`.
        backend = self._backend_name(udid)
        if self._web_overlay.get(udid):
            with contextlib.suppress(DeviceError):
                await self.get_web_content(udid=udid)
        # `whole_screen` lets the push read it (#664): only typing over
        # CoreDevice asks, which has no WDA to read with.
        elements, read_udid = await self.get_ui_elements(
            udid=udid, use_cache=False, snapshot_depth=snapshot_depth,
            whole_screen=whole_screen,
        )
        matches = self._matching_fields(elements, label, identifier)
        if not matches and (web := await self._web_pages_on_miss(
                read_udid, use_cache=False, snapshot_depth=snapshot_depth,
                whole_screen=whole_screen)) is not None:
            elements = web
            matches = self._matching_fields(elements, label, identifier)
        if not matches:
            hint = self._web_hint_for(read_udid, elements)
            cut = self._web_search_incomplete()
            raise DeviceError(
                # Phrased for the 404 mapping: anything else surfaces as a 500,
                # which reads as a broken server rather than a missing field.
                f"No element found: no text field matching "
                f"{label or identifier!r} to type into" + (f". {hint}" if hint else "")
                + (f". {WEB_CUT_SHORT_MISS_NOTE}" if cut else ""),
                tool=self._last_read_backend.get(read_udid, backend),
            )
        return matches[0]

    async def _read_field_value(
        self, udid: str, target, label: str | None, identifier: str | None,
        snapshot_depth: int | None = None, whole_screen: bool = False,
    ) -> str | None:
        """The field's value now, read fresh.

        Web content needs re-reading through its own route: the overlay still
        holds the value from before the keystrokes, so consulting it would
        confirm whatever was already believed.
        """
        if (target.extra_attrs or {}).get("source") in ("web-inspector", "web-probe"):
            try:
                await self.get_web_content(udid=udid)
            except DeviceError as e:
                # Same rule as the read below, and this is its sibling four
                # lines up -- fixed one and left the other, which is the shape
                # this whole change is about. `get_web_content` does a native
                # tree read before its Web Inspector handling, so a broken
                # backend surfaces here first and would be swallowed into
                # "unreadable".
                if e.tool in _BACKEND_FAILURE_TOOLS:
                    raise
                return None
        try:
            elements, _ = await self.get_ui_elements(
                udid=udid, use_cache=False, snapshot_depth=snapshot_depth,
                whole_screen=whole_screen,
            )
        except DeviceError as e:
            # A read that could not happen is not a read that found nothing.
            #
            # `None` here means "unreadable", and the caller turns that into
            # "the tap may not have taken focus, or the field may be
            # read-only" -- a confident misdiagnosis. That was survivable
            # while sim-bridge raised `RuntimeError` and sailed past this
            # handler; now that it raises `DeviceError` (#178), a dead bridge
            # would be reported as a read-only field. Fixing one failure into
            # a more plausible wrong answer is worse than the failure.
            #
            # So a backend that is broken propagates, and only a device that
            # genuinely answered "nothing matched" reads as unreadable.
            if e.tool in _BACKEND_FAILURE_TOOLS:
                raise
            return None
        matches = self._matching_fields(elements, label, identifier)
        return (matches[0].value or "") if matches else None

    #: Lowercased. `TextView` is WDA's name for a UITextView, which the
    #: accessibility tree calls `TextArea` (spec §1.1); without it, `type_text`
    #: and `clear_text` refused every multi-line field read through WDA.
    _TEXT_FIELD_TYPES = frozenset(
        {"textfield", "securetextfield", "textarea", "textview", "searchfield"},
    )

    # Points in from the field's trailing edge for the caret-placing tap. Inside
    # the field, past the end of any text that fits.
    _CARET_EDGE_INSET = 8.0

    # Extra backspaces beyond the value's known length. The length can be a
    # moment stale, and an extra keystroke on an empty field does nothing.
    _DELETE_OVERSHOOT = 8

    # A ceiling on the work. At the bridge's ~63ms per keystroke, this is about
    # thirty seconds; a field longer than this wants a different approach, not a
    # longer wait.
    _MAX_DELETE = 500

    async def clear_text(
        self,
        udid: str | None = None,
        label: str | None = None,
        identifier: str | None = None,
        snapshot_depth: int | None = None,
    ) -> str:
        """Clear a text field: triple-tap to select, then Backspace.

        Name the field with `label` or `identifier` on any screen holding more
        than one. Without a selector this picks the first field that has a
        value, which is not the same thing as the focused field: on a sign-in
        form, clearing before typing the password finds the *email* field and
        empties that instead. It cannot tell which field has focus, because the
        accessibility tree does not report it.
        """
        resolved = await self.resolve_udid(udid)
        await self._warn_if_input_is_suppressed(resolved)

        # Over CoreDevice (#664): the field is found in the push and cleared
        # with keystrokes over HID, unless a WDA depth was asked for.
        coredevice = self._coredevice_serves(resolved) and snapshot_depth is None
        crashed_before = self._push_crashes(resolved)
        elements, _ = await self.get_ui_elements(
            udid=resolved, snapshot_depth=snapshot_depth, whole_screen=coredevice)
        self._refuse_after_a_crash(resolved, crashed_before, "cleared")
        text_fields = [
            e for e in elements
            if e.type.lower() in self._TEXT_FIELD_TYPES and e.frame
        ]

        target = None
        if label or identifier:
            matches = find_element(text_fields, label=label, identifier=identifier)
            if not matches:
                hint = self._web_hint_for(resolved, elements)
                raise DeviceError(
                    f"No text field matching {label or identifier!r} to clear"
                    + (f". {hint}" if hint else ""),
                    tool=self._backend_name(resolved),
                )
            target = matches[0]
        else:
            for tf in text_fields:
                if tf.value:
                    target = tf
                    break
            if target is None and text_fields:
                target = text_fields[0]

        if target is None or target.frame is None:
            raise DeviceError(
                "No text field found to clear",
                tool=self._backend_name(resolved),
            )

        cx = target.frame["x"] + target.frame["width"] / 2
        cy = target.frame["y"] + target.frame["height"] / 2
        backend = self._input_backend(resolved) if coredevice else self._ui_backend(resolved)

        # The triple-tap selects the whole value in a native text view --
        # measured at 60 characters to 0 in one call -- and is all that is
        # needed there.
        if (target.extra_attrs or {}).get("source") not in ("web-inspector", "web-probe"):
            await backend.select_all_and_delete(
                resolved, x=cx, y=cy, element_type=target.type,
                identifier=target.identifier,
            )
            self._invalidate_ui_cache(resolved)
            return resolved

        # A web input does not honour it: measured inside an
        # SFSafariViewController, one call took 26 characters to 25. Running it
        # here would achieve nothing except quietly editing a field this may be
        # about to refuse to clear. One tap, to put the caret in it.
        await backend.tap(resolved, cx, cy)
        await asyncio.sleep(0.2)

        # Attempted regardless of the cached length: `value` is an overlay
        # snapshot and can be stale, and this route verifies itself -- it
        # reports success only when the element's value is actually empty.
        if await self._clear_web_input(resolved):
            self._invalidate_ui_cache(resolved)
            return resolved

        remaining = len(target.value or "")
        if remaining > self._MAX_DELETE:
            # Refused before touching it. Sending the cap and reporting ok over
            # a value still partly there is the failure being fixed here.
            raise DeviceError(
                f"'{target.label or target.identifier}' holds {remaining} "
                f"characters, more than the {self._MAX_DELETE} this can clear by "
                "keystroke, and the Web Inspector could not reach the page to "
                "clear it directly. Reload the page, or make the web view "
                "inspectable.",
                tool=self._backend_name(resolved),
            )

        if remaining and hasattr(backend, "delete_backwards"):
            # Backspace only deletes behind the caret, so put it past the last
            # character first, then overshoot -- an extra keystroke on an empty
            # field does nothing, and the length may be a moment stale.
            edge_x = target.frame["x"] + target.frame["width"] - self._CARET_EDGE_INSET
            await backend.tap(resolved, min(edge_x, cx + target.frame["width"] / 2), cy)
            await asyncio.sleep(0.2)
            await backend.delete_backwards(resolved, remaining + self._DELETE_OVERSHOOT)

        self._invalidate_ui_cache(resolved)
        return resolved

    async def press_button(self, button: str, udid: str | None = None) -> str:
        """Press a hardware button. Returns the resolved udid."""
        resolved = await self.resolve_udid(udid)
        await self._warn_if_input_is_suppressed(resolved)
        await self._input_backend(resolved).press_button(resolved, button)
        # Home, lock, volume: the screen changed (and a tap straight after a
        # Home press lands mid-transition), so the cached tree is stale.
        self._invalidate_ui_cache(resolved)
        return resolved

    async def screenshot_annotated(
        self,
        udid: str | None = None,
        scale: float = 0.5,
        quality: int = 85,
        grid: int | None = None,
    ) -> tuple[bytes, str]:
        """Capture an annotated screenshot with accessibility overlays.

        Returns (image_bytes, media_type).
        """
        resolved = await self.resolve_udid(udid)
        if self._is_android(resolved):
            raw_png = await self.adb.screenshot(resolved)
        elif self._is_physical(resolved):
            raw_png = await self.pmd3.screenshot(
                resolved, os_version=self.wda_client._device_os_versions.get(resolved))
        else:
            display = await self._lit_display(resolved)
            raw_png = await self.simctl.screenshot(resolved, display=display)
        elements, _ = await self.get_ui_elements(resolved)
        return annotate_screenshot(raw_png, elements, scale=scale, quality=quality, grid=grid)
