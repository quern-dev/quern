"""Device pool management for multi-device support."""

from __future__ import annotations

import asyncio
import fcntl
import json
import logging
import time
from contextlib import contextmanager
from datetime import UTC, datetime

from server.config import CONFIG_DIR, get_default_device_family
from server.device import platform
from server.device.controller import DeviceController
from server.models import DeviceError, DevicePoolEntry, DevicePoolState, DeviceState, DeviceType

logger = logging.getLogger(__name__)

POOL_FILE = CONFIG_DIR / "device-pool.json"
REFRESH_CACHE_TTL_SECONDS = 2  # Avoid redundant simctl calls


class NotEnoughDevices(DeviceError):
    """`ensure_devices` found fewer usable devices than asked for. A caller's
    request, not a server fault: ``matched`` is how many match at all, so the
    route can tell "none exist" from "some exist, too few or not usable". It
    was answered as a 500, reading to the caller like a crash."""

    def __init__(self, message: str, *, matched: int) -> None:
        super().__init__(message, tool="pool")
        self.matched = matched


class DevicePool:
    """Manages the pool of available devices.

    Includes smart device resolution: criteria matching, auto-boot,
    and bulk provisioning. Integrates with DeviceController.resolve_udid()
    as the preferred resolution path.
    """

    def __init__(self, controller: DeviceController):
        self.controller = controller
        self._pool_file = POOL_FILE
        self._pool_file.parent.mkdir(parents=True, exist_ok=True)
        self._last_refresh_at: datetime | None = None
        #: The controller's listing failures as of the refresh this state
        #: came from, so an answer drawn from the cached state reads the
        #: failures of the same listing, not of whichever ran since (review).
        self.listing_failures: dict[str, str] = {}

    # ----------------------------------------------------------------
    # Public API
    # ----------------------------------------------------------------

    async def list_devices(
        self,
        state_filter: str | None = None,  # "booted", "shutdown", None=all
        device_type: DeviceType | None = None,  # "simulator", "device", None=all
    ) -> list[DevicePoolEntry]:
        """List all devices in the pool with optional filters."""
        await self.refresh()

        state = self._read_state()
        devices = list(state.devices.values())

        # Apply filters
        if state_filter:
            devices = [d for d in devices if d.state.value == state_filter]

        if device_type:
            devices = [d for d in devices if d.device_type == device_type]

        return devices

    async def get_device_state(self, udid: str) -> DevicePoolEntry | None:
        """Get the current state of a specific device."""
        state = self._read_state()
        return state.devices.get(udid)

    async def refresh(self, *, force: bool = False) -> None:
        """Refresh pool state from all backends (iOS + Android).

        Discovers new devices and updates boot states. Cached for 2 seconds
        to avoid redundant calls during rapid operations.
        Use force=True to bypass the cache (e.g. after booting a device).
        """
        # Check cache
        now = datetime.now(UTC)
        cache_age = (
            (now - self._last_refresh_at).total_seconds()
            if self._last_refresh_at else float("inf")
        )
        if not force and self._last_refresh_at and cache_age < REFRESH_CACHE_TTL_SECONDS:
            return

        # Get current devices from simctl (~200-500ms, expensive)
        simctl_devices = await self.controller.list_devices()
        self.listing_failures = dict(getattr(self.controller, "listing_failures", None) or {})

        with self._lock_pool_file():
            state = self._read_state()
            now = datetime.now(UTC)

            # Update or add devices
            for device_info in simctl_devices:
                if device_info.udid in state.devices:
                    # Update existing entry
                    entry = state.devices[device_info.udid]
                    entry.name = device_info.name
                    entry.state = device_info.state
                    entry.os_version = device_info.os_version
                    entry.runtime = device_info.runtime
                    entry.is_available = device_info.is_available
                    entry.device_family = device_info.device_family
                    entry.model = device_info.model
                    entry.avd_name = device_info.avd_name
                    entry.ca_install = device_info.ca_install
                else:
                    # New device discovered
                    entry = DevicePoolEntry(
                        udid=device_info.udid,
                        name=device_info.name,
                        state=device_info.state,
                        device_type=device_info.device_type,
                        os_version=device_info.os_version,
                        runtime=device_info.runtime,
                        device_family=device_info.device_family,
                        model=device_info.model,
                        avd_name=device_info.avd_name,
                        ca_install=device_info.ca_install,
                        last_used=now,
                        is_available=device_info.is_available,
                    )
                    state.devices[device_info.udid] = entry

            # Remove devices that no longer exist in simctl
            live_udids = {d.udid for d in simctl_devices}
            stale_udids = [uid for uid in state.devices if uid not in live_udids]
            for uid in stale_udids:
                removed = state.devices.pop(uid)
                logger.info(
                    "Pruned deleted device from pool: %s (%s, %s)",
                    uid[:8], removed.name, removed.os_version,
                )

            state.updated_at = now
            self._write_state(state)
            self._last_refresh_at = now

    # ----------------------------------------------------------------
    # Resolution protocol
    # ----------------------------------------------------------------

    @staticmethod
    def _os_version_matches(device_os: str, requested: str,
                            device_type: DeviceType | None = None) -> bool:
        """Check if device OS version matches the requested version prefix.

        Accepts both bare versions ("18.2") and prefixed ("iOS 18.2",
        "android16"). A prefix names the platform: "Android 14" is not iOS
        14, so it needs the device's type to match (#582).

        Examples:
            _os_version_matches("iOS 18.2", "18") → True
            _os_version_matches("iOS 18.2", "18.2") → True
            _os_version_matches("iOS 18.2", "iOS 18.2") → True
            _os_version_matches("iOS 18.2", "18.6") → False
            _os_version_matches("iOS 17.5", "18") → False
        """
        return platform.os_matches(device_os, device_type, requested)

    def _match_criteria(
        self,
        device: DevicePoolEntry,
        os_version: str | None = None,
        device_type: DeviceType | None = None,
        device_family: str | None = None,
        on_platform: str | None = None,
    ) -> bool:
        """Check if a device matches the given criteria (excluding name).

        Name filtering is handled separately by _filter_by_name() because
        exact-match preference requires the full candidate list.

        All criteria are AND'd. No criteria = match all available devices.
        Rejects is_available=False devices (corrupted/unavailable simulators).
        """
        if not device.is_available:
            return False
        if os_version and not self._os_version_matches(
                device.os_version, os_version, device.device_type):
            return False
        if on_platform and platform.platform_of(device.device_type) != on_platform:
            return False
        if device_type and device.device_type != device_type:
            return False
        if device_family and self._effective_device_family(device).lower() != device_family.lower():
            return False
        return True

    @staticmethod
    def _fold(text: str) -> str:
        return text.replace("_", " ").lower()

    @classmethod
    def _has_exact_name(cls, devices: list, name: str) -> bool:
        wanted = cls._fold(name)
        return any(wanted in (cls._fold(d.name), cls._fold(d.model or "")) for d in devices)

    @classmethod
    def _name_finder(cls, criteria, name: str | None, scope: list[str]):
        """``find`` for `platform.choose`: ``criteria(platform)`` is the
        candidates on a platform under every criterion but the name, and the
        name is applied after -- exact matches preferred over substrings
        across every platform in ``scope``, so an exact "CI" on one platform
        is not called ambiguous with a substring "CI 3" on the other (review).
        """
        exact = (cls._has_exact_name([d for p in scope for d in criteria(p)], name)
                 if name else None)
        return lambda on: cls._filter_by_name(criteria(on), name, exact=exact)

    @staticmethod
    def _filter_by_name(
        devices: list[DevicePoolEntry],
        name: str | None,
        exact: bool | None = None,
    ) -> list[DevicePoolEntry]:
        """Filter devices by name or model, preferring exact matches over
        substring.

        If any device's name or model matches exactly (case-insensitive),
        return only exact matches. Otherwise fall back to substring matching.
        The model counts as well as the name: a simulator renamed "CI 3" is
        still an "iPhone 15 Pro", and asking for one should find it.
        Underscores read as spaces, so "Pixel 7" finds the AVD
        "Pixel_7_API_34" (#582). ``exact`` decides exact-or-substring from
        outside, when the preference spans more than these devices.
        """
        if not name:
            return devices
        fold = DevicePool._fold
        name_lower = fold(name)

        def fields(d: DevicePoolEntry) -> tuple[str, str]:
            return fold(d.name), fold(d.model or "")

        exact_matches = [d for d in devices if name_lower in fields(d)]
        if exact or (exact is None and exact_matches):
            return exact_matches
        return [d for d in devices if any(name_lower in f for f in fields(d) if f)]

    @staticmethod
    def _effective_device_family(device: DevicePoolEntry) -> str:
        """Get the effective device family, inferring from name if not set.

        Handles backwards compat with pool entries that have device_family=''.
        """
        if device.device_family:
            return device.device_family
        name_lower = device.name.lower()
        if "ipad" in name_lower:
            return "iPad"
        if "iphone" in name_lower:
            return "iPhone"
        if "apple watch" in name_lower:
            return "Apple Watch"
        if "apple tv" in name_lower:
            return "Apple TV"
        return ""

    @staticmethod
    def _infer_device_family(
        name: str | None,
        device_family: str | None,
        device_type: DeviceType | None = None,
        on_platform: str | None = None,
    ) -> str | None:
        """Determine effective device_family filter for resolution.

        Priority:
        1. Explicit device_family from caller → use it
        2. Android device_type → None (Android has no family subdivision)
        3. Name contains family hint (e.g. "iPad") → infer that family
        4. Fall back to config default (usually "iPhone")
        """
        if device_family is not None:
            return device_family
        if device_type in (DeviceType.ANDROID_EMULATOR, DeviceType.ANDROID_DEVICE):
            return None
        if on_platform == platform.ANDROID:
            return None
        if name:
            name_lower = name.lower()
            if "ipad" in name_lower:
                return "iPad"
            if "apple watch" in name_lower:
                return "Apple Watch"
            if "apple tv" in name_lower:
                return "Apple TV"
            if "iphone" in name_lower:
                return "iPhone"
        return get_default_device_family()

    def _find_candidates(
        self,
        devices: list[DevicePoolEntry],
        name: str | None = None,
        os_version: str | None = None,
        device_type: DeviceType | None = None,
        device_family: str | None = None,
        on_platform: str | None = None,
    ) -> list[DevicePoolEntry]:
        """Find candidates matching all criteria including name and device_family.

        Never a device another session holds (#254): the pool's pick is how a
        caller gets a device it did not name, and handing it one reserved by
        someone else is the cross-agent mix-up reservations exist to stop."""
        from server import device_access
        from server.session import current_session

        held = (device_access._REGISTRY.held_udids(except_session=current_session())
                if device_access._REGISTRY is not None else set())
        matched = [
            d for d in devices
            if d.udid not in held and self._match_criteria(
                d, os_version=os_version,
                device_type=device_type,
                device_family=device_family,
                on_platform=on_platform,
            )
        ]
        return self._filter_by_name(matched, name)

    def _choose_platform(
        self,
        all_devices: list[DevicePoolEntry],
        *,
        name: str | None,
        os_version: str | None,
        device_type: DeviceType | None,
        device_family: str | None,
        requested_platform: str | None,
        platform_source: str | None,
        default_device_type: DeviceType | None = None,
        wanted: int = 1,
    ) -> tuple[platform.PlatformChoice, DeviceType | None, str | None]:
        """The candidates for resolve and ensure, under the platform rule
        (`server/device/platform.py`). Returns the choice and the device type
        and family it was found with, for the error when it is empty.

        `default_device_type` is the API's documented default, a simulator.
        It means "a virtual device": on an Android pick, an emulator, so a
        caller that said nothing is never handed a physical phone (review)."""
        hard = platform.requested_platform(
            platform=requested_platform, source=platform_source,
            device_type=device_type, os_version=os_version)
        soft = requested_platform if requested_platform and not hard else None
        used: dict[str | None, tuple[DeviceType | None, str | None]] = {}
        found: dict[str | None, list[DevicePoolEntry]] = {}

        def criteria(on: str | None) -> list[DevicePoolEntry]:
            if on not in found:
                dtype = device_type
                if dtype is None and default_device_type is not None:
                    dtype = platform.VIRTUAL[on] if on else default_device_type
                family = self._infer_device_family(name, device_family, dtype, on)
                used[on] = (dtype, family)
                found[on] = self._find_candidates(
                    all_devices, os_version=os_version, device_type=dtype,
                    device_family=family, on_platform=on)
            return found[on]

        choice = platform.choose(
            self._name_finder(criteria, name, [hard] if hard else list(platform.PLATFORMS)),
            requested=hard, default=soft, default_source=platform_source,
            has_criteria=any([name, os_version, device_family]), wanted=wanted)
        dtype, family = used.get(choice.platform, (device_type, device_family))
        return choice, dtype, family

    def _rank_candidate(self, device: DevicePoolEntry) -> tuple:
        """Return sort key for candidate ranking (lower = better).

        Priority:
        1. Booted before shutdown (avoid boot cost)
        2. Simulator or emulator before a physical device
        3. Most recently picked by the pool (warm state, caches)
        4. Name alphabetical (deterministic tie-breaking)

        2 matters when nothing in the request names a type. A caller with no
        session and no criteria (`resolve_udid`'s pool step) ranked a USB
        iPhone and two booted simulators on discovery time alone, so a phone
        plugged in after the simulators were first seen won, and an agent's
        first unqualified `open_url` opened Safari on real hardware (#463).
        A physical device is the costlier, less reversible target, so it is
        picked only when no virtual one ranks with it. A booted phone still
        beats a shut-down simulator: booting one nobody asked for is a cost of
        its own, and a phone-only setup keeps working unchanged.
        """
        return (
            0 if device.state == DeviceState.BOOTED else 1,
            0 if device.device_type in platform.VIRTUAL.values() else 1,
            -device.last_used.timestamp(),
            device.name,
        )

    def _mark_used(self, udids: list[str]) -> None:
        """Stamp `last_used` on the devices just picked.

        It was set once, when `refresh` first saw a device, and never again, so
        the ranking's "most recently used" was really "most recently
        discovered" (#463). Best effort: a pool file that cannot be written
        costs the next pick its tie-break, never this one its answer."""
        if not udids:
            return
        try:
            with self._lock_pool_file():
                state = self._read_state()
                now = datetime.now(UTC)
                for udid in udids:
                    entry = state.devices.get(udid)
                    if entry is not None:
                        entry.last_used = now
                self._write_state(state)
        except OSError as e:
            logger.warning("Could not record device use in the pool file: %s", e)

    async def _boot_and_wait(
        self,
        udid: str,
        timeout: float = 30.0,
        poll_interval: float = 0.5,
    ) -> str:
        """Boot a device and wait for it to reach 'booted' state. Returns the
        udid it is booted as: a simulator keeps its own, but a shut-down AVD,
        listed as ``avd:<name>``, comes up as its adb serial (``emulator-5554``)
        and is never listed under ``avd:`` again -- waiting for that id never
        succeeded, so every reservation of one failed (#582).

        Raises DeviceError if boot fails or times out.
        """
        target = udid
        is_android = self.controller._is_android(udid)
        if is_android:
            # Android emulators need the AVD name to boot; look it up from pool state
            pool_state = self._read_state()
            entry = pool_state.devices.get(udid)
            avds = await self.controller.adb.list_avds()
            if entry and entry.name and entry.name in avds:
                serial = await self.controller.adb.boot_emulator(entry.name)
                target = serial or udid
            elif entry and entry.name:
                # The name is not an AVD. Since #299 an emulator attached over
                # TCP classifies as `ANDROID_EMULATOR` and so reaches this
                # branch, but its name is whatever `ro.product.model` says --
                # `sdk_gphone64_arm64` -- because the AVD name is fetched over
                # the console and a TCP serial has none. Booting that produced
                # "AVD 'sdk_gphone64_arm64' not found", which blames the name
                # rather than naming the situation.
                raise DeviceError(
                    f"Cannot boot {udid}: it is known by '{entry.name}', which is "
                    "not an AVD quern can launch. An emulator attached over the "
                    "network has no console for quern to read its AVD name from, "
                    "and quern cannot start a process it does not host. Boot it "
                    "where it runs, or add it by its local emulator serial.",
                    tool="adb",
                )
            else:
                raise DeviceError(
                    f"Cannot boot Android device {udid[:8]} — no AVD name in pool state",
                    tool="adb",
                )
        else:
            await self.controller.simctl.boot(udid)

        start = time.time()
        while time.time() - start < timeout:
            await asyncio.sleep(poll_interval)
            if is_android:
                devices = await self.controller.adb.list_devices()
            else:
                devices = await self.controller.simctl.list_devices()
            for d in devices:
                if d.udid == target and d.state == DeviceState.BOOTED:
                    await self.refresh(force=True)
                    logger.info("Device %s booted in %.1fs", target[:12], time.time() - start)
                    return target

        tool = "adb" if is_android else "simctl"
        raise DeviceError(
            f"Device {udid} did not boot within {timeout}s",
            tool=tool,
        )

    def _build_resolution_error(
        self,
        all_devices: list[DevicePoolEntry],
        name: str | None = None,
        os_version: str | None = None,
        device_type: DeviceType | None = None,
        device_family: str | None = None,
        on_platform: str | None = None,
    ) -> DeviceError:
        """Build a diagnostic error explaining why resolution failed --
        about the platform the pick was made on, never naming the other
        platform's devices as matches (review)."""
        all_devices = platform.on_platform(all_devices, on_platform)
        name_matched = self._filter_by_name(
            [d for d in all_devices if d.is_available], name,
        )
        os_matched = [
            d for d in all_devices
            if d.is_available and (
                not os_version
                or self._os_version_matches(d.os_version, os_version, d.device_type)
            )
        ]
        both_matched = self._find_candidates(
            all_devices, name=name, os_version=os_version,
            device_type=device_type, device_family=device_family,
        )

        criteria_parts = []
        if name:
            criteria_parts.append(f"name='{name}'")
        if os_version:
            criteria_parts.append(f"os_version='{os_version}'")
        if device_family:
            criteria_parts.append(f"device_family='{device_family}'")
        criteria_str = ", ".join(criteria_parts) if criteria_parts else "no criteria"

        if not both_matched:
            parts = [f"No device matching {criteria_str}."]

            if name and os_version:
                name_only = [d for d in name_matched if d not in os_matched]
                os_only = [d for d in os_matched if d not in name_matched]
                if name_only:
                    versions = set(d.os_version for d in name_only)
                    parts.append(
                        f"{len(name_only)} matched name but were "
                        f"{', '.join(sorted(versions))}"
                    )
                if os_only:
                    names = set(d.name for d in os_only)
                    parts.append(
                        f"{len(os_only)} matched OS but were "
                        f"{', '.join(sorted(names))}"
                    )
                if not name_only and not os_only:
                    parts.append("No devices matched either criterion.")
            elif name and not name_matched:
                available_names = sorted(set(d.name for d in all_devices if d.is_available))
                parts.append(f"Available device names: {', '.join(available_names)}")
            elif os_version and not os_matched:
                available_versions = sorted(
                    set(d.os_version for d in all_devices if d.is_available)
                )
                parts.append(f"Available OS versions: {', '.join(available_versions)}")

            parts.append(f"Pool has {len(all_devices)} total devices.")
            return DeviceError(" ".join(parts), tool="pool")

        # Devices matched criteria but none are usable
        shutdown = [d for d in both_matched if d.state == DeviceState.SHUTDOWN]

        if shutdown:
            shutdown_info = ", ".join(f"{d.name} ({d.udid[:8]})" for d in shutdown)
            return DeviceError(
                f"Found {len(shutdown)} matching devices but all are shutdown: {shutdown_info}. "
                f"Set auto_boot=true to boot one, or boot manually with boot_device.",
                tool="pool",
            )

        return DeviceError(f"No usable device matching {criteria_str}.", tool="pool")

    async def resolve_device(
        self,
        udid: str | None = None,
        name: str | None = None,
        os_version: str | None = None,
        device_type: DeviceType | None = None,
        device_family: str | None = None,
        auto_boot: bool = True,
        requested_platform: str | None = None,
        platform_source: str | None = None,
        report: dict | None = None,
        default_device_type: DeviceType | None = None,
    ) -> str:
        """Resolve a device matching criteria, optionally booting it.

        Returns the UDID of the resolved device and sets it as the active device.

        Resolution priority:
        1. No criteria + active device already set → return active
        2. Explicit UDID → use directly
        3. Booted match → use best ranked
        4. Shutdown + auto_boot → boot best match
        5. No matches → diagnostic error
        """
        # Short-circuit: no criteria and active device already set, as long
        # as it is of the type asked for -- the default type when nothing
        # says otherwise -- and on a platform the request named.
        # The project's platform counts here too: with no criteria a pick
        # never crosses platforms, so an active device on the other platform
        # -- set by anyone, the active device being server-wide -- is not
        # returned to it (review).
        has_criteria = any([udid, name, os_version, device_family])
        on = None if udid else (platform.requested_platform(
            platform=requested_platform, source=platform_source,
            device_type=device_type, os_version=os_version) or requested_platform)
        device_type_for_active = device_type
        if device_type is None and default_device_type is not None:
            device_type_for_active = platform.VIRTUAL[on] if on else default_device_type
        if not has_criteria and self.controller._active_udid:
            if device_type_for_active is not None or on:
                # Check the pool's own state for device type — it's always
                # populated after refresh(), unlike the controller's cache
                # which depends on list_devices() having been called.
                await self.refresh()
                pool_state = self._read_state()
                entry = pool_state.devices.get(self.controller._active_udid)
                if entry and (
                        (device_type_for_active and entry.device_type != device_type_for_active)
                        or (on and platform.platform_of(entry.device_type) != on)):
                    pass  # Type mismatch — fall through to re-resolve
                else:
                    return self.controller._active_udid
            else:
                return self.controller._active_udid

        await self.refresh()

        # Priority 1: explicit UDID
        if udid:
            state = self._read_state()
            if udid not in state.devices:
                raise DeviceError(f"Device {udid} not found in pool", tool="pool")
            self.controller._active_udid = udid
            return udid

        state = self._read_state()
        all_devices = list(state.devices.values())
        choice, device_type, effective_family = self._choose_platform(
            all_devices, name=name, os_version=os_version, device_type=device_type,
            device_family=device_family, requested_platform=requested_platform,
            platform_source=platform_source, default_device_type=default_device_type)
        if report is not None:
            report.update(choice.report())
        candidates = choice.devices

        if not candidates:
            raise self._build_resolution_error(
                all_devices, name=name, os_version=os_version,
                device_type=device_type, device_family=effective_family,
                on_platform=choice.platform,
            )

        candidates.sort(key=self._rank_candidate)

        # Priority 2: booted match
        booted = [d for d in candidates if d.state == DeviceState.BOOTED]
        if booted:
            chosen = booted[0]
            self.controller._active_udid = chosen.udid
            self._mark_used([chosen.udid])
            return chosen.udid

        # Priority 3: shutdown + auto_boot
        shutdown = [d for d in candidates if d.state == DeviceState.SHUTDOWN]
        if shutdown and auto_boot:
            chosen = shutdown[0]
            booted_as = await self._boot_and_wait(chosen.udid)
            self.controller._active_udid = booted_as
            # The id it booted as: an AVD's pool key (`avd:<name>`) is
            # replaced by its live serial when the boot refreshes the pool.
            self._mark_used([booted_as])
            return booted_as

        # Priority 4: nothing viable
        raise self._build_resolution_error(
            all_devices, name=name, os_version=os_version,
            device_type=device_type, device_family=effective_family,
            on_platform=choice.platform,
        )

    async def ensure_devices(
        self,
        count: int,
        name: str | None = None,
        os_version: str | None = None,
        device_type: DeviceType | None = None,
        device_family: str | None = None,
        auto_boot: bool = True,
        requested_platform: str | None = None,
        platform_source: str | None = None,
        report: dict | None = None,
        default_device_type: DeviceType | None = None,
    ) -> list[str]:
        """Ensure N devices matching criteria are booted and available.

        Returns list of UDIDs for the ready devices.
        Sets the first device as the active device.
        """
        await self.refresh()

        state = self._read_state()
        all_devices = list(state.devices.values())
        choice, device_type, effective_family = self._choose_platform(
            all_devices, name=name, os_version=os_version, device_type=device_type,
            device_family=device_family, requested_platform=requested_platform,
            platform_source=platform_source, default_device_type=default_device_type,
            wanted=count)
        if report is not None:
            report.update(choice.report())
        matching = choice.devices

        booted_available = sorted(
            [d for d in matching if d.state == DeviceState.BOOTED],
            key=self._rank_candidate,
        )
        shutdown_available = sorted(
            [d for d in matching if d.state == DeviceState.SHUTDOWN],
            key=self._rank_candidate,
        )
        booting = len(matching) - len(booted_available) - len(shutdown_available)

        total_available = len(booted_available) + (len(shutdown_available) if auto_boot else 0)
        if total_available < count:
            criteria_parts = []
            if name:
                criteria_parts.append(f"name='{name}'")
            if os_version:
                criteria_parts.append(f"os_version='{os_version}'")
            if effective_family:
                criteria_parts.append(f"device_family='{effective_family}'")
            criteria_str = ", ".join(criteria_parts) if criteria_parts else "any"
            raise NotEnoughDevices(
                f"Need {count} devices matching {criteria_str} "
                f"but only {total_available} available "
                f"({len(booted_available)} booted, {len(shutdown_available)} shutdown"
                + (f", {booting} booting or otherwise busy" if booting else "") + ")."
                + (" auto_boot is off, so the shut-down ones were not counted."
                   if shutdown_available and not auto_boot else ""),
                matched=len(matching),
            )

        # Select devices: booted first (ranked), then shutdown to boot (ranked)
        selected_udids: list[str] = []

        # Take booted first
        for d in booted_available:
            if len(selected_udids) >= count:
                break
            selected_udids.append(d.udid)

        # Boot more if needed
        for d in shutdown_available:
            if len(selected_udids) >= count:
                break
            selected_udids.append(await self._boot_and_wait(d.udid))

        # Set first device as active
        if selected_udids:
            self.controller._active_udid = selected_udids[0]
        # The ids they booted as, which for an AVD is its live serial.
        self._mark_used(selected_udids)

        return selected_udids

    # ----------------------------------------------------------------
    # Internal helpers
    # ----------------------------------------------------------------

    def _read_state(self) -> DevicePoolState:
        """Read pool state from disk."""
        if not self._pool_file.exists():
            return DevicePoolState(updated_at=datetime.now(UTC), devices={})

        try:
            data = json.loads(self._pool_file.read_text())
            return DevicePoolState.model_validate(data)
        except Exception as e:
            logger.error("Failed to parse pool state file: %s", e)
            return DevicePoolState(updated_at=datetime.now(UTC), devices={})

    def _write_state(self, state: DevicePoolState) -> None:
        """Write pool state to disk."""
        self._pool_file.write_text(state.model_dump_json(indent=2, exclude_none=True))

    @contextmanager
    def _lock_pool_file(self):
        """Context manager for exclusive file locking."""
        lock_file = self._pool_file.parent / "device-pool.lock"
        lock_file.touch(exist_ok=True)

        with open(lock_file) as f:
            try:
                fcntl.flock(f.fileno(), fcntl.LOCK_EX)
                yield
            finally:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)
