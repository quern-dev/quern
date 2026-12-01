"""A physical iPhone says which tunnel reaches it (#826).

#781 asked for the route as `via: "tunneld" | "native"`; #789 shipped
`DeviceInfo.tunnel`, which reads "native" or empty -- and empty was two states,
reached through quern's tunneld and not reached at all. `resolve_device`
reported no route. So `via` names each, and "could not ask tunneld" is never
reported as "no tunnel", because tunneld's usual client answers {} for both.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import httpx
import pytest

from server.device import controller as controller_mod
from server.device.controller import NO_TUNNEL_YET, DeviceController, _route_of
from server.device.ios import native_tunnel, tunneld
from server.device.ios.tunneld import tunneld_listing as REAL_LISTING
from server.models import DeviceInfo, DeviceState, DeviceType
from tests.test_canonical_device_id import CD_UUID, HW_UDID, _listed

ENTRY = {"tunnel-address": "fd35::1", "tunnel-port": 61952}


@pytest.fixture
def aliased():
    """devicectl's listing, which is what tells quern the phone's CoreDevice
    UUID and its hardware UDID are one phone; tunneld keys by the latter."""
    return _listed


@pytest.fixture
def held(monkeypatch):
    phones: set[str] = set()
    monkeypatch.setattr(native_tunnel, "is_held", lambda udid: udid in phones)
    return phones


# -- the rule ----------------------------------------------------------------------

class TestTheRoute:
    @pytest.mark.device_discovery
    async def test_a_tunneld_tunnel_under_the_hardware_udid(self, aliased, held):
        await aliased()
        assert _route_of(CD_UUID, {HW_UDID: [ENTRY]}, "") == ("tunneld", "")
        # Named by its other spelling, it is still the one phone, whichever
        # spelling tunneld happens to list it under.
        assert _route_of(HW_UDID, {CD_UUID: [ENTRY]}, "") == ("tunneld", "")

    def test_tunneld_comes_first_as_it_does_in_use(self, held):
        """`_device_address` asks tunneld before the native tunnel, so a phone
        with both is reached through tunneld, and says so."""
        held.add(CD_UUID)
        assert _route_of(CD_UUID, {CD_UUID: [ENTRY]}, "") == ("tunneld", "")

    def test_the_native_tunnel(self, held):
        held.add(CD_UUID)
        assert _route_of(CD_UUID, {}, "") == ("native", "")

    def test_no_tunnel_yet_is_none_and_says_one_opens_on_use(self, held):
        assert _route_of(CD_UUID, {}, "") == ("none", NO_TUNNEL_YET)

    def test_tunneld_not_running_is_none_and_says_so(self, held):
        via, note = _route_of(CD_UUID, {}, "tunneld is not running")
        assert via == "none"
        assert note.startswith("tunneld is not running") and NO_TUNNEL_YET in note

    def test_could_not_ask_is_unknown_never_none(self, held):
        """The defect this exists for: an unanswered question read as an
        answer. A failed tunneld read says nothing about the phone."""
        assert _route_of(CD_UUID, None, "tunneld could not be asked (ReadTimeout)") == (
            "unknown", "tunneld could not be asked (ReadTimeout)")

    def test_a_held_native_tunnel_is_known_even_when_tunneld_is_not(self, held):
        held.add(CD_UUID)
        assert _route_of(CD_UUID, None, "tunneld could not be asked") == ("native", "")

    def test_an_entry_with_no_address_is_not_a_route(self, held):
        assert _route_of(CD_UUID, {CD_UUID: [{"tunnel-port": 1}], "x": "junk"}, "")[0] == "none"


# -- reading tunneld ---------------------------------------------------------------

def _transport(monkeypatch, handler):
    real = httpx.AsyncClient

    def client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real(*args, **kwargs)

    monkeypatch.setattr(tunneld.httpx, "AsyncClient", client)


class TestReadingTunneld:
    async def test_an_answer_is_returned_as_is(self, monkeypatch):
        _transport(monkeypatch, lambda r: httpx.Response(200, json={HW_UDID: [ENTRY]}))
        assert await REAL_LISTING() == ({HW_UDID: [ENTRY]}, "")

    async def test_no_tunnels_is_an_answer(self, monkeypatch):
        _transport(monkeypatch, lambda r: httpx.Response(200, json={}))
        assert await REAL_LISTING() == ({}, "")

    async def test_nothing_listening_is_no_tunnels_with_the_reason(self, monkeypatch):
        def refused(request):
            raise httpx.ConnectError("refused", request=request)
        _transport(monkeypatch, refused)
        assert await REAL_LISTING() == ({}, "tunneld is not running")

    @pytest.mark.parametrize("handler, why", [
        (lambda r: (_ for _ in ()).throw(httpx.ReadTimeout("slow", request=r)), "ReadTimeout"),
        (lambda r: httpx.Response(500), "HTTP 500"),
        (lambda r: httpx.Response(200, content=b"<html>"), "not JSON"),
        (lambda r: httpx.Response(200, json=["a list"]), "not a list of tunnels"),
        (lambda r: httpx.Response(200, json={"UDID": 1}), "not a list of tunnels"),
        (lambda r: httpx.Response(200, json={"UDID": ["junk"]}), "not a list of tunnels"),
    ])
    async def test_anything_else_is_could_not_ask(self, monkeypatch, handler, why):
        _transport(monkeypatch, handler)
        tunnels, note = await REAL_LISTING()
        assert tunnels is None, "a failed read was reported as an answer"
        assert why in note


# -- the listing and resolve_device ------------------------------------------------

PHONE = DeviceInfo(udid=CD_UUID, name="iPhone 11", state=DeviceState.BOOTED,
                   device_type=DeviceType.DEVICE, os_version="27.2.1",
                   connection_type="usb")
SIM = DeviceInfo(udid="SIM-1", name="iPhone 17 Pro", state=DeviceState.BOOTED)


def _controller(monkeypatch, listing):
    ctrl = DeviceController()
    ctrl.simctl.list_devices = AsyncMock(return_value=[SIM.model_copy()])
    ctrl.devicectl.list_devices = AsyncMock(return_value=[PHONE.model_copy()])
    ctrl.usbmux.list_devices = AsyncMock(return_value=[])
    ctrl.usbmux.get_usb_devices = AsyncMock(return_value=[])
    ctrl.adb.list_devices = AsyncMock(return_value=[])
    monkeypatch.setattr(controller_mod.tunneld, "tunneld_listing", AsyncMock(return_value=listing))
    return ctrl


class TestTheListing:
    async def test_a_phone_carries_its_route_and_a_simulator_none(self, monkeypatch, held):
        ctrl = _controller(monkeypatch, ({CD_UUID: [ENTRY]}, ""))
        devices = {d.udid: d for d in await ctrl.list_devices()}

        assert (devices[CD_UUID].via, devices[CD_UUID].via_note) == ("tunneld", "")
        assert devices["SIM-1"].via == "" and devices["SIM-1"].via_note == ""
        assert ctrl.last_routes == {CD_UUID: ("tunneld", "")}

    async def test_tunneld_is_asked_once_and_not_at_all_without_phones(self, monkeypatch, held):
        ctrl = _controller(monkeypatch, ({}, ""))
        await ctrl.list_devices()
        controller_mod.tunneld.tunneld_listing.assert_awaited_once()

        ctrl.devicectl.list_devices = AsyncMock(return_value=[])
        controller_mod.tunneld.tunneld_listing.reset_mock()
        await ctrl.list_devices()
        controller_mod.tunneld.tunneld_listing.assert_not_awaited()

    async def test_routes_are_replaced_not_kept(self, monkeypatch, held):
        """A phone gone from the listing must not keep a route that would be
        reported as current."""
        ctrl = _controller(monkeypatch, ({CD_UUID: [ENTRY]}, ""))
        await ctrl.list_devices()
        ctrl.devicectl.list_devices = AsyncMock(return_value=[])
        await ctrl.list_devices()
        assert ctrl.last_routes == {}


class TestResolveDevice:
    async def _resolve(self, routes):
        from server.api import device_pool
        from server.models import ResolveDeviceRequest

        pool = AsyncMock()
        pool.resolve_device = AsyncMock(return_value=CD_UUID)
        pool.get_device_state = AsyncMock(return_value=None)
        pool.controller = type("C", (), {"last_routes": routes})()
        request = type("R", (), {})()
        request.app = type("A", (), {})()
        request.app.state = type("S", (), {"device_pool": pool})()
        return await device_pool.resolve_device(request, ResolveDeviceRequest(udid=CD_UUID))

    async def test_a_phones_answer_carries_its_route(self, monkeypatch):
        from server.api import device_pool
        monkeypatch.setattr(device_pool, "_get_pool",
                            lambda request: request.app.state.device_pool)
        answer = await self._resolve({CD_UUID: ("native", "")})
        assert answer["via"] == "native" and answer["via_note"] == ""

    async def test_an_answer_with_no_route_known_carries_none(self, monkeypatch):
        from server.api import device_pool
        monkeypatch.setattr(device_pool, "_get_pool",
                            lambda request: request.app.state.device_pool)
        answer = await self._resolve({})
        assert "via" not in answer and "via_note" not in answer
