"""The server lifecycle commands, and `cli()`, the `quern` argument parser.

`quern start`, `stop`, `restart`, `status` and `check-updates`, with the
helpers only they use. `server.main` keeps the app (`lifespan`,
`create_app`) and re-exports `cli`, so `python -m server.main` still works.
"""

from __future__ import annotations

import argparse
import contextlib
import logging
import os
import signal
import sys
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import uvicorn

from server import get_version
from server.cli.doctor import _cmd_doctor
from server.cli.local_capture import _cmd_disable_local_capture, _cmd_enable_local_capture
from server.config import (
    ServerConfig,
    get_local_capture_processes,
    leading_exclusion,
    with_capture_minimum,
)
from server.lifecycle.daemon import _print_status, daemonize
from server.lifecycle.ports import (
    DEFAULT_PROXY_PORT,
    DEFAULT_SERVER_PORT,
    find_available_port,
    live_quern_on_port,
    reclaim_port,
)
from server.lifecycle.state import (
    detect_local_ip,
    fetch_tools,
    is_server_healthy,
    read_state,
    remove_state,
    write_state,
)
from server.sources.crash import DIAGNOSTIC_REPORTS_DIR

if TYPE_CHECKING:
    from fastapi import FastAPI

#: Logged under server.main's name, as before these commands moved here.
logger = logging.getLogger("server.main")


def create_app(*args: object, **kwargs: object) -> FastAPI:
    """`server.main.create_app`, imported when `quern start` builds the app.

    Not imported at the top, so `quern status`, `stop` and the rest do not
    load the whole app and its routers to run. Looked up at call time, so a
    test that patches `server.main.create_app` still reaches `_cmd_start`.
    """
    from server.main import create_app as build

    return build(*args, **kwargs)


def _fix_developer_dir() -> str | None:
    """Auto-fix DEVELOPER_DIR if xcode-select doesn't provide simctl.

    Common scenarios this handles:
    1. User renamed Xcode.app (e.g. to "Xcode 26.3.app") — xcode-select -p
       returns a stale path that no longer exists.
    2. xcode-select points to CommandLineTools, which has xcrun but not simctl.

    Setting DEVELOPER_DIR env var overrides xcode-select for this process
    and all child processes (xcrun, xcodebuild, swiftc, etc.).

    Returns a message describing the fix applied, or None if no fix was needed.
    """
    if os.environ.get("DEVELOPER_DIR"):
        return None  # Already explicitly set, don't override

    import subprocess

    def _simctl_works() -> bool:
        try:
            r = subprocess.run(
                ["xcrun", "simctl", "help"],
                capture_output=True, timeout=5,
            )
            return r.returncode == 0
        except Exception:
            return False

    from server.device.ios._xcode import xcode_available

    # Only probed where developer tools are installed: with none, `xcrun`
    # shows the install dialog -- at every start, where `setup` already
    # skipped it (#738).
    if xcode_available() and _simctl_works():
        return None  # Everything is fine

    # simctl doesn't work — try to find an Xcode installation and set DEVELOPER_DIR
    try:
        result = subprocess.run(
            ["xcode-select", "-p"], capture_output=True, text=True, timeout=5,
        )
        current_dir = result.stdout.strip() if result.returncode == 0 else "(unknown)"
    except Exception:
        current_dir = "(unknown)"

    try:
        for xcode_app in sorted(Path("/Applications").glob("Xcode*.app")):
            candidate = xcode_app / "Contents" / "Developer"
            if candidate.exists():
                os.environ["DEVELOPER_DIR"] = str(candidate)
                # The cached answer was from before DEVELOPER_DIR.
                xcode_available.cache_clear()
                # Verify this actually fixes simctl
                if _simctl_works():
                    msg = (
                        f"Xcode developer tools not found at default location ({current_dir}).\n"
                        f"Using {xcode_app} instead.\n"
                        f"To make this permanent: sudo xcode-select -s '{candidate}'"
                    )
                    logger.info(msg)
                    return msg
                # Didn't help — undo and try next
                del os.environ["DEVELOPER_DIR"]
                xcode_available.cache_clear()

        logger.warning(
            "simctl not available (xcode-select points to '%s'). "
            "No working Xcode found in /Applications. "
            "Simulator features will be disabled.",
            current_dir,
        )
    except Exception:
        pass  # Best-effort — don't block startup
    return None


def _home_relative(path: str | Path) -> str:
    """`path` as a person reads it: under the home directory, with `~`."""
    p = Path(path).expanduser()
    try:
        return "~/" + str(p.relative_to(Path.home()))
    except ValueError:
        return str(p)


def _crash_dir_shown(crash_dir: str | None) -> str:
    """The directory the crash watcher really uses: --crash-dir, or the state
    directory's -- not a fixed ~/.quern, which under QUERN_STATE_DIR named a
    directory this server never wrote to (#487)."""
    from server.sources import crash as crash_mod

    return _home_relative(crash_dir or crash_mod.CRASH_DIR)


