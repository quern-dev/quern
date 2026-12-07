"""UI element parsing, search helpers, and screen summary generation.

Maps idb describe-all output (flat JSON array) to UIElement models and
provides search/filter functions for the tap-element workflow.
"""

from __future__ import annotations

import json
import logging
import time
from collections import Counter

from server.device.element_types import (
    TypeRule,
    element_rule,
    related_types,
    rule_for,
    type_matches,
)
from server.models import UIElement

logger = logging.getLogger(__name__)


def _depth_of(item: dict) -> int | None:
    """The depth a flattener stamped on a raw element, or None where it did
    not stamp one (a flat read, a probed hit, web content). A bool is an int
    to Python and is not a depth."""
    depth = item.get("depth")
    if isinstance(depth, int) and not isinstance(depth, bool) and depth >= 0:
        return depth
    return None


def parse_elements(raw: list[dict], filter_label: str | None = None,
                   filter_identifier: str | None = None,
                   filter_type: str | None = None) -> list[UIElement]:
    """Map idb describe-all output dicts to UIElement models with optional filtering.

    Handles the field names from real idb output:
    - AXLabel → label
    - AXUniqueId → identifier
    - AXValue → value
    - frame → frame (already a dict with x/y/width/height)

    Performance optimization: When search criteria are provided, only elements matching
    the criteria are parsed (avoids expensive Pydantic validation for irrelevant elements).

    Args:
        raw: List of raw element dicts from idb
        filter_label: If provided, only parse elements with this exact label (case-insensitive)
        filter_identifier: If provided, only parse elements with this exact identifier
        filter_type: If provided, only parse elements of this type or one that
            could stand for it on another backend (`related_types`). Wider than
            any rule on purpose: this runs before the caller's `find_element`,
            which applies the real one, so it must not drop an equivalent first.

    Returns:
        List of parsed UIElement objects (only matching elements if filters provided)
    """
    start = time.perf_counter()
    has_filters = filter_label or filter_identifier or filter_type
    has_f = 'yes' if has_filters else 'no'
    logger.info(
        f"[PERF] parse_elements START: {len(raw)} raw items, "
        f"filters={has_f}"
    )

    elements: list[UIElement] = []
    parsed_count = 0
    skipped_count = 0

    # Pre-compute lowercase versions for case-insensitive matching
    filter_label_lower = filter_label.lower() if filter_label else None
    filter_types = related_types(filter_type) if filter_type else None

    for item in raw:
        # Fast string checks before expensive parsing
        if filter_identifier:
            item_id = item.get("AXUniqueId")
            if item_id != filter_identifier:
                skipped_count += 1
                continue  # Skip - identifier doesn't match

        if filter_label_lower:
            item_label = item.get("AXLabel") or ""
            if item_label.lower() != filter_label_lower:
                skipped_count += 1
                continue  # Skip - label doesn't match

        if filter_types is not None:
            item_type = item.get("type") or ""
            if item_type.lower() not in filter_types:
                skipped_count += 1
                continue  # Skip - type doesn't match

        # Element matches filters - proceed with full parsing
        frame = item.get("frame")
        if isinstance(frame, dict):
            frame = {
                "x": float(frame.get("x", 0)),
                "y": float(frame.get("y", 0)),
                "width": float(frame.get("width", 0)),
                "height": float(frame.get("height", 0)),
            }
        else:
            frame = None

        # Handle None values explicitly for required string fields
        type_val = item.get("type")
        if type_val is None or type_val == "":
            type_val = "Unknown"

        role_val = item.get("role")
        if role_val is None:
            role_val = ""

        role_desc_val = item.get("role_description")
        if role_desc_val is None:
            role_desc_val = ""

        custom_actions_val = item.get("custom_actions")
        if custom_actions_val is None:
            custom_actions_val = []

        elements.append(UIElement(
            type=type_val,
            xcui_type=item.get("xcui_type"),
            label=item.get("AXLabel") or "",
            identifier=item.get("AXUniqueId"),
            value=str(v) if (v := item.get("AXValue")) is not None else None,
            frame=frame,
            enabled=item.get("enabled", True),
            role=role_val,
            role_description=role_desc_val,
            help=item.get("help"),
            custom_actions=custom_actions_val,
            extra_attrs=item.get("extra_attrs"),
            depth=_depth_of(item),
            probed=True if item.get("probed") is True else None,
            web_page=True if item.get("web_page") is True else None,
        ))
        parsed_count += 1

    end = time.perf_counter()
    logger.info(
        f"[PERF] parse_elements COMPLETE: "
        f"{(end-start)*1000:.1f}ms, parsed={parsed_count}, "
        f"skipped={skipped_count}"
    )

    return elements


