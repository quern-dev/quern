"""`quern doctor`: what is installed, what is running, and what to fix.

Each `_report_*` checks one thing and prints its own lines. `_cmd_doctor`
runs them in order and, with `--fix`, repairs what it can.
"""

from __future__ import annotations

import argparse
import sys
from typing import TYPE_CHECKING

from server.lifecycle.ports import (
    DEFAULT_SERVER_PORT,
)
from server.lifecycle.state import (
    fetch_tools,
    is_server_healthy,
    read_state,
)

if TYPE_CHECKING:
    from server.tooling.tool_updates import ToolUpdate


def _fetch_device_tools() -> tuple[dict | None, str]:
    """Device-tool availability from the running server, or None and the reason.

    ``None`` means "could not ask" and is deliberately distinct from ``{}``,
    which means "asked, and the server has no device controller". Collapsing
    the two would report a check that never ran as one that came back empty.

    This is the only part of doctor that needs a server at all.
    """
    state = read_state()
    if not state:
        return None, "no server running (start it with `quern start`)"

    port = state.get("server_port", DEFAULT_SERVER_PORT)
    if not is_server_healthy(port):
        return None, f"server on port {port} is not responding on /health"

    data = fetch_tools(port)
    if data is None:
        return None, f"server on port {port} did not answer /tools"

    tools = data.get("tools")
    if not isinstance(tools, dict):
        # An explicit null is not the same as a missing key, and `.get(k, {})`
        # only defaults on the latter. Without this, a null answer produced a
        # dangling "not checked — " with no reason, blaming an unreachable
        # server for one that replied.
        return None, f"server on port {port} answered /tools without a tool list"
    return tools, ""


def _report_bind() -> None:
    """Where the running server's API listens, warning if beyond loopback
    (#254, phase 2). Informational: a choice the owner made, not a fault."""
    from server.config import bind_warning

    state = read_state()
    if not state:
        return
    host = state.get("server_host") or "127.0.0.1"
    exposed = bind_warning(host)
    print("API listener:")
    print(f"  ⚠ {exposed}" if exposed else f"  ✓ {host} (this Mac only)")
    from server.config import sessions_settings

    # The mode the running server took at start-up, from its state file; the
    # configured one only to say a restart is due. A server from before the
    # setting existed records none, and runs shared.
    running = state.get("visibility") or "shared"
    configured = sessions_settings()
    print(f"  {'✓' if running == 'shared' or running == 'blind' else '?'} sharing: {running}"
          + (" (client keys see only their own devices' data)" if running == "blind" else ""))
    if configured["visibility_note"]:
        print(f"  ⚠ {configured['visibility_note']}")
    elif configured["visibility"] != running:
        print(f"  ⚠ config.json now says {configured['visibility']!r}: restart the server "
              f"(quern restart) for it to take effect")


def _report_held_sessions() -> None:
    """Held sessions and their devices (#254), with any in grace called out:
    a device held by an agent that crashed is visible here rather than
    mysterious. Informational -- it never changes doctor's exit code, and a
    server that is down is already reported by the device-tool section."""
    import json
    import urllib.error
    import urllib.request

    from server.__main__ import _server_base_url
    from server.config import API_KEY_FILE
    from server.remote.client import loopback_opener

    print("Held sessions:")
    url = _server_base_url()
    if url is None:
        print("  ? not checked — no server answering")
        return
    try:
        key = API_KEY_FILE.read_text().strip()
        req = urllib.request.Request(url + "/api/v1/sessions",
                                     headers={"Authorization": f"Bearer {key}",
                                              "X-Quern-Session": "cli"})
        with loopback_opener().open(req, timeout=5) as resp:
            sessions = json.loads(resp.read() or b"{}").get("sessions") or []
    except (OSError, ValueError, urllib.error.URLError) as e:
        print(f"  ? not checked — {e}")
        return
    if not sessions:
        print("  none")
        return
    for s in sessions:
        devices = ", ".join(r["udid"] for r in s.get("reservations") or []) or "no devices"
        if s.get("state") == "grace":
            left = s.get("grace_remaining_s")
            print(f"  ⚠ {s['id']}: connection lost, holding {devices} for "
                  f"{int(left) if left is not None else '?'}s more "
                  f"(free now: quern session release {s['id']})")
        else:
            print(f"  ✓ {s['id']}: live, holding {devices}")


