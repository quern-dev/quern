"""Shared accessibility-tree probing helpers.

Both idb and sim-bridge surface UI containers (tab bars, nav bars, toolbars)
whose `children` array is empty even though the container clearly has
interactive subviews visible on screen. The workaround is to issue a series
of hit-test queries across the container's bounds and treat each unique
result as a discovered child.

The sweep here takes a `describe_point` callable, and idb is what uses it
(`IdbBackend.describe_point`, a subprocess per point). sim-bridge fills its
containers itself, inside the bridge, in the same command as the read (#817):
asked from here one point at a time, each hit test waited its turn behind the
bridge's lock. Its report of the pass is `FILL_REPORT`.
"""

from __future__ import annotations

import asyncio
import contextvars
from collections.abc import Awaitable, Callable

#: How many childless containers the last tree read in this context left
#: unprobed (#196): set by every backend that probes, to 0 when it probed or
#: found none. None means no backend that probes made the read -- WDA, the
#: tree push, a cache hit -- whose tree has nothing probing could add. A
#: lookup that missed on a read that skipped containers reads again with
#: probing; one that skipped none has its answer.
SKIPPED_CONTAINERS: contextvars.ContextVar[int | None] = contextvars.ContextVar(
    "quern_skipped_containers", default=None)

#: What filling childless containers did on the last tree read in this
#: context, where sim-bridge filled them (#817): the bridge's own report --
#: candidates, swept, probes, added, capped, timed_out, ms. A cache hit
#: restores the report of the read that made the cached tree. None where no
#: read filled: idb, WDA, the push, a read made without probing, or a cache
#: hit on a tree cached without a report.
FILL_REPORT: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "quern_fill_report", default=None)

#: What adding web pages did on the last tree read in this context, where
#: sim-bridge was asked whether to (#817): the bridge's report -- `ran`, and
#: where it ran `reason` ("safari", "remembered" or "asked"), probes, pages,
#: added, timed_out, ms. A cache hit restores the report of the read that made
#: the cached tree. None where no read asked: any other backend, or a read
#: made without probing.
WEB_REPORT: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "quern_web_report", default=None)


def fill_incomplete_note(report: dict | None) -> str | None:
    """What a fill that stopped early left out, or None for one that finished.

    A container the pass did not reach was not found empty: its items are
    simply not in the tree, so a lookup's miss there is not an answer.
    """
    if not report or not (report.get("capped") or report.get("timed_out")):
        return None
    why = "its time limit" if report.get("timed_out") else "its cap on hit tests"
    return (
        f"Filling childless containers stopped at {why} after "
        f"{report.get('probes', 0)} hit tests, having reached "
        f"{report.get('swept', 0)} of {report.get('candidates', 0)}: items "
        "inside the one it was sweeping, or one it did not reach, may be "
        "missing from this tree.")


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


async def probe_container(
    udid: str, container: dict, describe_point: DescribePointFn,
) -> list[dict]:
    """Probe a single container's interior to discover hidden children.

    Calls `describe_point` at a regular X interval across the container's
    width (at its vertical center) and returns deduplicated hits, excluding
    the container itself.

    idb's backend uses it; sim-bridge fills containers itself, inside the
    bridge (#817), with the adaptive sweep this module used to carry for it.
    """
    frame = container.get("frame")
    if not frame:
        return []

    x_start = float(frame.get("x", 0))
    width = float(frame.get("width", 0))
    y_center = float(frame.get("y", 0)) + float(frame.get("height", 0)) / 2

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
        el["probed"] = True
        flat.append(el)
        existing.add(key)
