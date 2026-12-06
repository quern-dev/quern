"""Screenshots over a held DVT channel (#623): reuse, and every way it gives
the shot back to the subprocess path rather than failing it."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from server.device.ios import dvt_screenshot
from server.device.ios.dvt_screenshot import HeldScreenshots, HeldShotUnavailable
from server.device.ios.pmd3 import Pmd3Backend

PNG = b"\x89PNG\r\n\x1a\nheld"
PHONE = "B34C4EE9-AF48-53C6-BD13-2BFA66E7EE91"
ADDRESS = ("fd00::1", 58783)


class _Phone:
    """A fake pymobiledevice3: counts what was opened and closed, and answers
    shots from `answers` (bytes, an exception, or a coroutine function)."""

    def __init__(self, answers=None, fail_on=None):
        self.answers = list(answers or [PNG] * 20)
        self.fail_on = fail_on          # "connect", "dvt" or "channel"
        #: When set, rsd.close waits for it: a close still under way.
        self.close_gate: asyncio.Event | None = None
        #: Seconds each exit of the channel and the provider takes.
        self.exit_delay = 0.0
        #: Channel exits under way now, and the most there have been at once.
        self.exiting = 0
        self.most_exiting = 0
        self.rsds: list = []
        self.dvts: list = []
        self.shots: list = []
        phone = self

        class Rsd:
            def __init__(self, address):
                self.address, self.closed = address, False
                phone.rsds.append(self)

            async def connect(self):
                if phone.fail_on == "connect":
                    raise ConnectionRefusedError("no listener")

            async def close(self):
                if phone.close_gate is not None:
                    await phone.close_gate.wait()
                self.closed = True

        class Dvt:
            def __init__(self, rsd):
                self.entered = self.exited = False
                phone.dvts.append(self)

            async def __aenter__(self):
                if phone.fail_on == "dvt":
                    raise OSError("dtservicehub refused")
                self.entered = True
                return self

            async def __aexit__(self, *a):
                await asyncio.sleep(phone.exit_delay)
                self.exited = True

        class Shot:
            def __init__(self, dvt):
                self.entered = self.exited = False
                phone.shots.append(self)

            async def __aenter__(self):
                if phone.fail_on == "channel":
                    raise OSError("no screenshot channel")
                self.entered = True
                return self

            async def __aexit__(self, *a):
                phone.exiting += 1
                phone.most_exiting = max(phone.most_exiting, phone.exiting)
                try:
                    await asyncio.sleep(phone.exit_delay)
                finally:
                    phone.exiting -= 1
                self.exited = True

            async def get_screenshot(self):
                answer = phone.answers.pop(0)
                if isinstance(answer, BaseException):
                    raise answer
                if callable(answer):
                    return await answer()
                return answer

        self.lib = SimpleNamespace(RemoteServiceDiscoveryService=Rsd, DvtProvider=Dvt,
                                   Screenshot=Shot)


def _held(phone, address=None):
    calls: list = []

    async def address_of(udid, recover=True):
        calls.append((udid, recover))
        if address is not None:
            return await address(udid)
        return ADDRESS

    return HeldScreenshots(lib=phone.lib, address=address_of), calls


class TestHeldChannel:
    async def test_one_channel_serves_every_shot(self):
        phone = _Phone()
        held, calls = _held(phone)
        try:
            for _ in range(3):
                assert await held.capture(PHONE) == PNG
            assert len(phone.rsds) == 1           # opened once, not per shot
            assert len(calls) == 1
            assert held.held(PHONE)
        finally:
            await held.close()

    async def test_a_failed_shot_drops_the_channel_and_the_next_opens_fresh(self):
        phone = _Phone(answers=[PNG, OSError("channel died"), PNG])
        held, _ = _held(phone)
        try:
            await held.capture(PHONE)
            with pytest.raises(HeldShotUnavailable, match="channel died"):
                await held.capture(PHONE)
            first = phone.rsds[0]
            assert first.closed and phone.shots[0].exited and phone.dvts[0].exited
            assert not held.held(PHONE)
            assert await held.capture(PHONE) == PNG
            assert len(phone.rsds) == 2 and not phone.rsds[1].closed
        finally:
            await held.close()

    async def test_an_empty_answer_is_not_a_screenshot(self):
        phone = _Phone(answers=[b""])
        held, _ = _held(phone)
        with pytest.raises(HeldShotUnavailable, match="no image"):
            await held.capture(PHONE)
        assert phone.rsds[0].closed and not held.held(PHONE)

    @pytest.mark.parametrize("step", ["connect", "dvt", "channel"])
    async def test_a_channel_that_will_not_open_is_closed_and_not_kept(self, step):
        phone = _Phone(fail_on=step)
        held, _ = _held(phone)
        with pytest.raises(HeldShotUnavailable, match="could not be opened"):
            await held.capture(PHONE)
        # The connection is closed whatever step failed: rsd_for took a native
        # tunnel's lease when it made it, and close is what gives it back.
        assert phone.rsds[0].closed
        assert not held.held(PHONE)
        if step == "channel":
            assert phone.dvts[0].exited           # what was entered is exited

    async def test_no_tunnel_address_is_unavailable_and_opens_nothing(self):
        from server.models import NoTunnelError

        async def none(udid):
            raise NoTunnelError("no tunnel to B34C4EE9", tool="pymobiledevice3")

        phone = _Phone()
        held, _ = _held(phone, address=none)
        with pytest.raises(HeldShotUnavailable, match="no tunnel address"):
            await held.capture(PHONE)
        assert phone.rsds == []

    async def test_recover_tunneld_reaches_the_address_lookup(self):
        phone = _Phone()
        held, calls = _held(phone)
        try:
            await held.capture(PHONE, recover_tunneld=False)
            assert calls == [(PHONE, False)]
        finally:
            await held.close()

    async def test_a_shot_that_hangs_is_bounded_and_drops_the_channel(self, monkeypatch):
        monkeypatch.setattr(dvt_screenshot, "SHOT_S", 0.05)

        async def hang():
            await asyncio.sleep(10)

        phone = _Phone(answers=[hang])
        held, _ = _held(phone)
        with pytest.raises(HeldShotUnavailable):
            await held.capture(PHONE)
        assert phone.rsds[0].closed and not held.held(PHONE)

    async def test_a_cancelled_shot_drops_the_channel(self):
        async def hang():
            await asyncio.sleep(10)

        phone = _Phone(answers=[hang])
        held, _ = _held(phone)
        task = asyncio.ensure_future(held.capture(PHONE))
        await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert phone.rsds[0].closed and not held.held(PHONE)

    async def _cancel_while_closing(self, held, phone):
        """Start a shot that fails, cancel it while its cleanup waits on
        rsd.close, then let the close finish."""
        phone.close_gate = asyncio.Event()
        task = asyncio.ensure_future(held.capture(PHONE))
        for _ in range(100):
            await asyncio.sleep(0.005)
            if phone.rsds and (phone.dvts and (phone.dvts[0].exited or phone.fail_on)):
                break
        task.cancel()
        with pytest.raises((asyncio.CancelledError, HeldShotUnavailable)):
            await task
        assert not phone.rsds[0].closed           # still under way when cancelled
        phone.close_gate.set()
        await held.close()                        # waits for the cleanup task
        return phone.rsds[0].closed

    async def test_a_failed_shots_cleanup_survives_the_caller_cancelling(self):
        # CodeRabbit on #800: awaited in the caller, a cancel mid-close skipped
        # rsd.close, and the channel, already out of _channels, was closed by
        # nothing -- a Wi-Fi phone's tunnel lease never given back.
        phone = _Phone(answers=[OSError("channel died")])
        held, _ = _held(phone)
        assert await self._cancel_while_closing(held, phone)

    async def test_a_failed_opens_cleanup_survives_the_caller_cancelling(self):
        phone = _Phone(fail_on="channel")
        held, _ = _held(phone)
        assert await self._cancel_while_closing(held, phone)

    async def test_shutdown_is_bounded_however_long_a_close_takes(self, monkeypatch):
        monkeypatch.setattr(dvt_screenshot, "CLOSE_S", 30.0)
        monkeypatch.setattr(dvt_screenshot, "CLOSE_ALL_S", 0.2)
        phone = _Phone()
        held, _ = _held(phone)
        await held.capture(PHONE)
        phone.exit_delay = 10.0                   # a phone that never answers its close
        start = asyncio.get_running_loop().time()
        await held.close()
        assert asyncio.get_running_loop().time() - start < 1.0
        assert not held.held(PHONE)

    async def test_shutdown_closes_every_phone_at_once(self, monkeypatch):
        # One at a time, three phones at three slow steps each overran the
        # 5 s quern stop allows (CodeRabbit on #800).
        #
        # Judged by overlap, not by the clock: this asserted the close took
        # under 0.9 s, and a CI runner that stalled 42 s around it measured
        # 3.17 s for closes that ran at once -- no sequential close takes
        # longer than 1.2 s here. Three channel exits under way together is
        # the property, and no stall changes it.
        monkeypatch.setattr(dvt_screenshot, "CLOSE_ALL_S", 5.0)
        phone = _Phone()
        held, _ = _held(phone)
        for udid in ("A", "B", "C"):
            await held.capture(udid)
        phone.exit_delay = 0.05
        await held.close()
        assert phone.most_exiting == 3, "the phones were closed one at a time"
        assert all(r.closed for r in phone.rsds) and len(phone.rsds) == 3

    async def test_an_idle_channel_is_closed(self, monkeypatch):
        monkeypatch.setattr(dvt_screenshot, "IDLE_CLOSE_S", 0.08)
        phone = _Phone()
        held, _ = _held(phone)
        await held.capture(PHONE)
        for _ in range(50):
            if not held.held(PHONE):
                break
            await asyncio.sleep(0.02)
        assert not held.held(PHONE) and phone.rsds[0].closed
        await held.close()

    async def test_close_closes_every_channel(self):
        phone = _Phone()
        held, _ = _held(phone)
        await held.capture(PHONE)
        await held.capture("OTHER-PHONE")
        await held.close()
        assert all(r.closed for r in phone.rsds) and len(phone.rsds) == 2
        assert not held.held(PHONE) and not held.held("OTHER-PHONE")

    async def test_shots_on_one_phone_are_serialised_on_one_channel(self):
        gate = asyncio.Event()

        async def slow():
            await gate.wait()
            return PNG

        phone = _Phone(answers=[slow, PNG])
        held, _ = _held(phone)
        try:
            first = asyncio.ensure_future(held.capture(PHONE))
            await asyncio.sleep(0.02)
            second = asyncio.ensure_future(held.capture(PHONE))
            await asyncio.sleep(0.02)
            assert not second.done()              # waits its turn on the channel
            gate.set()
            assert await first == PNG and await second == PNG
            assert len(phone.rsds) == 1
        finally:
            await held.close()


TUNNELD = "server.device.ios.tunneld"


class TestPmd3BackendUsesIt:
    def _subprocess_shot(self, seen):
        async def fake_exec(*argv, **kwargs):
            seen.append(list(argv))
            Path(argv[-1]).write_bytes(b"\x89PNG\r\n\x1a\nsubprocess")
            proc = MagicMock(returncode=0)
            proc.communicate = AsyncMock(return_value=(b"", b""))
            return proc
        return fake_exec

    def _tunneld(self):
        return (patch(f"{TUNNELD}.is_tunneld_running", AsyncMock(return_value=True)),
                patch(f"{TUNNELD}.resolve_tunnel_udid", AsyncMock(return_value=PHONE)),
                patch(f"{TUNNELD}.find_pymobiledevice3_binary", return_value=Path("/bin/pmd3")))

    async def test_a_held_shot_spawns_no_subprocess(self):
        phone = _Phone()
        held, _ = _held(phone)
        seen: list = []
        try:
            with patch("asyncio.create_subprocess_exec", self._subprocess_shot(seen)):
                png = await Pmd3Backend(held=held).screenshot(PHONE, os_version="27.2.1")
            assert png == PNG and seen == []
        finally:
            await held.close()

    async def test_when_the_held_channel_cannot_shoot_the_subprocess_does(self):
        phone = _Phone(fail_on="connect")
        held, _ = _held(phone)
        seen: list = []
        a, b, c = self._tunneld()
        with a, b, c, patch("asyncio.create_subprocess_exec", self._subprocess_shot(seen)):
            png = await Pmd3Backend(held=held).screenshot(PHONE, os_version="27.2.1")
        assert png.endswith(b"subprocess")
        assert seen[0][1:4] == ["developer", "dvt", "screenshot"]

    async def test_a_phone_before_ios_17_goes_straight_to_the_subprocess(self):
        phone = _Phone()
        held, calls = _held(phone)
        seen: list = []
        a, b, c = self._tunneld()
        with a, b, c, patch("asyncio.create_subprocess_exec", self._subprocess_shot(seen)):
            await Pmd3Backend(held=held).screenshot(PHONE, os_version="iOS 16.7.10")
        assert calls == [] and phone.rsds == []
        assert len(seen) == 1

    async def test_recover_tunneld_false_reaches_the_held_path(self):
        phone = _Phone()
        held, calls = _held(phone)
        try:
            await Pmd3Backend(held=held).screenshot(PHONE, recover_tunneld=False)
            assert calls == [(PHONE, False)]
        finally:
            await held.close()

    def test_the_controller_holds_screenshots(self):
        from server.device.controller import DeviceController

        assert isinstance(DeviceController().pmd3.held_screenshots, HeldScreenshots)


class TestDeviceAddressRecover:
    async def test_recover_false_leaves_a_wedged_tunneld_alone(self):
        from server.device import performance

        recover = AsyncMock(return_value=True)
        with patch(f"{TUNNELD}.is_tunneld_running", AsyncMock(return_value=False)), \
                patch("server.device.ios.pmd3._recover_tunneld_if_wedged", recover), \
                patch("server.device.ios.native_tunnel.native_address",
                      AsyncMock(return_value=ADDRESS)):
            assert await performance._device_address(PHONE, recover=False) == ADDRESS
        recover.assert_not_awaited()

    async def test_by_default_it_still_recovers(self):
        from server.device import performance

        recover = AsyncMock(return_value=False)
        with patch(f"{TUNNELD}.is_tunneld_running", AsyncMock(return_value=False)), \
                patch("server.device.ios.pmd3._recover_tunneld_if_wedged", recover), \
                patch("server.device.ios.native_tunnel.native_address",
                      AsyncMock(return_value=ADDRESS)):
            await performance._device_address(PHONE)
        recover.assert_awaited_once()
