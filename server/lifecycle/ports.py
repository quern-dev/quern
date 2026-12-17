"""Port availability checking and scanning."""

from __future__ import annotations

import os
import signal
import socket
import subprocess
import time

#: 9110, not 9100 (#446): WDA's MJPEG server and Prometheus node_exporter
#: both default to 9100, and the documented port was wrong on exactly the
#: machines that ran either. The proxy stays on 9101 -- devices are pointed at
#: it by hand, and nothing claims it.
DEFAULT_SERVER_PORT = 9110
#: The default before #446. `quern update` moves a server still on it to the
#: new default once (`updater._restart_args`); nothing else reads it.
LEGACY_SERVER_PORT = 9100
DEFAULT_PROXY_PORT = 9101
MAX_PORT_SCAN = 20


def is_port_available(port: int, host: str = "127.0.0.1") -> bool:
    """Check if a port is available for binding -- on `host`, and on loopback
    and the wildcard address whatever `host` is.

    A bind with SO_REUSEADDR does not see a listener on the *other* of those
    two: measured on macOS, a probe of 127.0.0.1 succeeds while a server holds
    0.0.0.0, and a probe of 0.0.0.0 while one holds 127.0.0.1. When the main
    API moved to loopback (#254, phase 2) that would have read the port of an
    older quern, still on 0.0.0.0, as free, and the proxy -- on 0.0.0.0 --
    the same way. So every probe asks both."""
    for address in dict.fromkeys((host, "127.0.0.1", "0.0.0.0")):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                s.bind((address, port))
        except OSError:
            return False
    return True


def _get_pid_on_port(port: int) -> int | None:
    """Find the PID of the process listening on a port, or None."""
    try:
        result = subprocess.run(
            ["lsof", "-ti", f"TCP:{port}", "-sTCP:LISTEN"],
            capture_output=True, text=True, timeout=5,
        )
        if result.returncode != 0 or not result.stdout.strip():
            return None
        # lsof may return multiple PIDs (one per line); take the first
        return int(result.stdout.strip().splitlines()[0])
    except Exception:
        return None


def _is_quern_process(pid: int) -> bool:
    """Check if a PID belongs to a quern-debug-server process.

    Uses ``ps -o args=`` which shows the command-line arguments without
    resolving the executable to its full filesystem path.  This avoids
    false positives when *any* process (e.g. pytest) happens to run from
    a directory whose path contains "quern".
    """
    try:
        result = subprocess.run(
            ["ps", "-p", str(pid), "-o", "args="],
            capture_output=True, text=True, timeout=5,
        )
        if result.returncode != 0:
            return False
        args = result.stdout.strip()
        if not args:
            return False
        # `uvicorn` alone used to be enough, and it is not evidence of
        # anything: it is the most widely used ASGI server in Python, so any
        # unrelated app holding the port was identified as a stale quern and
        # SIGKILLed by `quern start`. Quern's own daemon does not even match
        # it -- the argv is `<python> -m server` -- so the pattern protected
        # nothing while endangering every uvicorn process on the machine.
        # That matters most on 9100, which is also Prometheus node_exporter's
        # default and the JetDirect printing port.
        #
        # `-m server` is matched at a word boundary so `-m serverfoo` is not
        # us, and the mitmdump addon has to be *our* addon rather than any
        # file that happens to be called proxy/addon.py.
        if "-m server" in args:
            after = args.split("-m server", 1)[1]
            if after == "" or after[0] in " \t":
                return True
        if "server.main" in args:
            return True
        return "proxy/addon.py" in args and "quern" in args
    except Exception:
        return False