def find_by_label(elements: list[UIElement], label: str, *,
                  merged: bool = False) -> list[UIElement]:
    """Find elements by exact case-insensitive label match.

    No substring matching — avoids 'Mail' matching 'Voicemail'.

    `merged`: the labels are VoiceOver's, read from a physical iPhone's tree
    push (#664), where a row and its inner texts are one element labelled
    "Wi-Fi, ExampleNetwork" -- WDA has a "Wi-Fi" button there. Then, failing
    an exact match, the row's title matches: the text before its first ", ".
    Only the title, not every part: "Apple Account, Sign in to access your
    iCloud data, the App Store, ..." is not the App Store's row.
    """
    lower = label.lower()
    exact = [e for e in elements if e.label.lower() == lower]
    if exact or not merged:
        return exact
    return [e for e in elements if title_of(e.label).lower() == lower]


def title_of(label: str) -> str:
    """A merged VoiceOver label's title: the text before its first ", "."""
    return label.split(", ", 1)[0]


def matched_by_title(element: UIElement, label: str | None) -> bool:
    """Whether `label` found this element by its title, not its whole label."""
    return bool(label) and element.label.lower() != label.lower()


def find_by_label_contains(elements: list[UIElement], substring: str) -> list[UIElement]:
    """Find elements whose label contains a substring (case-insensitive)."""
    lower = substring.lower()
    return [e for e in elements if lower in e.label.lower()]


def find_by_label_prefix(elements: list[UIElement], prefix: str) -> list[UIElement]:
    """Find elements whose label starts with a prefix (case-insensitive)."""
    lower = prefix.lower()
    return [e for e in elements if e.label.lower().startswith(lower)]


def find_by_identifier(elements: list[UIElement], identifier: str) -> list[UIElement]:
    """Find elements by exact identifier match (case-sensitive)."""
    return [e for e in elements if e.identifier == identifier]


def find_by_type(
    elements: list[UIElement], element_type: str, rule: TypeRule = "exact",
    identifier: str | None = None,
) -> list[UIElement]:
    """Find elements of a type, widened across backends as `rule` allows.

    When any element matches exactly, only the exact matches are returned.
    Equivalence is how a selector written on one backend finds its element on
    the other, not a way to widen a selector that already found it: without
    this, a screen with both a `Button` and a `RadioButton` labelled "Home"
    would turn a tap that used to be unambiguous into an ambiguous one.

    `identifier` is the selector's, when it gave one: an element whose label
    merely repeats it gets the label rule (`element_rule`).
    """
    matches = [
        e for e in elements
        if type_matches(element_type, e.type, element_rule(rule, identifier, e.label))
    ]
    lower = element_type.lower()
    exact = [e for e in matches if e.type.lower() == lower]
    return exact or matches


def find_by_related_type(elements: list[UIElement], element_type: str) -> list[UIElement]:
    """Every element of a type any rule could accept. For pre-filters only."""
    related = related_types(element_type)
    return [e for e in elements if e.type.lower() in related]


