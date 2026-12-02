"""A recording's steps as one path a replay can run (#813).

The path is the recording's action entries that carry a step
(`server/recording/steps.py`), in the order the actions began, with each kept value named as it is
in the recording's `params.json` -- `TEXT_1`, `URL_1`, `ENV_1` -- and never
given. The values stay in that file, beside the recording, for the replay
on this machine; the path is the part meant to be shared or committed.

**A path says what it is missing.** A replay of a path with a hole in it
runs, and fails somewhere unrelated to the hole, which is the misdirection
this codebase keeps meeting. So the export lists, rather than skips:

- `gaps`: actions that changed the device and have no step -- a gesture, a
  location set, a permission grant -- device actions cancelled part-way, and
  spans the recording says it does not
  cover (dropped actions, a pause across a restart);
- `missing_values`: steps whose kept value is not in `params.json`, such as
  text typed while the recording could not write it;

and `complete` is true only with neither, on a recording that stopped
cleanly. A path still being recorded is not complete either.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from server.recording import recorder as recording_mod
from server.recording.steps import STEP_VERSION

#: The version of the path file's shape.
PATH_FORMAT = "quern-path"
PATH_VERSION = 1

#: Categories of action that change the device. One of these with no step is
#: something the replay would not do, and so a gap.
_CHANGING = frozenset({"device.action", "device.lifecycle"})

#: Actions made of other actions, each with its own entry and step: a replay
#: (#813) is not itself something a replay would do, nor a gap.
_CONTAINERS = frozenset({"replay_path"})

#: Outcomes of an action that did nothing: neither a step nor a gap.
_NOT_DONE = frozenset({"failed", "not_found", "ambiguous", "obstructed", "started"})

#: An action cut off part-way, which may have taken effect (input is not
#: idempotent): a gap when it could have changed the device, never a step.
_CUT_OFF = "cancelled"

#: Step fields that name a kept value, and the kind each is kept as.
_REF_FIELDS = {"text_ref": "text", "url_ref": "url", "env_ref": "env"}

#: Every action line starts with this: `_line` writes `type` first, compactly.
_ACTION_PREFIX = '{"type":"action",'


def _actions(events: Path) -> tuple[list[dict], int]:
    """The action entries in the file, in order, and how many lines could not
    be read. Other lines are skipped by their prefix, unparsed: a recording's
    flows carry their bodies, and the steps need none of them."""
    out, bad = [], 0
    with open(events, encoding="utf-8", errors="replace") as f:
        for line in f:
            if not line.startswith(_ACTION_PREFIX):
                continue
            try:
                data = json.loads(line).get("data")
            except ValueError:
                bad += 1
                continue
            if isinstance(data, dict):
                out.append(data)
    return out, bad


def _started(entry: dict) -> datetime | None:
    """When the action began, on the wall clock: its entry is written when it
    ends. The wall clock rather than `started_monotonic`, which starts again
    from zero when the Mac does, and a recording can span that."""
    try:
        end = datetime.fromisoformat(str(entry.get("timestamp")))
    except ValueError:
        return None
    ms = entry.get("duration_ms")
    return end - timedelta(milliseconds=ms) if isinstance(ms, int | float) else end


def _in_start_order(entries: list[dict]) -> list[dict]:
    """The entries ordered by when each action began, not when it was written:
    a launch waiting on its after-screenshot is written after a tap that began
    later and finished first, and a replay must launch before it taps. An entry
    with no readable time keeps its place after the one before it."""
    keyed, last = [], None
    for i, e in enumerate(entries):
        at = _started(e)
        if at is not None and (last is None or at.tzinfo == last.tzinfo):
            last = at
        keyed.append((last, i, e))
    if any(k is None for k, _, _ in keyed):
        return entries
    return [e for _, _, e in sorted(keyed, key=lambda t: (t[0], t[1]))]


def export(directory: Path, *, live: bool = False) -> dict[str, Any]:
    """The path held by the recording in `directory`.

    Raises OSError when the events file cannot be read, and ValueError when
    the params file is there and unreadable: a path whose values cannot be
    named is not one to hand out as if it were whole.
    """
    # The markers first: a stop writes its last actions and then its stopped
    # marker in one batch, so markers that show a clean stop were read after
    # the actions before them reached the file. Read the other way round, an
    # export racing a stop could see the stop and miss the last steps.
    loaded = recording_mod.load(directory, live=live, markers_only=True)
    entries, bad = _actions(directory / recording_mod.EVENTS)
    params = recording_mod.read_params(directory)
    name_of = {v["ref"]: name for name, v in params.items()}

    steps: list[dict] = []
    gaps: list[dict] = []
    missing: list[dict] = []
    for e in _in_start_order(entries):
        outcome = e.get("outcome") or ""
        if outcome in _NOT_DONE or e.get("action") in _CONTAINERS:
            continue
        if outcome == _CUT_OFF:
            if e.get("category") in _CHANGING:
                gaps.append({"at": e.get("timestamp"), "action": e.get("action"),
                             "why": "it was cancelled part-way, and may have taken effect"})
            continue
        step = e.get("step")
        if not isinstance(step, dict):
            if e.get("category") in _CHANGING:
                gaps.append({"at": e.get("timestamp"), "action": e.get("action"),
                             "why": "this action has no replay step"})
            continue
        if step.get("v") != STEP_VERSION:
            gaps.append({"at": e.get("timestamp"), "action": e.get("action"),
                         "why": f"its step is version {step.get('v')!r}, not "
                                f"{STEP_VERSION}"})
            continue
        shown = {k: v for k, v in step.items() if k not in _REF_FIELDS and k != "v"}
        n = len(steps) + 1
        for field, kind in _REF_FIELDS.items():
            ref = step.get(field)
            if not ref:
                continue
            name = name_of.get(ref)
            # The name, or null with the step listed: never the ref, which
            # names nothing a replay could find.
            shown[kind] = name
            if name is None:
                missing.append({"step": n, "kind": kind})
        steps.append({"n": n, "at": e.get("timestamp"), "outcome": outcome, **shown})

    for start, end, what, why in loaded.holes:
        if "action" in what:
            gaps.append({"from": start.isoformat() if start else None,
                         "to": end.isoformat() if end else None, "why": why})

    incomplete = []
    if live:
        incomplete.append("the recording is still running")
    elif not loaded.stopped:
        incomplete.append("the recording never stopped cleanly")
    if gaps:
        incomplete.append(f"{len(gaps)} gap(s): see gaps")
    if missing:
        incomplete.append(f"{len(missing)} step(s) name a value params.json does not hold")
    if bad:
        incomplete.append(f"{bad} action line(s) could not be read")

    used = sorted({s[k] for s in steps for k in _REF_FIELDS.values() if s.get(k)})
    return {
        "format": PATH_FORMAT,
        "version": PATH_VERSION,
        "udid": loaded.udid,
        "steps": steps,
        "gaps": gaps,
        "missing_values": missing,
        # Where the values are, and which -- never what they are.
        "params": {"file": str(directory / recording_mod.PARAMS) if params else None,
                   "names": used},
        "complete": not incomplete,
        "incomplete_because": incomplete,
    }
