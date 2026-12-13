"""Reading the screen: the accessibility tree and what is on it.

`get_ui_elements`, the native read behind it, WDA's deeper and direct
queries, the web overlay merged into a read, and `get_screen_summary`.
"""

from __future__ import annotations

import logging
import time

from server.device.element_types import related_type_names
from server.device.ios import coredevice_ax
from server.device.ios.coredevice_ax import (
    AppExitedDuringRead,
    BareAppTree,
    ScreenTooBusy,
    TurnNotTaken,
)
from server.device.probing import (
    FILL_REPORT,
    SKIPPED_CONTAINERS,
    WEB_REPORT,
    fill_incomplete_note,
    frame_key,
)
from server.device.ui import lookup as ui_lookup
from server.device.ui.lookup import (
    _DEEP_TIMED_OUT,
    _DEEPEN_TRIED,
    _DEEPENED,
    _READ_BY,
    _READ_NOTE,
    DEEP_QUERY_TIMEOUT,
    PUSHED_CHILDREN_NOTE,
    _bare_and_wda_failed,
    _joined,
    _with_queried_identifier,
    children_by_frame,
)
from server.device.ui_elements import (
    find_children_of,
    find_element,
    generate_screen_summary,
    get_center,
    get_tap_point,
    parse_elements,
)
from server.models import (
    DeviceError,
    NoTunnelError,
    UIElement,
)

#: Logged under controller_ui's name, as before these methods moved here.
logger = logging.getLogger("server.device.controller_ui")


def _natively_there(web: UIElement, native: list[UIElement]) -> bool:
    """A web element the native tree carries too, in its own box (#708).

    A phone's tree push holds a web view's elements, framed as accessibility
    sees them: the probe's button is 24,276 86x21 there, 36,279 61x14 in the
    DOM. Not the same frame, so the exact match above missed it, and a tap by
    label was refused as ambiguous between the two. Same label, and the web
    element's centre inside the native one, is the same element -- of the
    same type, so a container that says what a control in it says, such as a
    web view labelled with the page title its heading carries, does not hide
    the control (CodeRabbit on #715).
    """
    from server.device.web.web_content import normalise

    label = normalise(web.label)
    if not label or not web.frame:
        return False
    cx = web.frame["x"] + web.frame["width"] / 2
    cy = web.frame["y"] + web.frame["height"] / 2
    for e in native:
        f = e.frame
        if (f and e.type == web.type and normalise(e.label) == label
                and f["x"] <= cx <= f["x"] + f["width"] and f["y"] <= cy <= f["y"] + f["height"]):
            return True
    return False


