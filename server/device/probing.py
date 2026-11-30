"""Shared accessibility-tree probing helpers.

Both idb and sim-bridge surface UI containers (tab bars, nav bars, toolbars)
whose `children` array is empty even though the container clearly has
interactive subviews visible on screen. The workaround is to issue a series
of hit-test queries across the container's bounds and treat each unique
result as a discovered child.

The probing logic here is backend-agnostic — it takes a `describe_point`
callable so the caller can plug in either `IdbBackend.describe_point`
(subprocess to `idb ui describe-point`) or
`SimBridgeBackend.describe_point` (AXPTranslator's `objectAtPoint:` via
the sim-bridge subprocess).
"""

from __future__ import annotations

import asyncio
import contextvars
import math
from collections.abc import Awaitable, Callable

#: How many childless containers the last tree read in this context left
#: unprobed (#196): set by every backend that probes, to 0 when it probed or
#: found none. None means no backend that probes made the read -- WDA, the
#: tree push, a cache hit -- whose tree has nothing probing could add. A
#: lookup that missed on a read that skipped containers reads again with
#: probing; one that skipped none has its answer.
SKIPPED_CONTAINERS: contextvars.ContextVar[int | None] = contextvars.ContextVar(
    "quern_skipped_containers", default=None)

# Container role_descriptions whose children are often missing from describe-all
PROBEABLE_ROLES = frozenset({
    "Nav bar", "Tab bar", "Toolbar", "Navigation bar",
})

# Probe interval in points — smaller than iOS minimum tap target (44pt)
PROBE_STEP = 20

# Geometry thresholds for recognizing nav-bar-shaped Groups whose
# role_description is empty (SwiftUI pushed-nav screens hit this case).
# A standard iOS nav bar sits below the safe-area top (~44-100pt y) with a
# height of 44-60pt; we allow some slack on both ends.
NAV_BAR_MAX_Y = 120
NAV_BAR_MAX_HEIGHT = 80


def is_probeable_container(item: dict) -> bool:
    """Check if an item is an interactive container with no enumerated children."""
    children = item.get("children", [])
    if children:
        return False

    role_desc = item.get("role_description", "")
    if role_desc in PROBEABLE_ROLES:
        return True

    label = item.get("AXLabel") or ""
    if item.get("type") == "Group" and "tab bar" in label.lower():
        return True

    # SwiftUI pushed-nav screens (`UIHostingController` inside a
    # `UINavigationController`) expose their nav-bar accessibility container
    # as a plain `AXGroup` with empty role_description but a non-empty
    # identifier (set to the screen's nav title), and report no enumerated
    # children. Recognize it by the nav-bar geometry so toolbar items inside
    # get probed.
    if item.get("type") == "Group" and (item.get("AXUniqueId") or item.get("identifier")):
        frame = item.get("frame") or {}
        y = frame.get("y", 0)
        height = frame.get("height", 0)
        if y < NAV_BAR_MAX_Y and 0 < height <= NAV_BAR_MAX_HEIGHT:
            return True

    return False


def find_empty_containers(items: list[dict]) -> list[dict]:
    """Walk the nested tree and find containers that need probing."""
    containers: list[dict] = []
    for item in items:
        if is_probeable_container(item):
            containers.append(item)
        children = item.get("children", [])
        if children:
            containers.extend(find_empty_containers(children))
    return containers


def flatten_nested(items: list[dict], depth: int = 0) -> list[dict]:
    """Flatten a nested element tree, mutating items to drop their children key.

    Each item is stamped with its ``depth`` in the tree (0 at the top), the
    only record of the nesting once it is flat: the text form of the UI tree
    indents by it (#636). Probed elements merged in afterwards carry none,
    because hit-testing finds them without placing them.
    """
    result: list[dict] = []
    for item in items:
        children = item.pop("children", [])
        item["depth"] = depth
        result.append(item)
        if children:
            result.extend(flatten_nested(children, depth + 1))
    return result


def frame_key(frame: dict | None) -> tuple[int, int, int, int] | None:
    if not frame:
        return None
    return (
        int(frame.get("x", 0)), int(frame.get("y", 0)),
        int(frame.get("width", 0)), int(frame.get("height", 0)),
    )


# Kept so every existing caller and test in this module reads unchanged; the
# public name exists because web_probing needs the same key to tell a web hit
# from a native element it has already seen.
_frame_key = frame_key

DescribePointFn = Callable[[str, float, float], Awaitable[dict | None]]