def _report_disk() -> None:
    """What the simulators and quern's stores take (#581). Diagnostic only: a
    full disk is reported, not a doctor failure."""
    from server import disk_usage

    print("Disk:")
    state = read_state()
    port = state.get("server_port", DEFAULT_SERVER_PORT) if state else None
    report, reason = (disk_usage.fetch(port) if port and is_server_healthy(port)
                      else (None, "no server running (start it with `quern start`)"))
    for line in (disk_usage.report_lines(report) if report is not None
                 else [f"? not checked — {reason}"]):
        print(f"  {line}")


def _report_iphone_control() -> None:
    """How a physical iPhone is driven, and whether WebDriverAgent can run
    here (#664). Diagnostic only: no WDA is the default."""
    import asyncio

    from server.config import get_device_ui_reader
    from server.tooling.wda_availability import NO_XCODE, wda_unavailable_reason

    reader = get_device_ui_reader()
    try:
        reason = asyncio.run(wda_unavailable_reason())
    except Exception as e:  # noqa: BLE001 -- a check that could not run is said
        print("iPhone control:")
        print(f"  ? WebDriverAgent not checked — {e}")
        return
    print("iPhone control:")
    print("  ✓ " + ("without WebDriverAgent (iOS 27 and later)" if reader == "coredevice"
                    else "through WebDriverAgent"))
    if reason:
        mark = "✗" if reader == "wda" else "·"
        print(f"  {mark} WebDriverAgent cannot run here: {reason}")
        if reader == "wda" and reason != NO_XCODE:
            print("    Phones on iOS 27 and later are driven without it until it can: "
                  "`quern set-device-reader no-wda`.")
    else:
        print("  ✓ WebDriverAgent can run here")


def _report_phones(fix: bool = False) -> tuple[bool, bool | None]:
    """Each iPhone on USB: Developer Mode, and the developer disk image that
    input and app control need (#706). Xcode mounts the image when it
    first meets a phone; with no Xcode, `--fix` mounts it with
    pymobiledevice3, and says where the image comes from, and reveals the
    Developer Mode switch in Settings.

    Returns `(checked, repaired)` as `_report_menubar` does: `repaired` is
    None when nothing needed it. One event loop for the section."""
    import asyncio

    return asyncio.run(_report_phones_async(fix))


async def _report_phones_async(fix: bool) -> tuple[bool, bool | None]:
    from server.device.ios import phone_readiness

    print("iPhones:")
    try:
        found = await phone_readiness.phones()
    except Exception as e:  # noqa: BLE001 -- a check that could not run is said
        print(f"  ? not checked — {e}")
        return False, None
    if not found:
        print("  · none on USB")
        return True, None
    checked, repaired = True, None
    for udid, name, version in found:
        state = await phone_readiness.readiness(udid)
        label = f"{state.name or name or udid[:8]} (iOS {state.os_version or version or '?'})"
        if state.errors:
            checked = False
            for error in state.errors:
                print(f"  ? {label}: {error}")
        if state.developer_mode is False:
            print(f"  ✗ {label}: Developer Mode is off. Turn it on in Settings > Privacy & "
                  "Security > Developer Mode; the phone restarts to apply it.")
            if fix:
                repaired = await _reveal_developer_mode(udid) and repaired is not False
        elif state.developer_mode:
            print(f"  ✓ {label}: Developer Mode on")
        if state.image_mounted is False:
            print(f"  ✗ {label}: no developer disk image mounted; taps, typing and app "
                  "control need one. `quern doctor --fix` mounts it: "
                  f"{phone_readiness.IMAGE_SOURCE}.")
            if fix:
                try:
                    await phone_readiness.mount_image(udid, state.os_version)
                    print(f"    ✓ mounted ({phone_readiness.IMAGE_SOURCE})")
                    repaired = repaired is not False
                except Exception as e:  # noqa: BLE001 -- the repair's outcome is said
                    print(f"    ✗ not mounted — {e}."
                          + (" On iOS 17 and later the phone's tunnel comes from quern's "
                             "server: start it, then run this again."
                             if phone_readiness._major(state.os_version) >= 17 else ""))
                    repaired = False
        elif state.image_mounted:
            print(f"  ✓ {label}: developer disk image mounted")
    return checked, repaired


