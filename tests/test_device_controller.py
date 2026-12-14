"""Tests for DeviceController — mock SimctlBackend methods."""

from __future__ import annotations

import asyncio
from unittest.mock import ANY, AsyncMock, MagicMock, call, patch

import pytest

from server.device.controller import DeviceController
from server.models import (
    DeviceError,
    DeviceInfo,
    DeviceState,
    DeviceType,
    InvalidDeviceRequestError,
    UIElement,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _device(
    udid: str = "AAAA-1111",
    name: str = "iPhone 16 Pro",
    state: DeviceState = DeviceState.BOOTED,
) -> DeviceInfo:
    return DeviceInfo(
        udid=udid,
        name=name,
        state=state,
        device_type=DeviceType.SIMULATOR,
        os_version="iOS 18.6",
        runtime="com.apple.CoreSimulator.SimRuntime.iOS-18-6",
    )


# ---------------------------------------------------------------------------
# Active-device sidecar — the name written beside the UDID
# ---------------------------------------------------------------------------


class TestActiveDeviceName:
    async def test_name_is_persisted_beside_the_udid(self):
        """Readers outside the server -- the menu-bar app -- show the active
        device, and a 36-character UDID is not something a person recognises."""
        from server.lifecycle.state import read_active_device

        ctrl = DeviceController()
        ctrl.simctl.list_devices = AsyncMock(
            return_value=[_device(udid="AAAA-1111", name="iPhone 16 Pro")]
        )
        ctrl.devicectl.list_devices = AsyncMock(return_value=[])
        ctrl.usbmux.list_devices = AsyncMock(return_value=[])
        ctrl.adb.list_devices = AsyncMock(return_value=[])
        ctrl.usbmux.get_usb_devices = AsyncMock(return_value=[])

        await ctrl.resolve_udid("AAAA-1111")

        assert read_active_device() == {
            "udid": "AAAA-1111",
            "name": "iPhone 16 Pro",
            "type": "simulator",
        }

    async def test_an_unknown_device_still_persists_its_udid(self):
        """The name is best-effort. A UDID assigned with no enumeration behind
        it -- the pool takes this path -- must still be recorded, with readers
        falling back to the UDID rather than losing the active device."""
        from server.lifecycle.state import read_active_device

        ctrl = DeviceController()
        ctrl._active_udid = "ZZZZ-9999"

        assert read_active_device() == {"udid": "ZZZZ-9999"}

    async def test_a_restored_device_gains_its_name_and_type(self):
        """The restore path is the one a restart actually takes. __init__ puts
        the persisted UDID straight into the backing field, deliberately
        bypassing the setter, and resolve_udid() then returned early on it --
        so a sidecar written before these fields existed, or by an older
        server, kept only its UDID no matter how many tool calls ran. The
        menu bar showed a bare UDID until someone resolved by UDID explicitly."""
        from server.lifecycle.state import read_active_device, write_active_udid

        write_active_udid("AAAA-1111")

        ctrl = DeviceController()
        assert ctrl._active_udid == "AAAA-1111", "sidecar was not restored"
        ctrl.simctl.list_devices = AsyncMock(
            return_value=[_device(udid="AAAA-1111", name="iPhone 16 Pro")]
        )
        ctrl.devicectl.list_devices = AsyncMock(return_value=[])
        ctrl.usbmux.list_devices = AsyncMock(return_value=[])
        ctrl.adb.list_devices = AsyncMock(return_value=[])
        ctrl.usbmux.get_usb_devices = AsyncMock(return_value=[])

        assert await ctrl.resolve_udid() == "AAAA-1111"

        assert read_active_device() == {
            "udid": "AAAA-1111",
            "name": "iPhone 16 Pro",
            "type": "simulator",
        }

    async def test_reassigning_the_same_device_does_not_rewrite_the_sidecar(self):
        """resolve_udid() assigns the active device on every call that names
        one, which is most tool calls. Rewriting the file each time took
        LOCK_EX on the event loop to store the value it already held."""
        from server.lifecycle import state

        ctrl = DeviceController()
        ctrl._device_name_cache = {"AAAA-1111": "iPhone 16 Pro"}

        writes = 0
        real = state.write_active_udid

        def counting(udid, name=None, kind=None, **kw):
            nonlocal writes
            writes += 1
            return real(udid, name, kind, **kw)

        with patch.object(
            __import__("server.device.controller", fromlist=["x"]),
            "write_active_udid", counting,
        ):
            ctrl._active_udid = "AAAA-1111"
            assert writes == 1
            for _ in range(10):
                ctrl._active_udid = "AAAA-1111"
            assert writes == 1, "unchanged reassignment still wrote"
            ctrl._active_udid = "BBBB-2222"
            assert writes == 2

    async def test_a_name_arriving_later_is_written(self):
        """The name cache is warmed by list_devices() and can fill in after the
        UDID was already set. That later fill is exactly when the sidecar needs
        rewriting, so the guard compares the name too, not just the UDID."""
        from server.lifecycle.state import read_active_device

        ctrl = DeviceController()
        ctrl._active_udid = "AAAA-1111"
        assert read_active_device() == {"udid": "AAAA-1111"}

        ctrl._device_name_cache["AAAA-1111"] = "iPhone 16 Pro"
        ctrl._active_udid = "AAAA-1111"

        assert read_active_device() == {"udid": "AAAA-1111", "name": "iPhone 16 Pro"}

    async def test_a_type_arriving_later_is_written(self):
        """Same reason the name is in the guard: the type cache is warmed by
        list_devices() and can fill in after the UDID was set. Without the
        type in the comparison the sidecar would keep an untyped device
        forever, and the menu bar would never qualify it."""
        from server.lifecycle.state import read_active_device
        from server.models import DeviceType

        ctrl = DeviceController()
        ctrl._active_udid = "AAAA-1111"
        assert read_active_device() == {"udid": "AAAA-1111"}

        ctrl._device_type_cache["AAAA-1111"] = DeviceType.DEVICE
        ctrl._active_udid = "AAAA-1111"

        assert read_active_device() == {"udid": "AAAA-1111", "type": "device"}

    async def test_an_uncached_type_is_absent_not_guessed(self):
        """_device_type() answers SIMULATOR for an unknown UDID, which is a
        safe default for routing a command and a bad one to persist: it would
        have the menu bar label a physical device a simulator. The setter
        reads the cache directly so an unknown type stays absent."""
        from server.lifecycle.state import read_active_device

        ctrl = DeviceController()
        ctrl._active_udid = "ZZZZ-9999"

        assert "type" not in read_active_device()

    async def test_switching_devices_replaces_the_type(self):
        """A stale type on a new UDID mislabels the device as confidently as a
        stale name does."""
        from server.lifecycle.state import read_active_device
        from server.models import DeviceType

        ctrl = DeviceController()
        ctrl._device_type_cache = {
            "AAAA-1111": DeviceType.SIMULATOR,
            "BBBB-2222": DeviceType.DEVICE,
        }
        ctrl._active_udid = "AAAA-1111"
        assert read_active_device()["type"] == "simulator"

        ctrl._active_udid = "BBBB-2222"
        assert read_active_device()["type"] == "device"

    async def test_avd_underscores_become_spaces(self):
        """AVD names cannot contain spaces, so the emulator reports
        "Pixel_7". The menu bar shows this to a person, and the underscore is
        a naming rule rather than anyone's choice."""
        from server.lifecycle.state import read_active_device
        from server.models import DeviceType

        ctrl = DeviceController()
        ctrl._device_name_cache = {"emulator-5554": "Pixel_7"}
        ctrl._device_type_cache = {"emulator-5554": DeviceType.ANDROID_EMULATOR}
        ctrl._active_udid = "emulator-5554"

        assert read_active_device()["name"] == "Pixel 7"

    async def test_underscores_survive_on_non_emulators(self):
        """An underscore in a simulator's or a physical device's name was
        typed by a person. Rewriting it would corrupt a name they chose."""
        from server.lifecycle.state import read_active_device
        from server.models import DeviceType

        for kind in (DeviceType.SIMULATOR, DeviceType.DEVICE, DeviceType.ANDROID_DEVICE):
            ctrl = DeviceController()
            ctrl._device_name_cache = {"AAAA-1111": "J_iPhone"}
            ctrl._device_type_cache = {"AAAA-1111": kind}
            ctrl._active_udid = "AAAA-1111"

            assert read_active_device()["name"] == "J_iPhone", kind

    async def test_switching_devices_replaces_the_name(self):
        """A stale name on a new UDID would mislabel the device outright."""
        from server.lifecycle.state import read_active_device

        ctrl = DeviceController()
        ctrl._device_name_cache = {"AAAA-1111": "iPhone 16 Pro"}
        ctrl._active_udid = "AAAA-1111"
        ctrl._active_udid = "BBBB-2222"

        assert read_active_device() == {"udid": "BBBB-2222"}


# ---------------------------------------------------------------------------
# resolve_udid
# ---------------------------------------------------------------------------


class TestResolveUdid:
    async def test_explicit_udid(self):
        """Case 1: Explicit udid is used and becomes active."""
        ctrl = DeviceController()
        result = await ctrl.resolve_udid("explicit-udid")
        assert result == "explicit-udid"
        assert ctrl._active_udid == "explicit-udid"

    async def test_active_udid(self):
        """Case 2: Previously stored active udid is returned."""
        ctrl = DeviceController()
        ctrl._active_udid = "stored-udid"
        result = await ctrl.resolve_udid()
        assert result == "stored-udid"

    async def test_single_booted_auto_detect(self):
        """Case 3: Exactly 1 booted device is auto-detected."""
        ctrl = DeviceController()
        ctrl.simctl.list_devices = AsyncMock(
            return_value=[
                _device(udid="auto-udid", state=DeviceState.BOOTED),
                _device(udid="other-udid", state=DeviceState.SHUTDOWN),
            ]
        )
        ctrl.devicectl.list_devices = AsyncMock(return_value=[])
        ctrl.usbmux.list_devices = AsyncMock(return_value=[])
        ctrl.adb.list_devices = AsyncMock(return_value=[])
        result = await ctrl.resolve_udid()
        assert result == "auto-udid"
        assert ctrl._active_udid == "auto-udid"

    async def test_no_booted_error(self):
        """Case 4: No booted devices raises error."""
        ctrl = DeviceController()
        ctrl.simctl.list_devices = AsyncMock(
            return_value=[
                _device(udid="off1", state=DeviceState.SHUTDOWN),
            ]
        )
        ctrl.devicectl.list_devices = AsyncMock(return_value=[])
        ctrl.usbmux.list_devices = AsyncMock(return_value=[])
        ctrl.adb.list_devices = AsyncMock(return_value=[])
        with pytest.raises(DeviceError, match="No booted device"):
            await ctrl.resolve_udid()

    async def test_multiple_booted_error(self):
        """Case 5: Multiple booted devices raises error."""
        ctrl = DeviceController()
        ctrl.simctl.list_devices = AsyncMock(
            return_value=[
                _device(udid="dev1", name="iPhone A", state=DeviceState.BOOTED),
                _device(udid="dev2", name="iPhone B", state=DeviceState.BOOTED),
            ]
        )
        ctrl.devicectl.list_devices = AsyncMock(return_value=[])
        ctrl.usbmux.list_devices = AsyncMock(return_value=[])
        ctrl.adb.list_devices = AsyncMock(return_value=[])
        with pytest.raises(DeviceError, match="Multiple devices booted"):
            await ctrl.resolve_udid()


# ---------------------------------------------------------------------------
# check_tools
# ---------------------------------------------------------------------------


class TestCheckTools:
    async def test_all_available(self):
        ctrl = DeviceController()
        ctrl.simctl.is_available = AsyncMock(return_value=True)
        ctrl.idb.is_available = AsyncMock(return_value=True)
        ctrl.devicectl.is_available = AsyncMock(return_value=True)
        ctrl.pmd3.is_available = AsyncMock(return_value=True)
        ctrl.adb.is_available = AsyncMock(return_value=True)
        ctrl.sim_bridge_manager.is_available = AsyncMock(return_value=True)
        with patch("server.device.ios.tunneld.is_tunneld_running", return_value=True):
            tools = await ctrl.check_tools()
        assert tools == {
            "simctl": True,
            "idb": True,
            "devicectl": True,
            "pymobiledevice3": True,
            "tunneld": True,
            "adb": True,
            "sim_bridge": True,
        }

    async def test_simctl_only(self):
        ctrl = DeviceController()
        ctrl.simctl.is_available = AsyncMock(return_value=True)
        ctrl.idb.is_available = AsyncMock(return_value=False)
        ctrl.devicectl.is_available = AsyncMock(return_value=False)
        ctrl.pmd3.is_available = AsyncMock(return_value=False)
        ctrl.adb.is_available = AsyncMock(return_value=False)
        ctrl.sim_bridge_manager.is_available = AsyncMock(return_value=False)
        with patch("server.device.ios.tunneld.is_tunneld_running", return_value=False):
            tools = await ctrl.check_tools()
        assert tools == {
            "simctl": True,
            "idb": False,
            "devicectl": False,
            "pymobiledevice3": False,
            "tunneld": False,
            "adb": False,
            "sim_bridge": False,
        }

    async def test_none_available(self):
        ctrl = DeviceController()
        ctrl.simctl.is_available = AsyncMock(return_value=False)
        ctrl.idb.is_available = AsyncMock(return_value=False)
        ctrl.devicectl.is_available = AsyncMock(return_value=False)
        ctrl.pmd3.is_available = AsyncMock(return_value=False)
        ctrl.adb.is_available = AsyncMock(return_value=False)
        ctrl.sim_bridge_manager.is_available = AsyncMock(return_value=False)
        with patch("server.device.ios.tunneld.is_tunneld_running", return_value=False):
            tools = await ctrl.check_tools()
        assert tools == {
            "simctl": False,
            "idb": False,
            "devicectl": False,
            "pymobiledevice3": False,
            "tunneld": False,
            "adb": False,
            "sim_bridge": False,
        }


# ---------------------------------------------------------------------------
# boot
# ---------------------------------------------------------------------------


class TestBoot:
    async def test_boot_by_udid(self):
        ctrl = DeviceController()
        ctrl._device_type_cache["AAAA-1111"] = DeviceType.SIMULATOR
        ctrl.simctl.boot = AsyncMock()
        udid = await ctrl.boot(udid="AAAA-1111")
        ctrl.simctl.boot.assert_called_once_with("AAAA-1111")
        assert udid == "AAAA-1111"
        assert ctrl._active_udid == "AAAA-1111"

    async def test_boot_by_name(self):
        ctrl = DeviceController()
        ctrl.adb.is_available = AsyncMock(return_value=False)
        ctrl.simctl.list_devices = AsyncMock(
            return_value=[
                _device(udid="found-udid", name="iPhone 16 Pro", state=DeviceState.SHUTDOWN),
            ]
        )
        ctrl.simctl.boot = AsyncMock()
        udid = await ctrl.boot(name="iPhone 16 Pro")
        ctrl.simctl.boot.assert_called_once_with("found-udid")
        assert udid == "found-udid"

    async def test_boot_by_name_not_found(self):
        ctrl = DeviceController()
        ctrl.simctl.list_devices = AsyncMock(return_value=[])
        ctrl.adb.is_available = AsyncMock(return_value=False)
        with pytest.raises(DeviceError, match="No simulator or AVD found with name"):
            await ctrl.boot(name="Nonexistent")

    async def test_boot_no_args(self):
        ctrl = DeviceController()
        with pytest.raises(DeviceError, match="Either udid or name is required"):
            await ctrl.boot()


# ---------------------------------------------------------------------------
# shutdown
# ---------------------------------------------------------------------------


class TestShutdown:
    async def test_shutdown_clears_active(self):
        ctrl = DeviceController()
        ctrl._device_type_cache["AAAA-1111"] = DeviceType.SIMULATOR
        ctrl._active_udid = "AAAA-1111"
        ctrl.simctl.shutdown = AsyncMock()
        await ctrl.shutdown("AAAA-1111")
        ctrl.simctl.shutdown.assert_called_once_with("AAAA-1111")
        assert ctrl._active_udid is None

    async def test_shutdown_different_device_keeps_active(self):
        ctrl = DeviceController()
        ctrl._device_type_cache["BBBB-2222"] = DeviceType.SIMULATOR
        ctrl._active_udid = "AAAA-1111"
        ctrl.simctl.shutdown = AsyncMock()
        await ctrl.shutdown("BBBB-2222")
        assert ctrl._active_udid == "AAAA-1111"


# ---------------------------------------------------------------------------
# App management delegates
# ---------------------------------------------------------------------------


class TestAppDelegation:
    async def test_install_app(self):
        ctrl = DeviceController()
        ctrl._active_udid = "AAAA-1111"
        ctrl.simctl.install_app = AsyncMock()
        udid = await ctrl.install_app("/path/to/App.app")
        ctrl.simctl.install_app.assert_called_once_with("AAAA-1111", "/path/to/App.app")
        assert udid == "AAAA-1111"

    async def test_launch_app(self):
        ctrl = DeviceController()
        ctrl._active_udid = "AAAA-1111"
        ctrl.simctl.launch_app = AsyncMock()
        # Stubbing only simctl.launch_app left the confirmation running for
        # real against a udid that does not exist: it shelled out to
        # `xcrun simctl get_app_container` and polled the full frontmost
        # deadline, so this delegation test took 4.56s where its siblings take
        # 0.06s (CodeRabbit on #247). Confirmation is covered on its own in
        # TestALaunchThatNeverCameUp.
        ctrl._confirm_the_app_came_up = AsyncMock(return_value=True)
        udid, info = await ctrl.launch_app("com.example.App")
        ctrl._confirm_the_app_came_up.assert_awaited_once()
        ctrl.simctl.launch_app.assert_called_once_with(
            "AAAA-1111", "com.example.App", env=None, restart=False)
        assert udid == "AAAA-1111"
        # No env, so nothing about it: only whether the app reached the front (#808).
        assert info == {"front_confirmed": True}

    async def test_terminate_app(self):
        ctrl = DeviceController()
        ctrl._active_udid = "AAAA-1111"
        ctrl.simctl.terminate_app = AsyncMock(return_value=True)
        ctrl.simctl.is_installed = AsyncMock()
        udid, was_running = await ctrl.terminate_app("com.example.App")
        ctrl.simctl.terminate_app.assert_called_once_with("AAAA-1111", "com.example.App")
        assert (udid, was_running) == ("AAAA-1111", True)
        ctrl.simctl.is_installed.assert_not_called()

    async def test_terminate_an_installed_app_that_is_not_running(self):
        """#629: was a 500 carrying simctl's stderr."""
        ctrl = DeviceController()
        ctrl._active_udid = "AAAA-1111"
        ctrl.simctl.terminate_app = AsyncMock(return_value=False)
        ctrl.simctl.is_installed = AsyncMock(return_value=True)
        assert await ctrl.terminate_app("com.example.App") == ("AAAA-1111", False)

    async def test_terminate_an_app_that_is_not_installed_is_refused(self):
        """simctl answers "found nothing to terminate" for a typo too; that
        must not read as a clean stop."""
        ctrl = DeviceController()
        ctrl._active_udid = "AAAA-1111"
        ctrl.simctl.terminate_app = AsyncMock(return_value=False)
        ctrl.simctl.is_installed = AsyncMock(return_value=False)
        with pytest.raises(InvalidDeviceRequestError, match="not installed"):
            await ctrl.terminate_app("com.exmaple.App")

    async def test_an_install_check_that_fails_raises_rather_than_reading_as_installed(self):
        """simctl could not say: that must not become a clean not_running."""
        ctrl = DeviceController()
        ctrl._active_udid = "AAAA-1111"
        ctrl.simctl.terminate_app = AsyncMock(return_value=False)
        ctrl.simctl.is_installed = AsyncMock(
            side_effect=DeviceError("simctl get_app_container failed"))
        with pytest.raises(DeviceError, match="get_app_container"):
            await ctrl.terminate_app("com.example.App")

    async def test_uninstall_app(self):
        ctrl = DeviceController()
        ctrl._active_udid = "AAAA-1111"
        ctrl.simctl.uninstall_app = AsyncMock()
        udid = await ctrl.uninstall_app("com.example.App")
        ctrl.simctl.uninstall_app.assert_called_once_with("AAAA-1111", "com.example.App")
        assert udid == "AAAA-1111"

    async def test_list_apps(self):
        ctrl = DeviceController()
        ctrl._active_udid = "AAAA-1111"
        ctrl.simctl.list_apps = AsyncMock(return_value=[])
        apps, udid = await ctrl.list_apps()
        ctrl.simctl.list_apps.assert_called_once_with("AAAA-1111")
        assert udid == "AAAA-1111"


# ---------------------------------------------------------------------------
# Physical device app lifecycle (always uses WDA)
# ---------------------------------------------------------------------------


class TestPhysicalAppLifecycle:
    async def test_launch_app_physical_uses_wda(self):
        ctrl = DeviceController()
        ctrl._active_udid = "PHYS-0001"
        ctrl._device_type_cache["PHYS-0001"] = DeviceType.DEVICE
        ctrl.wda_client.activate_app = AsyncMock()
        ctrl.wda_client.app_state = AsyncMock(return_value=4)      # already running
        ctrl.devicectl.launch_app = AsyncMock()

        udid, _ = await ctrl.launch_app("com.example.App")
        ctrl.wda_client.activate_app.assert_called_once_with("PHYS-0001", "com.example.App")
        ctrl.devicectl.launch_app.assert_not_called()
        assert udid == "PHYS-0001"

    async def test_terminate_app_physical_uses_wda(self):
        ctrl = DeviceController()
        ctrl._active_udid = "PHYS-0001"
        ctrl._device_type_cache["PHYS-0001"] = DeviceType.DEVICE
        ctrl.wda_client.terminate_app = AsyncMock(return_value=False)
        ctrl.devicectl.terminate_app = AsyncMock()
        ctrl.devicectl.is_installed = AsyncMock(return_value=True)

        udid, was_running = await ctrl.terminate_app("com.example.App")
        ctrl.wda_client.terminate_app.assert_called_once_with("PHYS-0001", "com.example.App")
        ctrl.devicectl.terminate_app.assert_not_called()
        assert (udid, was_running) == ("PHYS-0001", False), "WDA's answer reaches the caller"

    async def test_terminate_on_a_phone_refuses_an_app_that_is_not_installed(self):
        """WDA answers false for a typo too (review)."""
        ctrl = DeviceController()
        ctrl._active_udid = "PHYS-0001"
        ctrl._device_type_cache["PHYS-0001"] = DeviceType.DEVICE
        ctrl.wda_client.terminate_app = AsyncMock(return_value=False)
        ctrl.devicectl.is_installed = AsyncMock(return_value=False)
        with pytest.raises(InvalidDeviceRequestError, match="not installed"):
            await ctrl.terminate_app("com.exmaple.App")

    @pytest.mark.parametrize("answer", [True, None])
    async def test_terminate_on_a_phone_skips_the_install_check_unless_wda_says_false(
        self, answer,
    ):
        ctrl = DeviceController()
        ctrl._active_udid = "PHYS-0001"
        ctrl._device_type_cache["PHYS-0001"] = DeviceType.DEVICE
        ctrl.wda_client.terminate_app = AsyncMock(return_value=answer)
        ctrl.devicectl.is_installed = AsyncMock()
        assert await ctrl.terminate_app("com.example.App") == ("PHYS-0001", answer)
        ctrl.devicectl.is_installed.assert_not_called()


# ---------------------------------------------------------------------------
# screenshot
# ---------------------------------------------------------------------------


class TestScreenshot:
    async def test_screenshot_delegates(self):
        ctrl = DeviceController()
        ctrl._active_udid = "AAAA-1111"
        fake_png = b"\x89PNGfake"
        ctrl.simctl.screenshot = AsyncMock(return_value=fake_png)

        with patch("server.device.controller.process_screenshot") as mock_proc:
            mock_proc.return_value = (b"processed", "image/png")
            result_bytes, media_type = await ctrl.screenshot(format="png", scale=0.5)

        # No sim-bridge in this test, so no lit panel to name: simctl's default screen.
        ctrl.simctl.screenshot.assert_called_once_with("AAAA-1111", display=None)
        mock_proc.assert_called_once_with(fake_png, format="png", scale=0.5, quality=85)
        assert result_bytes == b"processed"
        assert media_type == "image/png"


# ---------------------------------------------------------------------------
# UI inspection (Phase 3b)
# ---------------------------------------------------------------------------

_FAKE_IDB_OUTPUT = [
    {
        "type": "Application",
        "AXLabel": "TestApp",
        "AXUniqueId": None,
        "frame": {"x": 0, "y": 0, "width": 393, "height": 852},
        "enabled": True,
        "role": "AXApplication",
        "role_description": "application",
    },
    {
        "type": "Button",
        "AXLabel": "Settings",
        "AXUniqueId": "Settings",
        "frame": {"x": 302, "y": 476, "width": 68, "height": 86},
        "enabled": True,
        "role": "AXButton",
        "role_description": "button",
    },
    {
        "type": "Button",
        "AXLabel": "Calendar",
        "AXUniqueId": "Calendar-1",
        "frame": {"x": 119, "y": 382, "width": 68, "height": 86},
        "enabled": True,
        "role": "AXButton",
        "role_description": "button",
    },
    {
        "type": "Button",
        "AXLabel": "Calendar",
        "AXUniqueId": "Calendar-2",
        "frame": {"x": 210, "y": 500, "width": 68, "height": 86},
        "enabled": True,
        "role": "AXButton",
        "role_description": "button",
    },
]


class TestGetUIElements:
    async def test_returns_parsed_elements(self):
        ctrl = DeviceController()
        ctrl._active_udid = "AAAA-1111"
        ctrl.idb.describe_all = AsyncMock(return_value=_FAKE_IDB_OUTPUT)

        elements, udid = await ctrl.get_ui_elements()
        assert udid == "AAAA-1111"
        assert len(elements) == 4
        assert elements[0].type == "Application"
        assert elements[1].label == "Settings"
        ctrl.idb.describe_all.assert_called_once_with(
            "AAAA-1111", snapshot_depth=None, source_timeout=None, probe=True
        )

    async def test_with_explicit_udid(self):
        ctrl = DeviceController()
        ctrl.idb.describe_all = AsyncMock(return_value=[])

        elements, udid = await ctrl.get_ui_elements(udid="BBBB-2222")
        assert udid == "BBBB-2222"
        ctrl.idb.describe_all.assert_called_once_with(
            "BBBB-2222", snapshot_depth=None, source_timeout=None, probe=True
        )


class TestGetScreenSummary:
    async def test_returns_summary(self):
        ctrl = DeviceController()
        ctrl._active_udid = "AAAA-1111"
        ctrl.idb.describe_all = AsyncMock(return_value=_FAKE_IDB_OUTPUT)

        summary, _elements, udid = await ctrl.get_screen_summary()
        assert udid == "AAAA-1111"
        assert "summary" in summary
        assert summary["element_count"] == 4


class TestADegradedReadSaysSo:
    """#170: a `/source` timeout falls back to a container skeleton, which is
    often empty -- and an empty result is exactly what a blank screen
    returns. `element_count: 0` with no error is why that issue took a whole
    session to diagnose: every symptom pointed at the app.

    The warning existed in the server log. A caller driving quern over MCP
    sees the JSON body and nothing else, which is this repo's rule about a
    check worth making being worth delivering.
    """

    async def test_a_timed_out_read_is_reported_on_the_summary(self):
        ctrl = DeviceController()
        ctrl._active_udid = "AAAA-1111"
        ctrl.idb.describe_all = AsyncMock(return_value=_FAKE_IDB_OUTPUT)
        # The backend reports that its last read timed out and fell back.
        ctrl.idb.source_timed_out = lambda _udid: 7.52

        summary, _elements, _udid = await ctrl.get_screen_summary()

        assert summary.get("source_timed_out") is True, summary
        assert "7.5" in summary.get("degraded", ""), summary["degraded"]
        assert "source_timeout" in summary["degraded"], (
            "the note should say how to get a real read"
        )

    async def test_a_healthy_read_carries_no_degraded_note(self):
        """Otherwise the note is noise and gets ignored where it matters."""
        ctrl = DeviceController()
        ctrl._active_udid = "AAAA-1111"
        ctrl.idb.describe_all = AsyncMock(return_value=_FAKE_IDB_OUTPUT)
        ctrl.idb.source_timed_out = lambda _udid: None

        summary, _elements, _udid = await ctrl.get_screen_summary()

        assert "degraded" not in summary, summary
        assert "source_timed_out" not in summary, summary

    async def test_a_backend_without_the_hook_is_not_an_error(self):
        """u2 and sim-bridge do not have one; the summary must still work."""
        ctrl = DeviceController()
        ctrl._active_udid = "AAAA-1111"
        ctrl.idb.describe_all = AsyncMock(return_value=_FAKE_IDB_OUTPUT)
        assert not hasattr(ctrl.idb, "source_timed_out")

        summary, _elements, _udid = await ctrl.get_screen_summary()
        assert summary["element_count"] == 4
        assert "degraded" not in summary


class TestTap:
    async def test_tap_delegates_to_idb(self):
        ctrl = DeviceController()
        ctrl._active_udid = "AAAA-1111"
        ctrl.idb.tap = AsyncMock()

        udid = await ctrl.tap(100.5, 200.3)
        assert udid == "AAAA-1111"
        ctrl.idb.tap.assert_called_once_with("AAAA-1111", 100.5, 200.3)


class TestNoIdentifierIsTappedFromAConstant:
    """#239: five identifiers were compiled in with fixed coordinates, and a
    tap for one of them skipped reading the screen entirely.

    The app they were taken from added two tabs, so the stored position for
    `_Map button in tab bar` came to land on a different tab -- and the call
    still answered `status: "ok"` naming the identifier it had been asked for,
    because nothing had been read that could contradict it.
    """

    #: The identifiers that used to be in `_STATIC_ELEMENT_POSITIONS`, with the
    #: coordinate each one produced on an "iPhone 16" (height 844 in the
    #: screen-size table, itself wrong -- see #210).
    #: `_Settings button` is the one anchored top-right rather than bottom-left,
    #: so its coordinate was `width - 28, 78` instead of `x, height - 40`.
    #: Without it here, reinstating only that row of the table would leave every
    #: test in this class passing — CodeRabbit caught exactly that on #240.
    WAS_HARDCODED = {
        "_Profile button in tab bar": (40, 804),
        "_Map button in tab bar": (120, 804),
        "_Activities button in tab bar": (200, 804),
        "_Trackables button in tab bar": (280, 804),
        "_Settings button": (374, 78),
    }

    def _tree(self, identifier: str) -> list[dict]:
        """One element, at a centre no hardcoded point could produce.

        The old x values were 40/120/200/280 and the old y was always 844-40;
        a centre of (43, 47) collides with none of them, so the assertions
        below cannot pass by coincidence. An earlier draft used a frame whose
        centre was exactly 40 and "proved" the Profile case by accident.
        """
        return [{
            "type": "Button",
            "AXLabel": "Map",
            "AXUniqueId": identifier,
            "frame": {"x": 13, "y": 27, "width": 60, "height": 40},
            "enabled": True,
            "role": "AXRadioButton",
            "role_description": "AXTabButton",
        }]

    @pytest.mark.parametrize("identifier,old_point", sorted(WAS_HARDCODED.items()))
    async def test_it_is_read_from_the_screen(self, identifier, old_point):
        ctrl = DeviceController()
        ctrl._active_udid = "AAAA-1111"
        # While the removed fast path existed it only fired for devices in a
        # screen-size table, so proving this test bites meant priming that
        # table's cache. Both are gone now and there is nothing to prime --
        # noted because re-running the mutation against an older tree needs
        # `ctrl._device_info_cache["AAAA-1111"] = SimpleNamespace(name="iPhone 16")`.
        ctrl.idb.describe_all = AsyncMock(return_value=self._tree(identifier))
        ctrl.idb.tap = AsyncMock()

        result = await ctrl.tap_element(identifier=identifier, scroll_to_find=False)

        assert result["status"] == "ok"
        # The element's own centre, not the constant.
        assert (result["tapped"]["x"], result["tapped"]["y"]) == (43.0, 47.0)
        assert result["tapped"]["x"] != old_point[0], (
            f"{identifier} was tapped at its old hardcoded coordinate"
        )
        ctrl.idb.tap.assert_called_once_with("AAAA-1111", 43.0, 47.0)
        # Read from the element, not asserted by the caller.
        assert result["tapped"]["label"] == "Map"

    @pytest.mark.parametrize("identifier", sorted(WAS_HARDCODED))
    async def test_an_identifier_that_is_absent_is_not_tapped_anyway(self, identifier):
        """The constant path did not need the element to be present, or the
        app to be running. A miss must be a miss.

        Parametrised over every former entry, including the top-right one:
        naming a single identifier here would let the others be reinstated
        without a test noticing.
        """
        ctrl = DeviceController()
        ctrl._active_udid = "AAAA-1111"
        ctrl.idb.describe_all = AsyncMock(return_value=[])
        ctrl.idb.tap = AsyncMock()
        # The miss path grabs a screenshot for context, which was never
        # mocked here -- so it shelled out to a real `simctl io` against a
        # udid that does not exist, and swallowed the error (#272).
        ctrl.simctl.screenshot = AsyncMock(return_value=b"\x89PNGfake")

        result = await ctrl.tap_element(
            identifier=identifier, scroll_to_find=False,
        )

        assert result["status"] != "ok", result
        ctrl.idb.tap.assert_not_called()


class TestTapElement:
    async def test_single_match_taps(self):
        ctrl = DeviceController()
        ctrl._active_udid = "AAAA-1111"
        ctrl.idb.describe_all = AsyncMock(return_value=_FAKE_IDB_OUTPUT)
        ctrl.idb.tap = AsyncMock()

        result = await ctrl.tap_element(label="Settings")
        assert result["status"] == "ok"
        assert result["tapped"]["label"] == "Settings"
        assert result["tapped"]["x"] == 336.0  # 302 + 68/2
        assert result["tapped"]["y"] == 519.0  # 476 + 86/2
        ctrl.idb.tap.assert_called_once_with("AAAA-1111", 336.0, 519.0)

    async def test_multiple_matches_ambiguous(self):
        ctrl = DeviceController()
        ctrl._active_udid = "AAAA-1111"
        ctrl.idb.describe_all = AsyncMock(return_value=_FAKE_IDB_OUTPUT)

        result = await ctrl.tap_element(label="Calendar")
        assert result["status"] == "ambiguous"
        assert len(result["matches"]) == 2
        assert "Calendar-1" in [m["identifier"] for m in result["matches"]]
        assert "Calendar-2" in [m["identifier"] for m in result["matches"]]

    async def test_no_match_returns_not_found(self):
        ctrl = DeviceController()
        ctrl._active_udid = "AAAA-1111"
        ctrl.idb.describe_all = AsyncMock(return_value=_FAKE_IDB_OUTPUT)
        # iOS taps now scroll-to-find on a miss; simulate the scroll also
        # failing to surface the element so we exercise the not_found path.
        ctrl._ios_scroll_to_element = AsyncMock(return_value=None)
        # The miss path grabs a screenshot for context, which was never
        # mocked here -- so it shelled out to a real `simctl io` against a
        # udid that does not exist, and swallowed the error (#272).
        ctrl.simctl.screenshot = AsyncMock(return_value=b"\x89PNGfake")

        result = await ctrl.tap_element(label="Nonexistent", scroll_to_find=True)
        assert result["status"] == "not_found"
        assert "No element found" in result["detail"]
        ctrl._ios_scroll_to_element.assert_awaited_once()

    async def test_no_label_or_identifier_raises(self):
        ctrl = DeviceController()
        with pytest.raises(
            DeviceError, match="Either label/label_contains/label_prefix or identifier is required"
        ):
            await ctrl.tap_element()

    async def test_by_identifier(self):
        ctrl = DeviceController()
        ctrl._active_udid = "AAAA-1111"
        ctrl.idb.describe_all = AsyncMock(return_value=_FAKE_IDB_OUTPUT)
        ctrl.idb.tap = AsyncMock()

        result = await ctrl.tap_element(identifier="Calendar-1")
        assert result["status"] == "ok"
        assert result["tapped"]["identifier"] == "Calendar-1"

    async def test_type_filter_narrows_results(self):
        ctrl = DeviceController()
        ctrl._active_udid = "AAAA-1111"
        # Add a non-button Calendar element
        data = _FAKE_IDB_OUTPUT + [
            {
                "type": "StaticText",
                "AXLabel": "Settings",
                "AXUniqueId": "SettingsLabel",
                "frame": {"x": 0, "y": 0, "width": 100, "height": 20},
                "enabled": True,
                "role": "AXStaticText",
                "role_description": "text",
            }
        ]
        ctrl.idb.describe_all = AsyncMock(return_value=data)
        ctrl.idb.tap = AsyncMock()

        # Without type filter, "Settings" matches both Button and StaticText → ambiguous
        result = await ctrl.tap_element(label="Settings")
        assert result["status"] == "ambiguous"

        # With type filter, narrows to just the Button
        result = await ctrl.tap_element(label="Settings", element_type="Button")
        assert result["status"] == "ok"
        assert result["tapped"]["type"] == "Button"


# ---------------------------------------------------------------------------
# swipe, type_text, press_button (Phase 3c — idb delegates)
# ---------------------------------------------------------------------------


class TestSwipe:
    async def test_swipe_delegates_to_idb(self):
        ctrl = DeviceController()
        ctrl._active_udid = "AAAA-1111"
        ctrl.idb.swipe = AsyncMock()

        udid = await ctrl.swipe(100, 200, 100, 600, duration=0.3)
        assert udid == "AAAA-1111"
        ctrl.idb.swipe.assert_called_once_with("AAAA-1111", 100, 200, 100, 600, 0.3)

    async def test_swipe_resolves_udid(self):
        ctrl = DeviceController()
        ctrl.idb.swipe = AsyncMock()
        udid = await ctrl.swipe(0, 0, 0, 100, udid="BBBB-2222")
        assert udid == "BBBB-2222"
        assert ctrl._active_udid == "BBBB-2222"


class TestTypeText:
    async def test_type_text_delegates_to_idb(self):
        ctrl = DeviceController()
        ctrl._active_udid = "AAAA-1111"
        ctrl.idb.type_text = AsyncMock()

        result = await ctrl.type_text("hello world")
        assert result["udid"] == "AAAA-1111"
        # Untargeted typing cannot be checked: nothing reports which element has
        # focus, so the caller is told the result is unverified rather than left
        # to assume it landed.
        assert result["verified"] is False
        ctrl.idb.type_text.assert_called_once_with("AAAA-1111", "hello world")


class TestPressButton:
    async def test_press_button_delegates_to_idb(self):
        ctrl = DeviceController()
        ctrl._active_udid = "AAAA-1111"
        ctrl.idb.press_button = AsyncMock()

        udid = await ctrl.press_button("HOME")
        assert udid == "AAAA-1111"
        ctrl.idb.press_button.assert_called_once_with("AAAA-1111", "HOME")


# ---------------------------------------------------------------------------
# set_location, grant_permission (Phase 3c — simctl delegates)
# ---------------------------------------------------------------------------


class TestSetLocation:
    async def test_set_location_delegates_to_simctl(self):
        ctrl = DeviceController()
        ctrl._device_type_cache["AAAA-1111"] = DeviceType.SIMULATOR
        ctrl._active_udid = "AAAA-1111"
        ctrl.simctl.set_location = AsyncMock()

        udid = await ctrl.set_location(37.7749, -122.4194)
        assert udid == "AAAA-1111"
        ctrl.simctl.set_location.assert_called_once_with("AAAA-1111", 37.7749, -122.4194)


class TestClearAppData:
    async def test_clear_app_data_terminates_then_clears(self):
        ctrl = DeviceController()
        ctrl._device_type_cache["AAAA-1111"] = DeviceType.SIMULATOR
        ctrl._active_udid = "AAAA-1111"
        ctrl.simctl.terminate_app = AsyncMock()
        ctrl.simctl.clear_app_data = AsyncMock()

        udid = await ctrl.clear_app_data("com.example.App")
        assert udid == "AAAA-1111"
        ctrl.simctl.terminate_app.assert_called_once_with("AAAA-1111", "com.example.App")
        ctrl.simctl.clear_app_data.assert_called_once_with("AAAA-1111", "com.example.App")

    async def test_clear_app_data_proceeds_if_not_running(self):
        ctrl = DeviceController()
        ctrl._device_type_cache["AAAA-1111"] = DeviceType.SIMULATOR
        ctrl._active_udid = "AAAA-1111"
        ctrl.simctl.terminate_app = AsyncMock(
            side_effect=DeviceError("app not running", tool="simctl")
        )
        ctrl.simctl.clear_app_data = AsyncMock()

        udid = await ctrl.clear_app_data("com.example.App")
        assert udid == "AAAA-1111"
        ctrl.simctl.clear_app_data.assert_called_once_with("AAAA-1111", "com.example.App")


class TestGrantPermission:
    async def test_grant_permission_delegates_to_simctl(self):
        ctrl = DeviceController()
        ctrl._device_type_cache["AAAA-1111"] = DeviceType.SIMULATOR
        ctrl._active_udid = "AAAA-1111"
        ctrl.simctl.grant_permission = AsyncMock()

        udid = await ctrl.grant_permission("com.example.App", "photos")
        assert udid == "AAAA-1111"
        ctrl.simctl.grant_permission.assert_called_once_with(
            "AAAA-1111",
            "com.example.App",
            "photos",
        )


# ---------------------------------------------------------------------------
# screenshot_annotated (Phase 3c)
# ---------------------------------------------------------------------------


class TestScreenshotAnnotated:
    async def test_screenshot_annotated_delegates(self):
        ctrl = DeviceController()
        ctrl._active_udid = "AAAA-1111"
        fake_png = b"\x89PNGfake"
        ctrl.simctl.screenshot = AsyncMock(return_value=fake_png)
        ctrl.idb.describe_all = AsyncMock(return_value=_FAKE_IDB_OUTPUT)

        with patch("server.device.ui.tap.annotate_screenshot") as mock_annotate:
            mock_annotate.return_value = (b"annotated-png", "image/png")
            result_bytes, media_type = await ctrl.screenshot_annotated(scale=0.5)

        # No sim-bridge in this test, so no lit panel to name: simctl's default screen.
        ctrl.simctl.screenshot.assert_called_once_with("AAAA-1111", display=None)
        # annotate_screenshot should receive the raw png and parsed elements
        assert mock_annotate.call_count == 1
        call_args = mock_annotate.call_args
        assert call_args[0][0] == fake_png  # raw_png
        assert len(call_args[0][1]) == 4  # 4 elements from _FAKE_IDB_OUTPUT
        assert call_args[1]["scale"] == 0.5
        assert result_bytes == b"annotated-png"
        assert media_type == "image/png"


# ---------------------------------------------------------------------------
# WDA direct query (Phase 2 — direct WDA element queries)
# ---------------------------------------------------------------------------


class TestWdaDirectQuery:
    """Test _wda_direct_query() strategy mapping."""

    async def test_identifier_only_uses_accessibility_id(self):
        ctrl = DeviceController()
        ctrl._active_udid = "PHYS-0001"
        ctrl._device_type_cache["PHYS-0001"] = DeviceType.DEVICE
        ctrl.wda_client.find_elements_by_query = AsyncMock(return_value=[])

        await ctrl._wda_direct_query("PHYS-0001", identifier="myButton")
        # First tries accessibility id, then falls back to predicate string
        calls = ctrl.wda_client.find_elements_by_query.call_args_list
        assert calls[0] == call("PHYS-0001", "accessibility id", "myButton")
        assert calls[1] == call("PHYS-0001", "predicate string", "name == 'myButton'")

    async def test_label_only_uses_predicate(self):
        ctrl = DeviceController()
        ctrl._active_udid = "PHYS-0001"
        ctrl._device_type_cache["PHYS-0001"] = DeviceType.DEVICE
        ctrl.wda_client.find_elements_by_query = AsyncMock(return_value=[])

        await ctrl._wda_direct_query("PHYS-0001", label="Settings")
        call = ctrl.wda_client.find_elements_by_query.call_args
        assert call[0][1] == "predicate string"
        assert "label ==[c] 'Settings'" in call[0][2]

    async def test_identifier_with_type_uses_predicate(self):
        ctrl = DeviceController()
        ctrl._active_udid = "PHYS-0001"
        ctrl._device_type_cache["PHYS-0001"] = DeviceType.DEVICE
        ctrl.wda_client.find_elements_by_query = AsyncMock(return_value=[])

        await ctrl._wda_direct_query("PHYS-0001", identifier="myBtn", element_type="Button")
        call = ctrl.wda_client.find_elements_by_query.call_args
        assert call[0][1] == "predicate string"
        assert "name == 'myBtn'" in call[0][2]
        # Every type that could be this element on the other backend (#336):
        # the caller's find_element applies the real rule afterwards.
        assert (
            "type IN {'XCUIElementTypeButton', 'XCUIElementTypeCell', "
            "'XCUIElementTypeGroup', 'XCUIElementTypeRadioButton', "
            "'XCUIElementTypeStaticText'}"
        ) in call[0][2]

    async def test_an_identifier_and_type_query_keeps_the_identifier(self):
        """WDA's compact /elements response echoes the class name in `name`, so
        the element came back with no identifier and the caller's own
        find_element dropped it. Measured on a simulator in WDA mode:
        tap_element(identifier="tab_controls", element_type="Button") was
        not_found while the identifier alone tapped."""
        from server.device.ui_elements import find_element

        ctrl = DeviceController()
        ctrl._active_udid = "PHYS-0001"
        ctrl._device_type_cache["PHYS-0001"] = DeviceType.DEVICE
        ctrl.wda_client.find_elements_by_query = AsyncMock(return_value=[{
            "type": "Button", "AXUniqueId": "", "AXLabel": "Controls",
            "frame": {"x": 0, "y": 0, "width": 10, "height": 10},
        }])

        elements, _ = await ctrl._wda_direct_query(
            "PHYS-0001", identifier="tab_controls", element_type="RadioButton",
        )
        assert [e.identifier for e in elements] == ["tab_controls"]
        assert find_element(elements, identifier="tab_controls", element_type="RadioButton")

    async def test_type_with_no_equivalent_keeps_the_single_clause(self):
        ctrl = DeviceController()
        ctrl._active_udid = "PHYS-0001"
        ctrl._device_type_cache["PHYS-0001"] = DeviceType.DEVICE
        ctrl.wda_client.find_elements_by_query = AsyncMock(return_value=[])

        await ctrl._wda_direct_query("PHYS-0001", label="Logo", element_type="Image")
        value = ctrl.wda_client.find_elements_by_query.call_args[0][2]
        assert value == "label ==[c] 'Logo' AND type == 'XCUIElementTypeImage'"

    async def test_label_with_single_quote_escaped(self):
        ctrl = DeviceController()
        ctrl._active_udid = "PHYS-0001"
        ctrl._device_type_cache["PHYS-0001"] = DeviceType.DEVICE
        ctrl.wda_client.find_elements_by_query = AsyncMock(return_value=[])

        await ctrl._wda_direct_query("PHYS-0001", label="O'Brien's")
        call = ctrl.wda_client.find_elements_by_query.call_args
        assert call[0][1] == "predicate string"
        assert "label ==[c] 'O\\'Brien\\'s'" in call[0][2]

    async def test_returns_parsed_elements(self):
        ctrl = DeviceController()
        ctrl._active_udid = "PHYS-0001"
        ctrl._device_type_cache["PHYS-0001"] = DeviceType.DEVICE
        ctrl.wda_client.find_elements_by_query = AsyncMock(
            return_value=[
                {
                    "type": "Button",
                    "AXLabel": "Done",
                    "AXUniqueId": "done_btn",
                    "frame": {"x": 10, "y": 20, "width": 80, "height": 40},
                    "enabled": True,
                },
            ]
        )

        elements, elapsed = await ctrl._wda_direct_query("PHYS-0001", identifier="done_btn")
        assert len(elements) == 1
        assert elements[0].type == "Button"
        assert elements[0].label == "Done"


class TestGetUIElementsWdaDispatch:
    """Test that get_ui_elements dispatches to WDA direct query for physical devices."""

    async def test_physical_with_filters_uses_direct_query(self):
        ctrl = DeviceController()
        ctrl._active_udid = "PHYS-0001"
        ctrl._device_type_cache["PHYS-0001"] = DeviceType.DEVICE
        ctrl.wda_client.find_elements_by_query = AsyncMock(
            return_value=[
                {
                    "type": "Button",
                    "AXLabel": "Done",
                    "AXUniqueId": "done_btn",
                    "frame": {"x": 10, "y": 20, "width": 80, "height": 40},
                    "enabled": True,
                },
            ]
        )
        ctrl.wda_client.describe_all = AsyncMock()

        elements, udid = await ctrl.get_ui_elements(
            "PHYS-0001",
            filter_identifier="done_btn",
        )
        assert len(elements) == 1
        assert elements[0].label == "Done"
        # Should NOT call describe_all
        ctrl.wda_client.describe_all.assert_not_called()
        # filter_identifier must map to the identifier locator (accessibility
        # id), not be misrouted into a label CONTAINS predicate.
        first_call = ctrl.wda_client.find_elements_by_query.call_args_list[0]
        assert first_call == call("PHYS-0001", "accessibility id", "done_btn")

    async def test_physical_filter_type_maps_to_type_predicate(self):
        ctrl = DeviceController()
        ctrl._active_udid = "PHYS-0001"
        ctrl._device_type_cache["PHYS-0001"] = DeviceType.DEVICE
        ctrl.wda_client.find_elements_by_query = AsyncMock(return_value=[])
        ctrl.wda_client.describe_all = AsyncMock()

        await ctrl.get_ui_elements("PHYS-0001", filter_type="Application")
        # filter_type must map to a type predicate, not a label BEGINSWITH.
        q = ctrl.wda_client.find_elements_by_query.call_args[0][2]
        assert "type == 'XCUIElementTypeApplication'" in q
        assert "BEGINSWITH" not in q

    async def test_physical_no_filters_uses_describe_all(self):
        ctrl = DeviceController()
        ctrl._active_udid = "PHYS-0001"
        ctrl._device_type_cache["PHYS-0001"] = DeviceType.DEVICE
        ctrl.wda_client.describe_all = AsyncMock(return_value=_FAKE_IDB_OUTPUT)
        ctrl.wda_client.find_elements_by_query = AsyncMock()

        elements, udid = await ctrl.get_ui_elements("PHYS-0001")
        assert len(elements) == 4
        # Should NOT call direct query
        ctrl.wda_client.find_elements_by_query.assert_not_called()

    async def test_simulator_with_filters_uses_describe_all(self):
        ctrl = DeviceController()
        ctrl._active_udid = "AAAA-1111"
        # Simulator (default) — no entry in _device_type_cache means SIMULATOR
        ctrl.idb.describe_all = AsyncMock(return_value=_FAKE_IDB_OUTPUT)
        ctrl.wda_client.find_elements_by_query = AsyncMock()

        elements, udid = await ctrl.get_ui_elements(
            "AAAA-1111",
            filter_label="Settings",
        )
        # Should use describe_all (idb), not WDA direct query
        ctrl.idb.describe_all.assert_called_once()
        ctrl.wda_client.find_elements_by_query.assert_not_called()

    async def test_physical_with_filters_and_valid_cache_uses_cache(self):
        ctrl = DeviceController()
        ctrl._active_udid = "PHYS-0001"
        ctrl._device_type_cache["PHYS-0001"] = DeviceType.DEVICE

        # Pre-populate cache
        import time

        from server.device.ui_elements import parse_elements

        cached_elements = parse_elements(_FAKE_IDB_OUTPUT)
        ctrl._ui_cache["PHYS-0001"] = (cached_elements, time.time())
        ctrl._cache_ttl = 3600       # a hit, not its expiry: 300 ms is a CI runner's hiccup
        # The on_screen marking's viewport lookup is its own concern
        # (tests/test_wda_tap_reachability.py); stubbed so this test still
        # measures only which path the read took.
        ctrl._wda_viewport = AsyncMock(return_value=None)

        ctrl.wda_client.find_elements_by_query = AsyncMock()
        ctrl.wda_client.describe_all = AsyncMock()

        elements, udid = await ctrl.get_ui_elements(
            "PHYS-0001",
            filter_label="Settings",
        )
        assert len(elements) == 1
        assert elements[0].label == "Settings"
        # Should use cache, NOT direct query or describe_all
        ctrl.wda_client.find_elements_by_query.assert_not_called()
        ctrl.wda_client.describe_all.assert_not_called()


    async def test_an_unprobed_read_is_not_cached(self):
        """The sweep reads without probing; the cache key is the udid alone.

        So storing that tree hands a caller that asked for probing a tree with
        the tab-bar and nav-bar children missing, and nothing in the entry says
        probing was skipped. tap_element builds screen context right after
        scroll_to_element returns, inside the 300ms TTL.
        """
        ctrl = DeviceController()
        ctrl._active_udid = "SIM-0001"
        ctrl._device_type_cache["SIM-0001"] = DeviceType.SIMULATOR
        ctrl.idb.describe_all = AsyncMock(return_value=_FAKE_IDB_OUTPUT)

        await ctrl.get_ui_elements("SIM-0001", probe_containers=False)
        assert "SIM-0001" not in ctrl._ui_cache, (
            "a tree read without container probing was stored in the shared cache"
        )

        await ctrl.get_ui_elements("SIM-0001", probe_containers=True)
        assert "SIM-0001" in ctrl._ui_cache, (
            "a probed read should still be cached"
        )


class TestGetScreenSummaryStrategy:
    """Test strategy parameter on get_screen_summary."""

    async def test_skeleton_strategy_physical_calls_build_skeleton(self):
        ctrl = DeviceController()
        ctrl._active_udid = "PHYS-0001"
        ctrl._device_type_cache["PHYS-0001"] = DeviceType.DEVICE
        ctrl.wda_client.build_screen_skeleton = AsyncMock(
            return_value=[
                {
                    "type": "TabBar",
                    "AXLabel": "Tab Bar",
                    "frame": {"x": 0, "y": 800, "width": 393, "height": 52},
                    "enabled": True,
                },
            ]
        )
        ctrl.wda_client.describe_all = AsyncMock()

        summary, _elements, udid = await ctrl.get_screen_summary(strategy="skeleton")
        assert udid == "PHYS-0001"
        ctrl.wda_client.build_screen_skeleton.assert_called_once_with("PHYS-0001")
        ctrl.wda_client.describe_all.assert_not_called()

    async def test_skeleton_strategy_simulator_falls_back(self):
        ctrl = DeviceController()
        ctrl._active_udid = "AAAA-1111"
        ctrl.idb.describe_all = AsyncMock(return_value=_FAKE_IDB_OUTPUT)
        ctrl.wda_client.build_screen_skeleton = AsyncMock()

        summary, _elements, udid = await ctrl.get_screen_summary(strategy="skeleton")
        assert udid == "AAAA-1111"
        # Simulator should NOT call build_screen_skeleton
        ctrl.wda_client.build_screen_skeleton.assert_not_called()
        ctrl.idb.describe_all.assert_called_once()

    async def test_no_strategy_default_behavior(self):
        ctrl = DeviceController()
        ctrl._active_udid = "AAAA-1111"
        ctrl.idb.describe_all = AsyncMock(return_value=_FAKE_IDB_OUTPUT)

        summary, _elements, udid = await ctrl.get_screen_summary()
        assert udid == "AAAA-1111"
        assert "summary" in summary
        ctrl.idb.describe_all.assert_called_once()


# ---------------------------------------------------------------------------
# UDID mapping (CoreDevice UUID -> libimobiledevice UDID)
# ---------------------------------------------------------------------------


def _usb_controller(phones, usb):
    """phones: {coredevice uuid: (name, hardware udid or None[, transport])};
    usb: usbmux's (udid, name) list. Aliases are recorded by the fake devicectl
    pass, as the real one records them from `hardwareProperties.udid`. Both
    are read at each listing, so a test can change them between listings."""
    from server.device.ios import devicectl

    ctrl = DeviceController()
    ctrl.simctl.list_devices = AsyncMock(return_value=[])

    async def list_physical():
        for core, (_, hw, *_) in phones.items():
            devicectl._remember_identity(core, hw or "")
        return [
            DeviceInfo(udid=core, name=spec[0], state=DeviceState.BOOTED,
                       device_type=DeviceType.DEVICE, os_version="iOS 26.5",
                       connection_type=spec[2] if len(spec) > 2 else "")
            for core, spec in phones.items()
        ]

    ctrl.devicectl.list_devices = list_physical
    ctrl.usbmux.list_devices = AsyncMock(return_value=[])
    ctrl.usbmux.get_usb_devices = AsyncMock(side_effect=lambda: None if usb is None else list(usb))
    return ctrl


class TestUdidMapping:
    async def test_list_devices_populates_mapping(self):
        """list_devices() maps a CoreDevice UUID to its USB UDID.

        Through `_usb_controller`, so the fake devicectl records the hardware
        UDID as an alias the way the real one does. Written without that, this
        passed by matching *names* -- which is the fallback #323 removed, so
        the test was exercising the path that no longer exists rather than the
        exact match it is named for."""
        ctrl = _usb_controller(
            {"B34C4EE9-CORE-DEVICE-UUID": ("iPhone 11", "00008030-AABBCCDDEEFF", "usb")},
            usb=[("00008030-AABBCCDDEEFF", "iPhone 11")],
        )

        await ctrl.list_devices()

        assert ctrl._usbmux_udid_map["B34C4EE9-CORE-DEVICE-UUID"] == "00008030-AABBCCDDEEFF"

    async def test_a_phone_with_no_hardware_udid_is_not_matched_by_name(self):
        """The fallback #323 removed, pinned so it cannot come back quietly.

        Every condition it needed is set up here: devicectl lists the phone
        with no hardware UDID, and its name is unique on both sides and matches
        exactly one usbmux entry. Before the removal this mapped; now it must
        not, because a name is not an identity -- two phones called "iPhone",
        which is the default, could be handed each other's UDID, and a crash
        pull then filed one phone's reports under the other on disk.

        Measured on devicectl 642.16 (Xcode 27): every paired physical device
        reports `hardwareProperties.udid`, so nothing reaches this state."""
        ctrl = _usb_controller(
            {"CORE-NO-HARDWARE-UDID": ("iPhone", None, "usb")},
            usb=[("00008030-SOMEUSBUDID", "iPhone")],
        )

        await ctrl.list_devices()

        assert "CORE-NO-HARDWARE-UDID" not in ctrl._usbmux_udid_map, (
            "a phone with no hardware UDID was matched to a usbmux device by name"
        )

    async def test_get_libimobiledevice_udid_cached(self):
        """get_libimobiledevice_udid returns cached value without refreshing."""
        ctrl = DeviceController()
        ctrl._usbmux_udid_map["CORE-UUID"] = "00008030-CACHED"
        ctrl.simctl.list_devices = AsyncMock(return_value=[])
        ctrl.devicectl.list_devices = AsyncMock(return_value=[])
        ctrl.usbmux.list_devices = AsyncMock(return_value=[])
        ctrl.usbmux.get_usb_devices = AsyncMock(return_value=[])

        result = await ctrl.get_libimobiledevice_udid("CORE-UUID")
        assert result == "00008030-CACHED"
        # Should not have called list_devices (no refresh needed)
        ctrl.simctl.list_devices.assert_not_called()

    async def test_get_libimobiledevice_udid_refreshes_on_miss(self):
        """A cache miss re-lists, and the alias recorded by that listing is
        what resolves the lookup."""
        ctrl = _usb_controller(
            {"NEW-CORE-UUID": ("iPhone 15 Pro", "00008030-NEWDEVICE", "usb")},
            usb=[("00008030-NEWDEVICE", "iPhone 15 Pro")],
        )

        result = await ctrl.get_libimobiledevice_udid("NEW-CORE-UUID")
        assert result == "00008030-NEWDEVICE"

    async def test_get_libimobiledevice_udid_returns_none_for_network_only(self):
        """Network-only devices have no usbmux UDID."""
        ctrl = DeviceController()
        ctrl.simctl.list_devices = AsyncMock(return_value=[])
        ctrl.devicectl.list_devices = AsyncMock(
            return_value=[
                DeviceInfo(
                    udid="WIFI-ONLY-UUID",
                    name="iPhone via Wi-Fi",
                    state=DeviceState.BOOTED,
                    device_type=DeviceType.DEVICE,
                    os_version="iOS 18.4",
                ),
            ]
        )
        ctrl.usbmux.list_devices = AsyncMock(return_value=[])
        ctrl.usbmux.get_usb_devices = AsyncMock(return_value=[])

        result = await ctrl.get_libimobiledevice_udid("WIFI-ONLY-UUID")
        assert result is None

    async def test_get_libimobiledevice_udid_accepts_the_hardware_udid(self):
        """The hardware UDID is what idevice_id, Xcode and Finder show. Passed
        to a crash pull, it was answered "not connected over USB" for an
        iPhone 12 that was plugged in. The alias is recorded by the refresh
        itself, as on a server that has not listed devices yet."""
        from server.device.ios import devicectl

        ctrl = DeviceController()
        ctrl.simctl.list_devices = AsyncMock(return_value=[])

        async def list_physical():
            devicectl._remember_identity("48CF8DD9-CORE-UUID", "00008101-HWUDID")
            return [DeviceInfo(
                udid="48CF8DD9-CORE-UUID", name="iPhone 12", state=DeviceState.BOOTED,
                device_type=DeviceType.DEVICE, os_version="iOS 26.5",
            )]

        ctrl.devicectl.list_devices = list_physical
        ctrl.usbmux.list_devices = AsyncMock(return_value=[])
        ctrl.usbmux.get_usb_devices = AsyncMock(return_value=[("00008101-HWUDID", "iPhone 12")])

        assert await ctrl.get_libimobiledevice_udid("00008101-HWUDID") == "00008101-HWUDID"
        # And once known, without another refresh.
        ctrl.simctl.list_devices.reset_mock()
        assert await ctrl.get_libimobiledevice_udid("00008101-HWUDID") == "00008101-HWUDID"
        ctrl.simctl.list_devices.assert_not_called()

    async def test_two_phones_with_one_name_each_get_their_own_usb_udid(self):
        """"iPhone" is the default name, and this Mac has two. Matched by name,
        one phone could be given the other's UDID, and its crash reports filed
        under the other -- on disk, once pulls kept a directory per phone. And
        usbmux keyed by name dropped one of the two before matching began."""
        from server.device.ios import devicectl

        ctrl = _usb_controller(
            {"CORE-A": ("iPhone", "00008101-AAAA"), "CORE-B": ("iPhone", "00008101-BBBB")},
            usb=[("00008101-AAAA", "iPhone"), ("00008101-BBBB", "iPhone")],
        )
        await ctrl.list_devices()

        assert ctrl._usbmux_udid_map == {"CORE-A": "00008101-AAAA", "CORE-B": "00008101-BBBB"}
        assert devicectl.canonical_device_id("00008101-BBBB") == "CORE-B"

    async def test_a_shared_name_is_never_matched_by_name(self):
        """No hardware UDID for one of two same-named phones: it stays
        unmatched rather than take the other's."""
        ctrl = _usb_controller(
            {"CORE-A": ("iPhone", None), "CORE-B": ("iPhone", "00008101-BBBB")},
            usb=[("00008101-BBBB", "iPhone")],
        )
        await ctrl.list_devices()

        assert ctrl._usbmux_udid_map == {"CORE-B": "00008101-BBBB"}

    async def test_two_phones_sharing_a_name_and_no_udid_are_left_unmatched(self):
        """Neither can be told apart by name, so neither gets the one USB
        device of that name -- not whichever happens to be listed first."""
        ctrl = _usb_controller(
            {"CORE-A": ("iPhone", None), "CORE-B": ("iPhone", None)},
            usb=[("00008101-XXXX", "iPhone")],
        )
        await ctrl.list_devices()

        assert ctrl._usbmux_udid_map == {}

    async def test_a_name_usbmux_lists_twice_is_never_matched_by_name(self):
        ctrl = _usb_controller(
            {"CORE-A": ("iPhone", None)},
            usb=[("00008101-XXXX", "iPhone"), ("00008101-YYYY", "iPhone")],
        )
        await ctrl.list_devices()

        assert ctrl._usbmux_udid_map == {}

    async def test_a_wired_phone_matches_when_usbmux_cannot_be_asked(self):
        """devicectl says the transport is wired, and its hardware UDID is the
        USB UDID. With pymobiledevice3 missing, usbmux answers nothing, and
        every phone used to read "not connected over USB"."""
        ctrl = _usb_controller({"CORE-A": ("iPhone 12", "00008101-AAAA", "usb")}, usb=None)
        await ctrl.list_devices()

        assert ctrl._usbmux_udid_map == {"CORE-A": "00008101-AAAA"}

    async def test_usbmux_answering_without_the_phone_wins_over_wired(self):
        """usbmux answered, and the phone is not on its list: a pull against
        that UDID would fail, so devicectl's "wired" does not overrule it
        (CodeRabbit on #324)."""
        ctrl = _usb_controller({"CORE-A": ("iPhone 12", "00008101-AAAA", "usb")}, usb=[])
        await ctrl.list_devices()

        assert ctrl._usbmux_udid_map == {}

    async def test_an_unplugged_phone_loses_its_usb_mapping(self):
        """It kept it, and a phone now on Wi-Fi was pulled over a USB
        connection that no longer existed."""
        phones = {"CORE-A": ("iPhone 12", "00008101-AAAA", "usb")}
        usb = [("00008101-AAAA", "iPhone 12")]
        ctrl = _usb_controller(phones, usb)
        await ctrl.list_devices()
        assert ctrl._usbmux_udid_map == {"CORE-A": "00008101-AAAA"}

        phones["CORE-A"] = ("iPhone 12", "00008101-AAAA", "localNetwork")
        usb.clear()
        await ctrl.list_devices()

        assert ctrl._usbmux_udid_map == {}

    async def test_a_phone_missing_from_a_listing_keeps_its_mapping(self):
        """A failed or partial devicectl listing is not evidence it moved."""
        phones = {"CORE-A": ("iPhone 12", "00008101-AAAA", "usb")}
        ctrl = _usb_controller(phones, usb=[("00008101-AAAA", "iPhone 12")])
        await ctrl.list_devices()
        phones.clear()

        await ctrl.list_devices()

        assert ctrl._usbmux_udid_map == {"CORE-A": "00008101-AAAA"}

    async def test_the_name_fallback_never_takes_a_udid_another_phone_matched(self):
        """usbmux and devicectl can name one phone differently; the fallback
        must not hand a phone the UDID another already matched exactly."""
        ctrl = _usb_controller(
            {"CORE-A": ("Phone A", "00008101-AAAA"), "CORE-B": ("iPhone", None)},
            usb=[("00008101-AAAA", "iPhone")],
        )
        await ctrl.list_devices()

        assert ctrl._usbmux_udid_map == {"CORE-A": "00008101-AAAA"}

    async def test_a_phone_with_a_udid_not_on_usb_is_not_matched_by_name(self):
        """Its hardware UDID is not on usbmux's list, so it is not on USB --
        whatever else on USB happens to share its name."""
        ctrl = _usb_controller(
            {"CORE-WIFI": ("iPad", "00008027-WIFI")},
            usb=[("00008027-OTHER", "iPad")],
        )
        await ctrl.list_devices()

        assert ctrl._usbmux_udid_map == {}

    async def test_get_libimobiledevice_udid_pre_ios17_passthrough(self):
        """Pre-iOS 17 devices already use libimobiledevice UDIDs — return as-is."""
        ctrl = DeviceController()
        usbmux_udid = "4999b9b773908e7326d0405bedb5f57e277402f8"
        # Simulate usbmux-discovered device (already in device type cache)
        ctrl._device_type_cache[usbmux_udid] = DeviceType.DEVICE
        ctrl.simctl.list_devices = AsyncMock(return_value=[])
        ctrl.devicectl.list_devices = AsyncMock(return_value=[])
        ctrl.usbmux.list_devices = AsyncMock(return_value=[])
        ctrl.usbmux.get_usb_devices = AsyncMock(return_value=[])

        result = await ctrl.get_libimobiledevice_udid(usbmux_udid)
        assert result == usbmux_udid
        # Should not need to refresh
        ctrl.simctl.list_devices.assert_not_called()


# ---------------------------------------------------------------------------
# Android device support
# ---------------------------------------------------------------------------


def _android_device(
    udid: str = "emulator-5554",
    name: str = "Pixel_7_API_34",
    state: DeviceState = DeviceState.BOOTED,
    device_type: DeviceType = DeviceType.ANDROID_EMULATOR,
) -> DeviceInfo:
    return DeviceInfo(
        udid=udid,
        name=name,
        state=state,
        device_type=device_type,
        os_version="14",
        runtime="API 34",
        device_family="Android",
    )


class TestIsAndroid:
    def test_android_emulator(self):
        ctrl = DeviceController()
        ctrl._device_type_cache["emulator-5554"] = DeviceType.ANDROID_EMULATOR
        assert ctrl._is_android("emulator-5554") is True

    def test_android_device(self):
        ctrl = DeviceController()
        ctrl._device_type_cache["R5CR10XXXXX"] = DeviceType.ANDROID_DEVICE
        assert ctrl._is_android("R5CR10XXXXX") is True

    def test_simulator_is_not_android(self):
        ctrl = DeviceController()
        ctrl._device_type_cache["AAAA-1111"] = DeviceType.SIMULATOR
        assert ctrl._is_android("AAAA-1111") is False

    def test_physical_ios_is_not_android(self):
        ctrl = DeviceController()
        ctrl._device_type_cache["PHYS-0001"] = DeviceType.DEVICE
        assert ctrl._is_android("PHYS-0001") is False


class TestAndroidAppLifecycle:
    async def test_launch_android_uses_adb(self):
        ctrl = DeviceController()
        ctrl._active_udid = "emulator-5554"
        ctrl._device_type_cache["emulator-5554"] = DeviceType.ANDROID_EMULATOR
        ctrl.adb.launch_app = AsyncMock()
        ctrl.simctl.launch_app = AsyncMock()

        udid, _ = await ctrl.launch_app("com.example.app")
        ctrl.adb.launch_app.assert_called_once_with("emulator-5554", "com.example.app")
        ctrl.simctl.launch_app.assert_not_called()
        assert udid == "emulator-5554"

    async def test_terminate_android_uses_adb(self):
        ctrl = DeviceController()
        ctrl._active_udid = "emulator-5554"
        ctrl._device_type_cache["emulator-5554"] = DeviceType.ANDROID_EMULATOR
        ctrl.adb.terminate_app = AsyncMock()
        ctrl.adb.package_installed = AsyncMock(return_value=True)
        ctrl.simctl.terminate_app = AsyncMock()

        assert await ctrl.terminate_app("com.example.app") == ("emulator-5554", None)
        ctrl.adb.terminate_app.assert_called_once_with("emulator-5554", "com.example.app")
        ctrl.simctl.terminate_app.assert_not_called()

    async def test_terminate_android_refuses_a_package_that_is_not_installed(self):
        """force-stop exits 0 for any name, measured on Android 10 (review)."""
        ctrl = DeviceController()
        ctrl._active_udid = "emulator-5554"
        ctrl._device_type_cache["emulator-5554"] = DeviceType.ANDROID_EMULATOR
        ctrl.adb.terminate_app = AsyncMock()
        ctrl.adb.package_installed = AsyncMock(return_value=False)
        with pytest.raises(InvalidDeviceRequestError, match="not installed"):
            await ctrl.terminate_app("com.typo.app")
        ctrl.adb.terminate_app.assert_not_called()

    async def test_install_android_uses_adb(self):
        ctrl = DeviceController()
        ctrl._active_udid = "emulator-5554"
        ctrl._device_type_cache["emulator-5554"] = DeviceType.ANDROID_EMULATOR
        ctrl.adb.install_app = AsyncMock()
        ctrl.simctl.install_app = AsyncMock()

        await ctrl.install_app("/path/to/app.apk")
        ctrl.adb.install_app.assert_called_once_with("emulator-5554", "/path/to/app.apk")
        ctrl.simctl.install_app.assert_not_called()

    async def test_uninstall_android_uses_adb(self):
        ctrl = DeviceController()
        ctrl._active_udid = "emulator-5554"
        ctrl._device_type_cache["emulator-5554"] = DeviceType.ANDROID_EMULATOR
        ctrl.adb.uninstall_app = AsyncMock()
        ctrl.simctl.uninstall_app = AsyncMock()

        await ctrl.uninstall_app("com.example.app")
        ctrl.adb.uninstall_app.assert_called_once_with("emulator-5554", "com.example.app")
        ctrl.simctl.uninstall_app.assert_not_called()

    async def test_list_apps_android_uses_adb(self):
        ctrl = DeviceController()
        ctrl._active_udid = "emulator-5554"
        ctrl._device_type_cache["emulator-5554"] = DeviceType.ANDROID_EMULATOR
        ctrl.adb.list_apps = AsyncMock(return_value=[])
        ctrl.simctl.list_apps = AsyncMock(return_value=[])

        apps, udid = await ctrl.list_apps()
        ctrl.adb.list_apps.assert_called_once_with("emulator-5554")
        ctrl.simctl.list_apps.assert_not_called()

    async def test_screenshot_android_uses_adb(self):
        ctrl = DeviceController()
        ctrl._active_udid = "emulator-5554"
        ctrl._device_type_cache["emulator-5554"] = DeviceType.ANDROID_EMULATOR
        fake_png = b"\x89PNG" + b"\x00" * 10000  # Must be >8KB to avoid blank detection
        ctrl.adb.screenshot = AsyncMock(return_value=fake_png)
        ctrl.simctl.screenshot = AsyncMock()

        with patch("server.device.controller.process_screenshot") as mock_proc:
            mock_proc.return_value = (b"processed", "image/png")
            result_bytes, media_type = await ctrl.screenshot(format="png", scale=0.5)

        ctrl.adb.screenshot.assert_called_once_with("emulator-5554")
        ctrl.simctl.screenshot.assert_not_called()


class TestAndroidListDevicesMerge:
    async def test_list_devices_includes_android(self):
        ctrl = DeviceController()
        ctrl.simctl.list_devices = AsyncMock(
            return_value=[
                _device(udid="SIM-1111", state=DeviceState.BOOTED),
            ]
        )
        ctrl.devicectl.list_devices = AsyncMock(return_value=[])
        ctrl.usbmux.list_devices = AsyncMock(return_value=[])
        ctrl.usbmux.get_usb_devices = AsyncMock(return_value=[])
        ctrl.adb.list_devices = AsyncMock(
            return_value=[
                _android_device(udid="emulator-5554"),
            ]
        )

        devices = await ctrl.list_devices()
        assert len(devices) == 2
        udids = [d.udid for d in devices]
        assert "SIM-1111" in udids
        assert "emulator-5554" in udids

        # Verify device type cache was populated
        assert ctrl._device_type_cache["emulator-5554"] == DeviceType.ANDROID_EMULATOR


class TestAndroidCheckTools:
    async def test_check_tools_includes_adb(self):
        ctrl = DeviceController()
        ctrl.simctl.is_available = AsyncMock(return_value=True)
        ctrl.idb.is_available = AsyncMock(return_value=True)
        ctrl.devicectl.is_available = AsyncMock(return_value=True)
        ctrl.pmd3.is_available = AsyncMock(return_value=True)
        ctrl.adb.is_available = AsyncMock(return_value=True)
        with patch("server.device.ios.tunneld.is_tunneld_running", return_value=True):
            tools = await ctrl.check_tools()
        assert "adb" in tools
        assert tools["adb"] is True

    async def test_check_tools_adb_missing(self):
        ctrl = DeviceController()
        ctrl.simctl.is_available = AsyncMock(return_value=True)
        ctrl.idb.is_available = AsyncMock(return_value=False)
        ctrl.devicectl.is_available = AsyncMock(return_value=False)
        ctrl.pmd3.is_available = AsyncMock(return_value=False)
        ctrl.adb.is_available = AsyncMock(return_value=False)
        with patch("server.device.ios.tunneld.is_tunneld_running", return_value=False):
            tools = await ctrl.check_tools()
        assert tools["adb"] is False


class TestAndroidUIBackendSelection:
    def test_android_emulator_uses_u2_backend(self):
        ctrl = DeviceController()
        ctrl._device_type_cache["emulator-5554"] = DeviceType.ANDROID_EMULATOR
        from server.device.android.u2_client import U2Backend

        assert isinstance(ctrl._ui_backend("emulator-5554"), U2Backend)

    def test_android_physical_uses_u2_backend(self):
        ctrl = DeviceController()
        ctrl._device_type_cache["ZY224H6L"] = DeviceType.ANDROID_DEVICE
        from server.device.android.u2_client import U2Backend

        assert isinstance(ctrl._ui_backend("ZY224H6L"), U2Backend)


#: The sweep opens by asking the device for its viewport -- a targeted query
#: for the Application element -- so a harness that feeds reads as a fixed
#: sequence has to answer that separately or the first read is consumed by it.
#: It used to come from a per-model dimensions table, which was wrong for every
#: model it listed (#210) and has been removed.
def _feed_reads(ctrl, *responses, udid="AAAA-1111", width=402.0, height=852.0):
    screen = UIElement(
        type="Application", label="App", identifier="",
        frame={"x": 0.0, "y": 0.0, "width": width, "height": height},
    )
    remaining = list(responses)

    async def _read(*_a, **kw):
        if kw.get("filter_type") == "Application":
            return ([screen], udid)
        return remaining.pop(0)

    ctrl.get_ui_elements = _read
    return ctrl


class TestScrollToElement:
    async def test_requires_label_or_identifier(self):
        ctrl = DeviceController()
        with pytest.raises(DeviceError, match="label or identifier"):
            await ctrl.scroll_to_element()

    def _ios_ctrl(self, backend):
        ctrl = DeviceController()
        ctrl._device_type_cache["AAAA-1111"] = DeviceType.SIMULATOR
        ctrl.resolve_udid = AsyncMock(return_value="AAAA-1111")
        ctrl._invalidate_ui_cache = MagicMock()
        ctrl._ui_backend = MagicMock(return_value=backend)
        return ctrl

    @staticmethod
    def _el(y: float, *, height: float = 40.0):
        return UIElement(
            type="Button", label="Log", identifier="button_log",
            frame={"x": 100.0, "y": y, "width": 120.0, "height": height},
        )

    async def test_ios_already_visible_no_swipe(self):
        backend = MagicMock()
        backend.swipe = AsyncMock()
        ctrl = self._ios_ctrl(backend)
        # On-screen from the first fetch (center 420, within [0, 818]).
        _feed_reads(ctrl, *[([self._el(400)], "AAAA-1111")] * 4)

        result = await ctrl.scroll_to_element(identifier="button_log")
        assert result["status"] == "ok"
        assert result["element"]["identifier"] == "button_log"
        assert result["element"]["y"] == 420.0
        backend.swipe.assert_not_called()

    async def test_ios_scrolls_toward_offscreen_below(self):
        backend = MagicMock()
        backend.swipe = AsyncMock()
        ctrl = self._ios_ctrl(backend)
        # Reads, in order: the cold (probing) lookup finds it below the
        # viewport; a plain read finds it too, so it is an ordinary element
        # rather than a probe-only one and the sweep may stop probing; after the
        # swipe it is in view; then the settle re-confirm.
        _feed_reads(
            ctrl,
            ([self._el(1000)], "AAAA-1111"),
            ([self._el(1000)], "AAAA-1111"),
            ([self._el(400)], "AAAA-1111"),
            ([self._el(400)], "AAAA-1111"),
        )

        result = await ctrl.scroll_to_element(identifier="button_log")
        assert result["status"] == "ok"
        backend.swipe.assert_called_once()
        # A target below the viewport should be revealed by a finger swipe UP
        # (start_y > end_y), which scrolls the content down.
        args = backend.swipe.call_args.args
        start_y, end_y = args[2], args[4]
        assert start_y > end_y

    async def test_ios_scrolls_toward_offscreen_above(self):
        backend = MagicMock()
        backend.swipe = AsyncMock()
        ctrl = self._ios_ctrl(backend)
        # Reads, in order: the cold lookup finds it tucked under the top nav bar
        # (top edge 4 < 50 inset); a plain read finds it too, so it is not
        # probe-only; after scrolling up it is in view; then the settle
        # re-confirm.
        _feed_reads(
            ctrl,
            ([self._el(4)], "AAAA-1111"),
            ([self._el(4)], "AAAA-1111"),
            ([self._el(120)], "AAAA-1111"),
            ([self._el(120)], "AAAA-1111"),
        )

        result = await ctrl.scroll_to_element(identifier="button_log")
        assert result["status"] == "ok"
        backend.swipe.assert_called_once()
        # A target hidden above should be revealed by a finger swipe DOWN
        # (start_y < end_y), which scrolls the content up.
        args = backend.swipe.call_args.args
        start_y, end_y = args[2], args[4]
        assert start_y < end_y

    async def test_ios_not_found_after_budget(self):
        backend = MagicMock()
        backend.swipe = AsyncMock()
        ctrl = self._ios_ctrl(backend)
        # Never located (lazy/recycled row) → blind sweep, never visible.
        ctrl.get_ui_elements = AsyncMock(return_value=([], "AAAA-1111"))

        result = await ctrl.scroll_to_element(identifier="button_log", max_swipes=3)
        assert result["status"] == "not_found"
        assert backend.swipe.await_count > 0

    async def test_ios_aborts_when_container_stalls(self):
        backend = MagicMock()
        backend.swipe = AsyncMock()
        ctrl = self._ios_ctrl(backend)
        # Located below the viewport but the frame never moves → end of travel.
        ctrl.get_ui_elements = AsyncMock(return_value=([self._el(1000)], "AAAA-1111"))

        result = await ctrl.scroll_to_element(identifier="button_log", max_swipes=10)
        assert result["status"] == "not_found"
        # Stall detected after a couple of swipes — nowhere near the full budget.
        assert backend.swipe.await_count <= 3

    async def test_android_ok_delegates_to_backend(self):
        ctrl = DeviceController()
        ctrl._device_type_cache["emulator-5554"] = DeviceType.ANDROID_EMULATOR
        ctrl.resolve_udid = AsyncMock(return_value="emulator-5554")
        ctrl._invalidate_ui_cache = MagicMock()

        element = {"label": "Log", "identifier": "button_log",
                   "type": "Button", "x": 100, "y": 200}
        # `_ui_backend` is deliberately left alone so the real Android
        # routing runs -- mocking it away made this test unable to notice
        # Android selecting the wrong backend, which is the thing it is
        # named for. Only the backend's own call is stubbed.
        ctrl.u2.scroll_into_view = AsyncMock(return_value=element)

        result = await ctrl.scroll_to_element(identifier="button_log", max_swipes=5)
        assert result["status"] == "ok"
        assert result["element"] == element
        assert result["udid"] == "emulator-5554"
        # The value, not just the key. Asserting presence let the
        # precedence test next door stand in for Android routing, and that
        # one mocks `_ui_backend` -- so both could pass with Android
        # wrongly selecting sim-bridge.
        assert result["backend"] == "u2"
        ctrl.u2.scroll_into_view.assert_called_once_with(
            "emulator-5554", identifier="button_log", label=None, max_swipes=5, report=ANY,
        )

    async def test_android_default_budget_reaches_a_long_list(self):
        """Unset is Android's own default, 30 -- not iOS's 10. A swipe moves
        about 7.5 rows, so 10 reached about row 75 and a deeper row read as
        absent (#232)."""
        from server.device.android.u2_client import DEFAULT_MAX_SWIPES

        ctrl = DeviceController()
        ctrl._device_type_cache["emulator-5554"] = DeviceType.ANDROID_EMULATOR
        ctrl.resolve_udid = AsyncMock(return_value="emulator-5554")
        ctrl._invalidate_ui_cache = MagicMock()
        ctrl.u2.scroll_into_view = AsyncMock(return_value={"label": "Row 150"})

        await ctrl.scroll_to_element(label="Row 150")
        assert DEFAULT_MAX_SWIPES == 30
        assert ctrl.u2.scroll_into_view.call_args.kwargs["max_swipes"] == 30

    async def test_android_not_found_names_the_budget_it_used(self):
        """The miss says how far down it looked: the default it actually
        used, not an unset value."""
        ctrl = DeviceController()
        ctrl._device_type_cache["emulator-5554"] = DeviceType.ANDROID_EMULATOR
        ctrl.resolve_udid = AsyncMock(return_value="emulator-5554")
        ctrl._invalidate_ui_cache = MagicMock()

        async def miss(*a, report=None, **k):
            report.update(swipes=90, moved=True, ends=["top"])
            return None

        ctrl.u2.scroll_into_view = miss
        result = await ctrl.scroll_to_element(label="Row 999")
        assert result["status"] == "not_found"
        assert "within 30 swipes down" in result["detail"], result["detail"]

    async def test_android_miss_at_the_deadline_says_it_may_be_there(self):
        ctrl = DeviceController()
        ctrl._device_type_cache["emulator-5554"] = DeviceType.ANDROID_EMULATOR
        ctrl.resolve_udid = AsyncMock(return_value="emulator-5554")
        ctrl._invalidate_ui_cache = MagicMock()

        async def out_of_time(*a, report=None, **k):
            report.update(swipes=97, moved=True, timed_out=True, deadline_s=120.0)
            return None

        ctrl.u2.scroll_into_view = out_of_time
        result = await ctrl.scroll_to_element(label="Row 999")
        assert result["status"] == "not_found"
        assert "120s deadline after 97 swipes" in result["detail"], result["detail"]
        assert "may be there" in result["detail"]
        assert result["scroll"]["timed_out"] is True

    async def test_ios_default_budget_is_unchanged(self):
        """iOS swipes cover about 17 rows, so it keeps 10 (#232 is Android's)."""
        ctrl = DeviceController()
        ctrl._device_type_cache["AAAA-1111"] = DeviceType.SIMULATOR
        ctrl.resolve_udid = AsyncMock(return_value="AAAA-1111")
        ctrl._invalidate_ui_cache = MagicMock()
        ctrl._warn_if_input_is_suppressed = AsyncMock()
        ctrl._ios_scroll_to_element = AsyncMock(return_value=None)
        ctrl._done_with_deep_element = AsyncMock()

        await ctrl.scroll_to_element(label="Row 150")
        assert ctrl._ios_scroll_to_element.call_args.kwargs["max_swipes"] == 10

    async def test_android_not_found(self):
        ctrl = DeviceController()
        ctrl._device_type_cache["emulator-5554"] = DeviceType.ANDROID_EMULATOR
        ctrl.resolve_udid = AsyncMock(return_value="emulator-5554")
        ctrl._invalidate_ui_cache = MagicMock()

        backend = MagicMock()
        backend.scroll_into_view = AsyncMock(return_value=None)
        ctrl._ui_backend = MagicMock(return_value=backend)

        result = await ctrl.scroll_to_element(label="Nope")
        assert result["status"] == "not_found"


class TestTapElementIosScroll:
    """iOS tap_element auto-scrolls an off-screen target into view, then taps."""

    def _ios_ctrl(self, backend):
        ctrl = DeviceController()
        ctrl._device_type_cache["AAAA-1111"] = DeviceType.SIMULATOR
        ctrl.resolve_udid = AsyncMock(return_value="AAAA-1111")
        ctrl._invalidate_ui_cache = MagicMock()
        ctrl._ui_backend = MagicMock(return_value=backend)
        return ctrl

    @staticmethod
    def _target():
        return UIElement(
            type="Button", label="Sign out", identifier="_SignOut button",
            frame={"x": 20.0, "y": 400.0, "width": 360.0, "height": 44.0},
        )

    async def test_miss_then_scroll_then_tap(self):
        backend = MagicMock()
        backend.tap = AsyncMock()
        ctrl = self._ios_ctrl(backend)
        # Traditional fetch misses (off-screen); scroll brings it into view.
        ctrl.get_ui_elements = AsyncMock(return_value=([], "AAAA-1111"))
        ctrl._ios_scroll_to_element = AsyncMock(return_value=self._target())

        # `scroll_to_find=True` explicitly: the default is now to ask the
        # knowledge base and sweep only on a screen recorded as scrolling
        # (#274). This test is about the sweep, so it opts in.
        result = await ctrl.tap_element(
            identifier="_SignOut button", skip_stability_check=True,
            scroll_to_find=True,
        )
        assert result["status"] == "ok"
        assert result["tapped"]["identifier"] == "_SignOut button"
        ctrl._ios_scroll_to_element.assert_awaited_once_with(
            "AAAA-1111", label=None, identifier="_SignOut button", max_swipes=10,
            # tap_element has already established the element is absent, so the
            # scroll loop skips its own opening lookup — a full tree read.
            target_known_absent=True,
            # An out-parameter: the sweep fills it in with how many swipes it
            # ran and whether anything moved, so not_found can tell the caller
            # the screen was touched (#274).
            report=ANY,
            # Off WDA there is no depth to set (F35).
            snapshot_depth=None,
            # The caller chose no depth, so through WDA the sweep may look
            # below the action depth (#475).
            deepen=True,
            # A simulator's lookup is not the push, so neither is its sweep (#678).
            pushed=False,
        )
        backend.tap.assert_awaited_once()

    async def test_scroll_to_find_false_skips_scroll(self):
        backend = MagicMock()
        backend.tap = AsyncMock()
        ctrl = self._ios_ctrl(backend)
        ctrl.get_ui_elements = AsyncMock(return_value=([], "AAAA-1111"))
        ctrl._ios_scroll_to_element = AsyncMock(return_value=self._target())

        with patch(
            "server.device.ui.lookup._capture_screenshot",
            AsyncMock(return_value=None),
        ):
            result = await ctrl.tap_element(
                identifier="_SignOut button", scroll_to_find=False,
            )
        assert result["status"] == "not_found"
        ctrl._ios_scroll_to_element.assert_not_called()

    async def test_scroll_miss_returns_not_found(self):
        backend = MagicMock()
        backend.tap = AsyncMock()
        ctrl = self._ios_ctrl(backend)
        ctrl.get_ui_elements = AsyncMock(return_value=([], "AAAA-1111"))
        ctrl._ios_scroll_to_element = AsyncMock(return_value=None)

        with patch(
            "server.device.ui.lookup._capture_screenshot",
            AsyncMock(return_value=None),
        ):
            # Explicit, because the default is now to ask the knowledge base
            # and sweep only on a screen recorded as scrolling (#274).
            # This test is about the sweep itself, so it opts in.
            result = await ctrl.tap_element(label="Nope", scroll_to_find=True)
        assert result["status"] == "not_found"
        ctrl._ios_scroll_to_element.assert_awaited_once()
        backend.tap.assert_not_called()


class TestTapElementAutoScroll:
    def _android_ctrl(self):
        ctrl = DeviceController()
        ctrl._device_type_cache["emulator-5554"] = DeviceType.ANDROID_EMULATOR
        ctrl.resolve_udid = AsyncMock(return_value="emulator-5554")
        ctrl._invalidate_ui_cache = MagicMock()
        return ctrl

    async def test_scrolls_then_taps_when_offscreen(self):
        ctrl = self._android_ctrl()
        backend = MagicMock()
        # first selector tap misses (off-screen), succeeds after scroll
        backend.tap_by_selector = AsyncMock(
            side_effect=[None, {"identifier": "button_log", "type": "Button", "x": 1, "y": 2}]
        )
        backend.scroll_into_view = AsyncMock(return_value={"identifier": "button_log"})
        ctrl._ui_backend = MagicMock(return_value=backend)

        result = await ctrl.tap_element(identifier="button_log")
        assert result["status"] == "ok"
        backend.scroll_into_view.assert_called_once_with(
            "emulator-5554", identifier="button_log", label=None, report=ANY,
        )
        assert backend.tap_by_selector.call_count == 2

    async def test_no_scroll_when_already_tappable(self):
        ctrl = self._android_ctrl()
        backend = MagicMock()
        backend.tap_by_selector = AsyncMock(
            return_value={"identifier": "button_log", "type": "Button", "x": 1, "y": 2}
        )
        backend.scroll_into_view = AsyncMock()
        ctrl._ui_backend = MagicMock(return_value=backend)

        result = await ctrl.tap_element(identifier="button_log")
        assert result["status"] == "ok"
        backend.scroll_into_view.assert_not_called()

    async def test_scroll_to_find_false_skips_scroll(self):
        ctrl = self._android_ctrl()
        backend = MagicMock()
        backend.tap_by_selector = AsyncMock(return_value=None)  # miss
        backend.scroll_into_view = AsyncMock()
        ctrl._ui_backend = MagicMock(return_value=backend)
        # with scrolling disabled, it falls through to the dump path → not_found
        ctrl.get_ui_elements = AsyncMock(return_value=([], "emulator-5554"))

        with patch("server.device.ui.lookup._capture_screenshot", AsyncMock(return_value=None)):
            result = await ctrl.tap_element(identifier="button_log", scroll_to_find=False)
        assert result["status"] == "not_found"
        backend.scroll_into_view.assert_not_called()


class TestActiveDeviceRefreshAtStartup:
    """The sidecar has to be rewritten when the server starts, not when a
    later resolve happens to take the right branch."""

    async def test_a_restored_device_gains_its_name_at_startup(self):
        """__init__ restores the UDID without running the setter, so the
        sidecar keeps whatever the previous server wrote -- a bare UDID for
        anything written before the name and type existed."""
        from server.lifecycle.state import read_active_device, write_active_udid

        write_active_udid("AAAA-1111")

        ctrl = DeviceController()
        assert read_active_device() == {"udid": "AAAA-1111"}, "precondition"

        ctrl._device_name_cache = {"AAAA-1111": "iPhone 16 Pro"}
        ctrl._device_type_cache = {"AAAA-1111": DeviceType.SIMULATOR}
        ctrl.refresh_active_device()

        assert read_active_device() == {
            "udid": "AAAA-1111",
            "name": "iPhone 16 Pro",
            "type": "simulator",
        }

    async def test_an_empty_cache_does_not_erase_a_good_name(self):
        """list_devices() swallows DeviceError per backend, so a failed simctl
        or a deleted simulator produces exactly the same empty cache as
        "nothing is connected". Refreshing on that replaced a good name with a
        bare UDID -- the symptom this method exists to prevent, caused by it."""
        from server.lifecycle.state import read_active_device, write_active_udid

        write_active_udid("AAAA-1111", "iPhone 16 Pro", "simulator")
        ctrl = DeviceController()
        ctrl._device_name_cache = {}
        ctrl._device_type_cache = {}

        ctrl.refresh_active_device()

        assert read_active_device() == {
            "udid": "AAAA-1111",
            "name": "iPhone 16 Pro",
            "type": "simulator",
        }, "a cache miss erased the stored name"

    async def test_a_type_only_cache_hit_still_refreshes(self):
        """The two caches are filled by the same call but are not identical --
        a device can be typed without being named."""
        from server.lifecycle.state import read_active_device, write_active_udid

        write_active_udid("AAAA-1111")
        ctrl = DeviceController()
        ctrl._device_name_cache = {}
        ctrl._device_type_cache = {"AAAA-1111": DeviceType.SIMULATOR}

        ctrl.refresh_active_device()

        assert read_active_device() == {"udid": "AAAA-1111", "type": "simulator"}

    async def test_it_does_nothing_without_an_active_device(self):
        from server.lifecycle.state import read_active_device

        ctrl = DeviceController()
        ctrl.refresh_active_device()
        assert read_active_device() == {}

    async def test_it_is_a_no_op_when_the_sidecar_already_agrees(self):
        """The dedup guard has to hold here, or every start rewrites the file."""
        from server.lifecycle import state

        ctrl = DeviceController()
        ctrl._device_name_cache = {"AAAA-1111": "iPhone 16 Pro"}
        ctrl._device_type_cache = {"AAAA-1111": DeviceType.SIMULATOR}
        ctrl._active_udid = "AAAA-1111"

        writes = 0
        real = state.write_active_udid

        def counting(udid, name=None, kind=None, **kw):
            nonlocal writes
            writes += 1
            return real(udid, name, kind, **kw)

        with patch.object(
            __import__("server.device.controller", fromlist=["x"]),
            "write_active_udid", counting,
        ):
            ctrl.refresh_active_device()
            ctrl.refresh_active_device()
        assert writes == 0, "refresh rewrote a sidecar that already agreed"


class TestALaunchThatNeverCameUp:
    """#235: `launch_app` answered `launched` for an app iOS refused.

    On iOS 27 an app without a scene manifest is killed at startup. The
    process survives 2.3s (measured), so a liveness check that runs before
    that reports success and one that waits for it costs every launch 2.5s.
    The signal used instead is the app becoming frontmost.
    """

    def _ctrl(self, *, frontmost: bool, alive: bool, name="Probe"):
        ctrl = DeviceController()
        ctrl._device_type_cache["AAAA-1111"] = DeviceType.SIMULATOR
        ctrl.resolve_udid = AsyncMock(return_value="AAAA-1111")
        ctrl._invalidate_ui_cache = MagicMock()
        ctrl.simctl.launch_app = AsyncMock(return_value=4242)
        ctrl.simctl.app_display_name = AsyncMock(return_value=name)
        ctrl.simctl.process_is_alive = MagicMock(return_value=alive)
        ctrl.simctl.why_launch_failed = AsyncMock(return_value=". because reasons")
        on_screen = name if frontmost else "SpringBoard"
        ctrl.get_ui_elements = AsyncMock(return_value=(
            [UIElement(type="Application", label=on_screen, identifier="",
                       frame={"x": 0, "y": 0, "width": 393, "height": 852})],
            "AAAA-1111",
        ))
        ctrl._LAUNCH_FRONTMOST_TIMEOUT_S = 0.05
        ctrl._LAUNCH_FRONTMOST_INTERVAL_S = 0.01
        return ctrl

    async def test_an_app_that_comes_up_is_a_success(self):
        ctrl = self._ctrl(frontmost=True, alive=True)
        assert (await ctrl.launch_app("com.example.App"))[0] == "AAAA-1111"

    async def test_an_app_that_never_appears_and_is_gone_is_a_failure(self):
        ctrl = self._ctrl(frontmost=False, alive=False)
        with pytest.raises(DeviceError, match="was launched and is not running"):
            await ctrl.launch_app("com.example.App")

    async def test_the_reason_is_carried_into_the_error(self):
        ctrl = self._ctrl(frontmost=False, alive=False)
        with pytest.raises(DeviceError, match="because reasons"):
            await ctrl.launch_app("com.example.App")

    async def test_a_slow_app_that_is_still_running_is_not_failed(self):
        """Refusing here would fail every cold start on a loaded machine; the
        caller has `wait_for_element` for readiness."""
        ctrl = self._ctrl(frontmost=False, alive=True)
        assert (await ctrl.launch_app("com.example.App"))[0] == "AAAA-1111"

    async def test_an_app_whose_name_cannot_be_read_falls_back_to_the_process(self):
        """No name means the screen cannot answer, so the pid must.

        An earlier version returned "frontmost" here, which skipped the
        liveness check entirely and reported a dead process as a successful
        launch (CodeRabbit on #247). Not being able to tell from the screen
        is not the same as nothing being wrong.
        """
        ctrl = self._ctrl(frontmost=False, alive=True, name=None)
        assert (await ctrl.launch_app("com.example.App"))[0] == "AAAA-1111"

    async def test_an_unreadable_name_with_a_dead_process_is_still_a_failure(self):
        ctrl = self._ctrl(frontmost=False, alive=False, name=None)
        with pytest.raises(DeviceError, match="was launched and is not running"):
            await ctrl.launch_app("com.example.App")


    async def test_a_launch_that_reached_the_front_says_so(self):
        ctrl = self._ctrl(frontmost=True, alive=True)
        _, info = await ctrl.launch_app("com.example.App")
        assert info["front_confirmed"] is True
        assert "warning" not in info

    async def test_a_running_app_that_never_reached_the_front_is_reported(self):
        """#808: a launch that returned before Safari was in front left
        every read showing Settings, and said nothing."""
        ctrl = self._ctrl(frontmost=False, alive=True)
        _, info = await ctrl.launch_app("com.example.App")
        assert info["front_confirmed"] is False
        assert "previous app" in info["warning"]

    async def test_a_launch_no_read_could_judge_claims_nothing(self):
        """No name and no front process: the screen cannot answer, so the
        report neither confirms nor warns (#816)."""
        ctrl = self._ctrl(frontmost=False, alive=True, name=None)
        _, info = await ctrl.launch_app("com.example.App")
        assert info["front_confirmed"] is None
        assert "warning" not in info

    async def test_an_empty_read_is_not_another_app_in_front(self):
        ctrl = self._ctrl(frontmost=False, alive=True)
        ctrl.get_ui_elements = AsyncMock(return_value=([], "AAAA-1111"))
        _, info = await ctrl.launch_app("com.example.App")
        assert info["front_confirmed"] is None

    @staticmethod
    def _front(bundle_id: str | None, springboard: bool, label="Probe"):
        attrs = {"front_pid": "77",
                 "front_is_springboard": "true" if springboard else "false"}
        if bundle_id:
            attrs["front_bundle_id"] = bundle_id
        return ([UIElement(type="Application", label=label, identifier="",
                           frame={"x": 0, "y": 0, "width": 393, "height": 852},
                           extra_attrs=attrs)], "AAAA-1111")

    async def test_sim_bridge_s_bundle_id_beats_a_matching_label(self):
        """The label is a display name two apps can share; the bundle id
        sim-bridge reads is exact."""
        ctrl = self._ctrl(frontmost=True, alive=True)
        ctrl.get_ui_elements = AsyncMock(return_value=self._front("com.other.App", False))
        _, info = await ctrl.launch_app("com.example.App")
        assert info["front_confirmed"] is False

    async def test_sim_bridge_s_bundle_id_confirms_without_the_label(self):
        ctrl = self._ctrl(frontmost=False, alive=True)
        ctrl.get_ui_elements = AsyncMock(
            return_value=self._front("com.example.App", False, label=" "))
        _, info = await ctrl.launch_app("com.example.App")
        assert info["front_confirmed"] is True

    async def test_springboard_in_front_is_not_the_app(self):
        ctrl = self._ctrl(frontmost=True, alive=True)
        ctrl.get_ui_elements = AsyncMock(
            return_value=self._front("com.apple.springboard", True))
        _, info = await ctrl.launch_app("com.example.App")
        assert info["front_confirmed"] is False

    async def test_springboard_without_a_bundle_id_is_not_the_app(self):
        """sim-bridge names a bundle only when it can read one; SpringBoard
        still is not the app, whatever the label says."""
        ctrl = self._ctrl(frontmost=True, alive=True)
        ctrl.get_ui_elements = AsyncMock(return_value=self._front(None, True))
        _, info = await ctrl.launch_app("com.example.App")
        assert info["front_confirmed"] is False


class TestHomeInFront:
    """#808: after Home, sim-bridge's reads showed the app that left for
    ~0.9 s (measured, iOS 27.2 simulator), so a tap aimed from one landed on
    the home screen and reported success."""

    def _ctrl(self, reads, device_type=DeviceType.SIMULATOR):
        ctrl = DeviceController()
        ctrl._device_type_cache["AAAA-1111"] = device_type
        ctrl.get_ui_elements = AsyncMock(side_effect=reads)
        ctrl.HOME_FRONT_TIMEOUT_S = 0.05
        ctrl.HOME_FRONT_INTERVAL_S = 0.001
        return ctrl

    @staticmethod
    def _read(springboard: bool | None):
        attrs = None if springboard is None else {
            "front_pid": "9", "front_is_springboard": "true" if springboard else "false"}
        return ([UIElement(type="Application", label=" ", identifier="",
                           frame={"x": 0, "y": 0, "width": 402, "height": 874},
                           extra_attrs=attrs)], "AAAA-1111")

    async def test_springboard_reached_is_true(self):
        ctrl = self._ctrl([self._read(False), self._read(False), self._read(True)])
        assert await ctrl.home_in_front("AAAA-1111") is True
        for read in ctrl.get_ui_elements.await_args_list:
            assert read.kwargs["use_cache"] is False   # a cached read is the stale one

    async def test_an_app_until_the_deadline_is_false(self):
        ctrl = self._ctrl(lambda *a, **k: self._read(False))
        # Bounded apart from the deadline under test, so losing it fails
        # rather than hangs.
        assert await asyncio.wait_for(ctrl.home_in_front("AAAA-1111"), 5) is False

    async def test_a_backend_that_does_not_name_the_process_is_none(self):
        """idb's tree has no front_* attributes: no evidence either way."""
        ctrl = self._ctrl([self._read(None)])
        assert await ctrl.home_in_front("AAAA-1111") is None
        assert ctrl.get_ui_elements.await_count == 1

    async def test_a_backend_change_mid_poll_does_not_end_it_early(self):
        """CodeRabbit on #891: an app through sim-bridge, then a read through
        idb, ended the poll with False long before the deadline, and the
        warning said the app stayed for the whole wait."""
        ctrl = self._ctrl([self._read(False), self._read(None), self._read(True)])
        assert await ctrl.home_in_front("AAAA-1111") is True
        assert ctrl.get_ui_elements.await_count == 3

    async def test_a_backend_change_still_ends_at_the_deadline(self):
        reads = iter([self._read(False)])
        ctrl = self._ctrl(lambda *a, **k: next(reads, self._read(None)))
        assert await asyncio.wait_for(ctrl.home_in_front("AAAA-1111"), 5) is False
        assert ctrl.get_ui_elements.await_count > 2

    async def test_reads_that_fail_are_none_not_false(self):
        ctrl = self._ctrl(None)
        ctrl.get_ui_elements = AsyncMock(side_effect=RuntimeError("bridge gone"))
        assert await asyncio.wait_for(ctrl.home_in_front("AAAA-1111"), 5) is None

    async def test_a_read_with_no_root_is_retried(self):
        ctrl = self._ctrl([([], "AAAA-1111"), self._read(True)])
        assert await ctrl.home_in_front("AAAA-1111") is True

    async def test_a_physical_device_is_not_checked(self):
        ctrl = self._ctrl([], device_type=DeviceType.DEVICE)
        assert await ctrl.home_in_front("AAAA-1111") is None
        ctrl.get_ui_elements.assert_not_awaited()


class TestScreenshotNamesItsDevice:
    """`resolve_udid` is what tells the action log which device a call went
    to, and `screenshot` used to short-circuit past it when the caller named
    one -- so the *explicitly scoped* call was the one that recorded no device.

    Found by running it, not by reading it: `GET
    /api/v1/device/screenshot?udid=<sim>` against a live server logged
    `udid: ""`, so `GET /api/v1/trace?udid=<sim>` returned zero actions for a
    screenshot just taken of that exact simulator. Every unit test here passed.

    The first fix repeated the assignment inside the bypass, which left the
    bypass in place -- and it then cost physical devices their canonical
    identifier too (#270). `screenshot` now goes through `resolve_udid` with
    `set_active=False`, so these tests no longer mock `_resolve_udid`: mocking
    the thing that does the work would leave nothing under test.
    """

    async def _screenshot(self, **kwargs):
        from server.api.actions import ActionScope
        from server.logging_ext import reset_current_action, set_current_action

        ctrl = DeviceController()
        ctrl._active_udid = "AAAA-1111"
        ctrl.simctl.screenshot = AsyncMock(return_value=b"\x89PNGfake")
        # Deep enough to keep the real resolution running, shallow enough not
        # to enumerate the developer's actual hardware (#272).
        ctrl._ensure_device_type_cached = AsyncMock()
        ctrl.list_devices = AsyncMock(return_value=[])

        scope = ActionScope("take_screenshot", "device.read")
        token = set_current_action(scope)
        try:
            with patch("server.device.controller.process_screenshot") as proc:
                proc.return_value = (b"processed", "image/png")
                await ctrl.screenshot(**kwargs)
        finally:
            reset_current_action(token)
        return ctrl, scope

    async def test_an_explicit_udid_reaches_the_action_log(self):
        _, scope = await self._screenshot(udid="BBBB-2222")

        assert scope.udid == "BBBB-2222"

    async def test_the_fallback_path_still_names_it(self):
        """The branch that did work must keep working."""
        _, scope = await self._screenshot()

        assert scope.udid == "AAAA-1111"

    async def test_it_leaves_the_active_device_alone(self):
        """Why the bypass existed. Routing through `resolve_udid` must not
        make a read of one device silently retarget every later call."""
        ctrl, _ = await self._screenshot(udid="BBBB-2222")

        assert ctrl._active_udid == "AAAA-1111"

class TestAMissingToolIsNotAnError:
    """`list_devices` names "simctl unavailable" in its own handler, and until
    now did not catch it.

    The backends raise `DeviceError` for a tool that ran and refused. A tool
    that is not installed never runs: `create_subprocess_exec` raises
    `FileNotFoundError`, which is an `OSError` and not a `DeviceError`, so it
    went straight through. Every developer machine has Xcode, so nothing
    noticed until the suite ran on a host without it -- where 42 tests failed
    on an `xcrun` none of them were testing.

    `usbmux` is the shape the others should have had: `_find_binary()` returns
    None and the call degrades to `{}` rather than raising at all.
    """

    @staticmethod
    def _ctrl(absent: str) -> DeviceController:
        ctrl = DeviceController()
        for name in ("simctl", "devicectl", "usbmux", "adb"):
            mock = (
                AsyncMock(side_effect=FileNotFoundError(2, "No such file or directory", name))
                if name == absent
                else AsyncMock(return_value=[])
            )
            getattr(ctrl, name).list_devices = mock
        ctrl.usbmux.get_usb_devices = AsyncMock(return_value=[])
        return ctrl

    @pytest.mark.parametrize("absent", ["simctl", "devicectl", "usbmux", "adb"])
    async def test_an_absent_backend_is_skipped_not_raised(self, absent):
        assert await self._ctrl(absent).list_devices() == []

    async def test_the_present_backends_still_report(self):
        """Degrading is not the same as giving up: a missing simctl must not
        cost us the Android devices adb can still see."""
        ctrl = self._ctrl("simctl")
        android = _device(udid="emulator-5554", name="Pixel 8")
        ctrl.adb.list_devices = AsyncMock(return_value=[android])

        assert await ctrl.list_devices() == [android]

    async def test_resolve_udid_survives_a_missing_simctl(self):
        """The path that actually carried the exception out. An unknown UDID
        warms the type cache, and warming it lists devices -- so every call
        taking a UDID raised, whatever it was really doing."""
        ctrl = self._ctrl("simctl")
        assert await ctrl.resolve_udid("AAAA-1111") == "AAAA-1111"


class TestARequestedSkeletonIsNotCalledDegraded:
    """`strategy="skeleton"` never touches `/source`, so a note left by an
    earlier timeout is still sitting there -- and the summary told a caller
    who deliberately chose a skeleton that their read had timed out and to
    retry with a larger source_timeout.

    The agent guide recommends that strategy for exactly the dense screens
    that produce the timeouts, so it is the ordinary sequence.
    """

    async def test_a_deliberate_skeleton_carries_no_degraded_note(self):
        ctrl = DeviceController()
        ctrl._active_udid = "AAAA-1111"
        ctrl._is_physical = lambda _u: True
        ctrl.wda_client.build_screen_skeleton = AsyncMock(return_value=_FAKE_IDB_OUTPUT)
        # A stale note from an earlier read that did time out.
        ctrl.wda_client.source_timed_out = lambda _u: 20.0

        summary, _elements, _udid = await ctrl.get_screen_summary(strategy="skeleton")

        assert "degraded" not in summary, summary
        assert "source_timed_out" not in summary, summary


class TestASimulatorIsDrivenByTheBackendThatWasChosen:
    """#236: nothing held the simulator routing in place.

    `_ui_backend` picks sim-bridge for a simulator when `_sim_bridge_ok`,
    and idb otherwise. dev-d6 proved with a mutant that replacing the whole
    branch with `return self.idb` -- so sim-bridge is never used at all --
    left `tests/test_device_controller.py` green, because `_sim_bridge_ok`
    starts False and nothing in that file ever set it.

    Measured before writing these: on a machine with a booted simulator the
    production routing is *correct* -- `_ui_backend` returns IdbBackend
    before the probe and SimBridgeBackend after, and the probe runs at
    start-up and again every 300s (#179). So this is insurance against a
    regression, not a live defect. What makes the regression worth insuring
    against is that it would be invisible: the two backends differ in ways
    the tool descriptions state -- sim-bridge holds a swipe to the end,
    idb flings and steps about a quarter of the screen against
    seven-tenths -- so a silent fall-back shows up as scrolling that
    overshoots, not as anything red.
    """

    @staticmethod
    def _sim(ctrl, udid="SIM-1"):
        ctrl._device_type_cache[udid] = DeviceType.SIMULATOR
        return udid

    def test_a_simulator_uses_sim_bridge_when_it_is_available(self):
        ctrl = DeviceController()
        udid = self._sim(ctrl)
        ctrl._sim_bridge_ok = True
        assert ctrl._ui_backend(udid) is ctrl.sim_bridge

    def test_a_simulator_falls_back_to_idb_when_it_is_not(self):
        ctrl = DeviceController()
        udid = self._sim(ctrl)
        ctrl._sim_bridge_ok = False
        assert ctrl._ui_backend(udid) is ctrl.idb

    def test_the_name_follows_the_choice(self):
        """`_backend_name` reads `_ui_backend`'s answer rather than
        re-deciding, which is what #186 fixed. Pinned so it stays that way."""
        ctrl = DeviceController()
        udid = self._sim(ctrl)
        ctrl._sim_bridge_ok = True
        assert ctrl._backend_name(udid) == "sim-bridge"
        ctrl._sim_bridge_ok = False
        assert ctrl._backend_name(udid) == "idb"

    def test_a_physical_device_is_unaffected_by_the_probe(self):
        ctrl = DeviceController()
        udid = "00008030-PHONE"
        ctrl._device_type_cache[udid] = DeviceType.DEVICE
        for ok in (True, False):
            ctrl._sim_bridge_ok = ok
            assert ctrl._ui_backend(udid) is ctrl.wda_client


class TestAResponseSaysWhichBackendServedIt:
    """The half of #236 with a user.

    An agent seeing a sweep behave oddly could not tell "sim-bridge, and my
    expectation was wrong" from "silently fell back to idb". `_backend_name`
    existed but was only ever attached to *errors* (#186), so the answer was
    available exactly when the call had already failed.
    """

    async def test_the_summary_names_the_backend(self):
        ctrl = DeviceController()
        ctrl._active_udid = "SIM-1"
        ctrl._device_type_cache["SIM-1"] = DeviceType.SIMULATOR
        ctrl._sim_bridge_ok = True
        ctrl.sim_bridge.describe_all = AsyncMock(return_value=_FAKE_IDB_OUTPUT)

        summary, _elements, _udid = await ctrl.get_screen_summary()
        assert summary["backend"] == "sim-bridge", summary

    def test_it_reports_the_backend_that_read_not_the_one_selected_now(self):
        """A periodic re-probe can flip the choice between the read and the
        response. Only the read knows which one did the work -- the same
        argument `_last_read_backend` was added for."""
        ctrl = DeviceController()
        ctrl._device_type_cache["SIM-1"] = DeviceType.SIMULATOR
        ctrl._last_read_backend["SIM-1"] = "sim-bridge"
        ctrl._sim_bridge_ok = False          # the probe has since flipped

        assert ctrl.backend_that_served("SIM-1") == "sim-bridge"

    def test_with_no_read_yet_it_reports_what_would_be_selected(self):
        ctrl = DeviceController()
        ctrl._device_type_cache["SIM-1"] = DeviceType.SIMULATOR
        ctrl._sim_bridge_ok = False
        assert ctrl.backend_that_served("SIM-1") == "idb"


class TestScrollReportsTheBackendThatSwept:
    """Review of #236 found this reporting the wrong half.

    The route computed it from `result.get("udid") or body.udid`. No return
    path of `scroll_to_element` set `udid`, and MCP callers routinely omit
    it — so the argument was `None`, `backend_that_served` short-circuited
    past `_last_read_backend`, and it answered with whatever would be
    selected *now* for the active device. A 300s re-probe flip between the
    sweep and the response is exactly when an agent is investigating, and
    exactly when that reported the wrong backend, while `get_ui_tree`
    reported the right one for the same device.
    """

    async def test_it_reports_what_swept_not_what_is_selected_now(self):
        ctrl = DeviceController()
        # Driven through the Android delegate rather than the iOS sweep:
        # both build the result the same way, and the precedence being
        # pinned here -- what read, over what would be selected -- does not
        # depend on the platform. Mocking the whole sweep would test the
        # mocks.
        ctrl._device_type_cache["SIM-1"] = DeviceType.ANDROID_EMULATOR
        ctrl.resolve_udid = AsyncMock(return_value="SIM-1")
        ctrl._invalidate_ui_cache = MagicMock()
        ctrl._last_read_backend["SIM-1"] = "sim-bridge"
        ctrl._sim_bridge_ok = False        # the probe has since flipped

        backend = MagicMock()
        backend.scroll_into_view = AsyncMock(return_value={"label": "Log"})
        ctrl._ui_backend = MagicMock(return_value=backend)

        result = await ctrl.scroll_to_element(identifier="log", max_swipes=3)

        assert result["backend"] == "sim-bridge", result
        assert result["udid"] == "SIM-1", (
            "the resolved udid must travel with the result; the route used to "
            "have no way to ask which device was swept"
        )


class TestANestedReadRecordsItsOwnBackend:
    """`get_ui_elements_children_of` was the one read path that selected a
    backend without recording it.

    So `get_ui_tree?children_of=...` reported whichever backend an *earlier*
    read had used — the stale answer this change exists to remove, surviving
    on the route nobody looked at. Raised by review after an agent review
    had already flagged it and I deferred it as out of scope; two reviewers
    finding the same thing is the argument for closing it.
    """

    async def test_it_records_the_backend_that_did_this_read(self):
        ctrl = DeviceController()
        ctrl._device_type_cache["SIM-1"] = DeviceType.SIMULATOR
        ctrl.resolve_udid = AsyncMock(return_value="SIM-1")
        ctrl._sim_bridge_ok = True
        ctrl.sim_bridge.describe_all_nested = AsyncMock(return_value={})
        # A stale record from an earlier read on the other backend.
        ctrl._last_read_backend["SIM-1"] = "idb"

        await ctrl.get_ui_elements_children_of(children_of="Root")

        assert ctrl._last_read_backend["SIM-1"] == "sim-bridge", (
            "a nested read left an earlier read's backend in place"
        )
        assert ctrl.backend_that_served("SIM-1") == "sim-bridge"

    async def test_it_reads_through_the_backend_it_recorded(self):
        """Recorded and used must be the same object, or the record is a
        guess. They were two separate `_ui_backend` calls before."""
        ctrl = DeviceController()
        ctrl._device_type_cache["SIM-1"] = DeviceType.SIMULATOR
        ctrl.resolve_udid = AsyncMock(return_value="SIM-1")
        ctrl._sim_bridge_ok = True
        ctrl.sim_bridge.describe_all_nested = AsyncMock(return_value={})
        ctrl.idb.describe_all_nested = AsyncMock(return_value={})

        await ctrl.get_ui_elements_children_of(children_of="Root")

        ctrl.sim_bridge.describe_all_nested.assert_awaited_once()
        ctrl.idb.describe_all_nested.assert_not_awaited()
