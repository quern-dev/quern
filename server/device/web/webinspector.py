"""WebInspector — DOM access inside WKWebViews on iOS simulators.

The accessibility tree does not descend into `WKWebView` on simulators, so web
content is invisible to sim-bridge and idb. WebKit exposes a separate channel for
this: the Web Inspector protocol, the same one Safari's Develop menu uses.

On a simulator that channel is a plain unix socket — no usbmux, no lockdown, no
pairing, no developer disk image:

    /private/tmp/com.apple.launchd.*/com.apple.webinspectord_sim.socket

Traffic is length-prefixed plists carrying `__selector` / `__argument` RPC pairs,
which `pymobiledevice3.ServiceConnection` already speaks. We supply the transport
and drive it directly rather than going through `WebinspectorService`, which
requires a lockdown object a simulator does not have.

Requires the target app to opt its webviews in with `isInspectable = true`
(defaults to false since iOS 16.4). Debug/internal builds only — never ship it.

Note this imports `pymobiledevice3` as a library. `server/device/ios/pmd3.py`
separately shells out to a pipx-installed CLI for physical-device work; the two
are different installs and are floored independently.
"""

from __future__ import annotations

import asyncio
import contextlib
import glob
import json
import logging
import os
import re
import socket
import uuid
from collections.abc import Callable
from typing import Any

logger = logging.getLogger(__name__)

#: Where launchd publishes a booted simulator's Web Inspector socket. Both are
#: searched because the directory moved: Xcode 27 creates them under
#: `/private/var/tmp`, and every one under `/private/tmp` on this machine
#: predates that upgrade (#184). Neither path is documented, so the old one is
#: kept rather than swapped -- a machine with an older Xcode still has live
#: sockets there, and a stale directory costs one refused connection.
#:
#: The authority is launchd itself, which names the path per device:
#:
#:     xcrun simctl spawn <udid> launchctl print system/com.apple.webinspectord
#:
#: That is how the move was found, and it would also settle which socket
#: belongs to which simulator -- see `find_simulator_sockets`.
SIM_SOCKET_GLOBS = (
    "/private/var/tmp/com.apple.launchd.*/com.apple.webinspectord_sim.socket",
    "/private/tmp/com.apple.launchd.*/com.apple.webinspectord_sim.socket",
)

# Selectors we send. The listening side sends many more; we only handle the ones
# we act on and log the rest at debug level.
_SEL_REPORT_IDENTIFIER = "_rpc_reportIdentifier:"
_SEL_FORWARD_GET_LISTING = "_rpc_forwardGetListing:"
_SEL_FORWARD_SOCKET_SETUP = "_rpc_forwardSocketSetup:"
_SEL_FORWARD_SOCKET_DATA = "_rpc_forwardSocketData:"
_SEL_FORWARD_DID_CLOSE = "_rpc_forwardDidClose:"

#: How long closing has to say goodbye to every page before it lets go of the
#: connection anyway: a peer that stopped reading would otherwise hold the
#: server's shutdown on a blocked send (CodeRabbit on #717).
_GOODBYE_S = 2.0

#: The least a console read's disable is given, when the enable used the rest.
_DISABLE_FLOOR_S = 0.5

# Replies to a forwarded WebKit message come back under this selector, carrying
# the raw protocol JSON. Unlike the sim-bridge wire protocol, WebKit messages
# carry their own ids, so a reply can be matched to its request rather than to
# whatever arrived next.
_SEL_APPLICATION_SENT_DATA = "_rpc_applicationSentData:"