def _add_server_flags(parser: argparse.ArgumentParser) -> None:
    """Add shared server flags to a subcommand parser."""
    parser.add_argument(
        "--host", default="127.0.0.1",
        help="Bind host (default: 127.0.0.1; anything else exposes the API, keys "
             "and all, to the network unencrypted)")
    parser.add_argument("--port", type=int, default=None,
                        help=f"Bind port (default: {DEFAULT_SERVER_PORT})")
    parser.add_argument("--process", "-p", default=None, help="Filter logs to this process name")
    parser.add_argument(
        "--buffer-size", type=int, default=10_000, help="Ring buffer size (default: 10000)"
    )
    parser.add_argument("--verbose", "-v", action="store_true", help="Enable debug logging")
    parser.add_argument(
        "--oslog", action="store_true", default=False,
        help="Enable OSLog adapter (default: off)",
    )
    parser.add_argument(
        "--no-oslog", action="store_true", default=False,
        help="Disable OSLog adapter",
    )
    parser.add_argument("--subsystem", default=None, help="OSLog subsystem filter")
    parser.add_argument(
        "--no-crash", action="store_true", default=False,
        help="Disable crash report watcher",
    )
    parser.add_argument(
        "--crash-dir", default=None, type=Path,
        help="Directory to watch for crash reports (default: ~/.quern/crashes)",
    )
    parser.add_argument(
        "--simulator-crashes",
        action=argparse.BooleanOptionalAction, default=True,
        help=(
            "Watch ~/Library/Logs/DiagnosticReports/ for simulator "
            "crash reports (default: enabled)"
        ),
    )
    parser.add_argument(
        "--crash-process-filter", default=None, type=str,
        help="Only capture crashes whose process name contains this string",
    )
    parser.add_argument(
        "--syslog", action="store_true", default=False,
        help="Enable idevicesyslog capture from USB-connected devices (default: off)",
    )
    parser.add_argument(
        "--no-syslog", action="store_true", default=False,
        help="Disable idevicesyslog capture (default: already off)",
    )
    parser.add_argument(
        "--on-crash", default=None, type=str,
        help="Shell command to run on each crash (CrashReport JSON piped to stdin)",
    )
    parser.add_argument(
        "--no-proxy", action="store_true", default=False,
        help="Disable the mitmproxy network capture adapter",
    )
    parser.add_argument(
        "--proxy-port", type=int, default=None,
        help="Port for the mitmproxy listener (default: 9101)",
    )


def _keep_running_ports(args: argparse.Namespace) -> argparse.Namespace:
    """For a restart, stay on the ports the server is actually using.

    `restart` takes no ports of its own, so they arrived as None and
    `_resolve_args` filled in the defaults -- meaning a server started on
    another port came back on 9100. That is not hypothetical: `quern update`
    restarts the server for you, so an update silently moved it, and the
    state file recorded the new port while every script that had been told
    the old one broke.

    Only when the caller said nothing. `quern restart --port N` is a request
    to move, and this must not override it.

    Called before `_resolve_args`, which is the last moment "the user did not
    say" is still distinguishable from "the user said the default".
    """
    state = read_state()
    if not state:
        return args
    from server.__main__ import _valid_port

    if getattr(args, "port", None) is None:
        port = _valid_port(state.get("server_port"))
        if port is not None:
            args.port = port
    if getattr(args, "proxy_port", None) is None:
        proxy_port = _valid_port(state.get("proxy_port"))
        if proxy_port is not None:
            args.proxy_port = proxy_port
    return args


def _resolve_args(args: argparse.Namespace) -> argparse.Namespace:
    """Fill in defaults for None-valued port args."""
    if args.port is None:
        args.port = DEFAULT_SERVER_PORT
    if args.proxy_port is None:
        args.proxy_port = DEFAULT_PROXY_PORT
    return args


def _is_our_process(pid: int) -> bool:
    """Check if a PID belongs to a quern-debug-server process (PID reuse guard)."""
    from server.lifecycle.ports import _is_quern_process
    return _is_quern_process(pid)


def _config_or_exit(**kwargs: str | int) -> ServerConfig:
    """Build the config, or stop with the reason on one line.

    An api-key file quern cannot use is a setup problem with a one-line fix,
    and the sentence saying what to do is the whole value of the check. A
    traceback buries it under frames from inside a dataclass.
    """
    try:
        return ServerConfig(**kwargs)
    except ValueError as exc:
        print(f"\n  {exc}\n")
        sys.exit(1)


