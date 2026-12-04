"""Checks in a path: what makes a replay say `bug` or `fixed` (#813, phase 3).

A replay that only runs steps says whether each step's own call worked, and
nothing about the bug the path was kept for: a path replayed after the fix
"passes" exactly as it did before. A check is a step that looks instead of
acting, and says what the bug looks like:

- `element`: an element's condition, as `wait_for_element` takes it
  (`visible`, `not_exists`, `value_equals`, ...);
- `screen`: which screen this is, by the loaded knowledge base
  (`identify_screen`);
- `app`: whether the app is running -- a crash is the bug most worth a test;
- `flow`: whether a matching request went out since the replay began.

Each waits up to its `timeout` for its condition to hold. What holding means
is the check's `means`:

- `bug` (the default): holding is the bug showing. Not holding is the bug
  gone -- but only if the replay got there and could tell.
- `reached`: a checkpoint. Not holding means the replay is not where the
  recording was, so it stops there as diverged, and the bug checks after it
  are never read as `fixed` on the strength of a screen they were not on.

The verdict over a replay is `bug` when any bug check held, `fixed` when
every bug check was read and none held, and `inconclusive` otherwise: a
replay that diverged before a bug check, a check that could not tell, or one
read after gaps an `allow_gaps` replay skipped, whose actions may be what
made the bug.
Never `fixed` on a check that did not run -- that is the false all-clear a
test exists to prevent.
"""

from __future__ import annotations

from typing import Any

#: The kinds of check and the conditions each takes.
CONDITIONS: dict[str, frozenset[str]] = {
    "element": frozenset({"exists", "not_exists", "visible", "enabled", "disabled",
                          "value_equals", "value_contains"}),
    "screen": frozenset({"is", "is_not"}),
    "app": frozenset({"running", "not_running"}),
    "flow": frozenset({"seen", "not_seen"}),
}

#: What a check holding means.
MEANS = frozenset({"bug", "reached"})

#: The fields a flow check may match on, and their types: `wait_for_flow`'s.
FLOW_FIELDS: dict[str, tuple[type, ...]] = {
    "host": (str,), "path_contains": (str,), "method": (str,),
    "status_min": (int,), "status_max": (int,), "has_error": (bool,),
    "scheme": (str,),
}

#: A flow check's `scheme`: `http` also makes absence readable on a simulator
#: whose HTTPS is passed through (#850).
SCHEMES = ("http", "https")

#: The longest a check waits for its condition, as `wait_for_element` allows.
MAX_TIMEOUT = 60.0

#: How long a check waits when its step does not say: `add_check`'s default,
#: and a replay's for a check written by hand without one. Not the replay's
#: `wait_s`, which is how long an action waits for its element: a `wait_s`
#: of 0 would read a bug that takes a moment to show as fixed.
DEFAULT_TIMEOUT = 5.0

#: The selector fields an element check may name: `tap_element`'s.
_SELECT = frozenset({"identifier", "label", "label_contains", "label_prefix",
                     "element_type"})


def means(step: dict) -> str:
    return step.get("means") or "bug"