# Collects every element a page can show, with the geometry needed to touch it.
# Written as one expression so a page yields its whole structure in a single
# round trip: a DOM.getDocument walk would need one message per node, and the
# channel is slow enough that the difference is seconds.
_COLLECT_JS = """
(function () {
  var out = [];
  var nodes = document.querySelectorAll(
    'a, button, input, select, textarea, [role], [onclick], h1, h2, h3, h4, ' +
    'h5, h6, p, li, label, span, div');
  for (var i = 0; i < nodes.length && out.length < 400; i++) {
    var n = nodes[i];
    var r = n.getBoundingClientRect();
    // Degenerate boxes are layout artefacts rather than content: skip-links and
    // framework route announcers park themselves at (-1, -1, 1x1), and probing
    // one lands outside the app frame entirely.
    if (r.width < 2 || r.height < 2) continue;
    if (r.bottom < 0 || r.top > window.innerHeight) continue;
    if (r.right < 0 || r.left > window.innerWidth) continue;
    var own = '';
    for (var c = n.firstChild; c; c = c.nextSibling) {
      if (c.nodeType === 3) own += c.nodeValue;
    }
    own = own.trim();
    var tag = n.tagName.toLowerCase();
    var interactive = (tag === 'a' || tag === 'button' || tag === 'input' ||
                       tag === 'select' || tag === 'textarea' ||
                       n.hasAttribute('onclick') || n.getAttribute('role'));
    // Structural wrappers with no text of their own are noise; keep them only
    // when they are something a user can act on.
    if (!own && !interactive) continue;
    // A block element's border box spans the whole column, but accessibility
    // reports only the rendered glyphs, so the box centre lands in whitespace
    // beside the text and a hit-test there answers with the nearest element
    // instead. A Range over the text nodes reproduces the accessibility frame:
    // measured against joinmastodon.org, an <h1> with a 354x50 border box has a
    // text rect and an AX frame that both read 144x53.
    //
    // This applies to controls too, not just prose. A nav link whose <a> spans
    // a 394pt row reports an accessibility frame only as wide as the word
    // "Apps", so probing the row centre answers with a neighbouring element.
    // The text box is inside the control either way, so it is the safer target.
    // Measure the same direct child text nodes `own` was built from, one Range
    // each. selectNodeContents on the element would include its element
    // children: for <li>Label <div>...tall card...</div></li> the union is
    // close to the original border box, so the centre lands on the card rather
    // than the glyphs -- reintroducing the very defect this block prevents.
    var box = r;
    if (own) {
      try {
        var union = null;
        for (var c2 = n.firstChild; c2; c2 = c2.nextSibling) {
          if (c2.nodeType !== 3 || !c2.nodeValue.trim()) continue;
          var rg = document.createRange();
          rg.selectNodeContents(c2);
          var b = rg.getBoundingClientRect();
          if (b.width < 1 || b.height < 1) continue;
          union = union ? {
            left: Math.min(union.left, b.left), top: Math.min(union.top, b.top),
            right: Math.max(union.right, b.right), bottom: Math.max(union.bottom, b.bottom),
          } : {left: b.left, top: b.top, right: b.right, bottom: b.bottom};
        }
        if (union && union.right - union.left >= 2 && union.bottom - union.top >= 2) {
          box = {left: union.left, top: union.top,
                 width: union.right - union.left, height: union.bottom - union.top};
        }
      } catch (e) {}
    }
    // An element under an overlay is still in the DOM with a valid box, but a
    // tap at its centre hits whatever is on top. Measured with the site's nav
    // menu open: the page heading and body paragraph were still reported, and
    // probing them answered with the menu items covering them.
    var atPoint = document.elementFromPoint(
      box.left + box.width / 2, box.top + box.height / 2);
    if (atPoint && atPoint !== n && !n.contains(atPoint) && !atPoint.contains(n)) continue;
    // Accessibility names a form control from its associated <label>, not from
    // its value, so collecting the value as the element's text makes every
    // input fail a label comparison. Measured on GoToSocial's settings page: an
    // <input> holding "https://social.arctian.org" is reported as "Instance".
    var named = '';
    if (tag === 'input' || tag === 'select' || tag === 'textarea') {
      if (n.labels && n.labels.length) named = (n.labels[0].innerText || '').trim();
      if (!named) named = n.getAttribute('aria-label') || n.getAttribute('placeholder') || '';
    }
    // A password input's value never leaves the page: it is reported as dots
    // of the same length, as a native secure field reports itself, and never
    // stands in for the label.
    var secret = tag === 'input' && (n.getAttribute('type') || '').toLowerCase() === 'password';
    var text = named || own || n.getAttribute('aria-label') || (secret ? '' : n.value) || '';
    // Nor inside it: a label or aria-label that repeats the password.
    if (secret && n.value) text = text.split(n.value).join('');
    out.push({
      tag: tag,
      id: n.id || null,
      name: n.getAttribute('name'),
      role: n.getAttribute('role'),
      type: n.getAttribute('type'),
      href: tag === 'a' ? n.getAttribute('href') : null,
      text: text.slice(0, 200),
      value: secret ? ('\u2022'.repeat((n.value || '').length) || null)
        : (tag === 'input' || tag === 'textarea' || tag === 'select')
        ? (n.value || null) : null,
      x: box.left, y: box.top, width: box.width, height: box.height,
      interactive: !!interactive
    });
  }
  return JSON.stringify({
    url: location.href, title: document.title,
    viewport: {width: window.innerWidth, height: window.innerHeight},
    scroll: {x: window.scrollX, y: window.scrollY},
    elements: out
  });
})()
"""


# How long to listen for application-connected notices before answering. Long
# enough for a report already in flight, short enough not to be felt: the daemon
# has usually sent it well before anyone asks.
_REFRESH_SETTLE = 0.3