def find_element(
    elements: list[UIElement],
    label: str | None = None,
    label_contains: str | None = None,
    label_prefix: str | None = None,
    identifier: str | None = None,
    element_type: str | None = None,
    *,
    prefilter: bool = False,
    merged_labels: bool = False,
) -> list[UIElement]:
    """Find elements matching label/identifier/type filters.

    One label selector chooses the candidates -- label, label_contains or
    label_prefix, whichever is supplied -- and `identifier` and `element_type`
    then narrow the result. Every selector given must match the same element.

    `identifier` used to be ignored whenever a label was also given, which was
    silent: a caller naming both to disambiguate two same-labelled fields got
    the first of them regardless.

    Args:
        elements: List of UI elements to search
        label: Exact case-insensitive label match
        label_contains: Case-insensitive substring match on label
        label_prefix: Case-insensitive prefix match on label
        identifier: Exact case-sensitive identifier match
        element_type: Case-insensitive type match (narrows results). Widened
            to the same element's type on another backend when an identifier or
            a label also pins it down; see `server/device/element_types.py`.
        prefilter: Accept every related type instead of applying the rule.
            For reads narrowed before the caller's own `find_element` runs --
            they see only `filter_label`, never `label_contains`, so applying
            the rule there would drop an equivalent the caller's rule accepts.
        merged_labels: The elements came from a tree push, whose rows carry
            merged VoiceOver labels; `label` then also matches a row's title.
            See `find_by_label`.

    Returns:
        List of matching elements (empty if no matches)
    """
    if label and merged_labels:
        # Exact and title candidates are narrowed apart, and a title is tried
        # only when no exact candidate survives: choosing between them first
        # let a stray exact StaticText "Wi-Fi" hide the "Wi-Fi, Home" row a
        # Button filter asked for (#664 phase 2b review).
        exact = _narrowed(find_by_label(elements, label), label, identifier,
                          element_type, prefilter)
        lower = label.lower()
        titled = _narrowed(
            [e for e in elements
             if e.label.lower() != lower and title_of(e.label).lower() == lower],
            label, identifier, element_type, prefilter)
        if prefilter:
            # Both, for the caller's own match to choose from: an exact Cell
            # that the related-type prefilter keeps, and the final rule then
            # drops, must not have hidden the Button row (CodeRabbit on #672).
            return exact + titled
        return exact or titled

    # Start with label or identifier search, then narrow by type
    if label:
        matches = find_by_label(elements, label)
    elif label_contains:
        matches = find_by_label_contains(elements, label_contains)
    elif label_prefix:
        matches = find_by_label_prefix(elements, label_prefix)
    elif identifier:
        matches = find_by_identifier(elements, identifier)
    elif element_type:
        # Type-only query — return all elements matching the type
        if prefilter:
            return find_by_related_type(elements, element_type)
        return find_by_type(elements, element_type)
    else:
        # No search criteria provided
        return []

    return _narrowed(matches, label or label_contains or label_prefix, identifier,
                     element_type, prefilter)


def _narrowed(matches: list[UIElement], label: str | None, identifier: str | None,
              element_type: str | None, prefilter: bool) -> list[UIElement]:
    """The narrowing filters. Applied after the primary selector rather than
    instead of it, so naming both a label and an identifier means both must
    hold."""
    if identifier and matches:
        matches = [e for e in matches if e.identifier == identifier]
    if element_type and matches:
        if prefilter:
            matches = find_by_related_type(matches, element_type)
        else:
            rule = rule_for(identifier=identifier, label=label)
            matches = find_by_type(matches, element_type, rule, identifier)
    return matches


def get_center(element: UIElement) -> tuple[float, float]:
    """Calculate center point from an element's frame.

    Returns (x, y) center coordinates.
    Raises ValueError if element has no frame.
    """
    if element.frame is None:
        raise ValueError(f"Element '{element.label or element.type}' has no frame")
    x = element.frame["x"] + element.frame["width"] / 2
    y = element.frame["y"] + element.frame["height"] / 2
    return round(x, 2), round(y, 2)


# Element types where the tappable control is on the right side of the frame
# (e.g. iOS toggle switches exposed as CheckBox by idb)
_RIGHT_ALIGNED_TYPES = {"checkbox", "switch"}


def get_tap_point(element: UIElement) -> tuple[float, float]:
    """Calculate the best tap point for an element.

    For most elements, this is the center. For CheckBox/Switch elements
    (iOS toggles), the actual switch control is on the right side of the
    frame, so we offset the tap to the right 85% of the width.
    """
    if element.frame is None:
        raise ValueError(f"Element '{element.label or element.type}' has no frame")

    el_type = (element.type or "").lower()
    role_desc = (element.role_description or "").lower()

    if el_type in _RIGHT_ALIGNED_TYPES or role_desc == "switch":
        # Tap the right side where the toggle knob lives
        x = element.frame["x"] + element.frame["width"] * 0.85
        y = element.frame["y"] + element.frame["height"] / 2
        return round(x, 2), round(y, 2)

    return get_center(element)


