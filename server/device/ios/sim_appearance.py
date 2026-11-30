"""A booted simulator's appearance: dark mode, text size, Increase Contrast,
Reduce Motion (#811), and its language and region.

These are what test personas vary, and they find what nothing else does:
LocalSend could not send a message at all on an iPhone SE at the largest text
size. Measured on iOS 18.6, 26.5 and 27.2 simulators (Xcode 27.2):

- Appearance, text size and Increase Contrast go through `simctl ui`, and an
  app that is already running redraws with them at once.
- Reduce Motion has no `simctl ui` option. It is the
  `com.apple.Accessibility` preference Settings itself reads: written there,
  Settings > Accessibility > Motion shows it on. Nothing tells a running app,
  so it reaches apps launched after it.
- The language and region are the global `AppleLanguages` and `AppleLocale`
  preferences, which an app reads when it starts: Settings came back in German
  when relaunched, with no reboot.

Every value lasts until the simulator is erased. quern does not put them back:
each answer says what it changed from, and "default" restores a stock
simulator's value.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable

from server.models import DeviceError, DeviceOperationUnsupportedError, InvalidDeviceRequestError

#: `xcrun simctl <args...>` returning (stdout, stderr), raising DeviceError on
#: a non-zero exit: `SimctlBackend._run_simctl`.
Run = Callable[..., Awaitable[tuple[str, str]]]

TEXT_SIZES = (
    "extra-small", "small", "medium", "large", "extra-large", "extra-extra-large",
    "extra-extra-extra-large", "accessibility-medium", "accessibility-large",
    "accessibility-extra-large", "accessibility-extra-extra-large",
    "accessibility-extra-extra-extra-large",
)
APPEARANCES = ("light", "dark")
STATES = ("on", "off")

#: A freshly created simulator's values, measured: what "default" sets.
DEFAULTS = {"appearance": "light", "text_size": "large",
            "increase_contrast": "off", "reduce_motion": "off"}
#: Taken up by an app that is already running.
LIVE = ("appearance", "text_size", "increase_contrast")

_UI_OPTION = {"appearance": "appearance", "text_size": "content_size",
              "increase_contrast": "increase_contrast"}
_REDUCE_MOTION = ("com.apple.Accessibility", "ReduceMotionEnabled")


def allowed(name: str) -> tuple[str, ...]:
    return {"appearance": APPEARANCES, "text_size": TEXT_SIZES,
            "increase_contrast": STATES, "reduce_motion": STATES}[name]


def resolve_wanted(wanted: dict[str, str | None]) -> dict[str, str]:
    """The values asked for, "default" resolved, each checked; at least one."""
    out: dict[str, str] = {}
    for name, value in wanted.items():
        if value is None:
            continue
        if name not in DEFAULTS:
            raise InvalidDeviceRequestError(f"unknown appearance setting {name!r}")
        value = DEFAULTS[name] if value == "default" else value
        if value not in allowed(name):
            raise InvalidDeviceRequestError(
                f"{name} must be one of {', '.join(allowed(name))} or default, not {value!r}")
        out[name] = value
    if not out:
        raise InvalidDeviceRequestError(
            "nothing to set: pass appearance, text_size, increase_contrast or reduce_motion")
    return out


def _from_ui(name: str, answer: str) -> str:
    answer = answer.strip()
    if answer in ("unsupported", "unknown") or not answer:
        raise DeviceOperationUnsupportedError(
            f"this simulator's runtime reports {name} as {answer or 'nothing'}",
            tool="simctl")
    if name == "increase_contrast":
        return {"enabled": "on", "disabled": "off"}.get(answer, answer)
    return answer


async def _defaults_read(run: Run, udid: str, domain: str, key: str) -> str | None:
    """A preference's value inside the simulator; None when it is not set."""
    try:
        out, _ = await run("spawn", udid, "defaults", "read", domain, key)
    except DeviceError as e:
        if "does not exist" in str(e):
            return None
        raise
    return out.strip()


async def read(run: Run, udid: str, names: list[str]) -> dict[str, str]:
    """The current value of each of `names`."""
    values: dict[str, str] = {}
    for name in names:
        if name == "reduce_motion":
            raw = await _defaults_read(run, udid, *_REDUCE_MOTION)
            values[name] = "on" if raw in ("1", "true", "YES") else "off"
        else:
            out, _ = await run("ui", udid, _UI_OPTION[name])
            values[name] = _from_ui(name, out)
    return values


async def _write(run: Run, udid: str, name: str, value: str) -> None:
    if name == "reduce_motion":
        await run("spawn", udid, "defaults", "write", *_REDUCE_MOTION,
                  "-bool", "true" if value == "on" else "false")
    elif name == "increase_contrast":
        await run("ui", udid, "increase_contrast", "enabled" if value == "on" else "disabled")
    else:
        await run("ui", udid, _UI_OPTION[name], value)


