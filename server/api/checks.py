"""Reading a #813 check on a device: does its condition hold? (phase 3)

Shared by the replay, which reads each check where the path puts it, and by
`add_check`, which reads one before writing it into a recording -- a check
that does not show the bug on the screen it was written for is a test that
can only ever say `fixed`.

Each kind reads through the handler an agent's call would reach
(`wait_for_element`, `identify_screen`, `wait_for_flow`), or the controller
where there is none, so a check sees what an agent would. A reading is
`held`: True, False, or None when it could not tell -- never False on the
strength of a read that failed, which would turn "could not look" into
`fixed`.
"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime
from typing import Any

from fastapi import HTTPException, Request

from server.device.controller import DeviceError
from server.models import IdentifyRequest, WaitForElementRequest, WaitForFlowRequest
from server.recording import checks as checks_mod

#: How often a screen or app check reads again while it waits.
POLL_S = 0.5


async def preflight(request: Request, steps: list[dict]) -> list[dict]:
    """What the server lacks to read these checks at all, before anything
    runs: a screen check with no knowledge base, a flow check with the proxy
    stopped. Each would read `unknown` after the steps before it had run."""
    from server.api.trace import _proxy_is_running

    out = []
    registry = getattr(request.app.state, "landmark_registry", None)
    for s in steps:
        if s.get("kind") != "check":
            continue
        if s.get("check") == "screen" and (registry is None or not registry.all_screens(
                s.get("app"))):
            out.append({**_at(s), "check": "screen",
                        "problem": "no knowledge base is loaded"
                                   + (f" for {s['app']}" if s.get("app") else "")
                                   + ": load_landmarks first"})
        elif s.get("check") == "flow" and not _proxy_is_running(request):
            out.append({**_at(s), "check": "flow",
                        "problem": "the proxy is not running, so no request can be seen"})
    return out


def _at(step: dict) -> dict:
    """The step a problem is about: none for a check not yet in a path."""
    return {"step": step["n"]} if step.get("n") is not None else {}


async def read(request: Request, controller: Any, udid: str, step: dict,
               timeout: float, since: datetime) -> dict:
    """One check's reading: `held`, and what was seen. `since` is where a
    flow check starts looking: the replay's start, or the recording's."""
    check = step["check"]
    try:
        if check == "element":
            return await _element(request, udid, step, timeout)
        if check == "screen":
            return await _screen(request, udid, step, timeout)
        if check == "app":
            return await _app(controller, udid, step, timeout)
        return await _flow(request, controller, udid, step, timeout, since)
    except asyncio.CancelledError:
        raise
    except HTTPException as e:
        return {"held": None, "why": f"the read answered {e.status_code}",
                "answer": e.detail if isinstance(e.detail, str | dict) else None}
    except DeviceError as e:
        return {"held": None, "why": f"the device could not be read: {e}"}
    except Exception as e:  # noqa: BLE001 -- "could not tell" is the answer
        return {"held": None, "why": f"the check could not be read: {e}"}


async def _element(request: Request, udid: str, step: dict, timeout: float) -> dict:
    from server.api import device_ui

    sel = {("type" if k == "element_type" else k): v for k, v in step["select"].items()}
    out = await device_ui.wait_for_element(request, WaitForElementRequest.model_validate({
        **sel, "condition": step["condition"], "value": step.get("value"),
        "timeout": timeout, "udid": udid}))
    seen = out.get("element") if out.get("matched") else out.get("last_state")
    return {"held": bool(out.get("matched")), "seen": _element_brief(seen)}


def _element_brief(e: Any) -> Any:
    if not isinstance(e, dict):
        return e
    # Never `value`: a text field's value is what was typed into it, which a
    # path keeps only by name.
    keep = ("type", "label", "identifier", "enabled")
    return {k: e[k] for k in keep if k in e} or None


async def _screen(request: Request, udid: str, step: dict, timeout: float) -> dict:
    """Reads until the screen is (or is not) the one named, or time runs
    out. A read that names it among several (`ambiguous`) is no answer."""
    from server.api import landmarks

    want = step["condition"] == "is"
    name = step["screen_name"]
    deadline = time.monotonic() + timeout
    while True:
        out = await landmarks.identify_screen(request, IdentifyRequest(
            app=step.get("app"), udid=udid))
        matched, confidence = out.get("matched"), out.get("confidence")
        if out.get("error"):
            is_it = None
        elif confidence == "exact":
            is_it = matched == name
        elif confidence == "ambiguous":
            is_it = None if name in [matched, *(out.get("ambiguous_with") or [])] else False
        else:
            is_it = False
        seen = {"screen": matched, "confidence": confidence}
        if is_it is not None and is_it == want:
            return {"held": True, "seen": seen}
        if time.monotonic() >= deadline:
            return {"held": None if is_it is None else False, "seen": seen,
                    **({"why": out.get("error") or "the screen read as more than one"}
                       if is_it is None else {})}
        await asyncio.sleep(POLL_S)


async def _app(controller: Any, udid: str, step: dict, timeout: float) -> dict:
    want = step["condition"] == "running"
    deadline = time.monotonic() + timeout
    while True:
        running = await controller.app_running(udid, step["bundle_id"])
        if running == want:
            return {"held": True, "seen": {"running": running}}
        if time.monotonic() >= deadline:
            return {"held": False, "seen": {"running": running}}
        await asyncio.sleep(POLL_S)


async def _flow(request: Request, controller: Any, udid: str, step: dict,
                timeout: float, since: datetime) -> dict:
    """`seen` waits for the flow; `not_seen` watches for the whole timeout.
    A flow store that shed flows in the window cannot say a request never
    came, so that is no answer."""
    from server.api import proxy

    device: dict[str, str] = {}
    note = None
    if controller._is_android(udid):
        device["device_serial"] = udid
    elif not controller._is_physical(udid):
        device["simulator_udid"] = udid
    else:
        note = "a phone's flows are not told apart: a match may be another device's"
    out = await proxy.wait_for_flow(request, WaitForFlowRequest(
        **step["flow"], **device, since=since, timeout=max(timeout, 0.1)))
    out = out.model_dump() if hasattr(out, "model_dump") else dict(out)
    flow = out.get("flow") or None
    if out.get("matched"):
        seen: bool | None = True
    elif out.get("truncated"):
        seen = None
    else:
        seen = False
    held = seen if step["condition"] == "seen" or seen is None else not seen
    result: dict[str, Any] = {"held": held, "seen": {"matched": bool(out.get("matched"))}}
    if flow:
        req = flow.get("request") or {}
        resp = flow.get("response") or {}
        result["seen"].update({"flow_id": flow.get("id"), "method": req.get("method"),
                               "url": req.get("url"), "status": resp.get("status_code")})
    if seen is None:
        result["why"] = "flows in the window were evicted, so its absence cannot be told"
    if note:
        result["note"] = note
    return result


def row(step: dict, reading: dict) -> dict:
    """A check's line in the replay's answer."""
    return {"n": step.get("n"), "check": step["check"], "condition": step["condition"],
            "means": checks_mod.means(step), "held": reading.get("held"),
            "says": checks_mod.says(step, reading.get("held")),
            **{k: reading[k] for k in ("seen", "why", "note", "answer") if k in reading}}
