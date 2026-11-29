"""Screenshots of a physical iPhone over a DVT channel held open (#623).

`Pmd3Backend.screenshot` used to start `pymobiledevice3 developer dvt
screenshot` for every shot: a Python start-up, a tunnel lookup and a temporary
file, for a capture the phone answers in tens of milliseconds. Measured on an
iPhone 11 (iOS 27.2.1, USB) on 2026-11-28, the same PNG both ways:

- subprocess per shot: 747-875 ms;
- one held channel: 446 ms to open (RSD, DVT, the screenshot channel), a first
  shot of 339 ms, then 66-69 ms each, ten in a row.

That screen was simple. Through the API (capture plus quern's 0.5x re-encode)
on the home screen: 1.12-1.54 s a shot before, 0.38-0.44 s after.

So a phone keeps one channel, opened on the first shot, closed after
`IDLE_CLOSE_S` without one, and dropped -- never reused -- after any failure,
so the next shot opens a fresh one. Anything that stops a shot here raises
`HeldShotUnavailable`, and `Pmd3Backend` takes the subprocess path instead:
this is a faster way to the same capture, not a new way to fail.

Not CoreDevice's `screencaptureservice`: measured in November on an iPhone 15
Pro and an iPad Air M2, a second full-size capture on one connection to it
never returned, and on the iPad a new connection was then refused too.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

from server.device.ios.native_tunnel import rsd_for

logger = logging.getLogger(__name__)

#: A channel this long without a shot is closed.
IDLE_CLOSE_S = 60.0
#: Opening a channel: the tunnel lookup, then each of RSD, DVT and the
#: screenshot channel. Measured at 0.45 s altogether over USB.
OPEN_S = 5.0
#: One shot. A busy 16-bit screen measured 0.6 s in November; a half-open
#: tunnel would otherwise hold the phone's lock for good.
SHOT_S = 10.0
#: Each step of closing one.
CLOSE_S = 2.0
#: Every channel's close together, at shutdown. `quern stop` gives the server
#: 5 s in all, and the native tunnels and adapters close after these
#: (CodeRabbit on #800).
CLOSE_ALL_S = 2.5


class HeldShotUnavailable(Exception):
    """No shot from a held channel this time; the message says why."""


def _pmd3() -> SimpleNamespace:
    """The pymobiledevice3 pieces a held shot uses, in one place so it can be
    tested without a phone."""
    try:
        from pymobiledevice3.remote.remote_service_discovery import (
            RemoteServiceDiscoveryService,
        )
        from pymobiledevice3.services.dvt.instruments.dvt_provider import DvtProvider
        from pymobiledevice3.services.dvt.instruments.screenshot import Screenshot
    except ImportError as e:
        raise HeldShotUnavailable(f"pymobiledevice3's DVT screenshot is not available ({e})") from e
    return SimpleNamespace(RemoteServiceDiscoveryService=RemoteServiceDiscoveryService,
                           DvtProvider=DvtProvider, Screenshot=Screenshot)


async def _bounded(close: Any) -> None:
    with contextlib.suppress(Exception):
        await asyncio.wait_for(close(), CLOSE_S)


@dataclass(eq=False)
class _Channel:
    """One phone's RSD connection, DVT provider and screenshot channel."""

    rsd: Any
    dvt: Any
    shot: Any
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    last_used: float = field(default_factory=time.monotonic)

    async def close(self) -> None:
        # Innermost first: the channel, the provider, then the connection
        # (which gives back a native tunnel's lease).
        await _bounded(lambda: self.shot.__aexit__(None, None, None))
        await _bounded(lambda: self.dvt.__aexit__(None, None, None))
        await _bounded(self.rsd.close)


