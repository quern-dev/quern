"""What on a screen read is the system's, not the app's (#815).

An agent reading a screen cannot always tell the app's own elements from what
the system draws over them, and files the system's as the app's bugs: 3 of
pierridotite/mobile-agent-testers' 20 agents reported the iOS Simulator's
keyboard as a bug in the app under test. So each read says where its elements
come from, wherever a backend can tell, and nothing where it cannot:

- **iOS simulator (sim-bridge):** the keyboard by its keys (`keyboard_region`),
  and SpringBoard by the front process sim-bridge names on the tree's root.
  Measured on an iOS 27.2 simulator: while a permission alert is up, the read
  holds the alert alone, under SpringBoard -- nothing of the app -- and so do
  the home screen, Notification Center and Control Center. An alert is told
  from those by its shape (`_alert`).
- **Android (u2):** by each node's package: the keyboard's (the phone's
  default input method, or any package naming "inputmethod"), the system bars
  (com.android.systemui), and system dialogs -- a permission prompt is its own
  activity, com.google.android.packageinstaller on Android 9 (measured on a
  moto x4) and the permission controller after it, and the framework's own
  dialogs ("isn't responding") are package `android`.
- **Anything else** (an iPhone's tree push, WDA, idb): only the keyboard, by
  its keys, which carry the same identifiers there (measured on an iPhone 11's
  tree push). Nothing else is told: unmeasured, and a guess at whose an
  element is would be a guess at the answer.
"""

from __future__ import annotations

from server.models import UIElement

#: (x1, y1, x2, y2): an element's frame by its edges.
Box = tuple[float, float, float, float]

KEYBOARD = "keyboard"
SYSTEM = "system"

#: Identifiers the iOS keyboard's own keys carry. Measured on an iOS 27.2
#: simulator (sim-bridge) and an iPhone 11's tree push: shift, delete, space,
#: more, emoji, dictation; the keys themselves are Buttons with no type to
#: tell them from the app's.
KEY_IDENTIFIERS = frozenset({"shift", "delete", "space", "more", "emoji", "dictation"})
#: How far above the keyboard its predictive bar reaches, in points.
PREDICTIVE_BAR_PT = 50.0
#: How far above the screen's bottom the keyboard's lowest keys may end, in
#: points: measured on an iOS 27.2 simulator, its space bar ends 61 pt above
#: it, over the home indicator. Keys ending higher are the app's: two toolbar
#: buttons named `more` and `delete` are not a keyboard (CodeRabbit on #831).
KEYS_REACH_PT = 100.0
#: Where the elements an app's web page added to the read come from: they are
#: the app's, even merged into a read SpringBoard answered (CodeRabbit on #831).
WEB_SOURCES = frozenset({"web-inspector", "web-probe"})
#: What the keyboard says the first time it comes up on a new simulator, in
#: place of its keys -- in the app's own tree, with no key to find it by.
#: Measured on an iOS 27.2 simulator over Settings' search, with a Continue
#: button under it: the "keyboard sheet" mobile-agent-testers' agents filed
#: as the app's bug. English only: another language's wording is unmeasured,
#: and a guess at it would be a guess at whose the sheet is.
KEYBOARD_SHEET_TEXTS = frozenset({
    "Speed up your typing by sliding your finger across the letters to compose a word.",
})

#: The system bars, never the app's.
SYSTEM_BAR_PACKAGES = frozenset({"com.android.systemui"})
#: System dialogs over the app: permission prompts and the framework's own.
SYSTEM_DIALOG_PACKAGES = frozenset({
    "android",
    "com.android.packageinstaller",
    "com.google.android.packageinstaller",
    "com.android.permissioncontroller",
    "com.google.android.permissioncontroller",
})