async def _reveal_developer_mode(udid: str) -> bool:
    """Show the Developer Mode switch in the phone's Settings, which iOS
    hides until a developer tool asks."""
    from server.device.ios.phone_readiness import reveal_developer_mode

    try:
        await reveal_developer_mode(udid)
    except Exception as e:  # noqa: BLE001
        print(f"    ✗ could not show the Developer Mode switch — {e}")
        return False
    print("    ✓ the Developer Mode switch is now shown in Settings")
    return True


def _cmd_doctor(args: argparse.Namespace) -> None:
    """Diagnostics: device tools, venv, tool versions, service health. Read-only,
    except that it records the MCP client finding the Quern app shows.

    Only the device-tool section needs a running server. Everything else reads
    the filesystem or probes a separate daemon, so it used to be withheld for no
    reason: doctor exited at the first check it could not make and printed
    nothing else. That put its most useful output -- whether the venv matches
    pyproject.toml -- behind the very condition that most often sends someone
    looking for it, since a stale venv is a good way to stop the server coming
    up at all. A command named `doctor` should work when the patient is sick.

    Two different exit contracts, because `--fix` is an action and plain doctor
    is a report:

    * Without `--fix`, nonzero means a check could not be *made* -- an
      unreachable server, a probe that threw. A check that ran and found
      something wrong still exits 0: a stale venv is doctor working, not doctor
      failing, and the finding is in the output where it belongs.
    * With `--fix`, the status is the repair's. `quern doctor --fix && quern
      start` is the sequence this exists for, and it ran only when the server
      was already down -- so an exit code that folded in "device tools could
      not be checked" refused to continue after a repair that worked.
    """
    fix = getattr(args, "fix", False)

    tools, reason = _fetch_device_tools()
    print("Device tools:")
    if tools is None:
        print(f"  ? not checked — {reason}")
    elif not tools:
        print("  ? none reported — the server has no device controller")
    else:
        for name, ok in sorted(tools.items()):
            print(f"  {'✓' if ok else '✗'} {name}")

    _report_held_sessions()
    _report_iphone_control()
    phones_checked, phones_repaired = _report_phones(fix)
    _report_disk()
    _report_bind()
    repaired = _report_python_deps(fix)
    _report_external_tools(fix)
    node_complete = _report_node()
    registrations_complete = _report_mcp_registrations()
    menubar_checked, menubar_repaired = _report_menubar(fix)
    mirror_checked, mirror_repaired = _report_screen_mirror(fix)
    media_checked, media_repaired = _report_media_engine(fix)
    services_complete = _report_service_health(fix)

    if fix:
        # Only repairs. A *diagnostic* that could not be made must not veto a
        # repair that worked -- that is what this contract exists for, and
        # folding both halves of the menu-bar section into one bool broke it:
        # an unreadable Info.plist would have failed `doctor --fix && quern
        # start` after the venv repair succeeded.
        sys.exit(0 if repaired is not False and menubar_repaired is not False
                 and mirror_repaired is not False and media_repaired is not False
                 and phones_repaired is not False else 1)
    sys.exit(0 if tools is not None and services_complete and node_complete
             and registrations_complete and menubar_checked and mirror_checked
             and media_checked and phones_checked else 1)


