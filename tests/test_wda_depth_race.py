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
            await self.hold[tag].wait()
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
    await asyncio.wait_for(wda.entered.setdefault("row_40", asyncio.Event()).wait(), 5)
    shallow = asyncio.create_task(shallow_request())
    await asyncio.sleep(0.05)
    assert ("set", 12) not in wda.log, "a depth landed while a read relied on the old one"
    wda.hold["row_40"].set()
    await asyncio.wait_for(asyncio.gather(deep, shallow), 5)
    assert wda.log.index(("set", 12)) > wda.log.index(("read", "row_40", 25))


async def test_a_source_read_holds_its_depth_until_it_returns():
    wda = _Wda()
    client = _client(wda)
    wda.hold["/source"] = asyncio.Event()

    read = asyncio.create_task(client.describe_all(UDID, snapshot_depth=12))
    await asyncio.wait_for(wda.entered.setdefault("/source", asyncio.Event()).wait(), 5)
    deep = asyncio.create_task(client._set_snapshot_depth(UDID, 25))
    await asyncio.sleep(0.05)
    assert wda.depth == 12, "another request's depth landed under a running /source"
    wda.hold["/source"].set()
    await asyncio.wait_for(asyncio.gather(read, deep), 5)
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
    await asyncio.wait_for(wda.entered.setdefault("row_40", asyncio.Event()).wait(), 5)
    shallow = asyncio.create_task(client._set_snapshot_depth(UDID, 12))
    await asyncio.sleep(0.05)
    wda.hold["row_40"].set()
    await asyncio.wait_for(asyncio.gather(deep, shallow), 5)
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
