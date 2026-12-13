"""DeviceControllerUI — mixin for UI inspection and interaction.

The methods live in the mixins under `server/device/ui/`, one module per
concern: backend routing, the tree read, lookups and waits, scrolling, taps,
device state, occlusion, the Web Inspector, and text input. This class only
composes them, and its docstring is the contract they share.
"""

from __future__ import annotations

from server.device.ui.backend import BackendMixin
from server.device.ui.device_state import DeviceStateMixin
from server.device.ui.occlusion import OcclusionMixin
from server.device.ui.scroll import ScrollMixin
from server.device.ui.tap import TapMixin
from server.device.ui.text_input import TextInputMixin
from server.device.ui.tree import TreeMixin
from server.device.ui.wait import WaitMixin
from server.device.ui.web_inspector import WebInspectorMixin


class DeviceControllerUI(
    BackendMixin, TreeMixin, WaitMixin, ScrollMixin, TapMixin,
    DeviceStateMixin, OcclusionMixin, WebInspectorMixin, TextInputMixin,
):
    """Mixin providing UI inspection and interaction methods.

    Expects the consuming class to provide:
    - self.idb: IdbBackend
    - self.wda_client: WdaBackend
    - self.coredevice_ax: CoreDeviceAxReader
    - self.coredevice_input: CoreDeviceInput
    - self.simctl: SimctlBackend
    - self._ui_cache: dict[str, tuple[list[UIElement], float]]
    - self._ui_cache_backend: dict[str, str]
    - self._ui_cache_fill: dict[str, dict]
    - self._ui_cache_web: dict[str, dict]
    - self._cache_ttl: float
    - self._cache_hits: int
    - self._cache_misses: int
    - self._device_type_cache: dict[str, DeviceType]
    - self._input_checked: dict[str, bool]
    - self._input_probe_cooldown: dict[str, float]
    - self._last_ui_change: dict[str, float]
    - self._screen_bounds: dict[str, tuple[float, float, float, float]]
    - self._single_panel: set[str]
    - self._lit_seen: dict[str, tuple[int, int]]
    - self.hinge: HingeControl
    - self.resolve_udid(udid) -> str
    - self._invalidate_ui_cache(udid) -> None
    - self._is_physical(udid) -> bool
    - self._is_android(udid) -> bool
    - self._ensure_android_screen_on(udid) -> None
    """
