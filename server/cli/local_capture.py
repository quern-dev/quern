"""`quern enable-local-capture` and `quern disable-local-capture`.

Turning local capture on or off from a terminal, and the certificate check
that comes first: the CLI has no request to refuse, so it reports which
simulators will have their TLS passed through (#354).
"""

from __future__ import annotations

import os
import signal
import sys
import time

from server.config import (
    get_local_capture_processes,
    set_local_capture_processes,
    with_capture_minimum,
)
from server.lifecycle.ports import (
    DEFAULT_SERVER_PORT,
)
from server.lifecycle.state import (
    is_server_healthy,
    read_state,
)


def _local_capture_cert_gate(processes: list[str], skip_cert_check: bool) -> None:
    """The capture gate, for the one caller that reaches it without a request.

    `enable-local-capture` writes config.json and the lifespan starts routing
    from it, so this command is a routing boundary in the same sense the two
    HTTP endpoints are -- and until now the only one of the three with no gate.
    It is not a human-only path: an agent has a shell, and the agent guide names
    this command.

    Runs the preflight in-process rather than through the API, so the CLI does
    not need an authenticated HTTP client it has nowhere else. A
    `DeviceController` costs almost nothing to build -- it reads the
    active-device sidecar and nothing else -- and the check itself is about
    0.9s, near enough all of it `list_devices()` enumerating simulators. That
    is paid on every run of this command, booted simulators or not.

    It no longer refuses (#354). A simulator that does not trust the CA has its
    TLS passed through rather than broken, so enabling capture is safe; this
    says which simulators that applies to and how to change it, and exits 0
    because capture is enabled and working. It still installs the CA when
    `auto_install_cert` says to.
    """
    if not processes or skip_cert_check:
        return

    import asyncio

    from server.config import get_auto_install_cert
    from server.device.controller import DeviceController
    from server.proxy import cert_manager
    from server.proxy.cert_preflight import simulators_without_cert

    # No CA yet means no trust to check and nothing anyone could install. It is
    # generated on the first proxy start (see lifecycle/setup.py), so on a fresh
    # machine this command legitimately runs before it exists -- and refusing
    # there would offer three resolutions of which two are impossible and the
    # third reads as a workaround. `device.py` guards the same way.
    if not cert_manager.get_cert_path().exists():
        return

    async def _check() -> tuple[list[dict[str, str]] | None,
                                list[tuple[dict[str, str], Exception]]]:
        controller = DeviceController()
        missing = await simulators_without_cert(controller)
        if not missing:
            return None, []
        if get_auto_install_cert():
            from server.proxy.cert_manager import install_cert

            failed = []
            for dev in missing:
                try:
                    await install_cert(controller, dev["udid"], device_name=dev["name"])
                    print(f"  Installed the CA on {dev['name']} ({dev['udid'][:8]})")
                except Exception as e:
                    # Not swallowed into the check's own error handler below.
                    # A failed install is not "could not check" -- the answer is
                    # known, and the person has to be told that simulator will
                    # be passed through rather than decrypted.
                    failed.append((dev, e))
            return None, failed
        return missing, []

    try:
        missing, failed = asyncio.run(_check())
    except Exception as e:
        # Fails open, like the preflight itself. Blocking capture over a bug in
        # the check would be worse than the state it prevents.
        print(f"Could not check certificate trust ({e}); continuing.")
        return

    if failed:
        print("auto_install_cert is set, but installing the CA failed:")
        for dev, err in failed:
            print(f"  {dev['name']} ({dev['udid'][:8]}): {err}")
        missing = [dev for dev, _ in failed]

    if not missing:
        return

    names = ", ".join(f"{d['name']} ({d['udid'][:8]})" for d in missing)
    print(f"{len(missing)} booted simulator(s) do not trust the mitmproxy CA: {names}")
    print("Their TLS will be passed through, not decrypted: their apps keep")
    print("working, but quern will not see their HTTPS requests. To see them:")
    print("  - install the CA on those simulators (new connections are decrypted")
    print("    without a restart)")
    if not failed:
        print("  - quern set-auto-install-cert on   (Quern installs it from now on)")