class HeldScreenshots:
    """A held DVT screenshot channel per phone."""

    def __init__(self, lib: Any = None, address: Any = None) -> None:
        #: Both injectable, so the tests reach no phone and no tunneld.
        self._lib = lib
        self._address = address
        self._channels: dict[str, _Channel] = {}
        self._opening: dict[str, asyncio.Lock] = {}
        self._reaper: asyncio.Task | None = None
        self._closing: set[asyncio.Task] = set()

    async def capture(self, udid: str, recover_tunneld: bool = True) -> bytes:
        """A PNG of the phone's screen, or HeldShotUnavailable."""
        lib = self._lib or _pmd3()
        while True:
            channel = await self._channel(udid, lib, recover_tunneld)
            async with channel.lock:
                # Retired while this waited for the lock -- by the reaper, or a
                # shot that failed on it -- so not used: take a fresh one.
                if self._channels.get(udid) is not channel:
                    continue
                channel.last_used = time.monotonic()
                try:
                    png = await asyncio.wait_for(channel.shot.get_screenshot(), SHOT_S)
                except asyncio.CancelledError:
                    # A shot abandoned halfway leaves the channel in an unknown
                    # state: closed, so the next shot does not read its answer.
                    await self._cleanup(self._drop(udid, channel))
                    raise
                except Exception as e:  # noqa: BLE001 -- pymobiledevice3 raises its own kinds
                    await self._cleanup(self._drop(udid, channel))
                    raise HeldShotUnavailable(f"the held channel failed: {e!r}") from e
                finally:
                    channel.last_used = time.monotonic()
                if not isinstance(png, (bytes, bytearray)) or not png:
                    # An empty answer is not a screenshot; the subprocess path
                    # gets the chance to say why rather than this returning it.
                    await self._cleanup(self._drop(udid, channel))
                    raise HeldShotUnavailable("the held channel answered with no image")
                return bytes(png)

    async def _channel(self, udid: str, lib: Any, recover_tunneld: bool) -> _Channel:
        existing = self._channels.get(udid)
        if existing is not None:
            return existing
        opening = self._opening.setdefault(udid, asyncio.Lock())
        async with opening:
            existing = self._channels.get(udid)
            if existing is not None:
                return existing
            channel = await self._open(udid, lib, recover_tunneld)
            self._channels[udid] = channel
            self._ensure_reaper()
            return channel

    async def _open(self, udid: str, lib: Any, recover_tunneld: bool) -> _Channel:
        address_of = self._address
        if address_of is None:
            from server.device.performance import _device_address as address_of
        try:
            address = await asyncio.wait_for(address_of(udid, recover=recover_tunneld), OPEN_S)
        except Exception as e:  # noqa: BLE001 -- NoTunnelError, a timeout, tunneld itself
            # The subprocess path asks again and says why in its own words.
            raise HeldShotUnavailable(f"no tunnel address: {e}") from e
        rsd = rsd_for(lib, address)
        dvt = shot = None
        try:
            await asyncio.wait_for(rsd.connect(), OPEN_S)
            dvt = lib.DvtProvider(rsd)
            await asyncio.wait_for(dvt.__aenter__(), OPEN_S)
            shot = lib.Screenshot(dvt)
            await asyncio.wait_for(shot.__aenter__(), OPEN_S)
        except asyncio.CancelledError:
            # Half open and not registered: nothing else would close it.
            await self._cleanup(self._close_partial(rsd, dvt, shot))
            raise
        except Exception as e:  # noqa: BLE001 -- pymobiledevice3 raises its own kinds
            await self._cleanup(self._close_partial(rsd, dvt, shot))
            raise HeldShotUnavailable(
                f"the DVT screenshot channel could not be opened: {e!r}") from e
        logger.info("[dvt-screenshot] holding a screenshot channel to %s", udid[:8])
        return _Channel(rsd=rsd, dvt=dvt, shot=shot)

    @staticmethod
    async def _close_partial(rsd: Any, dvt: Any, shot: Any) -> None:
        # Only what was entered is exited; `rsd.close` always runs, since
        # `rsd_for` took a native tunnel's lease when it made the connection.
        if shot is not None:
            await _bounded(lambda: shot.__aexit__(None, None, None))
        if dvt is not None:
            await _bounded(lambda: dvt.__aexit__(None, None, None))
        await _bounded(rsd.close)

    async def _cleanup(self, close: Any) -> None:
        """Run a close as a task of its own: shielded from the caller, and in
        `_closing` until it ends, so `close()` waits for it.

        Awaited in the caller, a cancel arriving mid-close skips the later
        steps -- `rsd.close`, which gives a native tunnel's lease back,
        included -- and a channel already out of `_channels`, or a half-open
        one never in it, is then closed by nothing (CodeRabbit on #800).
        """
        task = asyncio.ensure_future(close)
        self._closing.add(task)
        task.add_done_callback(self._closing.discard)
        await asyncio.shield(task)

    async def _drop(self, udid: str, channel: _Channel) -> None:
        if self._channels.get(udid) is channel:
            del self._channels[udid]
        await channel.close()

    def _ensure_reaper(self) -> None:
        if self._reaper is None or self._reaper.done():
            self._reaper = asyncio.get_running_loop().create_task(self._reap())

    async def _reap(self) -> None:
        """Close channels idle for IDLE_CLOSE_S; end when none is held."""
        while self._channels:
            await asyncio.sleep(IDLE_CLOSE_S / 4)
            now = time.monotonic()
            for udid, channel in list(self._channels.items()):
                if not channel.lock.locked() and now - channel.last_used >= IDLE_CLOSE_S:
                    # Its own task, so cancelling the reaper at shutdown does
                    # not cut a close short; close() waits for it instead.
                    await self._cleanup(self._retire(udid, channel))

    async def _retire(self, udid: str, channel: _Channel) -> None:
        """Close an idle channel under its lock, and only if it is still idle
        once the lock is had: a shot may have taken it in between."""
        async with channel.lock:
            if time.monotonic() - channel.last_used >= IDLE_CLOSE_S:
                logger.info("[dvt-screenshot] closing the idle channel to %s", udid[:8])
                await self._drop(udid, channel)

    def held(self, udid: str) -> bool:
        return udid in self._channels

    async def close(self) -> None:
        """Close every held channel (server shutdown), all at once and within
        CLOSE_ALL_S altogether. Each phone keeps its own order -- the channel,
        the provider, then the connection -- so its lease is given back last."""
        if self._reaper is not None:
            self._reaper.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._reaper
            self._reaper = None
        closing = list(self._closing)
        for udid, channel in list(self._channels.items()):
            del self._channels[udid]
            closing.append(asyncio.ensure_future(channel.close()))
        if not closing:
            return
        _, late = await asyncio.wait(closing, timeout=CLOSE_ALL_S)
        if late:
            # The server is stopping: what has not closed goes with the
            # process, and the native tunnels close after this anyway.
            logger.warning("[dvt-screenshot] %d channel close(s) did not finish within "
                           "%gs at shutdown", len(late), CLOSE_ALL_S)
            for task in late:
                task.cancel()