def _report_menubar(fix: bool = False) -> tuple[bool, bool | None]:
    """The Quern app's own version, next to the server's (#201).

    Returns `(checked, repaired)`: whether the section could look, and -- when
    `--fix` repaired something -- whether that worked. They answer different
    questions and go to different exit codes.

    `--fix` repairs an app that is *damaged or stale*; it does not install one
    that was never there. Fetching a release, writing an app into
    ~/Applications and launching it is a first install, and `doctor` is run
    non-interactively and unattended. `describe()` already prints the command
    for that case.
    """
    import platform

    if platform.system() != "Darwin":
        return True, None
    from server.lifecycle import menubar

    print()
    print("Quern app:")
    try:
        state = menubar.state()
    except Exception as exc:  # noqa: BLE001 -- doctor reports, it does not crash
        print(f"  ? could not be checked ({exc})")
        return False, None
    for line in menubar.describe(state):
        print(f"  {line}")
    if fix and state.installed and state.needs_install:
        print("  --fix: reinstalling the Quern app")
        # The result reaches the exit code: `doctor --fix` printing "failed
        # verification" and exiting 0 is the shape this whole file argues
        # against.
        return True, menubar.cmd_install() == 0
    return True, None


def _report_screen_mirror(fix: bool = False) -> tuple[bool, bool | None]:
    """The menu bar's Screen Mirror app: which build it is, and whether it is
    the one these sources make.

    Returns `(checked, repaired)`, as `_report_menubar` does. An app that is
    out of date is reported, not failed: it still runs, and the server brings
    it up to date at its next start. `--fix` does that now.
    """
    import platform

    if platform.system() != "Darwin":
        return True, None
    from server import get_version
    from server.device.media import preview

    print()
    print("Screen mirror (Quern Preview):")
    bundle, binary = preview.bundle_paths()
    if not binary.exists():
        print("  \u2013 not built: `quern setup` builds it when the developer tools are present")
        return True, None
    try:
        stamp = preview.read_stamp(bundle)
        expected = preview.expected_digest()
        stale_windows = preview.stale_mirror_pids(binary)
    except Exception as exc:  # noqa: BLE001 -- doctor reports, it does not crash
        print(f"  ? could not be checked ({exc})")
        return False, None
    built = (f"{stamp.version or 'no version'} ({stamp.digest[:8]})" if stamp.digest
             else "a build from before versions were stamped")
    current = stamp.digest == expected
    if current and stamp.version == get_version():
        print(f"  \u2713 {built}, current")
    elif current and preview.is_sealed(bundle):
        print(f"  \u2713 {built}, current (a signed build keeps its own version)")
    elif current:
        print(f"  \u2713 {built}: the build is current; its version is "
              f"rewritten to {get_version()} at the next start")
    else:
        print(f"  \u2717 {built}: out of date, these sources build {expected[:8]}")
        print("      it is rebuilt when the server next starts, or run `quern doctor --fix`")
    if stale_windows is None:
        print("  ? could not look for windows running an older build (ps did not answer)")
    elif stale_windows:
        print(f"  \u2717 running an older build: pid {', '.join(map(str, stale_windows))} "
              "-- quit it and reopen Screen Mirror from the menu bar")
    if fix and (not current or stale_windows):
        print("  --fix: bringing the screen-mirror app up to date")
        try:
            refreshed = preview.refresh_preview_app()
        except (RuntimeError, OSError) as exc:
            print(f"  \u2717 could not: {exc}")
            return True, False
        if refreshed.left_running:
            print(f"  \u2717 built, but pid {', '.join(map(str, refreshed.left_running))} "
                  "would not quit")
            return True, False
        if refreshed.relaunched and not refreshed.reopened:
            print("  \u2713 up to date -- quit the old window but could not reopen it: "
                  "open Screen Mirror from the menu bar")
        else:
            print("  \u2713 up to date" + (" -- reopened" if refreshed.relaunched else ""))
        return True, True
    return stale_windows is not None, None


