"""Replaying a #813 path on a device, with no agent (phase 2).

Each step runs through the same handler an agent's call would reach --
`tap_element`, `type_text`, `launch_app` and the rest -- so a replay gets every
check those make (the settle wait, the obstruction hit-test, the push tree and
HID on a phone with no WDA) and writes the same action entries. A recording
running during a replay records its steps like any others.

A `check` step looks instead of acting (phase 3, `server/recording/checks.py`):
each reads whether its condition holds, and the replay's `verdict` says `bug`,
`fixed` or `inconclusive` from them. A checkpoint (`means: reached`) that does
not hold stops the replay as diverged.

The replay stops at the first step that does not do what the recording saw,
and says why with what was in front at that moment: the screen (and which
screen, with a knowledge base loaded), the app in front, what is now where the
recorded element was, and a screenshot. A coordinate step recorded on a
different screen size stops it too, rather than being scaled: a tap moved to
"the same place" on another layout is a different tap.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response
from pydantic import ValidationError

from server import visibility
from server.api import checks as checks_api
from server.api.actions import CLIENT_DISCONNECTED, action
from server.api.device import _capture_screen_context, _get_controller, _handle_device_error
from server.device.controller import DeviceError
from server.models import (
    ClearTextRequest,
    LaunchAppRequest,
    OpenUrlRequest,
    PathReplayRequest,
    PathReplayResult,
    PressButtonRequest,
    ScrollToElementRequest,
    SwipeRequest,
    TapElementRequest,
    TapRequest,
    TerminateAppRequest,
    TypeTextRequest,
    WaitForElementRequest,
)
from server.recording import checks as checks_mod
from server.recording import path as path_mod
from server.recording import recorder as recording_mod
from server.recording import replay as replay_mod

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/replays", tags=["replays"])

#: Each part of a divergence report is read within this, so one slow read
#: cannot hold the answer: the step has already failed, and the report is
#: extra.
READ_S = 20.0

#: Statuses a step's own answer can carry that mean it did not do what the
#: recording saw, though the call itself returned.
_NOT_DONE = frozenset({"ambiguous", "not_found", "obstructed"})


class _Diverged(Exception):  # noqa: N818 -- a result, not an error
    def __init__(self, reason: str, **extra: Any) -> None:
        super().__init__(reason)
        self.reason = reason
        self.extra = extra


def _store(request: Request) -> replay_mod.ReplayStore:
    state = request.app.state
    store = getattr(state, "replays", None)
    if store is None:
        store = state.replays = replay_mod.ReplayStore()
    return store


# -- the input -------------------------------------------------------------------


def _read_params_file(name: str) -> dict[str, str]:
    p = Path(name)
    if not p.is_absolute():
        raise HTTPException(status_code=400, detail="params_file must be an absolute path")
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise HTTPException(status_code=400,
                            detail=f"params_file could not be read: {e}") from None
    if not isinstance(data, dict):
        raise HTTPException(status_code=400, detail="params_file does not hold an object")
    return replay_mod.values_of(data)


async def _load(request: Request, body: PathReplayRequest) -> tuple[dict, dict[str, str]]:
    """The path and the values it names, from a recording or from the caller."""
    if body.recording_id is not None:
        from server.api.recordings import _own_recording

        rec = _own_recording(request, body.recording_id)
        manager = getattr(request.app.state, "recordings", None)
        live = bool(manager and manager.is_live(rec.dir))
        try:
            path = await asyncio.to_thread(path_mod.export, rec.dir, live=live)
            values = replay_mod.values_of(recording_mod.read_params(rec.dir))
        except FileNotFoundError:
            raise HTTPException(status_code=404,
                                detail=f"recording {rec.id} has no events file") from None
        except replay_mod.ReplayRefused:
            raise
        except (OSError, ValueError) as e:
            raise HTTPException(status_code=500,
                                detail=f"recording {rec.id} could not be read: {e}") from e
    else:
        path = body.path or {}
        values = (await asyncio.to_thread(_read_params_file, body.params_file)
                  if body.params_file else {})
    if body.params:
        values.update(body.params)
    return path, values


# -- running a step --------------------------------------------------------------


async def _screen_size(controller: Any, udid: str) -> dict[str, float] | None:
    """The screen's size now, from a fresh read of its Application frame --
    the frame a step's `screen` was kept from. Never the size quern last kept:
    a device rotated since its last read would still match the old one."""
    elements, _ = await controller.get_ui_elements(
        udid, use_cache=False, filter_type="Application", probe_containers=False)
    for e in elements:
        f = e.frame or {}
        if isinstance(f.get("width"), int | float) and isinstance(f.get("height"), int | float):
            return {"width": f["width"], "height": f["height"]}
    return None


async def _screen_matches(controller: Any, udid: str, step: dict) -> bool | None:
    """Whether this screen is the size the coordinates were measured on.
    None when the step recorded no size, so there is nothing to check."""
    recorded = step.get("screen")
    if not isinstance(recorded, dict):
        return None
    try:
        now = await _screen_size(controller, udid)
    except Exception as e:  # noqa: BLE001 -- said as the divergence
        raise _Diverged(f"the screen size could not be read to check the step's "
                        f"coordinates: {e}") from None
    if now is None:
        raise _Diverged("the screen size could not be read to check the step's coordinates")
    if (abs(now["width"] - recorded.get("width", -1)) > 0.5
            or abs(now["height"] - recorded.get("height", -1)) > 0.5):
        raise _Diverged(
            f"the step was recorded on a {recorded.get('width')}x{recorded.get('height')} "
            f"screen and this one is {now['width']}x{now['height']}: coordinates are not "
            "moved to another screen", recorded_screen=recorded, screen=now)
    return True


async def _wait_for(request: Request, udid: str, select: dict, wait_s: float) -> None:
    """Wait for the element to be there before acting on it: a replay runs
    faster than the agent did, and a step sent while the screen it needs is
    still arriving would fail for no reason the app has. Not finding it is
    not a divergence here; the step itself decides that."""
    from server.api import device_ui

    if wait_s <= 0:
        return
    sel = {("type" if k == "element_type" else k): v
           for k, v in select.items() if k != "value"}
    if not sel:
        return
    try:
        await device_ui.wait_for_element(request, WaitForElementRequest.model_validate(
            {**sel, "condition": "exists", "timeout": wait_s, "udid": udid}))
    except HTTPException:
        pass


async def _drive(request: Request, controller: Any, udid: str, step: dict,
                 values: dict[str, str], wait_s: float) -> tuple[dict, dict]:
    """Run one step. Returns its answer and anything said about it."""
    from server.api import device as device_api
    from server.api import device_ui

    kind = step["kind"]
    said: dict[str, Any] = {}
    if kind == "tap":
        said["screen_checked"] = await _screen_matches(controller, udid, step)
        out = await device_ui.tap(request, TapRequest(
            x=step["x"], y=step["y"], duration=step.get("duration"), udid=udid))
    elif kind == "swipe":
        said["screen_checked"] = await _screen_matches(controller, udid, step)
        fields = {k: step[k] for k in ("start_x", "start_y", "end_x", "end_y", "duration",
                                       "edge", "press", "hold") if step.get(k) is not None}
        out = await device_ui.swipe(request, SwipeRequest(**fields, udid=udid))
    elif kind == "tap_element":
        select = dict(step.get("select") or {})
        await _wait_for(request, udid, select, wait_s)
        out = await device_ui.tap_element(request, TapElementRequest(
            **select, duration=step.get("duration"), udid=udid))
    elif kind == "scroll_to_element":
        select = {k: v for k, v in (step.get("select") or {}).items()
                  if k in ("label", "identifier")}
        out = await device_ui.scroll_to_element(request, ScrollToElementRequest(
            **select, max_swipes=step.get("max_swipes"), udid=udid))
    elif kind == "type_text":
        field = dict(step.get("field") or {})
        await _wait_for(request, udid, field, wait_s)
        out = await device_ui.type_text(request, TypeTextRequest(
            text=values[step["text"]], udid=udid, **field))
        if out.get("verified") is False:
            said["warning"] = "the text was typed and could not be read back"
    elif kind == "clear_text":
        field = dict(step.get("field") or {})
        await _wait_for(request, udid, field, wait_s)
        out = await device_ui.clear_text(request, ClearTextRequest(**field, udid=udid))
    elif kind == "press_button":
        out = await device_ui.press_button(request, PressButtonRequest(
            button=step["button"], udid=udid))
    elif kind == "launch_app":
        env = json.loads(values[step["env"]]) if step.get("env") else None
        out = await device_api.launch_app(request, LaunchAppRequest(
            bundle_id=step["bundle_id"], env=env, udid=udid))
    elif kind == "terminate_app":
        out = await device_api.terminate_app(request, TerminateAppRequest(
            bundle_id=step["bundle_id"], udid=udid))
    elif kind == "open_url":
        url = values[step["url"]] if "url_shown" in step else step["url"]
        out = await device_api.open_url(request, OpenUrlRequest(
            url=url, bundle_id=step.get("bundle_id"), direct=bool(step.get("direct")),
            udid=udid))
    else:  # refused by check() before anything ran
        raise _Diverged(f"a replay cannot run a {kind!r} step")
    if not isinstance(out, dict):
        out = {}
    if out.get("status") in _NOT_DONE:
        raise _Diverged(f"the step answered {out['status']}", answer=_brief(out))
    if out.get("warning") and "warning" not in said:
        said["warning"] = out["warning"]
    return out, said


def _brief(answer: Any) -> Any:
    """An answer cut to what says why, for the divergence report."""
    if not isinstance(answer, dict):
        return answer
    keep = ("status", "message", "detail", "reason", "covered_by", "matches",
            "excluded_occluded", "unreachable", "previous_tap",
            "screen_unchanged_since_tap", "error", "hint")
    return {k: answer[k] for k in keep if k in answer} or answer


# -- what was in front when it diverged ----------------------------------------


async def _bounded(coro: Any) -> Any:
    try:
        return await asyncio.wait_for(coro, READ_S)
    except TimeoutError:
        return {"error": f"could not be read within {READ_S:g}s"}
    except Exception as e:  # noqa: BLE001 -- the report is extra; say what failed
        return {"error": f"could not be read: {e}"}


async def _app_state(controller: Any, udid: str, bundle_id: str | None) -> dict:
    android = controller._is_android(udid)
    kind = "android" if android else "device" if controller._is_physical(udid) else "simulator"
    out: dict[str, Any] = {"expected": bundle_id}
    name = bundle_id
    if kind == "simulator" and bundle_id:
        name = await controller.simctl.app_display_name(udid, bundle_id) or None
    front, activity = await controller._foreground_app(udid, kind, name)
    out["front"] = front
    if activity:
        out["activity"] = activity
    if bundle_id:
        # None when either side is unknown: "could not tell" is not "no".
        out["in_front"] = (front == name) if (front is not None and name) else None
        if kind == "simulator":
            out["running"] = await controller.simctl.running_pid(udid, bundle_id) is not None
    return out


async def _at_point(controller: Any, udid: str, x: float, y: float) -> dict:
    elements, _ = await controller.get_ui_elements(udid, use_cache=False)
    hits = []
    for e in elements:
        f = e.frame or {}
        try:
            inside = (f["x"] <= x <= f["x"] + f["width"]
                      and f["y"] <= y <= f["y"] + f["height"])
        except (KeyError, TypeError):
            continue
        if inside:
            hits.append((f["width"] * f["height"], e))
    hits.sort(key=lambda t: t[0])
    return {"x": x, "y": y, "elements": [
        {k: v for k, v in (("type", e.type), ("label", e.label),
                           ("identifier", e.identifier)) if v}
        for _, e in hits[:5]]}


def _point_of(step: dict) -> tuple[float, float] | None:
    """Where the step's element was, or its coordinates: None when it has none
    that are numbers, so a report about a malformed step still completes."""
    def pair(d: Any, x: str, y: str) -> tuple[float, float] | None:
        if isinstance(d, dict) and isinstance(d.get(x), int | float) \
                and isinstance(d.get(y), int | float):
            return d[x], d[y]
        return None

    return (pair(step.get("matched"), "x", "y")
            or (pair(step, "x", "y") if step.get("kind") == "tap" else None)
            or (pair(step, "start_x", "start_y") if step.get("kind") == "swipe" else None))


async def _divergence(request: Request, controller: Any, udid: str, step: dict,
                      reason: str, extra: dict, bundle_id: str | None,
                      ) -> tuple[dict, bytes | None, str]:
    report: dict[str, Any] = {"n": step.get("n"), "kind": step.get("kind"),
                              "reason": reason, **extra, "step": step}
    shot, media = None, "image/png"
    try:
        shot, media = await asyncio.wait_for(
            controller.screenshot(udid=udid, format="png", scale=0.5), READ_S)
    except Exception as e:  # noqa: BLE001 -- said, not raised
        report["screenshot_error"] = str(e) or type(e).__name__
    report["screen"] = await _capture_screen_context(
        controller, udid, getattr(request.app.state, "landmark_registry", None))
    report["app"] = await _bounded(_app_state(controller, udid, bundle_id))
    point = _point_of(step)
    if point is not None:
        report["at_point"] = await _bounded(_at_point(controller, udid, *point))
    return report, shot, media


# -- the replay -------------------------------------------------------------------


async def _run(request: Request, controller: Any, udid: str, path: dict,
               steps: list[dict], values: dict[str, str], body: PathReplayRequest,
               replay_id: str) -> tuple[dict, bytes | None, str]:
    results: list[dict] = []
    checks: list[dict] = []
    gaps_passed: list[dict] = []
    passed: set[int] = set()
    bundle_id: str | None = None
    # Where a flow check starts looking: a request the recording saw is one
    # this replay must make again, not one left in the store from before.
    began = datetime.now(UTC)
    for step in steps:
        if body.allow_gaps:
            gaps_passed += [{**g, "before_step": step.get("n")}
                            for g in replay_mod.gaps_before(path, step, passed)]
        started = time.monotonic()
        row: dict[str, Any] = {"n": step.get("n"), "kind": step["kind"]}
        try:
            if step["kind"] == "check":
                reading = await checks_api.read(
                    request, controller, udid, step,
                    float(step.get("timeout", checks_mod.DEFAULT_TIMEOUT)), began)
                looked = checks_api.row(step, reading)
                if gaps_passed:
                    # What the gaps did was not done, so the bug may be
                    # missing for that reason alone: not evidence of a fix.
                    looked["after_gaps"] = len(gaps_passed)
                checks.append(looked)
                if looked["means"] == "reached" and looked["says"] != "reached":
                    raise _Diverged(
                        "the checkpoint could not be read" if looked["says"] == "unknown"
                        else "the checkpoint did not hold: the replay is not where "
                             "the recording was", check=looked)
                row.update({"status": looked["says"],
                            "duration_ms": int((time.monotonic() - started) * 1000)})
                results.append(row)
                continue
            out, said = await _drive(request, controller, udid, step, values, body.wait_s)
        except _Diverged as d:
            reason, extra = d.reason, d.extra
        except HTTPException as e:
            if e.status_code == CLIENT_DISCONNECTED:
                # The step's own disconnect guard saw the caller leave first.
                # Not a divergence: nobody is waiting for the rest, and the
                # replay must end as cancelled, as it does when the outer
                # guard notices first (#848).
                raise
            reason = f"the step answered {e.status_code}"
            extra = {"status_code": e.status_code, "answer": _brief(e.detail)}
        except asyncio.CancelledError:
            raise
        except ValidationError as e:
            # Not logged, and not put in the answer as text: pydantic's message
            # carries the input it refused, which for a launch is the
            # environment a recording kept by name (CodeRabbit, #845).
            reason = "the step's fields were refused"
            extra = {"errors": [
                {"loc": list(err.get("loc", ())), "msg": err.get("msg"), "type": err.get("type")}
                for err in e.errors(include_input=False, include_url=False,
                                    include_context=False)]}
        except Exception as e:  # noqa: BLE001 -- the steps so far are the answer
            logger.exception("replay %s: step %s failed", replay_id, step.get("n"))
            reason, extra = f"the step failed: {e}", {}
        else:
            row.update({"status": out.get("status") or "ok", **{
                k: v for k, v in said.items() if v is not None}})
            row["duration_ms"] = int((time.monotonic() - started) * 1000)
            results.append(row)
            if step["kind"] in ("launch_app", "open_url") and step.get("bundle_id"):
                bundle_id = step["bundle_id"]
            elif step["kind"] == "terminate_app" and step.get("bundle_id") == bundle_id:
                bundle_id = None
            continue
        row.update({"status": "diverged",
                    "duration_ms": int((time.monotonic() - started) * 1000)})
        results.append(row)
        report, shot, media = await _divergence(request, controller, udid, step,
                                                reason, extra, bundle_id)
        return _result(replay_id, udid, steps, results, checks, gaps_passed, report,
                       shot is not None), shot, media
    if body.allow_gaps:
        gaps_passed += [{**g, "before_step": None}
                        for g in replay_mod.gaps_after(path, passed)]
    return _result(replay_id, udid, steps, results, checks, gaps_passed, None,
                   False), None, "image/png"


def _result(replay_id: str, udid: str, steps: list[dict], results: list[dict],
            checks: list[dict], gaps_passed: list[dict], divergence: dict | None,
            shot: bool) -> dict:
    return {
        "replay_id": replay_id, "udid": udid,
        "outcome": "diverged" if divergence else "passed",
        "verdict": checks_mod.verdict(steps, checks),
        "checks": checks,
        "steps_total": len(steps),
        "steps_run": sum(1 for r in results if r["status"] != "diverged"),
        "results": results, "gaps_passed": gaps_passed, "divergence": divergence,
        "screenshot_url": f"/api/v1/replays/{replay_id}/screenshot" if shot else None,
    }


@router.post("", response_model=PathReplayResult)
async def replay_path(request: Request, body: PathReplayRequest) -> dict:
    """Run a recording's path, or one passed in, on a device (#813)."""
    from server.api.device_ui import _run_until_client_leaves

    controller = _get_controller(request)
    with action("replay_path") as act:
        try:
            path, values = await _load(request, body)
            steps = replay_mod.check(path, values, allow_gaps=body.allow_gaps)
            unreadable = await checks_api.preflight(request, steps)
            if unreadable:
                raise replay_mod.ReplayRefused({
                    "reason": "the path has checks this server cannot read now, so the "
                              "replay could only say inconclusive",
                    "checks": unreadable})
        except replay_mod.ReplayRefused as e:
            raise HTTPException(status_code=400, detail=e.detail) from None
        try:
            udid = await controller.resolve_udid(body.udid)
        except DeviceError as e:
            raise _handle_device_error(e) from None
        act.udid = udid
        replay_id = replay_mod.new_id()
        result, shot, media = await _run_until_client_leaves(
            request, _run(request, controller, udid, path, steps, values, body, replay_id),
            what="replay_path")
        act.detail = (f"{replay_id}: {result['steps_run']} of {len(steps)} steps"
                      + (f", diverged at step {result['divergence']['n']}"
                         if result["divergence"] else "")
                      + (f", verdict {result['verdict']}" if result["verdict"] else ""))
        _store(request).put(replay_id, replay_mod.Kept(
            result=result, principal=visibility.current_caller().principal,
            screenshot=shot, media_type=media))
        return result


@router.get("/{replay_id}/screenshot")
async def replay_screenshot(request: Request, replay_id: str) -> Response:
    """The screen where a replay diverged, while the replay is still kept."""
    caller = visibility.current_caller()
    kept = _store(request).get(replay_id)
    if kept is None or not (caller.is_owner or kept.principal == caller.principal):
        raise HTTPException(status_code=404, detail=f"no replay {replay_id!r} is kept")
    if kept.screenshot is None:
        raise HTTPException(status_code=404,
                            detail=f"replay {replay_id} took no screenshot")
    return Response(content=kept.screenshot, media_type=kept.media_type)