def _cmd_start(args: argparse.Namespace) -> None:
    """Start the server (daemon or foreground)."""
    # Reconcile Python deps before anything imports them. Cheap when in sync
    # (two stat calls); self-healing when not, including after a manual git
    # pull or a branch switch, which `quern update` never sees.
    from server.__main__ import _ensure_mcp_built, _ensure_python_deps
    _ensure_python_deps(quiet=True)

    # Rebuild the MCP server only when dist/ is actually stale. A release
    # tarball ships it built, and reaching for npm to confirm that is what made
    # a GUI-launched start fail on a machine with an fnm node (#193).
    if not _ensure_mcp_built(quiet=True):
        print("Warning: MCP server build failed — MCP tools may be stale")

    # Non-blocking update check (once per 24h)
    # In foreground mode, run synchronously so the user sees the message.
    # In daemon mode, defer to after fork — threads before fork are not
    # safe on macOS (ObjC runtime detects partially-initialized state from
    # dead threads in the child and aborts on the next fork/subprocess call).
    if args.foreground:
        try:
            from server.lifecycle.update_check import check_for_updates
            update_msg = check_for_updates()
            if update_msg:
                print(update_msg)
        except Exception:
            pass  # Never block startup

    # Check for existing instance
    existing = read_state()
    if existing and is_server_healthy(existing["server_port"]):
        print("Server already running")
        _print_status(existing)
        sys.exit(0)

    # Validated here, before anything is torn down. Everything below this
    # point has side effects: stale state is removed, ports are reclaimed from
    # stale quern processes, and the process daemonizes. An api-key file quern
    # cannot use would otherwise stop the start *after* all of that -- having
    # killed the previous instance's leftovers -- and, past daemonize(), in a
    # child whose output goes to the log, so the shell sees `quern start`
    # succeed and there is no server. The port is not known yet, and does not
    # need to be: nothing being checked here depends on it.
    _config_or_exit(host=args.host, ring_buffer_size=args.buffer_size)

    if existing:
        # Restore system proxy if stale state has it configured
        if existing.get("system_proxy_configured"):
            from server.proxy.system_proxy import restore_from_state_dict
            restore_from_state_dict(existing)
        # Stale state — clean up
        remove_state()

    # Resolve ports — try to reclaim from stale quern processes first,
    # only scan upward if occupied by something else
    server_port = args.port
    # Never scan onto the viewer's port (#449) or the remote listener's (#254):
    # their addresses are given out and must not move, and a default range
    # shifted by #446 would otherwise reach them.
    from server.config import remote_settings, viewer_settings
    viewer_port = viewer_settings()["port"]
    remote_port = remote_settings()["port"]
    if server_port in (viewer_port, remote_port):
        # Neither is ever the server's, asked for or not.
        print(f"Port {server_port} is the "
              f"{'viewer' if server_port == viewer_port else 'remote listener'}'s")
        server_port = find_available_port(
            server_port + 1, host=args.host,
            exclude={args.proxy_port, viewer_port, remote_port},
        )
        print(f"Using port {server_port} instead (override with --port)")
    elif not reclaim_port(server_port, args.host):
        # A working quern is not reclaimed -- typically the person's own
        # daemon, met by a server started with another QUERN_STATE_DIR, whose
        # state.json says nothing about it. It used to be killed as stale
        # (#405). Name it, so the move is not read as a foreign app.
        live = live_quern_on_port(server_port, args.host)
        if live is not None:
            print(f"Port {server_port} is held by a running quern (pid {live}), "
                  "which is left running")
        else:
            print(f"Port {server_port} is in use by another application")
        server_port = find_available_port(
            server_port + 1, host=args.host,
            exclude={args.proxy_port, viewer_port, remote_port},
        )
        print(f"Using port {server_port} instead (override with --port)")

    proxy_port = args.proxy_port
    enable_proxy = not args.no_proxy
    if enable_proxy:
        # Never the server's port. Neither is bound yet, so reclaim_port alone
        # found it free for both: a restart that moved the server to 9110
        # while the proxy had scanned up to 9110 put the two on one port
        # (review, #446).
        if proxy_port in (server_port, viewer_port, remote_port):
            print(f"Proxy port {proxy_port} is taken by quern's server, viewer or "
                  "remote listener")
            proxy_port = find_available_port(
                proxy_port + 1,
                host=args.host,
                exclude={server_port, viewer_port, remote_port},
            )
            print(f"Using proxy port {proxy_port} instead (override with --proxy-port)")
        elif not reclaim_port(proxy_port, args.host):
            live = live_quern_on_port(proxy_port, args.host)
            if live is not None:
                print(f"Proxy port {proxy_port} is held by a running quern's proxy "
                      f"(pid {live}), which is left running")
            else:
                print(f"Proxy port {proxy_port} is in use by another application")
            proxy_port = find_available_port(
                proxy_port + 1,
                host=args.host,
                exclude={server_port, viewer_port, remote_port},
            )
            print(f"Using proxy port {proxy_port} instead (override with --proxy-port)")

    # Daemonize if not foreground mode
    if not args.foreground:
        daemonize(server_port, proxy_port if enable_proxy else None)
        # daemonize() never returns — it spawns a child process and exits.

    # Configure logging
    # QUERN_LOG_LEVEL turns debug logging on without restarting through a
    # different command line -- which matters because the thing you most want
    # it for (an action that hung) is not reproducible on demand. `--verbose`
    # still wins if it is passed.
    # A whitelist rather than getattr(logging, name): `logging` has plenty of
    # uppercase attributes that are not levels, and one of them resolving to a
    # truthy non-level would configure logging with nonsense.
    _LEVELS = {
        "DEBUG": logging.DEBUG, "INFO": logging.INFO, "WARNING": logging.WARNING,
        "ERROR": logging.ERROR, "CRITICAL": logging.CRITICAL,
    }
    _env_level = os.environ.get("QUERN_LOG_LEVEL", "").strip().upper()
    _level = (
        logging.DEBUG if args.verbose
        else _LEVELS.get(_env_level, logging.INFO)
    )
    logging.basicConfig(
        level=_level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    # Daemon-mode update check — runs in the child process after fork,
    # so threads and ObjC state are clean.
    if not args.foreground:
        import threading

        def _bg_update_check() -> None:
            try:
                from server.lifecycle.update_check import check_for_updates
                msg = check_for_updates()
                if msg:
                    logger.info(msg)
            except Exception:
                pass

        threading.Thread(target=_bg_update_check, daemon=True).start()

    # Built again, now that the port is resolved. The first call is the one
    # that refuses; this one cannot fail for a reason that one would not have
    # caught, and constructing it twice is cheaper than carrying a half-built
    # config through the port resolution above.
    config = _config_or_exit(
        host=args.host, port=server_port, ring_buffer_size=args.buffer_size,
    )

    enable_syslog = args.syslog is True and not args.no_syslog
    enable_oslog = args.oslog is True and not args.no_oslog
    enable_crash = not args.no_crash
    # Widened here too, and this is the entry point that matters most for
    # anyone already using the feature: `quern enable-local-capture MyApp` on
    # any released version wrote `["MyApp"]` to config.json, and the lifespan
    # routes straight from that file. Fixing only the endpoint and the CLI left
    # every existing install still capturing nothing after upgrading -- the
    # exact bug this change is about, surviving on the path where users live.
    #
    # `only` is deliberately not honoured here: config.json stores a bare list,
    # so a stored narrow list cannot be told apart from one narrowed by
    # accident. Widening is the safe reading of an ambiguous record -- capturing
    # more than asked is visible and recoverable, capturing nothing is the
    # silent failure. Persisting the distinction is the follow-up (#275 notes).
    # Both bound here, not just the one the branch needs. `_capture_added`
    # assigned only inside the `if` meant `quern start --no-proxy` raised
    # UnboundLocalError building the state dict, before the server started at
    # all -- and no test started with the proxy off, so the suite was green.
    local_capture_processes: list[str] = []
    _capture_added: list[str] = []
    if enable_proxy:
        local_capture_processes, _capture_added = with_capture_minimum(
            get_local_capture_processes(),
        )
        # Warn rather than refuse, as with the CA: the list was chosen in an
        # earlier process, perhaps deliberately with whole_mac (which is not
        # stored), and failing to boot over it is worse than the state itself.
        _leading = leading_exclusion(local_capture_processes)
        if _leading:
            logger.warning(
                "local_capture starts with the exclusion %r, so it captures "
                "every process on the Mac except those excluded: %s",
                _leading, local_capture_processes,
            )
            print(f"  Warning: local capture starts with {_leading!r}, so it "
                  "captures EVERY process on the Mac except those excluded.")

    # Auto-fix developer dir before any tool checks
    developer_dir_msg = _fix_developer_dir()

    # Write state file. The active device persists across restarts via its
    # own sidecar file (server/lifecycle/state.py:ACTIVE_DEVICE_FILE) — no
    # need to round-trip it through state.json, which gets deleted on stop.
    state_dict = {
        "pid": os.getpid(),
        "server_host": args.host,
        "local_ip": detect_local_ip(),
        "server_port": server_port,
        "proxy_port": proxy_port,
        "proxy_enabled": enable_proxy,
        "proxy_status": "starting" if enable_proxy else "disabled",
        "local_capture": local_capture_processes,
        # What start-up added on this boot, not just the total. The foreground
        # banner says it, but `quern start` daemonizes by default: the child
        # runs with `args.foreground` false so the banner never prints, and the
        # parent reports from this file. Putting it here is what makes the
        # addition visible to the default path -- and to `quern status` later,
        # which is where someone whose Safari broke will actually look.
        "local_capture_added": _capture_added,
        "started_at": datetime.now(UTC).isoformat(),
        "api_key": config.api_key,
    }
    if developer_dir_msg:
        state_dict["developer_dir_note"] = developer_dir_msg
    write_state(state_dict)

    from server.config import bind_warning

    exposed = bind_warning(config.host)
    if exposed:
        logger.warning("Warning: %s", exposed)
        # Printed whether or not in the foreground: the daemonizing parent
        # never sees the child's banner, so it reads this from the state file.
        print(f"  Warning: {exposed}", file=sys.stderr)

    if args.foreground:
        from server import config as _config_mod

        print(f"Quern v{get_version()}")
        print(f"  http://{config.host}:{server_port}")
        print(f"  API key: {config.api_key[:8]}...{config.api_key[-4:]}")
        print(f"  API key file: {_home_relative(_config_mod.API_KEY_FILE)}")
        if args.process:
            print(f"  Process filter: {args.process}")
        if enable_oslog:
            sub = args.subsystem or "(all)"
            print(f"  OSLog: enabled (subsystem: {sub})")
        if enable_crash:
            print(f"  Crash watcher: enabled (dir: {_crash_dir_shown(args.crash_dir)})")
            if args.simulator_crashes:
                print(f"  Simulator crashes: enabled ({DIAGNOSTIC_REPORTS_DIR})")
            if args.crash_process_filter:
                print(f"  Crash process filter: {args.crash_process_filter}")
        if enable_proxy:
            print(f"  Proxy: enabled (port: {proxy_port})")
            if local_capture_processes:
                print(f"  Local capture: {', '.join(local_capture_processes)}")
                if _capture_added:
                    # Say what start-up added, not just the total. These are
                    # newly routed through the proxy on this boot, so if the CA
                    # is not trusted on a booted simulator their HTTPS starts
                    # failing where it previously worked -- and without this
                    # line the user has no way to connect the two. Booting
                    # cannot refuse over a certificate (see
                    # `warn_if_capture_lacks_trust`), so saying so is the
                    # remedy available here.
                    print(f"    added for you: {', '.join(_capture_added)}")
                    print("    (a webview's requests leave through WebKit and an")
                    print("     OAuth hand-off through Safari; a booted simulator")
                    print("     that does not trust the CA has its TLS passed")
                    print("     through, not decrypted -- see simulator_tls in")
                    print("     proxy_status, or run: quern doctor)")
            else:
                print("  Local capture: disabled")
                print("    Capture simulator traffic without a system proxy:")
                print("    Run: quern enable-local-capture [process ...]")
        if args.on_crash:
            print(f"  On-crash hook: {args.on_crash}")
        if developer_dir_msg:
            for i, line in enumerate(developer_dir_msg.splitlines()):
                prefix = "  Note: " if i == 0 else "        "
                print(f"{prefix}{line}")
        print()

    crash_extra_watch_dirs = []
    if args.simulator_crashes:
        crash_extra_watch_dirs.append(DIAGNOSTIC_REPORTS_DIR)

    app = create_app(
        config=config,
        process_filter=args.process,
        enable_syslog=enable_syslog,
        enable_oslog=enable_oslog,
        subsystem_filter=args.subsystem,
        enable_crash=enable_crash,
        crash_dir=args.crash_dir,
        crash_extra_watch_dirs=crash_extra_watch_dirs,
        crash_process_filter=args.crash_process_filter,
        enable_proxy=enable_proxy,
        proxy_port=proxy_port,
        on_crash_hook=args.on_crash,
        local_capture_processes=local_capture_processes,
    )

    uv_config = uvicorn.Config(
        app,
        host=config.host,
        port=server_port,
        log_level="debug" if args.verbose else "info",
        loop="asyncio",  # uvloop uses fork+exec for subprocesses, which crashes on macOS
        # A held session's socket (#254): ping every 10s, and a peer that has
        # not answered 20s later is gone -- a host that lost power never sends
        # a FIN, and TCP can take hours to notice. Its session enters grace.
        ws_ping_interval=10.0,
        ws_ping_timeout=20.0,
    )
    server = uvicorn.Server(uv_config)
    try:
        server.run()
    except KeyboardInterrupt:
        pass  # Clean shutdown already handled by lifespan


def _restore_system_proxy_if_needed(state: dict) -> None:
    """Restore system proxy from state dict if configured (for stale/crash recovery)."""
    if state.get("system_proxy_configured"):
        from server.proxy.system_proxy import restore_from_state_dict
        if restore_from_state_dict(state):
            print("Restored system proxy settings")


def _cmd_stop(args: argparse.Namespace) -> None:
    """Stop the running server daemon."""
    state = read_state()
    if not state:
        print("No server running")
        return

    pid = state.get("pid")
    if not pid:
        _restore_system_proxy_if_needed(state)
        remove_state()
        print("No server running (stale state cleaned up)")
        return

    # Check if process exists
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        _restore_system_proxy_if_needed(state)
        remove_state()
        print("No server running (stale state cleaned up)")
        return

    # PID reuse guard
    if not _is_our_process(pid):
        _restore_system_proxy_if_needed(state)
        remove_state()
        print(f"Warning: PID {pid} is not a quern-debug-server process (stale state cleaned up)")
        return

    # Send SIGTERM — the server's lifespan handler will restore system proxy
    print(f"Stopping server (pid {pid})...")
    os.kill(pid, signal.SIGTERM)

    # Wait for exit
    for _ in range(50):  # 5 seconds at 100ms intervals
        time.sleep(0.1)
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            remove_state()
            print("Server stopped")
            return

    # Force kill — lifespan didn't run, so we must restore system proxy
    print("Server didn't stop gracefully, sending SIGKILL...")
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    # Re-read state since server may have partially updated it
    state = read_state() or state
    _restore_system_proxy_if_needed(state)

    # Clean up orphaned proxy subprocess (SIGKILL doesn't propagate
    # to children, so mitmdump may still be holding the proxy port)
    proxy_port = state.get("proxy_port")
    if proxy_port:
        reclaim_port(proxy_port)

    remove_state()
    print("Server killed")


def _cmd_restart(args: argparse.Namespace) -> None:
    """Restart the server daemon."""
    _cmd_stop(args)
    time.sleep(0.5)
    _cmd_start(args)


def _cmd_status(args: argparse.Namespace) -> None:
    """Show server status."""
    state = read_state()
    if not state:
        print("No server running")
        # Owed upgrades are not the server's: said whether or not it runs
        # (CodeRabbit on #726).
        for line in _pending_tool_lines():
            print(line)
        sys.exit(1)

    port = state.get("server_port", DEFAULT_SERVER_PORT)
    if not is_server_healthy(port):
        print("Server state file exists but server is not responding")
        print("  State file may be stale. Run 'quern-debug-server stop' to clean up.")
        for line in _pending_tool_lines():
            print(line)
        sys.exit(1)

    # Calculate uptime
    started = state.get("started_at")
    if started:
        try:
            start_dt = datetime.fromisoformat(started)
            uptime = datetime.now(UTC) - start_dt
            hours, remainder = divmod(int(uptime.total_seconds()), 3600)
            minutes, seconds = divmod(remainder, 60)
            state["_uptime"] = f"{hours}h {minutes}m {seconds}s"
        except (ValueError, TypeError):
            pass

    _print_status(state)
    if "_uptime" in state:
        print(f"  Uptime:     {state['_uptime']}")

    # Device-tool availability. Fetched explicitly from /tools (NOT /health, which
    # is now a fast liveness ping). This adds a few seconds to `status` because it
    # probes adb/simctl/idb/etc. — acceptable for a manual command.
    tools_data = fetch_tools(port)
    if tools_data and tools_data.get("tools"):
        line = ", ".join(
            f"{name} {'✓' if ok else '✗'}"
            for name, ok in sorted(tools_data["tools"].items())
        )
        print(f"  Tools:      {line}")
    from server import disk_usage

    report, reason = disk_usage.fetch(port)
    lines = disk_usage.report_lines(report) if report is not None else [f"not checked: {reason}"]
    print(f"  Disk:       {lines[0]}")
    for extra in lines[1:]:
        print(f"              {extra}")
    for line in _pending_tool_lines():
        print(line)
    sys.exit(0)


def _pending_tool_lines() -> list[str]:
    """The required upgrades an update could not finish (#725), as status
    lines with the command to run: one that needs sudo and had no terminal,
    or one that ran and is still below its floor."""
    from server.lifecycle.updater import read_pending

    lines = []
    for item in read_pending():
        name = f"{item.get('name')} ({item.get('role')})"
        label = "Needs a terminal" if item.get("needs_root") else "Still required"
        lines.append(f"  {label}: {name} {item.get('current')} is "
                     f"{item.get('reason') or 'out of date'}")
        command = " ".join(item.get("command") or [])
        if command:
            lines.append(f"              run: {command}")
    return lines


@contextlib.contextmanager
def _update_check_logged_to_file() -> Iterator[bool]:
    """Send the update check's own log lines to server.log, not the terminal.

    The daemon gets this for free: `daemonize()` redirects its stderr into
    server.log, so a `logger.warning` lands there. A CLI command has no such
    redirection and no handler, so logging falls back to stderr -- which would
    print the raw exception on screen directly underneath the one-line summary
    that exists to replace it, and would make "the full error is in
    server.log" a false promise in the same breath.
    """
    log = logging.getLogger(__name__)
    from server.lifecycle.daemon import LOG_FILE

    handler = None
    previous = log.propagate
    # Off first, and regardless of whether the handler opens. Leaving it on in
    # the failure case sends the record to the CLI's root handler, which prints
    # it to stderr -- the raw exception, directly underneath the one-line
    # summary that exists to replace it.
    log.propagate = False
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        handler = logging.FileHandler(LOG_FILE)
        handler.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
        )
        log.addHandler(handler)
    except OSError:
        # An unwritable log directory must not stop the check. The summary and
        # the remedy still reach the reader; only the detail is lost -- and the
        # caller is told, so it does not point at a file nothing was written to.
        handler = None
    try:
        yield handler is not None
    finally:
        log.propagate = previous
        if handler is not None:
            log.removeHandler(handler)
            handler.close()


