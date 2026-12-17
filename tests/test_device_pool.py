"""Unit tests for device pool management."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from server.device.pool import DevicePool
from server.models import (
    DeviceInfo,
    DeviceState,
    DeviceType,
)


@pytest.fixture
def mock_controller():
    """Mock DeviceController with sample devices."""
    from server.device.controller import DeviceController

    ctrl = DeviceController()
    ctrl.list_devices = AsyncMock(
        return_value=[
            DeviceInfo(
                udid="AAAA-1111",
                name="iPhone 16 Pro",
                state=DeviceState.BOOTED,
                device_type=DeviceType.SIMULATOR,
                os_version="iOS 18.2",
                runtime="com.apple.CoreSimulator.SimRuntime.iOS-18-2",
            ),
            DeviceInfo(
                udid="BBBB-2222",
                name="iPhone 15",
                state=DeviceState.SHUTDOWN,
                device_type=DeviceType.SIMULATOR,
                os_version="iOS 17.5",
                runtime="com.apple.CoreSimulator.SimRuntime.iOS-17-5",
            ),
        ]
    )
    return ctrl


@pytest.fixture
def pool(tmp_path, mock_controller):
    """DevicePool with temp state file."""
    pool = DevicePool(mock_controller)
    pool._pool_file = tmp_path / "device-pool.json"
    return pool


class TestListDevices:
    """Test device listing with filters."""

    async def test_list_all(self, pool):
        """List all devices returns all entries."""
        devices = await pool.list_devices()
        assert len(devices) == 2

    async def test_filter_by_state(self, pool):
        """Filter by boot state works correctly."""
        await pool.refresh()
        booted = await pool.list_devices(state_filter="booted")
        assert len(booted) == 1
        assert booted[0].state == DeviceState.BOOTED
        assert booted[0].name == "iPhone 16 Pro"


class TestListDevicesDeviceType:
    """Test device type filtering on list_devices."""

    @pytest.fixture
    def mixed_pool(self, tmp_path):
        """Pool with mixed simulators and physical devices."""
        from server.device.controller import DeviceController

        ctrl = DeviceController()
        ctrl.list_devices = AsyncMock(
            return_value=[
                DeviceInfo(
                    udid="SIM-1111",
                    name="iPhone 16 Pro",
                    state=DeviceState.BOOTED,
                    device_type=DeviceType.SIMULATOR,
                    os_version="iOS 18.2",
                    runtime="com.apple.CoreSimulator.SimRuntime.iOS-18-2",
                ),
                DeviceInfo(
                    udid="DEV-2222",
                    name="John's iPhone",
                    state=DeviceState.BOOTED,
                    device_type=DeviceType.DEVICE,
                    os_version="iOS 18.2",
                    connection_type="usb",
                ),
            ]
        )
        pool = DevicePool(ctrl)
        pool._pool_file = tmp_path / "device-pool.json"
        return pool

    async def test_filter_simulators(self, mixed_pool):
        """list_devices with device_type=SIMULATOR returns only simulators."""
        devices = await mixed_pool.list_devices(device_type=DeviceType.SIMULATOR)
        assert len(devices) == 1
        assert devices[0].device_type == DeviceType.SIMULATOR

    async def test_filter_physical(self, mixed_pool):
        """list_devices with device_type=DEVICE returns only physical devices."""
        devices = await mixed_pool.list_devices(device_type=DeviceType.DEVICE)
        assert len(devices) == 1
        assert devices[0].device_type == DeviceType.DEVICE

    async def test_no_filter_returns_all(self, mixed_pool):
        """list_devices with no device_type returns all devices."""
        devices = await mixed_pool.list_devices()
        assert len(devices) == 2


class TestRefreshCaching:
    """Test refresh caching behavior."""

    async def test_refresh_cache_prevents_redundant_simctl_calls(self, pool, mock_controller):
        """Verify 2-second cache TTL on refresh()."""
        await pool.refresh()
        first_call_count = mock_controller.list_devices.call_count

        # Immediate second refresh should use cache
        await pool.refresh()
        assert mock_controller.list_devices.call_count == first_call_count

        # After 2.1 seconds, should refresh again
        pool._last_refresh_at = datetime.now(UTC) - timedelta(seconds=2.1)
        await pool.refresh()
        assert mock_controller.list_devices.call_count == first_call_count + 1


class TestNoCriteriaPick:
    """#463: with no criteria the pool ranked a USB iPhone and booted
    simulators on discovery time alone, so a phone plugged in after the
    simulators were first seen won, and an unqualified `open_url` went to
    real hardware. And `last_used` was set only on discovery, so "most
    recently used" was really "most recently discovered"."""

    @staticmethod
    def _info(udid, name, state, dtype):
        return DeviceInfo(
            udid=udid, name=name, state=state, device_type=dtype,
            os_version="iOS 18.2",
            runtime="com.apple.CoreSimulator.SimRuntime.iOS-18-2",
        )

    def _pool(self, tmp_path, devices):
        from server.device.controller import DeviceController

        ctrl = DeviceController()
        ctrl.list_devices = AsyncMock(return_value=list(devices))
        pool = DevicePool(ctrl)
        pool._pool_file = tmp_path / "device-pool.json"
        return pool, ctrl

    async def _pick(self, pool, ctrl, **kw):
        ctrl._active_udid = None
        return await pool.resolve_device(**kw)

    async def test_a_phone_discovered_after_the_simulators_is_not_picked(self, tmp_path):
        sims = [
            self._info("SIM-A", "iPhone 16", DeviceState.BOOTED, DeviceType.SIMULATOR),
            self._info("SIM-B", "iPhone 16 Pro", DeviceState.BOOTED, DeviceType.SIMULATOR),
        ]
        pool, ctrl = self._pool(tmp_path, sims)
        await pool.refresh(force=True)
        # The phone arrives later, so it is the newest entry -- the measured
        # case, where it outranked both simulators.
        ctrl.list_devices.return_value = [*sims, self._info(
            "PHONE", "iPhone 11", DeviceState.BOOTED, DeviceType.DEVICE)]
        await pool.refresh(force=True)
        assert await self._pick(pool, ctrl) in {"SIM-A", "SIM-B"}

    async def test_an_android_phone_is_not_picked_over_an_emulator(self, tmp_path):
        emu = self._info("emulator-5554", "Pixel 8", DeviceState.BOOTED,
                         DeviceType.ANDROID_EMULATOR)
        pool, ctrl = self._pool(tmp_path, [emu])
        await pool.refresh(force=True)
        ctrl.list_devices.return_value = [emu, self._info(
            "R58M", "Galaxy", DeviceState.BOOTED, DeviceType.ANDROID_DEVICE)]
        await pool.refresh(force=True)
        assert pool._rank_candidate(pool._read_state().devices["emulator-5554"]) < \
            pool._rank_candidate(pool._read_state().devices["R58M"])

    async def test_a_booted_phone_still_beats_a_shut_down_simulator(self, tmp_path):
        """A phone-only setup keeps working: the pick does not boot a
        simulator nobody asked for when a booted phone is there."""
        pool, ctrl = self._pool(tmp_path, [
            self._info("SIM-A", "iPhone 16", DeviceState.SHUTDOWN, DeviceType.SIMULATOR),
            self._info("PHONE", "iPhone 11", DeviceState.BOOTED, DeviceType.DEVICE),
        ])
        assert await self._pick(pool, ctrl) == "PHONE"

    async def test_the_last_device_picked_ranks_first_next_time(self, tmp_path):
        """Both simulators are discovered in one refresh, so they tie on
        discovery time and the name breaks it ("iPhone 16" first). Picking
        "iPhone 16 Pro" by name must make it the next no-criteria pick."""
        pool, ctrl = self._pool(tmp_path, [
            self._info("SIM-A", "iPhone 16", DeviceState.BOOTED, DeviceType.SIMULATOR),
            self._info("SIM-B", "iPhone 16 Pro", DeviceState.BOOTED, DeviceType.SIMULATOR),
        ])
        assert await self._pick(pool, ctrl) == "SIM-A"
        assert await self._pick(pool, ctrl, name="iPhone 16 Pro") == "SIM-B"
        assert await self._pick(pool, ctrl) == "SIM-B"

    async def test_ensure_devices_stamps_what_it_picked(self, tmp_path):
        pool, ctrl = self._pool(tmp_path, [
            self._info("SIM-A", "iPhone 16", DeviceState.BOOTED, DeviceType.SIMULATOR),
            self._info("SIM-B", "iPhone 16 Pro", DeviceState.BOOTED, DeviceType.SIMULATOR),
        ])
        await pool.refresh(force=True)
        before = pool._read_state().devices["SIM-A"].last_used
        assert await pool.ensure_devices(1) == ["SIM-A"]
        assert pool._read_state().devices["SIM-A"].last_used > before
        assert pool._read_state().devices["SIM-B"].last_used == before

    async def test_an_unwritable_pool_file_does_not_fail_the_pick(self, tmp_path, monkeypatch):
        pool, ctrl = self._pool(tmp_path, [
            self._info("SIM-A", "iPhone 16", DeviceState.BOOTED, DeviceType.SIMULATOR),
        ])
        await pool.refresh(force=True)
        # Only the usage stamp may meet the failing writer: a refresh that
        # came due mid-test would write first and fail there instead.
        monkeypatch.setattr(pool, "refresh", AsyncMock())

        def refuse(state):
            raise PermissionError("read-only")

        monkeypatch.setattr(pool, "_write_state", refuse)
        assert await self._pick(pool, ctrl) == "SIM-A"

    async def test_a_booted_avd_is_stamped_under_its_live_serial(self, tmp_path):
        """Booting an AVD replaces its pool key (`avd:<name>`) with its adb
        serial. Stamping the old key stamped nothing (review on #894)."""
        avd = self._info("avd:Pixel_8", "Pixel 8", DeviceState.SHUTDOWN,
                         DeviceType.ANDROID_EMULATOR)
        pool, ctrl = self._pool(tmp_path, [avd])
        await pool.refresh(force=True)
        discovered = pool._read_state().devices["avd:Pixel_8"].last_used
        live = self._info("emulator-5554", "Pixel 8", DeviceState.BOOTED,
                          DeviceType.ANDROID_EMULATOR)

        async def boot(udid):
            ctrl.list_devices.return_value = [live]
            await pool.refresh(force=True)
            # Seeded as old as the AVD, so a stamp shows as newer.
            state = pool._read_state()
            state.devices["emulator-5554"].last_used = discovered
            pool._write_state(state)
            return "emulator-5554"

        pool._boot_and_wait = boot
        assert await self._pick(pool, ctrl, requested_platform="android") == "emulator-5554"
        assert pool._read_state().devices["emulator-5554"].last_used > discovered

    async def test_ensure_devices_stamps_a_booted_avd_under_its_live_serial(self, tmp_path):
        """The same key change on `ensure_devices`' boot path."""
        avd = self._info("avd:Pixel_8", "Pixel 8", DeviceState.SHUTDOWN,
                         DeviceType.ANDROID_EMULATOR)
        pool, ctrl = self._pool(tmp_path, [avd])
        await pool.refresh(force=True)
        discovered = pool._read_state().devices["avd:Pixel_8"].last_used
        live = self._info("emulator-5554", "Pixel 8", DeviceState.BOOTED,
                          DeviceType.ANDROID_EMULATOR)

        async def boot(udid):
            ctrl.list_devices.return_value = [live]
            await pool.refresh(force=True)
            state = pool._read_state()
            state.devices["emulator-5554"].last_used = discovered
            pool._write_state(state)
            return "emulator-5554"

        pool._boot_and_wait = boot
        assert await pool.ensure_devices(1, requested_platform="android") == ["emulator-5554"]
        assert pool._read_state().devices["emulator-5554"].last_used > discovered
