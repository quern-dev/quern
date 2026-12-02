"""Running a path again with no agent: what a replay checks before it starts,
and the replays it keeps (#813, phase 2).

The route that drives a device through the steps is `server/api/replays.py`.
This holds the parts that need no device:

- **A path is checked before anything is tapped.** A path that is not whole
  (`complete: false`: gaps, a recording that never stopped, a kept value
  missing) is refused unless the caller passes `allow_gaps`, because a replay
  of a path with a hole in it runs, and then fails somewhere unrelated to the
  hole. With `allow_gaps` the gaps are reported where the replay passed them.
- **Values are supplied by name** (`TEXT_1`, `URL_1`, `ENV_1`), from the
  recording's `params.json` or from the caller. A step whose name has no value
  is refused up front, never typed as an empty string.
- **Replays are kept in memory, the newest few,** with the screenshot taken
  where one diverged. They are evidence for the next look, not a record: the
  recording is the record.
"""

from __future__ import annotations

import secrets
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any

from server.recording.path import PATH_FORMAT, PATH_VERSION

#: The step kinds a replay can run. A path with another kind is refused: a
#: step a replay skipped would be a hole nobody was told about.
RUNNABLE = frozenset({
    "tap", "swipe", "tap_element", "scroll_to_element", "type_text", "clear_text",
    "press_button", "launch_app", "terminate_app", "open_url",
})

#: How many replays are kept, with their screenshots.
KEPT = 20


class ReplayRefused(ValueError):
    """The path cannot be run as asked. `detail` says why, for a 400."""

    def __init__(self, detail: dict[str, Any]) -> None:
        super().__init__(detail.get("reason", "the path cannot be replayed"))
        self.detail = detail


def new_id() -> str:
    return "rep_" + secrets.token_hex(6)


def named(step: dict) -> dict[str, str | None]:
    """The fields of a step that name a kept value, and the names. `text` and
    `env` always do; `url` only beside `url_shown`, since a URL with no secret
    in it is kept as it is. A name of None is a value the recording missed."""
    out: dict[str, str | None] = {}
    for f in ("text", "env"):
        if f in step:
            out[f] = step[f]
    if "url_shown" in step and "url" in step:
        out["url"] = step["url"]
    return out


def values_of(params: dict[str, Any]) -> dict[str, str]:
    """`params.json` as names and values: `{"TEXT_1": {"ref", "value"}}` to
    `{"TEXT_1": value}`. Values a caller passes already have that shape."""
    out: dict[str, str] = {}
    for name, v in params.items():
        value = v.get("value") if isinstance(v, dict) else v
        if not isinstance(value, str):
            raise ReplayRefused({"reason": f"the value of {name} is not a string"})
        out[name] = value
    return out


def check(path: Any, values: dict[str, str], *, allow_gaps: bool) -> list[dict]:
    """The steps to run, after checking the path can be run as asked.

    Raises ReplayRefused naming what is wrong. Nothing on the device has
    happened yet, so a refusal costs nothing to retry."""
    if not isinstance(path, dict):
        raise ReplayRefused({"reason": "a path is a JSON object, as get_recording_path "
                                       "returns it"})
    if path.get("format") != PATH_FORMAT or path.get("version") != PATH_VERSION:
        raise ReplayRefused({
            "reason": f"this is not a {PATH_FORMAT} version {PATH_VERSION} path",
            "format": path.get("format"), "version": path.get("version")})
    steps = path.get("steps")
    if not isinstance(steps, list) or not all(isinstance(s, dict) for s in steps):
        raise ReplayRefused({"reason": "the path's steps are not a list of objects"})
    if not steps:
        raise ReplayRefused({"reason": "the path has no steps: nothing to replay"})

    unknown = sorted({str(s.get("kind")) for s in steps if s.get("kind") not in RUNNABLE})
    if unknown:
        raise ReplayRefused({
            "reason": f"the path has steps a replay cannot run: {', '.join(unknown)}",
            "runnable": sorted(RUNNABLE)})

    # Checked before completeness: a value nobody can supply is not something
    # allow_gaps can let through, since the step would have nothing to type.
    unnamed = [{"step": s.get("n"), "kind": f} for s in steps
               for f, name in named(s).items() if not name]
    lacking = sorted({name for s in steps for name in named(s).values()
                      if name and name not in values})
    if unnamed or lacking:
        raise ReplayRefused({
            "reason": "the path names values the replay was not given",
            **({"missing": lacking} if lacking else {}),
            **({"unnamed": unnamed,
                "note": "these were never kept: the recording could not write them"}
               if unnamed else {})})

    if not path.get("complete", False) and not allow_gaps:
        raise ReplayRefused({
            "reason": "the path is not complete, so a replay of it may fail somewhere "
                      "unrelated to what is missing. Pass allow_gaps to run it anyway; "
                      "each gap is then reported where the replay passed it",
            "incomplete_because": path.get("incomplete_because") or [],
            "gaps": path.get("gaps") or []})
    return steps


def gaps_before(path: dict, step: dict, passed: set[int]) -> list[dict]:
    """The gaps that came before `step` and have not been reported yet,
    by their time: a gap at or before the step's own time came first."""
    at = str(step.get("at") or "")
    out = []
    for i, g in enumerate(path.get("gaps") or []):
        if i in passed or not isinstance(g, dict):
            continue
        when = str(g.get("at") or g.get("from") or "")
        if when and at and when <= at:
            passed.add(i)
            out.append(g)
    return out


def gaps_after(path: dict, passed: set[int]) -> list[dict]:
    """The gaps no step came after: reported at the end."""
    return [g for i, g in enumerate(path.get("gaps") or [])
            if i not in passed and isinstance(g, dict)]


@dataclass
class Kept:
    """One replay's answer, and the screenshot taken where it diverged."""

    result: dict[str, Any]
    principal: str | None
    screenshot: bytes | None = None
    media_type: str = "image/png"


@dataclass
class ReplayStore:
    """The newest replays, by id. Shared by every request, so locked."""

    kept: int = KEPT
    _items: OrderedDict[str, Kept] = field(default_factory=OrderedDict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def put(self, replay_id: str, kept: Kept) -> None:
        with self._lock:
            self._items[replay_id] = kept
            self._items.move_to_end(replay_id)
            while len(self._items) > self.kept:
                self._items.popitem(last=False)

    def get(self, replay_id: str) -> Kept | None:
        with self._lock:
            return self._items.get(replay_id)