def _report_media_engine(fix: bool = False) -> tuple[bool, bool | None]:
    """quern-media, the simulator preview and video engine: whether the
    installed build is the one these sources make. Returns `(checked,
    repaired)`, as `_report_screen_mirror` does, and like it reports an out of
    date build rather than failing it: the server rebuilds it at its next
    start, and before any simulator stream.
    """
    import platform

    if platform.system() != "Darwin":
        return True, None
    from server.device.media import media_engine

    print()
    print("Simulator preview engine (quern-media):")
    if not media_engine.binary_path().exists():
        print("  \u2013 not built: `quern setup` builds it when the developer tools are present")
        return True, None
    try:
        expected = media_engine.expected_digest()
        installed = media_engine.installed_digest()
    except Exception as exc:  # noqa: BLE001 -- doctor reports, it does not crash
        print(f"  ? could not be checked ({exc})")
        return False, None
    if expected is None:
        print("  \u2013 its sources are not in this install")
        return True, None
    built = installed[:8] if installed else "a build with no stamp for it"
    if installed == expected:
        print(f"  \u2713 {built}, current")
        return True, None
    print(f"  \u2717 {built}: out of date, these sources build {expected[:8]}")
    from server.device.ios._xcode import xcode_available
    from server.device.media import preview

    if not xcode_available():
        print("      rebuilding it needs the developer tools: xcode-select --install")
    elif preview._owns_the_bin_dir():
        print("      it is rebuilt when the server next starts, or run `quern doctor --fix`")
    else:
        # The start-up check leaves a bin dir shared with another checkout alone.
        print("      run `quern doctor --fix` from the checkout this Mac's quern runs")
    if not fix:
        return True, None
    print("  --fix: rebuilding quern-media")
    try:
        media_engine.build_media_engine_sync()
        rebuilt = media_engine.installed_digest() == expected
    except (RuntimeError, OSError) as exc:
        print(f"  \u2717 could not: {exc}")
        return True, False
    if not rebuilt:
        # Without a toolchain the build keeps the old binary rather than fail.
        print("  \u2717 could not: it is still the old build (is there a Swift toolchain?)")
        return True, False
    print("  \u2713 up to date")
    return True, True


def _report_node() -> bool:
    """Which `node` each place will run, and what to do where it will fail.

    Returns whether the probe completed. One row per place because the fixes
    differ: fnm in `.zshenv` repairs the non-interactive row and does nothing
    for GUI apps (#214). Read-only, like the rest of doctor.
    """
    from server.lifecycle import node_env

    print()
    print(f"Node.js (the MCP wrapper needs {node_env.MIN_NODE_TEXT}+):")
    try:
        sites = node_env.probe()
    except Exception as exc:  # noqa: BLE001 -- doctor reports, it does not crash
        print(f"  ? could not be checked ({exc})")
        return False
    marks = {node_env.OK: "\u2713", node_env.UNKNOWN: "?", node_env.SKIPPED: "\u2013"}
    for site in sites:
        found = f"{site.version or 'no version'}  {site.path}" if site.path else site.status
        mark = marks.get(site.status, "\u2717")
        print(f"  {mark} {site.place} — {found}")
        print(f"      used by: {site.used_by}")
        if not site.ok:
            label = "note" if site.status == node_env.SKIPPED else "fix"
            print(f"      {label}: {node_env.fix_for(site, sites)}")
        elif gap := node_env.security_gap(site.version):
            # Works, so the mark stays a tick; the fix still has to be seen.
            print(f"      security: {gap}. Run: "
                  f"{node_env.security_fix(site.path, site.version)}")
    # A place whose probe failed was not checked, and doctor's exit code says
    # when a check could not be made. An unsupported shell is not that: it is
    # a permanent fact about the machine, and failing on it would fail every
    # doctor run there.
    return not any(site.status == node_env.UNKNOWN for site in sites)


