"""API routes for device UI automation (idb-dependent)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Coroutine
from typing import Any, TypeVar

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse

from server.api.actions import CLIENT_DISCONNECTED, logged_action
from server.api.actions import action as _action
from server.api.device import (
    _capture_action_screenshot,
    _capture_screen_context,
    _get_controller,
    _handle_device_error,
)
from server.device import frames
from server.device.controller import DeviceController
from server.device.ios.wda_client import ask_for_wda
from server.device.ui_text import UI_TREE_FORMATS, render_ui_text
from server.knowledge import navigation
from server.knowledge.landmarks import LandmarkRegistry, needs_page_urls, pushed_container_note
from server.knowledge.session_landmarks import SessionLandmarks
from server.logging_ext import current_action
from server.models import (
    ClearTextRequest,
    DeviceError,
    EvaluateWebJsRequest,
    GestureRequest,
    HingeRequest,
    OrientationRequest,
    PressButtonRequest,
    RestoreInputRequest,
    ScrollToElementRequest,
    StandbyRequest,
    SwipeRequest,
    TapElementRequest,
    TapRequest,
    TypeTextRequest,
    WaitForElementRequest,
    WaitSettledRequest,
    WebConsoleRequest,
    WebContentRequest,
)
from server.recording import steps

logger = logging.getLogger(__name__)

def _with_input_warning(
    controller: DeviceController, udid: str | None, payload: dict,
) -> dict:
    """Attach the Device Hub advisory to a write that may have gone nowhere.

    Suppressed input is accepted and discarded, so every one of these handlers
    returns `{"status": "ok"}` for a tap the device never saw. The controller
    already knows -- it just logs it server-side, where the caller is not
    looking. Carrying it on the response puts the explanation on the call that
    is failing.

    Never overwrites an existing `warning`, and adds to it rather than
    stepping aside: a tap that also warns its target was moving (#529) went
    nowhere first because the input services were taken, so the advisory is
    the likelier explanation and must still be read. Not added twice.
    """
    if not udid:
        return payload
    from server.device.ios.phone_readiness import take_note

    if (note := take_note()) and "developer_image" not in payload:
        payload["developer_image"] = note        # the image this call mounted (#664)
    warning = controller.input_warning(udid)
    if isinstance(warning, str) and warning and warning not in (payload.get("warning") or ""):
        # Added to a warning already there -- a target still moving (#529) --
        # not skipped for it: the advisory is the likelier cause (review).
        payload["warning"] = " ".join(w for w in (payload.get("warning"), warning) if w)
    return payload



class NavigationReadCrashed(DeviceError):
    """The navigation check's own read of the screen crashed the app (#669).

    The read then falls back to WDA and reads the screen the crash left --
    SpringBoard, where a tap by label taps an icon -- so the check does not
    carry on as if it had read the screen it was for.
    """

    def __init__(self, apps: set[str], *, after_tap: bool) -> None:
        names = ", ".join(sorted(apps))
        if after_tap:
            message = (
                f"Reading the screen after the tap, for the navigation check, crashed "
                f"{names} (#669): where the tap went could not be checked. This device's "
                "screens will be read through WDA until the server restarts; read the "
                "screen again before acting.")
        else:
            message = (
                f"Reading the screen for the navigation check crashed {names} (#669). "
                "Nothing was tapped: the screen this tap was for is gone. This device's "
                "screens will be read through WDA until the server restarts; read the "
                "screen again before acting.")
        super().__init__(message, tool="coredevice")


async def _identify_now(
    controller: DeviceController, udid: str, registry, *, use_cache: bool,
    after_tap: bool = False,
) -> navigation.Identified:
    """Read the whole screen and identify it, for the navigation check (#491).

    The full tree, as `identify_screen` reads it -- but through WDA at the
    shallow action depth (12), not the full 25 `identify_screen` uses: the full
    walk of a long list took 34.5s on an iPhone 11, and this runs on every
    documented tap. A landmark deeper than 12 therefore leaves the screen
    unidentified here, which makes no claim rather than a wrong one. Raises on
    a failed read, which the check treats as "could not tell".

    On a phone the tree push serves, it reads the push, as `identify_screen`
    does, so the check starts no WDA (#664). A depth there would mean WDA's
    read, and after a crash (#669) the push does not serve, so the depth stays.
    """
    pushed = controller._device_tree_reader(udid) is not None
    crashed_before = frozenset(controller._push_crashed_apps.get(udid, ()))
    elements, resolved = await controller.get_ui_elements(
        udid, use_cache=use_cache,
        snapshot_depth=None if pushed else controller._read_depth(udid, None),
        whole_screen=pushed,
    )
    # The push read can crash the app (#669), and fell back to WDA's read of
    # what the crash left: not the screen this check is about (review).
    crashed = controller._push_crashed_apps.get(udid, set()) - crashed_before
    if crashed:
        raise NavigationReadCrashed(crashed, after_tap=after_tap)
    page_urls = (
        await controller.web_page_urls(resolved)
        if needs_page_urls(registry.all_screens()) else None
    )
    return registry.identify_exact(elements, page_urls)


async def _navigation_plan(
    request: Request, controller: DeviceController, udid: str, registry, body,
) -> navigation.Plan | None:
    """Whether this tap is a documented edge from the current screen.

    Pays for a read only when some loaded edge could be this tap; with no
    knowledge base, or none that matches, the tap is exactly as it was.
    """
    # A real registry only: anything else -- None, or a stand-in -- has no
    # edges to check, and treating it as one costs a read for nothing.
    if (not isinstance(registry, (LandmarkRegistry, SessionLandmarks)) or not body.verify_navigation
            or body.duration is not None):
        return None
    call = {
        "label": body.label, "identifier": body.identifier,
        "label_contains": body.label_contains, "label_prefix": body.label_prefix,
        "element_type": body.element_type,
    }
    try:
        if not registry.any_edge_could_match(call):
            return None
        # Under the disconnect guard, as the tap is: only a tap that pays for
        # this read gets there.
        before = await _run_until_client_leaves(
            request, _identify_now(controller, udid, registry, use_cache=True),
            what="tap_element navigation check",
        )
        return navigation.plan_for(before, registry.edges_from, call)
    except HTTPException:
        # The disconnect guard's 499: the caller has gone, and the tap must
        # not go ahead for nobody.
        raise
    except NavigationReadCrashed:
        # Not "could not tell": the screen the tap was for is gone, so the tap
        # is refused, as a lookup whose read crashed the app is.
        raise
    except Exception:  # noqa: BLE001 -- the check is an addition; the tap is not
        logger.debug("navigation plan failed", exc_info=True)
        return None


def _documented_taps(request: Request) -> dict | None:
    """Per-device documented taps awaiting the next miss, on the app state."""
    state = getattr(getattr(request, "app", None), "state", None)
    if state is None:
        return None
    store = getattr(state, "documented_taps", None)
    if not isinstance(store, dict):
        try:
            store = {}
            state.documented_taps = store
        except Exception:  # noqa: BLE001 -- a frozen or foreign state object
            return None
    return store


def _last_change(controller, udid: str) -> float | None:
    """When the device's screen last changed through quern, if known."""
    changes = getattr(controller, "_last_ui_change", None)
    return changes.get(udid) if isinstance(changes, dict) else None


def _remember_documented_tap(
    request: Request, controller, udid: str, registry, result: dict,
) -> None:
    """After a delivered tap: keep it if the knowledge base documents it as
    navigation, and forget whatever was kept before. Costs no device read."""
    store = _documented_taps(request)
    if store is None:
        return
    store.pop(udid, None)
    tapped = result.get("tapped")
    if (not isinstance(registry, (LandmarkRegistry, SessionLandmarks))
            or not isinstance(tapped, dict)):
        return
    try:
        edges = registry.edges_for_tapped(tapped)
    except Exception:  # noqa: BLE001 -- the knowledge base is an addition
        logger.debug("documented-tap lookup failed", exc_info=True)
        return
    if any(edge.condition is None for _app, _screen, edge in edges):
        store[udid] = navigation.DocumentedTap(
            tapped=tapped, edges=edges, at=time.monotonic(),
            stamp=_last_change(controller, udid),
        )


def _note_previous_tap(
    request: Request, controller, udid: str | None, registry, payload: dict,
) -> None:
    """On a miss: say if the documented tap before it seems not to have
    registered. Reads the identification the miss already made.

    A kept tap is consumed by the first miss that identified a screen,
    whether or not it explains it. A miss with no identification (a stale web
    element) leaves it for the next one. Never raises: a miss is reported as
    a miss whatever this does.
    """
    try:
        store = _documented_taps(request)
        if store is None or not udid:
            return
        context = payload.get("screen_context") or {}
        if not isinstance(context, dict) or "confidence" not in context:
            return
        tap = store.pop(udid, None)
        if tap is None:
            return
        shared = (
            isinstance(registry, (LandmarkRegistry, SessionLandmarks))
            and len(registry.apps_with_screen(context.get("identified_as"))) > 1
        )
        note = navigation.previous_tap_note(
            tap, context, time.monotonic(),
            stamp=_last_change(controller, udid), shared_name=shared,
        )
    except Exception:  # noqa: BLE001 -- an addition to a miss, never the miss
        logger.debug("previous-tap note failed", exc_info=True)
        return
    if note is not None:
        payload["previous_tap"] = note


def _tap_frames(request: Request) -> dict | None:
    """Per-device frames of the screen before the last tap (#502)."""
    state = getattr(getattr(request, "app", None), "state", None)
    if state is None:
        return None
    store = getattr(state, "tap_frames", None)
    if not isinstance(store, dict):
        try:
            store = {}
            state.tap_frames = store
        except Exception:  # noqa: BLE001 -- a frozen or foreign state object
            return None
    return store


def _frame_grace(registry, tapped: dict) -> float:
    """How long after this tap a miss must wait before blaming it: the
    longest `timeout:` of any documented edge it matches, else
    `frames.MIN_AGE` -- the grace `previous_tap` gives the same tap."""
    if not isinstance(registry, (LandmarkRegistry, SessionLandmarks)):
        return frames.MIN_AGE
    try:
        timeouts = [e.timeout for _a, _s, e in registry.edges_for_tapped(tapped) if e.timeout]
    except Exception:  # noqa: BLE001 -- the knowledge base is an addition
        return frames.MIN_AGE
    return max([frames.MIN_AGE, *timeouts])


async def _note_unchanged(
    request: Request, controller, udid: str | None, payload: dict,
    after_png: bytes | None = None,
    after_at: float | None = None,
) -> None:
    """On a miss: say if the screen has not changed since the last tap.

    Second to `previous_tap`, which is the stronger claim: when that is
    there, this says nothing and costs nothing. Otherwise one frame is taken
    and compared with the one from before the tap. The kept frame is used up
    by the first miss either way. Never raises.
    """
    try:
        store = _tap_frames(request)
        if store is None or not udid:
            return
        tap = store.pop(udid, None)
        if tap is None or "previous_tap" in payload:
            return
        if time.monotonic() - tap.at > frames.TTL:
            return
        stamp = _last_change(controller, udid)
        if stamp != tap.stamp:
            return
        ms = 0.0
        if after_png is not None and (after_at is None or after_at - tap.at < tap.grace):
            # The missing call's own frame predates its lookup. Taken inside
            # the tap's grace, it can show the screen the tap was still
            # leaving -- an app that finished navigating during the lookup
            # moves no stamp -- so it cannot stand for "after" (#510 review).
            after_png = None
        if after_png is None:
            # A tap that missed captured the screen before its lookup, and
            # nothing has moved it since (the stamp): that frame is the
            # "after", and a second capture would only repeat it.
            after_png, ms, _source = await frames.capture(controller, udid)
        note = frames.unchanged_note(tap, after_png, time.monotonic(), stamp=stamp)
    except Exception:  # noqa: BLE001 -- an addition to a miss, never the miss
        logger.debug("screen-unchanged note failed", exc_info=True)
        return
    if note is not None:
        note["capture_ms"] = {"before": round(tap.capture_ms), "after": round(ms)}
        payload["screen_unchanged_since_tap"] = note


router = APIRouter(prefix="/api/v1/device", tags=["device"])


@router.get("/ui")
async def get_ui_elements(
    request: Request,
    udid: str | None = Query(default=None),
    children_of: str | None = Query(
        default=None,
        description="Only return children of the element with this identifier or label",
    ),
    snapshot_depth: int | None = Query(
        default=None, ge=1, le=50,
        description=(
            "WDA accessibility tree depth (1-50, default 25). "
            "Only affects physical devices."
        ),
    ),
    strategy: str | None = Query(
        default=None,
        description=(
            "Use 'skeleton' to skip /source timeout on "
            "complex screens. Physical devices only."
        ),
    ),
    source_timeout: float | None = Query(
        default=None, ge=1, le=60,
        description="Override WDA /source timeout in seconds. Physical devices only.",
    ),
    mode: str | None = Query(
        default=None, pattern=r"^(flat)$",
        description="'flat' uses flat idb output with custom companion. Default uses nested.",
    ),
    include_raw: bool = Query(
        default=False,
        description=(
            "Include the raw source attributes (extra_attrs) from the underlying "
            "accessibility provider on each element. Useful for debugging the "
            "normalizer when you want to see what got collapsed (e.g., Android "
            "selected= or checkable= attributes that map into our value field). "
            "Stripped by default to keep payloads small. Android populates "
            "extra_attrs on every element; a simulator read through sim-bridge "
            "on the Application element alone, with the process the read came "
            "from (front_pid, front_is_springboard, and front_bundle_id when known)."
        ),
    ),
    output_format: str | None = Query(
        default=None, alias="format",
        description=(
            "'json' (the default) or 'text': one indented line per element "
            "with type, frame, the fields it has and the point tap_element taps, "
            "under a header with the interface orientation. Answered as text/plain."
        ),
    ),
    drop_structural: bool = Query(
        default=False,
        description=(
            "With format=text, leave out elements that carry no label, identifier "
            "or value and are neither interactive, a text input nor navigation "
            "chrome -- the anonymous containers. Their children move up a level."
        ),
    ),
    occlusion: bool = Query(
        default=False,
        description=(
            "Hit-test each interactive element's tap point and mark it "
            "`occluded` (with `occluded_by`) when something else would take the "
            "tap, as tap_element would refuse it. iOS simulators read through "
            "the accessibility tree only. Measured on Settings: about 0.25 s an element, "
            "3 s for its 13."
        ),
    ),
):
    """Get all UI accessibility elements from the current screen.

    Optionally scope to children of a specific element using the `children_of` parameter.
    `format=text` answers the same elements as compact text (#636).
    """
    # Checked before anything is read: a bad request costs no tree read, and
    # starts no WDA.
    if output_format is not None and output_format not in UI_TREE_FORMATS:
        raise HTTPException(
            status_code=400,
            detail=f"format must be one of {', '.join(UI_TREE_FORMATS)}, not {output_format!r}",
        )
    as_text = output_format == "text"
    if drop_structural and not as_text:
        raise HTTPException(
            status_code=400,
            detail="drop_structural applies to format=text only; the JSON tree is never pruned",
        )
    if include_raw and as_text:
        raise HTTPException(
            status_code=400,
            detail=("include_raw applies to the JSON tree; "
                    "format=text does not print raw attributes"),
        )
    # Asked for WDA by name: on a phone in no-WDA mode, only this starts it (#780).
    ask_for_wda(snapshot_depth is not None)
    controller = _get_controller(request)
    with _action("get_ui_tree", category="device.read") as act:
        act.detail = f"mode={mode}" + (f" children_of={children_of}" if children_of else "")
        try:
            asked_for_skeleton = False
            if strategy == "skeleton":
                resolved_udid = await controller.resolve_udid(udid)
                if controller._served_by_wda(resolved_udid):
                    asked_for_skeleton = True
                    controller._last_read_backend[resolved_udid] = controller.wda_client.TOOL_NAME
                    raw = await controller.wda_client.build_screen_skeleton(resolved_udid)
                    from server.device.ui_elements import parse_elements
                    elements = parse_elements(raw)
                else:
                    elements, resolved_udid = await controller.get_ui_elements(
                        udid=udid, snapshot_depth=snapshot_depth,
                        source_timeout=source_timeout, mode=mode, whole_screen=True,
                    )
            elif children_of:
                elements, resolved_udid = await controller.get_ui_elements_children_of(
                    children_of=children_of, udid=udid, snapshot_depth=snapshot_depth,
                )
            else:
                elements, resolved_udid = await controller.get_ui_elements(
                    udid=udid, snapshot_depth=snapshot_depth,
                    source_timeout=source_timeout, mode=mode, whole_screen=True,
                )

            act.udid = resolved_udid
            act.detail += f", {len(elements)} elements"
            # This read's own report and note, taken before anything reads
            # again: the occlusion check re-reads the screen, and that read
            # would replace them with its own (#817).
            fill_report = controller.fill_report()
            web_report = controller.web_report()
            note = controller.read_note()
            # Before the dump, so the elements carry what it set (#816), and on
            # copies: the read may be the cached list, and a later read served
            # from the cache must not carry marks from this one.
            occlusion_report = None
            if occlusion:
                elements = [e.model_copy() for e in elements]
                occlusion_report = await controller.mark_occlusion(resolved_udid, elements)
            dump_kwargs = {} if include_raw else {"exclude": {"extra_attrs"}}
            body = {
                "elements": [e.model_dump(**dump_kwargs) for e in elements],
                "element_count": len(elements),
                "udid": resolved_udid,
                "backend": controller.backend_that_served(resolved_udid),
            }
            if occlusion_report is not None:
                body["occlusion"] = occlusion_report
            # What filling childless containers did, on a read that filled
            # them (#817): the elements it added carry `probed`.
            if isinstance(fill_report, dict):
                body["probing"] = fill_report
            # Whether this read looked for web pages, and what it found (#817):
            # `ran` false is a read that did not look, so a page's absence from
            # it is no answer. The elements it added carry `web_page`.
            if isinstance(web_report, dict):
                body["web_pages"] = web_report
            # `element_count` here has the same problem it has on the summary:
            # a tree read that timed out falls back to a container skeleton,
            # and a small count is indistinguishable from a simple screen.
            # `get_ui_tree` is a separate route from `get_screen_summary`, so
            # it needs telling separately -- #170 was diagnosed twice over
            # because only the log knew.
            # Skipped for a skeleton the caller asked for. That read never
            # touches `/source`, so a note left by an earlier timeout is still
            # sitting there and would tell them their deliberate choice had
            # timed out. `get_screen_summary` got this guard; this route is
            # its sibling and did not, which is the same omission the review
            # of this PR found in `describe_all_nested`.
            # And only when WDA made this read: its record of an earlier
            # `/source` timeout says nothing about a tree push (#664).
            wda = getattr(controller, "wda_client", None)
            served_by_wda = body["backend"] == getattr(wda, "TOOL_NAME", None)
            backend = None if asked_for_skeleton or not served_by_wda else wda
            timed_out = getattr(backend, "source_timed_out", None)
            seconds = timed_out(resolved_udid) if callable(timed_out) else None
            if seconds is not None:
                body["source_timed_out"] = True
                body["degraded"] = (
                    f"The accessibility tree read timed out after {seconds:.1f}s, "
                    "so this is a partial fallback rather than the tree. Retry "
                    "with a larger source_timeout."
                )
            if note:
                body["warning"] = note
            if as_text:
                act.detail += ", text"
                return await _ui_text_response(controller, elements, body, drop_structural)
            return body
        except DeviceError as e:
            raise _handle_device_error(e)


async def _ui_text_response(
    controller: DeviceController, elements: list, body: dict, drop_structural: bool,
) -> PlainTextResponse:
    """The text form of a tree already read (#636). Every warning the JSON
    answer would carry goes in the header, so choosing text loses none."""
    udid = body["udid"]
    orientation, why = await controller.interface_orientation(udid)
    notes = [(key, body[key]) for key in ("degraded", "warning") if body.get(key)]
    if (occ := body.get("occlusion")) is not None:
        notes.append(("occlusion", occ.get("note") or (
            f"{occ['checked']} checked, {occ['occluded']} occluded, "
            f"{occ['could_not_check']} could not be checked")))
    if isinstance(web := body.get("web_pages"), dict):
        # The same fields the JSON answer carries, `ran` first: a read that
        # did not look for pages is no answer about them (#817).
        order = ["ran"] + [k for k in web if k != "ran"]
        notes.append(("web_pages", ", ".join(
            f"{k} {str(web[k]).lower() if isinstance(web[k], bool) else web[k]}"
            for k in order if k in web)))
    text = render_ui_text(
        elements, udid=udid, backend=body.get("backend"),
        orientation=orientation, orientation_note=why,
        drop_structural=drop_structural, notes=notes,
    )
    return PlainTextResponse(text, media_type="text/plain; charset=utf-8")


@router.get("/ui/element")
@logged_action("get_element", category="device.read")
async def get_element(
    request: Request,
    label: str | None = Query(default=None),
    label_contains: str | None = Query(default=None),
    label_prefix: str | None = Query(default=None),
    identifier: str | None = Query(default=None),
    element_type: str | None = Query(default=None, alias="type"),
    udid: str | None = Query(default=None),
    source_timeout: float | None = Query(
        default=None, ge=1, le=60,
        description=(
            "Override the WDA /source timeout in seconds, for reads through WDA "
            "(a physical device, or a simulator after start_driver)."
        ),
    ),
    snapshot_depth: int | None = Query(
        default=None, ge=1, le=50,
        description=(
            "WDA snapshot depth for this read. Default 12 through WDA; a miss "
            "looks again at the full depth unless deepen=false."
        ),
    ),
    deepen: bool = Query(
        default=True,
        description=(
            "Through WDA, a miss at snapshot_depth (a floor, not a ceiling) looks once "
            "more at the full depth, bounded and only after a quick shallow read (#494). "
            "false keeps the read at exactly snapshot_depth."
        ),
    ),
):
    """Get a single element's state without fetching the entire UI tree.

    Query params:
    - label: Element label (case-insensitive exact match)
    - label_contains: Substring match on label (case-insensitive)
    - label_prefix: Prefix match on label (case-insensitive)
    - identifier: Element identifier (case-sensitive)
    - type: Element type to narrow results (optional)
    - udid: Device UDID (auto-resolves if omitted)
    - source_timeout: WDA /source timeout. It was missing here alone among the
      read endpoints, so on a screen whose tree takes longer than the default
      to serialise -- a 200-row table took 10.5s through WDA on a simulator --
      this could only ever answer from the partial fallback, and a present
      element came back 404 (F31).

    Only one of label, label_contains, or label_prefix may be provided.

    Returns:
    - 200 with element dict (includes match_count if ambiguous)
    - 404 if no element found
    """
    # Asked for WDA by name: on a phone in no-WDA mode, only this starts it (#780).
    ask_for_wda(snapshot_depth is not None)
    label_params = [p for p in (label, label_contains, label_prefix) if p is not None]
    if len(label_params) > 1:
        raise HTTPException(
            status_code=400,
            detail="Only one of label, label_contains, or label_prefix may be provided",
        )

    controller = _get_controller(request)
    try:
        element, resolved_udid = await controller.get_element(
            label=label,
            label_contains=label_contains,
            label_prefix=label_prefix,
            identifier=identifier,
            element_type=element_type,
            udid=udid,
            source_timeout=source_timeout,
            snapshot_depth=snapshot_depth,
            deepen=deepen,
        )
        return {"element": element, "udid": resolved_udid}
    except DeviceError as e:
        raise _handle_device_error(e)


@router.post("/ui/wait-for-element")
async def wait_for_element(request: Request, body: WaitForElementRequest):
    """Wait for an element to satisfy a condition (server-side polling).

    Always returns 200 with matched field to distinguish success/timeout.
    Only non-200 responses are validation errors (400) or server errors (500/503).

    Request body:
    - label or identifier: Element search criteria (at least one required)
    - type: Optional element type to narrow results
    - condition: Condition to wait for (exists, enabled, value_equals, etc.)
    - value: Required for value_* conditions
    - timeout: Max wait time in seconds (default 10, max 60)
    - interval: Poll interval in seconds (default 0.5)
    - udid: Device UDID (auto-resolves if omitted)

    Response:
    - matched: bool - whether condition was satisfied
    - element: dict | None - element state if matched
    - last_state: dict | None - last seen state if timeout
    - elapsed_seconds: float - time spent polling
    - polls: int - number of polls performed
    """
    # Asked for WDA by name: on a phone in no-WDA mode, only this starts it (#780).
    ask_for_wda(body.snapshot_depth is not None)
    controller = _get_controller(request)

    # Validation
    if body.timeout > 60:
        raise HTTPException(status_code=400, detail="Timeout cannot exceed 60 seconds")

    if body.condition in ("value_equals", "value_contains") and body.value is None:
        raise HTTPException(
            status_code=400,
            detail=f"Condition '{body.condition}' requires a value parameter",
        )

    with _action("wait_for_element", category="device.read") as act:
        act.detail = f"{body.condition} timeout={body.timeout}s"
        try:
            result, resolved_udid = await controller.wait_for_element(
                condition=body.condition,
                label=body.label,
                label_contains=body.label_contains,
                label_prefix=body.label_prefix,
                identifier=body.identifier,
                element_type=body.element_type,
                value=body.value,
                timeout=body.timeout,
                interval=body.interval,
                udid=body.udid,
                mode=body.mode,
                snapshot_depth=body.snapshot_depth,
                deepen=body.deepen,
            )
            result["udid"] = resolved_udid
            # A read happened, so say which backend did it. This route's own
            # description argues a timeout is when extra context is worth
            # carrying, and "the element never appeared" is exactly the kind
            # of odd-but-not-error result where the next question is which
            # backend was driving.
            result["backend"] = controller.backend_that_served(resolved_udid)
            act.udid = resolved_udid
            # A wait that timed out is not a failure -- the caller asked
            # whether the condition held within a window, and "no" is an
            # answer. But it is the answer worth finding in a trace.
            if not result.get("matched"):
                act.outcome = "not_found"
                _note_previous_tap(
                    request, controller, resolved_udid,
                    getattr(getattr(getattr(request, "app", None), "state", None),
                            "landmark_registry", None),
                    result,
                )
                await _note_unchanged(request, controller, resolved_udid, result)
            # A wait that matched clears nothing: it may have matched something
            # of the screen the tap should have left -- a spinner gone, a field
            # enabled -- and a tap that did arrive is never blamed on its
            # target anyway.
            return result
        except DeviceError as e:
            raise _handle_device_error(e)


@router.get("/screen-summary")
@logged_action("get_screen_summary", category="device.read")
async def get_screen_summary(
    request: Request,
    max_elements: int = Query(default=20, ge=0, le=500),
    udid: str | None = Query(default=None),
    snapshot_depth: int | None = Query(
        default=None, ge=1, le=50,
        description=(
            "WDA accessibility tree depth (1-50, default 25). "
            "Only affects physical devices."
        ),
    ),
    strategy: str | None = Query(
        default=None,
        description=(
            "Use 'skeleton' to skip /source timeout on "
            "complex screens. Physical devices only."
        ),
    ),
    source_timeout: float | None = Query(
        default=None, ge=1, le=60,
        description=(
            "Override WDA /source timeout in seconds. "
            "Use for slow screens on older devices. Physical devices only."
        ),
    ),
    mode: str | None = Query(
        default=None, pattern=r"^(flat)$",
        description="'flat' uses flat idb output with custom companion. Default uses nested.",
    ),
    identify: bool = Query(
        default=False,
        description="Identify screen against loaded landmarks. Adds identified_as/confidence.",
    ),
):
    """Get an LLM-optimized screen description with smart truncation.

    Query params:
    - max_elements: Maximum interactive elements to include (0 = unlimited, default 20)
    - udid: Device UDID (auto-resolves if omitted)
    - snapshot_depth: WDA accessibility tree depth (1-50, default 25).
      Only affects physical devices.
    - strategy: 'skeleton' to skip /source timeout on complex screens (physical devices only)
    - source_timeout: Override WDA /source timeout in seconds (1-60). Physical devices only.
    - mode: 'flat' to use flat idb output with custom companion. Default uses nested.
    - identify: Match screen against loaded landmarks.

    Returns summary with truncated, total_interactive_elements fields.
    """
    # Asked for WDA by name: on a phone in no-WDA mode, only this starts it (#780).
    ask_for_wda(snapshot_depth is not None)
    controller = _get_controller(request)
    try:
        summary, elements, resolved_udid = await controller.get_screen_summary(
            max_elements=max_elements,
            udid=udid,
            snapshot_depth=snapshot_depth,
            strategy=strategy,
            source_timeout=source_timeout,
            mode=mode,
            whole_screen=True,
        )
        summary["udid"] = resolved_udid

        if identify:
            registry = request.app.state.landmark_registry
            # Only reach for the page listing when a loaded landmark needs it,
            # so a knowledge base with no URL landmarks costs nothing extra.
            page_urls = (
                await controller.web_page_urls(resolved_udid)
                if needs_page_urls(registry.all_screens()) else None
            )
            result = registry.identify(elements, page_urls=page_urls)
            summary["identified_as"] = result["matched"]
            summary["confidence"] = result["confidence"]
            if controller.read_by() == controller.coredevice_ax.TOOL_NAME:
                note = pushed_container_note(result)
                if note:
                    summary["identify_note"] = note
            # "Could not identify" and "identified nothing" read alike from
            # the two fields above; the reason, and the way forward, say which.
            if result.get("error"):
                summary["identify_error"] = result["error"]
                summary["identify_hint"] = result.get("hint")

        return summary
    except DeviceError as e:
        raise _handle_device_error(e)


@router.get("/hinge")
@logged_action("get_hinge", category="device.read")
async def get_hinge(request: Request, udid: str | None = Query(default=None)):
    """A foldable simulator's hinge angle and lit panel (#537)."""
    controller = _get_controller(request)
    try:
        return await controller.get_hinge(udid=udid)
    except DeviceError as e:
        raise _handle_device_error(e)


@router.post("/hinge")
@logged_action("set_hinge", category="device.action")
async def set_hinge(request: Request, body: HingeRequest):
    """Fold, unfold or turn a foldable simulator -- iPhone Duo (#537).

    Moves the hinge from inside the simulator, as Device Hub does, then
    reports the panel that lit: SpringBoard decides that from how the hinge
    moved, not only where it ended, so it is read back rather than assumed.
    """
    controller = _get_controller(request)
    try:
        return await controller.set_hinge(
            udid=body.udid, pose=body.pose, angle=body.angle, duration=body.duration,
            orientation=body.orientation)
    except DeviceError as e:
        raise _handle_device_error(e)


@router.post("/orientation")
@logged_action("set_orientation", category="device.action")
async def set_orientation(request: Request, body: OrientationRequest) -> dict:
    """Turn an iOS simulator, as Simulator.app's Rotate does (#243).

    The device turns; the app in front decides whether its interface
    follows, so the answer reads the interface back rather than assuming it.
    """
    controller = _get_controller(request)
    try:
        return await controller.set_orientation(body.orientation, udid=body.udid)
    except DeviceError as e:
        raise _handle_device_error(e)


@router.get("/standby")
@logged_action("get_standby", category="device.read")
async def get_standby(request: Request, udid: str | None = Query(default=None)) -> dict:
    """StandBy's state on an iOS simulator: showing, hidden or unavailable (#680)."""
    controller = _get_controller(request)
    try:
        return await controller.get_standby(udid=udid)
    except DeviceError as e:
        raise _handle_device_error(e)


@router.post("/standby")
@logged_action("set_standby", category="device.action")
async def set_standby(request: Request, body: StandbyRequest) -> dict:
    """Show or hide StandBy on an iOS simulator, locking it first if a show
    needs that (#680). The answer is the state the device reports."""
    controller = _get_controller(request)
    try:
        return await controller.set_standby(body.show, udid=body.udid)
    except DeviceError as e:
        raise _handle_device_error(e)


@router.post("/ui/restore-input")
@logged_action("restore_input", category="device.lifecycle")
async def restore_input(request: Request, body: RestoreInputRequest):
    """Take a simulator's input services back from Xcode 27's Device Hub.

    Xcode 27 attaches a guest HID daemon to booted simulators, and backboardd
    answers by disconnecting the legacy touch, button and keyboard services --
    the ones quern drives. Taps and keystrokes are then accepted and discarded,
    so the device looks healthy and the screen never changes.

    **Restarts SpringBoard, so apps running on the simulator are killed.** That
    is why this is a call rather than something quern does silently; the one
    place it is automatic is a boot quern performed itself, where nothing is
    running yet.
    """
    from server.device.ios import sim_input

    controller = _get_controller(request)
    try:
        udid = await controller.resolve_udid(body.udid)
        if controller._is_android(udid) or controller._is_physical(udid):
            # A 400, not a DeviceError: the mapper turns an unmatched
            # DeviceError into a 500, and asking a phone for a thing only
            # simulators have is the caller's mistake, not a server fault.
            raise HTTPException(
                status_code=400,
                detail="Only simulators have the legacy input services this restores.",
            )
        was_suppressed = await sim_input.legacy_input_is_suppressed(udid)
        await sim_input.restore_legacy_input(udid)
        controller._input_checked[udid] = True
        return {
            "status": "ok",
            "udid": udid,
            # False means the services were already the guest's, and this was a
            # SpringBoard restart for nothing -- worth saying rather than
            # reporting an indistinguishable success. None means the state
            # could not be read.
            "was_suppressed": was_suppressed,
            "detail": "SpringBoard was restarted; any running app was killed.",
        }
    except DeviceError as e:
        raise _handle_device_error(e)


#: Signs on a tap's answer that the screen moved between the before-frame and
#: the tap itself: it waited for a settle or for a moving target, or swept.
#: The before-frame then shows a screen the tap never saw.
_MOVED_BEFORE_TAP = ("waited_for_settle_ms", "waited_for_rest_ms", "target_moving")


def _moved_before_tap(result: dict) -> bool:
    return (any(result.get(k) for k in _MOVED_BEFORE_TAP)
            or bool((result.get("scroll") or {}).get("attempted")))


async def _verify_changed(controller, udid: str, before: tuple, result: dict) -> dict:
    """`screen_changed` for a tap the caller asked to verify: the frame taken
    before it against one `frames.VERIFY_WAIT_S` after, on the same path.

    None -- could not tell -- when the screen moved between the before-frame
    and the tap (`_MOVED_BEFORE_TAP`): comparing then would credit the tap
    with a change it did not make (verify_changed review)."""
    if _moved_before_tap(result):
        return {"screen_changed": None, "screen_change": {
            "waited_s": 0.0,
            "reason": "the screen was moving before the tap -- it settled, or was "
                      "scrolled to the target -- so no frame shows it just before"}}
    after = None
    if before[0] is not None:
        await asyncio.sleep(frames.VERIFY_WAIT_S)
        try:
            after = await frames.capture_for_check(controller, udid, source=before[2])
        except Exception:  # noqa: BLE001 -- no frame is "could not tell", never a failure
            logger.debug("frame after the tap failed", exc_info=True)
    try:
        return frames.changed_verdict(before, after)
    except Exception:  # noqa: BLE001 -- the tap is delivered: never a 500 over the check
        logger.debug("comparing the frames failed", exc_info=True)
        return {"screen_changed": None, "screen_change": {
            "waited_s": frames.VERIFY_WAIT_S, "reason": "the frames could not be compared"}}


@router.post("/ui/tap")
async def tap(request: Request, body: TapRequest):
    """Tap at specific coordinates."""
    controller = _get_controller(request)
    with _action("tap") as act:
        act.detail = f"({body.x}, {body.y})" + (
            f" held {body.duration:g}s" if body.duration else "")
        try:
            target = body.udid
            before = None
            if body.verify_changed:
                # Resolved first, so both frames are of the device tapped.
                target = await controller.resolve_udid(body.udid)
                before = await frames.capture_for_check(controller, target)
            report = await controller.tap_and_report(x=body.x, y=body.y, udid=target,
                                                     duration=body.duration,
                                                     skip_settle=body.skip_settle)
            udid = report["udid"]
            act.udid = udid
            payload = {"status": "ok", "x": body.x, "y": body.y, **report}
            if body.duration is not None:
                payload["duration"] = body.duration
            if before is not None:
                payload.update(await _verify_changed(controller, udid, before, report))
            act.step = steps.step("tap", x=body.x, y=body.y, duration=body.duration,
                                  screen=steps.screen(controller, udid))
            return _with_input_warning(controller, udid, payload)
        except DeviceError as e:
            raise _handle_device_error(e)


@router.post("/ui/tap-element")
async def tap_element(request: Request, body: TapElementRequest):
    """Find an element by label/identifier and tap its center.

    Returns:
    - 200 with status "ok" and tapped element info for single match
    - 200 with status "ambiguous" and match list for multiple matches
    - 404 when no element matches
    - 409 with status "obstructed" when something else would take the tap, or
      the element is off screen -- nothing was tapped (iOS simulators, #435)
    """
    # Asked for WDA by name: on a phone in no-WDA mode, only this starts it (#780).
    ask_for_wda(body.snapshot_depth is not None)
    controller = _get_controller(request)
    with _action("tap_element") as act:
        act.detail = body.label or body.identifier or body.label_contains or ""
        try:
            # Resolved up front so the action entry names the device the tap
            # actually went to, not the one the caller may have omitted.
            act.udid = await controller.resolve_udid(body.udid)
            resolved = act.udid
            if body.capture_screenshots:
                before = await _capture_action_screenshot(controller, resolved, "tap_before")
            # Read defensively: the check is an addition, and a caller with no
            # app state (a direct call, as the input-advisory tests make) must
            # tap exactly as before.
            nav_registry = getattr(
                getattr(getattr(request, "app", None), "state", None),
                "landmark_registry", None,
            )
            nav_plan = await _navigation_plan(request, controller, resolved, nav_registry, body)
            # The screen as it was before the tap, for the next miss (#502).
            # A long press is not a tap the next miss should be judged by.
            before_frame: tuple = (None, 0.0, "none")
            before_stamp = _last_change(controller, resolved)
            before_at = time.monotonic()
            if (body.duration is None and body.note_unchanged
                    and _tap_frames(request) is not None):
                try:
                    before_frame = await frames.capture(controller, resolved)
                except Exception:  # noqa: BLE001 -- no frame is no note, never a failed tap
                    logger.debug("frame before the tap failed", exc_info=True)
            # verify_changed's own, on a path that reaches a phone with no WDA
            # frame to give: the note's frame is reused when it has one.
            verify_before = None
            if body.verify_changed:
                verify_before = (before_frame if before_frame[0] is not None
                                 else await frames.capture_for_check(controller, resolved))

            # Guarded like scroll_to_element, and for the same reason: with
            # `scroll_to_find` on -- explicitly, or via a screen the knowledge
            # base records as scrolling -- an off-screen target runs the same
            # sweep, and this is the path most callers reach it by.
            # Guarding only the dedicated scroll endpoint left the common one
            # unbounded.
            result = await _run_until_client_leaves(
                request,
                controller.tap_element(
                    label=body.label,
                    label_contains=body.label_contains,
                    label_prefix=body.label_prefix,
                    identifier=body.identifier,
                    element_type=body.element_type,
                    # `resolved`, not `body.udid`: each of these calls
                    # resolves the active device independently, so a
                    # concurrent request that changes it between them would
                    # let the tap, the screenshots and the advisory describe
                    # different devices (CodeRabbit, #250).
                    udid=resolved,
                    skip_stability_check=body.skip_stability_check,
                    source_timeout=body.source_timeout,
                    value=body.value,
                    scroll_to_find=body.scroll_to_find,
                    snapshot_depth=body.snapshot_depth,
                    duration=body.duration,
                    deepen=body.deepen,
                ),
                what="tap_element",
            )

            # A read happened either way, and with `scroll_to_find` this
            # runs the same held-swipe sweep as `scroll_to_element` -- so the
            # backend matters here for the same reason, and a not-found is
            # when someone asks.
            if isinstance(result, dict) and "backend" not in result:
                result["backend"] = controller.backend_that_served(resolved)
            # Said back, as `tap` says it: a long press and a tap are different
            # actions, and the response should say which one ran (review).
            if (body.duration is not None and isinstance(result, dict)
                    and result.get("status") == "ok"):
                result["duration"] = body.duration

            # Element not found — return 404 with screen context. The 404 is
            # what tells _action this was `not_found` rather than a failure.
            if result.get("status") == "not_found":
                _note_previous_tap(request, controller, resolved, nav_registry, result)
                # This call's own frame is the "after" only if nothing has
                # changed the screen since it was taken.
                unmoved = _last_change(controller, resolved) == before_stamp
                own = before_frame[0] if unmoved else None
                await _note_unchanged(request, controller, resolved, result,
                                      after_png=own, after_at=before_at)
                raise HTTPException(status_code=404, detail=result)

            if result.get("status") == "ambiguous":
                act.outcome = "ambiguous"

            # Not tapped, because something else is where the tap would land
            # (#435): a 409 with what that is, so it does not read as success.
            if result.get("status") == "obstructed":
                act.outcome = "obstructed"
                raise HTTPException(status_code=409, detail=result)


            # Before the after-screenshot and the screen context: the check
            # waits for the screen to arrive, so both then show where it went.
            if (nav_plan is not None and isinstance(result, dict)
                    and result.get("status") == "ok" and result.get("tapped")):
                # A read that crashed the app is not "could not tell", which is
                # all verify makes of a failed read: kept here, and said (#669).
                crashed: list[NavigationReadCrashed] = []

                async def identify_after() -> navigation.Identified:
                    try:
                        return await _identify_now(
                            controller, resolved, nav_registry, use_cache=False,
                            after_tap=True)
                    except NavigationReadCrashed as e:
                        crashed.append(e)
                        raise

                try:
                    nav = await _run_until_client_leaves(
                        request,
                        navigation.verify(
                            nav_plan, result["tapped"], identify_after,
                            timeout=body.navigation_timeout,
                        ),
                        what="tap_element navigation check",
                    )
                except HTTPException:
                    raise  # the caller left: no more reads on its behalf
                except Exception:  # noqa: BLE001 -- the tap already happened
                    logger.debug("navigation check failed", exc_info=True)
                    nav = None
                if crashed:
                    # The tap happened; the check could not see where it went,
                    # and a verdict made from SpringBoard is no verdict.
                    nav = None
                    result["warning"] = " ".join(
                        w for w in (result.get("warning"), str(crashed[0])) if w)
                if nav is not None:
                    result["navigation"] = nav
                    warning = navigation.warning_for(nav)
                    if warning:
                        act.outcome = "navigation_missed"
                        # The Device Hub advisory too, when there is one: it is
                        # the likeliest cause of the miss, and
                        # `_with_input_warning` adds nothing once a warning is
                        # set.
                        advisory = controller.input_warning(resolved)
                        # Added to, not over, a warning the tap already
                        # carries -- a target still moving (#529).
                        result["warning"] = " ".join(
                            w for w in (result.get("warning"), warning, advisory) if w)

            # Not over a shared-point tap's own check: its warning is worded
            # from that verdict, and a second one could contradict it
            # (CodeRabbit on #793).
            if (verify_before is not None and isinstance(result, dict)
                    and result.get("status") == "ok" and "shares_point_with" not in result):
                result.update(await _verify_changed(controller, resolved, verify_before, result))

            # Remembered for the next miss only when the tap was not already
            # checked: a verified arrival must not be blamed later, and a
            # verified miss has been reported.
            if (body.duration is None and isinstance(result, dict)
                    and result.get("status") == "ok" and "navigation" not in result):
                _remember_documented_tap(request, controller, resolved, nav_registry, result)
            if (isinstance(result, dict) and result.get("status") == "ok"
                    and isinstance(result.get("tapped"), dict)):
                store = _tap_frames(request)
                if store is not None:
                    store.pop(resolved, None)
                    png, ms, source = before_frame
                    arrived = (result.get("navigation") or {}).get("arrived") is True
                    if png is not None and not arrived:
                        store[resolved] = frames.TapFrame(
                            tapped=result["tapped"], png=png,
                            platform=frames.platform_of(source), at=time.monotonic(),
                            stamp=_last_change(controller, resolved), capture_ms=ms,
                            source=source,
                            grace=_frame_grace(nav_registry, result["tapped"]),
                        )

            if body.capture_screenshots:
                await asyncio.sleep(body.settle_delay)
                after = await _capture_action_screenshot(controller, resolved, "tap_after")
                result["screenshots"] = {"before": before, "after": after}

            if body.include_screen_context and result.get("status") not in (
                "not_found", "ambiguous",
            ):
                # The context says where the tap *landed*, so it waits for the
                # same settle the after-screenshot does. Without it, an Android
                # tab switch was read mid-ViewPager-transition: Text -> Links
                # came back `identified_as: null` three times in three, holding
                # the Logs page the pager was passing through (F25).
                # `launch_app` and `open_url` already waited; this and
                # `type_text` did not, though the setting says it covers both.
                if not body.capture_screenshots:
                    await asyncio.sleep(body.settle_delay)
                result["screen_context"] = await _capture_screen_context(
                    controller, resolved, request.app.state.landmark_registry,
                )

            if isinstance(result, dict) and result.get("status") == "ok":
                act.step = steps.step(
                    "tap_element", select=steps.selector(body),
                    matched=steps.matched(result.get("tapped")),
                    duration=body.duration, screen=steps.screen(controller, resolved))
            return _with_input_warning(controller, resolved, result)
        except DeviceError as e:
            raise _handle_device_error(e)


@router.post("/ui/web-content")
async def get_web_content(request: Request, body: WebContentRequest) -> dict:
    """Read web content that the accessibility tree cannot see.

    On iOS simulators a WKWebView is absent from the UI tree entirely, so a
    screen built around one appears to hold only its native chrome. This reads
    the page through the simulator's Web Inspector and returns its elements with
    real screen frames, so they can be tapped like any other element.
    """
    controller = _get_controller(request)
    with _action("get_web_content", category="device.read") as act:
        act.detail = body.bundle_id or ""
        try:
            # Matching is by page URL, so every loaded app's hints are equally
            # usable and the knowledge-base app name does not need to be known
            # here.
            registry = getattr(request.app.state, "landmark_registry", None)
            hints = registry.web_content() if registry is not None else None
            result = await controller.get_web_content(
                udid=body.udid, bundle_id=body.bundle_id, hints=hints,
            )
            act.detail += (
                f", anchored={result.get('anchored')}"
                f", {len(result.get('elements', []))} elements"
                f", probes={result.get('probes')}"
            )
            # `elapsed_ms` is part of this endpoint's response contract, so it
            # is read off the same clock the action entry uses rather than a
            # second one that could disagree with it.
            return {"status": "ok", "elapsed_ms": act.duration_ms, **result}
        except DeviceError as e:
            raise _handle_device_error(e)


@router.post("/ui/web-js")
async def evaluate_web_js(request: Request, body: EvaluateWebJsRequest) -> dict:
    """Run JavaScript in a web page and say what it gave (#713).

    It acts on the page, so it is logged as an action with the script itself:
    a trace says what was run, not only that something was.
    """
    controller = _get_controller(request)
    with _action("evaluate_web_js", category="device.action") as act:
        act.detail = (f"page {body.page_id if body.page_id is not None else 'on screen'}"
                      f"{f' in {body.bundle_id}' if body.bundle_id else ''}: "
                      f"{_script_detail(body.script)}")
        try:
            result = await controller.evaluate_web_js(
                script=body.script, udid=body.udid, bundle_id=body.bundle_id,
                page_id=body.page_id, timeout=body.timeout,
            )
            act.detail += f" -> {'threw' if result.get('threw') else result.get('type')}"
            return {"status": "ok", "elapsed_ms": act.duration_ms, **result}
        except DeviceError as e:
            raise _handle_device_error(e)


@router.post("/ui/web-console")
async def get_web_console(request: Request, body: WebConsoleRequest) -> dict:
    """A web page's recent console messages, read on demand (#714)."""
    controller = _get_controller(request)
    with _action("get_web_console", category="device.read") as act:
        act.detail = (f"page {body.page_id if body.page_id is not None else 'on screen'}"
                      f"{f' in {body.bundle_id}' if body.bundle_id else ''}")
        try:
            result = await controller.get_web_console(
                udid=body.udid, bundle_id=body.bundle_id, page_id=body.page_id,
                timeout=body.timeout, levels=body.levels,
            )
            act.detail += f", {result.get('count')} of {result.get('read')} messages"
            return {"status": "ok", "elapsed_ms": act.duration_ms, **result}
        except DeviceError as e:
            raise _handle_device_error(e)


#: How much of a script the action log keeps. Enough to recognise it by; a
#: script is the caller's, and can be as long as a page.
_SCRIPT_DETAIL_CHARS = 2000


def _script_detail(script: str) -> str:
    if len(script) <= _SCRIPT_DETAIL_CHARS:
        return script
    return f"{script[:_SCRIPT_DETAIL_CHARS]}... ({len(script)} characters)"


@router.post("/ui/wait-settled")
async def wait_settled(request: Request, body: WaitSettledRequest) -> dict:
    """Wait until the screen stops changing.

    Answers "has drawing stopped", not "has content arrived": a blank page still
    loading is perfectly still and settles in under two seconds. Waiting out a
    slow load means waiting on the content first, then settling.

    Returns `settled: false` with a reason when the timeout expires, which means
    something is animating rather than loading — a spinner, a video, a carousel.
    """
    controller = _get_controller(request)
    with _action("wait_for_settle", category="device.read") as act:
        try:
            result = await controller.wait_for_settle(udid=body.udid, timeout=body.timeout)
            act.detail = f"settled={result['settled']}, frames={result['frames']}"
            # Not settling is an answer, not a failure: something is animating.
            if not result["settled"]:
                act.outcome = "not_found"
            return {"status": "ok", **result}
        except DeviceError as e:
            raise _handle_device_error(e)


@router.post("/ui/swipe")
async def swipe(request: Request, body: SwipeRequest):
    """Perform a swipe gesture."""
    controller = _get_controller(request)
    with _action("swipe") as act:
        act.detail = (
            f"({body.start_x}, {body.start_y}) -> ({body.end_x}, {body.end_y})"
        )
        try:
            udid = await controller.swipe(
                start_x=body.start_x,
                start_y=body.start_y,
                end_x=body.end_x,
                end_y=body.end_y,
                duration=body.duration,
                udid=body.udid,
                edge=body.edge,
                press=body.press,
                hold=body.hold,
            )
            act.udid = udid
            payload = {"status": "ok", "udid": udid}
            if body.edge is not None:
                payload["edge"] = body.edge
            if body.press:
                payload["press"] = body.press
            if body.hold:
                payload["hold"] = body.hold
            act.step = steps.step(
                "swipe", start_x=body.start_x, start_y=body.start_y, end_x=body.end_x,
                end_y=body.end_y, duration=body.duration, edge=body.edge,
                press=body.press or None, hold=body.hold or None,
                screen=steps.screen(controller, udid))
            return _with_input_warning(controller, udid, payload)
        except DeviceError as e:
            raise _handle_device_error(e)


@router.post("/ui/gesture")
async def gesture(request: Request, body: GestureRequest):
    """Pinch, rotate, two-finger pan, double tap or two-finger tap (#252)."""
    controller = _get_controller(request)
    with _action("gesture") as act:
        where = (f"({body.x}, {body.y})" if body.x is not None and body.y is not None
                 else f"identifier={body.identifier}" if body.identifier
                 else f"label={body.label}")
        act.detail = f"{body.type} at {where}"
        try:
            result = await controller.gesture(
                body.type, x=body.x, y=body.y, label=body.label,
                identifier=body.identifier, element_type=body.element_type,
                scale=body.scale, degrees=body.degrees, dx=body.dx, dy=body.dy,
                distance=body.distance, angle=body.angle, duration=body.duration,
                count=body.count, interval=body.interval, udid=body.udid,
            )
            act.udid = result["udid"]
            return _with_input_warning(controller, result["udid"], {"status": "ok", **result})
        except DeviceError as e:
            raise _handle_device_error(e)


#: What the wrapped coroutine returns, so a caller keeps its own type
#: rather than being handed Any back.
T = TypeVar("T")


async def _run_until_client_leaves(
    request: Request,
    coro: Coroutine[Any, Any, T],
    *,
    what: str,
    poll_s: float = 2.0,
) -> T:
    """Run a long device operation, and abandon it if the caller disconnects.

    Uvicorn does not cancel a handler when its client goes away, so a request
    the caller timed out of at 180s goes on driving the device. Measured on
    #84: sweeps of 413s and 523s continued against a client that had left,
    holding a simulator the next test was trying to use and, worse, swiping it
    while that test ran.

    The coroutine is run as a task and polled against `is_disconnected()`
    rather than wrapped in a timeout, because there is no single right timeout
    -- the operation's own deadline belongs to the operation. This only answers
    the narrower question of whether anyone is still listening.

    Cancellation is cooperative: the task stops at its next await. A device
    command already in flight completes, which is correct -- half-sending one
    is worse than finishing it.
    """
    task = asyncio.ensure_future(coro)
    try:
        while True:
            done, _ = await asyncio.wait({task}, timeout=poll_s)
            if done:
                return task.result()
            if await request.is_disconnected():
                task.cancel()
                logger.info(
                    "%s: client disconnected — cancelling rather than "
                    "continuing to drive the device", what,
                )
                with contextlib.suppress(asyncio.CancelledError):
                    await task
                raise HTTPException(
                    status_code=CLIENT_DISCONNECTED,
                    detail=f"{what} cancelled: client disconnected",
                )
    except asyncio.CancelledError:
        # This coroutine was cancelled, not the client's connection. Cancel the
        # work and let the cancellation propagate rather than converting it into
        # a 499, which would report the caller as having disconnected when it
        # was the server shutting the request down.
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        raise
    finally:
        if not task.done():
            task.cancel()

@router.post("/ui/scroll-to-element")
@logged_action("scroll_to_element", category="device.action")
async def scroll_to_element(request: Request, body: ScrollToElementRequest):
    """Scroll a scrollable container until the target element is in view.

    Supported on Android and iOS (physical + simulator) via a bounded swipe
    loop. Returns 404 when the element never appears after scrolling.
    """
    # Asked for WDA by name: on a phone in no-WDA mode, only this starts it (#780).
    ask_for_wda(body.snapshot_depth is not None)
    controller = _get_controller(request)
    try:
        result = await _run_until_client_leaves(
            request,
            controller.scroll_to_element(
                label=body.label,
                identifier=body.identifier,
                udid=body.udid,
                max_swipes=body.max_swipes,
                snapshot_depth=body.snapshot_depth,
                deepen=body.deepen,
            ),
            what="scroll_to_element",
        )
        # `backend` comes from the controller, which has the resolved udid
        # and has just done the reads. Computing it here needed an argument
        # the result never carried and the caller usually omits, so it fell
        # back to `_backend_name(None)` -- what would be selected *now*, for
        # whatever `_active_udid` happens to be. That is precisely the stale
        # answer `_last_read_backend` exists to avoid, on the one tool whose
        # description sells the field hardest.
        if result.get("status") == "not_found":
            raise HTTPException(status_code=404, detail=result)
        current_action().step = steps.step(
            "scroll_to_element", select=steps.selector(body),
            max_swipes=body.max_swipes)
        return result
    except DeviceError as e:
        raise _handle_device_error(e)


@router.post("/ui/type")
async def type_text(request: Request, body: TypeTextRequest):
    """Type text into the focused field."""
    # Asked for WDA by name: on a phone in no-WDA mode, only this starts it (#780).
    ask_for_wda(body.snapshot_depth is not None)
    controller = _get_controller(request)
    with _action("type_text") as act:
        # The text itself is deliberately not recorded: this is how passwords
        # get typed, and a trace is a thing people paste into bug reports.
        act.detail = f"{len(body.text)} chars"
        try:
            # Resolved once, then used for everything: the before screenshot
            # used to resolve separately from the typing, so a concurrent
            # request changing the active device produced a "before" image of
            # one device and text typed into another.
            resolved = await controller.resolve_udid(body.udid)
            if body.capture_screenshots:
                before = await _capture_action_screenshot(controller, resolved, "type_before")
            typed = await controller.type_text(
                text=body.text, udid=resolved,
                label=body.label, identifier=body.identifier,
                snapshot_depth=body.snapshot_depth,
            )
            udid = typed["udid"]
            act.udid = udid
            # Typing that did not take is the bug this field exists to make
            # visible -- the call succeeded and the field is still empty.
            if not typed["verified"]:
                act.outcome = "suspect"
                act.detail += ", unverified"
            result: dict = {"status": "ok", "udid": udid, "verified": typed["verified"]}
            # The text by name only (#813): kept in the params file of a
            # recording taking this device's actions, never in the step.
            act.step = steps.step(
                "type_text", text_ref=steps.keep(request, udid, "TEXT", body.text),
                chars=len(body.text), field=steps.selector(body) or None,
                verified=typed["verified"])
            if "value" in typed:
                result["value"] = typed["value"]
            # Over CoreDevice (#664): which carried the keys, and whether the
            # text was set rather than typed -- the app's editing callbacks did
            # not run for a set, which the caller must be told.
            for key in ("input", "set_through_accessibility", "note"):
                if key in typed:
                    result[key] = typed[key]
            if body.capture_screenshots:
                await asyncio.sleep(body.settle_delay)
                after = await _capture_action_screenshot(controller, udid, "type_after")
                result["screenshots"] = {"before": before, "after": after}
            if body.include_screen_context:
                # Waits like every other action's context does; see tap above.
                if not body.capture_screenshots:
                    await asyncio.sleep(body.settle_delay)
                result["screen_context"] = await _capture_screen_context(
                    controller, udid, request.app.state.landmark_registry,
                )
            return _with_input_warning(controller, udid, result)
        except DeviceError as e:
            raise _handle_device_error(e)


@router.post("/ui/clear")
async def clear_text(request: Request, body: ClearTextRequest):
    """Clear a text field: triple-tap to select, then Backspace.

    Pass `label` or `identifier` to say which field. Without one this clears the
    first field that has a value, which is not the field the caller just tapped:
    on a sign-in form it finds the email field rather than the password one.
    Focus cannot be detected — the accessibility tree does not report it.
    """
    # Asked for WDA by name: on a phone in no-WDA mode, only this starts it (#780).
    ask_for_wda(body.snapshot_depth is not None)
    controller = _get_controller(request)
    with _action("clear_text") as act:
        act.detail = body.label or body.identifier or ""
        try:
            resolved = await controller.clear_text(
                udid=body.udid, label=body.label, identifier=body.identifier,
                snapshot_depth=body.snapshot_depth,
            )
            act.udid = resolved
            act.step = steps.step("clear_text", field=steps.selector(body) or None)
            return _with_input_warning(
                controller, resolved, {"status": "ok", "udid": resolved},
            )
        except DeviceError as e:
            raise _handle_device_error(e)


@router.post("/ui/press")
async def press_button(request: Request, body: PressButtonRequest):
    """Press a hardware button."""
    controller = _get_controller(request)
    with _action("press_button") as act:
        act.detail = body.button
        try:
            udid = await controller.press_button(button=body.button, udid=body.udid)
            act.udid = udid
            act.step = steps.step("press_button", button=body.button)
            payload: dict = {"status": "ok", "udid": udid}
            if body.button.upper() == "HOME":
                # Until SpringBoard is in front of the reads, they show the
                # app that left (#808): said here, not left for a tap to find.
                in_front = await controller.home_in_front(udid)
                payload["front_confirmed"] = in_front
                if in_front is False:
                    payload["warning"] = (
                        "Home was pressed, but screen reads still showed the app "
                        f"after {controller.HOME_FRONT_TIMEOUT_S:g} s. Use "
                        "wait_for_element for a home-screen element before acting "
                        "on the screen.")
            return _with_input_warning(controller, udid, payload)
        except DeviceError as e:
            raise _handle_device_error(e)
