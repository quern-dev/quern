"""The compact text form of the UI tree (#636).

One line per element, indented one space per level of nesting:

    Button [16,104 370x44] id="wifi" label="Wi-Fi" value="On" tap=201,126

Type, then the frame as ``[x,y widthxheight]`` in the screen's coordinates --
points on iOS, device pixels on Android, as the tree carries them -- then only the
fields the element has: ``id``, ``label``, ``value``, and ``tap`` -- the point
the tree gives `tap_element` for it (`get_tap_point`): the frame's centre
except for a switch, tapped at 85% of its width where the knob is. On Android
an exact-identifier `tap_element` with no type or value goes through a
uiautomator selector instead, which presses the frame's centre. It is not
XCTest's hit point, and is labelled for what it is. Then the markers the
element model carries: ``disabled``, and ``offscreen`` where the read says so
(WDA only). Strings are JSON-quoted, so a label holding a newline or a quote
stays on its line.

A read format only: `tap_element` and everything else still read the
structured elements. Nothing here changes what they see.
"""

from __future__ import annotations

import json
from collections.abc import Iterable

from server.device.ui_elements import (
    _INTERACTIVE_TYPES,
    _is_navigation_chrome,
    get_tap_point,
)
from server.models import UIElement

#: The `format` values `GET /device/ui` accepts. JSON is the default.
UI_TREE_FORMATS = ("json", "text")

UNPLACED_HEADING = (
    "-- not placed in the tree: found by probing a container the tree "
    "reported empty, or read from web content --"
)


#: The element types quern types into, as `DeviceController._TEXT_FIELD_TYPES`
#: has them; `tests/test_ui_text.py` holds the two equal.
TEXT_INPUT_TYPES = frozenset(
    {"textfield", "securetextfield", "textarea", "textview", "searchfield"})


def is_structural(el: UIElement) -> bool:
    """An element that carries nothing an agent acts on or reads: no label,
    identifier or value, and not one of the kinds the screen summary keeps --
    an interactive type or navigation chrome (`generate_screen_summary`'s own
    predicates, so the two never disagree about what matters). The anonymous
    `Other` and `Group` containers a tree is mostly made of. A text input is
    never one either, labelled or not. The Application
    element is never one: it is the screen."""
    if el.type == "Application":
        return False
    if el.label.strip() or el.identifier or el.value:
        return False
    if el.type.lower() in _INTERACTIVE_TYPES or _is_navigation_chrome(el):
        return False
    # An empty text input is still somewhere to type: UITextView is not in the
    # summary's interactive types, and an unlabelled one was dropped
    # (CodeRabbit on #810).
    if el.type.lower() in TEXT_INPUT_TYPES:
        return False
    return True


def _num(v: float) -> str:
    """A coordinate as short as it can be without losing a tenth of a point."""
    r = round(float(v), 1)
    return str(int(r)) if r == int(r) else str(r)


def element_line(el: UIElement) -> str:
    """One element, without indentation."""
    parts = [el.type or "Unknown"]
    f = el.frame
    if f:
        parts.append(f"[{_num(f['x'])},{_num(f['y'])} {_num(f['width'])}x{_num(f['height'])}]")
    else:
        parts.append("[no frame]")
    if el.identifier:
        parts.append(f"id={json.dumps(el.identifier, ensure_ascii=False)}")
    if el.label:
        parts.append(f"label={json.dumps(el.label, ensure_ascii=False)}")
    if el.value:
        parts.append(f"value={json.dumps(el.value, ensure_ascii=False)}")
    if f:
        x, y = get_tap_point(el)
        parts.append(f"tap={_num(x)},{_num(y)}")
    if not el.enabled:
        parts.append("disabled")
    if el.on_screen is False:
        parts.append("offscreen")
    if el.occluded:
        by = el.occluded_by
        if isinstance(by, dict):
            what = " ".join(p for p in (by.get("type"), json.dumps(by["label"], ensure_ascii=False)
                                        if by.get("label") else None) if p)
            parts.append(f"occluded_by={what or 'element'}")
        else:
            parts.append(f"occluded_by={by}")
    return " ".join(parts)


def _tree_lines(elements: Iterable[UIElement], drop_structural: bool) -> tuple[list[str], int]:
    """Lines for elements that carry a depth, in tree order, and how many were
    dropped. A dropped element's descendants move up a level for each dropped
    ancestor, so indentation stays nesting among what is shown."""
    lines: list[str] = []
    dropped = 0
    # (depth, shown) for each ancestor of the element being placed.
    stack: list[tuple[int, bool]] = []
    for el in elements:
        depth = el.depth if el.depth is not None else 0
        while stack and stack[-1][0] >= depth:
            stack.pop()
        shown = not (drop_structural and is_structural(el))
        if shown:
            indent = sum(1 for _, s in stack if s)
            lines.append(" " * indent + element_line(el))
        else:
            dropped += 1
        stack.append((depth, shown))
    return lines, dropped


def render_ui_text(
    elements: list[UIElement],
    *,
    udid: str,
    backend: str | None,
    orientation: str | None,
    orientation_note: str | None = None,
    drop_structural: bool = False,
    notes: Iterable[tuple[str, str]] = (),
) -> str:
    """The whole text answer: a header, a ``---`` line, then the elements.

    `orientation` is the interface orientation's name, or None when it could
    not be read -- printed as ``unknown``, never guessed. `notes` are
    ``(key, text)`` lines for the header, the warnings the JSON answer carries
    as fields, so a caller reading text is told what a JSON caller is.

    Elements with a depth are the tree. Those without one, in a read that has
    some, are listed after it under a heading saying they are not placed --
    probed hits and web content are appended to the read, not nested in it.
    A read with no depths at all (the accessibility push, idb's flat mode) is
    listed flat, and the header says the nesting was not reported.
    """
    placed = [e for e in elements if e.depth is not None]
    unplaced = [e for e in elements if e.depth is None]

    if placed:
        lines, dropped = _tree_lines(placed, drop_structural)
        if unplaced:
            more, more_dropped = _tree_lines(
                [e.model_copy(update={"depth": 0}) for e in unplaced], drop_structural)
            dropped += more_dropped
            if more:
                lines.append(UNPLACED_HEADING)
                lines.extend(more)
    else:
        lines, dropped = _tree_lines(
            [e.model_copy(update={"depth": 0}) for e in elements], drop_structural)

    header = [f"udid: {udid}", f"backend: {backend or 'unknown'}"]
    header.append(
        f"interface orientation: {orientation or 'unknown'}"
        + (f" ({orientation_note})" if orientation is None and orientation_note else ""))
    count = f"elements: {len(elements)}"
    if drop_structural:
        count += f", {len(elements) - dropped} shown, {dropped} structural dropped"
    header.append(count)
    if elements and not placed:
        header.append(f"nesting: not reported by this read ({backend or 'unknown'}), "
                      "so elements are listed flat")
    for key, text in notes:
        header.append(f"{key}: {' '.join(str(text).split())}")
    return "\n".join([*header, "---", *lines]) + "\n"
