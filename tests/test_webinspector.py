"""Tests for simulator Web Inspector socket discovery.

The protocol paths need a booted simulator, so they are not unit-testable here.
What is worth locking down is the socket selection, because the failure it
guards against is silent: stale socket files outnumber live ones on any machine
that has booted more than one simulator.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import socket

import pytest

from server.device.web import webinspector


def test_find_sockets_returns_newest_first(tmp_path, monkeypatch):
    older = tmp_path / "com.apple.launchd.AAA" / "com.apple.webinspectord_sim.socket"
    newer = tmp_path / "com.apple.launchd.BBB" / "com.apple.webinspectord_sim.socket"
    for p in (older, newer):
        p.parent.mkdir(parents=True)
        p.write_text("")
    os.utime(older, (1_000, 1_000))
    os.utime(newer, (2_000, 2_000))

    monkeypatch.setattr(
        webinspector,
        "SIM_SOCKET_GLOBS",
        (str(tmp_path / "com.apple.launchd.*" / "com.apple.webinspectord_sim.socket"),),
    )
    assert webinspector.find_simulator_sockets() == [str(newer), str(older)]


def test_find_sockets_empty_when_none_present(tmp_path, monkeypatch):
    monkeypatch.setattr(
        webinspector, "SIM_SOCKET_GLOBS", (str(tmp_path / "nope" / "*.socket"),),
    )
    assert webinspector.find_simulator_sockets() == []


async def test_connect_reports_how_many_candidates_were_dead(tmp_path, monkeypatch):
    """A dead socket file must not be mistaken for an absent simulator."""
    dead = tmp_path / "com.apple.launchd.AAA" / "com.apple.webinspectord_sim.socket"
    dead.parent.mkdir(parents=True)
    dead.write_text("")
    monkeypatch.setattr(
        webinspector,
        "SIM_SOCKET_GLOBS",
        (str(tmp_path / "com.apple.launchd.*" / "com.apple.webinspectord_sim.socket"),),
    )

    inspector = webinspector.SimulatorWebInspector()
    try:
        await inspector.connect()
    except webinspector.WebInspectorError as exc:
        assert "1 candidate" in str(exc)
        assert "stale" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("expected WebInspectorError")


# ------------------------------------------------- attributing a connection

async def test_an_application_is_traced_to_its_simulator(monkeypatch):
    """The application id is the app's host pid, and simulator processes descend
    from a launchd_sim whose command line names the device directory."""
    udid = "F5AF3736-C05F-493F-AA52-CA883B13B18C"
    tree = {
        "91962": {"command": "/…/Metatext.app/Metatext", "ppid": "28860"},
        "28860": {"command": f"launchd_sim /…/CoreSimulator/Devices/{udid}/data/var/run/x.plist",
                  "ppid": "1"},
    }

    async def fake_field(pid, field):
        return tree.get(pid, {}).get(field, "")

    monkeypatch.setattr(webinspector, "_process_field", fake_field)
    assert await webinspector.simulator_udid_for_application("PID:91962") == udid


async def test_a_process_outside_any_simulator_is_not_attributed(monkeypatch):
    async def fake_field(pid, field):
        return {"command": "/usr/bin/something", "ppid": "1"}[field]

    monkeypatch.setattr(webinspector, "_process_field", fake_field)
    assert await webinspector.simulator_udid_for_application("PID:5") is None


async def test_a_parent_walk_cannot_loop_forever(monkeypatch):
    """A cycle in reported parents must terminate rather than hang the request.

    The mock raises once the walk runs long, so a regressed guard fails here
    instead of looping forever -- an assertion after the call could never run.
    """
    calls = []

    async def fake_field(pid, field):
        calls.append(pid)
        if len(calls) > 40:
            raise AssertionError("parent walk did not terminate on a cycle")
        # A two-node cycle: 777 -> 888 -> 777. A self-parent would be caught by
        # the parent == pid check without ever exercising the bounded walk.
        return {"command": "no udid here",
                "ppid": "888" if pid == "777" else "777"}[field]

    monkeypatch.setattr(webinspector, "_process_field", fake_field)
    assert await webinspector.simulator_udid_for_application("PID:777") is None


async def test_non_pid_application_ids_are_not_attributed():
    assert await webinspector.simulator_udid_for_application("com.example.app") is None
    assert await webinspector.simulator_udid_for_application("") is None


# ------------------------------------------------- releasing the connection

class _FakeService:
    def __init__(self):
        self.closed = False

    async def close(self):
        self.closed = True


class _FakeSock:
    def __init__(self):
        self.closed = False

    def fileno(self):
        return -1 if self.closed else 11

    def close(self):
        self.closed = True


async def test_closing_releases_the_service_transport_not_just_the_socket():
    """ServiceConnection owns an asyncio transport over the same descriptor.

    Closing only the raw socket leaves that transport polling a descriptor the
    OS may reissue, and the next connect() then fails with "File descriptor ...
    is used by transport" -- one reconnect poisoning the inspector until the
    server restarts. Reproduced live during an OAuth flow.
    """
    inspector = webinspector.SimulatorWebInspector()
    service, sock = _FakeService(), _FakeSock()
    inspector._service, inspector._sock = service, sock

    await inspector.close()

    assert service.closed, "the transport was left polling the descriptor"
    assert inspector._service is None
    assert inspector._sock is None


async def test_closing_forgets_state_tied_to_the_old_connection():
    """Sessions and targets are keyed to the connection that opened them; a
    reconnect that kept them would address pages through a dead session."""
    inspector = webinspector.SimulatorWebInspector()
    inspector._service, inspector._sock = _FakeService(), _FakeSock()
    inspector._sessions.add(("PID:1", 1))
    inspector._targets[("PID:1", 1)] = "target"
    inspector._applications["PID:1"] = {"bundle_id": "x"}

    await inspector.close()

    assert not inspector._sessions
    assert not inspector._targets
    assert not inspector._applications


class _RecordingService(_FakeService):
    def __init__(self, fail=False):
        super().__init__()
        self.sent, self.fail = [], fail

    async def send_plist(self, message):
        if self.fail:
            raise OSError("gone")
        assert not self.closed, "sent after the connection was closed"
        self.sent.append(message)


async def test_closing_lets_go_of_every_page_it_opened():
    """A page stays bound to the connection that opened a session on it until
    that connection says it is done. Measured on an iOS 27.2 simulator: after a
    process exited without saying so, the page answered no later connection,
    until a forwardDidClose named the old one."""
    inspector = webinspector.SimulatorWebInspector()
    service = _RecordingService()
    inspector._service, inspector._sock = service, _FakeSock()
    inspector._sessions.update({("PID:1", 1), ("PID:1", 17)})

    await inspector.close()

    released = sorted((m["__argument"]["WIRApplicationIdentifierKey"],
                       m["__argument"]["WIRPageIdentifierKey"])
                      for m in service.sent if m["__selector"] == "_rpc_forwardDidClose:")
    assert released == [("PID:1", 1), ("PID:1", 17)]
    assert {m["__argument"]["WIRConnectionIdentifierKey"] for m in service.sent} == {
        inspector._connection_id}
    assert service.closed


async def test_a_connection_that_cannot_say_goodbye_still_closes():
    inspector = webinspector.SimulatorWebInspector()
    service = _RecordingService(fail=True)
    inspector._service, inspector._sock = service, _FakeSock()
    inspector._sessions.add(("PID:1", 1))

    await inspector.close()

    assert service.closed and inspector._service is None


async def test_closing_twice_is_harmless():
    inspector = webinspector.SimulatorWebInspector()
    inspector._service, inspector._sock = _FakeService(), _FakeSock()
    await inspector.close()
    await inspector.close()


async def test_a_service_that_fails_to_close_still_releases_the_socket():
    """Otherwise a raising transport would strand the descriptor for good."""
    class Exploding:
        async def close(self):
            raise OSError("already gone")

    inspector = webinspector.SimulatorWebInspector()
    sock = _FakeSock()
    inspector._service, inspector._sock = Exploding(), sock
    await inspector.close()
    assert sock.closed
    assert inspector._service is None


def test_both_socket_directories_are_searched(tmp_path, monkeypatch):
    """#184: Xcode 27 publishes the socket under /private/var/tmp, and quern
    looked only in /private/tmp — so every candidate it found predated the
    upgrade and `get_web_content` had no transport at all.

    Measured on the machine that reported it: 11 dead sockets in the old
    directory, and the live one in the new.
    """
    old_dir = tmp_path / "private" / "tmp" / "com.apple.launchd.OLD"
    new_dir = tmp_path / "private" / "var" / "tmp" / "com.apple.launchd.NEW"
    old = old_dir / "com.apple.webinspectord_sim.socket"
    new = new_dir / "com.apple.webinspectord_sim.socket"
    for p in (old, new):
        p.parent.mkdir(parents=True)
        p.write_text("")
    os.utime(old, (1_000, 1_000))
    os.utime(new, (2_000, 2_000))

    monkeypatch.setattr(webinspector, "SIM_SOCKET_GLOBS", (
        str(tmp_path / "private" / "var" / "tmp" / "com.apple.launchd.*"
            / "com.apple.webinspectord_sim.socket"),
        str(tmp_path / "private" / "tmp" / "com.apple.launchd.*"
            / "com.apple.webinspectord_sim.socket"),
    ))

    found = webinspector.find_simulator_sockets()
    assert str(new) in found, "the new location was not searched"
    assert str(old) in found, "the old location stopped being searched"
    assert found == [str(new), str(old)], "not newest-first across both"


def test_a_socket_found_by_both_patterns_is_listed_once(tmp_path, monkeypatch):
    """The two patterns can overlap on a machine where one path is a symlink
    to the other; a duplicate would be dialled twice for no reason."""
    sock = tmp_path / "com.apple.launchd.AAA" / "com.apple.webinspectord_sim.socket"
    sock.parent.mkdir(parents=True)
    sock.write_text("")
    pattern = str(tmp_path / "com.apple.launchd.*" / "com.apple.webinspectord_sim.socket")
    monkeypatch.setattr(webinspector, "SIM_SOCKET_GLOBS", (pattern, pattern))

    assert webinspector.find_simulator_sockets() == [str(sock)]


def test_both_real_socket_directories_are_configured():
    """The bug was the constant, not the search.

    Quern looked only under `/private/tmp` while Xcode 27 publishes the
    socket under `/private/var/tmp` (#184). Every test above patches
    `SIM_SOCKET_GLOBS`, so none of them can see that — this one asserts the
    shipped value, and it is the one that fails if the new location is
    dropped again.

    Measured on the reporting machine: 11 stale sockets in the old
    directory, the live one in the new, and launchd naming the new path via
    `launchctl print system/com.apple.webinspectord`.
    """
    globs = webinspector.SIM_SOCKET_GLOBS
    assert any(g.startswith("/private/var/tmp/") for g in globs), (
        f"the Xcode 27 location is not searched: {globs}"
    )
    assert any(g.startswith("/private/tmp/") for g in globs), (
        f"the pre-Xcode-27 location stopped being searched: {globs}"
    )
    assert all(
        g.endswith("/com.apple.webinspectord_sim.socket") for g in globs
    ), f"a pattern does not name the socket: {globs}"


# ── #551: pymobiledevice3 11.43 changed how a ServiceConnection is made ──

class _OldStyleService:
    """Before 11.43: the constructor took the socket."""

    def __init__(self, sock):
        self.sock = sock


class _NewStyleService:
    """11.43 and later: `from_socket` takes the socket; the constructor takes
    a reader and writer, so passing a socket fails as it does for real."""

    made_from: list = []

    def __init__(self, reader, writer, mux_device=None):
        self.reader, self.writer = reader, writer

    @classmethod
    async def from_socket(cls, sock):
        cls.made_from.append(sock)
        return cls("reader", "writer")


async def test_the_old_constructor_is_used_when_there_is_no_from_socket():
    sock = object()
    service = await webinspector._service_over(_OldStyleService, sock)
    assert service.sock is sock


async def test_from_socket_is_used_when_the_class_has_it():
    sock = object()
    _NewStyleService.made_from = []
    service = await webinspector._service_over(_NewStyleService, sock)
    assert _NewStyleService.made_from == [sock]
    assert (service.reader, service.writer) == ("reader", "writer")


def _listening_unix_socket():
    """A live socket for connect() to reach. Short path: macOS caps AF_UNIX
    paths at 104 bytes, which pytest's tmp_path can exceed."""
    import tempfile
    path = os.path.join(tempfile.mkdtemp(dir="/tmp"), "wi.sock")
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(path)
    server.listen(1)
    return server, path


async def test_a_failed_from_socket_is_a_webinspector_error_and_drops_the_socket(monkeypatch):
    """from_socket closes the socket itself when it fails, so connect() must
    let go of it rather than keep or reuse it."""
    import pymobiledevice3.service_connection as sc

    class Failing(_NewStyleService):
        @classmethod
        async def from_socket(cls, sock):
            sock.close()
            raise ConnectionError("device went away")

    monkeypatch.setattr(sc, "ServiceConnection", Failing)
    server, path = _listening_unix_socket()
    try:
        inspector = webinspector.SimulatorWebInspector(socket_path=path)
        with pytest.raises(webinspector.WebInspectorError, match="device went away"):
            await inspector.connect()
        assert inspector._sock is None and inspector._service is None
    finally:
        server.close()


async def test_the_installed_pymobiledevice3_makes_a_working_connection():
    """The real class, whatever version is installed: two connections over a
    socket pair, one plist across. CI installs the newest pymobiledevice3, so
    a release that changes construction again fails here rather than in a
    user's install -- 11.43 broke `ServiceConnection(sock)` and nothing here
    noticed, because every test used a stand-in."""
    from pymobiledevice3.service_connection import ServiceConnection

    a, b = socket.socketpair()
    left = await webinspector._service_over(ServiceConnection, a)
    right = await webinspector._service_over(ServiceConnection, b)
    try:
        await left.send_plist({"__selector": "_rpc_reportIdentifier:", "n": 1})
        got = await asyncio.wait_for(right.recv_plist(), timeout=5)
        assert got == {"__selector": "_rpc_reportIdentifier:", "n": 1}
    finally:
        for service in (left, right):
            with contextlib.suppress(Exception):
                await service.close()
        for sock in (a, b):
            with contextlib.suppress(Exception):
                sock.close()


# -- what is on screen (#716) ------------------------------------------------------


async def test_on_screen_asks_with_its_own_short_bound(monkeypatch):
    """A page another connection holds never answers, and the connection's
    10 s each held a clear behind it. The probe has VISIBLE_S, and only
    "visible" is."""
    from server.device.web import webinspector as wi

    inspector = wi.SimulatorWebInspector()
    asked = []

    async def evaluate(app_id, page_id, expression, timeout=None):
        asked.append((expression, timeout))
        return {1: "hidden", 2: "visible", 3: None}[page_id]
    monkeypatch.setattr(inspector, "evaluate", evaluate)

    assert [await inspector.on_screen("PID:9", p) for p in (1, 2, 3)] == [False, True, False]
    assert set(asked) == {("document.visibilityState", wi.VISIBLE_S)}


async def test_a_page_that_never_answers_is_given_up_on_at_the_timeout_asked():
    from server.device.web import webinspector as wi

    class Silent:
        async def send_plist(self, _message):
            pass

        async def recv_plist(self):
            await asyncio.sleep(60)

    inspector = wi.SimulatorWebInspector(timeout=10.0)
    inspector._service = Silent()
    started = asyncio.get_running_loop().time()
    assert await inspector.evaluate("PID:9", 17, "1", timeout=0.1) is None
    assert asyncio.get_running_loop().time() - started < 1


def test_the_clear_itself_declines_a_page_off_screen():
    """For a caller that does not ask on_screen first."""
    from server.device.web.webinspector import _CLEAR_FOCUSED_JS

    first = _CLEAR_FOCUSED_JS.strip().splitlines()[1]
    assert "visibilityState !== 'visible'" in first and "return" in first


async def test_a_page_that_takes_the_message_and_never_replies_is_given_up_on_too():
    from server.device.web import webinspector as wi

    created = {"__selector": wi._SEL_APPLICATION_SENT_DATA, "__argument": {
        "WIRPageIdentifierKey": 17, "WIRMessageDataKey": json.dumps(
            {"method": "Target.targetCreated",
             "params": {"targetInfo": {"targetId": "page-17"}}}).encode()}}

    class TargetThenSilence:
        def __init__(self):
            self.queue = [created]

        async def send_plist(self, _message):
            pass

        async def recv_plist(self):
            if self.queue:
                return self.queue.pop(0)
            await asyncio.sleep(60)

    inspector = wi.SimulatorWebInspector(timeout=10.0)
    inspector._service = TargetThenSilence()
    started = asyncio.get_running_loop().time()
    assert await inspector.evaluate("PID:9", 17, "1", timeout=0.1) is None
    assert inspector._targets[("PID:9", 17)] == "page-17"      # it got that far
    assert asyncio.get_running_loop().time() - started < 1


async def test_a_target_found_late_leaves_the_reply_only_what_is_left():
    """Finding the target and the reply share one deadline: a target found at
    0.3 s of 0.4 left the reply 0.1 s, not another 0.4 (CodeRabbit on #717)."""
    from server.device.web import webinspector as wi

    created = {"__selector": wi._SEL_APPLICATION_SENT_DATA, "__argument": {
        "WIRPageIdentifierKey": 17, "WIRMessageDataKey": json.dumps(
            {"method": "Target.targetCreated",
             "params": {"targetInfo": {"targetId": "page-17"}}}).encode()}}

    class SlowTarget:
        def __init__(self):
            self.sent = False

        async def send_plist(self, _message):
            pass

        async def recv_plist(self):
            if not self.sent:
                self.sent = True
                await asyncio.sleep(0.3)
                return created
            await asyncio.sleep(60)

    inspector = wi.SimulatorWebInspector(timeout=10.0)
    inspector._service = SlowTarget()
    started = asyncio.get_running_loop().time()
    assert await inspector.evaluate("PID:9", 17, "1", timeout=0.4) is None
    assert inspector._targets[("PID:9", 17)] == "page-17"
    assert asyncio.get_running_loop().time() - started < 0.6


async def test_the_server_lets_go_of_its_pages_when_it_stops(monkeypatch):
    """The page a stopped server had read answered no later server: pinned
    against the real lifespan."""
    from server.config import ServerConfig
    from server.device.controller import DeviceController
    from server.lifecycle import network_monitor, update_check
    from server.main import create_app, lifespan

    async def _never(*a, **k):
        return None

    closed: list = []

    async def close(self):
        closed.append(True)

    monkeypatch.setattr(network_monitor, "update_network_state", lambda *a: None)
    monkeypatch.setattr(network_monitor, "network_monitor_loop", _never)
    monkeypatch.setattr(update_check, "periodic_update_check", _never)
    monkeypatch.setattr(DeviceController, "_close_web_inspector", close)
    app = create_app(config=ServerConfig(api_key="k"),
                     enable_oslog=False, enable_crash=False, enable_proxy=False)
    async with lifespan(app):
        assert closed == []

    assert closed == [True]


async def test_a_page_whose_target_never_came_is_released_not_forgotten():
    """The socket setup bound the page whether or not its target arrived; out
    of the sessions without a release, nothing would ever let it go
    (CodeRabbit on #717)."""
    class Silent(_RecordingService):
        async def recv_plist(self):
            await asyncio.sleep(60)

    inspector = webinspector.SimulatorWebInspector(timeout=10.0)
    service = Silent()
    inspector._service = service
    assert await inspector.evaluate("PID:1", 17, "1", timeout=0.1) is None
    released = [m["__argument"]["WIRPageIdentifierKey"] for m in service.sent
                if m["__selector"] == "_rpc_forwardDidClose:"]
    assert released == [17]
    assert ("PID:1", 17) not in inspector._sessions


async def test_closing_does_not_wait_forever_on_a_peer_that_stopped_reading(monkeypatch):
    """A blocked goodbye held the server's shutdown, and the rest of it --
    proxy, adapters, system proxy -- never ran (CodeRabbit on #717)."""
    monkeypatch.setattr(webinspector, "_GOODBYE_S", 0.1)

    class Blocked(_RecordingService):
        async def send_plist(self, message):
            await asyncio.sleep(60)

    inspector = webinspector.SimulatorWebInspector()
    service = Blocked()
    inspector._service, inspector._sock = service, _FakeSock()
    inspector._sessions.update({("PID:1", 1), ("PID:1", 2)})
    await asyncio.wait_for(inspector.close(), 2)
    assert service.closed and inspector._service is None and not inspector._sessions



async def test_a_listing_is_only_the_application_s_it_names():
    """The daemon pushes listings nobody asked for -- Safari's, twice, as it
    navigated -- and the first that came was taken as the answer: another
    app's pages became this one's, or this app's pages none."""
    def listing(app_id, pages):
        return {"__selector": "_rpc_applicationSentListing:", "__argument": {
            "WIRApplicationIdentifierKey": app_id,
            "WIRListingKey": {str(p): {"WIRPageIdentifierKey": p, "WIRURLKey": f"u{p}"}
                              for p in pages}}}

    class Daemon:
        def __init__(self):
            self.queue = [listing("PID:57191", []), listing("PID:51915", [21, 23])]

        async def send_plist(self, _message):
            pass

        async def recv_plist(self):
            if self.queue:
                return self.queue.pop(0)
            await asyncio.sleep(60)

    inspector = webinspector.SimulatorWebInspector(timeout=1.0)
    inspector._service = Daemon()
    pages = await inspector.pages("PID:51915")
    assert [p["page_id"] for p in pages] == [21, 23]


# A connection the daemon drops during the handshake (#818). The real
# pymobiledevice3 class over a real socket, so the error is whatever the
# installed release raises -- the one an issue report could not name.

async def _daemon_that_hangs_up(*, report_first: bool):
    """A Unix socket server that reads the identifier and closes, having
    first sent one application list when `report_first`."""
    import plistlib
    import struct
    import tempfile

    path = os.path.join(tempfile.mkdtemp(dir="/tmp"), "wi.sock")

    async def serve(reader, writer):
        (size,) = struct.unpack(">L", await reader.readexactly(4))
        await reader.readexactly(size)
        if report_first:
            body = plistlib.dumps({
                "__selector": "_rpc_reportConnectedApplicationList:",
                "__argument": {"WIRApplicationDictionaryKey": {}}}, fmt=plistlib.FMT_BINARY)
            writer.write(struct.pack(">L", len(body)) + body)
            await writer.drain()
        writer.close()

    server = await asyncio.start_unix_server(serve, path=path)
    return server, path


@pytest.mark.parametrize("report_first", [False, True])
async def test_a_connection_dropped_in_the_handshake_is_named_and_let_go(report_first):
    server, path = await _daemon_that_hangs_up(report_first=report_first)
    try:
        inspector = webinspector.SimulatorWebInspector(socket_path=path, timeout=5)
        with pytest.raises(webinspector.HandshakeDropped, match="during the handshake"):
            await asyncio.wait_for(inspector.connect(), 10)
        assert inspector._service is None and inspector._sock is None
    finally:
        server.close()
        await server.wait_closed()


def test_a_dropped_handshake_is_a_webinspector_error():
    """What every caller already catches, closing the cached connection and
    answering a DeviceError instead of a 500."""
    assert issubclass(webinspector.HandshakeDropped, webinspector.WebInspectorError)


class _Inspectors:
    """Stands in for SimulatorWebInspector: each connect() takes the next
    outcome, an exception to raise or None to succeed."""

    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.made = 0

    def __call__(self, *a, **k):
        self.made += 1
        outcome = self.outcomes.pop(0)

        class Inspector:
            async def connect(self_inner):
                if outcome is not None:
                    raise outcome
        return Inspector()


async def test_a_dropped_handshake_is_connected_again_once(monkeypatch):
    from server.device.controller import DeviceController

    made = _Inspectors(webinspector.HandshakeDropped("dropped"), None)
    monkeypatch.setattr(webinspector, "SimulatorWebInspector", made)
    ctrl = DeviceController()
    assert await asyncio.wait_for(ctrl._connected_web_inspector(), 10) is ctrl._web_inspector
    assert made.made == 2


async def test_a_second_dropped_handshake_is_reported(monkeypatch):
    from server.device.controller import DeviceController

    made = _Inspectors(webinspector.HandshakeDropped("one"), webinspector.HandshakeDropped("two"))
    monkeypatch.setattr(webinspector, "SimulatorWebInspector", made)
    ctrl = DeviceController()
    with pytest.raises(webinspector.HandshakeDropped, match="two"):
        await asyncio.wait_for(ctrl._connected_web_inspector(), 10)
    assert ctrl._web_inspector is None and made.made == 2


async def test_other_connect_failures_are_not_retried(monkeypatch):
    from server.device.controller import DeviceController

    made = _Inspectors(webinspector.WebInspectorError("no live socket"), None)
    monkeypatch.setattr(webinspector, "SimulatorWebInspector", made)
    ctrl = DeviceController()
    with pytest.raises(webinspector.WebInspectorError, match="no live socket"):
        await asyncio.wait_for(ctrl._connected_web_inspector(), 10)
    assert made.made == 1


# A connection that dies after it was made: a simulator shut down under the
# cached connection. pymobiledevice3 raised its own ConnectionTerminatedError,
# which no caller caught, so the dead connection stayed cached and every later
# web call answered 500 until the server restarted. Over a real socket, so the
# error is whatever the installed release raises.

async def _daemon_that_dies_later():
    """A Unix socket server that completes the handshake, then hangs up when
    `hang_up` is set -- or stays silent, answering nothing, until then."""
    import plistlib
    import struct
    import tempfile

    path = os.path.join(tempfile.mkdtemp(dir="/tmp"), "wi.sock")
    hang_up = asyncio.Event()

    async def serve(reader, writer):
        (size,) = struct.unpack(">L", await reader.readexactly(4))
        await reader.readexactly(size)
        body = plistlib.dumps({
            "__selector": "_rpc_reportConnectedApplicationList:",
            "__argument": {"WIRApplicationDictionaryKey": {
                "PID:1": {"WIRApplicationBundleIdentifierKey": "com.apple.mobilesafari",
                          "WIRApplicationNameKey": "Safari"}}}}, fmt=plistlib.FMT_BINARY)
        writer.write(struct.pack(">L", len(body)) + body)
        await writer.drain()
        await hang_up.wait()
        writer.close()

    server = await asyncio.start_unix_server(serve, path=path)
    return server, path, hang_up


async def _stop(server, hang_up):
    """Stop the daemon even when the test failed before it hung up: its
    handler waits on `hang_up` and `wait_closed` waits on the handler, so a
    failure that skipped `hang_up.set()` hung the run instead of failing it."""
    hang_up.set()
    server.close()
    await asyncio.wait_for(server.wait_closed(), 5)


async def _connected(path):
    inspector = webinspector.SimulatorWebInspector(socket_path=path, timeout=0.5)
    await asyncio.wait_for(inspector.connect(), 10)
    return inspector


async def test_a_connection_that_dies_later_is_lost_not_a_raw_error():
    server, path, hang_up = await _daemon_that_dies_later()
    try:
        inspector = await _connected(path)
        assert not inspector.lost
        hang_up.set()
        await asyncio.sleep(0.1)
        with pytest.raises(webinspector.ConnectionLost, match="lost"):
            await asyncio.wait_for(inspector.pages("PID:1"), 10)
        assert inspector.lost
        # A page session open on it: a goodbye cannot be said, and must not
        # stop the close.
        inspector._sessions.add(("PID:1", 1))
        await asyncio.wait_for(inspector.close(), 10)   # and it still lets go
        assert inspector._service is None and inspector._sock is None
    finally:
        await _stop(server, hang_up)


async def test_a_dead_connection_is_said_not_answered_from_the_cache():
    """The cached list held Safari: answering from it after the connection
    died would send the caller to a page nothing can reach, and an empty cache
    would read as "no web page on screen"."""
    server, path, hang_up = await _daemon_that_dies_later()
    try:
        inspector = await _connected(path)
        hang_up.set()
        await asyncio.sleep(0.1)
        with pytest.raises(webinspector.ConnectionLost):
            await asyncio.wait_for(inspector.connected_applications(), 10)
    finally:
        await _stop(server, hang_up)


async def test_a_silent_connection_is_not_lost():
    """TimeoutError is an OSError: a wait that ends with nothing is an answer,
    and must not be taken for a dead connection."""
    server, path, hang_up = await _daemon_that_dies_later()
    try:
        inspector = await _connected(path)
        assert await asyncio.wait_for(inspector.pages("PID:1"), 10) == []
        apps = await asyncio.wait_for(inspector.connected_applications(), 10)
        assert [a["bundle_id"] for a in apps] == ["com.apple.mobilesafari"]
        assert not inspector.lost
        await inspector.close()
    finally:
        await _stop(server, hang_up)


class _GoodbyeService:
    """A service that records what is sent, failing each send if told to."""

    def __init__(self, fail=None):
        self.sent, self.fail, self.closed = [], fail, False

    async def send_plist(self, message):
        self.sent.append(message["__selector"])
        if self.fail is not None:
            raise self.fail

    async def close(self):
        self.closed = True


def _with_a_page(service, lost):
    inspector = webinspector.SimulatorWebInspector(socket_path="/nonexistent", timeout=0.5)
    inspector._service, inspector.lost = service, lost
    inspector._sessions.add(("PID:1", 1))
    return inspector


async def test_a_lost_connection_says_no_goodbyes():
    """Each goodbye on a dead connection is a send that can only fail; close
    must not spend its time on them."""
    service = _GoodbyeService()
    inspector = _with_a_page(service, lost=True)
    await asyncio.wait_for(inspector.close(), 10)
    assert service.sent == []
    assert service.closed and inspector._service is None


async def test_a_connection_that_dies_while_saying_goodbye_stops_saying_it():
    """Not known to be dead until a goodbye fails: that failure marks it lost,
    the goodbyes to its other pages are not tried, and it still closes."""
    service = _GoodbyeService(fail=BrokenPipeError(32, "Broken pipe"))
    inspector = _with_a_page(service, lost=False)
    inspector._sessions.add(("PID:1", 2))
    await asyncio.wait_for(inspector.close(), 10)
    assert len(service.sent) == 1 and inspector.lost
    assert service.closed and inspector._service is None


async def test_a_message_that_is_no_plist_does_not_lose_the_connection():
    """Read whole, the stream is intact: an unreadable message is an error,
    and the connection's pages are still released when it closes, since a page
    stays bound to the connection that opened it (CodeRabbit on #858)."""
    from pymobiledevice3.exceptions import ProtocolError

    service = _GoodbyeService()

    async def garbled():
        raise ProtocolError("The device sent a reply that is not a valid plist")
    service.recv_plist = garbled
    inspector = _with_a_page(service, lost=False)

    with pytest.raises(webinspector.WebInspectorError) as caught:
        await asyncio.wait_for(inspector._recv_plist(1.0), 10)
    assert not isinstance(caught.value, webinspector.ConnectionLost)
    assert not inspector.lost
    await asyncio.wait_for(inspector.close(), 10)
    assert len(service.sent) == 1                # its page was let go


async def test_a_lost_connection_answers_no_list_even_unrefreshed():
    inspector = webinspector.SimulatorWebInspector(socket_path="/nonexistent", timeout=0.5)
    inspector._applications["PID:1"] = {
        "WIRApplicationBundleIdentifierKey": "com.apple.mobilesafari"}
    inspector.lost = True
    with pytest.raises(webinspector.ConnectionLost):
        await inspector.connected_applications(refresh=False)


def test_a_lost_connection_is_a_webinspector_error():
    assert issubclass(webinspector.ConnectionLost, webinspector.WebInspectorError)


class _Cached:
    """A cached inspector: `lost` as given, counting closes."""

    def __init__(self, lost):
        self.lost = lost
        self.closed = 0

    async def close(self):
        self.closed += 1


async def test_a_lost_cached_connection_is_replaced(monkeypatch):
    """Even by a caller that swallowed the failure: identification's page
    listing catches everything, and kept the dead connection cached."""
    from server.device.controller import DeviceController

    made = _Inspectors(None)
    monkeypatch.setattr(webinspector, "SimulatorWebInspector", made)
    ctrl = DeviceController()
    dead = _Cached(lost=True)
    ctrl._web_inspector = dead
    fresh = await asyncio.wait_for(ctrl._connected_web_inspector(), 10)
    assert fresh is not dead and made.made == 1 and dead.closed == 1


async def test_a_lost_cached_connection_is_closed_when_its_replacement_fails(monkeypatch):
    """Out of the cache, nothing else would close it (CodeRabbit on #858)."""
    from server.device.controller import DeviceController

    made = _Inspectors(OSError("no webinspectord"))
    monkeypatch.setattr(webinspector, "SimulatorWebInspector", made)
    ctrl = DeviceController()
    dead = _Cached(lost=True)
    ctrl._web_inspector = dead
    with pytest.raises(OSError):
        await asyncio.wait_for(ctrl._connected_web_inspector(), 10)
    assert dead.closed == 1 and ctrl._web_inspector is None


async def test_a_working_cached_connection_is_kept(monkeypatch):
    from server.device.controller import DeviceController

    made = _Inspectors()
    monkeypatch.setattr(webinspector, "SimulatorWebInspector", made)
    ctrl = DeviceController()
    alive = _Cached(lost=False)
    ctrl._web_inspector = alive
    assert await asyncio.wait_for(ctrl._connected_web_inspector(), 10) is alive and made.made == 0


# -- the callers: reconnect where nothing has been asked of a page yet ----------------


class _PageInspector:
    """A connected inspector with one Safari page on screen. `fail` names the
    step that raises ConnectionLost: "apps", "command", or None."""

    def __init__(self, fail=None):
        self.fail = fail
        self.lost = False
        self.commands = 0

    async def connected_applications(self):
        if self.fail == "apps":
            self.lost = True
            raise webinspector.ConnectionLost("gone")
        return [{"application_id": "PID:1", "bundle_id": "com.apple.mobilesafari",
                 "name": "Safari", "proxy": False}]

    async def pages(self, app_id):
        return [{"page_id": 1, "title": "t", "url": "http://x/"}]

    async def on_screen(self, app_id, page_id):
        return True

    async def send_command(self, app_id, page_id, method, params, timeout=None):
        self.commands += 1
        if self.fail == "command":
            self.lost = True
            raise webinspector.ConnectionLost("gone")
        return {"result": {"type": "number", "value": 1}}

    async def close(self):
        pass


def _web_controller(monkeypatch, *inspectors):
    from server.device.controller import DeviceController

    queue = list(inspectors)
    monkeypatch.setattr(webinspector, "SimulatorWebInspector", lambda *a, **k: queue.pop(0))
    for inspector in inspectors:
        inspector.connect = lambda: asyncio.sleep(0)
    ctrl = DeviceController()
    ctrl._booted_simulator_count = lambda: asyncio.sleep(0, result=1)
    monkeypatch.setattr(webinspector, "simulator_udid_for_application",
                        lambda _app: asyncio.sleep(0, result="SIM"))
    return ctrl, queue


async def _act(ctrl, acted):
    async def act(page):
        acted.append(1)
        return {"value": await page.send("Runtime.evaluate", {"expression": "1"})}
    return await asyncio.wait_for(ctrl._on_simulator_page("SIM", None, None, 5.0, act), 10)


async def test_a_connection_lost_before_the_page_is_asked_is_made_again(monkeypatch):
    """The first call after a simulator shut down: the cached connection is
    dead, nothing has been asked of a page, and the call succeeds on a new one
    rather than failing once."""
    dead, fresh = _PageInspector(fail="apps"), _PageInspector()
    ctrl, queue = _web_controller(monkeypatch, dead, fresh)
    ctrl._web_inspector = dead
    queue.remove(dead)
    acted: list = []
    result = await _act(ctrl, acted)

    assert result["value"]["result"]["value"] == 1
    assert acted == [1] and fresh.commands == 1
    assert ctrl._web_inspector is fresh


async def test_a_connection_lost_twice_is_reported_and_dropped(monkeypatch):
    from server.models import DeviceError

    first, second = _PageInspector(fail="apps"), _PageInspector(fail="apps")
    ctrl, queue = _web_controller(monkeypatch, first, second)
    ctrl._web_inspector = first
    queue.remove(first)
    with pytest.raises(DeviceError, match="lost|gone"):
        await _act(ctrl, [])
    assert ctrl._web_inspector is None


async def test_a_connection_lost_while_acting_is_not_acted_again(monkeypatch):
    """The page may have run the script already: reported, not retried."""
    from server.models import DeviceError

    dying, spare = _PageInspector(fail="command"), _PageInspector()
    ctrl, queue = _web_controller(monkeypatch, dying, spare)
    ctrl._web_inspector = dying
    queue.remove(dying)
    acted: list = []
    with pytest.raises(DeviceError):
        await _act(ctrl, acted)
    assert acted == [1] and dying.commands == 1 and spare.commands == 0
    assert ctrl._web_inspector is None


def _content_controller(monkeypatch, dead, *fresh):
    """A controller whose cached connection is `dead`, then `fresh` ones."""
    from unittest.mock import AsyncMock, MagicMock

    from server.models import DeviceType

    ctrl, queue = _web_controller(monkeypatch, dead, *fresh)
    ctrl._web_inspector = dead
    queue.remove(dead)
    ctrl.resolve_udid = AsyncMock(return_value="SIM")
    ctrl._device_type_cache["SIM"] = DeviceType.SIMULATOR
    ctrl._native_ui_elements = AsyncMock(return_value=([], "SIM"))
    ctrl._ui_backend = MagicMock()
    return ctrl


async def test_get_web_content_retries_once_in_all(monkeypatch):
    """Read through again after the connection was lost, and that second
    connection answered no pages: its answer is believed, not read a third
    time -- one retry in all (CodeRabbit on #858)."""
    from server.device.web import web_content

    dead, fresh, third = _PageInspector(), _PageInspector(), _PageInspector()
    ctrl = _content_controller(monkeypatch, dead, fresh, third)
    seen = []

    async def collect(udid, bundle_id, describe_point, inspector, native, **_k):
        seen.append(inspector)
        if inspector is dead:
            dead.lost = True
            raise webinspector.ConnectionLost("gone")
        return {"elements": [], "pages": [], "probes": 0, "anchored": False,
                "reason": "no web page"}
    monkeypatch.setattr(web_content, "collect_web_content", collect)

    await asyncio.wait_for(ctrl.get_web_content("SIM"), 10)
    assert seen == [dead, fresh]


async def test_get_web_content_reads_again_on_a_fresh_connection(monkeypatch):
    """A read asks nothing of a page, so a lost connection is read through
    again rather than failed."""
    from unittest.mock import AsyncMock, MagicMock

    from server.device.web import web_content
    from server.models import DeviceType

    dead, fresh = _PageInspector(), _PageInspector()
    ctrl, queue = _web_controller(monkeypatch, dead, fresh)
    ctrl._web_inspector = dead
    queue.remove(dead)
    ctrl.resolve_udid = AsyncMock(return_value="SIM")
    ctrl._device_type_cache["SIM"] = DeviceType.SIMULATOR
    ctrl._native_ui_elements = AsyncMock(return_value=([], "SIM"))
    ctrl._ui_backend = MagicMock()
    seen = []

    async def collect(udid, bundle_id, describe_point, inspector, native, **_k):
        seen.append(inspector)
        if inspector is dead:
            dead.lost = True
            raise webinspector.ConnectionLost("gone")
        return {"elements": [{"AXLabel": "x"}], "pages": [{"page_id": 1}],
                "probes": 0, "anchored": True, "reason": None}
    monkeypatch.setattr(web_content, "collect_web_content", collect)

    result = await asyncio.wait_for(ctrl.get_web_content("SIM"), 10)
    assert seen == [dead, fresh] and result["pages"] == [{"page_id": 1}]
    assert ctrl._web_inspector is fresh