def malformed(step: dict) -> list[tuple[str, str]]:
    """What is wrong with a check step, as (field, problem): never the values."""
    out: list[tuple[str, str]] = []
    check, cond = step.get("check"), step.get("condition")
    # Types first: a list here is unhashable, and the membership tests below
    # would raise rather than refuse (CodeRabbit, #849).
    for name in ("check", "condition", "means"):
        if step.get(name) is not None and not isinstance(step[name], str):
            out.append((name, "not a string"))
    if out:
        return out
    if check not in CONDITIONS:
        out.append(("check", f"not one of {', '.join(sorted(CONDITIONS))}"))
        return out
    if cond not in CONDITIONS[check]:
        out.append(("condition", f"a {check} check takes one of "
                                 f"{', '.join(sorted(CONDITIONS[check]))}"))
    if step.get("means") is not None and step.get("means") not in MEANS:
        out.append(("means", f"not one of {', '.join(sorted(MEANS))}"))
    t = step.get("timeout")
    if t is not None and (isinstance(t, bool) or not isinstance(t, int | float)
                          or not 0 <= t <= MAX_TIMEOUT):
        out.append(("timeout", f"not a number of seconds from 0 to {MAX_TIMEOUT:g}"))
    if check == "element":
        sel = step.get("select")
        if not isinstance(sel, dict) or not sel:
            out.append(("select", "an element check needs the element's selector"))
        elif set(sel) - _SELECT:
            out.append(("select", "names fields no selector has: "
                                  + ", ".join(sorted(set(sel) - _SELECT))))
        elif any(not isinstance(v, str) for v in sel.values()):
            out.append(("select", "its values are not strings"))
        elif len({"label", "label_contains", "label_prefix"} & set(sel)) > 1:
            # As wait_for_element refuses it: a check that could never be read.
            out.append(("select", "only one of label, label_contains or label_prefix"))
        if cond in ("value_equals", "value_contains") and not isinstance(
                step.get("value"), str):
            out.append(("value", f"{cond} needs the value, as a string"))
    elif check == "screen":
        if not isinstance(step.get("screen_name"), str) or not step["screen_name"]:
            out.append(("screen_name", "a screen check needs the screen's name"))
        if step.get("app") is not None and not isinstance(step["app"], str):
            out.append(("app", "not a string"))
    elif check == "app":
        if not isinstance(step.get("bundle_id"), str) or not step["bundle_id"]:
            out.append(("bundle_id", "an app check needs the app's bundle id"))
    elif check == "flow":
        flow = step.get("flow")
        if not isinstance(flow, dict) or not flow:
            out.append(("flow", "a flow check needs what to match: "
                                + ", ".join(FLOW_FIELDS)))
        elif set(flow) - set(FLOW_FIELDS):
            out.append(("flow", "names fields a flow is not matched on: "
                                + ", ".join(sorted(set(flow) - set(FLOW_FIELDS)))))
        else:
            for k, v in flow.items():
                types = FLOW_FIELDS[k]
                if (isinstance(v, bool) and bool not in types) or not isinstance(v, types):
                    out.append(("flow", f"{k} is not a {types[0].__name__}"))
                elif k == "scheme" and v not in SCHEMES:
                    out.append(("flow", "scheme is http or https"))
    return out


def says(step: dict, held: bool | None) -> str:
    """What one check's reading says: `bug` or `fixed` for a bug check,
    `reached` or `not_reached` for a checkpoint, `unknown` when it could not
    tell."""
    if held is None:
        return "unknown"
    if means(step) == "reached":
        return "reached" if held else "not_reached"
    return "bug" if held else "fixed"


def verdict(steps: list[dict], checks: list[dict]) -> str | None:
    """The replay's verdict from the checks it read, or None for a path with
    no bug check: a path that only replays says nothing about a bug.

    `checks` holds one reading per check that ran, each with its `says`."""
    total = sum(1 for s in steps if s.get("kind") == "check" and means(s) == "bug")
    if not total:
        return None
    read = [c for c in checks if c.get("means") == "bug"]
    if any(c.get("says") == "bug" for c in read):
        return "bug"
    # A check read after gaps the replay skipped (`after_gaps`) says only that
    # the bug did not show without them.
    if len(read) < total or any(c.get("says") != "fixed" or c.get("after_gaps")
                                for c in read):
        return "inconclusive"
    return "fixed"


def strings(step: dict) -> list[str]:
    """Every string a check would put in a path file, for the secrets test."""
    out: list[Any] = [step.get("value"), step.get("screen_name"), step.get("app"),
                      step.get("bundle_id")]
    for d in (step.get("select"), step.get("flow")):
        if isinstance(d, dict):
            out += list(d.values())
    return [s for s in out if isinstance(s, str)]
