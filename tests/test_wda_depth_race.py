"""Another request's depth no longer lands between a depth and its read (#880).

WDA's snapshotMaxDepth is one setting on the session, shared by every request
on the device, and a query walks at whatever the session holds when it runs.
A sweep that found its element deep left the session there for the tap's
follow-up lookups, and a shallow read on the same device in between put it
back: the lookup ran shallow and missed. The reverse, a shallow read walking
the full tree because a deep set landed before it, is the same race.

The fake WDA here keeps one session depth and records the depth each read ran
at, so a test can interleave two requests and see which depth each read got.
"""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

import pytest

from server.device.ios.wda_client import WdaBackend

UDID = "PHONE-1"


class _Wda:
    """One WDA session: a depth, and a log of what ran at which depth."""

    def __init__(self, depth: int = 50):
        self.depth = depth
        self.log: list[tuple] = []
        #: Reads to hold open until released: path -> Event.
        self.hold: dict[str, asyncio.Event] = {}
        self.entered: dict[str, asyncio.Event] = {}

    async def request(self, method, udid, path, **kw):
        # A real request suspends on the network, which is where another
        # request's set gets in; one that never yields hides the race. An
        # attribute read arrives last, so a set sent alongside it lands first
        # unless something holds the set back.
        await asyncio.sleep(0.02 if "/attribute/" in path else 0.001)
        if path == "/appium/settings":
            self.depth = kw["json"]["settings"]["snapshotMaxDepth"]
            self.log.append(("set", self.depth))
            return _response({})
        tag = kw.get("json", {}).get("value") or path
        self.log.append(("read", tag, self.depth))
        if tag in self.hold:
            self.entered.setdefault(tag, asyncio.Event()).set()
            # Bounded: a test that fails before releasing it must not leave
            # this read waiting forever.
            await asyncio.wait_for(self.hold[tag].wait(), 5)
            # The walk ran at the depth it started with.
        if "/attribute/" in path:
            return _response({"value": True})
        if path == "/source":
            return _response({"value": {"type": "XCUIElementTypeApplication"}})
        return _response({"value": [{"ELEMENT": f"id-{tag}", "type": "XCUIElementTypeButton",
                                     "label": tag, "name": tag,
                                     "rect": {"x": 0, "y": 0, "width": 10, "height": 10}}]})


def _response(body):
    response = MagicMock()
    response.status_code = 200
    response.json = MagicMock(return_value=body)
    return response


def _client(wda: _Wda) -> WdaBackend:
    client = WdaBackend.__new__(WdaBackend)
    client._current_depth = {UDID: wda.depth}
    client._request = wda.request

    async def ensure_session(_udid):
        return "session"

    client._ensure_session = ensure_session
    client._source_timeout = lambda _u: 10.0
    client._clear_source_timeout = lambda _u: None
    return client


async def _release(wda: _Wda, *tasks: asyncio.Task) -> None:
    """Let every held read go and join the tasks, whether or not the test's
    assertions passed."""
    for event in wda.hold.values():
        event.set()
    await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 5)


def _reads(wda: _Wda, tag: str) -> list[int]:
    return [entry[2] for entry in wda.log if entry[0] == "read" and entry[1] == tag]


async def _in_own_request(coro):
    """Each request runs in its own task, as the server runs them."""
    return await asyncio.create_task(coro)


async def test_a_deep_hits_follow_up_query_runs_deep_after_another_request_went_shallow():
    wda = _Wda()
    client = _client(wda)
    went_shallow = asyncio.Event()
    deep_set = asyncio.Event()

    async def deep_request():
        await client._set_snapshot_depth(UDID, 25)        # the deep hit
        deep_set.set()
        await went_shallow.wait()                         # another request runs
        await client.find_elements_by_query(UDID, "accessibility id", "row_40")

    async def shallow_request():
        await deep_set.wait()
        await client._set_snapshot_depth(UDID, 12)
        await client.find_elements_by_query(UDID, "accessibility id", "header")
        went_shallow.set()

    await asyncio.wait_for(asyncio.gather(_in_own_request(deep_request()),
                                          _in_own_request(shallow_request())), 5)
    assert _reads(wda, "header") == [12]
    assert _reads(wda, "row_40") == [25], "the follow-up ran at the other request's depth"


async def test_another_requests_depth_waits_for_a_read_in_progress():
    wda = _Wda()
    client = _client(wda)
    wda.hold["row_40"] = asyncio.Event()

    async def deep_request():
        await client._set_snapshot_depth(UDID, 25)
        await client.find_elements_by_query(UDID, "accessibility id", "row_40")

    async def shallow_request():
        await client._set_snapshot_depth(UDID, 12)

    deep = asyncio.create_task(deep_request())
    shallow = None
    try:
        await asyncio.wait_for(wda.entered.setdefault("row_40", asyncio.Event()).wait(), 5)
        shallow = asyncio.create_task(shallow_request())
        await asyncio.sleep(0.05)
        assert ("set", 12) not in wda.log, "a depth landed while a read relied on the old one"
    finally:
        await _release(wda, *(t for t in (deep, shallow) if t))
    assert wda.log.index(("set", 12)) > wda.log.index(("read", "row_40", 25))


