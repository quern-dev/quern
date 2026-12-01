"""Accessibility problems a screen read can see for free (#812).

Two things a screen-reader user or a shaky thumb runs into, read from the tree
the read already has, so they cost no call to the device:

- **Controls with no name:** a tappable element with no label of its own and
  no labelled element inside it, so VoiceOver or TalkBack has nothing to say.
- **Small touch targets:** under 44 pt on iOS (Apple's HIG) or 48 dp on
  Android (Material).

The keyboard is the system's, and is left out: on iOS found by its keys'
identifiers (`_keyboard_region`), its predictive bar included; on Android by
its package, read from the phone's default input method (an LG's is
com.lge.ime), along with the system bars.

The rules follow pierridotite/mobile-agent-testers' `scripts/a11y.py` (MIT),
which runs them on every screen its agents read: a control covering more than
40% of the screen is a background tap area, not one to name; switches (which quern
calls CheckBox), cells, sliders and text fields are exempt from the iOS size
rule; an element cut by the screen
edge (or, on Android, by a scrolling container) along its short side is partly
scrolled off, not small; disabled controls are skipped. It is a prompt to look,
not a verdict: the answer says to confirm on a screenshot.

Known limit, measured on an Android 13 emulator: uiautomator reports bounds
clipped to what is visible, so a control flush with the edge of a scrolling
area looks exactly like one partly scrolled off, and is not size-checked. A
24 dp button at the top of a tab pager was missed that way, while a 32 dp
one beside it, clear of the edge, was caught. Telling the two apart needs each
scroller's direction, which uiautomator does not give reliably.
"""

from __future__ import annotations

from server.models import UIElement

#: (x1, y1, x2, y2): an element's frame by its edges.
Box = tuple[float, float, float, float]

#: Listed of each kind; the rest are counted.
MAX_LISTED = 4
#: Larger than this share of the screen: a background tap area.
BACKGROUND_SHARE = 0.4

IOS_ACTIVE = frozenset({"Button", "Link", "Tab", "Switch", "Slider", "Cell", "MenuItem",
                        "Stepper", "SegmentedControl", "RadioButton", "CheckBox", "Toggle",
                        "SearchField", "TextField", "SecureTextField"})
#: Exempt from the iOS size rule: their tap area is larger than the frame
#: says. Measured in Settings on an iOS 27.2 simulator: a switch reads as a
#: 28 pt CheckBox inside the 52 pt row that takes the tap, and the search
#: field as 28 pt inside its bar. Still checked for a name.
IOS_SIZE_EXEMPT = frozenset({"Switch", "CheckBox", "Toggle", "Cell", "Slider",
                             "TextField", "SecureTextField", "SearchField"})
#: A field is named by its placeholder too, which the tree gives as its value.
_FIELDS = frozenset({"TextField", "SecureTextField", "SearchField"})


def _box(el: UIElement) -> Box | None:
    f = el.frame or {}
    try:
        x, y, w, h = (float(f[k]) for k in ("x", "y", "width", "height"))
    except (KeyError, TypeError, ValueError):
        return None
    return (x, y, x + w, y + h) if w > 0 and h > 0 else None


def _inside(inner: Box, outer: Box, slack: float = 1.0) -> bool:
    return (outer[0] - slack <= inner[0] and outer[1] - slack <= inner[1]
            and inner[2] <= outer[2] + slack and inner[3] <= outer[3] + slack)


def _cut(box: Box, frames: list[Box], small_is_height: bool) -> bool:
    """Whether `box` touches or crosses one of `frames`' edges along its small side."""
    x1, y1, x2, y2 = box
    for fx1, fy1, fx2, fy2 in frames:
        if small_is_height and (y1 <= fy1 or y2 >= fy2):
            return True
        if not small_is_height and (x1 <= fx1 or x2 >= fx2):
            return True
    return False


#: Identifiers the iOS keyboard's own keys carry. Measured on an iOS 27.2
#: simulator (sim-bridge) and an iPhone 11's tree push: shift, delete, space,
#: more, emoji, dictation; the keys themselves are Buttons with no type to
#: tell them from the app's.
KEY_IDENTIFIERS = frozenset({"shift", "delete", "space", "more", "emoji", "dictation"})
#: How far above the keyboard its predictive bar reaches, in points.
PREDICTIVE_BAR_PT = 50.0


def _keyboard_region(elements: list[UIElement], screen: Box) -> Box | None:
    """Where the iOS keyboard is, its predictive bar included, or None.

    The keyboard is the system's, not the app's: its letter keys are 39 pt
    wide, and its suggestion cells have no labels, so without this every
    screen with a keyboard up reported 26 small targets and 3 unnamed
    controls (CodeRabbit on #825, measured). Found by its keys: the smallest
    full-width element holding two of them that reaches the screen's bottom,
    else the rows above the lowest key.
    """
    keys = [b for e in elements if (e.identifier or "") in KEY_IDENTIFIERS
            and (b := _box(e)) is not None]
    if len(keys) < 2:
        return None
    width = screen[2] - screen[0]
    holders = []
    height = screen[3] - screen[1]
    for e in elements:
        b = _box(e)
        # Not the window itself, nor anything most of the screen tall: either
        # would make every control "the keyboard's" (mutation found it).
        if (b is None or e.type == "Application" or b[3] - b[1] > 0.6 * height
                or b[2] - b[0] < 0.9 * width or b[3] < screen[3] - 2
                or sum(_inside(k, b) for k in keys) < 2):
            continue
        holders.append(b)
    if holders:
        top = min(holders, key=lambda b: (b[3] - b[1]))[1]
    else:
        row = max(k[3] - k[1] for k in keys)
        top = min(k[1] for k in keys) - 3 * row
    return (screen[0], top - PREDICTIVE_BAR_PT, screen[2], screen[3])