# Element types considered interactive for screen summaries.
# RadioButton covers iOS tab-bar items and form radio selections;
# CheckBox covers toggle-like selections that aren't UISwitch.
_INTERACTIVE_TYPES = {
    "button", "textfield", "switch", "slider", "link", "searchfield",
    "radiobutton", "checkbox",
}


def _is_navigation_chrome(el: UIElement) -> bool:
    """Detect tab bars, nav bars, back buttons, toolbars.

    Uses type-based heuristic to identify navigation chrome that should
    always be included in summaries regardless of truncation limits.
    """
    el_type_lower = el.type.lower()
    role_desc_lower = (el.role_description or "").lower()
    # Common navigation types
    if el_type_lower in {"tabbar", "navigationbar", "toolbar", "navbar"}:
        return True
    # Back buttons and nav items
    if "back" in el.label.lower() and el_type_lower == "button":
        return True
    # Tab bar items
    if "tab" in el_type_lower:
        return True
    # iOS tab buttons exposed as RadioButton with role_description="AXTabButton"
    if el_type_lower == "radiobutton" and "tabbutton" in role_desc_lower.replace(" ", ""):
        return True
    return False


def _prioritize_element(el: UIElement) -> int:
    """Assign priority score for truncation.

    Priority levels (higher = more important):
    - 60: Buttons with identifiers (primary actions)
    - 40: Form inputs (text fields, switches, pickers)
    - 20: Buttons without identifiers
    - 5: Static text/labels
    """
    el_type_lower = el.type.lower()

    # Buttons / radio / checkboxes with identifiers = primary actions
    if el_type_lower in {"button", "radiobutton", "checkbox"} and el.identifier:
        return 60

    # Form inputs
    if el_type_lower in {"textfield", "switch", "slider", "searchfield", "picker"}:
        return 40

    # Buttons / radio / checkboxes without identifiers
    if el_type_lower in {"button", "radiobutton", "checkbox"}:
        return 20

    # Everything else (static text, labels)
    return 5


def _quoted(text: str) -> str:
    """A label or value as it reads in the summary's prose: in double quotes,
    with any quote or backslash inside escaped, so where it ends is never a
    guess."""
    return json.dumps(text, ensure_ascii=False)