async def test_a_source_read_holds_its_depth_until_it_returns():
    wda = _Wda()
    client = _client(wda)
    wda.hold["/source"] = asyncio.Event()

    read = asyncio.create_task(client.describe_all(UDID, snapshot_depth=12))
    deep = None
    try:
        await asyncio.wait_for(wda.entered.setdefault("/source", asyncio.Event()).wait(), 5)
        deep = asyncio.create_task(client._set_snapshot_depth(UDID, 25))
        await asyncio.sleep(0.05)
        assert wda.depth == 12, "another request's depth landed under a running /source"
    finally:
        await _release(wda, *(t for t in (read, deep) if t))
    assert _reads(wda, "/source") == [12]
    assert wda.depth == 25


async def test_a_request_that_set_no_depth_sends_none():
    # It relies on nothing, so nothing is put back for it.
    wda = _Wda(depth=12)
    client = _client(wda)
    await _in_own_request(client.find_elements_by_query(UDID, "accessibility id", "x"))
    assert wda.log == [("read", "x", 12)]


async def test_an_undisturbed_request_sends_its_depth_once():
    wda = _Wda()
    client = _client(wda)

    async def request():
        await client._set_snapshot_depth(UDID, 25)
        await client.find_elements_by_query(UDID, "accessibility id", "a")
        await client.find_elements_by_query(UDID, "accessibility id", "b")

    await _in_own_request(request())
    assert [e for e in wda.log if e[0] == "set"] == [("set", 25)]


async def test_an_attribute_read_inside_its_own_section_does_not_wait_on_itself():
    wda = _Wda()
    client = _client(wda)

    async def request():
        await client._set_snapshot_depth(UDID, 25)
        return await client.is_hittable(UDID, identifier="row_40", label=None,
                                        center=(5, 5))

    assert await asyncio.wait_for(_in_own_request(request()), 5) is True
    assert _reads(wda, "row_40") == [25]


async def test_an_attribute_read_keeps_its_depth_between_the_query_and_the_read():
    # The element is resolved again for the attribute read, so another
    # request's depth landing between the two would read it at that depth.
    wda = _Wda()
    client = _client(wda)
    wda.hold["row_40"] = asyncio.Event()

    async def deep_request():
        await client._set_snapshot_depth(UDID, 25)
        return await client.is_hittable(UDID, identifier="row_40", label=None,
                                        center=(5, 5))

    deep = asyncio.create_task(deep_request())
    shallow = None
    try:
        await asyncio.wait_for(wda.entered.setdefault("row_40", asyncio.Event()).wait(), 5)
        shallow = asyncio.create_task(client._set_snapshot_depth(UDID, 12))
        await asyncio.sleep(0.05)
    finally:
        await _release(wda, *(t for t in (deep, shallow) if t))
    assert deep.result() is True
    attribute = next(e for e in wda.log if e[0] == "read" and "/attribute/" in e[1])
    assert attribute[2] == 25


@pytest.mark.parametrize("fails", [True, False])
async def test_a_failed_set_is_tried_again_by_the_next_read(fails):
    wda = _Wda()
    client = _client(wda)
    original = wda.request
    calls = {"n": 0}

    async def flaky(method, udid, path, **kw):
        if path == "/appium/settings":
            calls["n"] += 1
            if fails and calls["n"] == 1:
                from server.models import DeviceError
                raise DeviceError("settings failed", tool="wda")
        return await original(method, udid, path, **kw)

    client._request = flaky

    async def request():
        ok = await client._set_snapshot_depth(UDID, 25)
        await client.find_elements_by_query(UDID, "accessibility id", "row_40")
        return ok

    assert await _in_own_request(request()) is (not fails)
    assert _reads(wda, "row_40") == [25]


# ------------------------------------------- when the depth cannot be put back

def _failing_reapply(wda: _Wda, client: WdaBackend) -> None:
    """Every settings write after the first two fails: the request's own set
    and another request's land, and putting the first one's back does not."""
    original = wda.request
    sets = {"n": 0}

    async def request(method, udid, path, **kw):
        if path == "/appium/settings":
            sets["n"] += 1
            if sets["n"] > 2:
                from server.models import DeviceError
                raise DeviceError("settings failed", tool="wda")
        return await original(method, udid, path, **kw)

    client._request = request


async def _deep_then_overtaken(client: WdaBackend, then):
    async def request():
        await client._set_snapshot_depth(UDID, 25)
        await _in_own_request(client._set_snapshot_depth(UDID, 12))   # another request
        return await then()
    return await asyncio.wait_for(_in_own_request(request()), 5)


async def test_a_query_whose_depth_cannot_be_put_back_is_not_sent():
    wda = _Wda()
    client = _client(wda)
    _failing_reapply(wda, client)
    found = await _deep_then_overtaken(
        client, lambda: client.find_elements_by_query(UDID, "accessibility id", "row_40"))
    assert found == []
    assert _reads(wda, "row_40") == [], "read at another request's depth"