def _attr(el: UIElement, name: str) -> bool:
    return (el.extra_attrs or {}).get(name) == "true"


def _active(el: UIElement, android: bool) -> bool:
    if not el.enabled:
        return False
    if android:
        return _attr(el, "clickable") or _attr(el, "long-clickable") or _attr(el, "checkable")
    return el.type in IOS_ACTIVE


def _named_inside(i: int, els: list[UIElement], box: Box) -> bool:
    """Whether a labelled element sits inside the control: its own text, as
    a screen reader reads it. By nesting where the read has it, else by frame."""
    depth = els[i].depth
    if depth is not None:
        for other in els[i + 1:]:
            if other.depth is None or other.depth <= depth:
                break
            if other.label.strip():
                return True
        return False
    for other in els:
        if other is els[i] or not other.label.strip():
            continue
        inner = _box(other)
        if inner and _inside(inner, box):
            return True
    return False


#: Never the app's on Android: the status and navigation bars.
SYSTEM_PACKAGES = frozenset({"com.android.systemui"})


def _not_the_apps(el: UIElement, keyboard_package: str | None) -> bool:
    """An Android element the system draws: the keyboard (its window is in
    the tree while it is up -- measured, Gboard's keys gave 39 small targets
    on a moto x4) or the system bars."""
    package = (el.extra_attrs or {}).get("package") or ""
    return (package in SYSTEM_PACKAGES or "inputmethod" in package
            or (keyboard_package is not None and package == keyboard_package))


def check(elements: list[UIElement], platform: str, px_per_unit: float | None = 1.0,
          keyboard_package: str | None = None) -> dict | None:
    """The screen's accessibility findings, or None when it passes.

    `platform` is "ios" (frames in points) or "android" (frames in pixels,
    `px_per_unit` pixels per dp; None when the density could not be read,
    and then sizes are not judged -- a guess at the scale is a guess at the
    answer, and that is said rather than left out).
    """
    android = platform == "android"
    unit, minimum = ("dp", 48) if android else ("pt", 44)
    screen = next((_box(e) for e in elements if e.type == "Application" and _box(e)), None)
    if screen is None:
        boxes = [b for b in (_box(e) for e in elements) if b]
        if not boxes:
            return None
        screen = (0.0, 0.0, max(b[2] for b in boxes), max(b[3] for b in boxes))
    area = (screen[2] - screen[0]) * (screen[3] - screen[1])
    # Android's keyboard is told by its package instead (`_not_the_apps`).
    keyboard = None if android else _keyboard_region(elements, screen)

    unnamed: list[dict] = []
    small: list[dict] = []
    seen: set = set()
    scrolls: list[tuple[list, int | None]] = []
    for i, el in enumerate(elements):
        box = _box(el)
        if box is None:
            continue
        if android:
            while scrolls and el.depth is not None and scrolls[-1][1] is not None \
                    and el.depth <= scrolls[-1][1]:
                scrolls.pop()
            if _attr(el, "scrollable"):
                scrolls.append((list(box), el.depth))
        if not _active(el, android):
            continue
        if keyboard is not None and _inside(box, keyboard):
            continue
        if android and _not_the_apps(el, keyboard_package):
            continue
        cx, cy = round((box[0] + box[2]) / 2), round((box[1] + box[3]) / 2)
        if not (screen[0] <= cx <= screen[2] and screen[1] <= cy <= screen[3]):
            continue
        key = (box, el.type)
        if key in seen:
            continue
        seen.add(key)
        w, h = box[2] - box[0], box[3] - box[1]
        frames = [screen] + ([tuple(s[0]) for s in scrolls] if android else [])
        # Android bounds are clipped to what is visible, and a clipped
        # control's text can be clipped away entirely: measured on a moto x4,
        # a Settings tile 22 px into view had no child left to name it.
        clipped = android and _cut(box, frames, h <= w)
        named = (el.label.strip() or (el.type in _FIELDS and (el.value or "").strip())
                 or _named_inside(i, elements, box))
        if not named and not clipped and w * h <= BACKGROUND_SHARE * area:
            unnamed.append({"type": el.type, "x": cx, "y": cy,
                            **({"identifier": el.identifier} if el.identifier else {})})
        if px_per_unit is None or (not android and el.type in IOS_SIZE_EXEMPT):
            continue
        # Compared before rounding: 125 px at 2.625 px/dp is 47.6 dp, short of
        # 48, though it rounds to it (CodeRabbit on #825).
        wd, hd = w / px_per_unit, h / px_per_unit
        wu, hu = round(wd), round(hd)
        if min(wd, hd) < minimum and not _cut(box, frames, hd <= wd):
            small.append({"type": el.type, "label": el.label[:40], "width": wu,
                          "height": hu, "x": cx, "y": cy})

    if not unnamed and not small and px_per_unit is not None:
        return None
    parts = []
    if unnamed:
        parts.append(f"{len(unnamed)} control{'s' if len(unnamed) != 1 else ''} with no name "
                     "for a screen reader")
    if small:
        parts.append(f"{len(small)} touch target{'s' if len(small) != 1 else ''} under "
                     f"{minimum} {unit}")
    result: dict = {"minimum_target": f"{minimum} {unit}"}
    if unnamed:
        result["unnamed"] = unnamed[:MAX_LISTED]
        result["unnamed_count"] = len(unnamed)
    if small:
        result["small_targets"] = small[:MAX_LISTED]
        result["small_target_count"] = len(small)
    if px_per_unit is None:
        result["sizes_checked"] = False
        parts.append("touch target sizes not checked: the screen's density could not be read")
    result["note"] = ("; ".join(parts) + ". Confirm on a screenshot before reporting: "
                      "report each kind once, as minor unless it stops a task.")
    return result