async def apply(run: Run, udid: str, wanted: dict[str, str]) -> dict:
    """Set `wanted` (already resolved) on a booted simulator; what changed.

    Each value is read back after it is written: an answer that says set is
    one the simulator confirms.
    """
    names = list(wanted)
    previous = await read(run, udid, names)
    changed = {n: v for n, v in wanted.items() if previous[n] != v}
    tried: list[str] = []
    try:
        for name, value in changed.items():
            tried.append(name)
            await _write(run, udid, name, value)
        now = await read(run, udid, list(changed)) if changed else {}
    except DeviceError as e:
        # Some may have changed before this one failed: say which, and what
        # each was, so it can be put back (CodeRabbit on #822).
        raise DeviceError(
            f"{e} -- before it failed, quern had tried to set "
            + ", ".join(f"{n}={changed[n]} (it was {previous[n]})" for n in tried)
            + "; read the simulator again before relying on any of them",
            tool="simctl") from e
    wrong = {n: now[n] for n in changed if now[n] != changed[n]}
    if wrong:
        raise DeviceError(
            "the simulator did not take "
            + ", ".join(f"{n}={changed[n]} (reads {wrong[n]})" for n in wrong),
            tool="simctl")
    result: dict = {
        "values": {**previous, **now},
        "changed": {n: {"from": previous[n], "to": v} for n, v in changed.items()},
    }
    later = [n for n in changed if n not in LIVE]
    if later:
        result["relaunch_needed"] = later
        result["note"] = (", ".join(later).replace("_", " ").capitalize()
                          + " reaches apps launched after it: relaunch the app under test "
                          "(terminate_app, then launch_app) to see it.")
    return result


#: The runtimes every setting here was measured on (#811), by major version.
VERIFIED_MAJORS = ("18", "26", "27")


def runtime_note(runtime: str | None) -> dict:
    """The simulator's runtime, and a warning when it is not one these were
    measured on: the answer is still read back, but how an app takes it up
    was only seen on these."""
    out: dict = {"runtime": runtime}
    major = (runtime or "").removeprefix("iOS ").split(".")[0]
    if runtime is None or major not in VERIFIED_MAJORS:
        out["warning"] = (
            f"Measured on iOS {', '.join(VERIFIED_MAJORS)} simulators, not "
            f"{runtime or 'this one (its runtime could not be read)'}: the value is read "
            "back, but check that the app shows it before relying on it.")
    return out


# -- language and region ----------------------------------------------------------

_QUOTED = re.compile(r'"([^"]*)"|([\w@=;.-]+)')


def _parse_array(text: str | None) -> list[str]:
    """`defaults read` of an array: `(\\n    "en-US",\\n    ja\\n)`."""
    if not text:
        return []
    inner = text.strip().removeprefix("(").removesuffix(")")
    return [a or b for a, b in _QUOTED.findall(inner)]


async def set_language(run: Run, udid: str, language: str, locale: str) -> dict:
    """Put `language` first in the simulator's preferred languages, keeping
    the others after it, and set the region to `locale` ("de_DE")."""
    before_languages = _parse_array(await _defaults_read(run, udid, "-g", "AppleLanguages"))
    before_locale = await _defaults_read(run, udid, "-g", "AppleLocale")
    languages = [language, *(lang for lang in before_languages if lang != language)]
    try:
        await run("spawn", udid, "defaults", "write", "-g", "AppleLanguages",
                  "-array", *languages)
        await run("spawn", udid, "defaults", "write", "-g", "AppleLocale", locale)
    except DeviceError as e:
        raise DeviceError(
            f"{e} -- the languages were {before_languages} and the region "
            f"{before_locale!r} before this; read them again before relying on either",
            tool="simctl") from e
    after_languages = _parse_array(await _defaults_read(run, udid, "-g", "AppleLanguages"))
    after_locale = await _defaults_read(run, udid, "-g", "AppleLocale")
    if after_languages[:1] != [language] or after_locale != locale:
        raise DeviceError(
            f"the simulator did not take the language: it reads {after_languages[:1]} "
            f"and {after_locale!r}", tool="simctl")
    return {
        "languages": after_languages,
        "region": after_locale,
        "changed": {"languages": {"from": before_languages, "to": after_languages},
                    "region": {"from": before_locale, "to": after_locale}},
        "relaunch_needed": ["language"],
        "note": ("Apps read the language when they start: relaunch the app under test "
                 "(terminate_app, then launch_app) to see it. The home screen keeps its "
                 "language until the simulator restarts."),
    }