async def test_an_attribute_whose_depth_cannot_be_put_back_is_unknown():
    wda = _Wda()
    client = _client(wda)
    _failing_reapply(wda, client)
    hittable = await _deep_then_overtaken(
        client, lambda: client.is_hittable(UDID, identifier="row_40", label=None,
                                           center=(5, 5)))
    assert hittable is None
    assert not [e for e in wda.log if e[0] == "read"]


async def test_an_attribute_read_with_no_session_is_still_unknown():
    # Before #880 the query inside it caught this; the section around it now
    # meets it first.
    from server.models import DeviceError

    wda = _Wda()
    client = _client(wda)

    async def request():
        await client._set_snapshot_depth(UDID, 25)
        client._current_depth.pop(UDID, None)          # the session was replaced

        async def no_session(_udid):
            raise DeviceError("WDA is not running", tool="wda")

        client._ensure_session = no_session
        return await client.is_hittable(UDID, identifier="row_40", label=None,
                                        center=(5, 5))

    assert await _in_own_request(request()) is None


# ----------------------------------------------- a new session's first settings

async def test_a_new_session_is_not_used_before_its_settings_are_written(monkeypatch):
    # A request on the fast path while the first settings write was in flight
    # set its own depth and read, and then that write put the session at the
    # full depth under the read.
    import server.device.ios.wda_client as wc

    client = WdaBackend.__new__(WdaBackend)
    conn = wc._WdaConnection(base_url="http://wda")
    client._connections = {UDID: conn}
    client._session_locks = {}
    client._current_depth = {}

    async def base_url(_udid):
        return "http://wda"

    client._get_base_url = base_url
    seen: list = []

    class _Http:
        def __init__(self, **_kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        async def post(self, url, **_kw):
            if url.endswith("/session"):
                return _response({"sessionId": "S1"})
            seen.append(conn.session_id)        # the settings write
            response = _response({})
            response.raise_for_status = MagicMock()
            return response

    monkeypatch.setattr(wc.httpx, "AsyncClient", _Http)
    assert await client._ensure_session(UDID) == "S1"
    assert seen == [None], "the session was usable before its settings were written"
    assert conn.session_id == "S1"


# ------------------------------------------------ a session replaced mid-read

def _recovering_wda(monkeypatch, *, settings_fail: bool = False):
    """WDA answering the first element query with an invalid session, through
    the real `_request`. The replacement session starts at the full depth."""
    from unittest.mock import AsyncMock, patch

    from server.models import DeviceError
    from tests.test_wda_client import _make_session_backend, _mock_response

    backend = _make_session_backend()
    udid = "test-udid"
    state = {"depth": 50, "queries": 0}
    log: list = []

    async def post(url, json=None, **_kw):
        if url.endswith("/appium/settings"):
            if settings_fail and state["queries"]:
                return _mock_response(500, {"value": {"error": "unknown error",
                                                      "message": "no"}})
            state["depth"] = json["settings"]["snapshotMaxDepth"]
            log.append(("set", state["depth"]))
            return _mock_response(200, {"value": None})
        state["queries"] += 1
        if state["queries"] == 1:
            return _mock_response(404, {"value": {"error": "invalid session id",
                                                  "message": "gone"}})
        log.append(("read", state["depth"]))
        return _mock_response(200, {"value": []})

    async def ensure(u):
        conn = backend._connections[u]
        if not conn.session_id:
            conn.session_id = "new-session"
            state["depth"] = 25                          # configured at the default
            backend._current_depth[u] = 25
        return conn.session_id

    client = AsyncMock()
    client.post = AsyncMock(side_effect=post)
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    backend._get_client = lambda *_a, **_k: client
    patches = [patch("httpx.AsyncClient", return_value=client),
               patch.object(backend, "_ensure_session", side_effect=ensure)]
    for p in patches:
        p.start()
    return backend, udid, log, patches, DeviceError


async def test_a_read_retried_on_a_replacement_session_runs_at_its_depth(monkeypatch):
    backend, udid, log, patches, _ = _recovering_wda(monkeypatch)
    try:
        async def request():
            await backend._set_snapshot_depth(udid, 50)
            return await backend.find_elements_by_query(udid, "accessibility id", "row_40")

        await asyncio.wait_for(_in_own_request(request()), 5)
    finally:
        for p in patches:
            p.stop()
    assert log[-1] == ("read", 50), log


async def test_a_retry_whose_depth_cannot_be_set_again_is_not_sent(monkeypatch):
    backend, udid, log, patches, _ = _recovering_wda(monkeypatch, settings_fail=True)
    try:
        async def request():
            await backend._set_snapshot_depth(udid, 50)
            return await backend.find_elements_by_query(udid, "accessibility id", "row_40")

        found = await asyncio.wait_for(_in_own_request(request()), 5)
    finally:
        for p in patches:
            p.stop()
    assert found == []
    assert not [e for e in log if e[0] == "read"], log