def _report_mcp_registrations() -> bool:
    """Which node each registered MCP client will run the wrapper with.

    Returns whether every config could be read and every node asked. The
    assessment is `mcp_clients.assess`, the same one the menu bar is shown, and
    it is written to `~/.quern/mcp-clients.json` so the two cannot disagree --
    the one thing doctor writes, and only its own finding.
    """
    from server.lifecycle import mcp_clients, node_env, setup

    print()
    print("MCP client registrations:")
    try:
        registrations = setup.mcp_registrations()
    except Exception as exc:  # noqa: BLE001 -- doctor reports, it does not crash
        print(f"  ? could not be read ({exc})")
        return False
    if not registrations:
        from server.config import quern_cmd

        print(f"  \u2013 none (`{quern_cmd()} mcp-install` registers one)")
        return True
    complete = True
    assessments = mcp_clients.assess(registrations)
    # The menu bar shows the same answer, and would otherwise keep showing
    # what the server found at its last start: a registration fixed by hand
    # since then -- the fix this very section gives a project entry -- stayed
    # on the menu while doctor said it was fine.
    try:
        mcp_clients.write(mcp_clients.state(assessments, previous=mcp_clients.read()))
    except Exception as exc:  # noqa: BLE001 -- doctor reports, it does not crash
        # Said rather than swallowed: the app is now showing an older answer.
        print(f"  ? could not record this for the Quern app ({exc})")
    for a in assessments:
        reg = a.registration
        if a.status == mcp_clients.UNREADABLE:
            complete = False
            print(f"  ? {reg.label} — {reg.config} could not be read ({reg.error})")
            continue
        if a.status == mcp_clients.UNKNOWN:
            # Could not ask is not a finding; doctor's exit says so.
            complete = False
            print(f"  ? {reg.label} — {reg.node} did not answer within "
                  f"{node_env.PROBE_TIMEOUT:.0f}s")
            continue
        if a.status == mcp_clients.OK:
            print(f"  \u2713 {reg.label} — {a.version}  {reg.node}")
            continue
        if a.status == mcp_clients.WRAPPER:
            print(f"  ! {reg.label} — `{reg.node}`, a wrapper that chooses its own node, "
                  f"which quern does not check")
            continue
        if a.status == mcp_clients.PLAIN:
            # Not a failure: each client resolves it its own way, and may find
            # a good one. The risk is that it finds an old one.
            print(f"  ! {reg.label} — `{reg.node}`, which each client resolves its own "
                  f"way and may find an older node")
        elif a.status == mcp_clients.LAUNCHER_GONE:
            print(f"  \u2717 {reg.label} — starts Quern from {reg.launcher}, which no "
                  f"longer exists")
        elif a.status == mcp_clients.NO_COMMAND:
            print(f"  \u2717 {reg.label} — no command in {reg.config}")
        elif a.status == mcp_clients.TILDE:
            print(f"  \u2717 {reg.label} — {reg.node} (a `~` path, which clients do not expand)")
        elif a.status == mcp_clients.GONE:
            print(f"  \u2717 {reg.label} — {reg.node} no longer exists")
        elif a.status == mcp_clients.TOO_OLD:
            print(f"  \u2717 {reg.label} — {reg.node} is {a.version}, below Node "
                  f"{node_env.MIN_NODE_TEXT}")
        else:
            print(f"  \u2717 {reg.label} — {reg.node} did not report a Node version "
                  f"when run the way a GUI client runs it")
        print(f"      fix: {a.fix}")
    return complete


_HEALTH_MARKERS = {"healthy": "\u2713", "unsupported": "\u2013"}


def _report_service_health(fix: bool = False) -> bool:
    """Whether tunneld and local capture are actually working, not just present.

    Returns whether both probes completed. A probe that threw is doctor failing
    to look, not a clean result, and it reaches the exit code for the same
    reason an unreachable device-tool section does.

    Both fail in the same shape: the thing quern checks stays green while the
    thing that matters stops working. `check_tools()` reports tunneld from an
    HTTP probe that cannot separate "wedged" from "never started", and nothing
    looked at the mitmproxy system extension at all -- so local capture reports
    itself enabled while macOS runs an extension the installed wheel replaced.

    tunneld is reported and never repaired here, deliberately. Recovery is
    `bootout` + `bootstrap` and belongs to #73, which has a live wedged instance
    being preserved for testing; a `--fix` that silently restarted it would
    destroy the only real reproduction anyone has.
    """
    import asyncio

    print()
    print("Service health:")
    complete = True

    try:
        from server.device.ios.tunneld import tunneld_health

        health = asyncio.run(tunneld_health())
    except Exception as exc:
        print(f"  ? tunneld — could not be checked ({exc})")
        complete = False
    else:
        marker = _HEALTH_MARKERS.get(health.status, "\u2717")
        print(f"  {marker} tunneld — {health.detail}")
        if health.remedy:
            print(f"      {health.remedy}")
        if health.status == "wedged":
            print("      not repaired automatically: see issue #73")

    try:
        from server.proxy.extension import extension_health

        ext = extension_health()
    except Exception as exc:
        print(f"  ? local capture extension — could not be checked ({exc})")
        return False

    marker = _HEALTH_MARKERS.get(ext.status, "\u2717")
    print(f"  {marker} local capture extension — {ext.detail}")

    if not ext.fixable:
        if ext.remedy:
            print(f"      {ext.remedy}")
        return complete

    if not fix:
        print(f"      {ext.remedy}")
        return complete

    from server.proxy.extension import reinstall

    ok, message = reinstall()
    # "handed off to macOS", not "fixed": approval is a human step, so claiming
    # success here would be reporting a repair that has not happened yet.
    outcome = "\u2192" if ok else "\u2717"
    print(f"      {outcome} {message}")
    return complete


