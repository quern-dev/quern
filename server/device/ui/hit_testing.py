"""Where a tap lands: hit-testing, occlusion, nested matches and the element
covering a point. One judgement, shared by every place that asks (#816).
"""

from __future__ import annotations

import contextvars

from server.models import (
    UIElement,
)


def covering_name(result: dict) -> str:
    """What an obstructed result says is in the way, for a sentence."""
    covering = result.get("covered_by") or {}
    what = f"{covering.get('type') or 'an element'} '{covering.get('label') or ''}'"
    return what.replace(" ''", "")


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