# Clearing the focused input, for pages the Inspector can see. Measured against
# a 55-character field: 6ms, where the same clear by keystroke costs ~3.5s.
#
# Two things this deliberately does not do. It does not fall back to the first
# input on the page -- a page that is not the one being typed into would then
# have an unrelated field wiped, and every inspectable page gets asked. And it
# does not assign through `el.value`: React and other frameworks override that
# setter on the element instance, so the DOM would empty while their own state
# kept the old value, leaving a field that looks cleared and is not. Going
# through the prototype's setter and firing the events a framework listens for
# is what makes the clear real.
_CLEAR_FOCUSED_JS = """
(function () {
  if (document.visibilityState !== 'visible') return 'not visible';
  var el = document.activeElement;
  if (!el) return 'not focused';
  var proto = el instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype
            : el instanceof HTMLInputElement ? HTMLInputElement.prototype : null;
  if (!proto) return 'not an input';
  var setter = Object.getOwnPropertyDescriptor(proto, 'value').set;
  setter.call(el, '');
  el.dispatchEvent(new Event('input', {bubbles: true}));
  el.dispatchEvent(new Event('change', {bubbles: true}));
  return el.value === '' ? 'cleared' : 'not cleared';
})()
"""

# Reads, and changes nothing: what a clear whose reply was lost is checked
# with, since sending the clear again would fire the page's input and change
# events a second time (#875). False, not null, for "not an input": a null
# reads as no answer.
_FOCUSED_VALUE_JS = """
(function () {
  var el = document.activeElement;
  if (el instanceof HTMLInputElement || el instanceof HTMLTextAreaElement) return el.value;
  return false;
})()
"""


#: How long a page has to say whether it is on screen before it is taken to
#: be off it. Some pages never answer: on a phone a Safari tab in the
#: background (#715), and on a simulator a page another inspector connection
#: still holds -- one a process that has since exited opened a session on,
#: and never closed (#716).
VISIBLE_S = 2.0

_VISIBILITY_JS = "document.visibilityState"


def _clear_outcome(result: object) -> bool | None:
    """`_CLEAR_FOCUSED_JS`'s answer as `clear_focused_input` gives it. Any
    string is the script's own answer; anything else is no answer."""
    if isinstance(result, str):
        return result == "cleared"
    return None


class WebInspectorError(RuntimeError):
    """Raised when the inspector channel is unavailable or misbehaves."""


class HandshakeDropped(WebInspectorError):
    """The connection failed during the identifier handshake (#818): the
    daemon closed it, or it errored, before the first reports were read.
    Nothing has been asked of a page yet, so connecting again is safe."""


class ConnectionLost(WebInspectorError):
    """A connection that was working has died: sending or reading failed.

    The cached connection outlives the simulators it reports on, and shutting
    one down kills it. pymobiledevice3 then raises its own
    ConnectionTerminatedError -- no OSError, so nothing caught it -- and the
    dead connection stayed cached: every later web call answered 500 until
    the server restarted. A WebInspectorError, so every caller's path that
    drops the connection takes it.
    """


def find_simulator_sockets() -> list[str]:
    """Return candidate webinspectord simulator socket paths.

    Most of these are dead. Socket files are left behind when a simulator shuts
    down and are never cleaned up - on a machine that has booted a few
    simulators it is normal to find a dozen or more paths with only one live
    listener. Existence tells you nothing; only connecting does.

    They are also not labelled with a UDID, so callers needing a specific device
    must disambiguate by connecting and reading the reported application list.

    Newest first, since the live one is usually the most recently created.

    Both known directories are searched; see `SIM_SOCKET_GLOBS` for why there
    are two. Ordering by mtime across them keeps the newest first regardless
    of which Xcode created it, which matters on a machine that has both.
    """
    paths = {path for pattern in SIM_SOCKET_GLOBS for path in glob.glob(pattern)}
    return sorted(paths, key=lambda p: _mtime(p), reverse=True)


def _mtime(path: str) -> float:
    try:
        return os.stat(path).st_mtime
    except OSError:
        return 0.0


async def _service_over(service_class: Any, sock: socket.socket) -> Any:
    """A pymobiledevice3 ServiceConnection over a connected socket (#551).

    11.43.0 rewrote the class: the constructor takes a stream reader and writer,
    and a raw socket goes through `await ServiceConnection.from_socket(sock)`,
    which takes ownership of it. Before that, `ServiceConnection(sock)` was the
    way. The methods used afterwards -- `send_plist`, `recv_plist`, `close` --
    are async and the same in both, so construction is the only difference.
    Chosen by what the class has, not by version number: pymobiledevice3
    ships several releases a week.
    """
    from_socket = getattr(service_class, "from_socket", None)
    if from_socket is not None:
        return await from_socket(sock)
    return service_class(sock)


