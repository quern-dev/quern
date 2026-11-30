"""A booted simulator's appearance and language (#811)."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from server.device.ios import sim_appearance
from server.models import (
    DeviceError,
    DeviceOperationUnsupportedError,
    DeviceType,
    InvalidDeviceRequestError,
)

SIM = "69D4D7BE-E96E-4079-8693-7BFF0A61924E"


class FakeSimctl:
    """`simctl ui` and `simctl spawn ... defaults`, as they answer on a new
    iOS 27.2 simulator (measured): light, contrast off, large, no Reduce
    Motion key, en-US."""

    def __init__(self) -> None:
        self.ui = {"appearance": "light", "increase_contrast": "disabled", "content_size": "large"}
        self.prefs: dict[tuple[str, str], str] = {
            ("-g", "AppleLanguages"): '(\n    "en-US"\n)', ("-g", "AppleLocale"): "en_US"}
        self.writes: list[tuple] = []
        self.ignore: set[str] = set()       # options the "simulator" will not take

    async def __call__(self, *args: str) -> tuple[str, str]:
        if args[0] == "ui":
            _, _, option, *value = args
            if value:
                self.writes.append(("ui", option, value[0]))
                if option not in self.ignore:
                    self.ui[option] = value[0]
                return "", ""
            return self.ui[option] + "\n", ""
        if args[:3] == ("spawn", SIM, "defaults"):
            verb, domain, key, *rest = args[3:]
            if verb == "read":
                if (domain, key) not in self.prefs:
                    raise DeviceError(f"simctl spawn failed: The domain/default pair of "
                                      f"({domain}, {key}) does not exist", tool="simctl")
                return self.prefs[(domain, key)] + "\n", ""
            self.writes.append(("defaults", domain, key, *rest))
            if key in self.ignore:
                return "", ""
            if rest[0] == "-bool":
                self.prefs[(domain, key)] = "1" if rest[1] == "true" else "0"
            elif rest[0] == "-array":
                quoted = ",\n".join(f'    "{v}"' for v in rest[1:])
                self.prefs[(domain, key)] = "(\n" + quoted + "\n)"
            else:
                self.prefs[(domain, key)] = rest[0]
            return "", ""
        raise AssertionError(f"unexpected simctl call {args}")


@pytest.fixture
def sim():
    return FakeSimctl()


class TestTheValues:
    def test_default_is_a_new_simulators_value(self):
        assert sim_appearance.resolve_wanted(
            {"appearance": "default", "text_size": "default", "reduce_motion": None}) == {
            "appearance": "light", "text_size": "large"}

    def test_nothing_to_set_is_refused(self):
        with pytest.raises(InvalidDeviceRequestError, match="nothing to set"):
            sim_appearance.resolve_wanted({"appearance": None})

    def test_a_value_outside_the_list_is_refused(self):
        with pytest.raises(InvalidDeviceRequestError, match="text_size must be one of"):
            sim_appearance.resolve_wanted({"text_size": "huge"})


class TestApply:
    async def test_it_sets_what_differs_and_says_what_it_was(self, sim):
        result = await sim_appearance.apply(sim, SIM, {
            "appearance": "dark", "text_size": "accessibility-extra-extra-extra-large",
            "increase_contrast": "on"})

        assert sim.ui == {"appearance": "dark", "increase_contrast": "enabled",
                          "content_size": "accessibility-extra-extra-extra-large"}
        assert result["changed"]["appearance"] == {"from": "light", "to": "dark"}
        assert result["changed"]["increase_contrast"] == {"from": "off", "to": "on"}
        assert result["values"]["text_size"] == "accessibility-extra-extra-extra-large"
        assert "relaunch_needed" not in result          # all three are live

    async def test_a_value_already_in_place_is_not_written(self, sim):
        result = await sim_appearance.apply(sim, SIM, {"appearance": "light"})
        assert result["changed"] == {} and sim.writes == []

    async def test_reduce_motion_says_the_app_needs_relaunching(self, sim):
        """No key on a new simulator reads as off."""
        result = await sim_appearance.apply(sim, SIM, {"reduce_motion": "on"})
        assert result["changed"]["reduce_motion"] == {"from": "off", "to": "on"}
        assert result["relaunch_needed"] == ["reduce_motion"]
        assert "relaunch the app" in result["note"]
        assert ("defaults", "com.apple.Accessibility", "ReduceMotionEnabled",
                "-bool", "true") in sim.writes

    async def test_a_value_the_simulator_did_not_take_is_an_error(self, sim):
        """Report the outcome, not the request."""
        sim.ignore.add("appearance")
        with pytest.raises(DeviceError, match="did not take appearance=dark"):
            await sim_appearance.apply(sim, SIM, {"appearance": "dark"})

    async def test_a_runtime_without_the_setting_says_so(self, sim):
        sim.ui["increase_contrast"] = "unsupported"
        with pytest.raises(DeviceOperationUnsupportedError,
                           match="increase_contrast as unsupported"):
            await sim_appearance.apply(sim, SIM, {"increase_contrast": "on"})

    async def test_a_preference_that_cannot_be_read_is_not_read_as_off(self, sim):
        """Only "does not exist" means unset; any other failure is raised."""
        async def broken(*args):
            if args[:4] == ("spawn", SIM, "defaults", "read"):
                raise DeviceError("simctl spawn failed: Unable to lookup in current state",
                                  tool="simctl")
            return await sim(*args)
        with pytest.raises(DeviceError, match="Unable to lookup"):
            await sim_appearance.apply(broken, SIM, {"reduce_motion": "on"})


class TestAPartialFailure:
    """A failure after some values changed says which, and what they were
    (CodeRabbit on #822)."""

    async def test_a_later_write_that_fails_names_the_earlier_ones(self, sim):
        async def contrast_fails(*args):
            if args[:3] == ("ui", SIM, "increase_contrast") and len(args) == 4:
                raise DeviceError("simctl ui failed: boom", tool="simctl")
            return await sim(*args)

        with pytest.raises(DeviceError) as e:
            await sim_appearance.apply(contrast_fails, SIM,
                                       {"appearance": "dark", "increase_contrast": "on"})
        message = str(e.value)
        assert "boom" in message
        assert "appearance=dark (it was light)" in message
        assert sim.ui["appearance"] == "dark"          # it did land

    async def test_a_language_write_that_fails_gives_what_it_was(self, sim):
        async def locale_fails(*args):
            if "AppleLocale" in args and "write" in args:
                raise DeviceError("simctl spawn failed: boom", tool="simctl")
            return await sim(*args)

        with pytest.raises(DeviceError, match=r"were \['en-US'\] and the region 'en_US'"):
            await sim_appearance.set_language(locale_fails, SIM, "de-DE", "de_DE")


class TestTheRuntime:
    def test_a_measured_runtime_has_no_warning(self):
        assert sim_appearance.runtime_note("iOS 26.5") == {"runtime": "iOS 26.5"}

    @pytest.mark.parametrize("runtime", ["iOS 17.5", None])
    def test_another_or_an_unreadable_one_is_warned_about(self, runtime):
        note = sim_appearance.runtime_note(runtime)
        assert note["runtime"] == runtime and "Measured on iOS 18, 26, 27" in note["warning"]


class TestLanguage:
    async def test_the_language_goes_first_and_the_others_stay(self, sim):
        sim.prefs[("-g", "AppleLanguages")] = '(\n    "en-US",\n    "ja-JP"\n)'
        result = await sim_appearance.set_language(sim, SIM, "de-DE", "de_DE")

        assert result["languages"] == ["de-DE", "en-US", "ja-JP"]
        assert result["region"] == "de_DE"
        assert result["changed"]["languages"]["from"] == ["en-US", "ja-JP"]
        assert result["changed"]["region"] == {"from": "en_US", "to": "de_DE"}
        assert result["relaunch_needed"] == ["language"]

    async def test_one_already_in_the_list_moves_to_the_front(self, sim):
        sim.prefs[("-g", "AppleLanguages")] = '(\n    "en-US",\n    "de-DE"\n)'
        result = await sim_appearance.set_language(sim, SIM, "de-DE", "de_DE")
        assert result["languages"] == ["de-DE", "en-US"]

    async def test_one_the_simulator_did_not_take_is_an_error(self, sim):
        sim.ignore.add("AppleLocale")
        with pytest.raises(DeviceError, match="did not take the language"):
            await sim_appearance.set_language(sim, SIM, "de-DE", "de_DE")

    def test_unquoted_entries_parse(self):
        parsed = sim_appearance._parse_array('(\n    en,\n    "zh-Hans-CN"\n)')
        assert parsed == ["en", "zh-Hans-CN"]


def _controller(state: str, kind=DeviceType.SIMULATOR, sim=None):
    from server.device import controller as controller_mod

    ctrl = controller_mod.DeviceController()
    ctrl.resolve_udid = AsyncMock(return_value=SIM)
    ctrl._device_type_cache[SIM] = kind
    if sim is not None:
        ctrl.simctl._run_simctl = sim
    return ctrl, controller_mod


class TestTheController:
    async def test_a_simulator_that_is_not_booted_is_refused_with_why(self, sim, monkeypatch):
        ctrl, mod = _controller("Shutdown", sim=sim)
        monkeypatch.setattr(mod, "_simctl_state", AsyncMock(return_value="Shutdown"))
        with pytest.raises(InvalidDeviceRequestError,
                           match="needs the simulator booted; it is Shutdown"):
            await ctrl.set_simulator_appearance(appearance="dark")
        assert sim.writes == []

    async def test_a_phone_is_refused(self, sim, monkeypatch):
        ctrl, mod = _controller("Booted", kind=DeviceType.DEVICE, sim=sim)
        monkeypatch.setattr(mod, "_simctl_state", AsyncMock(return_value="Booted"))
        with pytest.raises(DeviceError):
            await ctrl.set_simulator_appearance(appearance="dark")
        assert sim.writes == []

    async def test_a_booted_simulator_is_set(self, sim, monkeypatch):
        ctrl, mod = _controller("Booted", sim=sim)
        monkeypatch.setattr(mod, "_simctl_state", AsyncMock(return_value="Booted"))
        result = await ctrl.set_simulator_appearance(appearance="dark", text_size=None)
        assert result["udid"] == SIM and result["changed"]["appearance"]["to"] == "dark"

    async def test_a_failed_write_still_clears_the_ui_cache(self, sim, monkeypatch):
        ctrl, mod = _controller("Booted", sim=sim)
        monkeypatch.setattr(mod, "_simctl_state", AsyncMock(return_value="Booted"))
        sim.ignore.add("appearance")                    # read back wrong: an error
        cleared = []
        monkeypatch.setattr(ctrl, "_invalidate_ui_cache", lambda u: cleared.append(u))
        with pytest.raises(DeviceError):
            await ctrl.set_simulator_appearance(appearance="dark")
        assert cleared == [SIM]

    async def test_the_answer_names_the_runtime(self, sim, monkeypatch):
        ctrl, mod = _controller("Booted", sim=sim)
        monkeypatch.setattr(mod, "_simctl_state", AsyncMock(return_value="Booted"))
        monkeypatch.setattr(mod.sim_settings, "runtime_of", lambda u: "iOS 17.5")
        result = await ctrl.set_simulator_appearance(appearance="dark")
        assert result["runtime"] == "iOS 17.5" and "not iOS 17.5" in result["warning"]

    async def test_set_locale_on_a_simulator(self, sim, monkeypatch):
        ctrl, mod = _controller("Booted", sim=sim)
        monkeypatch.setattr(mod, "_simctl_state", AsyncMock(return_value="Booted"))
        result = await ctrl.set_locale("de", "DE")
        assert result["udid"] == SIM and result["languages"][0] == "de-DE"
        assert result["region"] == "de_DE"
