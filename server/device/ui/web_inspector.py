"""Web content inside apps, through the Web Inspector.

Reading and querying web pages on simulators and phones: content, URLs,
JavaScript, the console, and clearing a focused web input.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from typing import TYPE_CHECKING, TypeVar

from server.device.ui.web_pages import (
    _WEB_JS,
    _choose_web_page,
    _no_answer,
    _page_fields,
    _WebPage,
)
from server.device.web.web_probing import WebSweepResult
from server.models import (
    DeviceError,
    DeviceOperationUnsupportedError,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from server.device.web.phone_webinspector import PhoneWebInspector
    from server.device.web.webinspector import SimulatorWebInspector


#: Logged under controller_ui's name, as before these methods moved here.
logger = logging.getLogger("server.device.controller_ui")

_T = TypeVar("_T")


class WebInspectorMixin:
    """Web content inside apps, through the Web Inspector.

    A mixin of `DeviceControllerUI`; see its docstring for the attributes
    it relies on.
    """

    async def _connected_web_inspector(self) -> SimulatorWebInspector:
        """The shared Web Inspector connection, opening one if needed.

        A connection the daemon drops during its handshake is opened once
        more: seen under heavy load, where the first get_web_content answered
        500 and a retry worked (#818). Nothing has been asked of a page by
        then, so the second try cannot act twice. A second drop is reported.
        """
        from server.device.web.webinspector import HandshakeDropped, SimulatorWebInspector

        dead = None
        try:
            async with self._web_inspector_lock:
                if self._web_inspector is not None and getattr(self._web_inspector, "lost", False):
                    # Died since it was cached -- a simulator shut down under
                    # it. Every caller that sees the failure drops it; this is
                    # for the ones that swallow it, which otherwise kept a dead
                    # connection.
                    dead, self._web_inspector = self._web_inspector, None
                if self._web_inspector is None:
                    inspector = SimulatorWebInspector()
                    try:
                        await inspector.connect()
                    except HandshakeDropped:
                        logger.info("webinspector: the handshake was dropped; connecting again",
                                    exc_info=True)
                        inspector = SimulatorWebInspector()
                        await inspector.connect()
                    self._web_inspector = inspector
                return self._web_inspector
        finally:
            # Out of the cache by now, so nothing else will close it -- also
            # when the replacement failed to connect (CodeRabbit on #858).
            if dead is not None:
                with contextlib.suppress(Exception):
                    await dead.close()

    async def _close_web_inspector(self) -> None:
        async with self._web_inspector_lock:
            inspector, self._web_inspector = self._web_inspector, None
        if inspector is not None:
            try:
                await inspector.close()
            except Exception:
                logger.debug("web inspector close failed", exc_info=True)

    async def _clear_web_input(self, udid: str) -> bool:
        """Empty the focused web input through the Web Inspector, if it can.

        Measured against a 55-character field: 6ms, where the same clear by
        keystroke costs ~3.5s. Not a replacement for the keystroke path, which
        is the only one that works where the Inspector sees nothing -- an
        ASWebAuthenticationSession reports no connected application at all, and
        that is the OAuth form every app has.
        """
        if self._is_android(udid):
            return False
        if self._is_physical(udid):
            return await self._on_phone_inspector(udid, self._clear_on_phone, False)
        from server.device.web.web_content import _is_app
        from server.device.web.webinspector import simulator_udid_for_application

        booted = await self._booted_simulator_count()
        require_match = booted is None or booted > 1

        async def attempt() -> bool | None:
            async with self._web_inspector_op_lock:
                inspector = await self._connected_web_inspector()
                for application in await inspector.connected_applications():
                    app_id = application.get("application_id")
                    if not app_id or not _is_app(application):
                        continue
                    # The socket carries no UDID. Without this, a focused input
                    # on another booted simulator would be cleared instead --
                    # and reported as success, so the field actually asked about
                    # would be left alone.
                    owner = await simulator_udid_for_application(app_id)
                    if owner != udid and (owner is not None or require_match):
                        continue
                    for page in await inspector.pages(app_id):
                        # Only a page on screen is asked to act, and only the
                        # one with an input focused does. A Safari tab in the
                        # background keeps its focus, and its field was emptied
                        # instead; a page another connection holds never
                        # answers, and held the clear for the connection's
                        # timeout (#716).
                        if not await inspector.on_screen(app_id, page["page_id"]):
                            continue
                        try:
                            outcome = await inspector.clear_focused_input(
                                app_id, page["page_id"])
                        except Exception:
                            # Sent, and maybe run: an unknown, not a miss.
                            # Read as for no answer; on a connection that is
                            # gone the read fails too, and it stays unknown.
                            logger.debug("web input clear sent with no reply",
                                         exc_info=True)
                            return await self._settle_unknown_clear(
                                inspector, app_id, page["page_id"])
                        if outcome is None:
                            return await self._settle_unknown_clear(
                                inspector, app_id, page["page_id"])
                        if outcome:
                            return True
            return False

        for retry in (False, True):
            try:
                outcome = await attempt()
            except Exception:
                logger.debug("web input clear via the inspector failed",
                             exc_info=True)
                outcome = False
            if outcome is not False:
                # Cleared, or a clear that may have landed: never sent again,
                # here or over a new connection (#875).
                return outcome is True
            if retry:
                break
            # The connection is long-lived and can be dead by the time it is
            # used -- the symptom is an incomplete read, not an error on
            # connect. Reconnect once before falling back to keystrokes, which
            # cost ~63ms per character against this path's 6ms.
            await self._close_web_inspector()
        return False

    async def _sweep_web_content(
        self, udid: str, native: list[dict],
    ) -> WebSweepResult:
        """Find on-screen content by hit-testing, aimed with a screenshot.

        The route of last resort, and the only one for a web view that no
        process publishes for inspection. Full scale rather than the default
        half: the aiming is Vision text recognition, and halving the pixels
        costs it the small text.
        """
        from server.device.web.web_probing import sweep_web_content

        async def capture() -> bytes | None:
            try:
                image, _ = await self.screenshot(udid=udid, format="png", scale=1.0)
            except Exception:
                logger.debug("web sweep: screenshot failed", exc_info=True)
                return None
            return image

        return await sweep_web_content(
            udid, self._ui_backend(udid).describe_point, capture, native,
        )

    async def web_page_urls(self, udid: str) -> list[dict] | None:
        """Every inspectable page on this device, with the process hosting it.

        The process is carried, not discarded: several applications are
        connected at once -- the app under test and com.apple.SafariViewService,
        which hosts its out-of-process web views -- so a URL alone cannot say
        which of them is showing the page.

        Costs one Web Inspector round trip and no probes, which is what makes a
        URL usable as a landmark. Silent on failure: a screen identified by
        native landmarks must not stop being identifiable because the Inspector
        is unreachable.
        """
        from server.device.web.web_content import _is_app
        from server.device.web.webinspector import simulator_udid_for_application

        if self._is_android(udid):
            # Not "no pages" -- no listing at all. Android's tree already holds
            # web content, so nothing here can speak to what is on screen.
            return None
        if self._is_physical(udid):
            async def urls(inspector: PhoneWebInspector) -> list[dict]:
                return await inspector.page_urls()
            return await self._on_phone_inspector(udid, urls, None)
        booted = await self._booted_simulator_count()
        require_match = booted is None or booted > 1
        try:
            # The same lock the content path takes. The connection is shared and
            # the protocol interleaves replies, so a listing running alongside a
            # read would consume its messages.
            async with self._web_inspector_op_lock:
                inspector = await self._connected_web_inspector()
                urls: list[dict] = []
                for application in await inspector.connected_applications():
                    app_id = application.get("application_id")
                    # WebKit's own helper processes are not the app under test.
                    if not app_id or not _is_app(application):
                        continue
                    # The socket carries no UDID, so with several simulators
                    # booted a page could belong to another one. Attributing it
                    # is the same rule get_web_content applies before returning
                    # anyone's content as this device's.
                    owner = await simulator_udid_for_application(app_id)
                    if owner != udid and (owner is not None or require_match):
                        continue
                    process = application.get("bundle_id")
                    for page in await inspector.pages(app_id):
                        url = page.get("url")
                        if url:
                            urls.append({"url": str(url), "process": process})
            return urls
        except Exception:
            logger.debug("could not list web pages for identification", exc_info=True)
            # None, not []: an empty list means the device genuinely has no
            # inspectable page, which is evidence. A failure is not.
            return None

    async def _booted_simulator_count(self) -> int | None:
        """How many simulators are booted, or None if that cannot be determined.

        None rather than 0: callers use this to decide whether an unattributable
        Web Inspector connection is safe to trust, and a failed count read as
        "one simulator" turns that into a yes.
        """
        try:
            devices = await self.simctl.list_devices()
        except Exception:
            logger.debug("could not count booted simulators", exc_info=True)
            return None
        return sum(1 for d in devices if str(getattr(d, "state", "")).lower().endswith("booted"))

    async def get_web_content(
        self,
        udid: str | None = None,
        bundle_id: str | None = None,
        hints: list | None = None,
    ) -> dict:
        """Read web content the accessibility tree cannot see.

        A `WKWebView` is absent from the tree walk entirely on iOS simulators,
        so a screen built around one looks empty apart from its native chrome.
        The Web Inspector can read the DOM, but reports geometry in page space;
        this pairs the two, returning elements with real screen frames.

        On a simulator, through its Web Inspector socket; on a physical
        iPhone read without WDA, through the phone's Web Inspector service
        (#708, `_web_content_on_phone`). Android's accessibility tree already
        descends into `WebView`, and so does WDA's on a phone it reads, so
        there the ordinary UI tree is the right tool.
        """
        from server.device.web.web_content import collect_web_content, from_probe
        from server.device.web.webinspector import (
            ConnectionLost,
            WebInspectorError,
            simulator_udid_for_application,
        )

        resolved = await self.resolve_udid(udid)
        if self._is_android(resolved):
            raise DeviceError(
                "get_web_content is for iOS simulators. Android's accessibility "
                "tree already includes WebView contents, so use get_ui_tree.",
                tool="web-content",
            )
        if self._is_physical(resolved):
            return await self._web_content_on_phone(resolved, bundle_id, hints)
        if self._served_by_wda(resolved):
            # Its fallback hit-tests point by point through the backend, and
            # WDA has no point lookup: each probe would be a full /source. Nor
            # is it needed -- XCUITest enumerates web views itself, so the WDA
            # tree already carries the content this exists to find (#336).
            raise DeviceError(
                "This simulator is in WDA mode, and its get_ui_tree already "
                "includes web content -- XCUITest enumerates web views itself. "
                "Use get_ui_tree, or stop_driver to use get_web_content.",
                tool="web-content",
            )

        # Deliberately the unmerged read. get_ui_elements would fold in the
        # previous overlay, and those elements feed page-title ranking,
        # app_frame and the candidate origins -- so a stale read would help
        # decide where the next one thinks the page is.
        elements, resolved = await self._native_ui_elements(resolved)
        native = [
            {"type": e.type, "AXLabel": e.label, "frame": e.frame}
            for e in elements if e.frame
        ]

        # More than one booted simulator means the connection cannot be steered
        # by UDID, so attribution stops being advisory and becomes required. An
        # unknown count is treated the same way: it cannot rule the risk out.
        booted = await self._booted_simulator_count()
        require_match = booted is None or booted > 1

        async def attempt() -> dict:
            inspector = await self._connected_web_inspector()
            return await collect_web_content(
                resolved, bundle_id, self._ui_backend(resolved).describe_point,
                inspector, native,
                attribute_udid=simulator_udid_for_application,
                require_device_match=require_match,
                hints=hints,
            )

        # One transaction at a time: the connection is shared, and a retry
        # closes it. Concurrent callers would read each other's replies.
        async with self._web_inspector_op_lock:
            try:
                retried = False
                try:
                    result = await attempt()
                except ConnectionLost:
                    # The cached connection died -- a simulator shut down under
                    # it. A read asks nothing of a page, so it is read again on
                    # a fresh connection rather than failed.
                    logger.info("webinspector: the connection was lost; connecting again",
                                exc_info=True)
                    await self._close_web_inspector()
                    result = await attempt()
                    retried = True
                # A reused connection can outlive the app it was reporting on --
                # the simulator reboots, the app relaunches -- and the symptom is
                # an empty application list rather than an error. Retry once on a
                # fresh connection before believing it -- unless the answer came
                # from one already: one retry in all (CodeRabbit on #858).
                if (not retried and not result.get("pages")
                        and not result.get("device_mismatch")):
                    await self._close_web_inspector()
                    result = await attempt()
            except WebInspectorError as exc:
                await self._close_web_inspector()
                raise DeviceError(
                    f"could not reach the simulator's Web Inspector: {exc}",
                    tool="web-content",
                ) from exc

        if result.get("device_mismatch"):
            raise DeviceError(result["reason"], tool="web-content")

        result["route"] = "inspector" if result.get("elements") else None

        # Nothing came back through the Inspector. That is not necessarily a
        # failure: an ASWebAuthenticationSession is presented with no connected
        # application at all, so the OAuth screen every app has is exactly the
        # one the Inspector cannot describe. Hit-testing still reaches it, so
        # sweep for the content directly. The elements are already in screen
        # coordinates -- there is no page space to anchor.
        if not result.get("elements"):
            swept = await self._sweep_web_content(resolved, native)
            result["probes"] += swept.probes
            result["sweep_ms"] = round(swept.elapsed_ms, 1)
            if swept.elements:
                result["elements"] = from_probe(swept.elements)
                result["route"] = "probe"
                # Why the Inspector did not answer, kept: the sweep answering
                # is not the Inspector having seen nothing, and erasing this is
                # how a refusal over background services read as "no page" (#817).
                result["inspector_reason"] = result.get("reason")
                result["reason"] = None
                result["truncated"] = swept.truncated
            elif swept.reason:
                result["reason"] = (
                    f"{result.get('reason') or 'the Web Inspector returned nothing'}; "
                    f"hit-testing found nothing either ({swept.reason})"
                )

        result["udid"] = resolved
        # Make the elements addressable by label through the ordinary UI path.
        self._store_web_overlay(resolved, result.get("elements") or [])
        return result

    async def _on_phone_inspector(
            self, udid: str, use: Callable[[PhoneWebInspector], Awaitable[_T]],
            failed: _T) -> _T:
        """`use(inspector)` on the phone's Web Inspector (#708), or `failed`
        when it cannot be asked: a phone WDA reads, or one whose Inspector is
        off or not answering. Silent, as these callers' simulator paths are --
        a fallback or an identification must not fail because of it."""
        from server.device.web.phone_webinspector import PhoneWebInspector, bounded

        if self._device_tree_reader(udid) is None:
            return failed
        usb = await self.get_libimobiledevice_udid(udid) or udid

        async def run() -> _T:
            async with PhoneWebInspector(usb) as inspector:
                return await use(inspector)
        try:
            return await bounded(run())
        except Exception:
            logger.debug("the phone's Web Inspector could not be asked", exc_info=True)
            return failed

    @staticmethod
    async def _settle_unknown_clear(
            inspector: SimulatorWebInspector | PhoneWebInspector, app_id: str,
            page_id: int) -> bool | None:
        """A clear the page did not answer may have emptied the field and
        fired its input and change events (#875). Sending it again fires them
        again, so the field is read instead: True when it reads empty, None
        when it does not or cannot be read, which no caller writes through
        the Inspector after."""
        try:
            value = await inspector.focused_input_value(app_id, page_id)
        except Exception:
            logger.debug("reading the field after an unanswered clear failed",
                         exc_info=True)
            return None
        return True if value == "" else None

    @classmethod
    async def _clear_on_phone(cls, inspector: PhoneWebInspector) -> bool:
        """Every page asked; only the one with an input focused acts. A page
        that does not answer ends the asking: the clear may have landed there."""
        from server.device.web.web_content import _is_app

        for app in await inspector.connected_applications():
            if not _is_app(app):
                continue
            for page in await inspector.pages(app["application_id"]):
                outcome = await inspector.clear_focused_input(
                    app["application_id"], page["page_id"])
                if outcome is None:
                    return await cls._settle_unknown_clear(
                        inspector, app["application_id"], page["page_id"]) is True
                if outcome:
                    return True
        return False

    async def _web_content_on_phone(self, resolved: str, bundle_id: str | None,
                                    hints: list | None) -> dict:
        """`get_web_content` on a physical iPhone (#708): the phone's Web
        Inspector service, through pymobiledevice3 with no Xcode, the page
        collected with the simulator's own script and placed on screen with
        the push's hit-test. Measured on an iPhone 11 against the probe's
        web view: listed in 1.2 s, its five elements collected in 0.1 s.

        Not the simulator path's point-by-point sweep when the Inspector
        returns nothing: on a phone each hit-test is a round trip of its own.
        """
        from server.device.web.phone_webinspector import PhoneWebInspector, bounded
        from server.device.web.web_content import collect_web_content

        if self._device_tree_reader(resolved) is None:
            raise DeviceError(
                "This iPhone's screen is read through WebDriverAgent, and its "
                "get_ui_tree already includes web content -- XCUITest enumerates web "
                "views itself. Use get_ui_tree.", tool="web-content")
        # The whole screen, so the push answers it: any other read goes to
        # WDA, which a phone read without it has none of (CodeRabbit on #715).
        elements, resolved = await self._native_ui_elements(resolved, whole_screen=True)
        native = [{"type": e.type, "AXLabel": e.label, "frame": e.frame}
                  for e in elements if e.frame]
        # The Web Inspector is a lockdown service, reached by the phone's own
        # UDID; a CoreDevice UUID is not one usbmux knows.
        usb = await self.get_libimobiledevice_udid(resolved) or resolved

        async def collect() -> dict:
            async with PhoneWebInspector(usb) as inspector:
                return await collect_web_content(
                    resolved, bundle_id, self.coredevice_ax.describe_point,
                    inspector, native, hints=hints)

        result = await bounded(collect())
        result["route"] = "inspector" if result.get("elements") else None
        # The connection is the phone's own: no other device's page can answer.
        result["device_verified"] = True
        result["udid"] = resolved
        self._store_web_overlay(resolved, result.get("elements") or [])
        return result

    async def evaluate_web_js(self, script: str, udid: str | None = None,
                              bundle_id: str | None = None, page_id: int | None = None,
                              timeout: float = 10.0) -> dict:
        """Run the caller's script in a web page and say what it gave (#713).

        The page is `page_id` when given, as `get_web_content` lists it, and
        otherwise the one page on screen. The answer is `scripts.run_script`'s
        -- `threw`, then `exception` or `type`/`value` -- with the page it ran in.
        """
        from server.device.web.scripts import run_script

        resolved = await self.resolve_udid(udid)
        try:
            result = await self._on_web_page(
                resolved, "evaluate_web_js", bundle_id, page_id, timeout,
                lambda page: run_script(page.send, script))
        finally:
            # Whatever the script did -- or had done when it stopped answering --
            # the page, and the web elements read from it, may have changed.
            self._invalidate_ui_cache(resolved)
        result["udid"] = resolved
        return result

    async def get_web_console(self, udid: str | None = None, bundle_id: str | None = None,
                              page_id: int | None = None, timeout: float = 10.0,
                              levels: list[str] | None = None) -> dict:
        """A web page's recent console messages, read on demand (#714).

        WebKit keeps about the last `console.WINDOW` messages of each page and
        replays them to an inspector that enables the Console domain, so this
        reads them and lets go: nothing stays attached to the page.
        """
        from server.device.web import console

        async def read(page: _WebPage) -> dict:
            messages = await page.console()
            entries = [console.entry(m) for m in messages]
            kept = [e for e in entries if not levels or e.get("level") in levels]
            out: dict = {"messages": kept, "count": len(kept), "read": len(entries)}
            if len(entries) >= console.NEAR_WINDOW:
                out["note"] = (
                    f"WebKit keeps about the last {console.WINDOW} messages of a page, and "
                    f"{len(entries)} were there: older ones may be gone.")
            return out

        resolved = await self.resolve_udid(udid)
        result = await self._on_web_page(resolved, "get_web_console", bundle_id, page_id,
                                         timeout, read)
        result["udid"] = resolved
        return result

    async def _on_web_page(self, udid: str, tool: str, bundle_id: str | None,
                           page_id: int | None, timeout: float,
                           act: Callable[[_WebPage], Awaitable[dict]]) -> dict:
        """`act` on the page a web call names (#713, #714): `page_id` when
        given, else the one page on screen, through the simulator's Web
        Inspector or the phone's. The answer carries the page as well."""
        if self._is_android(udid):
            raise DeviceOperationUnsupportedError(
                f"{tool} runs in an iOS web view, through the Web Inspector. Android's "
                "WebView is not reachable this way.", tool=_WEB_JS)
        if self._is_physical(udid):
            return await self._on_phone_page(udid, bundle_id, page_id, timeout, act)
        return await self._on_simulator_page(udid, bundle_id, page_id, timeout, act)

    async def _on_simulator_page(self, udid: str, bundle_id: str | None, page_id: int | None,
                                 timeout: float,
                                 act: Callable[[_WebPage], Awaitable[dict]], *,
                                 wait: float | None = None) -> dict:
        """Run `act` on the page. `wait`: how long to wait for another web call
        to let go of the connection, TimeoutError past it; None waits as long
        as that call takes."""
        from server.device.web.scripts import NoAnswer
        from server.device.web.web_content import _is_app
        from server.device.web.webinspector import (
            ConnectionLost,
            WebInspectorError,
            simulator_udid_for_application,
        )

        booted = await self._booted_simulator_count()
        require_match = booted is None or booted > 1

        async def choose() -> tuple[SimulatorWebInspector, dict, dict]:
            inspector = await self._connected_web_inspector()
            apps = []
            for app in await inspector.connected_applications():
                if not (_is_app(app) or app.get("bundle_id") == bundle_id):
                    continue
                # The socket carries no UDID: a page on another booted
                # simulator must not be acted on for this one.
                owner = await simulator_udid_for_application(app.get("application_id"))
                if owner == udid or (owner is None and not require_match):
                    apps.append(app)
            app, page = await _choose_web_page(
                apps, inspector.pages, inspector.on_screen, bundle_id, page_id)
            return inspector, app, page

        lock = self._web_inspector_op_lock
        # In this task, not wait_for's: on Python 3.11 wait_for can return an
        # acquire that finished as the caller was cancelled, and the call then
        # went on for a client that had gone (CodeRabbit on #856).
        async with asyncio.timeout(wait):
            await lock.acquire()
        try:
            try:
                try:
                    inspector, app, page = await choose()
                except ConnectionLost:
                    # The cached connection died under it -- a simulator shut
                    # down. Nothing has been asked of a page yet, so one more
                    # try on a fresh connection cannot act twice.
                    logger.info("webinspector: the connection was lost; connecting again",
                                exc_info=True)
                    await self._close_web_inspector()
                    inspector, app, page = await choose()
            except WebInspectorError as e:
                # A dead connection stays cached otherwise, and every later
                # call fails on it the same way (CodeRabbit on #720).
                await self._close_web_inspector()
                raise DeviceError(f"the simulator's Web Inspector: {e}", tool=_WEB_JS) from e
            deadline = time.monotonic() + timeout

            def left() -> float | None:
                remaining = deadline - time.monotonic()
                return remaining if remaining > 0 else None

            async def send(method: str, params: dict) -> dict | None:
                remaining = left()
                if remaining is None:
                    return None
                return await inspector.send_command(
                    app["application_id"], page["page_id"], method, params, timeout=remaining)

            async def history() -> list[dict]:
                remaining = left()
                messages = None if remaining is None else await inspector.console_history(
                    app["application_id"], page["page_id"], timeout=remaining)
                if messages is None:
                    raise NoAnswer
                return messages
            try:
                outcome = await act(_WebPage(send, history))
            except WebInspectorError as e:
                # Not run again: the page may already have changed.
                await self._close_web_inspector()
                raise DeviceError(f"the simulator's Web Inspector: {e}", tool=_WEB_JS) from e
            except NoAnswer:
                raise DeviceError(_no_answer(page, timeout), tool=_WEB_JS) from None
        finally:
            lock.release()
        return {**_page_fields(app, page), **outcome}

    async def _on_phone_page(self, udid: str, bundle_id: str | None, page_id: int | None,
                             timeout: float,
                             act: Callable[[_WebPage], Awaitable[dict]]) -> dict:
        from server.device.web.phone_webinspector import CALL_TIMEOUT_S, PhoneWebInspector
        from server.device.web.scripts import NoAnswer
        from server.device.web.web_content import _is_app

        usb = await self.get_libimobiledevice_udid(udid) or udid

        async def shown(_app_id: str, _page_id: int) -> bool:
            return True                 # the phone lists only pages on screen

        async def run() -> dict:
            async with PhoneWebInspector(usb) as inspector:
                apps = [a for a in await inspector.connected_applications()
                        if _is_app(a) or a.get("bundle_id") == bundle_id]
                app, page = await _choose_web_page(apps, inspector.pages, shown, bundle_id,
                                                   page_id)

                async def send(method: str, params: dict) -> dict | None:
                    return await inspector.send_command(
                        app["application_id"], page["page_id"], method, params)

                async def history() -> list[dict]:
                    messages = await inspector.console_history(
                        app["application_id"], page["page_id"])
                    if messages is None:
                        raise NoAnswer
                    return messages
                try:
                    outcome = await asyncio.wait_for(act(_WebPage(send, history)), timeout)
                except (TimeoutError, NoAnswer):
                    raise DeviceError(_no_answer(page, timeout), tool=_WEB_JS) from None
                return {**_page_fields(app, page), **outcome}
        try:
            # The call's own bound, plus connecting and finding the page.
            return await asyncio.wait_for(run(), timeout + CALL_TIMEOUT_S)
        except TimeoutError as e:
            raise DeviceError(
                "the phone's Web Inspector did not answer while finding the page",
                tool=_WEB_JS) from e