class SimulatorWebInspector:
    """A connection to one simulator's Web Inspector channel.

    Usage:

        async with SimulatorWebInspector() as inspector:
            apps = await inspector.connected_applications()
            pages = await inspector.pages(app_id)
    """

    def __init__(self, socket_path: str | None = None, timeout: float = 10.0) -> None:
        self._socket_path = socket_path
        self._timeout = timeout
        self._service: Any = None
        self._sock: socket.socket | None = None
        self._connection_id = str(uuid.uuid4()).upper()
        self._sender_id = str(uuid.uuid4()).upper()
        self._sessions: set[tuple[str, int]] = set()
        self._targets: dict[tuple[str, int], str] = {}
        self._message_id = 0
        self._applications: dict[str, dict] = {}
        #: Set once sending or reading has failed: the connection is dead, and
        #: whoever caches it should open another (`ConnectionLost`).
        self.lost = False

    async def __aenter__(self) -> SimulatorWebInspector:
        await self.connect()
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.close()

    async def connect(self) -> None:
        """Open the socket and complete the identifier handshake."""
        path = self._socket_path
        candidates = [path] if path else find_simulator_sockets()
        sock, chosen, errors = None, None, []
        for candidate in candidates:
            attempt = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            attempt.settimeout(self._timeout)
            try:
                attempt.connect(candidate)
            except OSError as exc:
                attempt.close()
                errors.append(f"{candidate}: {exc}")
                continue
            sock, chosen = attempt, candidate
            break

        if sock is None:
            raise WebInspectorError(
                f"no live webinspectord socket among {len(candidates)} candidate(s). "
                "Socket files persist after a simulator shuts down, so most are stale. "
                f"Tried: {errors[:3]}"
            )

        logger.debug("webinspector: connected via %s", chosen)
        self._socket_path = chosen
        self._sock = sock

        # Imported only once a live socket is in hand. A missing dependency is a
        # less useful thing to report than "no simulator is booted", and the
        # socket probing above needs nothing but the standard library.
        try:
            from pymobiledevice3.service_connection import ServiceConnection
        except ImportError as exc:  # pragma: no cover - dependency is declared
            sock.close()
            self._sock = None
            raise WebInspectorError(
                "pymobiledevice3>=8.0 is required for webview inspection"
            ) from exc

        try:
            self._service = await _service_over(ServiceConnection, sock)
        except Exception as exc:
            # from_socket closes the socket itself when it fails; the old
            # constructor never took it. Either way it is no longer ours to
            # keep, and closing a closed one is harmless.
            self._sock = None
            with contextlib.suppress(Exception):
                if sock.fileno() != -1:
                    sock.close()
            raise WebInspectorError(
                f"could not open a service connection on {chosen}: {exc}"
            ) from exc
        # A connection that drops here escaped as pymobiledevice3's own error
        # -- ConnectionTerminatedError, or an OSError from an older release --
        # which no caller catches, so the route answered 500 and the socket was
        # left open (#818). Caught at the base, closed, and named.
        try:
            await self._send(
                _SEL_REPORT_IDENTIFIER,
                {"WIRConnectionIdentifierKey": self._connection_id},
            )
            await self._drain_handshake()
        except Exception as exc:
            await self.close()
            raise HandshakeDropped(
                f"the Web Inspector closed the connection on {chosen} during the "
                f"handshake: {exc!r}"
            ) from exc
        except BaseException:
            await self.close()
            raise

    async def close(self) -> None:
        """Release the connection, transport included.

        ServiceConnection owns an asyncio transport over the same descriptor.
        Closing only the raw socket leaves that transport polling a descriptor
        the OS is then free to hand to the next socket, and the following
        connect() dies with "File descriptor ... is used by transport" -- so
        one reconnect would poison the inspector until the server restarted.
        """
        # Let go of every page first. A page stays bound to the connection that
        # opened a session on it until that connection says it is done, and
        # closing the socket does not say so: measured on an iOS 27.2
        # simulator, a page another process had inspected answered no later
        # connection -- not even with a refusal -- until a forwardDidClose
        # named the old connection. So a restarted server, or the CLI after
        # it, could not read a page the last one had read.
        try:
            if self._service is not None:
                async with asyncio.timeout(_GOODBYE_S):
                    for application_id, page_id in list(self._sessions):
                        # Nothing can be said on a lost connection -- lost
                        # before the close, or by a goodbye that failed here,
                        # which _release swallows.
                        if self.lost:
                            break
                        await self._release(application_id, page_id)
        except TimeoutError:
            logger.debug("webinspector: saying goodbye to its pages timed out")
        finally:
            service, sock = self._service, self._sock
            self._service = None
            self._sock = None
            # Sessions and targets are keyed to the connection that opened them.
            self._sessions.clear()
            self._targets.clear()
            self._applications.clear()
            if service is not None:
                with contextlib.suppress(Exception):
                    await service.close()
            if sock is not None:
                with contextlib.suppress(Exception):
                    if sock.fileno() != -1:
                        sock.close()

    async def _release(self, application_id: str, page_id: int) -> None:
        """Tell the daemon this connection is done with the page, which it
        otherwise keeps bound here. Best effort: a page that cannot be told is
        no worse off than before."""
        with contextlib.suppress(Exception):
            await self._send(_SEL_FORWARD_DID_CLOSE, {
                "WIRApplicationIdentifierKey": application_id,
                "WIRConnectionIdentifierKey": self._connection_id,
                "WIRPageIdentifierKey": page_id,
                "WIRSenderKey": self._sender_id,
            })

    def _lose(self, exc: BaseException) -> ConnectionLost:
        self.lost = True
        return ConnectionLost(f"the Web Inspector connection was lost: {exc!r}")

    async def _send(self, selector: str, argument: dict) -> None:
        if self._service is None:
            raise self._lose(RuntimeError("not connected"))
        try:
            await self._service.send_plist({"__selector": selector, "__argument": argument})
        except Exception as exc:
            raise self._lose(exc) from exc

    async def _recv_plist(self, timeout: float) -> dict | None:
        """The next message, waiting at most `timeout`: TimeoutError when none
        came, which is an answer, and `ConnectionLost` when the connection
        failed, which is not. TimeoutError is an OSError, so it is let through
        before anything else is caught."""
        if self._service is None:
            raise self._lose(RuntimeError("not connected"))
        from pymobiledevice3.exceptions import ProtocolError

        try:
            return await asyncio.wait_for(self._service.recv_plist(), timeout=timeout)
        except TimeoutError:
            raise
        except ProtocolError as exc:
            # A message that is no plist, read whole: the stream is intact, so
            # the connection is not lost, and its pages can still be released
            # when it closes (CodeRabbit on #858).
            raise WebInspectorError(f"the Web Inspector sent a message that could not "
                                    f"be read: {exc}") from exc
        except Exception as exc:
            raise self._lose(exc) from exc

    async def _recv(self) -> dict | None:
        try:
            return await self._recv_plist(self._timeout)
        except TimeoutError:
            return None

    async def _drain_handshake(self, settle: float = 1.5) -> None:
        """Read the burst of reports the daemon sends after identification.

        Applications do not all arrive at once: the first
        `_rpc_reportConnectedApplicationList:` is often partial, with further
        apps following as `_rpc_applicationConnected:`. Stopping at the first
        list therefore misses hosts - including, in practice, the one actually
        showing web content. Drain until the channel goes quiet instead.
        """
        deadline = asyncio.get_running_loop().time() + settle
        while asyncio.get_running_loop().time() < deadline:
            remaining = deadline - asyncio.get_running_loop().time()
            try:
                message = await self._recv_plist(remaining)
            except TimeoutError:
                break
            if message is None:
                break
            self._absorb(message)

    def _absorb(self, message: dict) -> None:
        selector = message.get("__selector")
        argument = message.get("__argument") or {}
        if selector == "_rpc_reportConnectedApplicationList:":
            self._applications.update(argument.get("WIRApplicationDictionaryKey") or {})
        elif selector in ("_rpc_applicationConnected:", "_rpc_applicationUpdated:"):
            app_id = argument.get("WIRApplicationIdentifierKey")
            if app_id:
                self._applications[app_id] = argument
        elif selector == "_rpc_applicationDisconnected:":
            self._applications.pop(argument.get("WIRApplicationIdentifierKey"), None)
        else:
            logger.debug("webinspector: unhandled selector %s", selector)

    async def connected_applications(self, refresh: bool = True) -> list[dict]:
        """Applications the inspector can see, newest state first.

        The list is built from what the daemon has told us, and it tells us
        proactively -- an app that launches after this connection was made
        arrives as an `_rpc_applicationConnected:` that nobody has read yet. On
        a long-lived connection that means the cache silently describes the
        world as it was at connect time: measured, an SFSafariViewController
        opened later was absent entirely, so a caller concluded there was no
        inspectable page and fell back to a route costing a thousand times more.

        So the channel is drained first, briefly. Cheap next to being wrong.

        A lost connection answers nothing, refreshed or not: its cache may be
        empty, and "no web page on screen" would be false.
        """
        if self.lost:
            raise ConnectionLost("the Web Inspector connection was lost")
        if refresh and self._service is not None:
            try:
                await self._drain_handshake(settle=_REFRESH_SETTLE)
            except ConnectionLost:
                # A dead connection is said, not answered from a cache that may
                # be empty: "no web page on screen" would be false. Every caller
                # catches it and opens another connection.
                raise
            except Exception:
                # Best effort for anything else: a message the refresh could
                # not read does not make the list wrong.
                logger.debug("webinspector: could not refresh the application "
                             "list; answering from cache", exc_info=True)
        return [
            {
                "application_id": app_id,
                "bundle_id": info.get("WIRApplicationBundleIdentifierKey"),
                "name": info.get("WIRApplicationNameKey"),
                "proxy": bool(info.get("WIRIsApplicationProxyKey")),
            }
            for app_id, info in self._applications.items()
        ]

    async def _open_session(self, application_id: str, page_id: int) -> None:
        session = (application_id, page_id)
        if session in self._sessions:
            return
        await self._send(_SEL_FORWARD_SOCKET_SETUP, {
            "WIRApplicationIdentifierKey": application_id,
            "WIRConnectionIdentifierKey": self._connection_id,
            "WIRPageIdentifierKey": page_id,
            "WIRSenderKey": self._sender_id,
        })
        self._sessions.add(session)

    async def _send_to_page(
        self, application_id: str, page_id: int, message: dict,
    ) -> None:
        await self._send(_SEL_FORWARD_SOCKET_DATA, {
            "WIRApplicationIdentifierKey": application_id,
            "WIRConnectionIdentifierKey": self._connection_id,
            "WIRPageIdentifierKey": page_id,
            "WIRSenderKey": self._sender_id,
            "WIRSocketDataKey": json.dumps(message).encode(),
        })

    async def _forward(
        self, application_id: str, page_id: int, method: str, params: dict | None = None,
        timeout: float | None = None, on_event: Callable[[dict], None] | None = None,
    ) -> dict | None:
        """Send one WebKit protocol message to a page and wait for its reply.

        Messages are wrapped in `Target.sendMessageToTarget` and replies arrive
        inside `Target.dispatchMessageFromTarget`. Sending a bare
        `Runtime.evaluate` is answered with

            {"error": {"code": -32601, "message": "'Runtime' domain was not
             found"}}

        which reads as "this WebKit has no JavaScript" rather than "you skipped
        a layer". The target id comes from the `Target.targetCreated` event the
        page emits when the session opens, so the session has to be established
        and drained before anything can be sent.

        Replies are matched on the inner message id. WebKit messages carry
        their own ids, unlike the sim-bridge wire protocol, so pairing by
        arrival order is unnecessary here — and would be wrong, since the
        daemon interleaves unrelated events.
        """
        session = (application_id, page_id)
        # One deadline for the whole exchange: finding the target and the reply
        # share `timeout`, or a target found late would start the reply's wait
        # afresh and double it (CodeRabbit on #717).
        deadline = asyncio.get_running_loop().time() + (timeout or self._timeout)
        await self._open_session(application_id, page_id)

        if session not in self._targets:
            target_id = await self._await_target(application_id, page_id, deadline)
            if target_id is None:
                # Drop the session too. Setup is skipped when the session is
                # cached, and Target.targetCreated is only announced when it is
                # established — so keeping a session whose target never arrived
                # means every later call waits for an event that cannot come.
                # Let go of the page first: the socket setup bound it to this
                # connection whether or not its target arrived, and once out
                # of `_sessions` nothing would release it (CodeRabbit on #717).
                await self._release(application_id, page_id)
                self._sessions.discard(session)
                logger.debug("webinspector: no target for page %s", page_id)
                return None
            self._targets[session] = target_id

        self._message_id += 1
        inner_id = self._message_id
        inner = {"id": inner_id, "method": method, "params": params or {}}

        self._message_id += 1
        await self._send_to_page(application_id, page_id, {
            "id": self._message_id,
            "method": "Target.sendMessageToTarget",
            "params": {"targetId": self._targets[session], "message": json.dumps(inner)},
        })

        while asyncio.get_running_loop().time() < deadline:
            decoded = await self._next_page_message(page_id, deadline)
            if decoded is None:
                return None
            if decoded.get("method") == "Target.dispatchMessageFromTarget":
                raw_inner = (decoded.get("params") or {}).get("message")
                try:
                    unwrapped = json.loads(raw_inner) if raw_inner else None
                except ValueError:
                    continue
                if unwrapped and unwrapped.get("id") == inner_id:
                    return unwrapped
                # An event the page sent while the reply was on its way: a
                # caller that asked for them gets it, rather than its being
                # dropped with the rest (#714).
                if on_event is not None and unwrapped and "method" in unwrapped:
                    on_event(unwrapped)
        return None

    async def _next_page_message(self, page_id: int, deadline: float) -> dict | None:
        """The next decoded protocol message from one page, ignoring the rest.

        The page id filter is not decoration. An app can have several
        inspectable pages — Metatext has two, a YouTube embed and the instance
        picker — and every one of them announces its own Target.targetCreated
        on the shared connection. Without this, opening a session on one page
        can cache another page's target id and then send every message to the
        wrong document.
        """
        while asyncio.get_running_loop().time() < deadline:
            remaining = deadline - asyncio.get_running_loop().time()
            try:
                message = await self._recv_plist(remaining)
            except TimeoutError:
                return None
            if message is None:
                return None
            if message.get("__selector") != _SEL_APPLICATION_SENT_DATA:
                self._absorb(message)
                continue
            argument = message.get("__argument") or {}
            if argument.get("WIRPageIdentifierKey") not in (None, page_id):
                continue  # another page's traffic on the shared connection
            raw = argument.get("WIRMessageDataKey")
            if not raw:
                continue
            try:
                return json.loads(bytes(raw).decode())
            except (ValueError, UnicodeDecodeError):
                continue
        return None

    async def _await_target(self, application_id: str, page_id: int,
                            deadline: float) -> str | None:
        """Read the target id the page announces after its session opens, by
        `deadline` (the event loop's clock)."""
        while asyncio.get_running_loop().time() < deadline:
            decoded = await self._next_page_message(page_id, deadline)
            if decoded is None:
                return None
            if decoded.get("method") == "Target.targetCreated":
                info = (decoded.get("params") or {}).get("targetInfo") or {}
                target = info.get("targetId")
                if target:
                    return str(target)
        return None

    async def evaluate(self, application_id: str, page_id: int, expression: str,
                       timeout: float | None = None) -> object:
        """Run JavaScript in a page and return the decoded result, or None when
        it does not answer within `timeout` (default: the connection's)."""
        reply = await self._forward(application_id, page_id, "Runtime.evaluate", {
            "expression": expression,
            "returnByValue": True,
        }, timeout)
        if not reply:
            return None
        result = ((reply.get("result") or {}).get("result") or {})
        return result.get("value")

    async def page_contents(self, application_id: str, page_id: int) -> dict | None:
        """Every addressable element in a page, with page-space geometry.

        Coordinates are relative to the page viewport, not the screen. A caller
        wanting to touch them has to anchor the two, which one accessibility
        hit-test is enough to do.
        """
        raw = await self.evaluate(application_id, page_id, _COLLECT_JS)
        if not raw:
            return None
        try:
            return json.loads(raw) if isinstance(raw, str) else raw
        except ValueError:
            return None

    async def send_command(self, application_id: str, page_id: int, method: str,
                           params: dict, timeout: float | None = None) -> dict | None:
        """One WebKit protocol message to the page, and its reply message --
        `{"result": ...}` or `{"error": ...}` -- or None when it did not
        answer within `timeout` (default: the connection's)."""
        return await self._forward(application_id, page_id, method, params, timeout)

    async def console_history(self, application_id: str, page_id: int,
                              timeout: float | None = None) -> list[dict] | None:
        """The page's recent console messages, as WebKit replays them when the
        Console domain is enabled -- before it answers the enable (#714). None
        when the page did not answer. The domain is disabled again after, so
        nothing streams in between reads."""
        from server.device.web.console import Collector

        collector = Collector()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + (timeout or self._timeout)
        try:
            reply = await self._forward(application_id, page_id, "Console.enable", {},
                                        timeout, on_event=collector.on_event)
            if reply is None:
                return None
            # What is left of the read's own budget, not a second one -- with a
            # short floor, since skipping the disable would leave the domain
            # streaming into this connection (CodeRabbit on #722).
            with contextlib.suppress(Exception):
                await self._forward(application_id, page_id, "Console.disable", {},
                                    max(deadline - loop.time(), _DISABLE_FLOOR_S))
            return collector.messages
        finally:
            # Nothing stays attached to the page after a read: a page stays
            # bound to the connection that opened it until it is let go, so
            # Safari's Develop menu could not open it while quern ran
            # (CodeRabbit on #722). The next call opens a session afresh.
            await self._release(application_id, page_id)
            self._sessions.discard((application_id, page_id))
            self._targets.pop((application_id, page_id), None)

    async def on_screen(self, application_id: str, page_id: int) -> bool:
        """Whether the page says it is visible, within `VISIBLE_S`.

        Asked in a script that changes nothing, so a page that answers late,
        or runs what it was sent once whatever held it lets go, is left
        nothing that acts.
        """
        return await self.evaluate(application_id, page_id, _VISIBILITY_JS,
                                   timeout=VISIBLE_S) == "visible"

    async def clear_focused_input(self, application_id: str, page_id: int) -> bool | None:
        """Empty the focused input on a page: True if it emptied, False if the
        page answered that it did not, None if it did not answer.

        None is not a miss (#875). The script may have run and emptied the
        field with only its reply lost, so a caller does not send it again;
        `focused_input_value` asks what happened without writing.

        Scoped to whatever has focus, and only on a page that is on screen: a
        Safari tab in the background keeps its input focused, and was emptied
        in place of the field the caller meant (#716). Callers ask `on_screen`
        first, so nothing is sent to a page that would run it later.
        """
        return _clear_outcome(
            await self.evaluate(application_id, page_id, _CLEAR_FOCUSED_JS))

    async def focused_input_value(self, application_id: str, page_id: int) -> str | None:
        """The focused input's value, or None when the page does not answer
        within `VISIBLE_S` or nothing focused is an input. Changes nothing."""
        value = await self.evaluate(application_id, page_id, _FOCUSED_VALUE_JS,
                                    timeout=VISIBLE_S)
        return value if isinstance(value, str) else None

    async def pages(self, application_id: str) -> list[dict]:
        """Inspectable pages within one application.

        An application with no inspectable webviews returns an empty list. That
        usually means the app has not set `isInspectable`, not that it has no
        web content.
        """
        await self._send(_SEL_FORWARD_GET_LISTING, {
            "WIRConnectionIdentifierKey": self._connection_id,
            "WIRApplicationIdentifierKey": application_id,
        })
        # Bounded by time, not message count. The daemon interleaves unrelated
        # reports, and a busy one can emit more than a handful before the
        # listing arrives - a fixed iteration cap silently returns "no pages"
        # for an app that has them. Same reasoning as _drain_handshake.
        deadline = asyncio.get_running_loop().time() + self._timeout
        while asyncio.get_running_loop().time() < deadline:
            remaining = deadline - asyncio.get_running_loop().time()
            try:
                message = await self._recv_plist(remaining)
            except TimeoutError:
                break
            if message is None:
                break
            argument = message.get("__argument") or {}
            # Only this application's listing. The daemon also sends listings
            # nobody asked for -- measured, Safari's twice as it navigated --
            # and taking the first that came made another app's pages this
            # one's, or this app's pages none.
            if (message.get("__selector") == "_rpc_applicationSentListing:"
                    and argument.get("WIRApplicationIdentifierKey") in (None, application_id)):
                listing = argument.get("WIRListingKey") or {}
                return [
                    {
                        "page_id": info.get("WIRPageIdentifierKey"),
                        "title": info.get("WIRTitleKey"),
                        "url": info.get("WIRURLKey"),
                    }
                    for info in listing.values()
                ]
            self._absorb(message)
        return []