class TreeMixin:
    """Reading the screen.

    A mixin of `DeviceControllerUI`; see its docstring for the attributes
    it relies on.
    """

    def _remember_screen(self, udid: str, raw: list[dict] | None) -> None:
        """Keep the screen's size from a raw tree, for reads that filter it out."""
        for item in raw or []:
            if isinstance(item, dict) and item.get("type") == "Application":
                frame = item.get("frame") or {}
                try:
                    bounds = tuple(float(frame[k]) for k in ("x", "y", "width", "height"))
                except (KeyError, TypeError, ValueError):
                    return
                if bounds[2] > 0 and bounds[3] > 0:
                    self._screen_bounds[udid] = bounds
                return

    def _get_screen_height_from_elements(self, elements: list) -> float | None:
        """Extract screen height from the Application element in the UI tree."""
        for el in elements:
            if el.type == "Application" and el.frame:
                return el.frame["height"]
        return None

    def _get_screen_width_from_elements(self, elements: list) -> float | None:
        """Extract screen width from the Application element in the UI tree."""
        for el in elements:
            if el.type == "Application" and el.frame:
                return el.frame["width"]
        return None

    #: The screen's frame changes only on rotation; a short TTL bounds how long
    #: a rotated device is judged by the old one.
    _VIEWPORT_TTL = 30.0

    async def _wda_viewport(
        self, resolved: str, elements: list[UIElement] | None = None,
    ) -> dict | None:
        """The app's frame on a WDA-served device, cached briefly.

        A frame in the read being marked wins over the cache: it is current,
        and the cache can be up to a TTL old -- across a rotation, long enough
        to judge every element against the wrong bounds.
        """
        cache = self.__dict__.setdefault("_viewport_cache", {})
        frame = next(
            (e.frame for e in elements or [] if e.type == "Application" and e.frame), None,
        )
        if frame is None:
            hit = cache.get(resolved)
            if hit and time.time() - hit[1] < self._VIEWPORT_TTL:
                return hit[0]
            # The native read, not get_ui_elements: that one marks its result
            # and would ask for the viewport again.
            app_els, _ = await self._native_ui_elements(
                resolved, False, None, None, "Application", None, None, None,
                probe_containers=False,
            )
            frame = next((e.frame for e in app_els if e.frame), None)
        if frame:
            cache[resolved] = (frame, time.time())
        return frame

    async def _mark_on_screen(self, resolved: str, elements: list[UIElement]) -> None:
        """Set `on_screen` on each element of a WDA read (F32)."""
        try:
            viewport = await self._wda_viewport(resolved, elements)
        except Exception:
            # Marking is an addition to a read; it must not fail the read.
            logger.debug("viewport lookup failed", exc_info=True)
            return
        if not viewport:
            return
        for e in elements:
            if e.frame and e.type != "Application":
                cx, cy = get_tap_point(e)
                e.on_screen = (
                    viewport["x"] <= cx < viewport["x"] + viewport["width"]
                    and viewport["y"] <= cy < viewport["y"] + viewport["height"]
                )

    def _read_depth(self, resolved: str, requested: int | None,
                    lookup: bool = False) -> int | None:
        """The WDA snapshot depth for a read made on a caller's behalf.

        The caller's own number wins. Otherwise, through WDA, the shallow
        action depth: the global default walks every cell of a long list and
        took 34.5s on an iPhone 11 (F35). Off WDA there is no depth to set --
        nor for a `lookup` the tree push serves (#664), since a depth is a
        request for WDA's read.
        """
        if requested is not None:
            return requested
        if lookup and self._device_tree_reader(resolved) is not None:
            return None
        if self._served_by_wda(resolved):
            from server.device.ios.wda_client import ACTION_SNAPSHOT_DEPTH

            return ACTION_SNAPSHOT_DEPTH
        return None

    async def _wda_reachable_only(
        self, resolved: str, matches: list[UIElement],
    ) -> tuple[list[UIElement], list[dict]]:
        """Split WDA matches into those a tap can reach and those it cannot.

        Reachable means the tap point is inside the app's frame *and* XCUITest
        calls the element hittable -- the rule bajutsu adopted after measuring
        XCUITest's own auto-scroll tap succeed 2 times in 3 near a screen edge
        (bajutsu PR #2119). Off-screen alone misses an element under the
        keyboard: measured on an iPhone 11, a tab item at y=817 under a
        keyboard spanning 595-838 was "tapped" with an `ok`, and the tap landed
        on the keyboard -- once on its Dictate key, which raised a system
        prompt over the app.

        A hittability answer that could not be had (None) does not drop the
        match: the on-screen check still applies, and refusing every tap
        because a second WDA query failed would make WDA unusable.
        """
        viewport = await self._wda_viewport(resolved)
        kept: list[UIElement] = []
        dropped: list[dict] = []
        for m in matches:
            if m.frame is None:
                kept.append(m)
                continue
            cx, cy = get_tap_point(m)
            why = None
            if viewport and not (
                viewport["x"] <= cx < viewport["x"] + viewport["width"]
                and viewport["y"] <= cy < viewport["y"] + viewport["height"]
            ):
                why = (
                    f"{m.label or m.identifier!r} is off screen at "
                    f"({cx:.0f}, {cy:.0f}); the screen is "
                    f"{viewport['width']:.0f}x{viewport['height']:.0f}"
                )
                reason = "off_screen"
            else:
                # The element's centre, not its tap point: for a switch the
                # tap point is the knob, and the lookup matches candidates by
                # the centre of their frame.
                hittable = await self.wda_client.is_hittable(
                    resolved, identifier=m.identifier, label=m.label or None,
                    center=get_center(m),
                )
                if hittable is False:
                    why = (
                        f"{m.label or m.identifier!r} is covered at "
                        f"({cx:.0f}, {cy:.0f}) -- XCUITest reports it not "
                        "hittable; the keyboard or an alert may be over it"
                    )
                    reason = "not_hittable"
            if why is None:
                kept.append(m)
            else:
                dropped.append({
                    "label": m.label, "identifier": m.identifier,
                    "x": cx, "y": cy, "reason": reason, "why": why,
                })
        return kept, dropped

    async def _deeper_query(
        self, resolved: str, shallow_depth: int | None, shallow_elapsed: float,
        *, label: str | None = None, label_contains: str | None = None,
        label_prefix: str | None = None, identifier: str | None = None,
        element_type: str | None = None,
    ) -> tuple[list[UIElement], float | None]:
        """After a miss at the shallow action depth, one bounded query at the full
        depth (#470). Returns (elements, elapsed); elapsed is None when it did
        not run.

        A query, never /source: a timed-out /source restarts the runner. It runs
        only after a quick shallow look, has its own short timeout, and is never
        re-sent -- each of those a defect the first version had (#470 review).

        A hit leaves the session at the full depth: `tap_element`'s reachability
        check re-queries the element (`is_hittable`) at the session's depth and
        must find it where it was found. The caller puts the shallow depth back
        when it is done with the element -- left at 25, the next query that sets
        no depth of its own (the sweep's Application query) walked the full tree
        (#470 review). A miss puts the shallow depth back here.
        """
        from server.device.ios.wda_client import SNAPSHOT_MAX_DEPTH

        if shallow_depth is None or shallow_depth >= SNAPSHOT_MAX_DEPTH:
            return [], None
        if shallow_elapsed >= ui_lookup.DEEPEN_MAX_SHALLOW_SECONDS:
            logger.info(
                "[WDA DIRECT] miss at snapshot_depth=%d took %.1fs; a dense screen, "
                "not looking deeper on %s", shallow_depth, shallow_elapsed, resolved[:8],
            )
            return [], None
        _DEEPEN_TRIED.set(True)
        await self.wda_client._set_snapshot_depth(resolved, SNAPSHOT_MAX_DEPTH)
        deep, elapsed = await self._wda_direct_query(
            resolved, label=label, label_contains=label_contains,
            label_prefix=label_prefix, identifier=identifier, element_type=element_type,
            timeout=DEEP_QUERY_TIMEOUT, no_resend=True,
        )
        logger.info(
            "[WDA DIRECT] miss at snapshot_depth=%d; at %d: %d result(s) in %.1fs on %s",
            shallow_depth, SNAPSHOT_MAX_DEPTH, len(deep), elapsed, resolved[:8],
        )
        if deep:
            _DEEPENED.set(SNAPSHOT_MAX_DEPTH)
            return deep, elapsed
        await self.wda_client._set_snapshot_depth(resolved, shallow_depth)
        return [], elapsed

    async def _done_with_deep_element(self, resolved: str, shallow_depth: int | None) -> None:
        """Put the shallow depth back after a deep hit has been used (#470 review)."""
        if _DEEPENED.get() is not None and shallow_depth is not None:
            await self.wda_client._set_snapshot_depth(resolved, shallow_depth)

    async def _wda_direct_query(
        self,
        udid: str,
        label: str | None = None,
        label_contains: str | None = None,
        label_prefix: str | None = None,
        identifier: str | None = None,
        element_type: str | None = None,
        timeout: float | None = None,
        no_resend: bool = False,
    ) -> tuple[list[UIElement], float]:
        """Query WDA directly for specific elements without fetching the full tree.

        Translates label/identifier/type into WDA locator strategies:
        - identifier only → 'accessibility id' (fastest, exact match)
        - label only → 'predicate string' with label ==[c] (case-insensitive)
        - label_contains → 'predicate string' with label CONTAINS[c]
        - label_prefix → 'predicate string' with label BEGINSWITH[c]
        - combined filters → 'predicate string' with AND clauses

        Returns (parsed UIElement objects, elapsed seconds). Empty list on no match or error.
        """
        def _escape(val: str) -> str:
            """Escape single quotes for NSPredicate string literals."""
            return val.replace("'", "\\'")

        # Every type that could stand for `element_type` on this backend, not
        # just its own spelling: the caller's `find_element` applies the real
        # rule afterwards, and a narrower query here would hide a `Button` from
        # a caller asking for the `RadioButton` it is on the other backend.
        # Sorted so the predicate, which is logged, is stable.
        xcui_types = (
            [f"XCUIElementType{t}" for t in related_type_names(element_type)]
            if element_type else []
        )

        any_label = label or label_contains or label_prefix

        # Choose the most efficient WDA locator strategy
        if identifier and not any_label and not xcui_types:
            # Fastest: direct accessibility id lookup
            using = "accessibility id"
            value = identifier
        else:
            # Build NSPredicate string
            clauses: list[str] = []
            if identifier:
                clauses.append(f"name == '{_escape(identifier)}'")
            if label:
                clauses.append(f"label ==[c] '{_escape(label)}'")
            elif label_contains:
                clauses.append(f"label CONTAINS[c] '{_escape(label_contains)}'")
            elif label_prefix:
                clauses.append(f"label BEGINSWITH[c] '{_escape(label_prefix)}'")
            if len(xcui_types) == 1:
                clauses.append(f"type == '{xcui_types[0]}'")
            elif xcui_types:
                listed = ", ".join(f"'{t}'" for t in xcui_types)
                clauses.append(f"type IN {{{listed}}}")

            if not clauses:
                return [], 0.0

            using = "predicate string"
            value = " AND ".join(clauses)

        logger.info("[WDA DIRECT] %s=%s on %s", using, value, udid[:8])
        start = time.perf_counter()
        # Only the deeper look sets these; an ordinary query keeps its call.
        bounded = ({"timeout": timeout, "no_resend": True} if no_resend else {})
        from server.device.ios.wda_client import QueryTimedOut
        try:
            raw = await self.wda_client.find_elements_by_query(udid, using, value, **bounded)
        except QueryTimedOut:
            _DEEP_TIMED_OUT.set(True)
            return [], time.perf_counter() - start
        elapsed = time.perf_counter() - start
        elements = parse_elements(_with_queried_identifier(raw, identifier))

        # If accessibility id returned nothing, retry with predicate string —
        # but only if the first query was fast (<2s). On dense screens, WDA
        # queries are uniformly slow so retrying just wastes time.
        if (not elements and using == "accessibility id"
                and identifier and elapsed < 2.0):
            pred_value = f"name == '{_escape(identifier)}'"
            logger.info(
                "[WDA DIRECT] retrying with predicate string=%s on %s",
                pred_value, udid[:8],
            )
            try:
                raw = await self.wda_client.find_elements_by_query(
                    udid, "predicate string", pred_value, **bounded,
                )
            except QueryTimedOut:
                _DEEP_TIMED_OUT.set(True)
                return [], time.perf_counter() - start
            elements = parse_elements(_with_queried_identifier(raw, identifier))
            if no_resend:
                # The bounded caller judges the cost from this; count the retry.
                elapsed = time.perf_counter() - start
        elif not elements and elapsed >= 2.0:
            logger.info(
                "[WDA DIRECT] skipping predicate retry "
                "(first query took %.1fs) on %s", elapsed, udid[:8],
            )

        return elements, elapsed

    # How long web elements stay usable without being re-read. Generous, because
    # correctness does not rest on it: a tap against a stale overlay is caught by
    # the probe in tap_element, so the TTL only bounds how long a page that
    # changed underneath us keeps offering elements that will then be refused.
    _WEB_OVERLAY_TTL = 60.0

    def _merge_web_overlay(
        self,
        udid: str,
        elements: list[UIElement],
        *,
        filter_label: str | None = None,
        filter_identifier: str | None = None,
        filter_type: str | None = None,
    ) -> list[UIElement]:
        """Append web elements to a native element list."""
        entry = self._web_overlay.get(udid)
        if entry is None:
            return elements
        web, stored_at = entry
        if time.time() - stored_at > self._WEB_OVERLAY_TTL:
            self._web_overlay.pop(udid, None)
            return elements

        if filter_label or filter_identifier or filter_type:
            web = find_element(web, label=filter_label, identifier=filter_identifier,
                               element_type=filter_type, prefilter=True)
        if not web:
            return elements

        # A web element whose frame the native tree already reports is the same
        # thing seen twice, and a duplicate would make tap_element ambiguous.
        seen = {frame_key(e.frame) for e in elements if e.frame}
        merged = list(elements)
        for element in web:
            key = frame_key(element.frame)
            if key is None or key in seen or _natively_there(element, elements):
                continue
            seen.add(key)
            merged.append(element)
        return merged

    def _store_web_overlay(self, udid: str, web_elements: list[dict]) -> None:
        """Keep web content addressable by later UI reads."""
        parsed: list[UIElement] = []
        for element in web_elements:
            attrs = {
                key: str(value)
                for key, value in (
                    ("source", element.get("source")),
                    ("dom_id", element.get("dom_id")),
                    ("page_id", element.get("page_id")),
                    ("href", element.get("href")),
                    ("tag", element.get("tag")),
                )
                if value is not None
            }
            parsed.append(UIElement(
                type=element.get("type") or "Other",
                label=element.get("AXLabel") or "",
                # Carried, not dropped: clear_text sizes its work from the
                # value, and a web field reporting None reads as already empty.
                value=element.get("value"),
                # A DOM id is not an accessibility identifier and must not
                # masquerade as one: it never appears in the native tree, so
                # letting it match `identifier=` would make a web-only lookup
                # look like an ordinary one.
                identifier=None,
                frame=element.get("frame"),
                enabled=True,
                extra_attrs=attrs or None,
            ))
        if parsed:
            self._web_overlay[udid] = (parsed, time.time())
        else:
            self._web_overlay.pop(udid, None)

    @staticmethod
    def _encloses(outer: dict | None, inner: dict | None) -> bool:
        """Whether `outer` strictly contains `inner`.

        Strictly: two frames of the same size say nothing about nesting, and
        accepting them would let an element swapped in at the same coordinates
        pass as the one that used to be there -- which is the staleness this
        check exists to catch.
        """
        if not outer or not inner:
            return False
        outer_area = outer.get("width", 0) * outer.get("height", 0)
        inner_area = inner.get("width", 0) * inner.get("height", 0)
        if outer_area <= inner_area:
            return False
        return (
            outer.get("x", 0) <= inner.get("x", 0)
            and outer.get("y", 0) <= inner.get("y", 0)
            and outer.get("x", 0) + outer.get("width", 0)
            >= inner.get("x", 0) + inner.get("width", 0)
            and outer.get("y", 0) + outer.get("height", 0)
            >= inner.get("y", 0) + inner.get("height", 0)
        )

    async def _web_element_still_there(self, udid: str, element: UIElement) -> bool:
        """One probe, before tapping something the tree cannot see.

        The overlay records where a page's elements were when it was read. If the
        page has scrolled, navigated or been covered since, those coordinates now
        belong to something else -- and a tap would land on it silently. Paying
        ~93ms to be told otherwise is the difference between a wrong action and
        an honest error.
        """
        from server.device.web.web_content import _texts_correspond, normalise
        from server.device.web.web_probing import hit_contains

        frame = element.frame or {}
        x = frame.get("x", 0) + frame.get("width", 0) / 2
        y = frame.get("y", 0) + frame.get("height", 0) / 2
        # The push's hit-test on a phone it reads (#708): there the UI backend
        # is WDA, which has no point lookup, and every web tap read as stale.
        reader = self._device_tree_reader(udid) or self._ui_backend(udid)
        try:
            hit = await reader.describe_point(udid, x, y)
        except Exception:
            logger.debug("web element verification probe failed", exc_info=True)
            return False
        if not hit or not hit_contains(hit.get("frame"), x, y):
            return False
        label = normalise(hit.get("AXLabel"))
        # An unlabelled control (an icon-only button) cannot be confirmed by
        # text; landing inside the expected frame is all the evidence there is.
        if not element.label:
            return True
        if _texts_correspond(label, normalise(element.label)):
            return True
        # Accessibility flattens nesting the DOM keeps: an emoji <span> inside a
        # link is reported as the link, and a form control is named by its
        # <label>. When the element answering encloses the one asked for, a tap
        # here still activates what the caller meant, so the differing name is
        # not evidence of staleness.
        return self._encloses(hit.get("frame"), frame)

    async def get_ui_elements(
        self,
        udid: str | None = None,
        use_cache: bool = True,
        filter_label: str | None = None,
        filter_identifier: str | None = None,
        filter_type: str | None = None,
        snapshot_depth: int | None = None,
        source_timeout: float | None = None,
        mode: str | None = None,
        probe_containers: bool = True,
        deepen_on_miss: bool = False,
        whole_screen: bool = False,
        lookup: bool = False,
        web_pages: bool = False,
    ) -> tuple[list[UIElement], str]:
        """Native UI elements, plus any web content read by get_web_content.

        `whole_screen` marks a read made to show a caller the screen --
        `get_ui_tree`, `get_screen_summary` -- and `lookup` one made to find an
        element for `tap_element`, `wait_for_element` or `get_element_state`.
        A physical iPhone may serve either from its tree push (#664), unless
        the caller named a WDA depth. Every other read an action makes leaves
        both False and stays with WDA.

        The merge happens here rather than in the cache so every consumer --
        tap_element, screen summaries, landmark matching, annotated screenshots
        -- sees web elements, while the cached tree stays purely native.
        """
        elements, resolved = await self._native_ui_elements(
            udid, use_cache, filter_label, filter_identifier, filter_type,
            snapshot_depth, source_timeout, mode,
            probe_containers=probe_containers, deepen_on_miss=deepen_on_miss,
            whole_screen=whole_screen, lookup=lookup, web_pages=web_pages,
        )
        # Not on a CoreDevice read: the push holds only what is on screen, and
        # marking asks WDA for the viewport, which would start it for nothing.
        if (self._served_by_wda(resolved)
                and _READ_BY.get() != self.coredevice_ax.TOOL_NAME):
            await self._mark_on_screen(resolved, elements)
        return self._merge_web_overlay(
            resolved, elements,
            filter_label=filter_label, filter_identifier=filter_identifier,
            filter_type=filter_type,
        ), resolved

    async def _native_ui_elements(
        self,
        udid: str | None = None,
        use_cache: bool = True,
        filter_label: str | None = None,
        filter_identifier: str | None = None,
        filter_type: str | None = None,
        snapshot_depth: int | None = None,
        source_timeout: float | None = None,
        mode: str | None = None,
        probe_containers: bool = True,
        deepen_on_miss: bool = False,
        whole_screen: bool = False,
        lookup: bool = False,
        web_pages: bool = False,
    ) -> tuple[list[UIElement], str]:
        """Get UI accessibility elements with TTL-based caching and optional filtering.

        `deepen_on_miss`: through WDA, when a filtered query at the shallow action
        depth finds nothing, query once more at the full depth before falling
        back (#470). For reads whose depth the caller did not choose.

        Returns (elements, resolved_udid).
        Requires idb to be installed.

        Args:
            udid: Device UDID (auto-resolves if None)
            use_cache: If False, bypass cache and force fresh fetch (default True)
            filter_label: Only parse elements with this label (performance optimization)
            filter_identifier: Only parse elements with this identifier (performance optimization)
            filter_type: Only parse elements with this type (performance optimization)

        Performance note: Filters are applied during parsing, not after. On screens with
        hundreds of elements (e.g., map with 400+ pins), this can be 100x faster than
        parsing everything and filtering afterwards.

        Cache TTL: 300ms (configurable via self._cache_ttl)
        Cache is invalidated on mutation operations (tap, swipe, type, launch).
        Filtered results are NOT cached (only full tree is cached).
        """
        has_filters = filter_label or filter_identifier or filter_type

        resolved = await self.resolve_udid(udid)
        now = time.time()
        # Cleared first, so a cache hit or a backend that never probes reads as
        # nothing skipped, not as an earlier read's count (#196).
        SKIPPED_CONTAINERS.set(None)
        FILL_REPORT.set(None)
        WEB_REPORT.set(None)

        # Bypass cache when snapshot_depth is provided (different depth = different tree shape)
        if snapshot_depth is not None:
            use_cache = False
        # Asked for the web pass (#817): a cached tree may be one made without it.
        if web_pages:
            use_cache = False

        # Check cache (unless explicitly bypassed)
        # Strategy: Use cached full tree, then filter in memory (fast)
        # What a pushed tree may answer (#664): a whole-screen read, or a
        # lookup -- which filters it by its own rule, since its rows carry
        # merged labels. Any other read an action makes, or a flat one, would
        # match differently from the WDA read it stands in for, and stays
        # with WDA (CodeRabbit on #668).
        pushable = mode is None and ((whole_screen and not has_filters) or lookup)
        cached_by = self._ui_cache_backend.get(resolved)
        if (use_cache and resolved in self._ui_cache
                and not (cached_by == self.coredevice_ax.TOOL_NAME and not pushable)):
            cached_elements, cached_time = self._ui_cache[resolved]
            age = now - cached_time
            if age < self._cache_ttl:
                self._cache_hits += 1
                # A hit reports the backend that made the tree, not whichever
                # read happened last.
                if cached_by:
                    self._last_read_backend[resolved] = cached_by
                _READ_BY.set(cached_by)
                FILL_REPORT.set(self._ui_cache_fill.get(resolved))
                WEB_REPORT.set(self._ui_cache_web.get(resolved))
                if unfilled := fill_incomplete_note(FILL_REPORT.get()):
                    _READ_NOTE.set(_joined(_READ_NOTE.get(), unfilled))

                # If filters provided, apply them to cached elements (in-memory filtering is fast)
                if has_filters:
                    filtered = find_element(cached_elements, label=filter_label,
                                          identifier=filter_identifier, element_type=filter_type,
                                          prefilter=True,
                                          merged_labels=cached_by == self.coredevice_ax.TOOL_NAME)
                    return filtered, resolved

                return cached_elements, resolved

        # The tree push serves only the reads asked for by name, `whole_screen`
        # and `lookup`: inferring them from "no filter" let the text actions'
        # target lookups through (CodeRabbit on #668). A WDA depth or flat mode
        # is a request for WDA's own read.
        reader = (self._device_tree_reader(resolved)
                  if pushable and snapshot_depth is None else None)

        # The push is read first, ahead of WDA's filtered query, so a read it
        # cannot make takes the path any WDA lookup takes -- the filtered
        # query and its deeper look on a miss -- not a /source after it that
        # never looks deeper (CodeRabbit on #672).
        pushed_raw = None
        bare: BareAppTree | None = None
        if reader is not None:
            self._last_read_backend[resolved] = reader.TOOL_NAME
            if overruled := self._wda_overruled():
                _READ_NOTE.set(
                    "iPhone control is set to WDA, but WebDriverAgent cannot run "
                    f"here ({overruled}), so this device is read without it. "
                    "`quern set-device-reader no-wda` makes that the setting.")
            failed: DeviceError | None = None
            notes = coredevice_ax.collect_notes()
            try:
                pushed_raw = await reader.describe_all(
                    resolved, snapshot_depth=None,
                    source_timeout=source_timeout, probe=probe_containers,
                )
            except DeviceError as caught:
                failed = caught
            # The push may have recovered the phone's accessibility daemon on
            # its own (#734): said on this answer, whether the read then
            # answered, fell back or failed -- added to any note already
            # there, never over it.
            said = " ".join(notes)
            if said and failed is None:
                _READ_NOTE.set(_joined(_READ_NOTE.get(), said))
            if isinstance(failed, (TurnNotTaken, ScreenTooBusy)):
                # Busy, not broken: the deadline ran out while another read of
                # this phone had its turn, or while the phone was still
                # describing a screen too big to finish in time. Read through
                # WDA, the first started WDA beside a healthy push for every
                # short read queued behind a long one -- the overlap #734
                # removed (review on #736) -- and the second started a WDA
                # that could not read the screen either, then looped
                # restarting it (#769).
                if said:
                    failed.args = (f"{failed} {said}",)
                raise failed
            if isinstance(failed, NoTunnelError):
                # No tunnel to the phone: WDA is reached through that tunnel
                # too, so falling back started a runner on the phone that
                # could not be reached, and answered "did not become
                # responsive" 9 s later instead of this.
                logger.warning("[coredevice] read of %s failed, not using WDA: %s",
                               resolved[:8], failed)
                if said:
                    failed.args = (f"{failed} {said}",)
                raise failed
            # A read the push cannot make is made through WDA, and `backend`
            # on the answer says which one served it -- where there is a WDA.
            # Where there is none (no Xcode, or none built), the answer says so
            # instead, and the device stays on the push (#664).
            no_wda = await self._no_wda_fallback(resolved) if failed is not None else None
            if failed is not None and no_wda is not None:
                if isinstance(failed, AppExitedDuringRead) and not lookup:
                    # Restarts said after the follow-up read too, which may make
                    # one of its own: it fills the same list (CodeRabbit on #735).
                    try:
                        pushed_raw = await self._push_after_a_crash(
                            reader, resolved, failed, no_wda, source_timeout,
                            probe_containers)
                    except DeviceError as again:
                        if notes:
                            again.args = (f"{again} {' '.join(notes)}",)
                        raise
                    if notes:
                        _READ_NOTE.set(_joined(_READ_NOTE.get(), " ".join(notes)))
                else:
                    if isinstance(failed, AppExitedDuringRead):
                        self._record_push_crash(resolved, failed.app)
                    message = (
                        f"{failed}. " + ("Nothing was looked up: the screen this lookup "
                                         "was for is gone. "
                                         if isinstance(failed, AppExitedDuringRead) else "")
                        + "There is no WebDriverAgent to read it through instead: "
                        f"{no_wda}. This device stays on the accessibility push; "
                        "read the screen again." + (f" {said}" if said else ""))
                    # A WDA stopped on purpose or busy keeps its own type, so
                    # its status (400, 503) survives the push's context
                    # (CodeRabbit on #773).
                    # Typed by the reason given: no-WDA mode only when that
                    # is what this says, not on a Mac with no WDA at all.
                    refusal = self.wda_client.auto_start_refusal(
                        resolved, message,
                        mode=no_wda == self.wda_client.no_auto_start_reason(resolved))
                    if refusal is not None:
                        raise refusal from failed
                    raise DeviceError(message, tool=self.coredevice_ax.TOOL_NAME) from failed
            elif failed is not None:
                e = failed
                logger.warning("[coredevice] read of %s failed, using WDA: %s",
                               resolved[:8], e)
                if isinstance(e, AppExitedDuringRead):
                    # Said on the answer, not only in the log: the screen the
                    # caller sees next is the one the crash left (#669).
                    self._record_push_crash(resolved, e.app)
                    if lookup:
                        # Not looked up on what the crash left: on SpringBoard
                        # a tap by label tapped an icon, and not_exists passed,
                        # each answering ok (#664 phase 2b review).
                        raise DeviceError(
                            f"{e}. Nothing was looked up: the screen this lookup was "
                            "for is gone. This device's screens will be read through "
                            "WDA until the server restarts; read the screen again "
                            "before acting." + (f" {said}" if said else ""),
                            tool=self.coredevice_ax.TOOL_NAME) from e
                    _READ_NOTE.set(
                        f"{e}. This read is WDA's, and this device's screens will be "
                        "read through WDA until the server restarts.")
                if isinstance(e, BareAppTree):
                    # Not a screen with nothing on it: WDA reads it instead,
                    # and the answer says why (#664).
                    bare = e
                    _READ_NOTE.set(f"{e}. This read is WDA's.")
                elif not isinstance(e, AppExitedDuringRead):
                    # Any other failure too (#734): a read WDA served, and a
                    # WDA it may have started, were said only in the log, so
                    # the answer looked like the push's with `backend` changed.
                    _READ_NOTE.set(
                        f"The accessibility push could not read this screen: {e}. "
                        "This read is WDA's.")
                if said:
                    _READ_NOTE.set(_joined(_READ_NOTE.get(), said))
                reader = None
                if lookup and snapshot_depth is None:
                    # A lookup asked for no depth because the push needs none;
                    # through WDA it takes the action depth, never the full
                    # walk that took 34.5 s on an iPhone 11 (F35).
                    snapshot_depth = self._read_depth(resolved, None)
                    use_cache = False

        # WDA direct query: physical device + filters + cache miss → query directly
        if has_filters and reader is None and self._served_by_wda(resolved):
            # Recorded here too: this path returns before the general one
            # below, so `backend` went on naming whatever served the last full
            # read -- `sim-bridge` on a simulator just put in WDA mode (#336).
            self._last_read_backend[resolved] = self.wda_client.TOOL_NAME
            _READ_BY.set(self.wda_client.TOOL_NAME)
            try:
                if snapshot_depth is not None:
                    # WDA's depth is a session setting: queries honour it too,
                    # and a deep one makes a query on a long list as slow as
                    # /source. Setting it is where a WDA that is not there
                    # fails, so it is inside what names the bare tree.
                    await self.wda_client._set_snapshot_depth(resolved, snapshot_depth)
                elements, query_elapsed = await self._wda_direct_query(
                    resolved, label=filter_label,
                    identifier=filter_identifier, element_type=filter_type,
                )
            except DeviceError as e:
                if bare is None:
                    raise
                raise _bare_and_wda_failed(bare, e) from e
            if elements:
                return elements, resolved
            if deepen_on_miss:
                deep, deep_elapsed = await self._deeper_query(
                    resolved, snapshot_depth, query_elapsed,
                    label=filter_label, identifier=filter_identifier,
                    element_type=filter_type,
                )
                if deep:
                    return deep, resolved
                slow = deep_elapsed is not None and deep_elapsed > ui_lookup.SLOW_DEEP_MISS_SECONDS
                if slow or _DEEP_TIMED_OUT.get():
                    # A slow deep miss is a dense screen like a slow shallow
                    # one: no /source behind a runner still walking (#470 review).
                    return [], resolved
            # Direct query found nothing. If the query was slow (>3s), the screen
            # is too dense for any WDA query to work — skip /source to avoid a
            # 30s+ cascade of timeouts and WDA restarts.
            if query_elapsed > 3.0:
                logger.warning(
                    "[WDA DIRECT] query took %.1fs with 0 results "
                    "on %s — skipping /source fallback",
                    query_elapsed, resolved[:8],
                )
                return [], resolved
            logger.info(
                "[WDA DIRECT FALLBACK] No results for id=%s "
                "label=%s, trying /source",
                filter_identifier, filter_label,
            )

        # Cache miss or bypassed - fetch from idb
        self._cache_misses += 1

        # Wake Android screen before fetching UI tree (reliable via ADB)
        if self._is_android(resolved):
            await self._ensure_android_screen_on(resolved)

        backend = reader or self._ui_backend(resolved)
        # Recorded at the one moment it is authoritative: the read's own
        # selection. Capturing it before the call is stale if the periodic
        # refresh flips `_sim_bridge_ok` in between, and recomputing it when
        # the error is built is stale the other way. Only the read knows.
        self._last_read_backend[resolved] = getattr(
            backend, "TOOL_NAME", "unknown",
        )
        if pushed_raw is not None:
            raw = pushed_raw
        elif (mode == "flat" and hasattr(backend, "describe_all_flat")
              # sim-bridge's flat read is its nested one, which alone takes
              # the page search: a lookup's forced look must not lose it to
              # the flat path (CodeRabbit on #854).
              and not (web_pages and backend is self.sim_bridge)):
            raw = await backend.describe_all_flat(
                resolved, snapshot_depth=snapshot_depth,
                source_timeout=source_timeout,
            )
            use_cache = False  # flat mode returns different elements
        else:
            # Only sim-bridge adds web pages (#817); no other backend takes it.
            web = {"web_pages": True} if web_pages and backend is self.sim_bridge else {}
            try:
                raw = await backend.describe_all(
                    resolved, snapshot_depth=snapshot_depth,
                    source_timeout=source_timeout, probe=probe_containers, **web,
                )
            except DeviceError as e:
                if bare is None:
                    raise
                raise _bare_and_wda_failed(bare, e) from e

        # Who made it, after any fallback: a lookup's matches are read by it.
        pushed = reader is not None and backend is reader
        _READ_BY.set(getattr(backend, "TOOL_NAME", "unknown"))
        # A fill that stopped early changes what a miss means (#817), so it is
        # said on the answer, not only in the report.
        if unfilled := fill_incomplete_note(FILL_REPORT.get()):
            _READ_NOTE.set(_joined(_READ_NOTE.get(), unfilled))
        self._remember_screen(resolved, raw)
        # The app on screen, by name, whichever backend read it: what decides
        # whether the next whole-screen read may use the push (#669).
        if raw and isinstance(raw[0], dict) and raw[0].get("type") == "Application":
            self._last_app[resolved] = raw[0].get("AXLabel") or ""

        # Parse strategy:
        # - If filters AND will cache: parse full tree (for cache), then filter in memory
        # - If filters but won't cache (bypass): parse with filters to save time
        # - If no filters: parse full tree

        if has_filters and not use_cache and not pushed:
            # Bypassing cache - use filtered parsing for speed. Not for a pushed
            # tree, whose labels are matched by their own rule below.
            elements = parse_elements(raw, filter_label, filter_identifier, filter_type)
        else:
            # Parse full tree for caching
            elements = parse_elements(raw)

            # Stamped when the read COMPLETED, not when it started.
            #
            # `now` is taken at function entry, and describe_all takes ~1.8s on
            # a simulator — so entries stamped with it were born 1.8s old and
            # could never satisfy the 300ms TTL. The cache was effectively dead
            # on this path: a not-found did two full reads back to back, the
            # second of them for screen context, both ~1.8s.
            # Only a fully probed tree goes in. The key is the udid alone, so
            # an entry cannot say that probing was skipped -- and the sweep
            # reads with probe_containers=False, which omits the tab-bar and
            # nav-bar children only probing reveals. Storing that tree served
            # it to the next caller that asked for probing, inside the 300ms
            # TTL: tap_element builds screen context immediately after
            # scroll_to_element returns, which is exactly that window.
            # A read that skipped no container is the probed tree too (#196),
            # so it may go in; one that skipped some, or whose backend cannot
            # say, may not.
            if probe_containers or SKIPPED_CONTAINERS.get() == 0:
                self._ui_cache[resolved] = (elements, time.time())
                # This read's own backend: `_last_read_backend` is shared, and a
                # concurrent WDA lookup can rewrite it while this read awaits.
                self._ui_cache_backend[resolved] = getattr(backend, "TOOL_NAME", "unknown")
                if (report := FILL_REPORT.get()) is not None:
                    self._ui_cache_fill[resolved] = report
                else:
                    self._ui_cache_fill.pop(resolved, None)
                if (report := WEB_REPORT.get()) is not None:
                    self._ui_cache_web[resolved] = report
                else:
                    self._ui_cache_web.pop(resolved, None)

            # Apply filters in memory if needed
            if has_filters:
                elements = find_element(elements, label=filter_label,
                                      identifier=filter_identifier, element_type=filter_type,
                                      prefilter=True, merged_labels=pushed)

        return elements, resolved

    async def get_ui_elements_children_of(
        self,
        children_of: str,
        udid: str | None = None,
        snapshot_depth: int | None = None,
    ) -> tuple[list[UIElement], str]:
        """Get UI elements scoped to children of a specific parent.

        Uses the nested idb tree to find the parent by identifier or label,
        then returns its flattened descendants as parsed UIElements.
        """
        resolved = await self.resolve_udid(udid)
        # On a phone the accessibility push serves, from the push (#780), which
        # is flat: the elements inside the parent's frame, said on the answer.
        # Through WDA this read started WDA on every such phone, and the MCP's
        # own instructions recommend it.
        if snapshot_depth is None and self._device_tree_reader(resolved) is not None:
            elements, resolved = await self.get_ui_elements(resolved, whole_screen=True)
            if self._last_read_backend.get(resolved) == self.coredevice_ax.TOOL_NAME:
                _READ_NOTE.set(_joined(_READ_NOTE.get(), PUSHED_CHILDREN_NOTE))
                return children_by_frame(elements, children_of), resolved
        # Selected once and recorded, the same way `get_ui_elements` does it.
        # This was the one read path that did neither, so `get_ui_tree`
        # with `children_of` reported whichever backend an *earlier* read
        # had used -- the stale answer this whole change exists to remove,
        # surviving on the one route nobody looked at.
        backend = self._ui_backend(resolved)
        self._last_read_backend[resolved] = getattr(
            backend, "TOOL_NAME", "unknown",
        )
        nested = await backend.describe_all_nested(
            resolved, snapshot_depth=snapshot_depth,
        )
        child_dicts = find_children_of(
            nested, parent_identifier=children_of,
            parent_label=children_of,
        )
        elements = parse_elements(child_dicts)
        return elements, resolved

    async def get_screen_summary(
        self,
        max_elements: int = 20,
        udid: str | None = None,
        snapshot_depth: int | None = None,
        strategy: str | None = None,
        source_timeout: float | None = None,
        mode: str | None = None,
        whole_screen: bool = False,
    ) -> tuple[dict, list, str]:
        """Generate an LLM-optimized screen summary.

        Returns (summary_dict, elements, resolved_udid).

        Args:
            max_elements: Maximum interactive elements to include (0 = unlimited)
            udid: Device UDID (auto-resolves if omitted)
            snapshot_depth: WDA accessibility tree depth (1-50, physical devices only)
            strategy: 'skeleton' to skip /source timeout on complex screens (physical only)
            source_timeout: Override WDA /source timeout in seconds (physical devices only)
            mode: 'flat' to use flat idb output (for custom companion). Default uses nested.
        """
        resolved = await self.resolve_udid(udid)
        asked_for_skeleton = strategy == "skeleton" and self._served_by_wda(resolved)
        if asked_for_skeleton:
            self._last_read_backend[resolved] = self.wda_client.TOOL_NAME
            raw = await self.wda_client.build_screen_skeleton(resolved)
            elements = parse_elements(raw)
        else:
            elements, resolved = await self.get_ui_elements(
                udid, snapshot_depth=snapshot_depth,
                source_timeout=source_timeout,
                mode=mode, whole_screen=whole_screen,
            )
        platform = "android" if self._is_android(resolved) else "ios"
        unit, keyboard = (await self.u2.screen_facts(resolved)
                          if platform == "android" else (None, None))
        origins = self._system_origins(elements, platform, keyboard)
        summary = generate_screen_summary(elements, max_elements=max_elements,
                                          origins=origins)
        self._note_system_ui(summary, elements, platform, origins, keyboard)
        # Which backend produced this. Cheap, and the first thing anyone
        # investigating unexpected UI behaviour wants to know -- see
        # `backend_that_served`.
        summary["backend"] = self.backend_that_served(resolved)
        if note := self.read_note():
            summary["warning"] = note

        # A tree read that timed out falls back to a container skeleton,
        # which is often empty -- and an empty result is exactly what a blank
        # screen returns. Saying so here is the difference between "this
        # screen has nothing on it" and "we did not manage to read it", which
        # #170 spent a long session failing to tell apart. The log line was
        # already there; a caller driving this over MCP never sees the log.
        # Read off the backend that did the work rather than re-deciding --
        # `_last_read_backend` exists at the top of this file for the same
        # reason (#186). Skipped entirely for a skeleton the caller asked
        # for: that read never touches `/source`, so a note left by an
        # earlier timeout would still be sitting there and would tell them
        # their deliberate choice had timed out. The agent guide recommends
        # `strategy: "skeleton"` for exactly the dense screens that produce
        # these timeouts, so it is the likely sequence rather than a corner.
        # And not after a tree push: WDA's record of an earlier `/source`
        # timeout says nothing about a read WDA did not make (CodeRabbit on
        # #668), while `_ui_backend` still names WDA for the actions.
        pushed = summary["backend"] == self.coredevice_ax.TOOL_NAME
        backend = None if asked_for_skeleton or pushed else self._ui_backend(resolved)
        timed_out = getattr(backend, "source_timed_out", None)
        seconds = timed_out(resolved) if callable(timed_out) else None
        if seconds is not None:
            summary["source_timed_out"] = True
            summary["degraded"] = (
                f"The accessibility tree read timed out after {seconds:.1f}s, so "
                "this is a partial fallback rather than the screen. Element "
                "counts are not trustworthy. Retry with a larger "
                "source_timeout."
            )
        elif not asked_for_skeleton:
            self._note_accessibility(summary, elements, platform, unit, keyboard, origins)

        return summary, elements, resolved

    @staticmethod
    def _system_origins(elements: list, platform: str,
                        keyboard: str | None) -> dict[int, str]:
        """Which elements are the system's, not the app's (#815). Advice,
        never the reason a read fails: a detector that raises marks nothing."""
        from server.device import system_ui

        try:
            return system_ui.origins(elements, platform, keyboard)
        except Exception:  # noqa: BLE001 -- advice, never the reason a read fails
            logger.debug("telling the system's elements apart failed", exc_info=True)
            return {}

    @staticmethod
    def _note_system_ui(summary: dict, elements: list, platform: str,
                        origins: dict[int, str], keyboard: str | None) -> None:
        """Say on the summary what of the system's is on the screen: the
        keyboard, a system alert, SpringBoard in front (#815)."""
        from server.device import system_ui

        try:
            found = system_ui.describe(elements, platform, origins, keyboard)
        except Exception:  # noqa: BLE001 -- advice, never the reason a read fails
            logger.debug("describing the system's elements failed", exc_info=True)
            return
        if found:
            summary["system_ui"] = found
            summary["summary"] = f"{summary['summary']} {found['note']}"

    @staticmethod
    def _note_accessibility(summary: dict, elements: list, platform: str,
                            unit: float | None, keyboard: str | None,
                            origins: dict[int, str]) -> None:
        """Unnamed controls and small touch targets on the screen read (#812).
        Not on a partial read: a skeleton or a timed-out fallback is not the
        screen. A check that fails is left out, never a failed read. The
        system's elements are left out, as the summary marks them."""
        from server.device.a11y_check import check

        try:
            if platform == "android":
                found = check(elements, "android", unit, keyboard_package=keyboard,
                              origins=origins)
            else:
                found = check(elements, "ios", origins=origins)
        except Exception:  # noqa: BLE001 -- advice, never the reason a read fails
            logger.debug("accessibility check failed", exc_info=True)
            return
        if found:
            summary["accessibility"] = found
