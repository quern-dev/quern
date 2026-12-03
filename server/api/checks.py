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

#: The most one device read inside a check may take. A read that does not
#: answer is "could not tell", never a wait that does not end.
READ_S = 20.0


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
        why = None
        if out.get("error"):
            is_it, why = None, str(out["error"])
        elif confidence == "exact":
            is_it = matched == name
        elif confidence == "ambiguous":
            is_it = None if name in [matched, *(out.get("ambiguous_with") or [])] else False
            why = "the screen read as more than one"
        elif _by_web_url(request, step):
            # Identified by its page's URL, which a read without the Web
            # Inspector cannot match: "no screen" is no answer for it.
            is_it = None
            why = (f"{name} is known by its page's URL, and no screen matched: the "
                   "page may not have been readable")
        else:
            is_it = False
        seen = {"screen": matched, "confidence": confidence}
        if is_it is not None and is_it == want:
            return {"held": True, "seen": seen}
        if time.monotonic() >= deadline:
            return {"held": None if is_it is None else False, "seen": seen,
                    **({"why": why} if is_it is None else {})}
        await asyncio.sleep(POLL_S)


def _by_web_url(request: Request, step: dict) -> bool:
    """Whether the named screen is known by a `web_url_contains` landmark."""
    registry = getattr(request.app.state, "landmark_registry", None)
    if registry is None:
        return False
    return any(sc.screen == step["screen_name"]
               and any(lm.web_url_contains is not None for lm in sc.landmarks)
               for sc in registry.all_screens(step.get("app")))


async def _app(controller: Any, udid: str, step: dict, timeout: float) -> dict:
    want = step["condition"] == "running"
    deadline = time.monotonic() + timeout
    while True:
        try:
            running = await asyncio.wait_for(
                controller.app_running(udid, step["bundle_id"]), READ_S)
        except TimeoutError:
            return {"held": None, "why": f"the device did not say within {READ_S:g}s "
                                         "whether the app is running"}
        if running == want:
            return {"held": True, "seen": {"running": running}}
        if time.monotonic() >= deadline:
            return {"held": False, "seen": {"running": running}}
        await asyncio.sleep(POLL_S)


async def _flow(request: Request, controller: Any, udid: str, step: dict,
                timeout: float, since: datetime) -> dict:
    """`seen` waits for the flow; `not_seen` watches for the whole timeout.

    Absence is an answer only when the proxy could have seen the request: not
    when the store shed flows in the window, not when this simulator's HTTPS
    is passed through or failing (`simulator_tls_note`), and not when a
    matching flow arrived that no device was put to -- it may be this one's.
    And on a phone, whose flows are not told apart here, a match is no
    answer either: it may be another device's.
    """
    from server.api import proxy
    from server.api.trace import _proxy_is_running

    device: dict[str, str] = {}
    phone = False
    if controller._is_android(udid):
        device["device_serial"] = udid
    elif not controller._is_physical(udid):
        device["simulator_udid"] = udid
    else:
        phone = True
    out = _plain(await proxy.wait_for_flow(request, WaitForFlowRequest(
        **step["flow"], **device, since=since, timeout=max(timeout, 0.1))))
    flow = out.get("flow") or None
    why = None
    if out.get("matched"):
        seen: bool | None = True
        if phone:
            seen, why = None, ("a phone's flows are not told apart here: the match may "
                               "be another device's")
    elif out.get("truncated"):
        seen, why = None, "flows in the window were evicted, so its absence cannot be told"
    elif not _proxy_is_running(request):
        # The store outlives the proxy, so a wait after a stop finds nothing
        # and says so. Read after the wait: a stop and restart inside the
        # window is not seen, and is the one case this misses (CodeRabbit, #849).
        seen, why = None, "the proxy stopped, so a request in the window may not have been seen"
    elif out.get("simulator_tls_note"):
        seen, why = None, ("this simulator's HTTPS is not seen: "
                           + str(out["simulator_tls_note"]))
    elif device and await _unattributed(request, step, since):
        seen, why = None, ("a matching request came from no device quern could name, "
                           "so it may have been this one's")
    else:
        seen = False
    held = seen if step["condition"] == "seen" or seen is None else not seen
    result: dict[str, Any] = {"held": held, "seen": {"matched": bool(out.get("matched"))}}
    if flow:
        req = flow.get("request") or {}
        resp = flow.get("response") or {}
        result["seen"].update({"flow_id": flow.get("id"), "method": req.get("method"),
                               "url": req.get("url"), "status": resp.get("status_code")})
    if why:
        result["why"] = why
    return result


def _plain(out: Any) -> dict:
    return out.model_dump() if hasattr(out, "model_dump") else dict(out)


async def _unattributed(request: Request, step: dict, since: datetime) -> bool:
    """Whether any matching flow in the window carries no device: the addon
    could not find which process sent it. Every match, not the first: one
    of another device's would hide the rest (CodeRabbit, #849)."""
    from server import visibility
    from server.models import FlowQueryParams

    store = getattr(request.app.state, "flow_store", None)
    if store is None:
        return False
    flows, _ = await store.query(
        FlowQueryParams(**step["flow"], since=since, limit=1000),
        visibility.flow_filter(visibility.data_view()))
    return any(not f.simulator_udid and not f.device_id for f in flows)


def row(step: dict, reading: dict) -> dict:
    """A check's line in the replay's answer."""
    return {"n": step.get("n"), "check": step["check"], "condition": step["condition"],
            "means": checks_mod.means(step), "held": reading.get("held"),
            "says": checks_mod.says(step, reading.get("held")),
            **{k: reading[k] for k in ("seen", "why", "note", "answer") if k in reading}}