#: An alert's shape, measured on an iOS 27.2 simulator: a title, then
#: buttons at least 40 pt tall and 100 pt wide (48 pt tall, 140 or
#: 288 pt wide in the permission and widget alerts), all in a box centred on
#: the screen and narrower than it (288 pt of 402). The home screen's icons
#: carry their names as identifiers (a permission alert's buttons carry
#: others: `kTCCServiceAddressBook-deny-button`). Control Center's two
#: buttons are 29 pt icons in its corners, under 64 other elements -- read as
#: an alert titled "Carrier" until the size and centring rules were added.
_ALERT_MAX_WIDTH = 0.85
_ALERT_MIN_BUTTON = (100.0, 40.0)
_ALERT_CENTRE_SLACK = 0.1


def box(el: UIElement) -> Box | None:
    f = el.frame or {}
    try:
        x, y, w, h = (float(f[k]) for k in ("x", "y", "width", "height"))
    except (KeyError, TypeError, ValueError):
        return None
    return (x, y, x + w, y + h) if w > 0 and h > 0 else None


def inside(inner: Box, outer: Box, slack: float = 1.0) -> bool:
    return (outer[0] - slack <= inner[0] and outer[1] - slack <= inner[1]
            and inner[2] <= outer[2] + slack and inner[3] <= outer[3] + slack)


def screen_of(elements: list[UIElement]) -> Box | None:
    """The screen's frame: the Application's, else the elements' extent."""
    for e in elements:
        if e.type == "Application" and (b := box(e)) is not None:
            return b
    boxes = [b for b in (box(e) for e in elements) if b]
    if not boxes:
        return None
    return (0.0, 0.0, max(b[2] for b in boxes), max(b[3] for b in boxes))


def keyboard_region(elements: list[UIElement], screen: Box) -> Box | None:
    """Where the iOS keyboard is, its predictive bar included, or None.

    Its letter keys are 39 pt wide, and its suggestion cells have no labels,
    so without this every screen with a keyboard up reported 26 small targets
    and 3 unnamed controls (CodeRabbit on #825, measured). Its first-use sheet
    is found by its text, and reaches from that text to the screen's bottom.
    Otherwise found by its keys:
    the smallest full-width element holding two of them that reaches the
    screen's bottom, else -- when the keys themselves reach near the bottom,
    as the keyboard's do -- the rows above the lowest key.
    """
    sheet = [b for e in elements if e.label.strip() in KEYBOARD_SHEET_TEXTS
             and (b := box(e)) is not None]
    if sheet:
        return (screen[0], min(b[1] for b in sheet), screen[2], screen[3])
    keys = [b for e in elements if (e.identifier or "") in KEY_IDENTIFIERS
            and (b := box(e)) is not None]
    if len(keys) < 2:
        return None
    width = screen[2] - screen[0]
    height = screen[3] - screen[1]
    holders = []
    for e in elements:
        b = box(e)
        # Not the window itself, nor anything most of the screen tall: either
        # would make every control "the keyboard's" (mutation found it).
        if (b is None or e.type == "Application" or b[3] - b[1] > 0.6 * height
                or b[2] - b[0] < 0.9 * width or b[3] < screen[3] - 2
                or sum(inside(k, b) for k in keys) < 2):
            continue
        holders.append(b)
    if holders:
        top = min(holders, key=lambda b: (b[3] - b[1]))[1]
    elif max(k[3] for k in keys) < screen[3] - KEYS_REACH_PT:
        return None     # with no keyboard around them, keys that end high are the app's
    else:
        row = max(k[3] - k[1] for k in keys)
        top = min(k[1] for k in keys) - 3 * row
    return (screen[0], top - PREDICTIVE_BAR_PT, screen[2], screen[3])


def front_process(elements: list[UIElement]) -> dict | None:
    """The process sim-bridge read, from the root's attributes, or None
    where the backend does not say (every backend but sim-bridge)."""
    for e in elements:
        if e.type == "Application":
            attrs = e.extra_attrs or {}
            if "front_is_springboard" not in attrs:
                return None
            return {"bundle_id": attrs.get("front_bundle_id"),
                    "springboard": attrs.get("front_is_springboard") == "true"}
    return None


def _package(el: UIElement) -> str:
    return (el.extra_attrs or {}).get("package") or ""