def _is_from_this_run(info: dict, started: datetime) -> bool:
    """Whether this update-info record was written by the check just made.

    Compared rather than assumed, because "the file exists" and "the file
    answers the question I just asked" are different claims and only the second
    one is safe to print. A record with no readable timestamp is not trusted:
    there is no way to tell which run it belongs to, and guessing in the
    optimistic direction is what reports a stale "up to date".
    """
    stamp = info.get("checked_at")
    if not isinstance(stamp, str):
        return False
    try:
        checked_at = datetime.fromisoformat(stamp)
    except ValueError:
        return False
    if checked_at.tzinfo is None:
        checked_at = checked_at.replace(tzinfo=UTC)
    # A second of slack: the record's timestamp is taken inside the check, a
    # moment after `started`, but a filesystem with coarse clock granularity --
    # or a record written by a process whose clock is a hair behind -- should
    # not read as stale.
    return checked_at >= started - timedelta(seconds=1)


def _cmd_check_updates() -> int:
    """Ask now, rather than waiting for the daily check.

    The cached answer in update-info.json is refreshed at most once a day, so
    a release landing this afternoon is not offered until tomorrow. The CLI has
    never had this problem -- `quern update` checks when you run it -- but
    anything reading the cache does, the menu bar included.
    """
    from server.lifecycle.update_check import (
        CheckFailure,
        check_for_updates,
        read_update_info,
    )

    failures: list[CheckFailure] = []
    # Before the check, so the cache it leaves can be told apart from the one
    # that was already there. See the freshness test below.
    started = datetime.now(UTC)
    with _update_check_logged_to_file() as detail_was_logged:
        # force=True: someone asked. That skips the once-a-day rate limit and
        # the "update_check": false opt-out alike, because the opt-out governs
        # the automatic check and this is not one.
        message = check_for_updates(force=True, on_error=failures.append)

    if failures:
        # Before the cache is consulted, deliberately. read_update_info()
        # returns whatever the last *successful* check left behind, so asking
        # it first lets a stale "update available" answer a question the
        # network never got to.
        for line in failures[0].lines():
            print(line, file=sys.stderr)
        # Where the raw error went. The screen gets a summary now, so this is
        # the pointer to the thing that actually happened.
        if detail_was_logged:
            from server.lifecycle.daemon import LOG_FILE
            print(f"The full error is in {LOG_FILE}", file=sys.stderr)

        return 1

    info = read_update_info() or {}

    # The cache only answers for this run if this run wrote it. A raised
    # exception is not the only way to learn nothing: check_for_updates returns
    # None silently when it cannot read a local version or a HEAD sha, and
    # _write_update_info swallows its own write errors -- so the check can come
    # back having produced no result at all while a record from days ago sits
    # on disk. Reporting that as today's answer is the same false all-clear the
    # failure ordering above exists to prevent, arrived at down a quieter path.
    if not _is_from_this_run(info, started):
        print("Could not check for updates: the check produced no result.",
              file=sys.stderr)
        print("Try again. If it keeps happening, run `quern capture-env` and "
              "open an issue.", file=sys.stderr)
        return 1

    if info.get("update_available"):
        print(message or f"Update available: v{info.get('latest_version')}")
        return 0

    current = info.get("current_version") or "unknown"
    print(f"Up to date (v{current}, channel '{info.get('channel', 'stable')}').")
    return 0


