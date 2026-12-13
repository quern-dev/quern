"""Looking an element up, and waiting for one.

`get_element` and `wait_for_element`, and what a miss reports: the screen
it was on, the web pages that may hold the target, and where to scroll.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TypedDict, Unpack

from server.device.probing import (
    SKIPPED_CONTAINERS,
    WEB_REPORT,
)
from server.device.ui import lookup as ui_lookup
from server.device.ui.lookup import (
    _DEEP_TIMED_OUT,
    _DEEPEN_TRIED,
    _DEEPENED,
    _READ_BY,
    PUSHED_ABSENT_NOTE,
    PUSHED_MISS_DETAIL,
    WEB_CUT_SHORT_MISS_NOTE,
    WEB_CUT_SHORT_NOTE,
    _begin_lookup,
    _build_screen_context,
    _deepen_allowed,
    _depth_detail,
    _effective_filter_label,
    _note_deepened,
    _note_equivalence,
    _note_merged_label,
    screen_not_ready,
)
from server.device.ui.web_pages import (
    _web_content_hint,
)
from server.device.ui_elements import (
    find_element,
)
from server.models import (
    DeviceError,
    DeviceType,
    UIElement,
    WaitCondition,
)


class _ReadOptions(TypedDict, total=False):
    """The `get_ui_elements` options a lookup's read passes on to
    `_web_pages_on_miss`, which makes the same read again."""

    use_cache: bool
    filter_label: str | None
    filter_identifier: str | None
    filter_type: str | None
    snapshot_depth: int | None
    source_timeout: float | None
    mode: str | None
    whole_screen: bool


#: Logged under controller_ui's name, as before these methods moved here.
logger = logging.getLogger("server.device.controller_ui")


class WaitMixin:
    """Looking an element up, and waiting for one.

    A mixin of `DeviceControllerUI`; see its docstring for the attributes
    it relies on.
    """

    async def _all_elements_for_context(
        self,
        resolved: str,
        elements: list[UIElement],
        filter_label: str | None,
        identifier: str | None,
        element_type: str | None,
        snapshot_depth: int | None = None,
        pushed: bool = False,
    ) -> tuple[list[UIElement], bool]:
        """The whole screen, for identification and for not-found context.

        `pushed`: the lookup was read from the tree push (#664), which reads
        and caches the whole screen, so the context is that same tree -- not a
        second read through WDA, which cost a WDA call per miss and rewrote
        which reader the answer names.

        `elements` may have been read under filters, and a filtered read is not
        cached -- so it holds only what matched and cannot answer "which screen
        is this". Falls back to the filtered list rather than failing: partial
        context beats none, and this is never the thing the caller asked for.

        Returns `(elements, complete)`. The flag is reported rather than
        inferred from whether the list came back unchanged: the no-filter path
        legitimately returns the caller's own list, and a mocked
        `get_ui_elements` returns the same object for both reads, so identity
        says nothing about whether the read worked. A caller identifying a
        screen needs "no screen matched" and "quern could not look" to be
        different answers.
        """
        if not (filter_label or identifier or element_type):
            return elements, True
        try:
            full, _ = await self.get_ui_elements(
                resolved, snapshot_depth=None if pushed else snapshot_depth, lookup=pushed)
        except Exception:
            logger.debug("full-tree read for screen context failed", exc_info=True)
            return elements, False
        return full, True

    async def _identify_for_miss(self, udid: str, elements: list[UIElement]) -> dict:
        """Which screen this is, for a response that reports a miss.

        `tap_element` finding nothing and `wait_for_element` timing out are the
        two responses where a caller most needs to know where it actually is --
        an action that succeeded implies you are roughly where you meant to be;
        a miss is exactly when you are lost. Both returned a screen context
        without identification while the success paths gained it, so one
        endpoint answered in two shapes and no caller could tell "nothing
        matched" from "this path does not ask" (#288).

        A callable injected by `main.py`, like `_scrollable_lookup` beside it
        and for the same reason: the controller has no business knowing what a
        `LandmarkRegistry` is. Absent -- as in every unit test that builds its
        own controller -- this adds nothing, which is also what happens when no
        landmarks are loaded.

        Costs no *UI tree* read. Both call sites already hold the full element
        list; the comment at the not-found path says it is fetched precisely so
        identification needs none of its own.

        It can cost one Web Inspector round trip: when a loaded landmark names
        `web_url_contains`, `identify_for_context` fetches the page listing
        through the callable passed here. That is the same rule the action
        responses follow, and it is never paid by a knowledge base without URL
        landmarks -- but "costs no device read" was wrong as written.
        """
        lookup = getattr(self, "_identify_lookup", None)
        if lookup is None:
            return {}
        try:
            return await lookup(elements, lambda: self.web_page_urls(udid))
        except Exception:
            # A knowledge base that cannot answer must not turn a reported miss
            # into a failed call. The identification is an addition; the miss
            # report is the answer the caller asked for.
            logger.debug("identification for a miss failed", exc_info=True)
            return {}

    def _scrollable_hint(
        self, elements: list[UIElement],
    ) -> tuple[bool | None, str | None, str, list[str] | None]:
        """What the knowledge base says about this screen, if anything.

        `(None, None)` whenever nobody has said -- no registry attached, none
        loaded, the screen unrecognised, or recognised and silent on the
        question. Every one of those means the same thing to the caller, so
        they are not distinguished here.

        A callable, injected by `main.py`, rather than the registry itself.
        The controller has no business knowing what a `LandmarkRegistry` is --
        it needs one question answered, and depending on the shape of the
        answer rather than on the class that produces it keeps the knowledge
        base at the layer that owns it. It also makes this trivially fakeable,
        which matters because the real one needs a loaded knowledge base.

        Absent -- as in every unit test that builds its own controller -- the
        tap behaves as though nothing were recorded.
        """
        lookup = getattr(self, "_scrollable_lookup", None)
        if lookup is None:
            return None, None, "no_knowledge", None
        try:
            hint = lookup(elements)
        except Exception:
            # A knowledge base that cannot answer must not break a tap. The
            # answer it would have given is an optimisation; the tap is not.
            logger.debug("scrollable lookup failed", exc_info=True)
            return None, None, "lookup_failed", None
        return hint.scrollable, hint.screen, hint.reason, hint.candidates

    async def get_element(
        self,
        label: str | None = None,
        label_contains: str | None = None,
        label_prefix: str | None = None,
        identifier: str | None = None,
        element_type: str | None = None,
        udid: str | None = None,
        source_timeout: float | None = None,
        snapshot_depth: int | None = None,
        deepen: bool = True,
    ) -> tuple[dict, str]:
        """Get a single element's state without fetching the entire UI tree.

        Returns (element_dict, resolved_udid).
        Element dict includes match_count if multiple matches found.

        Raises:
            DeviceError if no matches or validation fails.
        """
        any_label = label or label_contains or label_prefix
        if not any_label and not identifier and not element_type:
            raise DeviceError(
                "At least one of label, identifier, or element_type is required",
                tool="quern",
            )

        # Captured before the read, not when the error is built. `_sim_bridge_ok`
        # is flipped by the periodic refresh and by `/tools`, so a read that went
        # through sim-bridge can report its no-match as `[idb]` if the flag moved
        # while `describe_all()` was awaiting. The refresh does not reroute the
        # in-flight read or change its result -- only the label, which is the one
        # thing this change exists to get right.
        backend = self._backend_name(udid)
        resolved = await self.resolve_udid(udid)
        shallow = self._read_depth(resolved, snapshot_depth, lookup=True)
        # Here, not only in the deeper look's branch: the 404 below reports
        # whether that look ran, and must not read an earlier lookup's answer.
        _begin_lookup()
        elements, resolved = await self.get_ui_elements(
            resolved, source_timeout=source_timeout, snapshot_depth=shallow,
            lookup=True,
        )
        pushed = _READ_BY.get() == self.coredevice_ax.TOOL_NAME
        if not pushed and shallow is None:
            # The push could not be read and WDA was, at the action depth: its
            # depth steps below need that number, never None.
            shallow = self._read_depth(resolved, snapshot_depth)
        matches = find_element(
            elements, label=label, label_contains=label_contains,
            label_prefix=label_prefix, identifier=identifier,
            element_type=element_type, merged_labels=pushed,
        )
        if not matches and (web := await self._web_pages_on_miss(
                resolved, source_timeout=source_timeout,
                snapshot_depth=shallow)) is not None:
            elements = web
            matches = find_element(
                elements, label=label, label_contains=label_contains,
                label_prefix=label_prefix, identifier=identifier,
                element_type=element_type)
        # Read here, before the WDA look below can make reads of its own.
        web_cut_short = not matches and self._web_search_incomplete()
        deepened = None
        if (not matches and _deepen_allowed(snapshot_depth, deepen)
                and not pushed and self._served_by_wda(resolved)):
            # This read is unfiltered, so it never reaches the query path that
            # deepens. One bounded query at the full depth does -- gated on how
            # quick this read was, never a second /source (#470 review).
            _begin_lookup()
            # The gate times a filtered query at the shallow depth, the same
            # thing tap_element times -- not the unfiltered /source above, which
            # on a phone can take over a second on a screen where the query is
            # quick (CodeRabbit, #474).
            await self.wda_client._set_snapshot_depth(resolved, shallow)
            found_shallow, shallow_seconds = await self._wda_direct_query(
                resolved, label=label, label_contains=label_contains,
                label_prefix=label_prefix, identifier=identifier, element_type=element_type,
            )
            # The filtered query can find what the unfiltered read missed --
            # used, not only timed (CodeRabbit, #474).
            deep = found_shallow or (await self._deeper_query(
                resolved, shallow, shallow_seconds,
                label=label, label_contains=label_contains, label_prefix=label_prefix,
                identifier=identifier, element_type=element_type,
            ))[0]
            deepened = _DEEPENED.get()
            await self._done_with_deep_element(resolved, shallow)
            matches = find_element(
                deep, label=label, label_contains=label_contains,
                label_prefix=label_prefix, identifier=identifier,
                element_type=element_type,
            )

        if len(matches) == 0:
            search_desc = (
                f"label='{label}'" if label
                else f"label_contains='{label_contains}'" if label_contains
                else f"label_prefix='{label_prefix}'" if label_prefix
                else f"identifier='{identifier}'"
            )
            if element_type:
                search_desc += f", type='{element_type}'"
            hint = self._web_hint_for(resolved, elements)
            depth = PUSHED_MISS_DETAIL if pushed else ""
            if shallow is not None and not pushed and self._served_by_wda(resolved):
                depth = _depth_detail(
                    shallow, tried=_DEEPEN_TRIED.get(), timed_out=_DEEP_TIMED_OUT.get(),
                    opted_out=not deepen,
                )
            # Why the push did not answer, when it did not (#664): a bare tree
            # read through WDA is a phone to restart, not a missing element.
            note = self.read_note()
            raise DeviceError(
                f"No element found matching {search_desc}{depth}"
                + (f". {hint}" if hint else "") + (f". {note}" if note else "")
                + (f". {WEB_CUT_SHORT_MISS_NOTE}" if web_cut_short else ""),
                tool=self._last_read_backend.get(resolved, backend),
            )

        # Return first match with match_count if ambiguous
        el = matches[0]
        result = el.model_dump()
        if len(matches) > 1:
            result["match_count"] = len(matches)
        _note_equivalence(result, element_type, el)
        _note_merged_label(result, label, el, pushed)
        _note_deepened(result, deepened, shallow)

        return result, resolved

    async def wait_for_element(
        self,
        condition: WaitCondition,
        label: str | None = None,
        label_contains: str | None = None,
        label_prefix: str | None = None,
        identifier: str | None = None,
        element_type: str | None = None,
        value: str | None = None,
        timeout: float = 10,
        interval: float = 0.5,
        udid: str | None = None,
        mode: str | None = None,
        snapshot_depth: int | None = None,
        deepen: bool = True,
    ) -> tuple[dict, str]:
        """Wait for an element to satisfy a condition (server-side polling).

        Returns (result_dict, resolved_udid).
        Result dict contains:
        - matched: bool - whether condition was satisfied
        - elapsed_seconds: float - time spent polling
        - polls: int - number of polls performed
        - element: dict | None - element state if matched
        - last_state: dict | None - last seen state if timeout

        Raises:
            DeviceError if validation fails or timeout > 60s.
        """
        any_label = label or label_contains or label_prefix
        if not any_label and not identifier and not element_type:
            raise DeviceError(
                "At least one of label, identifier, or element_type is required",
                tool="quern",
            )

        if timeout > 60:
            raise DeviceError(
                "Timeout cannot exceed 60 seconds",
                tool="quern",
            )

        if condition in (WaitCondition.VALUE_EQUALS, WaitCondition.VALUE_CONTAINS):
            if value is None:
                raise DeviceError(
                    f"Condition '{condition}' requires a value parameter",
                    tool="quern",
                )

        resolved = await self.resolve_udid(udid)

        # Define condition checker functions
        def check_exists(el: UIElement | None) -> bool:
            return el is not None

        def check_not_exists(el: UIElement | None) -> bool:
            return el is None

        def check_visible(el: UIElement | None) -> bool:
            # Exists, has a frame, and is not shown to be covered or off
            # screen (#816). Where occlusion is checked, the poll below has
            # already marked it; unmarked -- not checked, or could not tell --
            # is visible, as before, by the rule a tap is let through by.
            return el is not None and el.frame is not None and el.occluded is not True

        def check_enabled(el: UIElement | None) -> bool:
            return el is not None and el.enabled

        def check_disabled(el: UIElement | None) -> bool:
            return el is not None and not el.enabled

        def check_value_equals(el: UIElement | None) -> bool:
            return el is not None and el.value == value

        def check_value_contains(el: UIElement | None) -> bool:
            return (
                el is not None
                and el.value is not None
                and value is not None
                and value in el.value
            )

        # Map condition to checker
        checkers = {
            WaitCondition.EXISTS: check_exists,
            WaitCondition.NOT_EXISTS: check_not_exists,
            WaitCondition.VISIBLE: check_visible,
            WaitCondition.ENABLED: check_enabled,
            WaitCondition.DISABLED: check_disabled,
            WaitCondition.VALUE_EQUALS: check_value_equals,
            WaitCondition.VALUE_CONTAINS: check_value_contains,
        }

        checker = checkers.get(condition)
        if not checker:
            raise DeviceError(
                f"Unknown condition: {condition}",
                tool="quern",
            )

        # Polling loop
        start_time = time.time()
        polls = 0
        last_element: UIElement | None = None
        last_count = 0
        # Any poll, not only the last: an element seen and then gone was not
        # a lookup that missed, and gets no web-content hint.
        ever_found = False

        # Every poll may look deeper on a miss (#470): the common wait is for a
        # row on the screen a tap just opened, which appears after the first
        # poll. Safe on a long list because the deeper look runs only after a
        # quick shallow one, and is bounded (#470 review).
        poll_depth = self._read_depth(resolved, snapshot_depth, lookup=True)
        shallow_depth = poll_depth
        deepened = None
        # Across polls, for the timed-out answer: whether any looked deeper.
        deepen_tried = deep_timed_out = False
        while True:
            polls += 1
            elapsed = time.time() - start_time

            # Fast path not applicable or failed - use traditional describe-all
            # Fetch UI elements with filtering for performance
            filter_label = _effective_filter_label(label, label_contains, label_prefix)
            _begin_lookup()
            try:
                elements, _ = await self.get_ui_elements(
                    resolved,
                    filter_label=filter_label,
                    filter_identifier=identifier,
                    filter_type=element_type,
                    mode=mode,
                    snapshot_depth=poll_depth,
                    deepen_on_miss=_deepen_allowed(snapshot_depth, deepen),
                    lookup=True,
                    # Not probed first (#196): on a simulator the container
                    # probe was most of every poll, and a match in the static
                    # tree is the first match of the probed one -- probed
                    # elements come after it. A miss is read again below.
                    probe_containers=False,
                )
                skipped = SKIPPED_CONTAINERS.get()
            except DeviceError as e:
                # A screen that cannot be read *yet* -- SpringBoard still
                # starting after a boot -- is waited through, as the wait's
                # own timeout allows: it raised at once, on exactly the call
                # an agent makes after a boot. Never read as "not there", or a
                # not_exists wait would pass on a screen nobody could see. Any
                # other failure is raised as before, and this one too when the
                # screen never became readable.
                # Measured now, not at the poll's start: a read that failed
                # slowly must not buy another past the timeout (CR).
                left = timeout - (time.time() - start_time)
                if not screen_not_ready(e) or left <= 0:
                    raise
                await asyncio.sleep(min(interval, left))
                continue
            # Per poll: a push read that cannot be made falls back to WDA.
            pushed = _READ_BY.get() == self.coredevice_ax.TOOL_NAME
            deepened = _DEEPENED.get()
            deepen_tried = deepen_tried or _DEEPEN_TRIED.get()
            deep_timed_out = deep_timed_out or _DEEP_TIMED_OUT.get()
            await self._done_with_deep_element(resolved, poll_depth)

            matches = find_element(
                elements,
                label=label,
                label_contains=label_contains,
                label_prefix=label_prefix,
                identifier=identifier,
                element_type=element_type,
                merged_labels=pushed,
            )
            if skipped and (
                not matches
                or self._web_overlay.get(resolved)
                or (element_type is not None
                    and matches[0].type.lower() != element_type.lower())
            ):
                # Missed on a read that left containers unprobed: the element
                # may be a tab or toolbar item only probing finds. Read again
                # with it, so a miss is a miss of the whole tree (#196). Two
                # hits are not final either (CodeRabbit on #802). With a web
                # overlay held: overlay rows come after native ones, and one
                # the probed tree reports natively is dropped. And a match of
                # an equivalent type, not the one asked for: `find_by_type`
                # prefers an exact type wherever it is in the tree, so a
                # probe-only exact element would be chosen over it.
                try:
                    elements, _ = await self.get_ui_elements(
                        resolved,
                        filter_label=filter_label,
                        filter_identifier=identifier,
                        filter_type=element_type,
                        mode=mode,
                        snapshot_depth=poll_depth,
                        lookup=True,
                    )
                except DeviceError as e:
                    left = timeout - (time.time() - start_time)
                    if not screen_not_ready(e) or left <= 0:
                        raise
                    await asyncio.sleep(min(interval, left))
                    continue
                matches = find_element(
                    elements,
                    label=label,
                    label_contains=label_contains,
                    label_prefix=label_prefix,
                    identifier=identifier,
                    element_type=element_type,
                    merged_labels=_READ_BY.get() == self.coredevice_ax.TOOL_NAME,
                )
            # Every poll that misses, not once a wait: a page may appear
            # after the first poll, and a not_exists wait that never looked
            # in the page would pass on an element that is there (#817).
            if not matches:
                try:
                    web = await self._web_pages_on_miss(
                        resolved, filter_label=filter_label, filter_identifier=identifier,
                        filter_type=element_type, mode=mode, snapshot_depth=poll_depth)
                except DeviceError as e:
                    left = timeout - (time.time() - start_time)
                    if not screen_not_ready(e) or left <= 0:
                        raise
                    await asyncio.sleep(min(interval, left))
                    continue
                if web is not None:
                    matches = find_element(
                        web, label=label, label_contains=label_contains,
                        label_prefix=label_prefix, identifier=identifier,
                        element_type=element_type)

            # Measured again after the reads: a page search can take its
            # full 2 s, and a poll that started inside the timeout must not
            # buy another past it (CodeRabbit on #854).
            elapsed = time.time() - start_time

            # A miss on a page search that was cut short, retry included,
            # is not an absence: the element may be on the part it did not
            # read (CodeRabbit on #854). Per poll, so the next may finish.
            web_cut_short = not matches and self._web_search_incomplete()

            # Get first match (or None if no matches)
            current_element = matches[0] if matches else None
            if (condition == WaitCondition.VISIBLE and current_element is not None
                    and self._checks_landing(resolved)):
                current_element = await self._first_reachable(resolved, matches)
                # The hit-tests take time: measured again, so a check that ate
                # the rest of the timeout does not buy another poll, and the
                # answer's elapsed time includes it (CodeRabbit on #837).
                elapsed = time.time() - start_time
            last_element = current_element
            # More than one: the first in tree order is the one judged, and
            # the answer says how many there were, as get_element_state's
            # does -- a wait matched on a copy behind an overlay read as the
            # one in front (#816). Counted in the read that was judged: on a
            # simulator usually one that skips probing tab bars and toolbars,
            # so an item only probing finds is not counted -- unless the
            # re-read above probed (a miss, a held web overlay, an equivalent
            # type), in which case the probed read is judged and counts it. Probing
            # to count would cost ~3 s a wait against ~0.13 s (#196); the
            # docs say what the count covers instead (CodeRabbit on #833).
            last_count = len(matches)
            ever_found = ever_found or current_element is not None

            # Check condition
            if checker(current_element) and not (
                    condition == WaitCondition.NOT_EXISTS and web_cut_short):
                result = {
                    "matched": True,
                    "elapsed_seconds": round(elapsed, 2),
                    "polls": polls,
                    "element": current_element.model_dump() if current_element else None,
                }
                if current_element is not None and last_count > 1:
                    result["match_count"] = last_count
                if current_element is not None:
                    _note_equivalence(result, element_type, current_element)
                    _note_merged_label(result, label, current_element, pushed)
                elif pushed:
                    # An absence that counts as success: say whose. Text inside
                    # a row's merged label is no element of its own there.
                    result["note"] = PUSHED_ABSENT_NOTE
                _note_deepened(result, deepened, shallow_depth)
                return result, resolved

            # Check timeout
            if elapsed >= timeout:
                # Fetch unfiltered elements for screen context (the polling
                # loop uses filtered fetches that may return empty)
                hint = None
                try:
                    # The last poll's own tree when it was pushed (#664),
                    # cached by that poll, rather than a WDA read.
                    ctx_elements, _ = await self.get_ui_elements(
                        resolved, mode=mode, lookup=pushed,
                    )
                    screen_context = _build_screen_context(ctx_elements)
                    screen_context.update(
                        await self._identify_for_miss(resolved, ctx_elements),
                    )
                    # Only when the element was never found: a not_exists or a
                    # value wait that timed out had it, so it was not missing.
                    if not ever_found:
                        hint = self._web_hint_for(resolved, ctx_elements)
                except Exception:
                    screen_context = {}
                screenshot = await ui_lookup._capture_screenshot(
                    self, resolved, "wait_timeout",
                )
                if screenshot:
                    screen_context["screenshot"] = screenshot
                result = {
                    "matched": False,
                    "elapsed_seconds": round(elapsed, 2),
                    "polls": polls,
                    "last_state": last_element.model_dump() if last_element else None,
                    "screen_context": screen_context,
                }
                if last_element is not None and last_count > 1:
                    result["match_count"] = last_count
                if hint:
                    result["web_content_hint"] = hint
                if web_cut_short:
                    result["web_pages_note"] = WEB_CUT_SHORT_NOTE
                if note := self.read_note():
                    result["warning"] = note
                if pushed:
                    # By the last poll's reader, which made the state that
                    # timed out -- found and never matching a value, or never
                    # found (#664 phase 2b review).
                    result["depth_note"] = PUSHED_MISS_DETAIL.lstrip(". ")
                if (not ever_found and poll_depth is not None
                        and self._served_by_wda(resolved)):
                    # Never seen: say how deep the polls looked, or a shallow
                    # miss reads as "never appeared" (#494). Not for a
                    # not_exists wait, which only times out on an element it
                    # keeps seeing.
                    result["snapshot_depth"] = poll_depth
                    result["depth_note"] = _depth_detail(
                        poll_depth, tried=deepen_tried, timed_out=deep_timed_out,
                        opted_out=not deepen,
                    ).strip(" ()")
                return result, resolved

            # Sleep before next poll
            await asyncio.sleep(interval)

    async def _web_pages_on_miss(self, resolved: str,
                                 **read: Unpack[_ReadOptions]) -> list[UIElement] | None:
        """One more read, adding the web pages on screen, for a lookup whose
        read found nothing (#817): its elements, or None where it would add
        nothing.

        Nothing in a simulator's tree says a screen has a page -- a WKWebView
        is missing from it, identifier and all -- so a read adds pages only
        where one is likely, and a miss is the other place to look. Measured on
        iOS 27.2, the pass costs 12-28 hit tests (36-254 ms) on a screen with
        no page, which is why it is not on every read. None where sim-bridge
        did not make the read, and where its pass already ran: that read has
        its answer -- unless it was cut short: a pass that timed out did not
        read every page it covers, so it is run again (CodeRabbit on #854).
        Whether the read made here was cut short too is
        `_web_search_incomplete`. `read` is the lookup's own read's arguments.
        """
        if _READ_BY.get() != self.sim_bridge.TOOL_NAME:
            return None
        report = WEB_REPORT.get()
        if report is not None and report.get("ran") and not report.get("timed_out"):
            return None
        elements, _ = await self.get_ui_elements(
            resolved, lookup=True, web_pages=True, **read)
        if _READ_BY.get() != self.sim_bridge.TOOL_NAME and report is not None:
            # sim-bridge went away between the reads, and the backend that
            # took over has no page search and sets no report: the first
            # read's own still says what is known -- a look cut short stays
            # cut short, never an absence (CodeRabbit on #854).
            WEB_REPORT.set(report)
        return elements

    @staticmethod
    def _web_search_incomplete() -> bool:
        """Whether this request's last read looked for web pages and was cut
        short (#817): an element it did not find there was not found absent,
        so a not_exists wait must not pass on it."""
        report = WEB_REPORT.get()
        return bool(report and report.get("ran") and report.get("timed_out"))

    def _web_hint_for(self, udid: str, elements: list[UIElement]) -> str | None:
        """`_web_content_hint`, where get_web_content can act on it: an iOS
        simulator not served by WDA, whose web content was not already part
        of the search."""
        if self._device_type(udid) != DeviceType.SIMULATOR or self._served_by_wda(udid):
            return None
        if self._web_overlay.get(udid):
            return None
        # The page is in the tree already (#817): get_web_content would add
        # nothing a lookup could find.
        if any(e.web_page for e in elements):
            return None
        return _web_content_hint(elements)