#: A hit wider than this share of its container is not skipped across. A
#: background group or the bar's own content view answers every point; jumping
#: its right edge would step over every item inside it.
SKIP_MAX_FRACTION = 0.5


async def probe_container(
    udid: str, container: dict, describe_point: DescribePointFn,
    *, adaptive: bool = False,
) -> list[dict]:
    """Probe a single container's interior to discover hidden children.

    Calls `describe_point` at a regular X interval across the container's
    width (at its vertical center) and returns deduplicated hits, excluding
    the container itself.

    `adaptive` probes one point at a time and skips the rest of an element it
    has hit: the next point is the first point of the fixed sweep's own grid
    at or past the hit's right edge. So every point it probes is one the fixed
    sweep probes, and every fixed point outside an element already hit is
    still probed -- gaps are crossed PROBE_STEP at a time, which #196 measured
    is what 22 pt toolbar gaps need. Only an element lying wholly within the
    span of one already hit can be missed. Nothing is skipped past a hit wider
    than SKIP_MAX_FRACTION of the container, or one whose frame does not cover
    the point it answered for. For a backend whose
    `describe_point` calls are serialised anyway (sim-bridge's lock) it costs
    no concurrency; one whose calls overlap (idb's subprocesses) keeps the
    fixed fan-out.
    """
    frame = container.get("frame")
    if not frame:
        return []

    x_start = float(frame.get("x", 0))
    width = float(frame.get("width", 0))
    y_center = float(frame.get("y", 0)) + float(frame.get("height", 0)) / 2

    if adaptive:
        return await _probe_adaptively(udid, frame, x_start, width, y_center, describe_point)

    probe_xs: list[float] = []
    x = x_start + PROBE_STEP / 2
    while x < x_start + width:
        probe_xs.append(x)
        x += PROBE_STEP
    if not probe_xs:
        return []

    results = await asyncio.gather(*(describe_point(udid, px, y_center) for px in probe_xs))

    container_key = _frame_key(frame)
    seen: set[tuple[int, int, int, int]] = set()
    discovered: list[dict] = []
    for element in results:
        if element is None:
            continue
        key = _frame_key(element.get("frame"))
        if key is None or key == container_key or key in seen:
            continue
        seen.add(key)
        discovered.append(element)
    return discovered


async def _probe_adaptively(
    udid: str, frame: dict, x_start: float, width: float, y_center: float,
    describe_point: DescribePointFn,
) -> list[dict]:
    """`probe_container(adaptive=True)`: one point at a time, skipping the
    rest of each element hit."""
    container_key = _frame_key(frame)
    seen: set[tuple[int, int, int, int]] = set()
    discovered: list[dict] = []
    end = x_start + width
    first = x_start + PROBE_STEP / 2
    x = first
    while x < end:
        element = await describe_point(udid, x, y_center)
        step_to = x + PROBE_STEP
        if element is not None:
            hit = element.get("frame") or {}
            key = _frame_key(hit)
            if key is not None and key != container_key:
                if key not in seen:
                    seen.add(key)
                    discovered.append(element)
                left = float(hit.get("x", 0))
                hit_width = float(hit.get("width", 0))
                right = left + hit_width
                top = float(hit.get("y", 0))
                bottom = top + float(hit.get("height", 0))
                # Only an element actually under this point -- across and down:
                # a frame on another row says nothing about this one
                # (CodeRabbit on #801) -- and narrow enough to be one item
                # rather than something spanning the bar.
                if (0 < hit_width <= width * SKIP_MAX_FRACTION
                        and left <= x < right and top <= y_center < bottom):
                    # Back onto the fixed sweep's grid, at or past the right
                    # edge (CodeRabbit on #801): the same points as the fixed
                    # sweep in every gap, not a grid shifted by each skip.
                    steps = math.ceil((right - first) / PROBE_STEP)
                    step_to = max(step_to, first + steps * PROBE_STEP)
        x = step_to
    return discovered


def merge_probed_into_flat(flat: list[dict], probed: list[dict]) -> None:
    """Append probed elements to `flat`, skipping ones whose frame already exists."""
    if not probed:
        return
    existing: set[tuple[int, int, int, int]] = set()
    for item in flat:
        key = _frame_key(item.get("frame"))
        if key is not None:
            existing.add(key)
    for el in probed:
        key = _frame_key(el.get("frame"))
        if key is None or key in existing:
            continue
        flat.append(el)
        existing.add(key)