def _cmd_enable_local_capture(
    process_names: list[str], skip_cert_check: bool = False,
    whole_mac: bool = False,
) -> None:
    """Enable local capture mode for specific processes."""
    if skip_cert_check:
        from server.proxy.cert_preflight import SKIP_CERT_CHECK_DEPRECATION
        print(f"Warning: {SKIP_CERT_CHECK_DEPRECATION}", file=sys.stderr)
    from server.config import leading_exclusion, whole_mac_refusal

    # First, before anything is widened, gated or written -- the same refusal
    # the HTTP endpoint makes. Both write the list the lifespan routes from.
    leading = leading_exclusion(process_names)
    if leading and not whole_mac:
        print(whole_mac_refusal(leading, "--whole-mac"), file=sys.stderr)
        sys.exit(1)
    # Same widening as the HTTP endpoint. This command writes config.json and
    # the lifespan routes from it, so a narrow list here has exactly the same
    # effect as a narrow list there -- and `quern enable-local-capture MyApp`
    # is the most natural way to make the mistake.
    if process_names:
        processes, added = with_capture_minimum(process_names)
        if added:
            print(f"  Also capturing {', '.join(added)}.")
            print("  A webview's requests leave through WebKit, and an OAuth")
            print("  hand-off leaves through Safari; naming only the app")
            print("  captures neither.")
    else:
        from server.config import CAPTURE_MINIMUM

        processes = list(CAPTURE_MINIMUM)

    current = get_local_capture_processes()
    if current == processes:
        # Before the gate on purpose. This command changes nothing, so there is
        # no new routing to refuse -- and refusing here would contradict a
        # config.json that already says capture is on, while the server carries
        # on capturing. With auto_install_cert set it would also install a root
        # CA on behalf of a no-op.
        print(f"Local capture is already enabled for: {', '.join(processes)}")
        return

    # Before the write. Refusing after config.json has changed would leave the
    # refusal and the persisted state disagreeing.
    _local_capture_cert_gate(processes, skip_cert_check)

    removed = [p for p in current if p not in processes]
    if removed:
        print(f"  Removing from capture: {', '.join(removed)}")
        print("  (this sets the list rather than adding to it)")

    print("Enabling local capture mode.")
    print("This uses a macOS System Extension (mitmproxy-macos) to transparently")
    print("capture HTTP traffic from iOS Simulator processes without configuring")
    print("a system proxy.")
    print()
    print("On first use, macOS will prompt you to allow the Mitmproxy Redirector")
    print("system extension in System Settings > Privacy & Security.")

    set_local_capture_processes(processes)
    print()
    print(f"Local capture enabled for: {', '.join(processes)}")

    # Restart server if running
    state = read_state()
    if state and is_server_healthy(state.get("server_port", DEFAULT_SERVER_PORT)):
        print("Restarting server to apply changes...")
        pid = state.get("pid")
        if pid:
            os.kill(pid, signal.SIGTERM)
            for _ in range(50):
                time.sleep(0.1)
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    break
            print("Server stopped. Start it again with: quern start")


def _cmd_disable_local_capture() -> None:
    """Disable local capture mode."""
    if not get_local_capture_processes():
        print("Local capture is already disabled.")
        return

    set_local_capture_processes([])
    print("Local capture disabled in ~/.quern/config.json")

    # Restart server if running
    state = read_state()
    if state and is_server_healthy(state.get("server_port", DEFAULT_SERVER_PORT)):
        print("Restarting server to apply changes...")
        pid = state.get("pid")
        if pid:
            os.kill(pid, signal.SIGTERM)
            for _ in range(50):
                time.sleep(0.1)
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    break
            print("Server stopped. Start it again with: quern start")
