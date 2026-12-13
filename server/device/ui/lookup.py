"""Per-lookup state and the notes a lookup leaves on its answer: whether the
tree was deepened, read from cache, pushed, or cut short.
"""

from __future__ import annotations

import contextvars
from typing import Protocol

from server.device.element_types import equivalence
from server.device.ui_elements import (
    find_element,
    generate_screen_summary,
    matched_by_title,
)
from server.models import (
    DeviceError,
    UIElement,
)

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


#: The deeper query's own bound. It times out without being re-sent or dropping
#: the connection, so a miss costs at most this much (#470 review).
DEEP_QUERY_TIMEOUT = 5.0

# Read the next two as `ui_lookup.DEEPEN_MAX_SHALLOW_SECONDS` and
# `ui_lookup.SLOW_DEEP_MISS_SECONDS`, never imported by name: the tree read and
# the scroll sweep both use them, and tests patch them here, so there is one
# binding to patch wherever the readers live.

#: Look deeper only when the shallow look was this quick. A slow shallow query
#: means a dense screen, where a deep walk is slower still: the 200-row table
#: that took 34.5s at full depth (F35) is exactly the screen to leave alone.
DEEPEN_MAX_SHALLOW_SECONDS = 1.0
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


# Read as `ui_lookup._capture_screenshot`, never imported by name: a wait's
# miss and a tap's both call it, and tests patch it here to keep a screenshot
# from being taken, so there is one binding to patch wherever the callers live.
class _TakesScreenshots(Protocol):
    """What `_capture_screenshot` needs of the controller: `DeviceController`,
    which the UI mixins pass as `self`."""

    async def screenshot(self, *, udid: str | None = None,
                         scale: float = 0.5) -> tuple[bytes, str]: ...


async def _capture_screenshot(controller: _TakesScreenshots, udid: str,
                              label: str) -> str | None:
    """Best-effort screenshot capture. Returns file path or None."""
    from server import screenshots

    return await screenshots.capture(controller, udid, label)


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