# The webinspectord socket carries no UDID, but an application id is the host
# app's pid, and every simulator process descends from a `launchd_sim` whose
# command line names the device directory. That is enough to tell which
# simulator a connection is actually reporting on.
_LAUNCHD_SIM_UDID = re.compile(
    r"/CoreSimulator/Devices/([0-9A-Fa-f-]{36})/", re.IGNORECASE)

_MAX_PARENT_WALK = 8


async def _process_field(pid: str, field: str) -> str:
    proc = await asyncio.create_subprocess_exec(
        "ps", "-o", f"{field}=", "-p", pid,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    out, _ = await proc.communicate()
    return out.decode(errors="replace").strip()


async def simulator_udid_for_application(application_id: str) -> str | None:
    """Which simulator an inspector application belongs to, or None if unknown."""
    if not application_id or not application_id.startswith("PID:"):
        return None
    pid = application_id[4:].strip()
    if not pid.isdigit():
        return None
    for _ in range(_MAX_PARENT_WALK):
        command = await _process_field(pid, "command")
        match = _LAUNCHD_SIM_UDID.search(command)
        if match:
            return match.group(1).upper()
        parent = await _process_field(pid, "ppid")
        if not parent.isdigit() or parent in ("0", "1") or parent == pid:
            return None
        pid = parent
    return None