def _report_external_tools(fix: bool = False) -> None:
    """Every install site quern uses, what manages it, and what it is behind.

    Read-only, like the rest of doctor: this reports the upgrade commands and
    never runs them -- including under `--fix`.

    That is a deliberate boundary rather than an omission. `--fix` is scoped to
    "exactly what server startup runs" (see `_report_python_deps`), which is the
    venv and nothing else; a pipx or brew upgrade changes state for every other
    consumer on the machine, which is further out of scope than `quern setup` --
    already ruled out for `--fix` on the same grounds. Having two commands that
    both upgrade external tools would also be two things to keep in agreement.

    What `--fix` must not do is stay silent about it. Printing "--fix: nothing to
    do" for the venv directly above a tool marked as behind reads as "and nothing
    to do about that either", so when `--fix` is asked for and cannot help, it
    says so and names the command that can.

    The full list rather than only the stale ones, because the question doctor
    gets asked is "why does this machine behave differently from that one", and
    two machines comparing only their problems will agree they have none while
    running three-major-apart copies of the same tool.
    """
    import asyncio

    from server.tooling.tool_updates import format_report, plan_updates
    from server.tooling.tool_versions import collect_sites

    print()
    try:
        async def gather() -> list[ToolUpdate]:
            return await plan_updates(await collect_sites())

        updates = asyncio.run(gather())
    except Exception as exc:
        # Diagnostics must not be the thing that breaks. A machine where this
        # raises is exactly one someone is running doctor on.
        print(f"External tools: could not be checked ({exc})")
        return

    print(format_report(updates))

    from server.tooling.tool_updates import actionable

    if fix and actionable(updates):
        print()
        print("  --fix does not upgrade external tools: these commands change")
        print("  state for every consumer on this machine, not just quern.")
        print("  Run them yourself, or: quern update --tools")


def _report_python_deps(fix: bool) -> bool | None:
    """Report whether the venv matches pyproject.toml, and optionally repair it.

    Returns the repair outcome: True repaired, False repair failed, None no
    repair attempted. `doctor --fix` reports that rather than the diagnostics,
    because it is an action and the caller wants to know whether it worked.

    Read-only by default — `doctor` is documented as read-only diagnostics, and
    a tool you reach for when things are broken should not change state while
    you are looking at it.

    `--fix` runs exactly what server startup runs, nothing more. It is
    deliberately not `quern setup`: setup prompts in twenty places, can use
    sudo, and can delete and recreate the venv. Repairing a stale dependency
    should not be able to end in any of those.
    """
    from server.__main__ import _ensure_python_deps, python_deps_state

    state = python_deps_state()
    print()
    print("Python dependencies:")

    if not state["applicable"]:
        print(f"  - not applicable ({state['reason']})")
        return None

    if state["in_sync"]:
        print("  ✓ in sync with pyproject.toml")
        if fix:
            print("    --fix: nothing to do")
        return None

    print(f"  ✗ out of sync — {state['reason']}")
    if not fix:
        print("    Repair with: quern doctor --fix")
        print("    (starting the server also reconciles this automatically)")
        return None

    if _ensure_python_deps(quiet=False, force=True):
        print("  ✓ repaired")
        return True

    print("  ✗ repair failed — see the error above")
    # Returned, not exited. Exiting here skipped the external-tool and
    # service-health sections, so the one run where the most has gone wrong
    # printed the least -- and a failed venv repair is a good reason to want
    # to know what else is stale.
    return False