def generate_screen_summary(elements: list[UIElement], max_elements: int = 20,
                            origins: dict[int, str] | None = None) -> dict:
    """Generate a template-based LLM-optimized screen description with smart truncation.

    Args:
        elements: List of UI elements to summarize
        max_elements: Maximum interactive elements to include (0 = unlimited)
        origins: `system_ui.origins` for these elements: an entry for one of
            them carries `from` ("keyboard" or "system"), the app's none (#815)

    Returns a dict with:
    - summary: human-readable prose
    - element_count: total elements
    - element_types: {type: count}
    - interactive_elements: list of interactive element dicts
    - truncated: bool - whether the list was truncated
    - total_interactive_elements: int - total count before truncation
    - max_elements: int - the limit that was applied
    """
    type_counts: Counter[str] = Counter()
    all_interactive: list[tuple[UIElement, dict, int]] = []  # (element, dict, priority)
    navigation_chrome: list[dict] = []

    origins = origins or {}
    for i, el in enumerate(elements):
        type_counts[el.type] += 1

        # Check if this is navigation chrome
        if _is_navigation_chrome(el):
            entry: dict = {"type": el.type, "label": el.label}
            if el.identifier:
                entry["identifier"] = el.identifier
            if el.value:
                entry["value"] = el.value
            if i in origins:
                entry["from"] = origins[i]
            navigation_chrome.append(entry)
            continue

        # Check if interactive
        if el.type.lower() in _INTERACTIVE_TYPES:
            entry = {"type": el.type, "label": el.label}
            if el.identifier:
                entry["identifier"] = el.identifier
            if el.value:
                entry["value"] = el.value
            if i in origins:
                entry["from"] = origins[i]
            # The keyboard's keys go last: `shift` and `delete` carry
            # identifiers and would outrank the app's own controls, and a
            # keyboard up is said once on the summary instead (#815). A
            # system alert's buttons keep their rank: they are what to answer.
            priority = 1 if origins.get(i) == "keyboard" else _prioritize_element(el)
            all_interactive.append((el, entry, priority))

    # Track counts before truncation
    total_interactive = len(all_interactive)

    # Apply smart truncation if max_elements > 0
    truncated = False
    if max_elements > 0 and len(all_interactive) > max_elements:
        # Sort by priority (descending), take top N
        all_interactive.sort(key=lambda x: x[2], reverse=True)
        all_interactive = all_interactive[:max_elements]
        truncated = True

    # Extract just the dicts from the tuples
    interactive = [entry for _, entry, _ in all_interactive]

    # Append navigation chrome (not counted against limit)
    interactive.extend(navigation_chrome)

    # Build prose summary
    parts: list[str] = []

    # Identify app context from Application element
    app_elements = [e for e in elements if e.type == "Application"]
    if app_elements and app_elements[0].label.strip():
        parts.append(f"{app_elements[0].label.strip()} screen")
    else:
        parts.append("Screen")

    # Count description
    type_desc = []
    for t, count in type_counts.most_common():
        if t == "Application":
            continue
        type_desc.append(f"{count} {t.lower()}{'s' if count > 1 else ''}")
    if type_desc:
        parts[0] += f" with {', '.join(type_desc[:4])}"
        if len(type_desc) > 4:
            parts[0] += f", and {len(type_desc) - 4} more type(s)"
    parts[0] += "."

    # List interactive element labels, each quoted: they are joined with
    # commas, and a label can hold one -- iOS gives a Settings row and its
    # value as one label, "iOS Version, 27.2" -- so bare, one label read as
    # two, and a selector written from the summary missed.
    labeled = [_quoted(e["label"]) for e in interactive if e["label"]]
    if labeled:
        parts.append(f"Interactive elements: {', '.join(labeled[:15])}")
        if len(labeled) > 15:
            parts[-1] += f", and {len(labeled) - 15} more"
        parts[-1] += "."

    # Note any elements with values (e.g. search bar text, slider position)
    valued = [(_quoted(e["label"]) if e["label"] else e["type"], e["value"])
              for e in interactive if e.get("value")]
    if valued:
        val_strs = [f"{name}: {_quoted(val)}" for name, val in valued[:5]]
        parts.append(f"Values: {', '.join(val_strs)}.")

    summary = " ".join(parts)

    return {
        "summary": summary,
        "element_count": len(elements),
        "element_types": dict(type_counts),
        "interactive_elements": interactive,
        "truncated": truncated,
        "total_interactive_elements": total_interactive,
        "max_elements": max_elements,
    }


# ---------------------------------------------------------------------------
# Hierarchy queries (Phase 4b-delta)
# ---------------------------------------------------------------------------


def _find_node(tree: list[dict], identifier: str | None, label: str | None) -> dict | None:
    """Recursively search nested tree for a node matching identifier or label."""
    for node in tree:
        # Check identifier (case-sensitive)
        if identifier and (node.get("AXUniqueId") == identifier):
            return node
        # Check label (case-insensitive)
        node_label = node.get("AXLabel") or ""
        if label and node_label.lower() == label.lower():
            return node
        # Recurse into children
        children = node.get("children", [])
        if children:
            found = _find_node(children, identifier, label)
            if found:
                return found
    return None


def _flatten_children(nodes: list[dict], depth: int = 0) -> list[dict]:
    """Flatten nested tree WITHOUT mutating input, stamping each copy with its
    ``depth`` below the parent the caller started from (#636)."""
    result: list[dict] = []
    for node in nodes:
        # Copy without children key to avoid mutation
        flat_node = {k: v for k, v in node.items() if k != "children"}
        flat_node["depth"] = depth
        result.append(flat_node)
        children = node.get("children", [])
        if children:
            result.extend(_flatten_children(children, depth + 1))
    return result


def find_children_of(
    nested_tree: list[dict],
    parent_identifier: str | None = None,
    parent_label: str | None = None,
) -> list[dict]:
    """Find all descendants of a specific parent in the nested tree.

    Searches by identifier first, falls back to label (case-insensitive).
    Returns flat list of raw dicts (not UIElements). Empty if parent not found.
    """
    parent = _find_node(nested_tree, identifier=parent_identifier, label=parent_label)
    if parent is None:
        return []
    children = parent.get("children", [])
    if not children:
        return []
    return _flatten_children(children)