def _ps_field(pid: int, field: str) -> str | None:
    """One `ps` column for a pid, or None when it could not be read."""
    try:
        result = subprocess.run(
            ["ps", "-p", str(pid), "-o", f"{field}="],
            capture_output=True, text=True, timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def is_live_quern(pid: int, port: int, host: str = "127.0.0.1") -> bool:
    """Whether a quern process holding `port` is a working one, not a leftover.

    `reclaim_port` decided from the command line alone, so a healthy quern --
    the person's own daemon, when a second server was started with a fresh
    `QUERN_STATE_DIR` on the default port -- matched exactly as a dead one
    would, and was killed (#405). Reclaiming exists for the wedged or orphaned
    server a crashed session leaves behind, so the question is whether it still
    works:

    - a server (`-m server`) is live when it answers `/health` on the port;
    - quern's mitmdump is live when its parent is still a running quern. One
      whose server died is reparented to launchd (pid 1), and is the stale
      case the reclaim was written for.

    A server whose listening addresses cannot be read is always called live:
    silence where we asked is no evidence, since the address it answers on may
    be one not asked. Anything else, or a holder whose command line cannot be read,
    is not called live: this
    answers "is it safe to kill?" only for processes `_is_quern_process`
    already claims, and keeps its old answer for the ones it cannot place.
    """
    args = _ps_field(pid, "args")
    if not args:
        return False
    if "proxy/addon.py" in args:
        ppid_text = _ps_field(pid, "ppid")
        try:
            ppid = int(ppid_text) if ppid_text else None
        except ValueError:
            ppid = None
        return ppid is not None and ppid > 1 and _is_quern_process(ppid)
    # Imported here: this module is on setup's stdlib-only bootstrap path, and
    # the health check reaches `server.remote.client`.
    from server.lifecycle.state import is_server_healthy

    # Asked where the holder listens, not where the new server will: one on
    # loopback met by a start on a LAN address answered nothing at that
    # address and was killed (review on #895). Any address answering is live.
    found = _listening_addresses(pid, port)
    wildcard = ("0.0.0.0", "::", "")
    probes = [*(found or []), "127.0.0.1", "127.0.0.1" if host in wildcard else host]
    if any(is_server_healthy(port, host=address) for address in dict.fromkeys(probes)):
        return True
    # Silence is evidence of a wedged server only where we knew to ask. When
    # its addresses could not be read, the one it answers on may be the one
    # not asked, so it is not called stale (review on #895).
    return found is None


def _listening_addresses(pid: int, port: int) -> list[str] | None:
    """The addresses `pid` listens on for `port`, as hosts to connect to (a
    wildcard becomes loopback), or None when they could not be read."""
    found: list[str] = []
    try:
        result = subprocess.run(
            ["lsof", "-nP", "-a", "-p", str(pid), f"-iTCP:{port}", "-sTCP:LISTEN", "-Fn"],
            capture_output=True, text=True, timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    lines = result.stdout.splitlines() if result.returncode == 0 else []
    if not any(line.startswith("n") for line in lines):
        return None
    for line in lines:
        if not line.startswith("n"):
            continue
        address = line[1:].rpartition(":")[0].strip("[]")
        found.append("127.0.0.1" if address in ("*", "0.0.0.0", "::", "") else address)
    return found


def live_quern_on_port(port: int, host: str = "127.0.0.1") -> int | None:
    """The pid of a working quern listening on `port`, or None (#405)."""
    pid = _get_pid_on_port(port)
    if pid is None or not _is_quern_process(pid):
        return None
    return pid if is_live_quern(pid, port, host) else None


def reclaim_port(port: int, host: str = "127.0.0.1") -> bool:
    """Try to reclaim a port occupied by a stale quern process.

    If the port is occupied by a quern process that no longer works (a zombie
    from a previous run), kills it and waits for the port to become available.
    A quern that still works is left alone (#405): see `is_live_quern`.

    Returns True if the port is available (either was free, or we reclaimed it).
    Returns False if the port is occupied by a non-quern process or a live quern.
    """
    if is_port_available(port, host):
        return True

    pid = _get_pid_on_port(port)
    if pid is None:
        # Port is busy but we can't identify the holder — wait briefly
        # (might be TIME_WAIT or a race)
        time.sleep(0.5)
        return is_port_available(port, host)

    if not _is_quern_process(pid):
        return False

    if is_live_quern(pid, port, host):
        return False

    # It's a stale quern process — kill it
    try:
        os.kill(pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return is_port_available(port, host)

    # Wait for it to die
    for _ in range(30):  # 3 seconds
        time.sleep(0.1)
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
    else:
        # Still alive — force kill
        try:
            os.kill(pid, signal.SIGKILL)
            time.sleep(0.5)
        except (ProcessLookupError, PermissionError):
            pass

    return is_port_available(port, host)


def find_available_port(
    preferred: int,
    host: str = "127.0.0.1",
    max_attempts: int = MAX_PORT_SCAN,
    exclude: set[int] | None = None,
) -> int:
    """Find an available port, starting from preferred and scanning upward.

    Args:
        preferred: The preferred port to try first.
        host: The host to bind to.
        max_attempts: Maximum number of ports to try.
        exclude: Set of ports to skip.

    Returns:
        An available port number.

    Raises:
        RuntimeError: If no available port is found within max_attempts.
    """
    exclude = exclude or set()

    for offset in range(max_attempts):
        port = preferred + offset
        if port in exclude:
            continue
        if is_port_available(port, host):
            return port

    raise RuntimeError(
        f"No available port found in range {preferred}-{preferred + max_attempts - 1}"
    )