def _android_origin(el: UIElement, keyboard_package: str | None) -> str | None:
    package = _package(el)
    if not package:
        return None
    if "inputmethod" in package or (keyboard_package and package == keyboard_package):
        return KEYBOARD
    if package in SYSTEM_BAR_PACKAGES or package in SYSTEM_DIALOG_PACKAGES:
        return SYSTEM
    return None


def origins(elements: list[UIElement], platform: str,
            keyboard_package: str | None = None) -> dict[int, str]:
    """Each element that is the system's, by its index: "keyboard" or "system".

    Elements absent from the answer are the app's, or could not be told.
    """
    found: dict[int, str] = {}
    if platform == "android":
        for i, el in enumerate(elements):
            if origin := _android_origin(el, keyboard_package):
                found[i] = origin
        return found
    front = front_process(elements)
    if front and front["springboard"]:
        return {i: SYSTEM for i, el in enumerate(elements)
                if el.type != "Application"
                and (el.extra_attrs or {}).get("source") not in WEB_SOURCES}
    screen = screen_of(elements)
    region = keyboard_region(elements, screen) if screen else None
    if region is not None:
        for i, el in enumerate(elements):
            if el.type != "Application" and (b := box(el)) is not None and inside(b, region):
                found[i] = KEYBOARD
    return found


def _alert(elements: list[UIElement], indices: list[int], screen: Box | None) -> dict | None:
    """An alert among these elements: a title and a few buttons, in a box
    narrower than the screen. None for a home screen or a panel."""
    buttons = [elements[i] for i in indices if elements[i].type == "Button"]
    texts = [elements[i] for i in indices
             if elements[i].type in ("StaticText", "Heading") and elements[i].label.strip()]
    if not buttons or not texts:
        return None
    if any(b.identifier and b.identifier == b.label for b in buttons):
        return None     # the home screen's icons carry their names as identifiers
    if screen is not None:
        sizes = [box(b) for b in buttons]
        if any(s is None or s[2] - s[0] < _ALERT_MIN_BUTTON[0]
               or s[3] - s[1] < _ALERT_MIN_BUTTON[1] for s in sizes):
            return None     # icons, not an alert's buttons
        boxes = [b for b in (box(e) for e in buttons + texts) if b]
        left, right = min(b[0] for b in boxes), max(b[2] for b in boxes)
        width = screen[2] - screen[0]
        if right - left > _ALERT_MAX_WIDTH * width:
            return None
        if abs((left + right) / 2 - (screen[0] + screen[2]) / 2) > _ALERT_CENTRE_SLACK * width:
            return None
    return {"title": texts[0].label.strip(),
            "buttons": [b.label for b in buttons if b.label.strip()]}


def describe(elements: list[UIElement], platform: str, found: dict[int, str],
             keyboard_package: str | None = None) -> dict | None:
    """What of the system's is on the screen, for the summary, or None.

    `found` is `origins`' answer for the same elements.
    """
    if not found:
        return None
    result: dict = {}
    lines: list[str] = []
    if KEYBOARD in found.values():
        result["keyboard"] = True
        lines.append("The keyboard is up: it is the system's, not the app's.")
    system = [i for i, origin in found.items() if origin == SYSTEM]
    screen = screen_of(elements)
    if platform == "android":
        dialog = [i for i in system if _package(elements[i]) in SYSTEM_DIALOG_PACKAGES]
        if dialog and (alert := _alert(elements, dialog, None)):
            alert["package"] = _package(elements[dialog[0]])
            result["alert"] = alert
    else:
        front = front_process(elements)
        if front and front["springboard"]:
            result["front"] = front["bundle_id"] or "SpringBoard"
            if alert := _alert(elements, system, screen):
                result["alert"] = alert
            else:
                lines.append("SpringBoard is in front, not an app: the home screen, "
                             "Notification Center, Control Center or the lock screen.")
    if "alert" in result:
        a = result["alert"]
        buttons = f" ({', '.join(a['buttons'])})" if a["buttons"] else ""
        lines.insert(0, f"A system alert is in front: \"{a['title']}\"{buttons}. "
                        "It is the system's, not the app's.")
    if not lines:
        return None
    result["note"] = " ".join(lines)
    return result