def cli() -> None:
    """CLI entry point."""
    # `record` parses its own flags (server/recording/cli.py), so it is handed
    # off before this parser runs -- here as in server.__main__, which does the
    # same, so `python -m server.main record ...` behaves alike (review).
    if len(sys.argv) >= 2 and sys.argv[1] == "record":
        from server.recording.cli import main as record_main

        sys.exit(record_main(sys.argv[2:]))
    parser = argparse.ArgumentParser(
        # Without this the usage line reads "__main__.py", because the `quern`
        # wrapper execs `python3 -m server` and argparse takes argv[0].
        prog="quern",
        description="Quern — capture device logs for AI agents",
        epilog=(
            "Other commands:\n"
            "  help                          Show this message\n"
            "  version, --version, -V        Print the installed version\n"
            "  update [--tools]              Update to the latest release on your channel\n"
            "  set-channel [name]            Show or set the update channel (stable / beta)\n"
            "  record start|stop|list        Record a device's actions, flows and logs to disk\n"
            "  set-auto-install-cert [on|off]\n"
            "                                Show or set automatic capture-certificate install\n"
            "  set-update-check [on|off]     Show or set the automatic update check\n"
            "  set-usage-counts [on|off]     Show or set whether update checks are counted\n"
            "  set-device-reader [no-wda|wda]\n"
            "                                Show or set how a physical iPhone is driven\n"
            "  install-precommit-hook        Install the pre-commit checklist hook\n"
            "  menubar [status|open|install] Show, start, or install the Quern app (menu bar)\n"
            "  tunneld <cmd>                 Manage the tunneld LaunchDaemon\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.set_defaults(command=None)

    subparsers = parser.add_subparsers(dest="command")

    # start
    start_parser = subparsers.add_parser("start", help="Start the server")
    start_parser.add_argument(
        "--foreground", "-f", action="store_true", default=False,
        help="Run in foreground (don't daemonize)",
    )
    _add_server_flags(start_parser)

    # stop
    subparsers.add_parser("stop", help="Stop the running server")

    # restart
    restart_parser = subparsers.add_parser("restart", help="Restart the server")
    restart_parser.add_argument(
        "--foreground", "-f", action="store_true", default=False,
        help="Run in foreground (don't daemonize)",
    )
    _add_server_flags(restart_parser)

    # status
    subparsers.add_parser("status", help="Show server status")

    # doctor
    doctor_parser = subparsers.add_parser(
        "doctor",
        help="Diagnose device tools, the venv, tool versions, the apps and services "
             "(--fix repairs what it can)",
    )
    doctor_parser.add_argument(
        "--fix",
        action="store_true",
        help=("Also repair what it can: reconcile stale Python dependencies, bring the "
              "Quern app, Screen Mirror and quern-media up to date, and mount a phone's "
              "developer disk image. Never upgrades external tools "
              "(quern update --tools does)"),
    )

    # setup
    # Declared so `quern help` lists it and test_readme_sync sees it. Normally
    # unreachable -- server/__main__.py handles it before the venv re-exec,
    # which is the point of the command -- but reachable via `python -m
    # server.main`, and a declared command that silently does nothing is worse
    # than one that is not declared. It is dispatched below.
    capture_parser = subparsers.add_parser(
        "capture-env",
        help="Write an environment report to attach to a bug report",
    )
    capture_parser.add_argument(
        "output", nargs="?",
        help="File to write (default: print to stdout)",
    )
    subparsers.add_parser(
        "check-updates",
        help="Check for a new release now, ignoring the once-a-day rate limit",
    )
    # Dispatched early in `server.__main__`, like setup. Declared here so
    # `quern --help` lists them and the two entry points agree about what
    # exists.
    session_parser = subparsers.add_parser(
        "session", help="Hold a session and reserve devices for a command (#254)")
    session_sub = session_parser.add_subparsers(dest="session_command")
    session_run = session_sub.add_parser("run")
    session_run.add_argument("--name")
    session_run.add_argument("--reserve", type=int)
    session_run.add_argument("--udid", action="append")
    session_run.add_argument("--group")
    session_run.add_argument("--device-type")
    session_run.add_argument("--os-version")
    session_run.add_argument("--device-name")
    session_run.add_argument("--no-boot", action="store_true")
    session_run.add_argument("--on-release")
    session_sub.add_parser("list")
    session_release = session_sub.add_parser("release")
    session_release.add_argument("session_id")

    clients_parser = subparsers.add_parser(
        "clients", help="Issue, list and revoke client keys for other callers (#254)")
    clients_sub = clients_parser.add_subparsers(dest="clients_command")
    clients_sub.add_parser("add").add_argument("label")
    clients_sub.add_parser("list")
    clients_sub.add_parser("revoke").add_argument("label")

    # Reaching quern from another machine (#254, phase 3).
    subparsers.add_parser(
        "pair", help="Make a one-time code for another machine to pair with").add_argument(
        "label")
    connect_parser = subparsers.add_parser(
        "connect", help="Pair with a remote quern and remember it")
    connect_parser.add_argument("url")
    connect_parser.add_argument("--code")
    connect_parser.add_argument("--key")
    connect_parser.add_argument("--fingerprint")
    connect_parser.add_argument("--name")
    remote_parser = subparsers.add_parser(
        "remote", help="The remote listener here, or the remote querns paired with")
    remote_sub = remote_parser.add_subparsers(dest="remote_command")
    remote_sub.add_parser("status")
    remote_sub.add_parser("rotate-cert")
    remote_sub.add_parser("list")
    remote_sub.add_parser("forget").add_argument("name")

    # Listed for `quern --help` only. `record` is handed to
    # server/recording/cli.py before this parser runs -- by server.__main__,
    # and at the top of cli() -- and that module parses its own flags. A copy
    # of them here was never used, and drifted: it lacked --viewer and
    # --no-redact (#752).
    subparsers.add_parser(
        "record", help="Record a device's actions, flows and logs to disk")
    subparsers.add_parser(
        "url", help="Print the running server's base URL")
    subparsers.add_parser(
        "env", help="Print shell exports for the running server")

    setup_parser = subparsers.add_parser(
        "setup", help="Check environment and install dependencies")
    # `server.__main__` dispatches setup before this parser is reached, and
    # parses the same flag itself. Declared here too so the two entry points
    # do not disagree about what `quern setup` accepts.
    setup_parser.add_argument(
        "-y", "--yes", action="store_true", dest="assume_yes",
        help="Answer prompts with their default (unattended)")

    # uninstall
    subparsers.add_parser("uninstall", help="Remove Quern and its dependencies")

    # regenerate-key (preserved)
    subparsers.add_parser("regenerate-key", help="Generate a new API key")

    # enable-local-capture / disable-local-capture
    enable_lc = subparsers.add_parser(
        "enable-local-capture",
        help="Enable local traffic capture via macOS System Extension",
    )
    enable_lc.add_argument(
        "processes", nargs="*", default=[],
        help=(
            "Process names to capture. MobileSafari and "
            "com.apple.WebKit.Networking are always kept, because a webview's "
            "requests leave through WebKit and an OAuth hand-off goes through "
            "Safari."
        ),
    )
    enable_lc.add_argument(
        "--skip-cert-check",
        action="store_true",
        help=(
            "Deprecated (#414) and to be removed: install the CA "
            "(install_proxy_cert) or set auto_install_cert instead. Skips the "
            "CA check and the install auto_install_cert would do."
        ),
    )
    enable_lc.add_argument(
        "--whole-mac",
        action="store_true",
        help=(
            "Allow a list that starts with an exclusion (!name or !pid), which "
            "captures every process on the Mac except those excluded."
        ),
    )
    subparsers.add_parser("disable-local-capture", help="Disable local traffic capture")

    # mcp-install / grant-full-perms (handled in __main__.py, listed here for help)
    subparsers.add_parser(
        "mcp-install", help="Install Quern MCP server into AI coding tools",
    )
    subparsers.add_parser(
        "grant-full-perms",
        help="Allow all quern MCP tools in Claude Code without prompting",
    )

    args, remaining = parser.parse_known_args()

    # Backward compat: no subcommand → start --foreground
    if args.command is None:
        # Re-parse with start defaults + foreground=True
        # Server flags (--no-proxy, etc.) live on start_parser, not the
        # top-level parser, so use remaining args from parse_known_args.
        start_parser.parse_args(remaining, namespace=args)
        args.command = "start"
        args.foreground = True
    elif remaining:
        # A subcommand matched, so whatever is left is a typo. Dropping it
        # silently meant `quern setup --yse` ran a full setup with the flag
        # discarded, which is worse than refusing: the caller believes they
        # opted in. `parse_known_args` is needed only for the no-subcommand
        # case above, where server flags live on `start_parser`.
        parser.error("unrecognised arguments: " + " ".join(remaining))

    # Fill port defaults. A restart first adopts whatever the running server
    # is on, since by the time defaults are filled in, "not given" and "the default"
    # are the same value.
    if hasattr(args, "port"):
        if args.command == "restart":
            _keep_running_ports(args)
        _resolve_args(args)

    # Dispatch
    if args.command == "start":
        _cmd_start(args)
    elif args.command == "stop":
        _cmd_stop(args)
    elif args.command == "restart":
        _cmd_restart(args)
    elif args.command == "status":
        _cmd_status(args)
    elif args.command == "doctor":
        _cmd_doctor(args)
    elif args.command == "regenerate-key":
        key = ServerConfig.regenerate_api_key()
        print(f"New API key: {key}")
    elif args.command == "enable-local-capture":
        _cmd_enable_local_capture(
            args.processes, args.skip_cert_check, whole_mac=args.whole_mac,
        )
    elif args.command == "disable-local-capture":
        _cmd_disable_local_capture()
    elif args.command == "capture-env":
        from server.lifecycle.capture_env import run
        sys.exit(run(getattr(args, "output", None)))
    elif args.command == "check-updates":
        sys.exit(_cmd_check_updates())
    elif args.command == "session":
        from server.session_cli import main as session_main

        sys.exit(session_main(sys.argv[sys.argv.index("session") + 1:]))
    elif args.command in ("pair", "connect", "remote"):
        from server.remote_cli import main as remote_main

        sys.exit(remote_main(args.command, sys.argv[sys.argv.index(args.command) + 1:]))
    elif args.command == "clients":
        from server.clients_cli import main as clients_main

        sys.exit(clients_main(sys.argv[sys.argv.index("clients") + 1:]))
    elif args.command == "url":
        from server.__main__ import _cmd_url
        sys.exit(_cmd_url())
    elif args.command == "env":
        from server.__main__ import _cmd_env
        sys.exit(_cmd_env())
    elif args.command == "setup":
        from server.lifecycle.setup import run_setup
        sys.exit(run_setup(assume_yes=getattr(args, "assume_yes", False)))
    elif args.command == "uninstall":
        from server.lifecycle.setup import run_uninstall
        sys.exit(run_uninstall())
