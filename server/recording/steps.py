"""What an action did, in a form that can be run again without an agent (#813).

An agent that finds a bug took a path no script would have written. Keeping
that path turns the bug into a test -- but only if what is kept survives the
next build. So a step stores what was *asked for* and what *answered*, not
where the finger went:

- a tap on an element keeps the selector the caller gave (label, identifier,
  type, ...) and the element that matched it, with the point it was tapped
  at. A replay looks for the element again; the point is evidence of where it
  was, for the report when it cannot be found, never a fallback.
- a tap or swipe by coordinates keeps the coordinates and the screen size they
  were measured against, when quern knows it, so a replay on another screen
  can say it is not comparable instead of tapping somewhere else.
- **typed text is never in a step.** It goes by name (`TEXT_1`, `TEXT_2`,
  ...) into `params.json` beside the recording that saw it, readable only by
  its owner and never served by the recording's file routes. The step holds a
  random ref and the length. A URL with a secret in its query (by the #742
  rules) is kept the same way, as `URL_1`, so a token in a deep link does not
  land in a file someone commits.

A step is set by the handler once the action has happened, and dropped from
the entry for any outcome that means nothing happened (`server/api/actions.py`),
so a path holds only what changed the device.

The export -- a recording's steps as one path file -- is `path.py`.
"""

from __future__ import annotations

import secrets
from typing import Any

#: The version of a step's shape. A replay refuses a version it does not know
#: rather than guessing what the fields meant.
STEP_VERSION = 1

#: The selector fields `tap_element` and `scroll_to_element` take, in the
#: order a replay should trust them: an identifier survives a relabel.
SELECTOR_FIELDS = ("identifier", "label", "label_contains", "label_prefix",
                   "element_type", "value")

#: What a matched element is kept by. Coordinates are the evidence of where
#: it was; the rest is what a replay matches on.
MATCHED_FIELDS = ("label", "identifier", "type", "x", "y", "source")


def new_ref() -> str:
    """A random name for one kept value, unrelated to the value itself."""
    return "v-" + secrets.token_hex(6)


def _compact(d: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in d.items() if v is not None and v != ""}


def selector(body: Any) -> dict[str, Any]:
    """The fields of a request that name an element, the ones given only."""
    return _compact({k: getattr(body, k, None) for k in SELECTOR_FIELDS})


def matched(tapped: Any) -> dict[str, Any] | None:
    """The element that answered, from a `tapped` result, or None."""
    if not isinstance(tapped, dict):
        return None
    kept = _compact({k: tapped.get(k) for k in MATCHED_FIELDS})
    return kept or None


def screen(controller: Any, udid: str) -> dict[str, float] | None:
    """The screen size quern last read for this device, in its own units
    (points on iOS), or None when it has read none.

    From the Application frame every tree read keeps (`_screen_bounds`), so it
    is there after the tap that has just invalidated the tree cache. None is
    said as absence on the step, never as a size: a coordinate step with no
    screen is one a replay cannot check for a different screen.
    """
    seen = getattr(controller, "_screen_bounds", None)
    bounds = seen.get(udid) if isinstance(seen, dict) else None
    if not (isinstance(bounds, tuple) and len(bounds) == 4):
        return None
    return {"width": bounds[2], "height": bounds[3]}


def step(kind: str, **fields: Any) -> dict[str, Any]:
    """One step: its kind, the step version, and the fields that were given."""
    return {"kind": kind, "v": STEP_VERSION, **_compact(fields)}


def keep(request: Any, udid: str, kind: str, value: str) -> str:
    """Keep `value` in the params file of each recording taking this device's
    actions, and return the ref the step names it by (#813).

    The ref is made whether or not a recording kept it: the step is the same
    shape either way, and a path exported from a recording that missed it
    reports the value missing rather than the step looking complete.
    """
    ref = new_ref()
    manager = getattr(getattr(getattr(request, "app", None), "state", None),
                      "recordings", None)
    if manager is not None and udid:
        manager.keep_value(udid, ref, kind, value)
    return ref


def url_fields(request: Any, udid: str, url: str) -> dict[str, Any]:
    """A URL for a step: as it is, or -- when the #742 rules redact part of
    it -- shown redacted, with the real one kept as a `URL_<n>` value."""
    from server.proxy import redact

    shown = redact.redact_text(url)
    if shown == url:
        return {"url": url}
    return {"url_ref": keep(request, udid, "URL", url), "url_shown": shown}
